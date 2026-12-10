---
title: "A writing migration plans the pair twice in a row before its first write"
category: bug
tags: [bug, sessions, migration, performance]
status: resolved
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# A writing migration plans the pair twice in a row before its first write

## Founding Ask Coverage

`N/A`: requested through a relayed summary, not a recorded founding ask. The ask as relayed:
fix the defects `ai migrate-session OLD NEW -y` hit so a session is fully migrated.

**Status:** resolved

**Severity:** P2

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

One `ai migrate-session OLD NEW -y` run started several full read-only plan passes, about
eight minutes apart on a loaded host, before the slot moved. Each pass reads every Beads
store, runs every hook's `--dry-run` and probes every resume lock.

## Environment

Any host. The cost of a pass grows with the number of repos, stores and hooks under the
projects dir.

## Reproduction Steps

1. Declare one hook in `migrate-session.d/`.
2. Run `ai migrate-session OLD NEW -y`.
3. Before the slot moves, the hook is called with `--dry-run` three times.

## Root Cause Analysis

Three plans ran before the first write:

1. `cmd_migrate_session` in `src/ai_cli/main.py` made a dry run to show or check the plan.
2. `run` in `src/ai_cli/session_migrate_resume.py` froze its own dry run before writing,
   so a refusal, a hook preflight included, stops the run before anything changes, and so an
   interrupted run can report from that plan.
3. The writing pass (`_start_session` or `finish_session`) plans as it writes.

With `-y` nothing waits between the first two, so the second repeats the first. The automatic
migration at launch and the `--to-name` finish of a recorded migration had the same shape: a
dry run, then `migrate_session`, which froze another. The harness reproduces three hook
preflights before the move; the run that was measured showed five plan starts, and the two
beyond these three were not reproduced.

## Prior Fix Attempts

None.

## Fix

`migrate_session` and `run` take a `preview`: a dry run of the same pair its caller made just
before, with nothing waiting between them. `run` uses it as the frozen plan instead of making
another, and keeps every use of that plan: a live session in it still refuses before any
write, and an interrupted run still reports from it. A preview of another pair, or one that
is not a dry run, is ignored and the run plans as before.

Callers pass it only when no prompt ran between the two calls: `ai migrate-session` with
`-y` (or with a live session that skips the prompt), the automatic migration at launch, and
the `-y` finish of a recorded `--to-name` migration. A confirm prompt can wait for minutes,
so a prompted run still freezes a fresh plan after the answer. `--finish` and `--beads-only`
already planned once before writing and are unchanged. The writing pass still plans as it
writes, and the verify re-plan after the write still runs and still fails a run that leaves
work behind.

## Verification

- [x] `tests/test_session_migrate_hooks.py`, through `ai migrate-session`:
  - `test_given_yes_when_migrated_then_one_preview_and_the_writing_pass_plan_before_the_move`:
    two hook preflights before the move (the frozen preview and the writing pass), then one
    live run and the verify re-plan
  - `test_given_no_yes_when_confirmed_then_the_prompt_shows_the_plan_and_the_run_freezes_a_fresh_one`
  - `test_given_a_hook_when_dry_running_then_it_plans_with_dry_run_and_nothing_changes`
    (existing) still sees one preflight for `-n`
- [x] `tests/test_session_auto_migrate_controls.py`:
  `test_given_a_legacy_slot_when_launched_then_its_plan_is_frozen_once_before_the_writing_pass`

  The `-y` and launch tests fail before the fix (three preflights) and pass after it.

## Lessons Learned

When a function freezes its own plan for safety, a caller that has just made the same plan
should hand it over rather than make the function plan again.

<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->

<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root_cause" kind="replaceable" -->

<!-- /doc:region name="root_cause" -->

<!-- doc:region name="fix_log" kind="append_only" -->

<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->

<!-- /doc:region name="appendix_evidence" -->
