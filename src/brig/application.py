"""Use cases shared by command-line and interactive interfaces."""

import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from brig.attachments import attach_files, detach_files
from brig.auth_proxy.providers import PROVIDERS
from brig.components.agents import (
    resolve_project_agent,
    validate_agents,
    validate_project_agent,
)
from brig.components.catalog import VersionCatalog, validate_selection
from brig.components.versions import LiveVersionCatalog
from brig.docker.dockerfile import render_dockerfile
from brig.engine import EnvironmentEngine
from brig.errors import BrigError
from brig.i18n import tr
from brig.models import Profile, ProfileParent, ProfileVersion, Project, State
from brig.persistence.export import write_dockerfile
from brig.persistence.profile_reader import read_profiles
from brig.persistence.store import StateStore
from brig.profile_inheritance import resolve_base, would_cycle
from brig.profiles.importing import merge_profiles
from brig.references import REFERENCES_PATH, reference_source, valid_alias


class Application:
    def __init__(
        self,
        store: StateStore,
        engine: EnvironmentEngine,
        catalog_factory: Callable[[], VersionCatalog] = LiveVersionCatalog,
    ):
        self.store = store
        self.engine = engine
        self.catalog_factory = catalog_factory
        loaded = store.load()
        self.state = loaded if loaded is not None else State()
        if loaded is None:
            store.save(self.state)

    def profile(self, name: str) -> Profile:
        for profile in self.state.profiles:
            if profile.name.casefold() == name.casefold():
                return profile
        raise BrigError(tr("Unknown profile: {value0}.").format(value0=name))

    def project(self, name: str) -> Project:
        for project in self.state.projects:
            if project.name.casefold() == name.casefold():
                return project
        raise BrigError(tr("Unknown project: {value0}.").format(value0=name))

    def resolve_project(self, name: str | None, directory: Path) -> Project:
        if name:
            return self.project(name)
        current = directory.resolve()
        matches = [
            p
            for p in self.state.projects
            if p.path is not None and current.is_relative_to(Path(p.path))
        ]
        if matches:
            return max(matches, key=lambda p: len(Path(p.path).parts))
        raise BrigError(
            tr(
                "No project found for this folder. Use --project <name> or 'brig project init'."
            )
        )

    def validate_profile_name(self, name: str, *, editing: bool = False) -> str:
        if editing:
            # Existing records remain editable; this flow does not rename them.
            return self.profile(name.strip()).name
        name = name.strip()
        if not editing and any(
            p.name.casefold() == name.casefold() for p in self.state.profiles
        ):
            raise BrigError(
                tr("Profile '{value0}' already exists. Choose another name.").format(
                    value0=name
                )
            )
        return self._validate_name(name)

    def validate_project_name(self, name: str) -> str:
        name = name.strip()
        if any(
            project.name.casefold() == name.casefold()
            for project in self.state.projects
        ):
            raise BrigError(
                tr("Project '{value0}' already exists. Choose another name.").format(
                    value0=name
                )
            )
        return self._validate_name(name)

    def save_profile(
        self,
        name: str,
        runtimes: dict[str, str],
        tools: dict[str, str],
        services: dict[str, str],
        agent: str | None = None,
        *,
        editing: bool = False,
        catalog: VersionCatalog | None = None,
        agents: list[str] | None = None,
        base: str | None = None,
        base_version: int | None = None,
        update_base: bool = False,
    ) -> Profile:
        name = self.validate_profile_name(name, editing=editing)
        parent = self.profile(name).latest.extends if editing else None
        if base is not None:
            base_profile = self.profile(base)
            parent = ProfileParent(
                base_profile.name,
                base_profile.latest.number if base_version is None else base_version,
            )
        elif base_version is not None:
            raise BrigError(tr("A base version requires a base profile."))
        if update_base:
            if parent is None:
                raise BrigError(tr("This profile does not inherit a base profile."))
            parent = ProfileParent(
                parent.profile, self.profile(parent.profile).latest.number
            )
        if parent and would_cycle(self.state.profiles, name, parent.profile):
            raise BrigError(tr("Profile inheritance cannot contain cycles."))
        inherited = resolve_base(self.state.profiles, parent) if parent else None
        runtimes, tools, services = dict(runtimes), dict(tools), dict(services)
        if inherited:
            for selections, pinned in (
                (runtimes, inherited.runtimes),
                (tools, inherited.tools),
                (services, inherited.services),
            ):
                for component, version in pinned.items():
                    if component in selections and selections[component] != version:
                        raise BrigError(
                            tr("Inherited {value0} cannot be overridden.").format(
                                value0=component
                            )
                        )
                    selections[component] = version
        agent = (
            agent if agent is not None else inherited.agent if inherited else "claude"
        )
        selected_agents = [agent] if agents is None else agents
        if inherited:
            selected_agents = list(
                dict.fromkeys([*inherited.selected_agents, *selected_agents])
            )
        validate_agents(selected_agents, agent)
        validate_selection(
            runtimes,
            tools,
            services,
            agent,
            versions=catalog if catalog is not None else self.catalog_factory(),
            inherited=set(inherited.runtimes)
            | set(inherited.tools)
            | set(inherited.services)
            if inherited
            else frozenset(),
        )
        candidate = deepcopy(self.state)
        if editing:
            original = self.profile(name)
            profile = next(p for p in candidate.profiles if p.name == original.name)
        else:
            profile = Profile(name, [])
            candidate.profiles.append(profile)
        profile.versions.append(
            ProfileVersion(
                len(profile.versions) + 1,
                dict(runtimes),
                dict(tools),
                dict(services),
                agent,
                list(selected_agents),
                parent,
            )
        )
        self._commit(candidate)
        return profile

    def import_profiles(self, paths: list[Path]) -> str:
        candidate, added, unchanged = merge_profiles(self.state, read_profiles(paths))
        if added:
            self._commit(candidate)
        return tr(
            "Imported {value0} profile versions; {value1} already present. Projects were kept unchanged."
        ).format(value0=added, value1=unchanged)

    def profile_for_deletion(self, name: str) -> Profile:
        profile = self.profile(name)
        projects = [
            project.name
            for project in self.state.projects
            if project.profile == profile.name
        ]
        if projects:
            raise BrigError(
                tr(
                    "Cannot delete profile '{value0}'. Used by projects: {value1}."
                ).format(value0=profile.name, value1=", ".join(projects))
            )
        children = [
            child.name
            for child in self.state.profiles
            if any(
                version.extends and version.extends.profile == profile.name
                for version in child.versions
            )
        ]
        if children:
            raise BrigError(
                tr(
                    "Cannot delete profile '{value0}'. Inherited by profiles: {value1}."
                ).format(value0=profile.name, value1=", ".join(children))
            )
        return profile

    def delete_profile(self, name: str) -> str:
        profile = self.profile_for_deletion(name)
        candidate = deepcopy(self.state)
        candidate.profiles = [
            item for item in candidate.profiles if item.name != profile.name
        ]
        self.store.delete_profile(candidate, profile)
        self.state = candidate
        return tr("Deleted profile '{value0}' and all its versions.").format(
            value0=profile.name
        )

    def rename_profile(self, name: str, new_name: str) -> str:
        profile = self.profile(name)
        new_name = self.validate_profile_name(new_name)
        candidate = deepcopy(self.state)
        # Version documents embed the profile name and their base's name, so
        # the renamed profile and every child inheriting it are rewritten.
        affected = {profile.name}
        for item in candidate.profiles:
            if item.name == profile.name:
                item.name = new_name
            for version in item.versions:
                if version.extends and version.extends.profile == profile.name:
                    version.extends = ProfileParent(new_name, version.extends.version)
                    affected.add(item.name)
        for project in candidate.projects:
            if project.profile == profile.name:
                project.profile = new_name
            extends = project.configuration.extends
            if extends and extends.profile == profile.name:
                project.configuration.extends = ProfileParent(new_name, extends.version)
        self.store.replace_profiles(candidate, sorted(affected))
        self.state = candidate
        return tr("Renamed profile '{value0}' to '{value1}'.").format(
            value0=profile.name, value1=new_name
        )

    def create_project(self, name: str, path: Path, profile_name: str) -> Project:
        name = self.validate_project_name(name)
        directory = path.expanduser().resolve()
        if not directory.is_dir():
            raise BrigError(
                tr("Project folder does not exist: {value0}").format(value0=directory)
            )
        if any(p.path == str(directory) for p in self.state.projects):
            raise BrigError(tr("This folder is already registered as a project."))
        profile = self.profile(profile_name)
        project = Project(
            uuid4().hex,
            name,
            str(directory),
            profile.name,
            deepcopy(profile.latest),
            agent_releases=dict(
                profile.agent_releases.get(str(profile.latest.number), {})
            ),
        )
        candidate = deepcopy(self.state)
        candidate.projects.append(project)
        self._commit(candidate)
        return project

    def project_dockerfile(
        self, name: str | None, directory: Path, output: Path | None = None
    ) -> str:
        project = self.resolve_project(name, directory)
        contents = render_dockerfile(project)
        if output is None:
            return contents
        destination = write_dockerfile(output, contents)
        return tr("Dockerfile exported to {value0}").format(value0=destination)

    def rename_project(self, name: str, new_name: str) -> str:
        project = self.project(name)
        new_name = self.validate_project_name(new_name)
        candidate = deepcopy(self.state)
        # Docker resources are named by the project ID, so they stay in place.
        next(
            item for item in candidate.projects if item.id == project.id
        ).name = new_name
        self._commit(candidate)
        return tr("Renamed project '{value0}' to '{value1}'.").format(
            value0=project.name, value1=new_name
        )

    def delete_project(self, name: str) -> str:
        project = self.project(name)
        # Docker goes first: if removal fails, the registration remains so the
        # deletion can be retried.
        self.engine.remove(project)
        candidate = deepcopy(self.state)
        candidate.projects = [
            item for item in candidate.projects if item.id != project.id
        ]
        self._commit(candidate)
        return tr(
            "Deleted project '{value0}' with its containers, images, and volumes. Its local folder and profile were kept."
        ).format(value0=project.name)

    def clean_project(self, name: str) -> str:
        return self.engine.clean(self.project(name))

    def update_project(self, name: str) -> str:
        project = self.project(name)
        latest = self.profile(project.profile).latest
        if latest.number == project.configuration.number:
            return tr("{value0} already uses the latest profile version.").format(
                value0=project.name
            )
        if self.engine.has_running_resources(project):
            raise BrigError(tr("Stop the project before applying a profile update."))
        if project.agent_updates_pinned and not set(latest.selected_agents).issubset(
            project.agent_releases
        ):
            raise BrigError(
                tr(
                    "Resume profile agent updates before adopting a profile version with additional agents."
                )
            )
        candidate = deepcopy(self.state)
        target = next(p for p in candidate.projects if p.id == project.id)
        target.configuration = deepcopy(latest)
        if not target.agent_updates_pinned:
            target.agent_releases = dict(
                self.profile(project.profile).agent_releases.get(str(latest.number), {})
            )
        else:
            target.agent_releases = {
                agent: version
                for agent, version in target.agent_releases.items()
                if agent in latest.selected_agents
            }
        self._commit(candidate)
        return tr("Updated {value0} to profile version {value1}.").format(
            value0=project.name, value1=latest.number
        )

    def start(self, name: str) -> str:
        return self._set_running(name, True)

    def project_status(self, project: Project) -> str:
        try:
            return "running" if self.engine.is_running(project) else "stopped"
        except BrigError:
            return "unknown (Docker unavailable)"

    def stop(self, name: str) -> str:
        message = self._set_running(name, False)
        detach_files(self.project(name))
        return message

    def network_cleanup_candidates(self, name: str) -> list[str]:
        current = self.project(name)
        return [
            project.name
            for project in self.state.projects
            if project.id != current.id
            and self.engine.network_cleanup_candidate(project)
        ]

    def stop_for_network_recovery(self, name: str) -> str:
        project = self.project(name)
        message = self.engine.stop_for_network_recovery(project)
        candidate = deepcopy(self.state)
        next(p for p in candidate.projects if p.id == project.id).running = False
        self._commit(candidate)
        detach_files(project)
        return message

    def attach(self, name: str, files: list[Path]) -> str:
        return attach_files(self.project(name), files)

    def detach(self, name: str) -> str:
        return detach_files(self.project(name))

    def add_reference(self, name: str, path: Path, alias: str | None = None) -> str:
        project = self.project(name)
        source = reference_source(project, path)
        alias = Path(source).name if alias is None else alias
        if not valid_alias(alias):
            raise BrigError(
                tr(
                    "Use --as with a kebab-case reference name, e.g. legacy-api (max 64 characters)."
                )
            )
        if alias in project.references:
            raise BrigError(
                tr("Reference '{alias}' already exists.").format(alias=alias)
            )
        if source in project.references.values():
            raise BrigError(
                tr("This directory is already a reference for {project}.").format(
                    project=project.name
                )
            )
        candidate = deepcopy(self.state)
        next(p for p in candidate.projects if p.id == project.id).references[alias] = (
            source
        )
        self._commit(candidate)
        return tr(
            "Reference '{alias}' saved for {project}: {path} (read-only). Applied on the next start; if running, use 'brig reference apply --project {project}'."
        ).format(alias=alias, project=project.name, path=f"{REFERENCES_PATH}/{alias}")

    def remove_reference(self, name: str, alias: str) -> str:
        project = self.project(name)
        if alias not in project.references:
            raise BrigError(tr("Unknown reference: {alias}.").format(alias=alias))
        candidate = deepcopy(self.state)
        del next(p for p in candidate.projects if p.id == project.id).references[alias]
        self._commit(candidate)
        return tr(
            "Reference '{alias}' removed from {project}. Original files were kept. If running, use 'brig reference apply --project {project}' to unmount it."
        ).format(alias=alias, project=project.name)

    def list_references(self, name: str) -> str:
        project = self.project(name)
        if not project.references:
            return tr("No references configured for {project}.").format(
                project=project.name
            )
        return "\n".join(
            [
                tr("Read-only references for {project} (configured):").format(
                    project=project.name
                ),
                *(
                    f"{alias}  {REFERENCES_PATH}/{alias}  {path}"
                    for alias, path in sorted(project.references.items())
                ),
            ]
        )

    def apply_references(self, name: str) -> str:
        self.engine.apply_references(self.project(name))
        return tr(
            "References applied to {project}. Database services and persistent data were kept."
        ).format(project=self.project(name).name)

    def run_agent(
        self, name: str, agent: str, command=None, *, before_launch=None
    ) -> str:
        project = self.project(name)
        validate_project_agent(project.configuration, agent)
        self.engine.validate_shell(command) if command else self.engine.validate_shell()
        self.start(name)
        if before_launch is not None:
            before_launch(self.project(name))
        if command is not None:
            return self.engine.run_agent(self.project(name), agent, command)
        return self.engine.run_agent(self.project(name), agent)

    def update_agents(self, name: str, releases: dict[str, str]) -> str:
        project = self.project(name)
        if project.agent_updates_pinned:
            raise BrigError(
                tr(
                    "Agent versions are pinned. Use 'brig update --follow-profile' to resume shared updates."
                )
            )
        self.engine.update_agents(project, releases)
        self.start(name)
        candidate = deepcopy(self.state)
        profile = next(p for p in candidate.profiles if p.name == project.profile)
        shared = profile.agent_releases.setdefault(
            str(project.configuration.number), {}
        )
        from brig.agent_updates import newer

        for agent, version in releases.items():
            if agent not in shared or newer(version, shared[agent]):
                shared[agent] = version
        for target in candidate.projects:
            if (
                target.profile == project.profile
                and target.configuration.number == project.configuration.number
                and not target.agent_updates_pinned
            ):
                target.agent_releases = dict(shared)
        self._commit(candidate)
        return tr("Agent updates applied to {project}.").format(project=name)

    def pin_agent_updates(self, name: str) -> str:
        project = self.project(name)
        if self.engine.simulated:
            raise BrigError(tr("Agent updates are unavailable in simulation mode."))
        installed = deepcopy(project)
        # Read the project's last applied image, even if shared updates are pending.
        installed.agent_releases = {}
        installed.agent_updates_pinned = False
        versions = self.engine.agent_versions(installed)
        candidate = deepcopy(self.state)
        target = next(p for p in candidate.projects if p.id == project.id)
        target.agent_releases = versions
        target.agent_updates_pinned = True
        # Materialize an exact release image so future rebuilds cannot resolve
        # a floating installer URL to a newer version.
        self.engine.update_agents(target, versions)
        self.engine.start(target)
        target.running = True
        self._commit(candidate)
        return tr("Agent versions pinned for {project}.").format(project=name)

    def follow_profile_agents(self, name: str) -> str:
        project = self.project(name)
        candidate = deepcopy(self.state)
        target = next(p for p in candidate.projects if p.id == project.id)
        target.agent_updates_pinned = False
        target.agent_releases = dict(
            self.profile(project.profile).agent_releases.get(
                str(project.configuration.number), {}
            )
        )
        self._commit(candidate)
        return tr("{project} now follows its profile's agent updates.").format(
            project=name
        )

    def authenticate_agent(
        self, name: str, agent: str, *, provider=None, key=None
    ) -> str:
        project = self.project(name)
        validate_project_agent(project.configuration, agent)
        if key is None:
            self.engine.validate_shell()
        else:
            expected = "anthropic" if agent == "claude" else "openai"
            provider = provider or expected
            if provider not in PROVIDERS or (
                agent != "opencode" and provider != expected
            ):
                raise BrigError(
                    tr("Unsupported authentication provider: {provider}").format(
                        provider=provider
                    )
                )
            if (
                not isinstance(key, str)
                or not 8 <= len(key) <= 16384
                or any(ord(char) < 33 or ord(char) > 126 for char in key)
            ):
                raise BrigError(tr("Invalid API key. No credentials were changed."))
        self.start(name)
        return self.engine.authenticate_agent(
            self.project(name), agent, provider=provider, key=key
        )

    def shell(self, name: str, command=None, *, agent=None) -> str:
        chosen = resolve_project_agent(self.project(name).configuration, agent)
        self.engine.validate_shell(command)
        self.start(name)
        return self.engine.shell(self.project(name), command, agent=chosen)

    def _set_running(self, name: str, running: bool) -> str:
        project = self.project(name)
        message = self.engine.start(project) if running else self.engine.stop(project)
        if project.running != running:
            candidate = deepcopy(self.state)
            next(p for p in candidate.projects if p.id == project.id).running = running
            self._commit(candidate)
        return message

    def _commit(self, state: State) -> None:
        self.store.save(state)
        self.state = state

    @staticmethod
    def _validate_name(name: str) -> str:
        name = name.strip()
        if len(name) > 64 or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name):
            raise BrigError(
                tr(
                    "Use kebab-case, e.g. laravel-project: a-z, 0-9 and single -; start with a letter. Max 64 chars."
                )
            )
        return name
