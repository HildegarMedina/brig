# Changelog

## Unreleased

## 1.0.4

- On Docker subnet exhaustion, offer to stop other Brig projects without active
  sessions and retry startup once. Preserve data volumes and explain a second
  allocation failure without repeating cleanup.

## 1.0.3

- Share successful agent updates between projects using the same profile version,
  applying them on the next start and confirming recreation of running environments.
  Allow projects to pin their agent versions or resume shared updates.
- Offer one confirmed environment recreation when startup encounters a deleted
  Docker network, preserving files and persistent volumes.
- Migrate local state to schema 4 while retaining support for schemas 1–3 and
  keeping portable profile YAML unchanged.

Compatibility: back up the Brig data directory before upgrading. Once state is
saved as schema 4, older Brig versions cannot read it. Downgrading Brig does not
roll back the state format. Project files, credentials, and persistent volumes
are retained.

## 1.0.0

First stable Brig release.

- Create isolated Docker development environments with pinned project profiles,
  services, and persistent project data.
- Run Claude Code, Codex, and OpenCode with separate credential proxies and shared
  host text clipboard support.
- Attach context files and mount read-only reference projects with agent guidance.
- Install published releases without cloning the repository, with user-local uv
  setup, fixed runtime dependencies, and checksum-verified packages.
- Check for stable Brig updates once every 24 hours in the background. Update
  explicitly, select an exact release, or pin the installed version.
- Provide English, Spanish, and Portuguese interfaces with terminal-friendly
  sailing and shutdown animations.

## 1.0.1

Bug fix release.

- Fix update checks incorrectly prompting to update agents that are not being used.

## 1.0.2

Bug fix release

- Fixed issues with the CLI update command.
