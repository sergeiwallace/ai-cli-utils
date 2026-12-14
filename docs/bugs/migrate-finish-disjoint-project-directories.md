---
title: "Launch-time migration refuses disjoint project directories"
category: bug
tags: [bug, sessions, migration]
status: resolved
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# Launch-time migration refuses disjoint project directories

## Founding Ask Coverage

The reported launch was expected to finish a recorded migration automatically and start the
session. The code change covers that path and explicit finish. The launch regression stops at
the engine startup boundary in a fixture checkout. Deployment and relaunch are separate.

**Status:** resolved in source

**Severity:** P1

**Created:** 2026-12-10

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

The destination host logs “migration old-session -> new-session: finishing” and refuses
to launch with “both project directories exist” even when the directories share no entry names.

## Environment

The source project directory held an archived `<uuid>.jsonl.zst` transcript, its sidecar
directory and `memory/`. The destination held a different `<uuid>.jsonl` and its sidecar
directory. The old worktree was registered inside the new worktree.

## Reproduction Steps

1. In a temporary repository, register the old and new worktrees at the same tip. Record the
   migration and pass the existing new directory directly to Git as the old worktree's move
   destination. Git nests the old worktree inside it.
2. Create the two project directories with the disjoint contents above under a temporary home.
3. Launch the destination session through the remote launch path. At the baseline the exit code
   is 78 and the launcher never reaches startup.

## Root Cause Analysis

| Hypothesis | Discriminating check | Result |
| --- | --- | --- |
| Launch skipped automatic finish | Inspect the fixture's launch output | “finishing” appeared before the error. |
| The nested registration caused the refusal | Compare existing nested-worktree CLI tests and the disjoint fixture | Clean nested recovery already worked. The project-directory preflight refused after planning recovery. |
| The histories had a same-name conflict | Enumerate both project directories in the fixture | Their entry names were disjoint. |
| Finish only recognized empty or wholly identical directories | Trace `finish_session` to `plan_home` | Any other pair triggered the same blanket refusal, before the planned writes. |

## Prior Fix Attempts

| Date | Change | Outcome |
| --- | --- | --- |
| Before this fix | Recover an empty or byte-identical project directory | History was preserved in those layouts. Disjoint nonempty histories still refused. |

## Fix

`session_migrate_resume.py` owns the project-directory finish plan. It inventories both sides
before applying any changes. Disjoint entries move into the destination. For byte-identical
collisions the destination entry stays in place and the source copy goes to the migration archive.
For a colliding append-only series, the plan uses the existing adoption classifier and concatenator
from `session_adopt.py` to put the earlier records first. Shared `history/` and `logs/` directories
are inspected for those series. Other differing same-name entries cause a refusal naming both
paths. No project-directory actions run after that preflight refusal.

`session_migrate.py` consumes the plan and scans the retained entries from both directories for
dependent record rewrites. The caller search found explicit finish, launch preflight, supervisor
restart, the finish sweep, status verification and interrupted migration recovery reaching the
same finish code. Fresh migration has its own occupied-target refusal before moving the slot.

The worktree call search found slot and agent migration sharing the destination guard in
`worktree_move.py`. The launcher's separate branch relocation checks that its destination can
be cleared, and the adoption recovery command is an instruction printed for manual use.
The existing nested-worktree repair in `plan_home` recovers a clean checkout when branch
recovery can prove its tip. Dirty, locked or incompatible checkouts still require intervention.

The fix is contained within migration planning and the existing series classifier. It adds no
dependency, public API or cross-repository change. A test that runs the launch and verifies the
finished ledger row prevents this class of blanket refusal from resurfacing unnoticed.

## Verification

- The three regression cases in `tests/test_remote_migration_collision.py` failed on the
  baseline for the blanket refusal or its imprecise diagnostic. After the fix all three
  assertions passed, including the launch reaching startup after clean nested recovery.
- The conflict fixture verifies both directory snapshots and directory timestamps. The launch
  fixture checks that a second launch preserves the destination transcript's inode and mtime.
- `uv run ruff check src/ tests/` and `uv run ruff format --check src/ tests/` passed.
- The sandbox denied process enumeration in pytest's leak guard on both the baseline and the
  patched tree. The full pytest command requires an environment where that guard can run.

## Lessons Learned

Directory existence alone says little about which data would collide. Preflight needs to
identify the exact conflicting entry before any move, and the launch test needs to exercise
both the real filesystem transition and the finished ledger.

<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->
<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root_cause" kind="replaceable" -->
<!-- /doc:region name="root_cause" -->

<!-- doc:region name="fix_log" kind="append_only" -->

| Date | Change | Result |
| --- | --- | --- |
| 2026-12-10 | Extend the finish preflight to plan entry-level moves | The formerly refusing launch reached startup in the fixture. |

<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->
<!-- /doc:region name="appendix_evidence" -->
