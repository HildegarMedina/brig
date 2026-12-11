"""CLI-to-persistence lifecycle checks with a stateful Docker boundary."""

import io
import json
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import yaml

from brig.application import Application
from brig.docker.engine import DockerEngine
from brig.errors import BrigError
from brig.models import Profile, ProfileVersion, Project, State
from brig.persistence.codec import decode_state
from brig.persistence.store import JsonStateStore
from brig.ui.cli import main
from tests.demo_engine import DemoEngine
from tests.fakes import FakeVersionCatalog
from tests.test_docker_engine import DockerRunner


class ProjectDocker(DockerRunner):
    def __init__(self, project_id):
        super().__init__()
        self.project_id = project_id
        self.missing_network = False
        self.repeat_failure = False
        self.start_failure = None
        self.exec_ids = []
        self.networks = False

    def __call__(self, args, **options):
        if args[1:3] == ["network", "ls"]:
            self.calls.append((args, options))
            return CompletedProcess(
                args, 0, "project-network" if self.networks else "", ""
            )
        if "up" in args and (self.missing_network or self.start_failure):
            self.calls.append((args, options))
            details = self.start_failure or (
                "Error response from daemon: failed to set up container networking: "
                "network 94cb49b0b87130dde5f8d1408350fcd7 not found"
            )
            # Real subprocesses write to the supplied log in non-capture mode.
            if "stdout" in options and not options.get("capture_output"):
                options["stdout"].write(details.encode())
                return CompletedProcess(args, 1, None, None)
            return CompletedProcess(args, 1, "", details)
        if "down" in args and not self.repeat_failure:
            self.missing_network = False
        result = super().__call__(args, **options)
        if args[1:3] == ["container", "inspect"] and result.returncode == 0:
            data = json.loads(result.stdout)
            data[0]["ExecIDs"] = self.exec_ids
            result.stdout = json.dumps(data)
        if "up" in args and result.returncode == 0:
            self.networks = True
        if "down" in args and result.returncode == 0:
            self.networks = False
        return result


class DockerBoundary:
    def __init__(self, projects):
        self.projects = {p.id: ProjectDocker(p.id) for p in projects}
        self.images = {}
        self.calls = []
        self.exhausted_starts = 0
        self.pool_error = "all predefined address pools have been fully subnetted"

    def __call__(self, args, **options):
        self.calls.append(args)
        if args[-1] == "--version" and args[1] == "run":
            version = self.images.get(args[-2])
            return CompletedProcess(args, 0 if version else 1, version or "", "")
        if args[1:3] == ["image", "inspect"]:
            return CompletedProcess(
                args, 0 if args[-1] in self.images else 1, "", "No such image"
            )
        if "--project-name" in args:
            project_id = args[args.index("--project-name") + 1].removeprefix("brig-")
        else:
            project_id = next(
                (
                    identifier
                    for identifier in self.projects
                    if any(
                        f"brig-{identifier}" in arg or arg.endswith(f"={identifier}")
                        for arg in args
                    )
                ),
                next(iter(self.projects)),
            )
        if "up" in args and self.exhausted_starts:
            self.exhausted_starts -= 1
            if "stdout" in options and not options.get("capture_output"):
                options["stdout"].write(self.pool_error.encode())
                return CompletedProcess(args, 1, None, None)
            return CompletedProcess(args, 1, "", self.pool_error)
        result = self.projects[project_id](args, **options)
        if "build" in args and result.returncode == 0:
            compose = Path(args[args.index("--file") + 1])
            config = yaml.safe_load(compose.read_text())
            text = compose.with_name("Dockerfile").read_text()
            selected = re.search(
                r"AS claude_binary\nARG BRIG_AGENT_RELEASE=(\d+\.\d+\.\d+)", text
            )
            image = config["services"]["dev"]["image"]
            self.images[image] = selected[1] if selected else "1.0.0"
            self.images[f"{image}-credential-proxy"] = "proxy"
        return result


class PatchLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = JsonStateStore(self.root / "data")
        old = ProfileVersion(1, {"python": "3.11.11"}, {}, {})
        current = ProfileVersion(2, {"python": "3.12.8"}, {}, {})
        other = ProfileVersion(1, {"python": "3.12.8"}, {}, {})
        projects = []
        for name, profile, version in (
            ("alpha", "shared", current),
            ("beta", "shared", current),
            ("old", "shared", old),
            ("fixed", "shared", current),
            ("other", "different", other),
        ):
            source = self.root / name
            source.mkdir()
            projects.append(
                Project(name, name, str(source), profile, deepcopy(version))
            )
        self.store.save(
            State(
                [Profile("shared", [old, current]), Profile("different", [other])],
                projects,
            )
        )
        self.docker = DockerBoundary(projects)
        self.engine = DockerEngine(
            self.root / "runtime", runner=self.docker, uid=1234, gid=4321
        )
        self.available = {"claude": "2.0.0"}
        self.prompts = []

    def cli(self, *args, answers=(), terminal=True):
        answers = iter(answers)

        def answer(message):
            self.prompts.append(message)
            return next(answers)

        output, errors = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(errors),
            patch("sys.stdin.isatty", return_value=terminal),
            patch("sys.stdout.isatty", return_value=terminal),
            patch("builtins.input", side_effect=answer),
            patch("brig.ui.cli.DockerEngine", return_value=self.engine),
            patch("brig.ui.cli.automatic_check"),
            patch("brig.ui.sessions.releases", return_value=self.available),
        ):
            code = main(["--data-dir", str(self.store.path.parent), *args])
        return code, output.getvalue(), errors.getvalue()

    def assert_ok(self, *args, **kwargs):
        result = self.cli(*args, **kwargs)
        self.assertEqual(result[0], 0, result)
        return result

    def project(self, name):
        return next(p for p in self.store.load().projects if p.name == name)

    def test_update_shared_profile_new_projects_old_versions_and_pins(self):
        for name in ("beta", "fixed", "old", "other"):
            self.assert_ok("up", name)
        self.assert_ok("update", "fixed", "--pin", "--yes")
        self.assert_ok("down", "beta")
        self.assert_ok("update", "alpha", "--yes")
        state = self.store.load()
        self.assertEqual(state.profiles[0].agent_releases, {"2": {"claude": "2.0.0"}})
        self.assertEqual(self.project("beta").agent_releases, self.available)
        self.assertEqual(self.project("fixed").agent_releases, {"claude": "1.0.0"})
        self.assertEqual(self.project("old").agent_releases, {})
        self.assertEqual(self.project("other").agent_releases, {})
        self.assertTrue(self.docker.projects["fixed"].running)
        self.assertEqual(self.prompts, [])
        self.assert_ok("run", "beta")
        self.assertEqual(
            self.engine.agent_versions(self.project("beta")), self.available
        )
        self.assertEqual(self.prompts, [])
        self.assert_ok("run", "fixed")
        self.assertEqual(
            self.engine.agent_versions(self.project("fixed")), {"claude": "1.0.0"}
        )
        source = self.root / "new"
        source.mkdir()
        app = Application(self.store, self.engine, FakeVersionCatalog)
        new = app.create_project("new", source, "shared")
        self.assertEqual(new.agent_releases, self.available)
        self.docker.projects[new.id] = ProjectDocker(new.id)
        self.assert_ok("run", "new")
        self.assertEqual(self.prompts, [])
        # Updating an old version never replaces newer configuration or releases.
        self.available = {"claude": "3.0.0"}
        self.assert_ok("update", "old", "--yes")
        profile = self.store.load().profiles[0]
        self.assertEqual(
            profile.agent_releases, {"1": self.available, "2": {"claude": "2.0.0"}}
        )
        self.assertEqual(profile.latest.runtimes, {"python": "3.12.8"})

    def test_running_peer_requires_confirmation_then_continues_into_agent(self):
        self.assert_ok("up", "beta")
        self.assert_ok("update", "alpha", "--yes")
        before = len(self.docker.calls)
        self.assert_ok("run", "beta", answers=("s",))
        commands = self.docker.calls[before:]
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("Shared agent updates", self.prompts[0])
        self.assertEqual(sum("down" in c for c in commands), 1)
        self.assertTrue(any(c[1] == "exec" for c in commands))
        self.assertFalse(any("--volumes" in c for c in commands))
        self.assertEqual(
            self.engine.agent_versions(self.project("beta")), self.available
        )

    def test_pending_update_decline_noninteractive_and_pinning_keep_running_peer(self):
        self.assert_ok("up", "beta")
        self.assert_ok("update", "alpha", "--yes")
        for options in ({"answers": ("n",)}, {"terminal": False}):
            before = len(self.docker.calls)
            self.assertNotEqual(self.cli("run", "beta", **options)[0], 0)
            self.assertFalse(
                any("down" in c or c[1] == "exec" for c in self.docker.calls[before:])
            )
            self.assertTrue(self.docker.projects["beta"].running)
        self.assert_ok("update", "beta", "--pin", "--yes")
        self.assertEqual(self.project("beta").agent_releases, {"claude": "1.0.0"})
        self.assert_ok("run", "beta")
        self.assert_ok("update", "beta", "--follow-profile", answers=("s",))
        self.assertFalse(self.project("beta").agent_updates_pinned)
        self.assertEqual(
            self.engine.agent_versions(self.project("beta")), self.available
        )

    def test_missing_network_recreates_once_and_enters_requested_agent(self):
        self.assert_ok("up", "alpha")
        self.docker.projects["alpha"].missing_network = True
        before = len(self.docker.calls)
        self.assert_ok("run", "alpha", "--no-update-check", answers=("sí",))
        commands = self.docker.calls[before:]
        self.assertEqual(sum("up" in c for c in commands), 2)
        self.assertEqual(sum("down" in c for c in commands), 1)
        self.assertTrue(any(c[1] == "exec" for c in commands))
        self.assertIn("network", self.prompts[0])
        self.assertFalse(any("--volumes" in c for c in commands))

    def test_network_exhaustion_stops_only_other_idle_projects_and_retries(self):
        for name in ("beta", "old", "other"):
            self.assert_ok("up", name)
        self.docker.projects["old"].exec_ids = ["external-session"]
        before = len(self.docker.calls)
        self.docker.exhausted_starts = 1
        with self.engine.workspace.lock(
            self.project("other"), session=True, shared=True
        ):
            self.assert_ok("run", "alpha", "--no-update-check", answers=("sí",))
        commands = self.docker.calls[before:]
        downs = [c for c in commands if "down" in c]
        self.assertEqual(len(downs), 1)
        self.assertIn("brig-beta", downs[0])
        self.assertNotIn("--volumes", downs[0])
        self.assertEqual(sum("up" in c for c in commands), 2)
        self.assertFalse(self.project("beta").running)
        self.assertTrue(self.project("old").running)
        self.assertTrue(self.project("other").running)
        self.assertTrue(self.project("alpha").running)
        self.assertIn("beta", self.prompts[-1])
        self.assertIn("servers will stop", self.prompts[-1])
        self.assertNotIn("old", self.prompts[-1])
        self.assertNotIn("other", self.prompts[-1])
        self.assertFalse(any("prune" in c for c in commands))

    def test_network_exhaustion_second_failure_has_different_message_and_stops(self):
        self.assert_ok("up", "beta")
        self.docker.exhausted_starts = 2
        result = self.cli("up", "alpha", answers=("s",))
        self.assertNotEqual(result[0], 0)
        self.assertIn("failed again after cleanup", result[2])
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(sum("up" in c for c in self.docker.calls), 3)
        self.assertEqual(sum("down" in c for c in self.docker.calls), 1)

    def test_network_exhaustion_decline_eof_and_noninteractive_never_stop_projects(
        self,
    ):
        self.assert_ok("up", "beta")
        for args, options in (
            (("up", "alpha"), {"answers": ("n",)}),
            (("up", "alpha", "--no-input"), {}),
            (("up", "alpha"), {"terminal": False}),
        ):
            with self.subTest(args=args, options=options):
                self.docker.exhausted_starts = 1
                self.assertNotEqual(self.cli(*args, **options)[0], 0)
                self.assertTrue(self.project("beta").running)
        self.docker.exhausted_starts = 1
        with patch("brig.ui.sessions.confirm", side_effect=EOFError):
            self.assertNotEqual(self.cli("up", "alpha")[0], 0)
        self.assertFalse(any("down" in c for c in self.docker.calls))

    def test_network_exhaustion_no_candidates_and_alternative_docker_message(self):
        self.docker.exhausted_starts = 1
        self.docker.pool_error = "could not find an available, non-overlapping IPv4 address pool among the defaults"
        result = self.cli("up", "alpha")
        self.assertNotEqual(result[0], 0)
        self.assertIn("No other Brig projects", result[2])
        self.assertFalse(self.prompts)
        self.assertFalse(any("down" in c for c in self.docker.calls))

    def test_cleanup_rechecks_sessions_after_confirmation_and_keeps_project(self):
        self.assert_ok("up", "beta")
        self.docker.exhausted_starts = 1

        def start_session(message):
            self.docker.projects["beta"].exec_ids = ["new-session"]
            return True

        with patch("brig.ui.sessions.confirm", side_effect=start_session):
            result = self.cli("up", "alpha")
        self.assertNotEqual(result[0], 0)
        self.assertIn("was not stopped", result[2])
        self.assertTrue(self.project("beta").running)
        self.assertFalse(any("down" in c for c in self.docker.calls))

    def test_cleanup_failure_does_not_retry_or_mark_project_stopped(self):
        self.assert_ok("up", "beta")
        self.docker.projects["beta"].failure = "down"
        self.docker.exhausted_starts = 1
        before = len(self.docker.calls)
        result = self.cli("up", "alpha", answers=("s",))
        self.assertNotEqual(result[0], 0)
        self.assertIn("expected Docker failure", result[2])
        self.assertTrue(self.project("beta").running)
        self.assertEqual(sum("up" in c for c in self.docker.calls[before:]), 1)

    def test_network_cleanup_skips_unverifiable_and_lifecycle_busy_projects(self):
        self.assert_ok("up", "beta")
        self.docker.projects["beta"].failure = "inspect"
        self.assertFalse(self.engine.network_cleanup_candidate(self.project("beta")))
        self.docker.projects["beta"].failure = None
        with self.engine.workspace.lock(self.project("beta")):
            self.assertFalse(
                self.engine.network_cleanup_candidate(self.project("beta"))
            )

    def test_session_lease_prevents_cleanup_and_allows_simultaneous_sessions(self):
        self.assert_ok("up", "beta")
        project = self.project("beta")
        with (
            self.engine.workspace.lock(project, session=True, shared=True),
            self.engine.workspace.lock(project, session=True, shared=True),
            self.assertRaises(BrigError),
        ):
            self.engine.stop_for_network_recovery(project)
        with (
            self.engine.workspace.lock(project, session=True),
            self.assertRaises(BrigError),
        ):
            self.engine.shell(project, ["true"])
        self.assertTrue(self.docker.projects["beta"].exists)

    def test_cleanup_can_release_partial_environment_networks_without_dev(self):
        project = self.project("beta")
        self.engine.prepare(project)
        self.docker.projects["beta"].networks = True
        self.assertTrue(self.engine.network_cleanup_candidate(project))
        app = Application(self.store, self.engine, FakeVersionCatalog)
        app.stop_for_network_recovery("beta")
        self.assertFalse(self.docker.projects["beta"].networks)
        self.assertFalse(app.project("beta").running)

    def test_missing_network_decline_no_input_and_repeated_failure(self):
        self.assert_ok("up", "alpha")
        target = self.docker.projects["alpha"]
        target.missing_network = True
        for args, options in (
            (("run", "alpha"), {"answers": ("n",)}),
            (("run", "alpha", "--no-input"), {}),
            (("run", "alpha"), {"terminal": False}),
        ):
            before = len(self.docker.calls)
            self.assertNotEqual(self.cli(*args, **options)[0], 0)
            self.assertFalse(any("down" in c for c in self.docker.calls[before:]))
        target.repeat_failure = True
        before_prompts = len(self.prompts)
        result = self.cli("run", "alpha", answers=("s",))
        self.assertNotEqual(result[0], 0)
        self.assertIn("network", result[2])
        self.assertEqual(len(self.prompts), before_prompts + 1)

    def test_verbose_network_error_is_detected_and_unrelated_failure_is_not_retried(
        self,
    ):
        self.assert_ok("up", "alpha")
        target = self.docker.projects["alpha"]
        target.missing_network = True
        self.assert_ok("up", "alpha", "--verbose", answers=("s",))
        target.start_failure = "permission denied"
        before_prompts = len(self.prompts)
        result = self.cli("run", "alpha")
        self.assertNotEqual(result[0], 0)
        self.assertIn("permission denied", result[2])
        self.assertEqual(len(self.prompts), before_prompts)

    def test_build_failure_does_not_publish_and_legacy_newer_selection_survives(self):
        self.docker.projects["alpha"].failure = "build"
        self.assertNotEqual(self.cli("update", "alpha", "--yes")[0], 0)
        self.assertEqual(self.store.load().profiles[0].agent_releases, {})
        self.assertEqual(self.project("beta").agent_releases, {})
        self.docker.projects["alpha"].failure = None
        self.assert_ok("up", "beta")
        path = (
            self.engine.workspace.project_directory(self.project("beta"))
            / "agent-releases.json"
        )
        path.write_text(json.dumps({"claude": "4.0.0"}))
        self.assert_ok("down", "beta")
        self.assert_ok("update", "alpha", "--yes")
        self.assert_ok("up", "beta")
        self.assertEqual(
            self.engine.agent_versions(self.project("beta")), {"claude": "4.0.0"}
        )

    def test_state_migration_validation_and_immutable_profile_documents(self):
        original = (
            self.store.path.parent / "profiles/profile-shared/versions/version-2.yaml"
        )
        content = original.read_bytes()
        self.assert_ok("update", "alpha", "--yes")
        self.assertEqual(original.read_bytes(), content)
        raw = json.loads(self.store.path.read_text())
        for schema in (1, 2, 3):
            legacy = deepcopy(raw)
            legacy["schema_version"] = schema
            for profile in legacy["profiles"]:
                profile.pop("agent_releases")
            for project in legacy["projects"]:
                project.pop("agent_releases")
                project.pop("agent_updates_pinned")
            restored = decode_state(legacy)
            self.assertEqual(restored.profiles[0].agent_releases, {})
            self.assertFalse(restored.projects[0].agent_updates_pinned)
        invalid = (
            ("profile", []),
            ("profile", {"99": {}}),
            ("profile", {"2": {"evil": "1.0.0"}}),
            ("profile", {"2": {"claude": "bad"}}),
            ("project", []),
            ("project", {"claude": 1}),
        )
        for kind, value in invalid:
            malformed = deepcopy(raw)
            malformed["profiles" if kind == "profile" else "projects"][0][
                "agent_releases"
            ] = value
            with self.assertRaises(ValueError):
                decode_state(malformed)
        raw["projects"][0]["agent_updates_pinned"] = 1
        with self.assertRaises(ValueError):
            decode_state(raw)
        raw["projects"][0]["agent_updates_pinned"] = True
        raw["projects"][0]["agent_releases"] = {}
        with self.assertRaises(ValueError):
            decode_state(raw)
        self.assertEqual(
            asdict(self.store.load())["profiles"][0]["agent_releases"],
            {"2": self.available},
        )

    def test_pin_confirmation_pinned_update_and_profile_migration(self):
        self.assert_ok("up", "old")
        for options in ({"answers": ("n",)}, {"terminal": False}):
            before = len(self.docker.calls)
            self.assertNotEqual(self.cli("update", "old", "--pin", **options)[0], 0)
            self.assertEqual(len(self.docker.calls), before)
            self.assertFalse(self.project("old").agent_updates_pinned)
        self.assert_ok("update", "old", "--pin", answers=("s",))
        app = Application(self.store, self.engine, FakeVersionCatalog)
        with self.assertRaisesRegex(BrigError, "pinned"):
            app.update_agents("old", self.available)
        result = self.assert_ok("update", "old", "--yes")
        self.assertIn("pinned", result[1])
        self.assert_ok("down", "old")
        self.assert_ok("project", "update", "old")
        self.assertTrue(self.project("old").agent_updates_pinned)
        self.assertEqual(self.project("old").configuration.number, 2)
        app = Application(self.store, self.engine, FakeVersionCatalog)
        app.save_profile(
            "shared",
            {"python": "3.12.8"},
            {},
            {},
            editing=True,
            agents=["claude", "codex"],
        )
        with self.assertRaisesRegex(BrigError, "additional agents"):
            app.update_project("old")
        simulated = Application(self.store, DemoEngine(), FakeVersionCatalog)
        with self.assertRaisesRegex(BrigError, "simulation"):
            simulated.pin_agent_updates("alpha")

    def test_pinned_image_rebuild_and_failed_pin_preserve_policy(self):
        self.assert_ok("up", "alpha")
        self.docker.projects["alpha"].failure = "build"
        self.assertNotEqual(self.cli("update", "alpha", "--pin", "--yes")[0], 0)
        self.assertFalse(self.project("alpha").agent_updates_pinned)
        self.docker.projects["alpha"].failure = None
        self.assert_ok("update", "alpha", "--pin", "--yes")
        self.assert_ok("down", "alpha")
        self.docker.images.clear()
        self.available = {"claude": "7.0.0"}
        self.assert_ok("run", "alpha")
        self.assertEqual(
            self.engine.agent_versions(self.project("alpha")), {"claude": "1.0.0"}
        )

    def test_network_recovery_for_commands_and_explicit_update(self):
        self.assert_ok("up", "alpha")
        for args in (
            ("run", "alpha", "--command", "python", "--version"),
            ("shell", "alpha", "--command", "python", "--version"),
            ("update", "alpha", "--yes"),
        ):
            self.docker.projects["alpha"].missing_network = True
            self.assert_ok(*args, answers=("s",))

    def test_every_installer_receives_its_exact_release(self):
        project = self.project("alpha")
        project.configuration.agents = ["claude", "codex", "opencode"]
        versions = {"claude": "1.2.3", "codex": "4.5.6", "opencode": "7.8.9"}
        _, _, text = self.engine.workspace.plan(project, 1234, 4321, releases=versions)
        for agent, version in versions.items():
            self.assertIn(
                f"AS {agent}_binary\nARG BRIG_AGENT_RELEASE={version}\n", text
            )
        self.assertIn('bash /tmp/install-claude.sh "$BRIG_AGENT_RELEASE";', text)
        self.assertIn('sh /tmp/install-codex.sh --release "$BRIG_AGENT_RELEASE";', text)
        self.assertIn(
            'bash /tmp/install-opencode.sh --no-modify-path --version "$BRIG_AGENT_RELEASE";',
            text,
        )
        # Execute each generated shell invocation with fixture installers, so a
        # cache-only ARG or an unused version parameter cannot satisfy the test.
        for agent in versions:
            line = next(
                line.strip().removesuffix(" \\")
                for line in text.splitlines()
                if f"/tmp/install-{agent}.sh" in line and "curl " not in line
            )
            installer = self.root / f"install-{agent}.sh"
            installer.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            invocation = line.replace(f"/tmp/install-{agent}.sh", str(installer))
            result = subprocess.run(
                ["sh", "-ec", invocation],
                env={"PATH": "/usr/bin:/bin", "BRIG_AGENT_RELEASE": versions[agent]},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn(versions[agent], result.stdout.splitlines())

    def test_newer_unrequested_binary_is_rejected_without_publishing(self):
        app = Application(self.store, self.engine, FakeVersionCatalog)
        with (
            patch.object(
                self.engine, "agent_versions", return_value={"claude": "9.0.0"}
            ),
            self.assertRaisesRegex(BrigError, "requested agent updates"),
        ):
            app.update_agents("alpha", {"claude": "2.0.0"})
        self.assertEqual(self.store.load().profiles[0].agent_releases, {})
        self.assertEqual(
            self.engine.workspace.applied_agent_releases(self.project("alpha")), {}
        )
