---
title: "First-run UX audit: Linux"
category: audit
tags: [audit, ux, first-run, linux]
status: findings-fixed
date: 2026-12-12
source: "first-run walkthrough"
template_version: "audit-1.0.0"
---

# First-run UX audit: Linux

**Status:** findings-fixed for Linux; macOS and Windows are still to be walked.

**Created:** 2026-12-12

**Target artifact:** `ai-cli-utils` 0.9.0 from PyPI, and `main` at `197925f2` installed from a
local clone.

## Scope

A new user follows the README alone on a Linux host. Both install routes the README gives were
run in an empty `HOME` with a minimal environment (`env -i`, no `AI_HOST`, no config file):
`uv tool install ai-cli-utils` from PyPI, and `uv tool install .` from a clone. The walkthrough
then ran `ai --version`, `ai --help`, `ai doctor -n`, and read `ai setup`, `ai update`,
`ai upgrade` and `ai deploy` in the help and the source.

## Findings

| # | Finding | Severity | Resolution |
|---|---------|----------|------------|
| F-1 | `ai setup` was described as "Run interactive setup wizard". It asks nothing. It installs direnv, tmux and zsh, then picks the CLAUDE.md variant of a clone of this repository. | Medium | Fixed: the help, the command index and the README say what it does. |
| F-2 | `ai update`, `ai upgrade` and `ai deploy` did not say which install each serves. A PyPI user could not tell `upgrade` is theirs and `update` is for a clone. | Medium | Fixed: each help line names its install route and points at the other. |
| F-3 | The README Quick Start went from `ai --version` straight to `ai c 1`. `ai doctor`, which checks tmux, zsh and the agent CLIs a session needs, was never mentioned. | Medium | Fixed: Quick Start runs `ai doctor` after the version check. |
| F-4 | PyPI serves 0.9.0, published 2026-11-16. `main` holds 257 unreleased changelog fragments, so a README install gets a build a month behind `main`. The 0.9.0 help still names Gemini CLI for `ai g`, which `main` already corrected to Antigravity. | Medium | Not fixed here: cutting a release belongs to the v1.0.0 release work. |
| F-5 | Outside a clone of this repository, `ai setup` exits 1. Outside any git repository it refuses before installing anything; inside another repository it installs the tools, then fails on the missing `CLAUDE-full.md`. Its tests pin both refusals. | Low | Fixed in a follow-up change: `ai setup` now checks the native tools wherever it runs, and outside a clone it reports the CLAUDE.md step as skipped and exits 0. A clone missing `CLAUDE-full.md` still fails with the restore hint. |
| F-6 | `ai doctor` on a machine with no identity warns that `AI_HOST` is unset and names the three ways to set it. | Low | No change: the warning is accurate and names its remedy. |
| F-7 | `ai COMMAND -h` prints the same 2,473-line reference as `ai -h`. | Observation | No change: this is the documented single-source help design ("`ai -h` and `ai COMMAND -h` agree"). |

## Remaining platforms

macOS and Windows need the same walkthrough on their own hosts. Each is tracked as its own issue.
