---
title: "A quick agent exit is restarted on a loaded host because the run clock counts the terminal reset"
category: bug
tags: [bug, sessions, supervisor, restart, load]
status: resolved
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# A quick agent exit is restarted on a loaded host because the run clock counts the terminal reset

## Founding Ask Coverage

The ask: make the quick-exit reload test pass under host load, by fixing the supervisor
if its quick-exit signal is load-sensitive, with a load-independent signal in preference
to a longer timeout. All of it is covered: the defect was in the supervisor, and the
fix takes the supervisor's own work out of the agent's measured run time without changing
the window.

**Status:** resolved

**Severity:** P2

**Created:** 2026-12-02

## Table of Contents

- [Symptoms](#symptoms)
- [Environment](#environment)
- [Reproduction Steps](#reproduction-steps)
- [Root Cause Analysis](#root-cause-analysis)
- [Prior Fix Attempts](#prior-fix-attempts)
- [Fix](#fix)
- [Verification](#verification)
- [Lessons Learned](#lessons-learned)

## Symptoms

`tests/test_reload_progress.py::test_given_quick_agent_exit_when_session_ends_then_no_interactive_shell_starts`
failed under host load with `assert 3 == 1`. The fake agent exits at once, yet the
supervisor started it three times and stopped only at its three-consecutive-exits limit,
instead of stopping after the first start with "exited too quickly" (status 1) or
"Returning to the calling shell" (status 0). A user on a loaded host sees the same
thing: an agent that fails at start is relaunched twice before the session gives up.

## Environment

Linux, 4 cores, load average about 18 to 29. Linux CI, which runs unloaded, passed.

## Reproduction Steps

1. Load the host until a Python start that imports `ai_cli.transport` takes over a
   second (measured 1.2 to 2.4 s at load about 29 on 4 cores; a bare Python start took
   0.04 to 0.25 s).
2. Run the test above. At the base commit, three runs gave 2 passed, 2 failed, and
   1 failed / 1 passed.

## Root Cause Analysis

The quick-exit and healthy-run checks compare `agent_elapsed` against 3 s, measured from
`start_ts`. `start_ts` was set before `_reset_agent_terminal`, which runs `stty sane` and
a Python process that imports `ai_cli.transport` to flush pending terminal input. On a
loaded host that reset alone can take more than a second, and with `date +%s` rounding
to whole seconds, an agent that ran for a tenth of a second was measured at 3 s or more.
The supervisor then read the exit as the end of a normal run and restarted it.

An earlier fix had moved the clock past the direnv and plugin setup for the same reason,
but left the terminal reset inside the measured span.

## Prior Fix Attempts

None for this symptom.

## Fix

`start_ts` is now taken after `_reset_agent_terminal`, just before the agent forks, so
the measured span is the agent's own run. The 3 s window is unchanged. The reset still
runs before every start.

Only the bracketed `RUN STATE agent-start-clock` block moves. The reset line itself stays
where it was, because a running supervisor upgrades to a new program only when everything
outside the bracketed regions matches the program it certified. A first version that
moved the reset line instead failed six tests in `tests/test_restart_run_state.py`.

## Verification

The quick-exit test now puts a `stty` stand-in on PATH that sleeps 4 s, which makes the
pre-agent reset outlast the window at any load. With that stand-in and the old clock
position, both parameters failed with `assert 3 == 1`. With the fix they pass.

Under real load (host load about 18 to 24, plus four CPU-bound processes in a separate
process group), three runs of both parameters gave 6 of 6 passed.
`tests/test_reload_progress.py` and `tests/test_session_lifecycle_script.py` pass in full
(34 passed), including the test that checks the clock starts after setup and before the
agent forks.

## Lessons Learned

- A run-time clock for a child process should start at the fork. Anything the parent
  does before it, however small, grows under load.

<!-- /doc:region name="summary" -->
