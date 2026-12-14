---
title: "A timed-out name-registry git call leaves git's children running"
category: bugs
tags: [bug, name-registry, git, subprocess, process-tree]
status: fix-in-review
severity: P2
---

# A timed-out name-registry git call leaves git's children running

**Status:** fix-in-review

**Severity:** P2 (each timed-out fetch or push leaks processes that keep running until they end by themselves)

**Created:** 2026-12-05

## Symptoms

A shared name-registry fetch or push that hits its timeout returns
`RegistryUnreachableError`, and the launch falls back to its offline path, but processes
git started keep running. Two of them were left behind by
`tests/test_launch_retry_policy.py`: the shell git runs a remote's upload-pack through,
and the upload-pack stub under it. A real hung upload-pack, ssh session or credential
helper outlives the launch in the same way.

## Causal mechanism

`FleetRegistry._git` ran git with `subprocess.run(..., timeout=...)`. On a timeout
`subprocess.run` kills the one process it started, git, and returns. Git is usually
waiting on a child of its own when it times out. For a local remote that is
`sh -c '<uploadpack>'` and the program under it; for an ssh remote it is ssh. Killing
git orphans that child, which goes on running.

Reproduced at the base commit by
`test_given_a_hung_upload_pack_when_the_fetch_times_out_then_no_process_git_started_outlives_the_call`:
a remote whose upload-pack never answers and ignores its closed stdin writes into a file
while it runs. After the fetch returned, the file still grew (`161 == 112` bytes over 1 s).

## Fix

`ai_cli.bounded_run.run` replaces `subprocess.run` in `FleetRegistry._git`. It has the
same contract (captured output, no check, `subprocess.TimeoutExpired` on a timeout). On a
timeout it lists every descendant of the command with psutil while the command is still
alive to anchor the tree, kills all of them, and waits for them to end before it raises.
psutil reads the tree the same way on Linux, macOS and Windows. The command keeps the
caller's process group and session, so an ssh passphrase prompt and a Ctrl+C reach it as
before.

`bounded_run.run` is the shared helper for any other `subprocess.run(timeout=...)` call
whose program starts children of its own.

### Follow-up: a SIGKILL left git's ref locks behind

Killing the tree with SIGKILL gave git no chance to clean up. A fetch killed while it was
updating refs left `refs/remotes/<remote>/<branch>.lock` in place, and every later fetch on
that checkout then failed with `cannot lock ref`. It was seen on a slow macOS host, where a
`sync-names` policy fetch routinely ran past its 60 s bound. Off Windows, `kill_tree` now sends
SIGTERM to the tree first. Git answers SIGTERM by deleting the lock files it holds. Anything
still running two seconds later is killed. On Windows a terminate is already a hard kill, so
nothing changes there.

`tests/test_bounded_run.py` holds a real ref lock in `git update-ref --stdin` past the bound
and checks that no `*.lock` is left. It fails at the base commit and passes with the fix.

## Regression tests

- `tests/test_name_registry.py::test_given_a_hung_upload_pack_when_the_fetch_times_out_then_no_process_git_started_outlives_the_call`
  drives the real `GitRegistry.snapshot()` against a real git remote whose upload-pack
  hangs. It fails at the base commit and passes with the fix.
