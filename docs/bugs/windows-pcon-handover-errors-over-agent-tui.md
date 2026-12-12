---
title: "On Windows, pcon_hand_over_proc errors print over the agent TUI"
category: bugs
tags: [bug, session, windows, git-bash, msys]
status: blocked
severity: P0
---

# On Windows, pcon_hand_over_proc errors print over the agent TUI

**Status:** blocked: the candidate fix breaks the agent's console input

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

The line is printed by the MSYS2 runtime itself
([console.cc `pcon_hand_over_proc`](https://github.com/msys2/msys2-runtime/blob/HEAD/winsup/cygwin/fhandler/console.cc)).
An MSYS process on a Windows console registers that exit handler when it finds an MSYS
pty whose pseudo console is active and whose owner shares its console. On exit it waits on
that pty's mutex, and when the wait fails it prints the line onto the console.

A pty's pseudo console is activated when an MSYS process whose standard handles are that
pty starts a native Windows program, unless that process has `disable_pcon` in its `MSYS`
options
([pty.cc `setup_for_non_cygwin_app`](https://github.com/msys2/msys2-runtime/blob/HEAD/winsup/cygwin/fhandler/pty.cc)).
That is the only place the runtime reads `disable_pcon`. The runtime parses `MSYS` when
a process starts, and a forked child keeps its parent's parsed options.

The session supervisor is the Git Bash that starts the agent and the native `ai` and
`python3` helpers, all session long. It was started with the environment
`build_tmux_env_flags` hands `new-session`, which never included `MSYS`, and the session
script never set it either. Every native program it started could therefore activate a
pseudo console, and each MSYS process inside it, including the agent's own tool shells,
could print the handover failure on exit. Setting `MSYS` in the agent's settings changes
only the processes the agent starts. It does nothing for the supervisor, which activated
the pseudo console in the first place.

## Rejected Hypotheses

- **Claude Code's own Bash tool children.** They were measured carrying
  `MSYS=disable_pcon`; the lines continued.
- **Exporting `MSYS` inside the script alone.** A running shell's options were parsed at
  its start, and a forked child copies them, so an export reaches only processes that
  start a fresh MSYS runtime (the ticker's and child body's re-runs of the script), not
  the pane shell's own forks. The pane has to start with it.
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

## Candidate fix fails the real psmux tests

The candidate below was built and run in CI. It must not ship. With `disable_pcon`
exported by the session script, two real-psmux tests in
`tests/test_windows_psmux_interrupt.py` fail on Windows, on both attempts of the same
run. Main is green on the same workflow. In both, the stand-in agent puts its console in
raw mode and never reads a Ctrl+C key: `agent: ['start NNNN']` with no `key ctrl-c` line.

- `test_given_running_agent_when_ctrl_c_is_pressed_once_then_agent_reads_it_and_keeps_running`
- `test_given_running_agent_when_ctrl_c_is_pressed_repeatedly_then_agent_and_restart_loop_end`

In that test the pane shell starts without `MSYS`. The script's export reaches only the
fresh shell that runs the child body, and that shell starts the agent. So with
`disable_pcon` on the agent's start chain, the agent no longer gets console input. For
Claude Code that means a broken TUI. Starting the pane with the option, as the
`build_tmux_env_flags` half does, puts it on that chain as well.

The heartbeat ticker is also no lever here. It runs only when reaper evidence is
enabled, and on native Windows it is disabled ("native Windows programs have no POSIX
process groups"), so no ticker runs on Windows.

What has to be measured on a Windows host before the next attempt:

1. The parent chain of the printing process. `0 [main] bash NNNN!` gives its MSYS pid,
   so `ps -ef` in Git Bash shows whether it is a Claude Code tool shell, the supervisor
   or one of the supervisor's forks.
2. Whether the session pane is a Windows console (psmux) or an MSYS pty, since only the
   pty path reads `disable_pcon`.
3. Whether a Claude Code session whose starting shell has `disable_pcon` still accepts
   keyboard input.

## Verification

`tests/test_windows_pcon_handover.py`: 10 of 12 failed before the candidate (the two
POSIX negative constraints passed) and all 12 pass after it. They pin the rendered
contract only. The real psmux tests above reject the candidate. The rendered block is run under a
real bash and a child shell is shown seeing the merged value, including an inherited
option list and a look-alike option.

## Lessons Learned

An environment setting meant for "every process on the console" has to be set where the
oldest process on the console is started. Setting it in the agent's settings covered the
agent's children and missed the supervisor that started the agent.
