---
title: "Copier update fails when an archived repository rejects a push"
category: bug
tags: [bug, copier, git, archive]
status: fix-implemented
source: Scheduled copier update failure
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# Copier update fails when an archived repository rejects a push

## Founding Ask Coverage

N/A. The task originated from a scheduled run failure.

- **Status** fix-implemented
- **Severity** P2
- **Created** 2026-12-10

## Table of Contents

- [Symptoms](#symptoms)
- [Environment](#environment)
- [Reproduction Steps](#reproduction-steps)
- [Root Cause Analysis](#root-cause-analysis)
- [Prior Fix Attempts](#prior-fix-attempts)
- [Fix](#fix)
- [Verification](#verification)
- [Lessons Learned](#lessons-learned)
- [Fix Log](#fix-log)

## Symptoms

A scheduled `ai copier-update` reports `PUSH FAILED`, writes a recovery anchor, and exits 3 when a repository rejects publication because it is archived.

## Environment

The CLI regression uses an archived GitHub project and an active sibling, with simulated Git and GitHub responses for both direct pushes and pull request branch pushes.

## Reproduction Steps

1. Run `ai copier-update` with both projects present and GitHub archive metadata unavailable.
2. Have the archived repository reject publication with `This repository was archived so it is read-only.` and HTTP 403.
3. Observe `PUSH FAILED` and exit 3 even though the active project succeeds.

## Root Cause Analysis

The existing preflight skips repositories when GitHub confirms they are archived. When that lookup fails, the updater proceeds. Both publication routes return `pushfail` on an archive refusal, and the isolated updater sends every `pushfail` through recovery. The same CLI fixture confirms that an ordinary permission denial also returns 403 and needs the failure path.

## Prior Fix Attempts

The preflight covered successful archive lookups. The reproduced failure occurs when only the publication response identifies the repository as archived.

## Fix

[The isolated Copier updater](../../src/ai_cli/copier_update.py) checks push failures before creating a recovery anchor. An explicit archive or read-only refusal counts as a skip if the temporary checkout is clean and cleanup succeeds. A bare permission denial still enters recovery. A dirty checkout also follows the recovery path.

The existing migration detector now lives in [the Git transport module](../../src/ai_cli/git_transport.py). The caller search found one existing consumer in migration publishing, which keeps its broader forbidden-response handling. Both Copier publication routes already share the isolated recovery boundary. The fix adds no configuration or CLI options.

## Verification

- `pytest -q -n 0 tests/test_copier_update.py -k only_archive_refusals_are_skipped` exercised four cases. The two archive cases showed `assert 3 == 0` before the fix. All four case assertions passed afterward.
- The pytest selection covering `test_copier_update.py`, `test_copier_update_recovery.py`, `test_copier_pr_push.py`, and `test_session_migrate_publish.py` recorded 236 passing test cases.
- `ruff check src/ tests/` and `ruff format --check src/ tests/` passed.
- Both pytest runs exited 1 because the sandbox denied process enumeration during teardown.

## Lessons Learned

Archive preflight coverage needs a companion test for an explicit refusal at publication time. The batch test also checks that another project still publishes and that ambiguous 403 responses remain failures.

<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->
<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root_cause" kind="replaceable" -->
<!-- /doc:region name="root_cause" -->

<!-- doc:region name="fix_log" kind="append_only" -->

## Fix Log

| Date | Change | Result |
| --- | --- | --- |
| 2026-12-10 | Reused the migration detector at the shared publication boundary. | Both archive cases count as skipped and both permission-denied controls still fail publication. |

<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->
<!-- /doc:region name="appendix_evidence" -->
