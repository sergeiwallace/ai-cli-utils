---
title: "A migration ends NOT converged when a peer files on the old name mid-run"
category: bug
tags: [bug, sessions, migration, beads]
status: resolved
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# A migration ends NOT converged when a peer files on the old name mid-run

## Founding Ask Coverage

`N/A`: requested through a relayed summary, not a recorded founding ask. The ask as relayed:
fix the defects `ai migrate-session OLD NEW -y` hit so a session is fully migrated.

**Status:** resolved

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

A writing run read a Beads store, then a peer on another host filed three issues assigned to
OLD before the run published. The run published, its post-publish read found the three, and
it ended with `beads store <path> was published but still holds <ids> on OLD: NOT converged`
and exit 1. A later `--finish` re-keyed them and verified.

## Environment

Any host whose Beads store is shared with sessions on other hosts and has a configured
publish command (`migrate-session-publish.d/beads.toml`).

## Reproduction Steps

1. Configure a publish command for a store holding issues on OLD.
2. Have another writer file a new issue on OLD after the run's plan read the store and before
   its post-publish read.
3. Run `ai migrate-session OLD NEW -y`: it exits 1 with `NOT converged`.

## Root Cause Analysis

`_publish_store` in `src/ai_cli/session_migrate.py` published once, re-read the store and
turned any issue still on OLD into the `NOT converged` warning. The re-key worked only from
the list the plan read before any write, so an issue filed after that read could never be
re-keyed by the same run, however long the run had left.

## Prior Fix Attempts

None.

## Fix

`_publish_store` now separates the issues the post-publish read finds into ones this run
already tried to re-key and newcomers. When every issue left is a newcomer, it records them
in the issue journal, re-keys and comments them through `_rekey_store`, and publishes again,
up to `PUBLISH_CONVERGE_ROUNDS` (3) more rounds. A peer's burst of filings lands within a
round or two; a store still gaining issues after three rounds is being written steadily, and
a later `--finish` re-keys what it holds then. An issue the run re-keyed that is back on OLD
(a pull reverted it) still fails at once, since re-keying it again would fight the other
writer. A store that converges on its first publish gets no extra round. The command run
itself moved to `_run_publish`. Every caller of `_apply_beads` (`migrate-session`,
`--finish`, `--beads-only`, `adopt-session` renames and the adopt migration) gets the rounds.

## Verification

- [x] `tests/test_session_migrate.py`, through `ai migrate-session -y`, with a fake publish
  command that files `PEER-<n>` on OLD as a peer would:
  - `test_given_a_peer_filing_on_old_during_the_publish_when_migrated_then_the_newcomer_is_re_keyed_and_published`
  - `test_given_a_peer_filing_on_old_at_every_publish_when_migrated_then_the_run_stops_at_the_bound_and_names_finish`
  - `test_given_a_published_store_still_holding_an_issue_on_old_when_migrated_then_the_run_exits_1`
    now also checks one publish only
  - `test_given_a_publish_command_when_migrated_then_it_runs_once_per_changed_store_after_the_re_key`
    checks a converged store is published once

  Both new tests fail before the fix and pass after it.

## Lessons Learned

A re-read after a write that only reports is a check, not a convergence loop. When other
writers share the store, the run has to act on what the re-read finds, within a bound.

<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->

<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root_cause" kind="replaceable" -->

<!-- /doc:region name="root_cause" -->

<!-- doc:region name="fix_log" kind="append_only" -->

<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->

<!-- /doc:region name="appendix_evidence" -->
