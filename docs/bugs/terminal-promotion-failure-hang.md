---
title: "A terminal foreground-promotion failure can leave a session supervisor waiting forever"
category: bugs
tags: [session, tmux, terminal, process-group, signals, remote]
status: fixed
severity: P0
template_version: "bug-1.0.0"
related_docs:
  - docs/bugs/ai-cli-2139-session-exit-leaves-stopped-process.md
  - docs/bugs/supervisor-direct-signal-contract.md
---

# A terminal foreground-promotion failure can leave a session supervisor waiting forever

## Symptoms

Two independent remote sessions displayed no application output, ignored repeated
Ctrl+C, and eventually printed:

```text
ai-cli: could not promote child process group to terminal foreground
```

Both sessions had to be removed from the remote tmux server. The pane captures
are the only preserved launch evidence; per-launch logging was not available.

## Environment and reproduction

The report came from a macOS client connected to a Linux tmux server over a
remote terminal transport. The live incident evidence is preserved in
[`app-jpnd-2026-09-21-live-linux-repro.txt`](app-jpnd-2026-09-21-live-linux-repro.txt).

The generated supervisor creates a terminal-backed child wrapper that:

1. creates its own process group;
2. writes its readiness file; and
3. stops itself with `SIGSTOP` until the supervisor makes that group the
   terminal foreground group and sends `SIGCONT`.

The local macOS environment can prove the stopped-process rule directly:

```text
SIGTERM sent to a SIGSTOPped child -> child still running
SIGCONT sent afterward               -> child exits with its queued SIGTERM
```

It cannot reproduce the reported session failure faithfully. The remote host
name is unavailable from this sandbox, and no local Linux container runtime is
running. A focused macOS pty experiment ran the generated supervisor with a pty
that was a terminal but not its controlling terminal. Its real `tcsetpgrp` call
failed and emitted the expected diagnostic after the child reached readiness,
but the macOS zsh supervisor exited rather than blocking in its child wait.
That platform difference means the experiment cannot be retained as a RED
regression for the Linux hang.

## Root cause analysis

The current source has this causal path when foreground promotion itself fails:

```text
tcsetpgrp repeatedly fails after the child wrapper SIGSTOPs
  -> _supervisor_promote_child returns failure
  -> the supervisor sends SIGTERM to the stopped wrapper
  -> the wrapper retains SIGTERM until SIGCONT
  -> _supervisor_wait_for_child waits for that wrapper indefinitely
  -> the pane shows the promotion error and does not return to its shell
```

`src/ai_cli/session_script.py` sends only `SIGTERM` on that path. This is the
same stopped-process rule established in
[`ai-cli-2139-session-exit-leaves-stopped-process.md`](ai-cli-2139-session-exit-leaves-stopped-process.md),
where a stopped process demonstrably retained `SIGTERM` until continued.

The current direct-supervisor `SIGINT` contract records interrupts without
relaying them. While the failed promotion leaves the supervisor in the terminal
foreground group, this explains why additional Ctrl+C input does not provide an
escape while the supervisor is in the retry or wait path. It does not establish
why `tcsetpgrp` failed in the first place.

### Hypothesis ledger

| Hypothesis | Check | Result |
|---|---|---|
| A stopped wrapper retains the failure-path `SIGTERM`, so the supervisor waits forever | Read the generated supervisor and run a real stopped-child signal experiment | Supported; the source has no `SIGCONT` before its wait, and the stopped child remained alive until continued |
| Earlier `SIGTTOU` handling regressed | Read both `tcsetpgrp` call sites and their Python helpers | Rejected for the known prior mechanism; both calls ignore `SIGTTOU` |
| The double-Ctrl+C escape should terminate the stuck supervisor | Read the current supervisor signal contract | Rejected; direct supervisor `SIGINT` is intentionally record-only |
| Two launches share child readiness or terminal process-group state | Inspect generated paths and terminal ownership | Rejected as the direct mechanism: each session creates a distinct readiness file and has its own tmux pane terminal |
| Concurrent transport setup causes `tcsetpgrp` to fail | Need a preserved Linux trace or live concurrent reproduction | Unconfirmed; it may be the trigger, but it does not explain the post-error indefinite wait |

## Scope of fix

**Fixed 2026-09-22.** `_supervisor_promote_child`'s failure branch in
`src/ai_cli/session_script.py` now sends `kill -CONT -"$_child_pid"` (the whole
process group) immediately after the existing `kill -TERM`, so the stopped
child wakes and actually processes its queued terminate signal instead of
leaving `_supervisor_wait_for_child`'s `wait` blocked forever.

## Linux RED/GREEN regression (2026-09-22)

`tests/test_stale_session_reaper.py::test_given_noncontrolling_terminal_when_promotion_fails_then_supervisor_exits_and_child_dies`
reproduces the failure without tmux, SSH, or mocking `tcsetpgrp`, run live on a
real Linux host (Fedora, kernel 7.2.5):

- A real pty is opened, and a throwaway `bash` "owner" process is started as
  its own session leader on that pty first and left running. A plain
  `O_NOCTTY`-opened fd handed to an unrelated session leader turned out
  **not** to be sufficient on its own -- an interactive-capable shell that is
  itself a fresh session leader auto-claims any valid tty the moment it
  starts, regardless of how an ancestor process opened the fd. Giving the
  terminal to a different session *first* is what makes the later
  `tcsetpgrp` call fail deterministically (ENOTTY), matching the production
  failure mode.
- The generated supervisor's retry bound is reduced from 3000 to 20
  iterations in the test harness only (`fast_promotion_retry=True`), so the
  now-guaranteed-to-fail cleanup branch is reached in ~0.2s instead of 30s.
- Before the fix: the test failed by timing out (`pytest.fail` after a 10s
  `communicate()` deadline) on both bash and zsh-generated `_session_shell`
  bodies run under a bash-interpreted supervisor; the promotion error printed
  but the supervisor never exited. Under a zsh-interpreted supervisor the
  test already passed even before the fix -- zsh's `wait` builtin returns
  differently for a stopped child than bash's, so only the bash path
  exhibited the indefinite hang (both remain covered by the fix, which is a
  no-op once the child has already exited).
- After the fix: both parametrized shells (`bash`, `zsh`) pass in under 2s,
  asserting the exact promotion error is emitted and the supervisor exits
  with status 1.
- The independent stopped-process mechanism (`SIGTERM` alone -> no effect;
  `SIGCONT` afterward -> child exits with the queued `SIGTERM`) was also
  re-confirmed directly against this same Linux host before writing the fix.

## Follow-up: the retry budget counted attempts, not time (AI-CLI-ozid, 2026-10-19)

The regression above later timed out on loaded machines, sometimes with nothing on
stderr. A timed-out run also left its child running: one was found under PID 1 five
days later, still in the test child body's `sleep 0.05` loop.

Two causes, both reproduced on macOS:

- **The hang.** `_supervisor_promote_child` bounded its retries by counting attempts
  and assumed each costs its 10 ms sleep. Every attempt after the child reports its
  group starts a Python interpreter to call `tcsetpgrp`. On an unloaded macOS host 20
  attempts took 27.6 s, about 1.4 s each, so the harness's 20-attempt bound ran past
  the test's 60 s deadline under load before the failure message was printed. At that
  rate production's 3000-attempt "30 s" bound would take over an hour. The loop now stops
  on elapsed time (`SECONDS`, a builtin in bash 3.2 and zsh) against
  `_promotion_budget_seconds=30`. The harness shortens that one line to 10 s, stretched
  by the same host-load scale as its other waits, and asserts the line is present, so the
  replace cannot silently stop matching. Its other real-supervisor tests keep 30 s, scaled
  the same way: the budget also covers the child starting an interpreter to report its
  group, and on a loaded host that alone outran an unscaled 30 s.
  `test_given_slow_promotion_attempts_when_promotion_keeps_failing_then_the_supervisor_gives_up_on_time`
  holds each attempt for 2 s. It was red on both shells before the fix (still retrying
  after 30 s, empty stderr) and finishes in 12 to 16 s after it.
- **The leak.** On timeout the test killed only the supervisor. Its child is in a
  process group of its own, parked waiting for a promotion, so it was reparented to init.
  The autouse cleanup then skipped the supervisor as already exited. The test now reaps
  the whole tree with `reap_tree()` from `tests/process_ownership.py`, which reads the
  tree before anything dies. With a forced 8 s timeout, the old teardown left two parked
  child shims under PID 1. The new one left none.

## Follow-up: bash 3.2 dropped a Ctrl+C during a promotion attempt (AI-CLI-oyb7s, 2026-12-01)

A macOS CI shard failed
`test_given_ctrl_c_after_the_child_reports_but_before_promotion_starts_when_supervised_then_it_is_an_interrupt[bash]`
on a change that did not touch the session code. The supervisor reported "could not
promote the session shell's process group" once its whole scaled budget ran out (the test took 40.9 s), so its INT
count never rose above the spawn-time baseline: the press was never counted at all. The
baseline ordering was already correct; the trap never ran.

The cause is in bash 3.2, macOS's `/bin/bash`. Without job control, bash 3.2 replaces its
SIGINT handler while it waits on a foreground command and decides what to do with a
SIGINT received then only once the command ends (`jobs.c`, `wait_for` and
`set_job_status_and_cleanup`). It runs the trap if the command exited normally or died of
SIGINT. It drops the press if the command died of any other signal, and also if the press
lands after the command was reaped but before `wait_for` restores the handler, because the
next `wait_for` clears the flag. bash 5 re-raises a press in that window and runs the trap
in both cases; zsh counts it too. The promotion loop ran each `tcsetpgrp` attempt and each
10 ms sleep in the foreground, and the test's own gap hold ran a foreground `sleep 0.01`,
so a press had a small chance on every iteration of landing in the dropped window.
Measured on Linux with bash 3.2.57 built from source: 2000 SIGINTs sent at 2 ms intervals
to a loop of foreground `/bin/true` were counted 1906 times. A foreground command that
sends SIGINT to its parent and then ends by SIGTERM left the count at 0 on every run under
bash 3.2 and at 1 under bash 5.1 and zsh.

The fix: the promotion loop starts each attempt and each sleep in the background and
collects it with the `wait` builtin, through `_supervisor_run_promotion_step`. A SIGINT
during `wait` always runs the trap, in every shell. A trap ends `wait` early, so the helper
waits again while the step lives, the same pattern as `_supervisor_wait_for_child`. The
attempt reads the terminal from descriptor 9, the copy the supervisor keeps for the exec
wrapper, because zsh gives a background command `/dev/null` on fd 0 even with `<&0`.
The helper sits in a `RUN STATE` bracket and `session_restart._compatible` reads its two
call sites as the foreground commands they replaced, so a supervisor started before this
change still certifies for a restart.

`test_given_ctrl_c_while_a_promotion_attempt_runs_when_the_attempt_ends_by_another_signal_then_it_is_an_interrupt`
runs the generated supervisor on a real pty with a promotion attempt that sends the press
and then ends by SIGTERM. Under bash 3.2 it was red before the fix (promotion failure
after the budget) and is green after; under bash 5 and zsh it passes either way. The
repro is deterministic on any OS with bash 3.2, and Linux CI has no bash 3.2, so its red
case shows only on macOS CI. The existing gap-hold test now collects its sleep with
`wait` too, so its harness cannot drop the press it sends.

## Follow-up: a trapped signal as a step exited wedged bash 5.2's second `wait` (2026-12-06)

A loaded Linux CI shard failed
`test_given_a_child_still_starting_when_ctrl_c_reaches_the_supervisor_then_it_tears_down_its_tmux_session[bash]`
on a 60 s `communicate` timeout, on a change that did not touch the session code, and the
re-run passed. The spawn-time INT baseline was already in place, so this was not the
baseline race the gap-hold test covers.

Reproduced on a Linux dev host by pinning the test to one CPU beside six busy loops: 1 run
in 5 hung, and the supervisor stayed up past the 240 s scaled wait. It was blocked in
`wait4(-1, ..., 0)` with only two children left, the session child (parked in its exec
wrapper, never signalled) and the heartbeat ticker; the promotion step it had been
collecting was gone. A trace added to `_supervisor_run_promotion_step` showed the last
events: the INT trap ran, `wait` on a `sleep 0.01` step returned 130, `kill -0` found the
step gone, and the helper's second `wait` on that step never returned.

The cause is in bash 5.2 (5.2.26 measured). When a child exits just as a trapped signal
interrupts `wait`, bash can lose the child's status and still count it as running. A
later `wait` on it then blocks for as long as any other child lives. With no other child,
`waitpid` fails with `ECHILD` and bash gives up, which is why the earlier note in
`_supervisor_wait_for_child` measured a 255 there rather than a hang. A twelve-line loop
shows it: start a background step that sends a trapped signal to its parent and exits at
once, `wait` on it, and `wait` again if `kill -0` finds it gone. With a long-lived
`sleep 1000 &` sibling, bash 5.2 wedged on iteration 9 with SIGINT and on iteration 0
with SIGWINCH; without the sibling, 3000 iterations ran clean. Load widens the window
because the test's press arrives as a 10 ms sleep step ends. A pane resize can wedge a
supervisor the same way with no press at all.

The fix: `_supervisor_run_promotion_step` waits again only while `kill -0` finds the step
alive, which covers an unreaped zombie. A step that ended inside an interrupted `wait`
keeps that wait's 128+n status. The loop counts that as a failed attempt and retries, and
promoting the same group twice is harmless. `_supervisor_wait_for_child` keeps its second
`wait`, because INT and WINCH are ignored for its whole length and its one trapped
signal, TERM, exits the shell from the trap.

`test_given_ctrl_c_as_a_promotion_step_exits_when_supervised_then_the_supervisor_still_exits`
replaces `sleep` with a stub that sends SIGWINCH to the supervisor and exits at once, for
each of the first 100 sleep steps, and then the press. Promotion attempts fail at once,
so the steps use a fraction of the budget on any host. Before the fix it hung on 6 of 6
runs on an idle host; after it, it passed 6 of 6 in about a second each.

## Verification

- Read the current generated supervisor and prior signal/terminal bug records.
- Confirm the repository working tree was clean before investigation.
- Read the live Linux process evidence: both stopped children had pending
  `SIGTERM`, and both supervisors were blocked in `sigsuspend`.
- Run the direct stopped-child signal experiment: `SIGTERM` alone left the child
  running; `SIGCONT` caused its normal exit.
- Run a real generated-supervisor macOS pty experiment: it emitted the expected
  promotion diagnostic but exited, so it did not reproduce Linux's blocked wait.
- No code or test changes were retained because no valid Linux RED regression
  was available.

## Lessons learned

A child that deliberately stops for terminal handoff needs a cleanup path that
models its stopped state. A successful `kill -TERM` call is not evidence that a
stopped child has exited. Per-launch diagnostics should retain the syscall error
and process-group state so a future incident can distinguish a terminal failure
trigger from the resulting cleanup deadlock.

## Fix log

| Date | Change | Notes |
|---|---|---|
| 2026-09-20 | Investigation recorded | Static causal chain and a real stopped-child signal experiment support the cleanup hypothesis; no production fix because Linux tmux RED evidence is unavailable. |
| 2026-09-21 | Live Linux evidence and macOS pty attempt recorded | Live stopped children had pending `SIGTERM` and Linux supervisors waited in `sigsuspend`. The macOS pty reached the real promotion error but exited, so Iron Gate 5 prevents a production edit until a Linux RED regression is run. |
| 2026-09-22 | Fixed and verified on real Linux (AI-CLI-jpnd) | Built a deterministic non-controlling-pty RED regression, confirmed it hangs on current source, applied a `kill -CONT -"$_child_pid"` fix after the existing `kill -TERM`, re-verified GREEN, reverted-and-reconfirmed RED, then restored the fix. Full test suite run on both Linux (Framework) and macOS shows zero new failures beyond the pre-existing set tracked under `AI-CLI-u3zc`. |
| 2026-10-19 | Retry budget is wall-clock time; timed-out test reaps its tree (AI-CLI-ozid) | The attempt-counted loop cost one interpreter start per attempt. A slow-attempt regression went red before the fix and green after, and a forced timeout no longer leaves a child running. |
| 2026-12-01 | Promotion steps run in the background and are collected with `wait` (AI-CLI-oyb7s) | bash 3.2 dropped a SIGINT that arrived while it waited on a foreground attempt or sleep. A regression whose attempt sends the press and ends by SIGTERM went red on bash 3.2 before the fix and green after. |
| 2026-12-06 | Promotion step never waits on a step that is already gone | bash 5.2 lost the status of a step that exited as a trapped signal interrupted `wait`, and the second `wait` blocked while the session child lived. A regression whose sleep steps send SIGWINCH and then SIGINT as they exit hung 6 of 6 before the fix and passed 6 of 6 after. |
