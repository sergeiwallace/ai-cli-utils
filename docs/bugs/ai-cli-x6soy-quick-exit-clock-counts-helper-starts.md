---
title: "A quick agent exit is restarted where every program start is slow, because the run clock counts the supervisor's own helpers"
category: bug
tags: [bug, sessions, supervisor, restart, load, tests]
status: resolved
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# A quick agent exit is restarted where every program start is slow, because the run clock counts the supervisor's own helpers

## Founding Ask Coverage

The ask: find why the real-terminal quick-agent-exit session never exits under zsh on one
macOS host, and fix the cause, in production code if the script hangs and in the test if
its expectation or harness is wrong for that environment. Both turned out to be true in
part. The session does exit; it takes the restart path because the supervisor's run clock
counts its own helper programs, and the test's fixed 30 s wait is shorter than the session
takes there. Both are fixed.

**Status:** resolved

**Severity:** P0 (it blocked the pre-push gate on the affected host)

**Created:** 2026-12-05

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

All three cases (agent status 0, 7 and 137) of
`tests/test_session_script_sinks.py::test_given_a_quick_agent_exit_when_the_pane_closes_then_the_launch_log_keeps_its_output_and_status`
failed with `subprocess.TimeoutExpired` after 30 s. Raising
`AI_CLI_TEST_PROCESS_WAIT_SECONDS` did not help, because the test waited with a fixed
`process.wait(timeout=30)`. CI on macOS and Linux passed.

`tests/test_reload_progress.py::test_given_quick_agent_exit_when_session_ends_then_no_interactive_shell_starts`
failed on the same host too, with `assert 3 == 1`: the supervisor started an agent that
exits at once three times before giving up.

## Environment

A managed macOS host (Apple Silicon, zsh 5.9 as the session shell), load average 10 to 12,
with endpoint scanning on every program start. Measured there: a bare `python -I -S -c pass`
took 1.2 to 1.7 s, `date +%s` 0.4 to 0.9 s, `tty` 0.45 to 0.8 s, `mkdir -p` 0.5 s and
`sleep 1` up to 2.4 s.

## Reproduction Steps

1. On such a host, run the sinks test above. It times out at 30 s.
2. Run the same session with a longer wait. It exits with status 0 after 123 to 141 s,
   having started the agent twice: the launch log reads `agent exited with status 0 after
   4.0s`, then `Agent exited; restarting in 3s`, then a second start measured at 2.0 s
   that ends the session.

## Root Cause Analysis

The session script never hung. Two defects made it look that way.

The supervisor's quick-exit and healthy-run checks compare the agent's run time with a
3 s window. The clock started before the terminal lookup that picks the agent's stdin
(`_agent_tty=$(tty)`), and each reading was a `date +%s` program start. A process trace of
one start measured the reading at 43.25 to 43.84 s, `tty` at 43.84 to 44.63 s, the agent
at 44.63 to 46.27 s (1.64 s) and the closing reading at 46.27 to 46.98 s. The agent ran
1.6 s and was measured at 4 s, so the supervisor read the exit as a normal run and started
the agent again. An earlier fix
([ai-cli-5cbf5](ai-cli-5cbf5-quick-exit-clock-counts-terminal-reset.md)) had moved the clock
past the terminal reset but left these three program starts inside the measured span.

The test waited a fixed 30 s, the only wait in the real-terminal harness not scaled to the
host (see `tests/process_wait.py`). Even a session that stops on its first exit takes about
60 s there: the script starts a dozen interpreters before and after the agent, each over a
second.

Once the wait was fixed, a third gap showed. The test's tmux stand-in answered
`capture-pane` from a shell running `cat`, and the supervisor bounds that pane read at 2 s.
Later the same day a `/bin/sh` start alone took 2.2 to 4.9 s on that host, while the real
Homebrew tmux took 0.02 s, so the launch log lost the agent's output line. The bound holds
for a real tmux; the stand-in was the slow part.

Rejected hypotheses:

| Hypothesis | Check | Result |
|---|---|---|
| The zsh script hangs (a wait or trap that never returns) | Waited up to 400 s and traced child processes | Rejected: it exits with status 0 after 123 to 141 s |
| The lifecycle helper is stuck retrying its 30 s budget | Read `session_lifecycle.transition`; only an `exited` transition retries | Rejected: the `running` transition ran once, slowly |
| The agent's own run passes 3 s | Process trace | Partly: the Python stand-in alone took 1.6 to 3.1 s there, which is why the test also needs a pinned clock |
| The 2 s pane-read bound in `launch_logging._pane_tail` is too short for the host | Timed the real tmux | Rejected: 0.02 s; only the shell stand-in was slow |

## Prior Fix Attempts

| Attempt | Result |
|---|---|
| Move the clock read after the fork, test agent left as the Python stand-in | The supervisor fix held (measured run time then equalled the agent's own, 3.07 s against 3.0 s logged), but the stand-in itself passed 3 s on this host, so the regression test stayed red for status 1. |
| Regression test with a 3 s `tty` stand-in and a `/bin/sh` agent | Red on the unfixed code and green with the fix at load about 11. In the pre-push gate at load about 20, a `/bin/sh` start alone took up to 4.9 s, so the agent's own run passed 3 s and the test failed with `assert 2 == 1`, or ran past the 300 s test timeout. |
| Regression test on a virtual clock | The stand-ins share a clock file. The terminal reset and the terminal lookup each move it 10 s, each `date +%s` read moves it 1 s, and nothing else moves it, so the result no longer depends on how long any real program start takes. |

## Fix

The fix lives in `src/ai_cli/session_script.py`, which owns the child body's agent launch.
On POSIX, `POSIX_AGENT_RUN` now reads the clock right after the agent forks, so the terminal
lookup is outside the span, and the reading's own start runs while the agent does. Its cost
before the reading matches that of the closing reading, so the two cancel. Native Windows
runs the agent in the foreground, so `WINDOWS_AGENT_RUN` reads it just before. Both reads are
the bracketed `RUN STATE agent-start-clock` block, now inside each run template, so a running
supervisor still certifies the upgrade. The 3 s window is unchanged.

The clock is still `date +%s` rather than the shell's `SECONDS`: several tests pin the
agent's run time with a `date` stand-in, and that pin is how they keep an agent inside the
startup guard on any host.

Every engine starts through `run_agent`, so this one change covers Claude, Codex, Pi and
Antigravity. A search for other run-time clocks found only the loop-start `start_ts`, used as
a fallback when no agent ran.

In the test, the sinks case now waits with the harness's load-scaled `wait_for_exit()` and
pins the clock with a frozen `date +%s` stand-in, the pattern
`tests/test_session_watcher_teardown.py` and `tests/test_session_interrupt_shell.py`
already use. Its subject is what the launch log keeps, not the quick-exit decision. Its tmux
stand-in is one interpreter start that reads the pane file itself (1.4 to 1.8 s on that host),
not a shell running `cat`.

## Verification

All on the affected host, one pytest process at a time:

- `test_given_quick_agent_exit_when_session_ends_then_no_interactive_shell_starts`, on the
  virtual clock: on the unfixed code both cases failed with `assert 3 == 1` (run with
  `--timeout=1200`, since three restarts outlast the 300 s default there); with the fix both
  pass.
- The sinks test: 3 of 3 cases pass. Before its changes, all three timed out at 30 s; with
  only the wait fixed, all three failed for the missing output line.

## Lessons Learned

- A run-time clock for a child process starts at the fork. The earlier fix moved the clock
  "just before" the fork, and the program starts still between them were each worth most of
  a second on a scanned host.
- A test that waits on a real process takes its deadline from the harness, never a literal.
  The literal 30 s was the one wait in the module that `AI_CLI_TEST_PROCESS_WAIT_SECONDS`
  could not raise.

<!-- /doc:region name="summary" -->
