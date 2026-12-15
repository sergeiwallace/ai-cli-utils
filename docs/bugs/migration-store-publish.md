---
title: "Issue-store publication leaves session migration unfinished"
category: bug
tags: [bug, sessions, migration, launch, beads]
status: resolved
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# Issue-store publication leaves session migration unfinished

## Founding Ask Coverage

A launch should finish a recorded migration and start the renamed session when
its remaining work can be completed automatically. The existing project-directory
merge handles disjoint entries. This fix resolves the issue-store publish step
once local re-keying is complete.

**Status:** resolved

**Severity:** P0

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

A finish ran a publisher after reporting zero updates. The archived remote
rejected the push and the publisher exited 6. The migration remained partial,
and spinner frames inflated its error message. A partial migration with only
Beads work left can start the session with a warning while remaining unfinished.

## Environment

A recorded session migration with local Beads stores and a configured publisher.
The affected publish path is shared by explicit migrations and launch-time finish.

## Reproduction Steps

1. Give `old-session` an issue and have another holder take it just before the
   migration's guarded update. The migration attempts to publish that store.
2. Configure a publisher to return a read-only error and progress frames after
   a real re-key. The command exits 1 even though the local store has converged.
3. Start `new-session` with publication pending from an earlier attempt. The
   launch retries the publisher and leaves the migration unverified.

## Root Cause Analysis

The store loop selected work from a preflight plan and published after any
attempt, including an assignee race that made no local changes. The issue journal
recognized successful publication as the sole resolution. The publisher treated
all nonzero exits as retryable and flattened terminal progress into its error.
The launcher already ran the finish, so a missing automatic invocation did not
explain the pending ledger.

## Prior Fix Attempts

An earlier patch implemented this policy before publishing gained its
convergence loop. This revision keeps the loop and its retry behavior. The
CLI reproduction uses a fake issue store and publisher.

## Fix

- `session_migrate.py` owns issue-store planning and publication. It calls the
  publisher for local updates, completed comments, and unresolved prior
  publication. A read-only remote is recorded in the existing issue journal
  after checking local convergence. The convergence loop can still re-key
  issues filed during the publish. Other failures keep their retry intent.
- The planner reuses the fleet manifest reader in `copier_update.py` for both
  archived repositories and retired stores. It applies the exclusion to stores
  found on disk and stores carried forward by the journal.
- The migration's shared diagnostic helper removes spinner frames and ANSI
  sequences, redacts known credential formats, and caps output at 1,000
  characters. Launch and restart use it for finish exceptions.
- Searching for `_plan_beads` and `_apply_beads` found initial migration,
  finish, leftover cleanup, Beads-only repair, and both adoption paths. All use
  the same planner and publisher. Launch, recipe replay, and supervisor restart
  share the finish and verification path. An empty re-plan records a verified
  finish, and the launch log records the publish outcome and completion.

## Verification

The fake-publisher CLI tests in [test_session_migrate_publish.py](../../tests/test_session_migrate_publish.py)
were run against the original implementation. They observed publishing after a
lost assignee race, touching stores named by the manifest, blocking on read-only
and forbidden remotes, printing spinner frames, and launching without a verified
finish. They also cover a peer filing during an archived publish and a previously
resolved issue that needs publication again. The malformed manifest control
continues to process both stores.

All 11 publisher cases passed their assertions. The launch case checks the
verified ledger row before the session launcher is called. The existing
disjoint-directory launch case also passed its assertions. The sandbox denies
process enumeration during the test runner's leak check, including on the
base revision. Lint, formatting, type checking, and the comment ratchet passed.

## Lessons Learned

Keep local convergence and the remote publish outcome distinct. Store the
resolution beside the retry intent so a subsequent launch can verify the pair
without treating an expected remote refusal as unfinished work.

<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->

<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root_cause" kind="replaceable" -->

<!-- /doc:region name="root_cause" -->

<!-- doc:region name="fix_log" kind="append_only" -->

### Store publication resolution

Record the outcome in the issue journal and reuse the existing launch finish.

<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->

<!-- /doc:region name="appendix_evidence" -->
BROKEN against the original implementation. They observed publishing after a
were run against the original implementation. They observed publishing after a
