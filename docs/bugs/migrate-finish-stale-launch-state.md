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
For a session variant that has only a wrapper, the same warning can occur for the
wrapper alone.

## Environment

A recorded rename has moved the registered worktree. The old session has stopped.
Both names have launcher files in the local state directory. A session variant may
have a wrapper without a separate metadata file.

## Reproduction Steps

1. Interrupt a recorded rename after moving the worktree and before moving the launcher files.
2. Launch the destination name using `-P` so the launcher creates the new metadata and wrapper.
3. Preview `ai migrate-session --finish --dry-run session-1 session-2` after a tool
   upgrade that changed the wrapper template. The previous planner reports both
   collisions even when the new wrapper and metadata identify the same launch.

## Root Cause Analysis

The planner originally treated the new launch recipe and occupied wrapper path as
conflicts. The first fix accepted them when the running version could regenerate
the wrapper byte for byte. A different template or interpreter path then caused
both conflicts to return even though the stored launch identity still matched.
4. With a wrapper-only variant, the planner reported a wrapper collision although
   the new wrapper carried the launch identity and no metadata file existed.

The wrapper-only case failed because the check required a metadata file. The fix reads
the identity embedded in the wrapper's `ai sessions _begin` command instead.

## Prior Fix Attempts

The existing interrupted-copy recovery handles matching metadata. The launch override
allows startup while the rename is partial and leaves both old filenames in place.

## Fix

`session_migrate.py` extends launcher-state planning and the existing migration archive.
For a recorded pair, finish checks that both destination files are regular,
non-symlink files. The metadata must describe a non-probe launch, name the
destination session and worktree, and resolve to that worktree. The wrapper must
name the destination session, have a modification time at least as recent as the
metadata, and carry `--launch-metadata` JSON with the same `session`, `ai_name`
and `worktree_dir`. Each old file must predate the destination metadata. A
writing run checks this evidence again before moving each old file directly into
the archive and records the archive and retained paths in the migration ledger.
Dry runs report the planned archive.

When the destination metadata path is absent, the same check uses the wrapper's
embedded session name, worktree name, and resolved worktree path. The wrapper's
modification time must be newer than the old wrapper's. When the metadata path
exists, the metadata and regenerated wrapper must still pass their original checks.

The caller search found explicit finish, the finish sweep, automatic launch-time finish,
supervisor restart, status, and interrupted migrate-session recovery. They share the
same finish planner and archive-time check. Normal migration still uses the
generator when it must rebuild a moved wrapper. An unproven collision still
reports both paths. This includes missing or mismatched launch metadata, or an old
file at least as recent as the destination metadata. The order in which a launch
writes the wrapper and the metadata does not matter. A standalone wrapper with no
metadata file is attested by its own embedded identity, using the wrapper's
modification time as the launch time.

## Verification

The CLI regression covers explicit and automatic finish, including a wrapper
with an older interpreter line. It verifies archive contents and ledger entries
and checks that the retained files keep their bytes, inode and mtime through
finish and a repeat. It also checks conflicts for mismatched worktrees and
timestamp ordering. A direct probe of the launch check rejected the older
template before the change and accepted it afterward. Run the CLI coverage with
`pytest tests/test_session_migrate_stale_launch_state.py`.

For the wrapper-only case, a standalone planner reproduction reported `conflict`
before the change. With the change, the matching wrapper is planned for archiving
the source and the wrapper naming a different worktree still reports `conflict`.
The new CLI regression cases cover both outcomes and check that the destination
wrapper keeps its bytes, inode, and modification time. They await a pytest run.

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
| 2026-12-11 | Verify the launch identity embedded in the wrapper | A wrapper from another version can attest the same launch. |
| 2026-12-11 | Read the embedded launch identity from standalone wrappers | The planner archives only the matching case. |

<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->
<!-- /doc:region name="appendix_evidence" -->
