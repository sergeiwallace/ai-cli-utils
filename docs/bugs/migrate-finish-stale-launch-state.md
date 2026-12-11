---
title: "Session rename finish refuses stale launcher files"
category: bug
tags: [bug, sessions, migration]
status: resolved
source: "Session rename finish regression"
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# Session rename finish refuses stale launcher files

## Founding Ask Coverage

When a rename is pending and the destination session has already launched, finish should
preserve the new launcher files and archive the superseded files under the old name.
Explicit finish and automatic launch-time finish share this behavior. Recovery of other
migration parts and starting a session on the affected host are outside this fix.

**Status** resolved in source

**Severity** P1

**Created** 2026-12-10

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

`ai migrate-session --finish --dry-run` reports “was NOT moved” and “already exists”
for both session metadata and the wrapper. The rename remains partial after launch
with `-P`, and a later launch without the override can refuse to start.

## Environment

A recorded rename has moved the registered worktree. The old session has stopped.
Both names have launcher files in the local state directory.

## Reproduction Steps

1. Interrupt a recorded rename after moving the worktree and before moving the launcher files.
2. Launch the destination name using `-P` so the launcher creates the new metadata and wrapper.
3. Preview `ai migrate-session --finish --dry-run session-1 session-2`. The original
   planner reports both collisions even though the new session owns both destinations.

## Root Cause Analysis

The state planner recognizes a metadata copy left by an interrupted rename when it
matches the renamed source. Launching the destination writes a different recipe and
its generated wrapper. The planner treated that recipe and every occupied wrapper
path as conflicts. The CLI regression reproduces both warnings after the worktree
has already moved, which rules out the worktree move itself as the cause.

## Prior Fix Attempts

The existing interrupted-copy recovery handles matching metadata. The launch override
allows startup while the rename is partial and leaves both old filenames in place.

## Fix

`session_migrate.py` extends launcher-state planning and the existing migration archive.
For a pair recorded in the destination worktree's repository, it checks that the
destination metadata names the expected session and worktree, that regenerating the
wrapper from the recipe matches the installed wrapper byte for byte, and that the old
file predates the destination metadata. A writing run checks the evidence again before
moving each old file directly into the archive and records the archive and retained
paths in the migration ledger. The archive preserves the old bytes if finish is
interrupted after the move. Dry runs report the planned archive.

The caller search found explicit finish, the finish sweep, automatic launch-time finish,
supervisor restart, status, and interrupted migrate-session recovery. They share the
same finish planner. An unproven collision still reports both paths. Reasons include
a mismatched recipe or worktree, a missing or changed companion file, a different
wrapper template, or an old file at least as recent as the destination metadata.

## Verification

The CLI regression reported both original “already exists” warnings before the fix.
After the fix, the four test cases passed their assertions for explicit finish while
the new session is live, automatic finish on launch, and separate metadata and wrapper
conflicts. The tests verify archive contents and ledger entries and check that the
new files keep their bytes, inode and mtime through finish and a repeat.
The local sandbox denied process enumeration in the pytest leak guard at teardown.

## Lessons Learned

A destination file can be evidence that the destination already owns its launcher
state. Verify the worktree and launcher recipe before retiring the source, and keep
both paths visible when the evidence is incomplete.

<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->
<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root_cause" kind="replaceable" -->
<!-- /doc:region name="root_cause" -->

<!-- doc:region name="fix_log" kind="append_only" -->

| Date | Change | Result |
| --- | --- | --- |
| 2026-12-10 | Extend finish to archive proven stale launcher files | Verified finish keeps the destination artifacts. |

<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->
<!-- /doc:region name="appendix_evidence" -->
