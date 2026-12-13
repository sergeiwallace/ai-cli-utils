---
title: "First-run UX audit: Linux and macOS"
category: audit
tags: [audit, ux, first-run, linux, macos]
status: findings-fixed
date: 2026-12-13
source: "first-run walkthrough"
template_version: "audit-1.0.0"
---

# First-run UX audit: Linux and macOS

**Status:** findings-fixed for Linux and macOS; Windows is still to be walked.

**Created:** 2026-12-12 (Linux); updated 2026-12-13 (macOS).

## Linux round (2026-12-12)

**Target artifact:** `ai-cli-utils` 0.9.0 from PyPI, and `main` at `197925f2` installed from a
local clone.

### Scope

A new user follows the README alone on a Linux host. Both install routes the README gives were
run in an empty `HOME` with a minimal environment (`env -i`, no `AI_HOST`, no config file):
`uv tool install ai-cli-utils` from PyPI, and `uv tool install .` from a clone. The walkthrough
then ran `ai --version`, `ai --help`, `ai doctor -n`, and read `ai setup`, `ai update`,
`ai upgrade` and `ai deploy` in the help and the source.

### Findings

| # | Finding | Severity | Resolution |
|---|---------|----------|------------|
| F-1 | `ai setup` was described as "Run interactive setup wizard". It asks nothing. It installs direnv, tmux and zsh, then picks the CLAUDE.md variant of a clone of this repository. | Medium | Fixed: the help, the command index and the README say what it does. |
| F-2 | `ai update`, `ai upgrade` and `ai deploy` did not say which install each serves. A PyPI user could not tell `upgrade` is theirs and `update` is for a clone. | Medium | Fixed: each help line names its install route and points at the other. |
| F-3 | The README Quick Start went from `ai --version` straight to `ai c 1`. `ai doctor`, which checks tmux, zsh and the agent CLIs a session needs, was never mentioned. | Medium | Fixed: Quick Start runs `ai doctor` after the version check. |
| F-4 | PyPI serves 0.9.0, published 2026-11-16. `main` holds 257 unreleased changelog fragments, so a README install gets a build a month behind `main`. The 0.9.0 help still names Gemini CLI for `ai g`, which `main` already corrected to Antigravity. | Medium | Not fixed here: cutting a release belongs to the v1.0.0 release work. |
| F-5 | Outside a clone of this repository, `ai setup` exits 1. Outside any git repository it refuses before installing anything; inside another repository it installs the tools, then fails on the missing `CLAUDE-full.md`. Its tests pin both refusals. | Low | Fixed in a follow-up change: `ai setup` now checks the native tools wherever it runs, and outside a clone it reports the CLAUDE.md step as skipped and exits 0. A clone missing `CLAUDE-full.md` still fails with the restore hint. |
| F-6 | `ai doctor` on a machine with no identity warns that `AI_HOST` is unset and names the three ways to set it. | Low | No change: the warning is accurate and names its remedy. |
| F-7 | `ai COMMAND -h` prints the same 2,473-line reference as `ai -h`. | Observation | No change: this is the documented single-source help design ("`ai -h` and `ai COMMAND -h` agree"). |

## macOS round (2026-12-13)

**Target artifact:** `ai-cli-utils` 0.9.0 from PyPI (via both `uv tool install ai-cli-utils` and
`pipx install ai-cli-utils`), and `main` at `c9c539dc` installed from a local clone via
`uv tool install .`.

### Scope

A new user follows the README on macOS arm64 in an empty `HOME` with a minimal environment
(`env -i`, no `AI_HOST`, no config file). All three install routes (`uv tool install ai-cli-utils`,
`pipx install ai-cli-utils`, and `uv tool install .`) were run in isolated `HOME` directories,
followed by `ai --version`, `ai doctor -n` (both inside a clone with an unapproved `.envrc` and
in an empty directory), `ai setup` (outside a git repo and inside a fresh non-clone repo),
`ai register`, `ai c 1 -d`, `ai sessions`, `ai ls`, and `ai sync push`.

### Findings

| # | Finding | Severity | Resolution |
|---|---------|----------|------------|
| M-1 | In a repository outside `~/projects/`, `ai c 1` refused with `Error: no task prefix is registered for this repository` and printed `ai register -p <path> -x PREFIX`, yet running that exact `ai register` command (exit 0) and retrying `ai c 1` still failed with the same error. `is_current_project_resolved()` in `src/ai_cli/session.py` only checked `load_project_registry()` and `~/projects/`, ignoring `[project_registry]` in `config.toml` and `[tool.ai-cli]` metadata. | High | Fixed: `is_current_project_resolved()` now checks `_xdg_registry_prefix()` and `_read_local_project_metadata()` (resolving linked worktrees to their owner), with a regression test in `tests/test_session.py`. |
| M-2 | After `uv tool install ai-cli-utils` or `pipx install ai-cli-utils` on macOS, `~/.local/bin` is not on the default `PATH`, so `ai --version` fails until the user updates their shell PATH. Both installers warn, but the README Installation section did not mention `uv tool update-shell` or `pipx ensurepath`. | Medium | Fixed: added a PATH setup note in `README.md` Installation naming `uv tool update-shell` and `pipx ensurepath`. |
| M-3 | The README Quick Start went from `ai doctor` straight to `ai c 1` without registering the repository, so a new user in an unregistered repo hit a refusal on their first launch command. | Medium | Fixed: added `ai register -p . -x myproj` before `ai c 1` in `README.md` Quick Start. |
| M-4 | Same PyPI lag as F-4 confirmed on macOS: `uv` and `pipx` both install `0.9.0` cleanly, but `0.9.0` `ai doctor -n` still auto-registers the machine hostname as a durable `host_id` on dry-run and omits the `compact`, `sshd`, `aliases`, and agent CLI checks that are live on `main`. | Medium | Not fixed here: cutting a release belongs to the v1.0.0 release work. |
| M-5 | `ai doctor -n` on macOS emits `WARN sshd MaxStartups is 10:30:100 ... set MaxStartups 60:30:200 in /etc/ssh/sshd_config.d/99-ai-cli.conf and reload sshd` because macOS ships `/usr/sbin/sshd` and `/etc/ssh/sshd_config` by default (even when Remote Login is off), and reloads `sshd` via `launchctl` rather than `systemctl`. | Low | Observation: accurate when Remote Login is enabled for inbound remote sessions; no change in this pass. |
| M-6 | `ai setup` exits 0 both outside a git repo and in a non-clone git repo (reporting `CLAUDE.md step skipped`); `ai sessions`, `ai ls`, and `ai sync push` each produce clear, actionable output in an empty `HOME`; `ai doctor -n` inside an unapproved `.envrc` names `direnv allow` for missing agent CLIs. | Observation | Verified working on macOS. |

## Remaining platforms

Windows needs the same walkthrough on its own host. It is tracked as its own issue.
