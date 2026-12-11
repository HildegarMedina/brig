# Troubleshooting

## Docker is unavailable

If Docker or Compose is missing, rerun the [release installer](releases.md#install-a-published-release)
as your regular user, or `./scripts/install.sh` from a development checkout.
It installs missing dependencies on supported Debian and
Ubuntu hosts and checks daemon access. Other distributions require manual Docker
installation; see [installation](../tutorials/first-project.md#1-prepare-your-machine).

If package installation reports a conflict, resolve it using your distribution's
Docker instructions and rerun the installer. It does not remove existing packages
automatically. If it added you to the `docker` group, log out and back in before
starting projects. The Python-only `uv tool install` command does not perform
these host checks.

If it cannot connect to the daemon, check:

```bash
docker version
docker compose version
```

The first command must show the server and the second the Compose version. Check
that the daemon is running and your user can access its socket. Run Brig as your
regular user, without `sudo`; the engine needs a nonzero UID/GID to create the
container's unprivileged user.

You can inspect profiles and project configuration without starting an
environment. When Docker is unavailable, the project's status appears as unknown.

## `brig run` requires an interactive terminal

Opening Bash requires a real terminal. For a script, pipeline, or CI task, specify
a program:

```bash
brig run my-api --command python --version
```

Passing `--command` without a program is an error. A program that exits with a
nonzero status produces a Brig error; the environment remains running.

## The installer cannot prepare uv or Python

Run a downloaded release installer with `bash install.sh --verbose` (or
`./scripts/install.sh --verbose` from a checkout) to see the installation error.
The installer reuses uv from `PATH`, `UV_INSTALL_DIR`, or the user-local binary
directory (`XDG_BIN_HOME` or `~/.local/bin`). If missing, it downloads Astral's
official installer using `curl` or `wget` and installs uv for your regular user.
Ensure either downloader is available and outbound HTTPS is allowed.

Python 3.12 or newer is selected automatically by uv. If a compatible interpreter
is missing, uv downloads one unless your uv configuration disables Python
downloads. On restricted machines, provide a compatible Python and uv before
running the installer. Installation errors stop setup and show diagnostics;
rerunning the installer reuses an already installed uv.

The installer updates the shell path for Brig. If it asks you to open a new
terminal, do that before running `brig`; an installer cannot modify its parent
shell's environment.

## Codex cannot load usage limit resets

If Codex reports `couldn't load usage limit resets`, an older Brig credential
proxy may be rejecting the account requests. The proxy must allow the exact
ChatGPT routes for loading current usage, listing reset credits, and redeeming
one. Codex must be signed in with a ChatGPT account; an OpenAI API key does not
provide that account's usage or reset credits.

Leave open chats, update Brig, and reopen the project:

```bash
brig self update
brig run my-api --agent codex
```

Brig detects the changed proxy sources and rebuilds/recreates the environment as
needed. Retry the reset action in the reopened session. Reset availability and
eligibility still come from your account; Brig does not generate additional
resets or redeem them automatically.

## Copy and paste inside Claude Code, Codex, or OpenCode

Interactive agent sessions and native login screens share a host clipboard
bridge. `Ctrl+V` reads text from the host clipboard and sends a bracketed paste
to the agent, preserving Unicode and line breaks without submitting the prompt.
The agent's copy action emits OSC 52; Brig also delivers that text to the host
clipboard. Use the agent's copy action or your terminal's selection shortcut;
`Ctrl+C` keeps its usual interrupt/cancel behavior.

The bridge detects these **host** clipboard tools automatically:

| Host | Clipboard tools |
| --- | --- |
| macOS | Built-in `pbpaste` and `pbcopy` |
| Linux / Wayland | `wl-paste` and `wl-copy` (`wl-clipboard` package) |
| Linux / X11 | `xclip` or `xsel` |
| WSL | Windows `powershell.exe`, when WSL interoperability is enabled |

For example, on Debian/Ubuntu install `wl-clipboard` for a Wayland desktop or
`xclip` for X11. Install these on the machine running Brig, outside its containers.
Brig does not mount display sockets or expose a clipboard API to agents.

The terminal's own paste shortcut (often `Ctrl+Shift+V` on Linux or `Cmd+V` on
macOS) continues to work. If a host helper is missing or fails, Brig leaves
`Ctrl+V` to the agent; copying still depends on the terminal's OSC 52 support.
Over SSH, helpers access the remote host's clipboard, so use your local terminal's
paste shortcut and enable its OSC 52 copy support instead. Image pasting is not
provided by this text bridge.

After updating Brig with `brig self update`, leave and reopen agent sessions
to activate the bridge. This change does not require rebuilding or recreating
project containers. Noninteractive `--command` executions keep their original
streams and do not access the clipboard.

## New line in an agent prompt sends the message instead

Inside the project terminal the agent runs through `docker exec`, and some key
combinations that insert a newline in a normal terminal (such as Ctrl+Enter or
Shift+Enter) cannot be distinguished from a plain Enter unless the terminal
negotiates an enhanced keyboard protocol, which does not always survive the
`docker exec` layer. To add a line break without sending, press **Ctrl+J**, or
type `\` and then Enter. Both work in every terminal with no setup.

If your terminal emulator supports Shift+Enter natively (for example Ghostty,
Kitty, iTerm2, WezTerm, Apple Terminal, or Windows Terminal), it should work
inside Brig as well, because Brig forwards the host `TERM` and `COLORTERM` to the
agent. In editors such as VS Code, Cursor, or Zed, run the agent's own terminal
setup (in Claude Code, `/terminal-setup`) once inside the project terminal.

If colors or the agent interface look reduced, confirm the host terminal sets
`TERM` (for example `xterm-256color`) and `COLORTERM=truecolor`; Brig passes these
through along with `TERM_PROGRAM` and `TERM_PROGRAM_VERSION` when present and
valid on the host, so agents can identify the terminal's capabilities.

## Brig cannot find the project

Check registered projects:

```bash
brig project list
brig run my-api
```

Without a name, Brig looks for a registered folder containing the current
directory. `project init` registers an existing folder; it does not create that
folder or initialize a framework.

## The first startup fails while downloading or building

Profile versions are pinned, but images or packages may be unavailable for your
architecture or no longer published. Brig does not replace the chosen version
with `latest`.

Read the Docker output. Resolve the network, availability, or architecture issue
and run `brig run my-api` again. If you need another version, edit the profile
and apply its new version to the stopped project.

## A service never becomes healthy

Compose waits for services before starting the development container. A failure
may leave some containers created or running. Inspect the service logs using the
name shown by `brig project show my-api`, for example:

```bash
docker logs brig-PROJECT_ID-mysql
brig down --project my-api
```

Replace the example name with the actual one. `down` preserves data so you can
investigate or retry startup. Brig does not record a failed startup as successful;
subsequent status queries inspect Docker.

## Credentials are missing or a database's major version changed

Restore `credentials.json` from a backup of the project's runtime directory if
the file is missing or damaged. Do not delete volumes to resolve a credentials
issue: they contain the database's data.

If you changed a major version, return to a compatible profile configuration or
migrate the data using the database's tools before reusing it. Brig does not
implement a migration wizard or a volume deletion option.

## Versions do not appear in the selector

Creating and editing profiles requires internet. A provider failure offers Retry
or Cancel. There are no fabricated version lists as a fallback. Tool versions are
filtered according to their declared requirements for the selected runtime. See
[components and versions](../reference/components.md).

## Docker has no available network subnets

Errors such as `all predefined address pools have been fully subnetted` or
`could not find an available, non-overlapping IPv4 address pool` mean Docker
could not allocate a subnet for a new network.

When starting a project interactively, Brig offers to stop other registered
projects that have networks and no active sessions. Review the names before
confirming: background servers in those projects will stop too. Source files
and persistent volumes are retained. Brig rechecks sessions before stopping
each project, then retries startup once. If the retry also exhausts the pools,
Brig displays a different message and does not repeat cleanup.

If no projects can be safely stopped, close unused sessions and run
`brig down PROJECT` for environments you no longer need. In noninteractive mode
or with `--no-input`, do this manually; Brig does not stop other projects.
If freeing Brig networks is insufficient, inspect Docker's address pools and
other applications' networks. Brig never runs a global network prune.

`network ... not found` is a separate problem: a container references a deleted
network. Brig offers to recreate that project's environment once, preserving
data volumes, rather than stopping other projects.

## An agent does not start

`brig run my-api` opens the saved default agent. Use `brig run my-api --agent codex`
for another selected agent, and `brig bash my-api` for Bash. To inspect an installed
version without starting chat:

```bash
brig bash my-api --agent codex --command codex --version
```

`brig run` offers authentication when credentials are missing. A revoked session
still needs an explicit login. Use `brig update my-api` to check and apply new agent
releases. Startup checks are optional; an unavailable release source does not
block chat. `--no-update-check` or `BRIG_NO_UPDATE_CHECK=1` disables those checks.

After updating Brig, run `brig down --project my-api` before starting the project
again. Brig rebuilds the required images and recreates containers while retaining
named volumes. Existing login and conversation-directory volumes are reused;
see [agent isolation](agent-isolation.md) for legacy home storage.
Use `brig auth login codex --project my-api` from the host, substituting your
selected agent. Native login inside the agent uses placeholders and cannot
replace the protected login. For API keys, use `brig auth set-key`.
See [protected credentials](credentials.md).

An expired or revoked session may require login again. Restart other running
projects after changing authentication modes. If the credential proxy is unhealthy,
check Docker startup/build errors; it must publish a public certificate and login
view before the agent starts. Unsupported provider endpoints and compressed
credentialed responses are rejected. Do not disable TLS verification or mount the
credential store into the agent to work around these errors.
