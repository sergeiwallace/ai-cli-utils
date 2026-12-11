---
title: "A stalled CI test shard waited out its job cap and named nothing"
category: bug
tags: [bug, ci, pytest, xdist, timeout]
status: fixed
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# A stalled CI test shard waited out its job cap and named nothing

**Status:** fixed. A stalled shard now ends at its lane's deadline with every process's stacks, a summary and a JUnit
report, and a crashed worker's test is named as soon as xdist reports it. What stalled the measured run is not proved.

**Severity:** P2. One shard burned 34 minutes of a macOS runner and gave no lead; a re-run passed.

**Created:** 2026-12-11

## Summary

Run 48740827460, attempt 1, `test-macos (shard 3/5)`: an xdist worker died about three minutes in
(`[gw2] node down: Not properly terminated`, then one `F`). Progress reached `[ 99%]` at 08:11:19Z, and nothing more
was written until GitHub cancelled the job at its 45-minute cap at 08:45:00Z. pytest never printed its summary, where
xdist names a crashed worker's test, and never wrote `junit.xml`. The same shard on the same commit passed in 6 min 35 s
on a re-run.

<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->

## Reproduction

Each case was run with pytest 9.1.1, pytest-xdist 3.8.0 and pytest-timeout 2.4.0, over a small suite with `-n 2`:

| Case | What the log showed |
|---|---|
| A test hangs past pytest-timeout's thread-method bound | `[gw1] node down: Not properly terminated`, then `F`. No stack at all. |
| The same test with `faulthandler_timeout` below the timeout bound | faulthandler's stacks, on stderr |
| A worker blocks in `pytest_sessionfinish` | every test's dot, then nothing until killed: no `[100%]`, no summary |
| A worker leaves a non-daemon thread or a blocking `atexit` handler | the run ends about 10 s late (xdist's node teardown) |
| A test calls `os._exit` every time it runs, `--dist loadgroup` | two `node down` lines, then nothing until killed |

<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root-cause" kind="replaceable" -->

## Root cause

Three gaps combined.

1. pytest-timeout's thread method writes its stacks through the worker's terminal writer, and an xdist worker's stdout
   is `/dev/null`. A timeout kill in a worker therefore looks exactly like any other silent death. So the `node down`
   line at 08:03:18Z does not rule out a timeout kill of a test carrying its own shorter `timeout` mark, and it does not
   prove one. It could also be a SIGKILL or an `os._exit`; a segfault and the repository's memory guard would both
   have written to stderr, and neither did.
2. Nothing bounded the session as a whole. pytest-timeout and `faulthandler_timeout` are armed only around one test's
   setup, call and teardown. A worker stuck after its last test, in `pytest_sessionfinish`, holds the controller in
   `DSession.loop_once` forever, and pytest-timeout's own `--session-timeout` is checked only between tests.
3. xdist reports the crashed test only in the final summary, which a cancelled job never reaches.

The job log shows a line only once it ends, so the last progress line, which never ended, was never shown. The stall
began during that line's tests or after them.

What the measured stall was is not proved. It began after the `[ 99%]` line and lasted 34 minutes with no second
`node down`, so no test was killed by the 300 s bound, and faulthandler's 600 s per-test dump, which does reach the log
from a worker, printed nothing. That rules out a test body, its fixtures and session-fixture teardown, all of which run
inside a test's protocol. It also rules out anything after a worker reports `workerfinished`, which xdist bounds at
10 s. What is left is a worker blocked in `pytest_sessionfinish` (the root conftest's leak sweeps run there on every
worker), the controller's own `pytest_sessionfinish`, or the controller waiting on the xdist scheduler. The new
deadline's stacks will tell these apart the next time it happens.

<!-- /doc:region name="root-cause" -->

<!-- doc:region name="fix" kind="replaceable" -->

## Fix

`pytest_session_deadline.py`, a repository-root plugin that each CI test shard loads with
`-p pytest_session_deadline --session-deadlines=config/ci-session-deadlines.toml`:

- A deadline per lane, read from the table. At the deadline every worker writes the test it is running, or the last one
  it ran, and all its threads' stacks to stderr. The controller then writes its own stacks and interrupts the main
  thread with SIGINT (`signal.pthread_kill` where it exists, `signal.raise_signal` on Windows). pytest stops the usual
  way: xdist tears down its workers, the summary is printed and `junit.xml` is written. If the run has not ended
  `grace_seconds` later, the controller dumps again and exits with status 2.
- Each process writes to the descriptor behind `sys.stderr`, not fd 2. On Windows, execnet points a worker's fd 2 at
  `NUL` and keeps the inherited stderr only as a copy behind `sys.stderr`; the first Windows run of the test showed the
  controller's stacks and none of the workers'.
- A `pytest_handlecrashitem` hook writes `[gwN] crashed while running <test id>` the moment xdist reports the crash.

Owning module: the new plugin, since no existing plugin bounds a session; it extends the xdist and pytest hooks the
other root plugins use. The caller search covered every workflow step that runs pytest (`grep -n "pytest" .github/workflows/*.yml`):
the three shard steps load it, and the lint job's `--collect-only` runs no tests. `tests/test_ci_session_deadline_contract.py`
checks that each shard step loads the table and that each lane's deadline, its grace and five minutes of setup fit in
that job's `timeout-minutes` (GitHub's 360 when a job sets none).

A pytest-timeout kill inside a worker printed no stack at first, because that output went to the worker's discarded
stdout. The plugin now sets a worker's thread-method timer itself, through pytest-timeout's `pytest_timeout_set_timer`
hook. On expiry it suspends pytest's capture, points pytest-timeout's terminal writer at the worker's stderr and runs
pytest-timeout's own report, so the `Timeout` banner and every thread's stack reach the job log above the crash line.

<!-- /doc:region name="fix" -->

<!-- doc:region name="verification" kind="replaceable" -->

## Verification

`tests/test_pytest_session_deadline.py` runs real pytest sessions with the repository's addopts over tiny suites:

- a worker that dies mid-test: a second test, still running, waits until the log names the crashed test, so the line
  is shown to arrive while the run goes on;
- a worker stuck in `pytest_sessionfinish`: the run ends within the deadline and grace, the log names the last test and
  shows the stuck frame, and the summary and `junit.xml` are written;
- a controller that swallows the interrupt: the run exits with status 2 after the grace, with the stuck frame dumped
  twice.

All three fail with the plugin's behaviour removed: the first times out waiting for the crash line, the other two run
into their subprocess timeouts.

<!-- /doc:region name="verification" -->
