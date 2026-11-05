# Storage and persistence

## Data directory

The default directory is:

```text
${XDG_DATA_HOME:-~/.local/share}/brig
```

Override it for an invocation with `brig --data-dir DIRECTORY …`. The first load
creates an empty state if none exists.

```text
brig/
├── preferences.json
├── state.json
├── profiles/
│   └── profile-ENCODED_NAME/
│       └── versions/
│           ├── version-1.yaml
│           └── version-2.yaml
└── runtime/
    └── brig-PROJECT_ID/
        ├── credentials.json
        ├── lifecycle.lock
        └── IMAGE_HASH/
            ├── Dockerfile
            ├── .dockerignore
            ├── compose.yaml
            ├── development.env
            ├── gitconfig
            └── SERVICE.env
```

`gitconfig` holds the `user.name` and `user.email` that host Git would use in
the project folder, including `includeIf` rules. Brig reads them each time the
project starts and mounts the file read-only as `/etc/gitconfig`, so the
terminal and every agent commit with your identity. A `~/.gitconfig` inside the
container or the repository's own `.git/config` still takes precedence. If host
Git has no identity, the file is empty and Git asks as usual.

## Interface preferences

`preferences.json` stores `{"language": "en"}`, `es`, `pt`, or `auto` separately
from profiles and project snapshots. It is created when you save a language choice
in Settings or with `brig language CODE`. Missing preferences follow the terminal
locale. `--data-dir` also selects the preference directory; `--lang` and
`BRIG_LANG` override the saved choice without changing the file. Saving is atomic;
a failed write preserves the previous preference.

## Definitions

`state.json` contains the storage schema, profiles, version history, project
registrations, and their snapshots. A project's ID identifies its resources; its
name selects it from the CLI.

Profile folder names are encoded and use the `profile-` prefix. Each version
produces a separate YAML document under `versions/`, with component releases
written as strings. Share copies of these documents and import them with
`brig profile import PATH [PATH ...]`. Files and folders are supported, including
complete histories and inherited profiles. Manual edits to `state.json` are not
an import workflow; see [import profiles](../how-to/import-profiles.md).

New state documents use schema version 4; profile YAML remains schema version 2.
Each project stores a `references` mapping from validated aliases to absolute,
resolved host directory paths. Older state versions 1, 2, and 3 remain readable;
projects without the field default to no references. The next successful save
writes schema 4. Reference directories are checked when mounting, so a missing
source does not prevent listing or removing its saved reference offline.

Each profile stores shared `agent_releases`, keyed by its version number. Project
snapshots record their desired `agent_releases` and an `agent_updates_pinned`
policy. Older records default to no shared selections and unpinned updates.
Successful agent updates publish releases only to matching, unpinned projects;
they do not rewrite immutable profile YAML or change component versions.
Sharing is local to this state directory: portable profile YAML does not include
these agent release selections. Existing project `agent-releases.json` files
remain readable and record the applied selections after successful startup.

Profiles store history as `versions`; YAML uses `version: N`. Saving creates
version documents in the current layout, checking any original YAML before
copying it. Original legacy YAML files are retained unchanged. Older Brig
releases cannot read the newer state schema.

Inherited profile versions include an `extends` reference with a base profile
name and a fixed version number. They also retain the full resolved configuration
for portable review and existing project snapshots. Loading validates references,
cycles, and preservation of inherited selections offline. A base cannot be deleted
while any saved child version references it. Updating the base of a child is an
explicit operation that creates a new child version; Docker does not resolve
profile inheritance at runtime.

Loading validates the schema and profile/project relationships without internet.
An incompatible or corrupt file produces an error and is not silently replaced.
State and YAML writes use temporary files. If saving a version fails, its newly
created documents are removed. Import validates the complete batch before a
single save, preserving previous definitions on validation or save failure.
Existing versions cannot be overwritten; only renaming a profile rewrites its
documents and its children's with the new name, restoring them all if the save
fails. Imported schema 1 YAML is accepted and
written in the current schema 2 format; source files remain unchanged.

## Engine artifacts

The engine generates a directory per Dockerfile and UID/GID hash. Dockerfile
labels include the project name, profile, and version. Applying another version
may produce a different image and directory.

The build context excludes every file except the Dockerfile. `compose.yaml` uses
explicit mount paths and does not create a missing source folder. Passwords are
not added to the Dockerfile or profile YAML.

`credentials.json` preserves initialization passwords per service. Service
environment files contain initialization variables; `development.env` contains
connections received by the development container. Generated files have mode
0600. Missing credentials are not regenerated over persistent data.

`lifecycle.lock` coordinates startup and shutdown for the same project. General
state editing still does not coordinate all writers: use one session at a time
when creating, editing, or deleting definitions.

## Project context and attachments

Each project's existing `/workspace` mount exposes its local context folder:

```text
PROJECT_FOLDER/
└── .brig/
    └── context/
        ├── .gitignore
        ├── design-notes.md
        └── attachments/
            └── brig-UNIQUE_ID/
                └── screenshot.png
```

`brig project attach NAME FILE [FILE ...]` creates independent copies and prints
their `/workspace/.brig/context/attachments/…` paths. No new Docker mount, image
build, or state-schema migration is needed. Files belong to this project and are
accessible to its agents through the normal writable workspace mount.

`attachments/` is reserved for disposable copies. `project detach NAME` and a
successful project shutdown remove that directory while preserving original
source files and permanent context such as `design-notes.md`. Leaving an agent
or shell does not trigger cleanup. Files have no timed expiry; clean up explicitly
after an interrupted session. Removing files does not remove agent history.

The first attachment creates context's `.gitignore` with `*` if none exists,
without changing the project's main `.gitignore`. Existing context ignore rules
and tracked files are kept. Context paths that are symlinks or non-directories
are rejected to avoid copying or removing files outside the reserved location.

## Docker resources

Names use the `brig-PROJECT_ID` prefix:

| Resource | Name or location |
| --- | --- |
| Development container | `brig-ID-dev` |
| Active agent | Runs inside `brig-ID-dev` |
| Service container | `brig-ID-SERVICE` |
| Network | `brig-ID-network` |
| Agent home volume | `brig-ID-AGENT-runtime-home` → `/opt/brig-agent-home/AGENT` |
| Common work home | `brig-ID-work-home` → `/home/brig` |
| Legacy development home | `brig-ID-home`, retained but not mounted |
| Protected agent login | `brig-AGENT-UID-SCOPE` → `/secrets` in its proxy only |
| Credential proxy | `brig-ID-credential-AGENT` |
| Private certificate authority | Project-specific volume in the proxy only |
| Public authentication view | Project-specific volume → `/opt/brig-auth/AGENT`, read-only in the agent |
| Claude conversation files | `brig-ID-claude-history` → `/opt/brig-agent-home/claude/.config/claude/projects` |
| Data volume | `brig-ID-SERVICE-data` |
| MongoDB configuration volume | `brig-ID-mongodb-config` |
| Development image | `brig-dev:HASH` |
| Credential proxy image | `brig-dev:HASH-credential-proxy` |

Development and credential proxy images are shared across projects with the same
generated build configuration and host UID/GID. Profile names, version numbers,
and project names do not affect image identity. Containers, networks, and project
volumes remain separate. Deleting a project keeps these shared images.

Source files live in the registered host folder, mounted at `/workspace`. Named
volumes are managed by Docker and are not inside Brig's data directory. They have
ownership labels and, for a service's data, its major version. Existing development
containers with conflicting names are not automatically adopted.

`SCOPE` hashes the engine's absolute runtime directory. All projects in the same
Brig data directory for the same host user share each selected agent's login.
Each agent has its own external volume named `brig-AGENT-UID-SCOPE`, with agent,
user, and scope ownership labels. It survives `down` and project deletion.
Only the trusted authentication helper and matching credential proxy mount it.
The proxy serializes refresh and key changes across projects using a file lock.

Agent settings and local state belong to its private runtime home. Native auth
files contain inert placeholders, copied from a read-only public view at startup.
The public view also contains a certificate bundle, never the CA private key.
Nested history volume names remain `brig-ID-AGENT-history`, with additional
folders named `brig-ID-AGENT-history-2`. Claude uses `projects/`; Codex uses
`sessions/` and `archived_sessions/`; OpenCode uses `project/` and legacy `storage/`.
Codex and OpenCode SQLite databases remain in their private runtime homes.
The credential proxy renews supported OAuth tokens near expiry; revoked sessions
may require host login again. See [protected credentials](../how-to/credentials.md).

Agent executables and their installation resources live outside `/home/brig`,
so persistent home volumes do not hide them when containers are recreated.
Login and nested conversation-directory volume names are unchanged by agent
separation. Existing local SQLite databases and logs in the legacy development
home are preserved there but are not automatically copied to the project work homes.
See [upgrade guidance](../how-to/agent-isolation.md#upgrade-existing-projects).

## What each operation preserves

| Operation | Project registration | Source files | Profile/YAML | Containers/network | Volumes and credentials |
| --- | --- | --- | --- | --- | --- |
| Leave the terminal | Keep | Keep | Keep | Remain running | Keep |
| `down` | Keep | Keep | Keep | Remove | Keep |
| Rename a project | Rename | Keep | Keep | Unchanged | Keep |
| Rename a profile | Follow the new name | Keep | Move and rewrite its YAML and its children's | Unchanged | Unchanged |
| Delete a project | Remove | Keep | Keep | Remove, with its images | Remove project volumes and runtime files; keep shared agent logins |
| Delete an unreferenced profile | No associated projects | Keep | Remove profile and its YAML | Unchanged | Unchanged |

Deleting a project removes its databases and agent history permanently. Back up
what you need first.

## Brig release policy and cache

`self-update.json` in the Brig data directory stores `pinned` (an exact Brig
version when set), `checked_at` (the last check attempt's Unix timestamp), and
`available` (the last discovered stable release). Updates use atomic replacement
and `self-update.lock` serializes reservations and self-upgrades. These files are
shared by the projects in that data directory and contain no provider secrets.
An alternate `--data-dir` has independent release policy and daily cache.
`brig self pin` and `brig self unpin` manage the policy without changing project
definitions, profile versions, containers, or volumes.

## Backups

Keep `state.json`, `profiles/`, `runtime/`, and project source files. For database
data, use consistent backups made with the service's tools: saving Brig files
does not back up Docker volumes.

Restore credentials and data together. Restoring only volumes may leave a database
initialized with passwords that are no longer in local state. Brig refuses to
generate new credentials for those volumes.
