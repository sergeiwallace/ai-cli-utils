---
title: "On Windows, pcon_hand_over_proc errors print over the agent TUI"
category: bugs
tags: [bug, session, windows, git-bash, msys]
status: fix-in-review
severity: P0
---

# On Windows, pcon_hand_over_proc errors print over the agent TUI

**Status:** fix-in-review

**Severity:** P0

**Created:** 2026-12-12

## Table of Contents

- [Symptoms](#symptoms)
- [Environment](#environment)
- [Reproduction Steps](#reproduction-steps)
- [Root Cause Analysis](#root-cause-analysis)
- [Rejected Hypotheses](#rejected-hypotheses)
- [Fix](#fix)
- [Verification](#verification)
- [Lessons Learned](#lessons-learned)

## Symptoms

In an `ai c` session on Windows Terminal, lines like
`0 [main] bash 1234! fhandler_console::pcon_hand_over_proc: Acquiring pcon_ho_mutex failed.`
appear on top of the Claude Code TUI, repeatedly, for the life of the session.

## Environment

Native Windows, Git Bash (MSYS2 runtime) as the session shell, a native tmux (psmux).
Claude Code's own settings already set `MSYS=disable_pcon` for the agent's tool
children, and those children carry it, yet the lines kept appearing.

## Reproduction Steps

1. Launch `ai c myproject` on Windows with no `MSYS` in the user environment.
2. Read the session supervisor's environment: it has no `MSYS`.
3. Wait for the heartbeat ticker (every 30 seconds) or any `_ai_emit`; a handover line
   can appear over the TUI each time one of the script's MSYS children exits.

The rendered contract is reproducible on any OS: before the fix the Windows render of the
session script had no `MSYS` line, and `build_tmux_env_flags` passed none.

## Root Cause Analysis

The MSYS runtime reads its `MSYS` options when a process starts. Pseudo-console handover
is on unless the option list holds `disable_pcon`. The session pane's Git Bash (the
supervisor) is started by tmux with the environment `build_tmux_env_flags` hands
`new-session`, and that never included `MSYS`. The supervisor shares the console with the
agent and forks children all session long: the heartbeat ticker's
`ai internal publish-heartbeat`, `_ai_emit`, `date`, `python3 -c` and the lifecycle loop.
Each of them inherits handover-enabled options and can print the handover failure to the
console on exit. Setting `MSYS` in Claude Code's settings only reaches processes Claude Code
starts, never the supervisor that started Claude Code.

## Rejected Hypotheses

- **Claude Code's own Bash tool children.** They were measured carrying
  `MSYS=disable_pcon`; the lines continued.
- **Exporting `MSYS` inside the script alone.** A running shell's options were parsed at
  its start, and a forked child copies them, so an export reaches only processes that
  start a fresh MSYS runtime (the ticker's re-run of the script, `date`), not the
  supervisor's own forks. The pane has to start with it.
- **Re-executing the script once `MSYS` is set.** It would change the supervisor's
  Windows pid, which the exit path compares against tmux's `pane_pid`.

## Fix

- `ai_cli.session_launch.engine_command.build_tmux_env_flags` (the one builder every
  `new-session` path uses) passes `-e MSYS=<options>` on native Windows, with
  `disable_pcon` merged into the inherited options once
  (`session_script.msys_with_pcon_disabled`). A tmux session's environment also reaches
  respawned panes and relaunches.
- The Windows render of the session script opens with a bracketed `MSYS OPTIONS` block that
  merges `disable_pcon` into `MSYS` and exports it before anything else runs, so the
  heartbeat ticker, which re-runs the script in a fresh shell, and every re-run of the
  script start with it even from a pane that predates the fix. The block is in the restart
  normalizer's bracketed list, so a running supervisor stays certified for hot restart.
- Caller search: every pane command (`new-session` in `launch.py`, both the owned-session
  and the once path) takes the same `tmux_env_flags`; the only other shell the package
  starts on its own is the heartbeat ticker, covered by the script block.

A running supervisor keeps its old environment, so each local session must be relaunched
once after the update for its pane to start with the new options.

## Verification

`tests/test_windows_pcon_handover.py`: 10 of 12 failed before the fix (the two POSIX
negative constraints passed) and all 12 pass after it. The rendered block is run under a
real bash and a child shell is shown seeing the merged value, including an inherited
option list and a look-alike option.

## Lessons Learned

An environment setting meant for "every process on the console" has to be set where the
oldest process on the console is started. Setting it in the agent's settings covered the
agent's children and missed the supervisor that started the agent.
