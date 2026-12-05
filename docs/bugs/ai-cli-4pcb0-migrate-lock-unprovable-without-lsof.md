---
title: "migrate-session leaves every resume lock in place on a Linux host without lsof"
category: bug
tags: [bug, sessions, migration, resume, locks, linux]
status: resolved
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# migrate-session leaves every resume lock in place on a Linux host without lsof

## Founding Ask Coverage

The ask: on Linux without `lsof`, prove each resume lock held or stale with a read-only
probe, keep the `lsof` path where `lsof` exists, keep Windows unprovable, and count
unreadable process entries as possible holders whenever a holder could hide in them.
All of it is covered.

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

`ai migrate-session` warned once per lock:

```text
resume lock .../pollers/<old>__<id>.lock left in place: this platform cannot prove whether a
process still holds it, and re-keying a stale lock would block the new key
```

One real migration left 35 old-name lock files under `~/.claude/resume/{attempts,
wake-attempts,pollers,launch}/`. `flock -n` on each succeeded, so none was held. Every one
of them should have been removed as stale.

## Environment

Linux with no `lsof` on PATH and no way to install it (no root). Windows behaves the same
way, by design.

## Reproduction Steps

1. On a Linux host, make sure `command -v lsof` prints nothing.
2. Leave a lock file under `~/.claude/resume/pollers/` named for the old session key, with
   no process holding it.
3. Run `ai migrate-session OLD NEW`. The lock is reported `unprovable-lock` and stays.

`tests/test_session_adopt.py` rebuilds this through `migrate_resume_artifacts` with
`shutil.which` returning None and a fake `/proc` tree.

## Root Cause Analysis

`_lock_state` had one probe, `lsof -t`. When `shutil.which("lsof")` returned None it
returned `"unprovable"` straight away. It made no distinction between Windows, where no
probe exists, and Linux, where `/proc` answers the same question. The caller then planned
`unprovable-lock` for every lock, which leaves the file neither migrated nor deleted.

## Prior Fix Attempts

None.

## Fix

On Linux without `lsof`, `_lock_state` now classifies the lock from `/proc`. It reads only
and never takes the lock, because even a brief `flock` could make a poller that is starting
at that moment fail its own non-blocking acquire.

- `/proc/<pid>/fd` across every process whose fd table can be listed: a link naming the
  lock's path whose target has the lock's device and inode proves it held. This is the
  open handle `lsof` reports.
- `/proc/locks`: a row with the lock's device and inode proves it held, whoever owns it.

An fd table that cannot be listed belongs to another user or to a non-dumpable process of
the same user (such as `sshd-session`). Such a process could hold the lock, so it counts as
a possible holder. The answer is then `"unprovable"`, unless `/proc/locks` covers it. In the
host's own pid namespace, which `NSpid` in `/proc/self/status` shows as a single value,
`/proc/locks` lists every lock on the machine, including a hidden process's. In a nested
namespace the kernel leaves out locks whose owner it cannot name, so a hidden fd table
there, or an unreadable `/proc/locks`, gives `"unprovable"`. A hidden process that has the
file open but not locked is not counted, because pollers coordinate through the lock, not
through the open file.

One `/proc` pass is shared by every lock a migration probes. Probed one at a time, the 877
lock files on the measuring host took about 80 s (0.09 s each). With the shared pass they
took 2.4 s.

The `lsof` path is unchanged where `lsof` is on PATH. Windows, and a host with no `/proc`,
still answer `"unprovable"`.

## Verification

New tests in `tests/test_session_adopt.py` run `migrate_resume_artifacts` with no `lsof`
and a fake `/proc`:

- the lock open in a readable fd table is held and follows the new key;
- a hidden process's `flock` listed in `/proc/locks` is held;
- no holder anywhere, with a hidden fd table in the host's pid namespace, is stale and
  removed (the reported defect; this failed before the fix with `unprovable-lock`);
- a hidden fd table in a nested pid namespace, or with no `/proc/locks`, is unprovable and
  left alone;
- no `/proc`, and Windows, are unprovable.

Each test fails when the check it names is removed (fd scan, `/proc/locks`, hidden-table
rule, pid-namespace check, platform check).

On a Linux host without `lsof`, the real probe classified a child process's `flock` as held,
a file open in the calling process as held, the same files as stale once released, and all
877 real leftover lock files as stale, which agrees with `flock -n`.

## Lessons Learned

- An absent tool is not an absent answer. Before declaring a fact unprovable, check
  whether the platform exposes it another way.

<!-- /doc:region name="summary" -->
