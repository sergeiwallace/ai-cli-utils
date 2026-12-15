---
title: "Selective testing for pull requests: a changed-file selection with a reason per test file"
category: plan
tags: [plan, ci, testing, github-actions, pytest, selection]
status: draft
source: "claude-opus-5-5"
template_version: "plan-1.0.0"
related_docs:
  - docs/procedures/github-actions-status.md
  - docs/plans/main-py-refactor-plan.md
delegation_provenance:
  version: 2
  contributors: []
---

<!-- DOC-LINK CONVENTION: link other docs as PLAIN RELATIVE Markdown links with plain link text,
     NO backticks. Never use the vscode://file scheme. -->

# Selective testing for pull requests: a changed-file selection with a reason per test file

## Founding Ask Coverage

No verbatim founding record exists for this task. The maintainer's ask reached the planning
session as a relayed paraphrase, recorded on the owning issue: "selective testing working as well as
it can for every PR and every test suite". The issue's done-when:

1. PRs run a changed-file selection with a proved reason per selected file.
2. Unknown impact fails safe, never an all-tests fallback.
3. The full suite runs on main, on a schedule, as the catch-all.
4. Before and after counts and minutes are recorded.

Coverage index (non-authoritative):

| Clause | Coverage |
|---|---|
| "every PR" | D-1: every pull request runs the selection, on all three operating systems |
| "every test suite" | D-1 (Linux, macOS and Windows pytest suites), T-05 (the four shell suites CI never runs today), D-5 (the local pre-push gate) |
| "working as well as it can" | D-2 and D-4 (rules measured against 150 commits), D-9 (shard count follows the selection) |
| done-when 1, a proved reason per file | D-2: every selected file carries at least one reason record with the evidence line |
| done-when 2, fail safe | D-3: an unmapped path fails the plan and names the path and the table that declares it |
| done-when 3, catch-all | D-6: full matrix on every push to main and daily |
| done-when 4, before and after | [Baseline](#baseline), T-09 |

No requirement in the ask is narrowed by this plan.

**Status:** DRAFT

**Created:** 2026-11-28

<!-- FEEDBACK RULES (for AI agents):
  1. Never edit, rewrite, or remove user-written feedback. It is permanent record.
  2. When the user writes feedback: commit the doc immediately BEFORE responding or revising.
  3. Each round is a --- bounded section.
  4. Append AI response as > **AI Response Round N:** below user feedback.
  5. Never overwrite prior rounds.
  6. After each round, add a line item to the Approval Log.
-->

<!-- doc:region name="overview" kind="replaceable" -->

## Table of Contents

- [Overview](#overview)
- [Baseline](#baseline)
- [Existing behaviour this builds on](#existing-behaviour-this-builds-on)
- [Static analysis of the suite](#static-analysis-of-the-suite)
- [Decisions](#decisions)
  - [D-1: The pull request tier](#d-1)
  - [D-2: Selection rules](#d-2)
  - [D-3: An unmapped path](#d-3)
  - [D-4: main.py](#d-4)
  - [D-5: Where the selector lives, and the local pre-push gate](#d-5)
  - [D-6: The catch-all](#d-6)
  - [D-7: Required check names](#d-7)
  - [D-8: Coverage upload](#d-8)
  - [D-9: Shard count](#d-9)
  - [D-10: No full suite on a pull request](#d-10)
  - [D-11: A merge-queue candidate is judged on its whole diff, with diagnostics naming each refusal's carrier](#d-11)
  - [D-12: A derived selection for root-conftest name reach and the selection plugin](#d-12)
  - [D-13: Patched-out autouse targets and edits to the root conftest](#d-13)
  - [D-14: A uv.lock diff walked to its importers, and pyproject.toml planned per table](#d-14)
  - [D-15: Code only session-end hooks reach](#d-15)
  - [D-16: Lock packages nothing imports, declared with the tests that run them](#d-16)
  - [D-17: A declared root-conftest guard, bounded to its own tests](#d-17)
  - [D-18: A test-runner lock change, planned on a declared smoke set](#d-18)
  - [D-19: A deleted root-conftest import whose modules stay loaded](#d-19)
  - [D-20: A declared helper the root conftest calls at import time](#d-20)
- [Open Questions](#open-questions)
- [Task Breakdown](#task-breakdown)
- [Verification](#verification)
- [Risks](#risks)
- [Feedback Rounds](#feedback-rounds)
- [Approval Log](#approval-log)

## Overview

Every pull request runs the whole suite on 15 hosted jobs, about 320 job-minutes per pushed
commit, whatever it changed. A two-line edit to one Markdown file (run 46134777569 and its two
siblings) cost 325 job-minutes. Windows is 71% of all minutes.

This plan adds a selector, `scripts/select_tests.py`, that maps the paths a pull request changes
to the test files that can observe them, and records why for each file. A pull request runs only
those files, on Linux, macOS and Windows. A path the selector cannot map fails the run and names
the path, so an unknown impact is never silently skipped and never silently widened to
everything. Every push to `main`, and a daily schedule, still runs the full matrix as the
catch-all. The three required checks keep their names and fail unless the plan succeeded and
every selected shard passed.

A replay of the last 150 commits on `main` through the proposed rules estimates the median pull
request run at about 90 job-minutes instead of 320, and the mean at about 128. Those are
estimates from static test counts; T-09 measures the real figure after the change is live.

## Baseline

Method: the 500 most recent workflow runs of the repository at 2026-11-28T13:05Z
(`GET /repos/{owner}/{repo}/actions/runs`, five pages of 100), then for each of the 340 runs of
`CI`, `CI (macOS)` and `CI (Windows)` the job list with every attempt
(`GET /actions/runs/{id}/jobs?filter=all`). A job's minutes are `completed_at - started_at`;
the runner OS comes from its labels. All 2,079 jobs ran on GitHub-hosted runners. The window
is 2026-11-24T02:49Z to 2026-11-28T13:05Z, about 106 hours.

| Measure | Linux | macOS | Windows | Total |
|---|---|---|---|---|
| Job-minutes in the window, all runs | 3,728 (10.4%) | 6,669 (18.5%) | 25,604 (71.1%) | 36,001 (37,149 rounded up per job) |
| of which pull request runs (210 runs) | 2,301 | 4,129 | 15,570 | 22,000 (61%) |
| of which push-to-main runs (130 runs) | 1,427 | 2,539 | 10,034 | 14,000 (39%) |
| Median per pull request commit (37 complete, successful first attempts) | 35.7 | 59.9 | 226.6 | 319.2 |
| Median per main commit (40 complete, successful first attempts) | 33.7 | 59.9 | 227.6 | 320.0 |

Per job, median over successful jobs: `lint` 0.4 min, `test` 34.8 (pytest step 33.3),
each macOS shard 30.3 (pytest 29.5), each Windows shard 18.6 (pytest 17.6), each aggregator
0.1. Setup (checkout, uv, MSYS2, Dolt, sync) is about 1 minute of a Windows shard, so the
Windows cost is test bodies, not overhead.

The bodies are dominated by real-Dolt registry tests. Shard 6/12 of run 46147897503 ran 754
items in 19 min 54 s; its slowest five calls took 308, 215, 150, 145 and 145 seconds, all in
`tests/test_name_*.py` and `tests/test_migrate_to_name.py`.

Sampled commit triples (`CI`, `CI (macOS)`, `CI (Windows)` run ids):

| Event | Commit | Run ids | Linux / macOS / Windows minutes |
|---|---|---|---|
| push | `910098e3` | 46147897455, 46147897468, 46147897503 | 33.5 / 56.0 / 234.9 |
| push | `898501a3` | 46143732052, 46143731936, 46143731906 | 37.8 / 64.2 / 217.2 |
| push | `75fa8dbe` | 46137906874, 46137906880, 46137906937 | 37.7 / 58.3 / 226.3 |
| pull request | `78c01410` | 46145072418, 46145072506, 46145072386 | 33.8 / 59.9 / 222.6 |
| pull request | `d7530b47` (one doc, 4 lines) | 46134777569, 46134777583, 46134777573 | 39.7 / 61.3 / 224.0 |
| pull request | `caabdb41` | 46131788176, 46131788210, 46131788145 | 30.2 / 51.8 / 226.9 |

T-09 commits the measurement as a script so the after-figures use the same method.

## Existing behaviour this builds on

- Three workflows, one per OS, with the same triggers (`push` to `main`, `pull_request`,
  `workflow_dispatch`) and per-PR cancel-in-progress. `ci.yml` holds `lint` and `test`;
  `ci-macos.yml` holds `test-macos-shard` (2) and the `test-macos` aggregator;
  `ci-windows.yml` holds `test-windows-shard` (12) and the `test-windows` aggregator.
- Ruleset `main-protection` requires `lint`, `test`, `test-windows` and `test-macos`,
  not strict (a pull request need not be up to date with `main`).
- `pytest_ci_shard.py` assigns each test to a shard by CRC-32 of its node id, so shards are
  disjoint and stable under `pytest-randomly`. It works unchanged on any subset.
- Every `runs-on` follows the hosted-first fallback contract that
  `tests/test_ci_runner_fallback_contract.py` pins; `scripts/run_local_ci.py` reads job steps
  from the workflow files and `tests/test_run_local_ci.py` pins that. Both change in T-06.
- The local pre-push stage runs a `test-gate` command that is installed outside this
  repository and, for this repository, only collects the suite (`--collect-only`); no test
  body runs before a push.
- `pyproject.toml` sets `addopts = "-n auto -p pytest_memory_guard -p pytest_terminal_group"`.
- The four shell suites under `tests/hooks/` (`test-commit-msg.sh`,
  `test-corrupt-index-guard.sh`, `test-statusline-quota-cache.sh`,
  `test-testgate-git-env-strip.sh`) are run by no workflow, no pytest file and no hook.

## Static analysis of the suite

Measured at `910098e3` with Python `ast` over the tree, without running pytest.

- 334 test files (`tests/**/test_*.py`), 6 helper modules under `tests/`, 114 modules under
  `src/ai_cli/`, about 6,050 `test*` functions before parametrisation.
- `tests/conftest.py` (2,385 lines) imports 15 `ai_cli` modules, among them `ai_cli.main`.
  45 fixtures, 38 of them autouse.
- `src/ai_cli/main.py` (11,663 lines) imports 78 modules directly and 111 of the 114
  transitively. The conftest's load closure is the same 111. Any selector that follows imports
  transitively, or through the conftest, selects all 334 files.
- Direct edges (an `import` anywhere in the file, or a mock target string such as
  `"ai_cli.session.detect_repo_root"`): 144 test files reach `ai_cli.main` (128 import it, 68
  patch it), 139 reach `ai_cli.config`, 98 `ai_cli.session`. The median module has 3 such test
  files, the 90th percentile 24. 16 modules have none; all but two are reached through one other
  module.
- `main.py` holds 315 top-level definitions covering 10,324 lines and 107 other statements
  covering 208 lines. 80 are click commands. `_do_session_launch` alone is 1,944 lines.
- 48 test files reach no `ai_cli` module. They test scripts, workflows, hooks and repo-wide
  invariants, and 31 test files enumerate a directory (`rglob`, `glob`, `os.walk` or
  `git ls-files`), so no import edge names what they read.

Replay: each of the last 150 first-parent commits on `main` (`a33bc8c4` to `910098e3`) through
the rules of D-2 and D-4, using the test graph at `910098e3`.

| Result | Value |
|---|---|
| Commits hitting a full trigger (D-2) | 22 of 150 (conftest 12, `pyproject.toml` 10, a CI workflow 8, `uv.lock` 2, a root pytest plugin 3; some overlap) |
| Commits touching `main.py` | 53 |
| Selected test files per commit | median 47.5, 75th percentile 145, 90th percentile 245 |
| Commits selecting nothing | 4 |
| Commits with a path no rule maps | 10, over 8 paths: 4 JSON fixtures under `tests/fixtures/`, 3 scripts with no tests, 1 config file |
| Estimated job-minutes per pull request commit | median 89.8, 75th percentile 197, mean 127.8 (baseline 320) |

The estimate scales each OS's measured body minutes by the selected share of static `test*`
functions and adds about 1 minute of setup per Windows shard and 0.8 per macOS shard. Dolt
tests are slower than the average test, so the share is a rough proxy. Two of the eight
unmapped paths are covered by the fixture rule in D-2; the rest are seeded as declarations in T-02.

## Decisions

| Decision | Recommended (AI) | Chosen (maintainer) | Diverged? | Rationale |
|---|---|---|---|---|
| D-1 PR tier | (a) selected set on all three OSes | | | Only option applying the selection to every suite with meaningful checks |
| D-2 selection rules | (a) one-hop evidence rules plus declared tables | | | Transitive closure selects all 334 files, measured |
| D-3 unmapped path | (a) fail and name the path | | | The done-when |
| D-4 main.py | (a) declared symbol hub | | | Median 32 of 144 files over 53 commits, measured |
| D-5 selector location | (a) stdlib planner, pytest plugin, repo-owned pre-push hook | | | Shard counts must be known before shards start |
| D-6 catch-all | (a) full on every push to main and daily, with a miss report | | | Attribution per merge |
| D-7 required checks | (a) always-running aggregators with a tested verdict | | | A skipped required check passes |
| D-8 coverage | (a) full runs only | | | A partial figure reads as a drop |
| D-9 shard count | (a) file count, capped at today's | | | Worst case is today's layout |
| D-10 full triggers on a PR | (b) bounded rows select their tests; global rows wait for dispatched full runs of the same tree. (b)'s dispatched runs are superseded by D-12 | | | The maintainer forbids an automatic full run on a PR; Mergify stays the only publisher |
| D-11 merge-queue candidate | (c) the verdict is the ordinary plan of the whole diff; attribution to the queued pull request is diagnostics only | | | Cumulative coverage must include every included predecessor's impact |
| D-12 conftest reach and the selection plugin | (a) derive a selected set; global and unknown impact fail closed with no way through | | | The maintainer's contract: never run the full suite on pull requests or candidates |
| D-13 patched-out targets and conftest edits | (a) a replace-only reference counts by name; a conftest edit is planned per changed statement | | | A body change to a patched-out name, or a new conftest helper, does not run under every test |
| D-14 uv.lock and pyproject.toml | (a) each changed package walked to its importers; pyproject.toml per table | | | Most lock and pyproject changes move one package or one table |
| D-15 session-end hook reach | (a) reach by session-end hooks alone selects the tests naming the code | | | Session-end hooks run after every test; the pull request's own run exercises them |
| D-16 declared lock packages | (a) a `[[lock_packages]]` row maps a tool package to the tests that run it | | | A command-line tool is run, not imported |
| D-17 declared conftest guards | (a) a `[[conftest_guards]]` row bounds named conftest units to the tests that drive them | | | A suite-wide guard fixture could never be edited |
| D-18 test-runner lock changes | (a) `[lock] runner_tests` selects a declared smoke set; the full suite on every push to `main` and nightly is the backstop | | | A version bump of pytest or a plugin could never merge |
| D-19 deleted root-conftest imports | (a) a deleted import whose modules stay in the conftest's import-time closure is planned as removed names | | | No pull request could ever drop an import from the root conftest |
| D-20 import-time reach through declared helpers | (a) a `[[conftest_guards]]` row also bounds import-time reach when every changed name reaching it is one of its units | | | A guard the conftest's bootstrap calls could never be edited |

<a id="d-1"></a>

#### D-1: The pull request tier: ✅ Resolved by Opus architect

**Context.** Which OS jobs run on a pull request, and on what set. Windows is 71% of minutes.

##### (a) The selected set on Linux, macOS and Windows

**Pros:**

- Meets the ask on every suite: each OS runs the changed-file selection.
- Keeps per-OS coverage of the changed area on every PR, which is why `test-macos` and
  `test-windows` exist (the workflows record defects only one OS showed).
- Largest saving where the minutes are: estimated median Windows 54 job-minutes instead of 227.

**Cons:**

- A regression in a test the selection did not pick passes the PR on every OS and shows up only
  on `main`.

##### (b) The full suite on Linux, the selected set on macOS and Windows

**Pros:**

- Linux catches cross-module regressions before merge, for about 35 job-minutes.
- Coverage numbers on PRs stay whole.

**Cons:**

- Narrows "every test suite": Linux would not run a selection.
- Keeps 35 job-minutes and 34 minutes of wall time on every PR, including documentation PRs.

##### (c) The selected set on Linux, nothing on macOS and Windows until `main`

**Pros:**

- Cheapest, about 10 job-minutes per PR.

**Cons:**

- Two required checks would pass on PRs without testing anything, which makes them meaningless.
- OS-specific defects reach `main` first.

##### (d) Full suite everywhere (today)

**Pros:**

- Nothing is missed before merge.

**Cons:**

- 320 job-minutes per PR commit regardless of the change; does not meet the ask.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) the selected set on Linux, macOS and Windows
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-1; decision-topic=pr-tier; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=every pull request runs the changed-file selection on linux macos and windows; applicability=scope:ci; outcome-id=selected-all-os; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) is the only option that applies the selection to every suite and keeps every required
check meaningful. Its Con, a miss outside the selection, is mitigated three ways: the rules in
D-2 and D-4 select on direct evidence and fail when evidence is missing (D-3); the full matrix
runs on every push to `main` and daily (D-6), so a miss is caught within one merge and named as
a selection miss; and a maintainer who wants the full matrix on a branch dispatches the
workflows by hand (`workflow_dispatch` runs full mode, and its checks report on that commit).

---

<a id="d-2"></a>

#### D-2: Selection rules: ✅ Resolved by Opus architect

**Context.** How a changed path becomes test files, each with a reason. The changed set of a
pull request is `git diff --name-only --no-renames HEAD^1 HEAD` on the merge commit GitHub
checks out (`refs/pull/N/merge`, fetch depth 2), so it is the pull request's effect on the
current base, and the tests run on that merge result. Deleted paths are resolved against the
base side, `HEAD^1`.

##### (a) Direct-evidence rules, each with a named reason, and declared tables

Every rule is static and one hop. A changed path `p` adds test files by:

| Rule | Selects | Reason recorded |
|---|---|---|
| `changed-test` | `p` itself when it is a test file | the path |
| `test-helper` | test files that import `p` when `p` is a helper module under `tests/` other than a conftest; a helper's own `ai_cli` imports count as edges of the tests importing it | the import line |
| `import` | test files with an `import` of `p`'s module anywhere in the file (module level, function body, `try`) | file and line of the statement |
| `patch-target` | test files containing a string literal that resolves to `p`'s module, such as `patch("ai_cli.session.x")` | file and line of the literal |
| `nearest-importer` | for a module no test reaches directly, the tests of the modules importing it, climbing until one has tests; the climb stops at a symbol hub (D-4), where it continues as symbols | the chain, for example `session_migrate_tasks <- session_migrate` |
| `path-literal` | test files containing `p`'s repository-relative path with no path character on either side | file and line |
| `joined-path` | test files whose AST builds a path from string constants with `/` (`REPO / ".github" / "workflows"`) that equals `p` or a directory above it | file, line and the joined path |
| `name-convention` | `test_<stem>.py` and `test_<stem>_*.py` for a non-test `p` | the stem |
| `fixture-name` | for `p` under `tests/fixtures/`, test files containing its file name as a string | file and line |
| `scanner` | each `[[scanners]]` row of `config/test-selection.toml` whose `paths` globs match `p` | the row and glob |
| `symbol` and `command-name` | D-4, for a symbol hub, and for a module `tests/conftest.py` imports | D-4 |

Two declared tables complete the picture:

- `full_triggers`: a path that changes how every test runs: `tests/conftest.py`,
  `pytest_*.py`, `uv.lock`, `.python-version`, the three CI workflows, the selector and its
  config. `pyproject.toml` counts only when the diff touches a table other than `[tool.ruff*]`,
  `[tool.pyright]` or `[project.urls]` (compared with `tomllib` on both sides); lint covers
  those three. On a pull request, D-10 decides what such a path does.
- `no_test`: globs with a stated reason that select nothing, such as `docs/**`,
  `changelog.d/*`, `.beads/**`, `assets/**`, `*.md` outside the paths a test reads. A
  `no_test` path that another rule maps still selects those tests: the rules run first, and
  `no_test` only answers "nothing else applies".

A scanner row is any test that walks a directory and asserts over what it finds. T-03 adds an
inventory test that fails when a test enumerates a directory and has no row, so the table cannot
drift from the suite.

**Pros:**

- Each selected file has evidence a reader can check: a line in the test, a row in the config.
- One hop keeps `main.py` and the conftest from pulling in everything.
- The tables are config read at plan time, so declaring a path is a one-line change with its
  reason beside it.

**Cons:**

- A test that reaches a changed module only through another module (two hops) is not selected.
- Dynamic imports and paths built from variables are invisible.

##### (b) Transitive import closure

**Pros:**

- Sound for imports.

**Cons:**

- Measured: every test file's closure reaches 111 of 114 modules, so it selects all 334 files
  for any source change. It saves nothing.

##### (c) Coverage-based selection (record which lines each test runs on `main`, select by changed lines)

**Pros:**

- Finds two-hop and dynamic dependencies, the Cons of (a).

**Cons:**

- Needs a per-test coverage map per OS, regenerated on `main` and stored as an artifact; the map
  goes stale between runs and is missing for new tests.
- Per-test coverage slows the full run, which already sits near its time caps.
- A reason is "this line ran", which no reader can check against the source.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) direct-evidence rules with declared tables
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-2; decision-topic=selection-rules; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a changed path selects test files by one-hop static evidence rules plus declared full-trigger no-test and scanner tables; applicability=scope:ci; outcome-id=direct-evidence-rules; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(b) saves nothing here, measured, and (c) costs a stored per-OS map and unreadable reasons.
(a)'s Con, the two-hop miss, is mitigated by `nearest-importer` for modules with no direct
tests, by `test-helper` edges, by the catch-all in D-6, which classifies every red test on
`main` as selected or missed so a rule gap is found by name, and by the inventory test that
keeps the scanner table complete. Dynamic paths are covered by the scanner rows.

---

<a id="d-3"></a>

#### D-3: An unmapped path: ✅ Resolved by Opus architect

**Context.** A changed path that no rule maps and no table declares. The done-when forbids an
all-tests fallback.

##### (a) The plan fails and names the path and where to declare it

The plan job exits non-zero, its summary lists each unmapped path, and the message names the two
remedies: add a test that reads it, or add it to `no_test` or a `[[map]]` row in
`config/test-selection.toml` with a reason. All three required checks fail with that message
(D-7). The same check runs in the local pre-push gate (D-5), so the author usually sees it
before CI.

**Pros:**

- Meets the done-when: unknown impact is never run as everything and never skipped.
- The declaration lands in the same PR, reviewed with the change.

**Cons:**

- A PR adding a new kind of file fails until the declaration is added.

##### (b) Run the full suite for that PR

**Pros:**

- Never blocks.

**Cons:**

- The fallback the done-when rules out; the gap never gets declared.

##### (c) Select nothing and warn

**Cons:**

- Silent miss.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) fail the plan, naming the path and the declaration
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-3; decision-topic=unmapped-path; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=an unmapped changed path fails the plan and names the path and the declaration table; applicability=scope:ci; outcome-id=fail-and-name; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) is the done-when. Its Con is mitigated by T-03's tree-wide test, which plans every tracked
path as if changed and fails if any is unmapped, so the shipped config has no gap. Only a path
new to the repository can fail a PR, and the message names the exact line to add. In the
replay, 10 of 150 commits had such a path; all eight paths are declared or mapped in T-02.

---

<a id="d-4"></a>

#### D-4: main.py: ✅ Resolved by Opus architect

**Context.** 144 of 334 test files reach `main.py` directly, and it changed in 53 of the last
150 commits. Treating it as one unit selects 144 files every time.

##### (a) A declared symbol hub: select by the top-level definitions the diff touches

`config/test-selection.toml` declares `symbol_hubs = ["src/ai_cli/main.py"]`. For a hub, the
selector parses both sides and maps each changed, non-blank, non-comment line to the top-level
statement holding it:

- A changed `def` or `class` `X` selects hub-importing test files that name `X` (`main.X`,
  `from ai_cli.main import X`, `"ai_cli.main.X"`), with reason `symbol X changed (lines a-b)`.
- A changed click command also selects tests passing its command name as a string
  (`"retire-session"`), with reason `command retire-session changed`. Measured: 77 of 80 commands
  have such a test.
- A changed import or assignment at module level counts as a change to the names it binds; it
  selects tests naming them and tests naming the definitions that use them.
- A changed definition no test names selects the tests naming its direct callers inside the hub,
  one hop. If that is still empty, the plan fails as in D-3, naming the symbol: a definition
  with no test reaching it is unknown impact.
- Any other module-level statement (an `if`, a call) selects every test file importing the
  hub, with reason `module-level statement changed at line n`.
- An `if __name__ == "__main__":` block with no `else` is selected the same way. It runs only
  when the module is executed as a script, never at import, so in a module the conftest imports
  it is not import-time code and a change to it is not global impact.

The same symbol mapping applies to every module `tests/conftest.py` imports: a change to a
name the conftest uses (`from ai_cli.main import _REMOTE_SHELL_PROBE_CMD`, a `patch` target in a
fixture) is a full trigger; a change elsewhere in that module is mapped normally. D-12 replaces
the full trigger with a derived selection, and keeps global impact only where the name reaches
an autouse fixture, a hook or the conftest's import-time code.

**Pros:**

- Measured over the 53 commits: median 32 test files instead of 144.
- The reason names the changed symbol and its lines.
- Works on today's file; no refactor is needed first.

**Cons:**

- A test exercising a changed private helper through a public command, without naming the
  helper, is not selected unless the helper has no naming test at all.
- Name matching is textual, so a test that names a same-named symbol from another module is
  selected without need.

##### (b) A declared hub selected as a whole, capped

**Pros:**

- Simple; no symbol analysis.

**Cons:**

- 144 files on every `main.py` change. A cap that drops files above it is a silent miss, which
  D-3 forbids.

##### (c) Split main.py first

**Pros:**

- Smaller modules give the import rule real precision without symbol analysis.

**Cons:**

- An 11,663-line refactor touching most of the suite's patch targets, done once before and
  regrown since; it blocks this work on a much larger change.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) a declared symbol hub with per-symbol reasons
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-4; decision-topic=main-py-hub; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=main.py is a declared symbol hub selected by changed top-level definitions command names and bound names; applicability=scope:ci; outcome-id=symbol-hub; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) cuts `main.py` selections by three quarters, measured, and keeps a checkable reason. A
full caller closure was measured and rejected: `_dispatch_internal` and `_do_session_launch`
call so much that one closure reached all 144 files in 21 of 53 commits. The Con, a helper
reached only through a caller, is mitigated by the one-hop caller step for any helper no test
names, by failing when even that is empty, and by the catch-all's miss classification (D-6),
which turns each real miss into a named rule change. A future split of `main.py` makes the hub
smaller and needs no change here.

##### Amendment: deleted definitions and a bounded caller walk

> **Decision:** ✅ Resolved by Opus driver (2026-11-28): map an unreferenced deleted definition, and replace the one-hop caller step with a walk to the first tested ancestor, capped at 3 calls
<!-- decision-record: chosen-option=(a)-amended; ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->

Evidence. The built planner was replayed over the 149 first-parent commits
`a33bc8c4..910098e3`. Under (a) as first written, 13 of them failed the plan on a `main.py`
symbol with no naming test and no named direct caller. The failures fell into three groups:

- Deleted definitions, such as nine functions removed together in `927bd28b`.
- Type-only imports such as `Mapping` and `MutableMapping`.
- Helpers whose only caller is itself named by no test: `_restart_launch_target` is called
  only by `_restart_cli`.

The plan's static replay counted only unmapped paths, so none of these 13 appeared in it.

Two changes:

- A definition deleted from a hub that no file under `[symbols] reference_roots` (`src`,
  `tests`) names at the head is mapped with a `deleted-unreferenced` record and selects
  nothing. Nothing can still call it, so nothing is left to run. A deleted definition that is
  still named there fails the plan, naming the symbol and the line that names it, because that
  is a real break.
- The one-hop caller step becomes a breadth-first walk up the definitions inside the hub that
  call the changed one. Each branch stops at the first definition a test names, or the first
  click command whose name a test passes. The walk is capped at `[symbols] caller_depth` calls
  (3), and each selected test carries the chain as its reason, for example
  `deep_helper <- middle <- tested_top`. With no tested ancestor inside the cap, the plan fails
  naming the symbol, as before.

This differs from the caller closure rejected above. That closure reached all 144 importing
files because it never stopped. This walk ends each branch at its first tested ancestor and
never goes past the cap.

Type-only import changes still go through the bound-name rule, which has no caller walk.

Replay under the amendment, over the same 149 commits, with the planner and config at the
amending commit:

| Measure | First version | Amended |
|---|---|---|
| Commits planning `selected` | 114 | 117 |
| Commits planning `full` | 22 | 27 |
| Commits failing the plan | 13 | 5 |
| Selected files per `selected` commit: median | 51 | 52 |
| 75th percentile | 93 | 80.5 |
| 90th percentile | 178.5 | 178.2 |

The percentiles are Python's `statistics.quantiles` (exclusive method), which interpolates
between ranks. The first-version run did not yet have `[tree] conftest`, so the conftest-name
full trigger accounts for some of the move from failed to full.

Of the 13 earlier failures, 8 now pass. Seven plan `selected`; `39f59c40` plans `full`. The
other 5 still fail:

| Commit | Symbols | Kind |
|---|---|---|
| `548f0a32` | `MutableMapping` | type-only import: a new name used only in an annotation of a helper no test reaches |
| `344529d4` | `Mapping` | type-only import, as above |
| `927bd28b` | `WORKTREE_DIR`, `get_session_map`, `get_session_map_path`, `save_session_map` and five gemini helpers | deleted: names removed from `main.py`'s import lists when the code moved to other modules. They are import bindings, not definitions, so `deleted-unreferenced` does not cover them |
| `6fbb4d95` | `_cmd_quota_watch_start`, `_cmd_quota_watch_status`, `_cmd_quota_watch_stop` | deleted: removed import bindings, as above |
| `943c812c` | `_POSIX_SIGNAL_NAMES`, `_TRANSIENT_KILL_SIGNALS` | untested helper: new module constants whose only users are helpers no test names within 3 calls |

##### Amendment: removed and annotation-only imports in a hub

> **Decision:** ✅ Resolved by Opus driver (2026-11-28): map a name removed from a hub's imports when nothing names it through the hub, and map an import used only in annotations; keep failing a symbol that still reaches no test
<!-- decision-record: chosen-option=(a)-amended; ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->

Three rules settle the five remaining replay failures.

- Removed import names. A name removed from a hub's import statements maps with a
  `deleted-unreferenced` record and selects nothing, when nothing at the head names it through
  the hub. This is the deleted-definition rule applied to import bindings: one still named
  fails the plan, naming the line, because that is a real break.
- Annotation-only imports. An import binding in a hub maps with an `annotation-only` record
  and selects nothing when every use of it at the head is inside an annotation: a parameter,
  return or variable annotation, a string annotation, or a `TYPE_CHECKING` block. The lint job's
  pyright checks annotations, and tests do not. An import also used at runtime goes through the
  bound-name rule as before.
- Symbols that still reach no test, such as `943c812c`'s new constants, keep failing the plan.
  That is the fail-safe working. The failure message names both remedies: a test that reaches
  the symbol, or a declaration. A `[[map]]` row may now list the symbol under `symbols`, naming
  the tests that cover it, and the listed symbol then maps to those tests instead of failing.
  Such a row must carry a non-empty `reason`, which the selection record shows. The loader
  refuses a row without one, naming the row.

"Names it through the hub" is scoped to references that can break: the hub's own head text, an
attribute or dotted reference such as `main.name` or `ai_cli.main.name`, or an import of the
name from the hub, in a file under `[symbols] reference_roots`. A same-named symbol defined in
another module is not a reference to the hub's. In `927bd28b` the removed names moved to other
modules and are still defined there, so without this scope they could not be mapped.
Deleted definitions use the same check.

Expected effect on the replay: four of the five resolve. `927bd28b` and `6fbb4d95` become
removed import names that nothing names through the hub. `548f0a32` and `344529d4` become
annotation-only imports. That leaves `943c812c`, which keeps failing as intended.

Re-measured over the same 149 commits at `463cfbc4`, the planner and config after both
amendments. That commit also compares a changed hub import's bindings on both sides, so a name
left unchanged in a touched import statement is not a change, and a move into or out of a
`TYPE_CHECKING` block is a rebind:

| Measure | Amended | After both amendments |
|---|---|---|
| Commits planning `selected` | 117 | 119 |
| Commits planning `full` | 27 | 29 |
| Commits failing the plan | 5 | 1 |
| Selected files per `selected` commit: median | 52 | 54 |
| 75th percentile | 80.5 | 93 |
| 90th percentile | 178.2 | 179 |

The four expected failures now plan. `548f0a32` and `344529d4` plan `selected`. `927bd28b` and
`6fbb4d95` plan `full`: both also change `pyproject.toml` and `tests/conftest.py`, which are full
triggers, and their removed import names no longer fail the plan. `943c812c` is the one failure
left, as intended. The percentiles use the same method as the table above.

##### Amendment: a symbol moved out of the hub

> **Decision:** ✅ Resolved by Opus engineer (2026-12-10): in the hub's own text only an unqualified word names a hub symbol
<!-- decision-record: chosen-option=(a)-amended; ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=engineer -->

The `main.py` extraction (Phase 3 of `docs/plans/main-py-refactor-plan.md`) moves definitions
into a module of their own, and `main.py` then calls them as `_module.name`. The hub's head
text counted any word, so `_self_update._do_update_or_deploy` read as the hub still naming its
deleted `_do_update_or_deploy`, and every such move failed the plan. In the hub's own text a
word after a `.` now does not count: it names another module's attribute, which cannot break
when the hub's definition goes. The outside-the-hub check (`main.name`, `ai_cli.main.name`,
imports from the hub) is unchanged. A deleted module-level assignment already takes the
deleted-definition rule.

---

<a id="d-5"></a>

#### D-5: Where the selector lives, and the local pre-push gate: ✅ Resolved by Opus architect

**Context.** CI and the local gate must select the same way.

##### (a) A standard-library script that plans, plus a thin pytest plugin that consumes the plan

- `scripts/select_tests.py plan` reads git and the tree, and writes a JSON plan: mode
  (`selected`, `full` or `failed`), base and head, every changed path with its rule, every
  selected file with its reasons, unmapped paths, and a shard count per OS. It also prints a
  Markdown table for the job summary. It imports only the standard library (`ast`, `tomllib`,
  `subprocess`), so the plan job needs no `uv sync` and runs on the 3.11 floor.
- `pytest_select_plan.py`, a root-level plugin like `pytest_ci_shard.py`, adds
  `--select-plan=PATH` (one token, so pytest does not fold the plan's directory into its
  rootdir). It skips collection of unselected test files, refuses to start on a `failed` plan,
  and fails the run when a selected file collects no items. It composes with `--ci-shard`.
- The local gate is a pre-push hook in `.pre-commit-config.yaml`, `selected-tests`, running
  `select_tests.py run --base origin/main --to <pushed ref>`: plan, then pytest with the plugin.
  It runs bodies only when the pushed ref is `HEAD` and the tree is clean; otherwise it runs
  nothing and says why, since CI tests the pushed commit. Tier 1 is `changed-test` and
  `test-helper` files and always runs; tier 2 runs within a wall-clock budget (default 600 s,
  config), and the report says which files ran and which were left to CI. An unmapped path
  fails the push. A machine that serialises test runs sets `SELECT_TESTS_WRAPPER` to a command
  prefix, the same contract `CI_TEST_WRAPPER` gives CI.

**Pros:**

- One planner for CI and local, testable at its command line.
- The plugin keeps unselected files out of collection.
- The plan JSON is the artifact the catch-all compares against.

**Cons:**

- Two files to keep in step: the plan schema is their contract.
- A pre-push hook now runs test bodies, which costs time on every push.

##### (b) A pytest plugin only (`--select-changed`)

**Pros:**

- One file.

**Cons:**

- Needs the full dev environment just to plan, so a plan job pays a full sync before it can
  even decide to skip an OS.
- Shard counts must be known before the shard jobs exist, which pytest cannot provide.

##### (c) A script only, passing file paths on the pytest command line

**Pros:**

- No plugin.

**Cons:**

- No check that a selected file collected anything; a renamed file silently runs nothing.
- Windows command-line length limits a large selection.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) a standard-library planner, a thin pytest plugin, and a repo-owned pre-push hook
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-5; decision-topic=selector-location; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a stdlib script plans the selection and a pytest plugin consumes the plan in ci and in a repo-owned pre-push hook; applicability=scope:ci-and-local-gate; outcome-id=script-plus-plugin; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) is the only option that can size the shard matrix before shards start. The schema Con is
mitigated by a schema version field the plugin checks and by plugin tests that read plans the
planner wrote. The push-time Con is mitigated by the tier split and budget: the measured median
Linux selection is about 9 job-minutes on a 4-core runner, and tier 2 stops at the budget with
an honest report. The externally installed `test-gate` collection pass is left as it is.

##### Amendment: the local hook ships at the manual stage

> **Decision:** ✅ Resolved by Opus driver (2026-11-28): ship the `selected-tests` hook at pre-commit's `manual` stage until the machines that serialise test runs have `SELECT_TESTS_WRAPPER` installed
<!-- decision-record: chosen-option=(a)-amended; ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->

The hook runs test bodies. The machines that work on this repository serialise test runs behind
a host-wide lock, and none of them has a `SELECT_TESTS_WRAPPER` installed yet. At the pre-push
stage, every push from every worktree would therefore run pytest outside that lock.

So the hook ships at the `manual` stage, and runs only when invoked:
`pre-commit run --hook-stage manual selected-tests`. It plans and judges exactly as described
above. The host-side wrapper is filed as a follow-up. Once that wrapper is live on those
machines, a one-line change moves the hook to the `pre-push` stage, and the test pinning the
stage moves with it.

Until then, a pull request's selection is first checked in CI. An unmapped path still fails
the plan job there, naming the path.

---

<a id="d-6"></a>

#### D-6: The catch-all: ✅ Resolved by Opus architect

**Context.** The full matrix must still run on `main`. What triggers it and what a red result
does.

##### (a) Full matrix on every push to `main` and daily at 03:17 UTC; a red run reports the miss

- `push` to `main`, `schedule` and `workflow_dispatch` run full mode: the plan job emits
  `full` without reading a diff, every shard runs the whole suite, and shard counts are today's
  (1, 2, 12).
- Every shard writes JUnit XML as an artifact. When a full run on `main` fails, the aggregator
  runs `select_tests.py miss-report`: it re-plans the pushed commit's own diff (`HEAD^1..HEAD`,
  the squash-merged PR) and classifies each failing test file as `selected on the PR` (a real
  failure the PR's run should have shown: a flake or an environment difference) or
  `not selected` (a selection miss, naming the changed paths and the rule that would have
  caught it). The report goes in the job summary. A scheduled run that fails with no change
  since the last green run reports `environment drift`.
- A red catch-all changes nothing about PR runs. GitHub notifies the merging author of a
  failed push run and the schedule's author of a failed scheduled run. The fix is a normal PR:
  the failing test fixed, and for a selection miss, the rule or table row added with a test.

**Pros:**

- A red result names the merge that caused it, since every merge is tested.
- The daily run catches runner-image and dependency drift on an unchanged tree.
- Misses become named rule changes instead of a vague loss of trust.

**Cons:**

- The catch-all keeps about 320 job-minutes per merge; the saving is on PRs only.
- A miss is found after merge.

##### (b) Full matrix on the schedule only; selected runs on push

**Pros:**

- Cuts push minutes too, about 14,000 in the measured window.

**Cons:**

- A red scheduled run covers many merges and names none.
- Weakens "the full suite runs on main".

##### (c) Also open a GitHub issue on every red catch-all

**Pros:**

- A red run is harder to ignore.

**Cons:**

- Needs an `issues: write` token in a public repository's workflow, and duplicates GitHub's own
  failure notification.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) full matrix on every push to main and daily, with a miss report
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-6; decision-topic=catch-all; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=the full matrix runs on every push to main and daily and a red run classifies each failing test as selected or missed; applicability=scope:ci; outcome-id=push-and-daily-full; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) is the done-when's catch-all with attribution per merge. The first Con is the cost of the
catch-all the ask requires; it is not mitigated away, and T-09 reports PR and push minutes
separately so the saving is not overstated. The second Con is the accepted trade of D-1,
mitigated by the miss report, which turns each miss into a rule change, and by the daily run.

---

<a id="d-7"></a>

#### D-7: Required check names: ✅ Resolved by Opus architect

**Context.** `lint`, `test`, `test-macos` and `test-windows` are required. A skipped required
job counts as passing, so a check that skips when nothing is selected would also pass when the
plan itself broke.

##### (a) Every required test check is an aggregator that always runs and judges the plan and the shards

- Each workflow gains a `plan` job (Linux, standard library, fetch depth 2, about 15 s) that
  writes the plan artifact and outputs `mode`, `shard_count` and `shards` for its OS.
- `ci.yml`'s current `test` job becomes `test-linux-shard` with name
  `test (shard i/n)`, and a new `test` aggregator takes the required name, like the other two.
- Shard jobs run with `if: needs.plan.outputs.shard_count != '0'` and a matrix of
  `fromJSON(needs.plan.outputs.shards)`.
- Each aggregator has `if: always()`, `needs: [plan, <shards>]`, and runs
  `select_tests.py verdict`. It passes only when the plan succeeded and either every shard
  succeeded or the plan selected zero files for that OS. It fails when the plan failed or was
  cancelled, or when shards were skipped with a non-zero selection. It writes the plan table
  (each selected file and its reasons) to the job summary. A docs-only PR is not a zero
  selection: `tests/test_public_repo_hygiene.py` scans `docs/**` and
  `tests/test_wiki_build.py` builds the wiki from `docs/**/*.md`, so the table lists those
  two files, each with its `scanner` reason and the config row that matched. A plan that
  selects nothing for any reason reads "0 of 334 test files selected", followed by each
  changed path and its declared reason, such as "`.mailmap` is `no_test` (editor, blame,
  secret-scan and lint settings that no test reads)".
- `lint` stays as it is, plus a whole-suite `pytest --collect-only -n 0` step, so every test
  module still imports on every PR even when its body is not selected.

**Pros:**

- The four names keep reporting on every PR, and a green check always means a plan ran and
  everything it selected passed.
- The verdict logic is a tested command, not a shell expression in YAML.

**Cons:**

- A fourth job per workflow (the plan) and one more aggregator (`test`), each a few seconds of
  hosted Linux time.

##### (b) Skip the shard jobs and let GitHub's skipped-means-passed satisfy the checks

**Cons:**

- A broken plan job would also skip the shards and pass every check.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) always-running aggregators that judge plan and shards
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-7; decision-topic=required-checks; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=each required test check is an always-running aggregator that passes only on a successful plan and passing or zero-selected shards; applicability=scope:ci; outcome-id=aggregator-verdict; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps the checks meaningful when nothing is selected. Its cost, under a minute of Linux time
per PR across the new jobs, is small against the saving. The plan and aggregator jobs follow the
hosted-first fallback contract with their workflow's OS key, as the existing aggregators do.

---

<a id="d-8"></a>

#### D-8: Coverage upload: ✅ Resolved by Opus architect

**Context.** `test` uploads `coverage.xml` to Codecov. A selected run measures only part of the
suite, so its coverage would read as a large drop.

##### (a) Upload coverage only from full runs

**Pros:**

- Every uploaded figure is a whole-suite figure.

**Cons:**

- PRs get no coverage figure.

##### (b) Upload from selected runs with Codecov carry-forward flags

**Pros:**

- PRs keep a per-file figure.

**Cons:**

- Needs a Codecov configuration this repository does not have, and the figure mixes files
  measured now with files carried from `main`.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) coverage from full runs only
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-8; decision-topic=coverage-upload; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=coverage is collected and uploaded only from full-mode runs; applicability=scope:ci; outcome-id=full-runs-only; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

No required check reads coverage, so (a) changes no gate. Its Con is mitigated by the catch-all:
every merge uploads a whole-suite figure on `main` within one run of the PR landing.

---

<a id="d-9"></a>

#### D-9: Shard count: ✅ Resolved by Opus architect

**Context.** A Windows shard costs about a minute before its first test. Twelve shards for three
selected files would spend 12 minutes on setup.

##### (a) Shards from the selected file count, capped at today's count

`shards = clamp(ceil(selected_files / files_per_shard), 1, max_shards)` per OS, from config:
Windows 28 files per shard (334 / 12), up to 12; macOS 167, up to 2; Linux 334, 1. Zero files,
zero shards.

> **Amendment (2026-11-30):** macOS is now 115 files per shard, up to 3. With this change's new
> suites, a full macOS run on two shards took 34 minutes for one shard's tests, then passed the
> 45-minute job cap at 94% on the next run, with no failing test. Main's two macOS shards take 28
> to 32 minutes. The third shard runs on a free hosted runner, and cuts wall time rather than
> raising the cap. Windows and Linux are unchanged.

> **Amendment (2026-11-30, second):** macOS is back to 167 files per shard, up to 2. After the
> restart fix in #746, a full three-shard macOS run on `main` took 11.1, 16.2 and 18.4 minutes
> per shard, about 46 minutes of tests in all, so two shards take about 23 minutes each against
> the 45-minute cap. The second of the three shards also waited for a free macOS runner until the
> first finished, so the third shard did not cut wall time either.

> **Amendment (2026-12-01):** Windows now adds (b) on top of (a). A pull request changing the
> session-name registry selected 140 of 361 files, so (a) gave 5 Windows shards. Those 140 files
> hold 23,159 of the 25,247 test-seconds of a full Windows run on `main` (92%), because the
> Dolt-backed registry tests are among them. Each shard carried about 4,200 test-seconds on two
> workers, and three of the five reached the 40-minute job cap; a full run's 12 shards average
> 2,104. The cap bounds the shard count, not a shard's time, so the mitigation below did not hold.
> `[shards.windows]` now names `durations = "config/test-durations-windows.json"`, each test
> file's summed seconds from a full run's JUnit reports, and `seconds_per_shard = 2100`, the full
> layout's mean. The count is the larger of the file-count rule and the seconds rule, still
> capped at 12, so a stale table never plans fewer shards than (a). A file missing from the table
> weighs the table's mean. `select_tests.py record-durations` rewrites the table from a green full
> run's artifacts. That pull request now plans 12 Windows shards. Full mode, macOS and Linux are
> unchanged: their selected shards finished well under their caps.

> **Amendment (2026-12-02):** macOS now adds (b) as well. A pull request changing the
> session-name registry (#860) selected 142 of 367 files, so (a) gave one macOS shard, and that
> shard reached the 45-minute job cap at 97% with no failing test. A green full macOS run on
> `main` (run 46848359088) holds 11,519 test-seconds over its two shards, and those 142 files hold
> 8,083 of them (70%). `[shards.macos]` now names `durations = "config/test-durations-macos.json"`,
> recorded from that run by `select_tests.py record-durations`, and `seconds_per_shard = 5760`,
> the full layout's mean, so #860's selection plans 2 shards. `max_shards` stays 2, as the second
> 2026-11-30 amendment set it. Linux is unchanged.

**Pros:**

- Simple and deterministic; the worst case is today's layout.

**Cons:**

- File count is a rough proxy for time: the Dolt-backed files are many times slower than the
  median file.

##### (b) Shards from measured per-file durations stored from `main`

**Pros:**

- Balances wall time well.

**Cons:**

- A stored artifact per OS, stale and missing for new files.

##### Recommendation

> **Decision:** ✅ Resolved by Opus architect: (a) shards from the selected file count, capped at today's count
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-9; decision-topic=shard-count; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=shard count per os is the selected file count divided by a configured files-per-shard capped at the current shard count; applicability=scope:ci; outcome-id=file-count-shards; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

The proxy Con is mitigated by the cap, which bounds the worst case to today's wall time, and by
the existing `--durations=15` output, which T-09 reads to retune `files_per_shard` from
measurement. The node-id hash spreads one slow file's tests across shards.

---

<a id="d-10"></a>

#### D-10: No full suite on a pull request: ✅ Resolved by Opus driver

**Context.** The maintainer ruled (2026-12-01) that a pull request or merge-queue candidate never
runs the whole suite automatically, and that a partial or unverified run is never reported green.
Mergify stays the only publisher, so there is no merge path beside the queue. Before this
decision, a `[[full_triggers]]` path turned a pull request plan into `full`. Merge-queue
candidates run on `pull_request` events too, so the candidate also ran everything. Push,
schedule and dispatch runs (D-6) are diagnostic work on `main` and stay full.

The six rows split into two kinds:

- The selector rows (`scripts/select_tests.py`, `config/test-selection.toml`) and the CI
  workflow rows change how tests are chosen or launched. They do not change what a test body
  does. A bounded set of tests can observe them: the planner's tests, the CI selection
  contract, the whole-tree plan in `tests/test_select_tests_repo_inventory.py`, and the CI
  workflow contract tests. The pull request's own CI run also exercises the edited workflow.
- The root conftest, a root pytest plugin, `uv.lock`, `.python-version` and the non-lint tables
  of `pyproject.toml` run under every test. Their impact is known, and it is global.

A `[[full_triggers]]` row may name `tests`, in the `[[scanners]]` glob form. On a pull request,
a path in such a row selects those tests with the rule `bounded-trigger`, plus whatever its own
evidence selects. A row whose `tests` match no test file fails the plan, naming the row. The
options below are for the global rows, and for a change to a name the root conftest uses (D-4).
None of them ever runs the full suite on a pull request, and no size threshold rejects a
selection: a large valid selection is sharded like any other (D-9).

##### (a) Fail closed and wait

The plan records the path under `global_impact` and fails. The pull request waits; nothing
publishes it.

**Pros:**

- Meets the ruling with no network read.

**Cons:**

- A global-impact pull request can never merge through the queue, the only publisher.

##### (b) Fail closed until green dispatched full runs of the same tree exist

As (a), but the plan passes when global impact is its only blocker and every workflow in
`[dispatch_evidence]` (`ci.yml`, `ci-macos.yml`, `ci-windows.yml`) has a completed, successful
`workflow_dispatch` run whose head commit has the same tree as the commit under test. The plan
job reads the runs from the Actions REST API with the job's token and `actions: read`. It
records the accepting run ids, commits and URLs under `dispatch_evidence` in the plan JSON, and
the plan's other paths are selected as usual. Any API error, missing run, red run, run of
another event or run of another tree leaves the plan failed. Dispatching is an explicit act:
`gh workflow run <workflow> -r <branch>` for each workflow, then a re-run of the pull request's
checks.

The evidence is the tree, not the commit. On `pull_request` the commit under test is GitHub's
merge commit `refs/pull/N/merge`, created fresh for each run. On a merge-queue candidate it is
the merge commit of a draft pull request whose head Mergify creates at queue time. Neither can
carry a dispatched run, since a dispatch runs on a branch head before either exists. When the
branch is up to date with `main`, though, the pull request's merge commit and the candidate both
have the branch head's tree, so a dispatch on the branch head proves exactly the files they test.
If `main` moves first, the trees differ and the plan waits for a new dispatch.

**Pros:**

- Meets the ruling, and keeps global-impact pull requests on the queue.
- Equal trees mean equal files; the workflow files are part of the tree, so the dispatched runs
  used the same CI definition.
- Fails closed on every read problem, and the plan JSON names the runs it trusted.

**Cons:**

- Adds a network read and a token to the plan job.
- Only the 100 most recent dispatched runs of each workflow are read.
- The author must keep the branch up to date with `main` until the candidate is tested.

##### (c) Keep running the full suite for global rows

**Cons:**

- The automatic full run on a pull request that the ruling forbids.

##### Recommendation

> **Superseded in part by [D-12](#d-12) (2026-12-01):** the bounded rows stand. The dispatched-run acceptance in (b) is retired: a dispatched full run is a full-suite run, which the maintainer's contract rules out as proof for a pull request or a candidate. A global-impact plan now fails closed with no way through except changing the code, which is (a).

> **Decision:** ✅ Resolved by Opus driver (2026-12-01): (b) bounded rows select their declared tests; a global-impact plan fails closed until green dispatched full runs of the same tree exist
<!-- decision-record: chosen-option=(b); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=engineer -->
<!-- decision-lineage: decision-id=D-10; decision-topic=full-triggers-on-pull-requests; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a pull request plan never runs the full suite and a global-impact path fails it closed until green dispatched full runs of the same tree exist; applicability=scope:ci; outcome-id=dispatched-runs-of-same-tree; relation=amends; related-decision-id=D-2; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(b) is the only option that meets the ruling and still lets a global-impact pull request reach
the one publisher. Its first Con is bounded: the read uses the job's own read-only token, and
`tests/test_select_tests_dispatch_evidence.py` drives the plan through a fake API for every
failure path. The second is mitigated by dispatching shortly before queueing, which is when
the evidence is wanted. The third is the cost of tree identity, and is what makes the evidence
sound: in the baseline the conftest was in 12 of 150 commits, `pyproject.toml` in 10, a root
plugin in 3 and `uv.lock` in 2, with some overlap, so splitting such a change into its own
pull request keeps the wait short. The catch-all (D-6) still runs the full matrix on every
merge to `main`.

---

<a id="d-11"></a>

#### D-11: A merge-queue candidate is judged on its whole diff, with diagnostics naming each refusal's carrier: ✅ Resolved by Opus chief

**Context.** Mergify checks pull requests in parallel: each candidate is a draft pull request
(head branch `mergify/merge-queue/<id>`) whose code is `main`, then every pull request queued
ahead, then the one under test. Its diff from `main` carries every pull request ahead, so a
global-impact path that only a pull request ahead changed (a root pytest plugin, in the case
that raised this) refused the candidate, and the summary read as if the pull request under test
had caused it. The owner's correctness contract sets the bar: "cumulative selected coverage must
still include every included predecessor's impact; a genuinely unknown cumulative test-impact
calculation cannot become green because the unknown path was introduced by another PR". The
contract below was agreed on 2026-12-01 for this planner and the companion one, and replaces
two rules built earlier the same day.

##### (a) Judge the pull request under test on its own diff

Selection from the union, but global and unknown impact judged only on the batch's own diff.

**Cons:**

- Breaks the owner's contract: a predecessor's unknown or global impact never counts.

##### (b) Judge the union, and split refusals by carrier

Every path selects and refuses, but a global path only a pull request ahead carries is listed
apart, and the batch's own global paths need dispatched runs of the batch head merged onto `main`.

**Cons:**

- Two planners would compute two verdicts; the split and the extra tree rule add code that the
  verdict does not need.

##### (c) Judge the union; attribution is diagnostics only

- The verdict is the ordinary plan of the candidate's whole diff, merge-base(`main`, candidate
  head)..candidate head: selection, global impact and unknown impact exactly as for any pull
  request. Nothing is dropped for the pull requests ahead. There is no rejection by fraction and
  no fallback to the full suite.
- A planner failure on the union, or any unreadable input, is unknown impact and fails closed. No
  classification of one pull request's own diff hides an unknown path in the candidate.
- When the candidate is refused, diagnostics name the queued pull request that carries each
  refusal, for example "pytest_select_plan.py: carried by #754, queued ahead". They never change
  the mode, the shards or the exit status.
- The queued pull requests come from the `pull_requests` list of the fenced `yaml` block in the
  draft body's `<details>` section "Metadata for CI tooling, read by `mergify ci`", in queue
  order with the pull request under test last. Each one's own merge-base..head plan, read from
  its REST record's base and head commits, names the refusals it carries. Mergify's captured
  drafts list only the batch there, so a refusal no listed pull request carries is named from an
  ordinary plan of the span the pull requests ahead add, `queue_base_sha` to
  `checking_base_sha`: "carried by the pull requests queued ahead (<queue base>..<checking
  base>)". That span is in the candidate's own history, so it needs no API read. A failed read,
  or a fetch over `[merge_queue] fetch_timeout_seconds` (120), marks the carrier unavailable;
  malformed yaml means no diagnostics. The plan job writes its GitHub outputs before the
  diagnostics run, so a slow or failing diagnostic cannot delay or lose the verdict. The
  verdict never depends on the body.
- The body is trusted only when the event's `pull_request.user.login` is exactly
  `mergify[bot]` and its head repository is this repository. Any other author or a fork, even on
  a `mergify/merge-queue/` branch, plans as an ordinary pull request with no diagnostics. The
  body, the author and the head repository reach the plan step through its `env:` block; the
  step writes the body to a file the planner reads, and no `${{ }}` inside `run:` expands pull
  request text.
- The batch-tree rule of the earlier (b) is dropped: D-12 retires D-10(b)'s dispatched-run
  rule, so a candidate's global impact is handled like any pull request's and fails closed.

**Pros:**

- Meets the owner's contract: the verdict covers every included pull request's impact.
- One verdict rule for both planners, identical to an ordinary plan of the same union.
- The cause of a refusal is visible without any input able to change the verdict.

**Cons:**

- A candidate behind a global-impact pull request fails until that pull request leaves the
  queue; the wait rests on Mergify resetting the candidates behind a failed one.
- A real red test from a pull request ahead can dequeue the pull request behind it.
- A refusal carried by an unlisted pull request ahead is named by its span, not its number,
  and fetching the queued pull requests' commits costs up to the fetch timeout.

##### (d) One candidate at a time (`max_parallel_checks: 1`)

**Cons:**

- The queue checks one pull request at a time, so throughput falls to one per CI run.

##### Recommendation

> **Decision:** ✅ Resolved by Opus chief (2026-12-01, the contract shared with the companion planner): (c) the verdict is the ordinary plan of the candidate's whole diff; attribution of each refusal to its queued pull request is diagnostics only
<!-- decision-record: chosen-option=(c); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->
<!-- decision-lineage: decision-id=D-11; decision-topic=merge-queue-candidate-disposition; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a merge-queue candidate's verdict is the ordinary plan of its whole diff, and naming the queued pull request behind each refusal is diagnostics that never change the verdict; applicability=scope:ci; outcome-id=union-verdict-attribution-diagnostics; relation=amends; related-decision-id=D-10; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

> **Post-build review:** the commits-API read this section once declared as a deviation from the shared contract ("Keep REST only for each queued PR's base and head shas") is gone: a refusal no listed pull request carries is now named from a plan of the `queue_base_sha`..`checking_base_sha` span, which is local git history. REST stays limited to each listed pull request's record.

(c) meets the owner's contract with the least code that can change a verdict: none beyond the
ordinary plan. (a) and (b) were built first and replaced before either shipped.

The first two Cons are inputs to the concurrency decision, not to this one. The
[parallel checks](https://docs.mergify.com/merge-queue/parallel-checks/) page says a failed
candidate dequeues "the pull request it added ... right away, without waiting for the checks
ahead of it", and every check running on top of it starts again without it. The draft body
says: "If a pull request ahead fails or leaves the queue without merging, this batch is
requeued and checked again on a new draft". So a candidate refused for a pull request ahead is
planned again once that pull request leaves, but a red caused by pull request 1 can dequeue
pull request 2 if candidate 2 reports first. The chance grows with `max_parallel_checks`; the
fix is to queue pull request 2 again (`mergify queue add`). Both must be confirmed on the first
live run with two candidates in flight. The third Con is bounded: the reads use the job's
read-only token, every failure only marks a carrier unavailable, and
`tests/test_select_tests_merge_queue.py` compares every candidate verdict with the ordinary plan
of the same commit, including a captured draft body and altered ones.

---

<a id="d-12"></a>

#### D-12: A derived selection for root-conftest name reach and the selection plugin: ✅ Resolved by Opus chief

**Context.** The maintainer's contract (2026-12-01): never run the full suite on pull requests
or merge-queue candidates, and a candidate's cumulative selected coverage must still include
every included predecessor's impact. A dispatched full run (D-10(b)) is a full-suite run, so it
is not merge proof either. Two of D-10's global cases have an impact the planner can bound from
the tree itself: a change to a name the root conftest uses (D-4), and a change to the
`pytest_select_plan.py` plugin. The other global rows (the conftest file itself, the other root
plugins, `uv.lock`, `.python-version`, the non-lint parts of `pyproject.toml`) are out of scope
here and keep failing closed.

##### (a) Derive a selected set; fail closed only where the impact cannot be bounded

Root-conftest name reach. The planner parses `tests/conftest.py` at the head. Each top-level
function or class is a unit: a hook (a `pytest_*` function), an autouse fixture, a fixture, or a
plain helper. A fixture whose `autouse` is not the constant `False` counts as autouse.
Decorators, default values and annotations run at import, so they belong to the conftest's
import-time code, as do all other top-level statements except imports. A unit reaches a changed
name when its body names it:

- a name bound from the module (`from ai_cli.main import cli`, at any scope);
- an attribute through an alias (`main.cli`, `ai_cli.main.cli`);
- a dotted string (`patch("ai_cli.main._auto_update_if_stale")` names exactly that name);
- `setattr`, `monkeypatch.setattr` or `patch.object` on the module with a constant name.

A unit also reaches it when it names, or requests as a parameter, another unit that does. A
changed name is a top-level definition or assignment the diff touches, or an import binding it
moves, as D-4 computes. When the name's reach includes a hook, an autouse fixture or import-time
code, the change runs for every test: the plan fails closed as `global-impact`. Otherwise the
selection is the union of:

- every test file naming a reaching fixture or helper (a parameter, `usefixtures`, a call or a
  `from conftest import`), with the rule `conftest-reach`;
- every test file importing a test helper module that names one;
- every test the module's own rules select for the name (D-2, D-4).

A changed statement that binds no name (an `if`, a call, a `try`) in a module the conftest
imports at import time, directly or through those modules' own top-level imports, runs for every
test, so it fails closed as `global-impact` too.

Unknown impact fails closed, naming the conftest line: a star import from the module, a computed
`getattr`/`setattr` name on it, the module object passed on whole (`vars(module)`, an argument),
a computed `getfixturevalue`, `exec`, `eval` or a computed `import_module` anywhere in the
conftest, a nested `conftest.py` naming a reaching fixture or helper (only the root conftest is
followed), or a changed module that does not parse.

The selection plugin. `pytest_select_plan.py` moves out of the global `pytest-plugins` row into
a bounded row naming `tests/test_pytest_select_plan.py`; its other rules (name convention, path
literals) still apply. It is loaded only by `-p pytest_select_plan` and decides which test files
are collected and that each chosen file collected items. It changes no test body. Its own tests
drive it through pytest with real plans, so a change that mis-selects or stops refusing a broken
plan fails there. This assumes the plugin keeps that role: a change that made it alter what a
test does at run time would no longer be covered by its own tests.

The memory guard (2026-12-05). `pytest_memory_guard.py` also leaves the global `pytest-plugins` row
for a bounded `memory-guard` row. It is loaded by the `addopts` in `pyproject.toml`, so every pytest
process runs it, and it sets address-space limits, a watchdog and a notice file. The row selects the
guard's own tests, which cover the limit, watchdog and cleanup paths, plus four test files that start
real pytest sessions through the root `addopts` (the selection plugin, the shard plugin, the terminal
group plugin and the planner's run mode). This is a bounded selection, not full-suite coverage: a guard
change that only misbehaves under a test no selected file exercises is not caught by the pull request.
The other root pytest plugins stay global.

Predecessors on a candidate. Both derivations are ordinary selection rules, and a candidate's
verdict is the ordinary plan of its whole diff (D-11), so a path a pull request ahead changes
selects them on the candidate behind it: its obligations are kept. A global or unknown impact
on such a path refuses the candidate, and D-11's diagnostics name the pull request ahead that
carries it.

The planner assumes:

- Test-file granularity. A file naming a reaching fixture or helper anywhere is selected whole.
- Assignments and imports in an imported module bind names and do nothing else at import.
- A unit's reach follows names textually inside the conftest, so a local variable sharing a
  unit's name over-selects; it never under-selects.
- A test reaches a conftest unit only by naming it. A fixture requested by a name built at run
  time is not seen unless it is the conftest's own `getfixturevalue`, which fails closed.

**Pros:**

- A change to `cli()` in `main.py`, which today fails closed through `run_cli`, plans a selected
  set.
- The global and unknown cases still fail closed, and now name the conftest unit and line.

**Cons:**

- The assumptions above are not checked by the planner.
- More conftest analysis code to keep correct.

##### (b) Keep failing closed (D-10(a))

**Cons:**

- Every change to a name a conftest helper uses blocks its pull request, though the helper's
  callers are known.

##### (c) Accept dispatched full runs (D-10(b))

**Cons:**

- A full-suite run as merge proof, which the contract rules out.

##### Recommendation

> **Decision:** ✅ Resolved by Opus chief (2026-12-01): (a) derive a selected set for root-conftest name reach and the selection plugin; global and unknown impact fail closed, and no dispatched run is accepted
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->
<!-- decision-lineage: decision-id=D-12; decision-topic=derived-selection-for-global-rows; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a change to a name the root conftest uses selects the tests reaching it through non-autouse fixtures and helpers and a change to the selection plugin selects its own tests while global and unknown impact fail closed with no dispatched-run acceptance; applicability=scope:ci; outcome-id=derived-selection; relation=supersedes; related-decision-id=D-10; supersedes=D-10; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) follows the contract: nothing on a pull request or a candidate runs the full suite, and the
cases the planner cannot bound refuse. The first Con is mitigated by failing closed on every
construct the analysis cannot resolve, and by the catch-all (D-6), whose miss report turns a real
miss into a named rule change. The second is bounded by the entry-point tests in
`tests/test_select_tests_global_rows.py`.

---

<a id="d-13"></a>

#### D-13: Patched-out autouse targets and edits to the root conftest: ✅ Resolved by Opus chief

**Context.** Under D-12 a real pull request still failed closed for two reasons. First, its
`main.py` change touched the body of `_auto_update_if_stale`, which an autouse fixture names
only to replace it: `with patch("ai_cli.main._auto_update_if_stale"): yield`. Second, it
changed `tests/conftest.py` itself, by adding a plain helper that four tests call. The
`root-conftest` row made any edit to that file global. Neither change runs under every test.

##### (a) Count a replace-only reference by name, and classify each conftest hunk

Replace-only references. A conftest reference is replace-only when it only swaps the name
out:

- the target string of `patch(...)`, `mock.patch(...)`, `mocker.patch(...)`, or the string form
  of `monkeypatch.setattr` or `monkeypatch.delattr`;
- the module and constant name of `setattr`, `delattr`, `monkeypatch.setattr`,
  `monkeypatch.delattr` or `patch.object`.

A `patch` carrying `wraps`, `autospec`, `spec` or `spec_set` reads the original, so it stays a
full reference. So does reading the name anywhere else in the same part of the conftest
(`real = main._dolt_server_script`). A replace-only reference reaches the changed name only
when the change removes it: a definition, assignment or import binding that is gone at the
head, where `patch` would fail for every test. A change to the body of a name still bound at
the head does not reach it, so a patched-out target in an autouse fixture is not global.

Edits to the root conftest. A modified `tests/conftest.py` is planned from its changed
top-level statements, on both sides, instead of the `root-conftest` row:

- a hook (`pytest_*` or a `hookimpl`) or an autouse fixture, on either side: global;
- an import, or any other statement that binds no name (an `if`, a call, a `try`): global,
  since it runs when the conftest loads;
- an assignment whose value calls anything: global, for the same reason;
- a plain helper, a non-autouse fixture, a class, or an assignment with no call: a changed
  conftest name. Its reach is D-12's: every conftest unit naming it, transitively. If that
  reach includes a hook, an autouse fixture or import-time code, the change is global.
  Otherwise the selection is every test file naming a reaching unit, its fixture name or the
  changed name, directly or through a test helper module, with the rule `conftest-edit`;
- an `exec`, `eval`, a computed `getfixturevalue` or a computed import anywhere in the
  conftest, a nested `conftest.py` naming a reaching unit, or a side that does not parse:
  unknown impact.

The conftest's own path-literal, scanner and map rows still apply. The import rule does not: a
test importing `conftest` observes only the names it imports, and those are covered by the
naming rule. An added or deleted `tests/conftest.py` stays on the `root-conftest` row, and so
does the whole-tree inventory plan.

The planner assumes:

- A function-scoped autouse fixture that patches a name is active whenever a test body runs.
  Code that runs before it sets up, such as a session fixture's setup, could still call the
  real body. The planner does not look for that.
- A default value or an annotation in a helper's signature matters only to the helper's
  callers.

**Pros:**

- The real case plans a selected set, and every fail-closed case keeps its own test.
- A conftest refusal names the unit, its kind and the line.

**Cons:**

- The two assumptions above are not checked by the planner.
- Edits to the conftest are now judged by the planner, not by a declared row.

##### (b) Keep both global (D-12 as built)

**Cons:**

- A change to any helper the conftest patches out, or any edit to the conftest, can never
  merge.

##### Recommendation

> **Amended by [D-19](#d-19) (2026-12-10):** a top-level import the diff deletes, whose modules all stay in the conftest's import-time closure, is planned as removed names; an added, changed or unresolvable import stays global as below.

> **Decision:** ✅ Resolved by Opus chief (2026-12-01): (a) a replace-only conftest reference reaches a change only when it removes the name, and an edit to the root conftest is planned from its changed statements, with hooks, autouse fixtures, import-time code and unresolvable references failing closed
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->
<!-- decision-lineage: decision-id=D-13; decision-topic=patched-out-targets-and-conftest-edits; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a conftest reference that only patches a name out reaches a change only when the change removes that name, and an edit to the root conftest selects the tests naming its changed plain helpers and fixtures while hooks autouse fixtures import-time code and unresolvable references fail closed; applicability=scope:ci; outcome-id=replace-only-and-conftest-edits; relation=amends; related-decision-id=D-12; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps D-12's rule that nothing on a pull request runs the full suite, and every case it
cannot bound still refuses. The first Con is the cost of reading `patch` as replacement. A test
that calls the real body before the autouse fixture is active names the body or its caller, so
the symbol rules select it. The second Con is bounded by the entry-point tests in
`tests/test_select_tests_conftest_edits.py`, one per fail-closed kind.

---

<a id="d-14"></a>

#### D-14: A uv.lock diff walked to its importers, and pyproject.toml planned per table: ✅ Resolved by Opus chief

**Context.** After D-12 and D-13, `uv.lock` and `pyproject.toml` were still whole-file global
rows. A modified one made every pull request touching it fail closed, though most lock changes
move one package and most `pyproject.toml` changes touch one table. An added or deleted file,
and `.python-version`, stay global.

##### (a) Plan each file from what its diff changes

`uv.lock`, named under `[lock] path`. Both sides are parsed with `tomllib`. A package is
changed when its `[[package]]` entry differs, or when it is added or removed:

- The project's own entry (an `editable` or `virtual` source) selects nothing. Its changes
  mirror `pyproject.toml`, which is planned on its own.
- Any change outside `[[package]]` except `revision` (`requires-python`,
  `resolution-markers`, `manifest`) is global.
- A package in the test runner's closure is global: the `[lock] runner` packages and every
  package they depend on, on either side. `[lock] runner` lists pytest and every distribution
  in the test environment that registers a `pytest11` entry point, since pytest loads those
  plugins into every session (today `pytest-xdist`, `pytest-cov`, `pytest-randomly`,
  `pytest-timeout`, `anyio`, `libtmux` and `platformdirs`).
  `tests/test_select_tests_runner_plugins.py` reads the entry points from `importlib.metadata`,
  plans a lock change to each such package and fails unless the plan is global, so a newly
  added plugin package fails CI rather than under-selecting.
- A package imported by the root conftest or by a root pytest plugin is global.
- Otherwise the package and every package that depends on it, on either side, are walked
  to their import names: `[[import_names]]` rows, else the package name lower-cased with `-`
  as `_`. A test importing one is selected. A source module importing one selects what a change
  to that module selects (D-2; for a symbol hub, the names its import binds, as in D-4's
  nearest-importer rule). Each selection carries the rule `locked-package` and the chain, for
  example `pygments 2.19 -> 2.20 <- rich`.
- A package nothing imports is unknown impact: the plan fails naming it and the
  `[[import_names]]` row that would map it.

`pyproject.toml`, named under `[pyproject] path`. Both sides are flattened to dotted keys,
and each changed key goes to the longest `[[pyproject_tables]]` row, or a
`[[lint_only_tables]]` row, whose table prefixes it:

- `global` (the build system, the console scripts, the package build, pytest's options) is
  global.
- `markers` (`tool.pytest.ini_options.markers`) selects the tests naming each marker added,
  removed or redescribed.
- Every other row, and a lint-only table, selects only the tests that read the file (its
  path-literal, scanner and map rows). A dependency table's installed effect is in `uv.lock`,
  which CI syncs with `--locked`, so a table changed without its lock fails that step.
- A key no row covers is unknown impact, naming the table.

CI workflow hunks are not mapped to their jobs. A change to `ci.yml`, `ci-macos.yml` or
`ci-windows.yml` keeps the bounded `ci-workflows` row (D-10), which selects five contract test
files: `test_ci_runner_fallback_contract.py` (946 lines), `test_ci_lock_assertion.py` (183),
`test_ci_selection_workflows.py` (111), `test_mergify_queue_contract.py` (68) and
`test_ci_minutes.py` (54), about 14 s together, measured 2026-12-01. Mapping each hunk to the job
it sits in would drop at most three of those files. It would also risk a miss: a contract test
that loops over every job names none of them, so a job-name match cannot tell it from an
unrelated test. The planner is standard-library only, with no YAML parser, so the mapping
would rest on indentation and on matching job names as words. And the pull request's own CI run
exercises the edited workflow anyway.

The planner assumes:

- A package's import names are its `[[import_names]]` modules, or its normalised name. A
  package whose modules are named otherwise and that no row declares is reported unknown, not
  missed.
- Importing a package outside the runner closure and the conftest affects only the code that
  imports it.

**Pros:**

- A one-package bump or a version or marker edit selects a bounded set.
- The runner closure, the conftest's imports and pytest's options still fail closed.

**Cons:**

- The `[[import_names]]` table needs a row for every package whose module name differs.
- A package used only through a plugin entry point that nothing imports is reported unknown.

##### (b) Keep both files global

**Cons:**

- Every dependency bump blocks its pull request.

##### Recommendation

> **Amended by [D-18](#d-18) (2026-12-10):** a runner-closure package selects the declared `[lock] runner_tests` smoke set when that key is set; without it the runner closure stays global as below.

> **Decision:** ✅ Resolved by Opus chief (2026-12-01): (a) a modified uv.lock selects the tests reaching each changed package through its importers, and a modified pyproject.toml is planned per table; the runner closure, the conftest's imports, pytest's options, the build and unmapped packages or tables fail closed
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->
<!-- decision-lineage: decision-id=D-14; decision-topic=lock-and-pyproject-derivation; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a modified uv.lock selects the tests importing each changed package or a package depending on it while the test-runner closure conftest imports and unmapped packages fail closed and a modified pyproject.toml is planned per table with pytest options and the build global; applicability=scope:ci; outcome-id=lock-and-pyproject-per-change; relation=amends; related-decision-id=D-10; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps every unbounded case failing closed. The first Con is bounded by the unknown-impact
failure, which names the row to add. The second is the same failure working as intended.

---

<a id="d-15"></a>

#### D-15: Code only session-end hooks reach: ✅ Resolved by Opus driver

**Context.** A change to code that a root-conftest pytest hook reaches fails closed as global
impact (D-12, D-13). Since no full-suite run is merge proof, such a change can never merge. The
case that raised this was a process-leak guard: `pytest_sessionfinish` in `tests/conftest.py`
reaches `find_surviving_pytest_processes`, and a fix to that helper was refused.

Three hooks run only after every test has finished: `pytest_sessionfinish`,
`pytest_unconfigure` and `pytest_terminal_summary`. Code they reach cannot change how a test
body runs, whether it is collected, or its outcome. It can still fail the session, and so fail
the CI job.

##### (a) Session-end reach selects the tests naming it

A conftest unit whose name is listed under `[hooks] session_end` in
`config/test-selection.toml` is a session-end hook. Reach by a session-end hook alone is no
longer global. A change that only session-end hooks reach selects the test files naming the
changed unit, or a conftest unit reaching it, with D-12's `conftest-reach` rule, and D-13's
`conftest-edit` rule for a change to the hook's own body. Reach by any other hook (configure,
collection, runtest, fixture or makereport hooks), by an autouse fixture or by import-time code
stays global.

The evidence is the pull request's own selected run. Every pytest session runs the session-end
hooks, so each OS lane's selected run executes the changed code once its tests finish. A
session-end failure fails that lane. The tests naming the code check what it does.

**Pros:**

- A session-lifecycle guard can be fixed and merged on its own tests.
- The hook list is config, so adding a hook is a reviewed config change.

**Cons:**

- A session-end hook can still set the session's exit status. A change that wrongly cleared a
  failure would pass its own run; only the tests naming the code check that.
- A session-end hook that writes state a later session reads, such as a cache file, is not
  followed across sessions.

##### (b) Move session-lifecycle guards into their own plugin module

Give the module a bounded row, as D-12 does for the selection plugin.

**Cons:**

- The move itself removes a hook from the conftest, and that edit fails closed.

##### Recommendation

> **Decision:** ✅ Resolved by Opus driver (2026-12-01): (a) code that only the session-end hooks `pytest_sessionfinish`, `pytest_unconfigure` and `pytest_terminal_summary` reach selects the tests naming it, with the pull request's own selected run exercising the hooks; any other hook, an autouse fixture or import-time code stays global
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->
<!-- decision-lineage: decision-id=D-15; decision-topic=session-end-hook-reach; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a change only root-conftest session-end hooks reach selects the tests naming it with the pull request's own selected run as the exercise while reach by any other hook an autouse fixture or import-time code stays global; applicability=scope:ci; outcome-id=session-end-reach-selected; relation=amends; related-decision-id=D-12; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps every hook that can change a test's run failing closed. (b) cannot pass the planner
it is meant to satisfy. The Cons are bounded. The shipped session-end hook reports leaked
processes and reaps them, and it only ever turns a session red. It writes nothing a later
session reads, and the leak-guard tests name the helpers it calls.

---

<a id="d-16"></a>

#### D-16: Lock packages nothing imports, declared with the tests that run them: ✅ Resolved by Opus chief

**Context.** Under D-14 a changed `uv.lock` package that no file imports, and that no imported
package depends on, is unknown impact. Command-line tools are in that state, such as the linter,
the type checker and the hook runner: tests and CI run them as programs, not as imports. So every
bump of one fails its pull request.

##### (a) A declared row maps a lock package to the tests that exercise it

A `[[lock_packages]]` row in `config/test-selection.toml` names a `package`, the `tests` that run
it (in the `[[scanners]]` glob form), and a non-empty `reason`. D-14's walk up the packages that
depend on a changed one also stops at a declared row, so a changed package that a row declares,
or a package one of them depends on, selects that row's tests with the rule `lock-package`,
alongside anything its importers select. A row whose tests match no test file fails the plan,
naming the row. A package nothing imports and no row reaches stays unknown impact. A row does
not override the test-runner closure or the conftest's imports, which stay global.

Measured on the shipped lock (2026-12-01): a version bump of each of its 81 packages, planned one
at a time, left 34 unknown. They come from five roots, the development dependencies that
nothing imports as their package name: `ruff`, `pyright`, `pre-commit`, `copier` and
`google-genai`, with the 29 other packages each of them pulls in. `google-genai` was not a tool. The source
imports it as `from google import genai`, and the import walk recorded only `google`, so an
import of a submodule from its parent now also counts as an import of `<parent>.<name>`. The
other four get rows, each naming the tests that run the tool or check its configuration:

| Package | Tests | Why |
|---|---|---|
| `ruff` | `test_ruff_pin_integrity.py`, `test_check_ruff_version_sync.py` | run ruff and check its pin |
| `pyright` | `test_local_gate_matches_ci_lint.py` | checks the pyright hook against the lint job |
| `pre-commit` | `test_commit_msg_hook.py`, `test_local_gate_matches_ci_lint.py` | run a hook through pre-commit, read its config |
| `copier` | `test_copier_update.py`, `test_copier_update_parity_whitespace.py`, `test_copier_update_unchanged_conflicts.py` | run the copier command |

The lint job runs `ruff`, `pyright` and `pre-commit` on every pull request, which covers the rest
of their behaviour. After the rows and the import fix, the same per-package replay leaves no
package unknown: 62 select a bounded set and 19 stay global (the runner closure and packages the
conftest or a root plugin imports).

**Pros:**

- A tool bump plans a bounded set, named in a reviewed config row.
- An undeclared tool still fails closed.

**Cons:**

- A row's tests are declared by hand, so a new test that runs the tool needs the row updated.

##### (b) Keep tool packages unknown

**Cons:**

- Every tool bump blocks its pull request.

##### Recommendation

> **Decision:** ✅ Resolved by Opus chief (2026-12-01): (a) a `[[lock_packages]]` row maps a lock package nothing imports to the tests that run it; an undeclared one stays unknown impact
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=interactive -->
<!-- decision-lineage: decision-id=D-16; decision-topic=declared-lock-packages; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a changed uv.lock package nothing imports selects the tests a lock_packages row declares for it and stays unknown impact when no row declares it; applicability=scope:ci; outcome-id=declared-lock-package-rows; relation=amends; related-decision-id=D-14; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps the unknown case failing closed and names the remedy. The Con is the same cost a
`[[map]]` row carries, and the catch-all (D-6) names a missed test as a rule change.

---

<a id="d-17"></a>

#### D-17: A declared root-conftest guard, bounded to its own tests: ✅ Resolved by Opus engineer

> **Amended by [D-20](#d-20) (2026-12-12):** import-time reach through a changed root-conftest helper that a row declares is bounded to that row's tests; a changed import-time statement stays global.

**Context.** Under D-12 and D-13 an edit to an autouse fixture in `tests/conftest.py`, or to a
name one reaches, fails the plan closed as global impact, and D-12 forbids the full suite on a
pull request or a merge-queue candidate. Together they mean a suite-wide guard fixture can never
be edited, and a split-off pull request fails the same way. Measured on a pull request that
moves the desktop-escape toast guard from one notification library to another: the plan failed
with `tests/conftest.py _refuse_real_plyer_toasts, an autouse fixture, changed (lines
1974-1988)`. The change renames the fixture, replaces the stand-in class and changes the module
name it shadows; no test body changes.

##### (a) A declared row bounds named conftest units to the tests that drive them

A `[[conftest_guards]]` row in `config/test-selection.toml` names the conftest `units` it covers
(function, fixture, class or binding names; a renamed unit lists both names), the `tests` that
exercise them (in the `[[scanners]]` glob form) and a non-empty `reason`. When the reach of a
change, through D-12 or D-13, finds a hook or autouse fixture that a row declares, that unit is
bounded: the change selects the row's tests with the rule `bounded-guard`, alongside whatever its
other rules select. A changed autouse fixture or hook that a row declares is bounded the same way.
Every undeclared hook, autouse fixture, import-time statement and unknown-impact construct still
fails closed, so a binding that a declared guard and an undeclared autouse fixture both read stays
global. A binding is bounded only when its assignment calls nothing; one that calls something is
import-time code and stays global.

A row with no units or no tests is a config error and the planner exits 2. When a row is
consulted, a unit the conftest defines on neither side of the diff, or tests that match no test
file, fail the plan and name the row. A rename therefore lists both names until it merges, and the
next edit to the guard drops the old one.

The first row is the desktop-escape toast guard: `_refuse_real_plyer_toasts`,
`_refuse_real_windows_toasts`, `_RefusingPlyerNotification`, `_RefusingToast`,
`_RefusingWindowsToaster` and `_DESKTOP_ESCAPE_IMPORT`, with
`tests/test_desktop_escape_guard.py` and `tests/test_notifications.py`. Those are the only test
files that name the guard, the shadowed module or the notifier branch it stands in for. The guard
shadows one module in `sys.modules` so a test cannot raise a real toast; it changes no test body,
and its own tests drive the refusal. The measured change plans `selected` with this row.

**Pros:**

- A guard fixture can change, on a bounded set named in a reviewed config row.
- An undeclared autouse fixture or hook still fails closed.

**Cons:**

- The row's tests are declared by hand. A guard that changes behaviour some other test relies on
  would not select that test.
- A stale old name in a row blocks the next edit to that guard until it is dropped.

##### (b) Keep every autouse edit global

**Cons:**

- A suite-wide guard can never change, since a split-off pull request fails the same way.

##### Recommendation

> **Decision:** ✅ Resolved by Opus engineer (2026-12-05): (a) a `[[conftest_guards]]` row bounds the hooks and autouse fixtures it names to the tests it declares; every undeclared one still fails closed
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=engineer -->
<!-- decision-lineage: decision-id=D-17; decision-topic=declared-conftest-guards; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a change whose hook or autouse reach in the root conftest runs only through units a conftest_guards row declares selects that row's tests and every undeclared hook autouse fixture or import-time statement still fails closed; applicability=scope:ci; outcome-id=declared-conftest-guard-rows; relation=amends; related-decision-id=D-13; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps D-12's contract: nothing on a pull request runs the full suite, and an undeclared
global unit still refuses. The first Con is bounded by the guard's job: it refuses an escape,
and a test that relies on that refusal requests the opt-out fixture or names the stand-in, so it
is among the row's tests; the catch-all (D-6) names a real miss as a row change. The second Con
names its own remedy in the failure message. The entry-point tests in
`tests/test_select_tests_conftest_guards.py` cover the bounded edit, both fail-closed cases and
both config refusals.

---

<a id="d-18"></a>

#### D-18: A test-runner lock change, planned on a declared smoke set: ✅ Resolved by Opus engineer

**Context.** Under D-14 a `uv.lock` change to a package in the test runner's closure (the
`[lock] runner` packages and everything they depend on) fails the plan closed as global impact,
and D-12 rules out every way through. So a version bump of pytest, one of its plugins or one of
their dependencies can never merge, whether a person or the dependency bot opens it. The bot's
weekly lock maintenance hit the same refusal every week. Measured at the base of this change: no
module under `src/` imports any runner package, and one test file imports `libtmux`. The
runner's impact is therefore the way every test runs, not what any application code does.

The maintainer's rule is that a pull request runs the tests its change selects and the full suite
runs against `main` (2026-11-24). `ci.yml` runs the full suite on every push to `main` (D-6) and
on a nightly schedule.

##### (a) A declared smoke set for a runner-closure change

`[lock] runner_tests` names test files in the `[[scanners]]` glob form, and `runner_reason` says
why they stand for the runner. A changed package in the runner closure selects those files with
the rule `lock-runner`. The smoke set stands in for the conftest, the root plugins and the test
files and helpers that import a runner package. A source module that imports one is still walked
to its tests, so a later application import of a runner package is not hidden. Without
`runner_tests`, the change stays global as before. A smoke set that matches no test file fails
the plan and names the key. `runner_tests` without a `runner_reason` is a config error.

The set is the five files that start real pytest sessions through the root `addopts` (the memory
guard, selection plugin, shard plugin and terminal group plugin tests, and the planner's run
mode; the same files as D-12's memory-guard row), plus `tests/test_session_launch_integration.py`,
the one test that drives tmux through `libtmux`. Measured on a throwaway commit that bumps
`pytest`, `pluggy` or `pytest-xdist` in the real `uv.lock`: each plan exits 0 as `selected` with
16 files, the 6 smoke files and 10 that read `uv.lock` by path. Before this change each failed
closed.

**Pros:**

- A runner bump can merge through the queue, on the rule the maintainer stated.
- The pull request's own selected run also runs under the new versions, on every lane.
- A non-runner package the conftest or a root plugin imports still fails closed beside it.

**Cons:**

- A smoke set is not full coverage. A bump that breaks only a test outside the set is caught
  after the merge, by the push run on `main` or the nightly run, not by the pull request.
- The set is declared by hand and can drift from what the runner touches.

##### (b) Pin the runner closure and say so

**Cons:**

- A deliberate bump is also global, so the packages stay frozen for good, security fixes
  included.

##### (c) A maintainer-run refresh pushed to `main`

**Cons:**

- A second publisher beside Mergify, which D-10 rules out.

##### (d) Accept dispatched full runs

**Cons:**

- A full-suite run as merge proof, which D-12 rules out.

##### Recommendation

> **Decision:** ✅ Resolved by Opus engineer (2026-12-10): (a) `[lock] runner_tests` selects a declared smoke set for a runner-closure lock change; without it the change stays global, and the full suite on every push to `main` and nightly is the backstop
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=engineer -->
<!-- decision-lineage: decision-id=D-18; decision-topic=runner-closure-lock-smoke-set; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a uv.lock change to a package in the test runner closure selects the declared runner_tests smoke set standing in for the conftest root plugins and test files and helpers importing it while source importers are still walked and the change stays global without runner_tests; applicability=scope:ci; outcome-id=declared-runner-smoke-set; relation=amends; related-decision-id=D-14; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps D-12's contract: nothing on a pull request runs the full suite, and nothing passes
without a selected run. It is a two-way door: deleting `runner_tests` restores the global
refusal. The first Con is bounded by the backstop. The push run on the merge commit runs every
test on every lane, so a miss shows up as a red `main` within one run of the merge, and reverting
one commit restores the previous lock. The second Con is bounded by the source-importer walk,
which keeps an application import of a runner package visible, and by the reason string, which
the plan prints on every selected item. The entry-point tests in
`tests/test_select_tests_lock_runner.py` cover the smoke selection with a helper importing pytest,
a runner package a source module imports, a conftest import beside a runner bump, and a smoke set
matching no file. Confidence: high.

---

<a id="d-19"></a>

#### D-19: A deleted root-conftest import whose modules stay loaded: ✅ Resolved by Opus engineer
<!-- format-decision:begin id="D-19" task="none" -->

**Context.** Under D-13 every changed top-level import in `tests/conftest.py` fails the plan
closed as import-time code, and D-12 accepts no full-suite run as proof. So no pull request can
drop an import from the root conftest. A refactor that moves a module-level name out of
`main.py` has to change the conftest line that imports it, and that pull request can never
merge. A deleted import adds no import-time work: every module it named still loads when the
conftest loads, as long as another top-level import still reaches it. What changes is which
names the conftest binds, and D-13 already plans a changed name.

##### (a) Plan a deleted import as removed names when its modules stay loaded

A top-level import that exists only on the base side, with no head import binding any of its
names, is planned like a changed binding: each name it bound seeds D-13's reach. A hook,
autouse fixture or import-time unit that still names a removed name keeps the change global.
The rule applies only when every module the import named resolves in the repository and is
still in the head conftest's import-time closure, the closure D-13 already computes from the
conftest's top-level imports and theirs. An added or changed import, a typing-only import, an
import of a module outside the repository, and a module that drops out of that closure all stay
global as before.

**Pros:**

- A pull request can move a name out of the module the conftest imported it from.
- The planner never guesses about modules it cannot see, because an unresolved module fails closed.

**Cons:**

- The rule trusts the closure. A module loaded at import time through a path the closure misses, such as a computed import, would be missed too.
- Tests that use the removed name are found only by naming it, as for any other changed binding.

##### (b) Keep every changed import global (D-13 as built)

**Pros:**

- Nothing about the conftest's imports is judged by the planner.

**Cons:**

- No pull request can drop a root-conftest import, so moving a name the conftest imports can never merge.

##### Recommendation

> **Decision:** ✅ Resolved by Opus engineer (2026-12-10): (a) a top-level import the diff deletes from the root conftest, whose modules all stay in the head conftest's import-time closure, is planned as removed names; an added, changed, typing-only or unresolvable import, or one whose module drops out of the closure, stays global
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=engineer -->
<!-- decision-lineage: decision-id=D-19; decision-topic=deleted-root-conftest-import; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=a top-level import deleted from the root conftest whose named modules all stay in the head conftest import-time closure is planned as removed name bindings while added changed typing-only or unresolvable imports and imports whose module leaves the closure stay global; applicability=scope:ci; outcome-id=deleted-import-as-removed-names; relation=amends; related-decision-id=D-13; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps D-12's contract: nothing on a pull request runs the full suite, and nothing passes
without a selected run. A deleted import adds no import-time work while its modules stay loaded,
so the only change left is the names it bound, which D-13's reach already plans. The first Con
is bounded by D-13's own rule: a computed import anywhere in the conftest already fails the plan
as unknown impact. The second Con is the same limit every changed binding has. It is a two-way
door: removing the rule restores the global refusal. The entry-point tests in
`tests/test_select_tests_conftest_edits.py` cover a deleted import whose module stays loaded, one
whose module drops out, an added import and a deleted import of a module outside the repository.
Confidence: high.

<!-- format-decision:end -->

---

<a id="d-20"></a>

#### D-20: A declared helper the root conftest calls at import time: ✅ Resolved by Opus engineer
<!-- format-decision:begin id="D-20" task="none" -->

**Context.** D-17 bounds a hook or autouse fixture that a `[[conftest_guards]]` row declares, but
it leaves import-time code global with no route. A suite-wide guard that has to run before any
test module imports, such as the credential scrub in `tests/conftest.py`, is a plain helper that
the conftest's import-time bootstrap calls. Any edit to that helper reaches import-time code, so
its plan fails closed, and D-12 accepts no full-suite run as proof. Measured on a pull request
that made the scrub treat Git's numbered environment config as one set: the plan failed with
`tests/conftest.py import-time code reaches _credential_environment_names, changed`. Moving the
scrub into a fixture is no way out: the move itself changes import-time statements, and the
scrub has to run before the first `ai_cli` import.

##### (a) A declared row also bounds import-time reach through its own helpers

When a change to the root conftest reaches import-time code, the reach is bounded by a
`[[conftest_guards]]` row when the changed name it runs through is one of the row's units and no
other changed name outside those units reaches import-time code. The change then selects the
row's tests with the rule `bounded-guard`, as under D-17. A changed import-time statement (a call,
an `if`, an import) stays global, as does a change to a module the conftest loads.

**Pros:**

- A suite-wide guard that must run at import time can be edited by a pull request.
- The import-time statements themselves are never judged by the planner, so the bootstrap stays fail-closed.

**Cons:**

- The row's tests must drive the helper's effect from a real session start, or the bound proves less than it claims.
- A widely called helper declared in a row would hide its reach, as a declared autouse fixture can under D-17.

##### (b) Keep import-time reach global (D-17 as built)

**Pros:**

- Nothing that runs before collection is bounded.

**Cons:**

- No pull request can ever change a helper the conftest's bootstrap calls, so the credential scrub cannot be fixed.

##### Recommendation

> **Decision:** ✅ Resolved by Opus engineer (2026-12-12): (a) an edit to root-conftest helpers that import-time code calls is bounded to a `[[conftest_guards]]` row's tests when every changed name reaching import-time code is a unit of that row; a changed import-time statement stays global
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=engineer -->
<!-- decision-lineage: decision-id=D-20; decision-topic=import-time-reach-declared-guard; governs=plan:ai-cli-bzehj-selective-testing; normalized-proposition=an edit to root conftest helpers reached by import-time code selects a conftest_guards row tests when every changed name reaching import-time code is a unit of that row while a changed import-time statement stays global; applicability=scope:ci; outcome-id=declared-import-time-helpers; relation=amends; related-decision-id=D-17; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps D-12's contract: nothing on a pull request runs the full suite, and nothing passes
without a selected run. It applies D-17's trust to the one kind of unit D-17 left out, under a
stricter condition: the changed name itself must be declared, not just a unit on the way. The
first Con is the same review duty every D-17 row carries. It is a two-way door: removing the rule
restores the global refusal. The entry-point tests in
`tests/test_select_tests_import_time_guards.py` cover a declared helper edit, the same edit with
no row, an edited import-time call, an undeclared helper, and a declared and an undeclared helper
changed together. Confidence: high.

<!-- format-decision:end -->

---

## Open Questions

None. Every decision above is resolved; points for the maintainer's post-build review are in
[Risks](#risks).

<!-- /doc:region name="overview" -->

<!-- doc:region name="decisions" kind="replaceable" -->

<!-- Decisions are recorded in the overview region above. -->

<!-- /doc:region name="decisions" -->

<!-- doc:region name="task_breakdown" kind="replaceable" -->

## Task Breakdown

Each task is one atomic commit with its tests, landed by PR in this order. Tests follow
`test_{given}_{when}_{then}` and drive the real entry point: the planner through its command
line against a temporary git repository holding a small `src/` and `tests/` tree, the plugin
through pytest's `pytester`, workflows by parsing the YAML that ships. No test exercises a
private helper directly.

### T-01: The planner and its config

`scripts/select_tests.py` with `plan`, and `config/test-selection.toml` holding
`full_triggers`, `no_test`, `[[scanners]]`, `[[map]]`, `symbol_hubs` and the shard settings.
Rules of D-2 except the symbol rules; modes `full` for `push`, `schedule` and
`workflow_dispatch`, `selected` for `pull_request`; the D-3 failure.

- AC-1.1: every selected file in the JSON plan has at least one reason with rule, changed path
  and evidence (file and line, or table row).
- AC-1.2: an unmapped path exits 1, and its message names the path and both remedies.
- AC-1.3: the planner imports only the standard library and runs on Python 3.11.

Tests (`tests/test_select_tests_plan.py`):

- `test_given_a_changed_test_file_when_planned_then_it_is_selected_with_the_changed_test_reason`
- `test_given_a_changed_module_when_planned_then_each_importing_test_is_selected_with_its_import_line`
- `test_given_an_import_inside_a_test_function_when_its_module_changes_then_the_test_is_selected`
- `test_given_a_patch_target_string_when_its_module_changes_then_the_test_is_selected`
- `test_given_a_module_no_test_imports_when_planned_then_tests_of_its_nearest_importer_are_selected_with_the_chain`
- `test_given_a_changed_test_helper_when_planned_then_tests_importing_it_are_selected`
- `test_given_a_path_joined_with_slash_operators_when_its_file_changes_then_the_reading_test_is_selected`
- `test_given_a_changed_fixture_file_when_planned_then_tests_naming_it_are_selected`
- `test_given_a_changed_path_matching_a_scanner_row_when_planned_then_the_scanner_test_is_selected`
- `test_given_an_undeclared_unmapped_path_when_planned_then_it_exits_one_naming_the_path_and_the_remedy`
- `test_given_only_no_test_paths_when_planned_then_zero_files_are_selected_with_each_declared_reason`
- `test_given_a_full_trigger_path_when_planned_then_mode_is_full_with_that_path_as_reason`
- `test_given_a_pyproject_change_only_in_tool_ruff_when_planned_then_it_is_not_a_full_trigger`
- `test_given_a_deleted_module_when_planned_then_tests_importing_it_at_the_base_are_selected`
- `test_given_a_push_event_when_planned_then_mode_is_full_without_reading_a_diff`
- `test_given_a_selection_when_planned_then_the_shard_count_follows_files_per_shard_and_the_cap`
- `test_given_the_planner_source_when_its_imports_are_read_then_each_is_in_the_standard_library`
  (AC-1.3)

Built beyond the list above, accepted by the driver on 2026-11-28:

- A `deleted-test` record. A deleted test file selects nothing, where it would otherwise be
  reported as unmapped.
- A `lint-only` record. A `pyproject.toml` change confined to the lint tables selects nothing
  beyond what other rules map, and the record says which tables those are.
- Two config tables. `[tree]` holds the test-file, helper, import-root and fixture globs and
  the root conftest path. `[[lint_only_tables]]` holds the tables a lint-only change may touch.

### T-02: Symbol hubs and conftest-used names

D-4 in the planner, and the seed declarations for the eight paths the replay left unmapped.

- AC-2.1: a changed definition in a hub selects only tests naming it or its command name, each
  with the symbol and line range as reason.
- AC-2.2: a changed definition with no naming test and no tested ancestor within
  `[symbols] caller_depth` calls fails the plan, naming the symbol. This was "no tested caller"
  before the D-4 amendment.
- AC-2.3 (D-12): a change to a name `tests/conftest.py` uses selects the tests that request the
  fixtures or call the helpers reaching it, and fails closed as global impact when an autouse
  fixture, a hook or import-time code reaches it.
- AC-2.4 (D-4 amendment): a deleted definition that no file under `[symbols] reference_roots`
  names at the head maps as `deleted-unreferenced` and selects nothing. One still named there
  fails the plan, naming the symbol and the line that names it.

Tests (`tests/test_select_tests_symbols.py`):

- `test_given_a_changed_function_in_a_symbol_hub_when_planned_then_only_tests_naming_it_are_selected`
- `test_given_a_changed_click_command_when_planned_then_tests_passing_its_command_name_are_selected`
- `test_given_a_changed_module_constant_when_planned_then_tests_naming_its_users_are_selected`
- `test_given_a_changed_def_no_test_names_when_planned_then_tests_naming_its_callers_are_selected`
- `test_given_a_changed_def_with_no_tested_caller_when_planned_then_it_fails_naming_the_symbol`
- `test_given_a_module_level_if_statement_change_in_a_hub_when_planned_then_every_hub_importer_is_selected`
- `test_given_a_name_the_root_conftest_imports_when_it_changes_then_mode_is_full`
- `test_given_a_comment_only_change_in_a_hub_when_planned_then_nothing_is_selected_for_it`
- `test_given_a_deleted_def_nothing_names_when_planned_then_it_maps_with_a_deleted_unreferenced_reason`
- `test_given_a_deleted_def_still_named_at_head_when_planned_then_it_fails_naming_the_symbol`
- `test_given_an_untested_helper_whose_caller_is_untested_when_planned_then_tests_of_the_first_tested_ancestor_are_selected_with_the_chain`
- `test_given_no_tested_ancestor_within_the_depth_cap_when_planned_then_it_fails_naming_the_symbol`

The `[symbols]` table holds `caller_depth` (3) and `reference_roots` (`src`, `tests`) for the
D-4 amendment.

### T-03: Tree-wide invariants on the real repository

Static tests over this repository's own tree; no subprocess beyond git.

- AC-3.1: planning every tracked path as if changed leaves none unmapped.
- AC-3.2: every test file that enumerates a directory has a scanner row.
- AC-3.3: planning the whole tree finishes in under 10 seconds on the Linux runner, where every
  workflow's plan job runs, and in under 20 seconds on the macOS and Windows test runners, which
  run this test only to catch a regression (measured and recorded in the test's failure message).
  The first Windows run took 10.12 s on a shard runner, so a 10-second bound there would fail on
  runner speed rather than on the planner.
  The bound reads CPU time (the test process plus the git children it waited for), not wall
  time: on a loaded host the wall time measured the host, failing at 11.05 s while the same
  version planned in 7.6 to 13.0 s from run to run. On a quiet runner the two agree, because the
  planner is single-threaded and waits for each git read.
  Off a CI runner the bound is the larger of that fixed figure and six times the CPU time the
  same host takes to parse every tracked Python file, the mean of one parse before the plan and
  one after it. A 4-core development host planned in 13.4 to 18.7 s of CPU time against the
  runner's 6.8 s, while its plan-to-parse ratio held at 4.3 to 4.6 inside the test: the fixed
  figure measured the host's per-core speed, and the ratio measures the planner. A planner
  that re-parsed the sources on every nearest-importer climb took 63.95 s, 19.7 times its
  parse floor, and failed the multiple.

Tests (`tests/test_select_tests_repo_inventory.py`):

- `test_given_every_tracked_path_when_planned_as_changed_then_none_is_unmapped`
- `test_given_every_test_that_walks_a_directory_when_inventoried_then_each_has_a_scanner_row`
- `test_given_the_whole_tree_when_planned_then_it_finishes_within_the_time_bound`

Built beyond the list above, accepted by the driver on 2026-11-28: `plan -a/--all-tracked`
plans every tracked path at the head as if it changed. The tests above call it in process.
There is no diff in that mode, so a symbol hub is planned as wholly changed and selects every
test file importing it.

### T-04: The pytest plugin

`pytest_select_plan.py` with `--select-plan`. Like `--ci-shard`, it is a pytest option that
CI and the hook pass machine to machine, not an `ai` command option. Every option of
`scripts/select_tests.py` has a short and a long form (`-b/--base`, `-t/--to`, `-o/--os`).

- AC-4.1: only selected files are collected; a selected file with no items fails the run.
- AC-4.2: a `failed` plan or a schema version mismatch stops the run before collection.

Tests (`tests/test_pytest_select_plan.py`, using `pytester`):

- `test_given_a_plan_when_pytest_runs_then_only_selected_files_are_collected`
- `test_given_a_selected_file_that_collects_nothing_when_pytest_runs_then_the_run_fails_naming_it`
- `test_given_a_failed_plan_when_pytest_runs_then_it_stops_with_a_usage_error`
- `test_given_a_plan_of_another_schema_version_when_pytest_runs_then_it_stops_naming_both_versions`
- `test_given_a_plan_and_two_shards_when_pytest_runs_then_the_shards_partition_the_selected_items`

### T-05: Run the shell suites

The `tests/hooks/test-*.sh` suites get one pytest entry point, so CI and the selector reach
them (`changed-test` for the `.sh` file maps to the runner through a scanner row).

Three shell suites remain, not the four counted above. The build found that
`test-testgate-git-env-strip.sh` tested `.githooks/test-gate.sh`, which left this repository in
`61a6ddb5` when the shared test gate moved to a hook installed outside it. That suite could never
pass here, so it was deleted in its own commit, with the driver's approval on 2026-11-28. The
shared gate's tests live with the gate.

- AC-5.1: each tracked `tests/**/test-*.sh` runs under `bash` and its exit status is the test
  result; on Windows the MSYS2 `bash` runs it.
- AC-5.2: a new shell suite with no runner fails the inventory test.

Tests (`tests/test_shell_suites.py`):

- `test_given_each_tracked_shell_suite_when_run_under_bash_then_it_exits_zero` (parametrised
  over `git ls-files`)
- `test_given_the_tracked_shell_suites_when_inventoried_then_each_is_reached_by_the_runner`

Any suite that fails when first run is fixed in this task, in its own commit.

### T-06: Workflows, verdict and coverage

The three workflows per D-6 to D-9, `select_tests.py verdict` and `miss-report`'s command line,
the `--collect-only` step in `lint`, `schedule` triggers, JUnit artifacts, coverage on full runs
only, and `scripts/run_local_ci.py` reading `test-linux-shard`. Docs:
`docs/procedures/github-actions-status.md` (the plan job, how to read a plan summary, how to
declare a path) and `CONTRIBUTING.md` (one paragraph on declarations).

- AC-6.1: on a PR the required checks `test`, `test-macos` and `test-windows` each report, and
  pass only per D-7.
- AC-6.2: `push` to `main`, `schedule` and `workflow_dispatch` run today's full layout.
- AC-6.3: every new job's `runs-on` follows the hosted-first fallback contract.

Tests:

- `test_given_a_failed_plan_when_the_verdict_runs_then_the_check_fails_with_the_plan_message`
- `test_given_zero_selected_for_an_os_when_the_verdict_runs_then_it_passes_and_names_the_reasons`
- `test_given_skipped_shards_with_a_nonzero_selection_when_the_verdict_runs_then_it_fails`
- `test_given_one_failed_shard_when_the_verdict_runs_then_it_fails`
- `test_given_each_ci_workflow_when_parsed_then_its_required_check_job_runs_always_and_needs_plan_and_shards`
- `test_given_each_ci_workflow_when_parsed_then_push_schedule_and_dispatch_run_full_mode`
- `test_given_each_ci_workflow_when_parsed_then_coverage_uploads_only_in_full_mode`
- the existing `tests/test_ci_runner_fallback_contract.py`, `tests/test_run_local_ci.py`,
  `tests/test_ci_lock_assertion.py` and `tests/test_check_python_version_sync.py` updated for the
  new jobs, never weakened.

Live verification after merge, before the task closes: one docs-only PR (all four checks green,
each test summary selecting only the scanner tests that read the docs, each with its reason), one
PR changing one non-hub module (the summary
lists its importers with reasons), one PR changing a `main.py` helper, and one deliberately
unmapped path on a throwaway branch (all three test checks red, naming the path; the branch is
then deleted).

### T-07: The local pre-push hook

`select_tests.py run` and the `selected-tests` hook per D-5.

Tests (`tests/test_select_tests_run.py`, driving the hook entry in a temporary repository):

- `test_given_a_pushed_head_with_a_changed_module_when_the_hook_runs_then_the_selected_bodies_run_and_are_reported`
- `test_given_an_unmapped_path_when_the_hook_runs_then_the_push_is_refused_naming_it`
- `test_given_a_dirty_tree_when_the_hook_runs_then_it_runs_nothing_and_says_why`
- `test_given_a_wrapper_in_the_environment_when_the_hook_runs_then_pytest_starts_under_it`
- `test_given_the_budget_spent_when_the_hook_runs_then_tier_two_stops_and_the_report_says_partial`
- `test_given_a_failing_tier_one_test_when_the_hook_runs_then_the_push_is_refused`
- `test_given_the_shipped_hook_config_when_read_then_selected_tests_runs_only_at_the_manual_stage`
  (D-5 amendment)

### T-08: The miss report

`select_tests.py miss-report` per D-6.

Tests (`tests/test_select_tests_miss_report.py`):

- `test_given_a_failing_test_the_merge_selected_when_reported_then_it_is_classified_selected`
- `test_given_a_failing_test_the_merge_did_not_select_when_reported_then_it_is_classified_missed_with_the_changed_paths`
- `test_given_a_scheduled_failure_with_no_change_since_green_when_reported_then_it_is_classified_environment_drift`

### T-09: Before and after minutes

`scripts/ci_minutes.py`: the [Baseline](#baseline) method as a command, `--since`/`-s` and
`--until`/`-u`, printing job-minutes per OS for pull request and push runs separately, and the
per-commit medians.

- AC-9.1: run over the window above, it reproduces the baseline table.
- AC-9.2: after 30 complete pull request commit triples have run under selection, the after
  table is recorded here and in `docs/procedures/github-actions-status.md`, with run ids, the
  selected-file counts, and the push-run minutes reported separately. `files_per_shard` is
  retuned from the measured shard times if a shard exceeds half its cap.

Tests (`tests/test_ci_minutes.py`, on recorded API JSON):

- `test_given_recorded_runs_and_jobs_when_summarised_then_minutes_per_os_and_event_match`
- `test_given_a_rerun_attempt_when_summarised_then_every_attempts_minutes_count`
- `test_given_a_live_repository_when_summarised_then_the_window_reaches_github_in_a_form_it_matches`

#### After selection (AC-9.2)

Measured with `python3 scripts/ci_minutes.py -R <owner>/<repo> -s 2026-12-06T00:00:00Z -u
2026-12-06T12:00:00Z`, 12 hours with selection live on every pull request since 2026-11-30.
Pull request runs include the merge queue's draft pull requests.

| Measure | Linux | macOS | Windows | Total |
|---|---|---|---|---|
| Job-minutes, pull request runs (189) | 1,234.5 | 1,706.8 | 7,287.5 | 10,228.8 |
| Job-minutes, push-to-main runs (66) | 898.9 | 1,271.5 | 5,575.1 | 7,745.4 |
| Median per pull request commit (51 complete, successful first attempts) | 14.5 | 22.0 | 86.2 | 107.1 |
| Median per main commit (15 complete, successful first attempts) | 42.6 | 60.0 | 253.3 | 351.3 |

The median pull request commit costs 107.1 job-minutes against the baseline's 319.2, a third.
A push to `main` still runs the full matrix, as D-6 decided, at 351.3 against 320.0.

Sampled pull request commit triples (`CI`, `CI (macOS)`, `CI (Windows)` run ids), with the
`select-plan` artifact's counts:

| Commit | Run ids | Changed paths | Selected files | Longest Windows shard |
|---|---|---|---|---|
| `1ea0e454` | 47641571873, 47641571780, 47641571835 | 3 | 36 | 4 min of 2 |
| `12ec6e19` (merge queue) | 47638452872, 47638452836, 47638453109 | 6 | 81 | 22.8 min of 5 |
| `2d15c81b` | 47637102281, 47637102145, 47637102202 | 12 | 220 | 24.2 min of 12 |

Shards past half their cap: Windows shards reach 24.2 min against a 40 min timeout, and a
macOS shard 31.0 min against 45. The retune of `seconds_per_shard` and `max_shards` needs the
per-shard times over the whole window, so it is tracked as its own follow-up.

#### Shard retune (AC-9.2)

Per-shard wall times, read from each run's jobs (`started_at` to `completed_at`) for every
completed `CI (Windows)` and `CI (macOS)` run created 2026-12-06 04:30Z to 16:40Z:

| Measure | macOS | Windows |
|---|---|---|
| Runs | 84 | 83 |
| Runs at `max_shards` | 49 of 84 (2 shards) | 47 of 83 (12 shards) |
| Longest shard | 37.8 min | 30.2 min |
| Median longest shard, runs at `max_shards` | 31.0 min | 26.3 min |
| Job timeout, and half of it | 45, 22.5 min | 40, 20 min |
| Duration table, test-seconds | 11,519 | 25,247 |
| Test-step minutes of a green full run, all shards | 45 to 65 | 230 to 248 |

The longest shard runs about 1.3 times the mean on Windows and about 1.05 times on macOS, and the
steps before the test step take about a minute a shard. The tables sum each test's own seconds,
which a shard's parallel workers overlap, so they read higher than the test-step minutes.

The retune sizes the full layout so its longest shard stays under half the timeout, and keeps
`seconds_per_shard` as the full layout's mean and `files_per_shard` as the file count over
`max_shards`, the rules the 2026-12-01 and 2026-12-02 amendments set:

| Key | macOS before | macOS after | Windows before | Windows after |
|---|---|---|---|---|
| `max_shards` | 2 | 4 | 12 | 20 |
| `seconds_per_shard` | 5760 | 2880 | 2100 | 1260 |
| `files_per_shard` | 167 | 92 | 28 | 18 |
| Expected longest shard | 31 to 38 min | about 18 min | 26 to 30 min | about 17 min |

Each added shard costs about a minute of setup, so a full run adds about 2 job-minutes on macOS
and 8 on Windows. The 2026-11-30 amendment held macOS at 2 because a third shard waited for a free
macOS runner. Four shards will wait the same way, so a macOS run's wall time stays about where it
is, while each shard ends well clear of the 45-minute cap, which is the risk this retune removes.
Twenty Windows shards can also queue behind the account's concurrent-job limit on a busy hour.
The measured effect over the next 12 hours is recorded here once that window has run.

##### Measured after the first retune, and a per-test weighting

Shard times from every completed run created 2026-12-06 18:07Z to 2026-12-07 05:40Z:

| Measure | macOS | Windows |
|---|---|---|
| Runs | 55 | 55 |
| Longest green shard | 20.7 min | 26.6 min |
| Green runs with a shard past half the timeout | 0 of 47 | 25 of 46 |
| Runs cancelled at the timeout | not measured (2 runs cancelled) | 2 of 3 cancelled, both at 20 shards |

macOS meets the half-timeout bound. Windows does not, and more shards did not help. In one
20-shard run every shard's setup took under a minute, while the test step ranged from 7.8 to 25.4
minutes. The slow shard's `--durations=15` output held six real-Dolt cases of 120 to 434 seconds
each, from five files.

The cause is the split, not the shard count. `pytest_ci_shard` placed each test by a CRC-32 of its
node id, which balances test counts, not seconds. The duration tables were per file, so nothing
weighed a single test. A few tests of several minutes each could hash into one shard, and adding
shards could not split them. The JUnit reports of the full 20-shard Windows run on `main` at
`d4b3a3e5` (run 47757928507) show it: the shards' summed test seconds ran from 785 to 2,308,
about three to one, and the 2,308-second shard was the 21.1-minute one.

The split now weighs measured per-test seconds. `config/test-durations-windows-tests.json` and
`config/test-durations-macos-tests.json` hold `{"default_seconds": S, "tests": {node id:
seconds}}`, and each workflow passes its table with `--ci-shard-durations`. The rule:

1. A test the table does not name takes its hash shard, as before, and adds `default_seconds` to
   that shard's load.
2. The timed tests are placed longest first, each on the least-loaded shard, ties broken by node
   id and then by the lower shard index (greedy longest-processing-time).

The layout depends only on the set of collected node ids, so every shard job, and every xdist
worker in it, computes the same layout without coordinating, whatever order pytest-randomly
gives. Every selected test runs in exactly one shard. `select_tests.py record-durations` writes
the per-test table beside the per-file one from the same JUnit reports: tests of at least
`min_test_seconds` (1.0, in `[shards.<os>]`) by node id, and the mean of the rest as
`default_seconds`. The per-file tables still size the shard count, so they are unchanged here.
The first tables come from the green full runs at `d4b3a3e5`: Windows run 47757928507 (1,906
tests of 1 s or more, 97% of its test seconds, default 0.095 s) and macOS run 47757928357 (1,789
tests, 88%, default 0.136 s).

Replayed over the same Windows run's reports, the weighted 20-shard layout gives every shard 1,385
to 1,404 test seconds, against 785 to 2,308 by hash. On 12 shards it is 2,315 to 2,335 against
1,780 to 2,809. On macOS's 4 shards it is 2,644 to 2,662 against 2,375 to 2,967. The replay uses
the run the tables were recorded from, so it is the best case. Scaled from the 21.1-minute
shard, the longest Windows shard should run about 13 minutes plus setup. The 12-hour measurement
after this change lands is recorded here.

##### Measured after the per-test weighting, and a fifth macOS shard

Shard times from every completed run created 2026-12-07 07:38Z, when the weighting landed, to
18:10Z (the last completed run when the window closed at 19:38Z):

| Measure | macOS | Windows |
|---|---|---|
| Runs | 71 (54 success, 16 failure, 1 cancelled) | 71 (56 success, 15 failure) |
| Runs at `max_shards` | 29 of 71 (4 shards) | 29 of 71 (20 shards) |
| Longest green shard | 23.2 min | 19.6 min |
| Median longest green shard | 14.5 min | 6.1 min |
| Green runs with a shard past half the timeout | 2 of 54 (22.6 and 23.2 min) | 0 of 56 |
| Runs cancelled at the timeout | 0 | 0 |

Windows now meets the half-timeout bound: no green shard reached 20 minutes, and the longest
failed shard ran 17.3. macOS missed it by under a minute, on two full runs on `main`. In all
three of the slowest macOS full runs the last shard was the longest.

The JUnit reports of the 23.2-minute run (47869330826, at `0d26c234`) show why. The table
predicted 2,567 to 2,737 test seconds a shard; the shards ran 2,716 to 3,873. Every shard ran
slower than the table recorded at `d4b3a3e5`, and the 3,873-second shard held the real-Dolt
stress cases, which ran about twice their recorded time (187 s against 106 s for the two-host
claim loop). On 4 shards the full suite's mean is now about 3,300 test seconds a shard, so
ordinary runner variance puts the slowest shard past 22.5 minutes.

The retune, under the same rules as before:

| Key | macOS before | macOS after |
|---|---|---|
| `max_shards` | 4 | 5 |
| `seconds_per_shard` | 2880 | 2660 |
| `files_per_shard` | 92 | 82 |

`config/test-durations-macos.json` and `config/test-durations-macos-tests.json` were re-recorded
from run 47869330826 with `select_tests.py record-durations`: 409 files and 13,292 test seconds,
2,070 tests of 1 s or more, default 0.145 s. A fifth shard cuts the mean to about 2,660 test
seconds. At the 1.17 skew of the slow run, that is about 18 minutes of test step plus a minute of
setup. A full run adds one macOS job, and that job may wait for a free runner. Windows is
unchanged. The next 12 hours of macOS runs are recorded here.

##### Measured after the fifth macOS shard

Shard times from every completed run created 2026-12-07 20:18Z, when the fifth macOS shard
landed (`3cd02b3c`), to 2026-12-08 08:20Z:

| Measure | macOS | Windows |
|---|---|---|
| Runs | 32 (28 success, 4 failure) | 36 (29 success, 7 failure) |
| Runs at `max_shards` | 10 of 32 (5 shards) | 11 of 36 (20 shards) |
| Longest green shard | 21.0 min (run 48004159708) | 19.4 min (run 47909911484) |
| Median longest green shard | 14.4 min | 2.9 min |
| Green runs with a shard past half the timeout | 0 of 28 | 0 of 29 |
| Longest failed shard | 18.9 min | 18.0 min |
| Runs cancelled at the timeout | 0 | 0 |

Both operating systems now meet AC-9.2's bound over a 12-hour window: no green macOS shard
reached 22.5 minutes and no green Windows shard reached 20. The fifth macOS shard brought the
longest green macOS shard from 23.2 to 21.0 minutes. No further retune is needed.

## Verification

- The repository gate: `ruff check src/ tests/ scripts/`, `ruff format --check src/ tests/ scripts/`,
  `pyright src/`, `pytest`.
- The replay: `select_tests.py plan` over the 150 commits `a33bc8c4..910098e3`, compared with
  the static replay in this doc. Each commit's plan completes, and any commit selecting more than
  the static estimate is explained by a rule.
- Recall: for every failed pull request run in the baseline window (48 runs across the three
  workflows), the failing test files are read from the logs and checked against that PR's plan.
  Every failing file is selected, or the gap becomes a rule or table row in T-02 before T-06
  merges.
- The T-06 live checks, then T-09's after-table.

## Risks

| Risk | Mitigation |
|---|---|
| A regression in an unselected test merges | Catch-all on every merge and daily (D-6); the miss report names the rule gap |
| The plan job breaks and every PR goes red | Fails loudly by design (D-7); a PR changing the selector runs the planner's tests, the CI selection contract and the whole-tree plan (D-10), and the next push to `main` runs the full matrix |
| A global-impact PR cannot pass at all | D-12: the plan names the path and the reason; the change is split or bounded (a name moved out of an autouse fixture's reach, for example) so the rest merges |
| The conftest-reach derivation misses a test that reaches a changed name | D-12's stated assumptions; anything it cannot resolve fails closed as unknown impact, and the catch-all (D-6) names a real miss |
| A new file type fails a PR | T-03 keeps the shipped tree fully mapped; the message names the line to add |
| The local hook runs pytest outside a machine-wide test lock | `SELECT_TESTS_WRAPPER` (D-5); a machine with such a lock sets it before the hook ships there |
| The `-n auto` default oversubscribes a small local machine | The hook passes the configured worker count, default 2 |
| Dolt-heavy files make one shard slow | Shard cap equals today's count; T-09 retunes from durations |
| Name matching in hubs over-selects | Costs minutes, never misses; measured median 32 of 144 |
| New `uses:` lines in the CI workflows pin a commit SHA with no `# vX` version comment, because the comment ratchet counts YAML comments | Renovate shows those pins as digests only; the pins stay exact, and a version comment can be added back if the ratchet's directive list learns to allow it |
| Two path rules over-select: 17 test files build `Path(__file__)` paths to `src` (mostly for `PYTHONPATH`), so `joined-path` selects them on every `src/` change, and `name-convention` matches non-Python files (`.beads/config.yaml` selects `test_config*.py`) | Both cost minutes and never miss a test; T-09 measures their share of PR minutes and retunes the rules from that figure |

<!-- /doc:region name="task_breakdown" -->

<!-- doc:region name="feedback_rounds" kind="append_only" -->

## Feedback Rounds

(none yet; APPEND_ONLY: prior rounds frozen byte-for-byte)

<!-- /doc:region name="feedback_rounds" -->

<!-- doc:region name="approval_log" kind="append_only" -->

## Approval Log

| Date | Decision | Notes |
|------|----------|-------|

<!-- /doc:region name="approval_log" -->
