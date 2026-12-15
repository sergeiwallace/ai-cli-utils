# GitHub Actions CI Status

> GitHub Actions CI is **active** on this repository and its results are a real verification
> signal. It is not billing-blocked.
>
> Last updated: 2026-12-11

## Current state

CI is three workflows, one per operating system. All three trigger on `pull_request`, daily at
03:17 UTC (`schedule`), and manually via `workflow_dispatch`. `ci.yml` and `ci-windows.yml` also
run on every `push` to `main`; `ci-macos.yml` does not (see
[macOS runs once on the merge path](#macos-runs-once-on-the-merge-path)):

| Workflow | Jobs |
|---|---|
| `ci.yml` | `lint`, `plan`, `test (shard 1/2)` and `(shard 2/2)`, `test` |
| `ci-windows.yml` | `plan`, `test-windows (shard 1/12)` to `(shard 12/12)`, `test-windows` |
| `ci-macos.yml` | `plan`, `test-macos (shard 1/2)` and `(shard 2/2)`, `test-macos` |

A pull request runs only the test files its change can affect, on all three operating systems,
and the shard counts shrink to fit the selection. A push to `main` (Linux and Windows), the daily
schedule and a manual dispatch run the full suite at the layout above. See
[Selective testing on pull requests](#selective-testing-on-pull-requests).

Every job's first attempt runs on a GitHub-hosted standard runner. A later attempt can run on a
self-hosted runner when the maintainers' runner fleet authorizes it, as described in
[Hosted first, with a self-hosted fallback](#hosted-first-with-a-self-hosted-fallback). With that
authorization absent, every job runs where it always ran.

A red CI check means the code or the workflow is broken. Read it. Do not dismiss it as
infrastructure.

## Selective testing on pull requests

Each workflow starts with a `plan` job. It runs `scripts/select_tests.py plan`, which reads the
pull request's merge commit (`HEAD^1..HEAD`) and maps each changed path to the test files that
can observe it, using the rules and tables in `config/test-selection.toml`. The full design is
in [the selective-testing plan](../plans/ai-cli-bzehj-selective-testing.md).

The plan has one of three modes:

- `selected`: the shards run only the selected files, through the `pytest_select_plan` plugin.
  The shard count follows the number of selected files, capped at the full layout. Each operating system
  also weighs each selected file by its measured seconds in `config/test-durations-<os>.json` and
  plans enough shards for `seconds_per_shard` each, so a selection of slow files gets more shards
  than its file count gives. A file missing from the table weighs the table's mean. Refresh the
  table from a green full run's `junit-windows-*` artifacts with
  `python3 scripts/select_tests.py record-durations -o windows -x <junit.xml files>`, which also
  rewrites `config/test-durations-windows-tests.json`, the per-test seconds the shards balance by
  (macOS: `-o macos` and the `junit-macos-*` artifacts; Linux: `-o linux` and the
  `junit-linux-*` artifacts, into `config/test-durations-linux.json` and
  `config/test-durations-linux-tests.json`).
- `full`: the event is a push to `main`, the schedule or a dispatch. Every shard runs the whole
  suite. A pull request plan is never `full`.
- `failed`: a changed path maps to no test and no table declares it, or a changed path reaches
  every test (see below). No shard runs.

A path in `[[full_triggers]]` is handled in one of two ways on a pull request. A change to a CI
workflow or the selector selects the tests its row names: the CI workflow contract tests, or
the planner's tests, the CI selection contract and the whole-tree plan. It also selects
whatever its own evidence selects. A change that reaches every test fails the plan closed with
a `global-impact` entry. That covers the root conftest or a name it uses, a root pytest plugin,
`uv.lock`, `.python-version`, and `pyproject.toml` outside its lint tables. No selection size
rejects a plan.

The required checks `test`, `test-windows` and `test-macos` are aggregator jobs that always run.
Each passes only when the plan job succeeded and either every shard passed or the plan selected
no file for that operating system. A failed plan, a skipped shard with a non-empty selection, or
any failed shard turns the check red. `lint` also collects the whole suite with
`pytest --collect-only`, so every test module still imports on every pull request.

Measured cost, 2026-12-06 00:00 to 12:00 UTC (`scripts/ci_minutes.py`): the median pull request
commit took 107.1 job-minutes (Linux 14.5, macOS 22.0, Windows 86.2) over 51 complete commits,
against 319.2 before selection. A push to `main` runs the full matrix at a median of 351.3.
Run ids and selected-file counts are in the plan's
[after-selection table](../plans/ai-cli-bzehj-selective-testing.md#after-selection-ac-92).

### Reading a plan summary

The `plan` job's summary and each aggregator's summary show the same table: every selected
file with each reason, the rule, the changed path and the evidence (a test file and line, or a
config row). Below it, every changed path is listed with the rules that mapped it. A plan that
selected nothing says so and gives each path's declared reason, for example
"`.mailmap` is `no_test` (editor, blame, secret-scan and lint settings that no test reads)". A
docs-only change usually selects `tests/test_public_repo_hygiene.py` and
`tests/test_wiki_build.py`, because both read the docs.

### Declaring a path

A `failed` plan names each unmapped path. There are two remedies:

- Add a test that reads the path, so a rule finds the evidence.
- Declare it in `config/test-selection.toml`: a `[[no_test]]` row when no test can observe it,
  or a `[[map]]` row naming the test files that do. Each row needs a `reason`.

A test that walks a directory needs a `[[scanners]]` row naming the paths it reads;
`tests/test_select_tests_repo_inventory.py` fails when one is missing, and it also fails when any
tracked path is unmapped, so the shipped config always covers the tree.

### A global-impact pull request

The plan never runs the whole suite on a pull request or a merge-queue candidate, and no run of
the whole suite, dispatched or otherwise, is accepted as proof for one (D-12 in
`docs/plans/ai-cli-bzehj-selective-testing.md`). A `global-impact` plan fails closed, and the
only way through is to change the code. Mergify stays the only publisher; there is no merge
beside the queue.

- Split the change so the global-impact path goes in a pull request of its own, and the rest
  merges on its selected set.
- Or bound it. A name the root conftest uses is global only when a hook, an autouse fixture or
  the conftest's import-time code reaches it; reached only through plain fixtures and helpers,
  it selects the tests that request or call them (`conftest-reach`). A module-level statement
  (an `if`, a call) in a module the conftest loads reaches every test; moving that code into a
  function bounds it.
- Or declare it, when the global unit is a suite-wide guard whose effect its own tests check. A
  `[[conftest_guards]]` row in `config/test-selection.toml` names the conftest units (the hook or
  autouse fixture, the classes and bindings it uses; both names of a renamed unit) and the tests
  that drive them. A change whose global reach runs only through declared units selects those
  tests (`bounded-guard`, D-17). So does an edit to a declared conftest helper that the
  conftest's import-time code calls, when every changed name reaching that code is declared in
  the same row (D-20). An undeclared hook, autouse fixture or import-time statement in
  the same reach still fails closed, and a row naming a unit the conftest defines on neither side
  of the diff fails the plan.
- The summary names the conftest unit and line that made the path global, or the construct the
  planner could not follow (a star import, a computed attribute, the module object passed on
  whole) for an unknown-impact path.

A conftest reference that only patches a name out (`patch("pkg.mod.name")`,
`monkeypatch.setattr(mod, "name", ...)`, `patch.object`) does not run the original, so a body
change to that name is not global even when an autouse fixture patches it. Renaming or removing
the name is global, because the patch then fails for every test. A `patch` with `wraps`,
`autospec`, `spec` or `spec_set`, or a fixture that also reads the name, still counts as a use
(D-13).

An edit to `tests/conftest.py` itself is planned from the statements it touches (D-13). A plain
helper, a non-autouse fixture, a class or an assignment that calls nothing selects the tests that
name it and the conftest units reaching it (`conftest-edit`), along with the tests that read the
conftest file. A hook, an autouse fixture (or a fixture that gains or loses `autouse`), a helper
an autouse fixture or hook reaches, an added or changed import, an assignment that calls something,
and any other top-level statement fail closed as global. A top-level import the change deletes is
planned as the names it bound, like a changed assignment, when every module it named is in the
repository and still loads through the conftest's other top-level imports; otherwise it is global
too (D-19). `exec` or `eval` in the conftest, or a nested
`conftest.py` naming a reaching unit, fail closed as unknown impact. Adding or deleting the
conftest still fails on the `root-conftest` row.

A touched statement in the conftest, or in a module the conftest uses, counts as changed only
when its syntax tree differs once docstrings are dropped. A change to docstrings, comments or
blank lines alone is not global and selects nothing through the conftest, even inside a hook or
an autouse fixture. Any other change to the tree, a non-docstring string such as an assertion
message included, still fails closed, and so does a statement that only moved.

A modified `uv.lock` is planned per package (D-14). A package that changed, was added or was
removed selects the tests importing it or any package depending on it, directly or through the
source modules that do (`locked-package`). It fails closed as global when it is in the test
runner's closure (`[lock] runner` and their dependencies), when the root conftest or a root
plugin imports it, or when anything outside `[[package]]` but `revision` changed. A package
nothing imports, such as a command-line tool, fails as unknown impact; declare its modules under
`[[import_names]]` when they are named differently from the package. A package that is run rather than
imported, such as a command-line tool, gets a `[[lock_packages]]` row naming the tests that run it
(D-16); a change to it, or to a package it depends on, then selects those tests.

A modified `pyproject.toml` is planned per table under `[[pyproject_tables]]`. pytest's options,
the build and the console scripts are global; a marker change selects the tests naming the
marker; every other declared table, and a lint table, selects the tests that read the file. An
undeclared table fails as unknown impact. `.python-version`, and an added or deleted `uv.lock` or
`pyproject.toml`, stay global.

Code that only the session-end hooks reach is not global (D-15). The hooks are listed under
`[hooks] session_end` in `config/test-selection.toml`: `pytest_sessionfinish`,
`pytest_unconfigure` and `pytest_terminal_summary`. They run after every test has finished, so a
change they alone reach, or a change to their own body, selects the tests naming the changed
code, and the pull request's own selected run executes the hook on every OS lane. Code any other
hook, an autouse fixture or import-time code also reaches stays global.

A change to `pytest_select_plan.py` selects the plugin's own tests rather than failing the plan:
the plugin chooses which test files are collected and changes no test body.

### A merge-queue candidate

A candidate is a `pull_request` run whose head branch starts with `mergify/merge-queue/`. Its code
is `main`, then every pull request queued ahead, then the one under test. Its verdict is the
ordinary plan of that whole diff: every included pull request's paths select tests, and a
global or unknown path fails it closed whichever pull request brought it (D-11 in
`docs/plans/ai-cli-bzehj-selective-testing.md`).

- When the candidate is refused, the summary adds diagnostics under "Merge-queue diagnostics,
  which never change this verdict". Each names the pull request that carries a refusal, such as
  "pytest_plugin.py: carried by #754, queued ahead". They never change the mode, the shard
  count or the exit status.
- Diagnostics are built only when the event's author is `mergify[bot]` and its head repository
  is this repository. The plan step gets the body, the author and the head repository through
  its `env:` block and writes the body to `$RUNNER_TEMP/pr-body.md`; no `run:` line expands pull
  request text.
- The planner reads only the fenced `yaml` block of the body's "Metadata for CI tooling" section,
  plans each listed pull request's own merge-base..head diff from its REST record
  (`pull-requests: read`). A refusal none of them carries is checked against a plan of the span
  the pull requests ahead add (queue base to checking base), and named "carried by the pull
  requests queued ahead (<queue base>..<checking base>)". A read that fails, or a commit fetch
  over `[merge_queue] fetch_timeout_seconds`, marks the carrier unavailable; malformed yaml
  means no diagnostics. The GitHub outputs are written before the diagnostics run.

A candidate refused for a pull request ahead is planned again once that pull request leaves the
queue. If a pull request ahead adds a real red test and the candidate behind it reports first,
Mergify dequeues the pull request behind it wrongly; queue it again with `mergify queue add`.

### When a full run on `main` fails

Every shard uploads its JUnit XML. When a full run fails on `main`, the aggregator runs
`select_tests.py miss-report`. It plans the pushed commit's own change again and classifies each
failing test file:

- `selected on the PR`: the pull request ran it too, so suspect a flake or an environment
  difference.
- `not selected`: a selection miss. The report names the changed paths and the `[[map]]` row
  that would have selected the file. Fix the test, and add the rule or row with a test.
- `environment drift`: a scheduled run with no change since the last green run.
- `global impact`: the change touched a path that reaches every test, so its pull request
  plan failed closed and no selected run covered it.

Coverage is uploaded only from full runs, so every figure is a whole-suite figure.

### Before a push

The `selected-tests` hook runs `select_tests.py run` locally as the pre-push gate. The
whole-suite `test-gate` hook is at the `manual` stage: no commit, push or pull-request gate runs
the full suite, which runs only on the scheduled job against `main`. The hook plans the commit, `HEAD` by default,
and fails on an unmapped path. A global-impact path does not refuse the push; the hook says the
pull request's plan will fail closed, so the change has to be split or bounded.
When that commit is `HEAD` and the tree is clean, it runs the
changed test files every time and the rest of the selection within a 600-second budget,
reporting anything it left to CI. A machine that serialises test runs sets
`SELECT_TESTS_WRAPPER` to the command prefix that does it. Before each pytest run the hook checks
host load: on Linux it reads pressure stall information against the `[local.load]` limits
(`io_full_avg60 = 10` and `memory_full_avg60 = 5` by default), on by default and turned off with
`check = false`. A machine with its own load check names it as `[local.load] admit_command`, a list of
arguments, usually in the per-user file `~/.config/ai-cli-utils/test-selection.toml` (under
`XDG_CONFIG_HOME` when set, `%APPDATA%` on Windows), which the hook reads on every run and which overrides
the `[local]` and `[local.load]` keys it sets; `SELECT_TESTS_ADMIT` overrides the command. An exit in
`hold_exit_codes` (`[2]` by default) is a hold; any other failure, or a run past `admit_timeout_seconds`
(30 by default), prints a warning and leaves the pressure check to decide. On a hold `[local] on_hold` decides: `serial` (the default) runs that batch
at `-n 0`, `defer` refuses the push.

## Hosted first, with a self-hosted fallback

Hosted runners for this repository share a concurrent-job cap, and when many runs arrive together
jobs can wait for hours. The workflows let an external watchdog move a starved run onto a
self-hosted runner without changing any check name. The watchdog lives outside this repository;
what this repository carries is the contract below, and
`tests/test_ci_runner_fallback_contract.py` checks it on every job of every workflow.

The repository variable `CI_FALLBACK_RUNS_ON` holds a JSON object. Each key is
`<run_id>-<run_attempt>-<os>` and each value is the label array of a self-hosted runner pool. An
entry authorizes one attempt of one run for one OS key, and nothing else. Unset or `{}` means no
fallback anywhere. This repository never names a self-hosted label; they arrive only through the
variable.

The OS key is fixed per workflow:

| Workflow | OS key |
|---|---|
| `ci.yml` | `linux` |
| `ci-windows.yml` | `windows` |
| `ci-macos.yml` | `macos` |
| `publish.yml`, `wiki.yml` | `release` |

Each job's `runs-on`, for OS key `<os>` and hosted label `<hosted>`, is exactly:

```text
${{ github.run_attempt > 1 && (github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository) && fromJSON(vars.CI_FALLBACK_RUNS_ON || '{}')[format('{0}-{1}-<os>', github.run_id, github.run_attempt)] || '<hosted>' }}
```

So attempt 1 of every job asks for its hosted label whatever the variable holds. A later attempt
asks for the pool labels only when the run is a push, a manual dispatch or a pull request whose
head branch is in this repository, and the variable has the exact entry for this run, attempt and
OS key. A pull request from a fork always runs on hosted runners. A re-run started by hand has no
entry, so it tries hosted runners too.

The summary jobs `test-windows` and `test-macos` use their own workflow's OS key with the hosted
label `ubuntu-latest`. On a re-routed attempt they run on the same self-hosted runner after their
shards, instead of waiting for a hosted Linux runner again.

Steps that cannot run on a self-hosted runner have variants chosen by `runner.environment`
(`github-hosted` or `self-hosted`). On a hosted runner each job runs the steps it always ran. On a
self-hosted runner:

- every job first points `HOME` and `DOLT_ROOT_PATH` at directories under `$RUNNER_TEMP`, because
  the runner's account may have no writable home;
- Linux jobs install uv with uv's installer script instead of `astral-sh/setup-uv`, and every
  `uv sync` still carries `--locked`;
- the Linux test shard's NATS service image is the empty string, so no service container starts, and the
  host must provide tmux, since no step there may use `sudo` or a package manager;
- the macOS shards run `brew install tmux` only when tmux is missing;
- the publish job publishes with `uv publish --trusted-publishing always`, because
  `pypa/gh-action-pypi-publish` needs Docker; it keeps `id-token: write`. It never builds: the
  build job runs `uv build`, attests the files with `actions/attest-build-provenance` and uploads
  them, and the publish job downloads and publishes exactly those files;
- the wiki publish job needs `git` and `rsync` on the host.

A self-hosted runner may export `CI_TEST_WRAPPER`, a command prefix that the Linux and macOS test
shards put before `uv run pytest`. Hosted runners leave it unset, and the step then runs
`uv run pytest` directly.

Windows has no self-hosted pool, so `ci-windows.yml` carries the routing expression but no step
variants.

### Superseded pull request runs are cancelled

Each CI workflow has a `concurrency` group per pull request with `cancel-in-progress` for
`pull_request` events, so a newer push to a pull request cancels that pull request's older run of
the same workflow. A push to `main`, a scheduled run or a manual dispatch gets a group of its own, keyed by its run
id, so it never cancels or waits on another run.

## macOS runs once on the merge path

Since 2026-12-08 `ci-macos.yml` has no `push` trigger. A change reaches `main` only through the
merge queue, which runs `test-macos` on the candidate (`main`, the pull requests queued ahead and
this one) before it squashes it, so the push run repeated macOS on a tree the queue had just
tested. The pull request's own run stays, because the ruleset requires `test-macos` on its head,
and so does the queue candidate's. The full macOS suite on `main` is the nightly run, and
`miss-report` there plans everything since the last green nightly run.

Measured on 2026-12-08 with read-only Actions API calls (126 `CI (macOS)` runs created from
12-07 17:00Z to 12-08 17:20Z, every job of every attempt):

| Run kind | Runs | macOS job-minutes | Share | Wait for a runner, p90 |
|---|---|---|---|---|
| Pull request head | 67 | 2,002 | 44% | 40 min |
| Merge-queue candidate | 32 | 732 | 16% | 59 min |
| Push to `main` (full suite, 5 shards) | 26 | 1,698 | 38% | 97 min |
| Nightly | 1 | 68 | 2% | 11 min |

The wait over all 338 macOS shard jobs had a median of 12 minutes, a p90 of 65 and a maximum of
151. The limit that binds is the 5-job macOS cap, not the account's total: every 15 minutes from
12:00Z to 17:15Z this repository held 5 running macOS jobs with 10 to 27 more queued, including at
14:45Z, when it held 5 running jobs in all. GitHub's
[job concurrency limits](https://docs.github.com/en/actions/reference/limits#job-concurrency-limits-for-github-hosted-runners)
give every standard plan below Enterprise 5 concurrent macOS jobs, against 20 to 60 in total.
Capping Linux or Windows shards would therefore not start a macOS shard any sooner.

Dropping the push run removes the largest single share, 38% of macOS job-minutes. Two other
levers were measured and not built. Letting only one `main` run in progress, with the newest
waiting, would have skipped 4 of the 26 `main` runs (16% of their minutes). Dropping `test-macos`
from the queue rules saves nothing, because the ruleset still needs the check on the pull
request's head.

What this gives up: no platform loses coverage before a merge. After a merge, the full macOS suite
runs nightly rather than once per landed change. A macOS-only failure in a test the selection did
not pick is found by the next nightly run, up to a day later, and its `miss-report` names a range
of commits rather than one. Linux and Windows still run the full suite on every push, and the
selection rules are the same on every operating system, so a selection miss that is not specific
to macOS still shows on the push run.

Measured after, with the same calls over the 204 `CI (macOS)` runs created from 12-08 20:05Z, when
the change merged, to 12-10 00:02Z:

| Run kind | macOS shard jobs | Wait, median | Wait, p90 | Before, p90 |
|---|---|---|---|---|
| Pull request head | 187 | 1 min | 31 min | 40 min |
| Merge-queue candidate | 267 | 2 min | 20 min | 59 min |
| Nightly | 5 | 32 min | 46 min | 11 min |

Both merge-path waits are under their before values. The longest single wait was 138 minutes, for
one merge-queue shard; the p90 shows it was not typical. Re-measure with the same calls if merges
stall on `test-macos` again.

## Keeping hosted demand down

Hosted runners share an account-wide cap, measured on 2026-11-18 at 5 concurrent macOS jobs and 40
jobs in total. Measured over 400 runs on 2026-11-18 to 11-20, 54% of this repository's hosted
job-minutes went to three Renovate pull requests that failed on every run and were rebased, and so
re-run in full, after every merge to `main`. `renovate.json5` now prevents that, and
`tests/test_renovate_config_contract.py` pins each rule:

- `rebaseWhen: "conflicted"`: an update branch is rebased only when it conflicts. The ruleset does
  not require branches to be up to date, so a rebase after every merge tested nothing new.
- ruff's two pins, the `ruff` package and the `ruff-pre-commit` hook, move in one pull request. The
  pre-commit manager is on for that hook only.
- The `pyenv` manager is off: `.python-version` is one of several files that must agree, so moving
  the interpreter is a deliberate change, not an automated one.

The measurements, and the candidates that were measured and not built (a docs-only skip, a skip for
a `main` push whose tree a pull request already tested, fewer Windows shards), are in
`docs/bugs/ai-cli-kreio-hosted-ci-queue-demand.md`.

## When the hosted queue is starved

A pull request needs all four required checks, `lint`, `test`, `test-windows` and `test-macos`.
When hosted jobs wait too long there are two routes to them.

### The self-hosted fallback

The routing contract above moves a starved run's later attempt onto a self-hosted pool. The
watchdog that writes `CI_FALLBACK_RUNS_ON` lives outside this repository. As of 2026-11-20 its
GitHub App permissions are granted, and the Linux and macOS pools are not yet attached: the Linux
runner waits on its install, and the macOS runner on its registration token. There is no Windows
pool.

### A local run of one check

`scripts/run_local_ci.py` runs one required check on the current machine. Its commands are read
from the check's workflow file, so they are the ones CI runs. A test check runs the full layout,
as a push to `main` does: every shard up to its operating system's `max_shards` in
`config/test-selection.toml`, with no selection plan.

```bash
uv run python scripts/run_local_ci.py -n test-macos   # print the commands, run nothing
uv run python scripts/run_local_ci.py lint            # run them here
uv run python scripts/run_local_ci.py -r test-macos   # run them and report the result on HEAD
```

| Check | Runs on | Needs |
|---|---|---|
| `lint` | Linux or macOS | uv |
| `test` | Linux | uv, tmux, Dolt |
| `test-macos` | macOS | uv, tmux, Dolt |
| `test-windows` | Windows, from an MSYS2 shell | uv, MSYS2 tmux, Dolt |

The test checks run the whole suite with the project's `-n auto`, so they use every core of the
machine for about as long as the CI job takes, around 30 minutes on a hosted runner. A sharded check runs its shards one after another.

`-r/--report` posts the result as a commit status named after the check, on the commit that ran.
The ruleset names its required contexts with no required source, so that status satisfies the
check. The description says it came from a local run, and a failed run is reported as a failure.
The script refuses to report from a tree with uncommitted changes, from an operating system the
check does not run on, or when `HEAD` moves during the run. Push the commit first, so the status
has a commit to land on. Using a local status while a hosted check run of the same name is still
queued has not been tried yet: run `gh pr checks <n>` afterwards to see what the pull request
reads.

**Windows has no maintainer machine.** What is possible:

- A Windows machine or virtual machine with MSYS2 (`pacman -S tmux python`), uv and Dolt can run
  `test-windows` from an MSYS2 shell, and report it.
- Hosted Windows jobs draw on the 40-job pool, not the 5-job macOS one, so they clear sooner: the
  median wait measured on 2026-11-18 was 19 minutes for Windows against 36 for macOS.
- Without either, `test-windows` stays pending. An administrator's bypass can merge without it,
  and the `main` push run is then the first Windows result for that change.

## The retirement this replaces was based on a false premise

This file supersedes `github-actions-retirement.md`, which stated that "the maintainer's GitHub
Actions billing has been exhausted, blocking every hosted job before it can execute" and that the
project was "migrating to self-hosted CI runners". That was measured false on 2026-09-10.

**Evidence, from the very day the retirement was written.** Run `33238718021`, on `main`,
2026-08-29 — the date in the retired doc's own `Last updated` line:

| job | runner | conclusion | duration |
|---|---|---|---|
| `lint` | `GitHub Actions 1000027777` | **success** | 17s |
| `test (3.12)` | `GitHub Actions 1000027779` | failure | ~3 min |
| `test-windows (3.11/3.12/3.13)` | `GitHub Actions 1000027778/81/82` | failure | ~6 min |

Two facts kill the billing hypothesis. The jobs ran for **minutes**, whereas a billing-blocked job
is rejected before execution and fails in seconds. And `lint` **passed** — a job cannot pass without
having run.

Confirmed again on current runs: CodeQL executed successfully on `main` and on PR #122 on
2026-09-09, reporting `runner_group_name: "GitHub Actions"` with an `ubuntu-latest` label, which is
a GitHub-hosted runner rather than a self-hosted one.

**Why that is the expected state.** GitHub Actions is free and unmetered for **public**
repositories on standard GitHub-hosted runners, on every plan including Free. Minute allowances and
spending limits apply to private repositories and to larger or specialised runners. This repository
is public and its CI workflows ask hosted runners only for `ubuntu-latest`, `windows-latest` and
`macos-latest`.

**What most likely happened.** CI was red because tests were failing. That was read as a billing
block, and an account-level billing condition affecting private repositories was generalised to a
public repository where it never applied. The consequence was worse than a stale doc: the retirement
told every session to disregard CI results, and removed `lint` / `test` from the branch ruleset, so
the real failures stopped being visible at all.

## Known-failing tests are a separate problem

Re-enabling the triggers does not make CI green. The failures above are real and, on the evidence,
mostly environmental or Windows-portability issues rather than a billing wall:

- `AttributeError: module 'signal' has no attribute 'SIGKILL'` / `'SIGCONT'`
- `assert 78 == 75` and `assert 78 == 0` — `EX_CONFIG` where `EX_TEMPFAIL` or success was expected,
  which suggests the runner lacks configuration the test assumes
- `assert '--continue' in [...'--resume'...]` — a CLI-flag expectation that has since changed

Tracked separately. Fix them on their merits; do not silence CI again to hide them.

## Required status checks

All four CI checks are required on `main`: **`lint`, `test`, `test-windows`, `test-macos`**. The
three test checks are the aggregator jobs described in
[Selective testing on pull requests](#selective-testing-on-pull-requests); the shard jobs are not
required, because a skipped required check passes. The checks were
removed during the retirement, left out while the failures above were live, and restored together
once those were fixed.

Two things had to change alongside registering the names. `test-macos` lost its
`continue-on-error: true`, because a job permitted to fail cannot gate anything — requiring one is
how a required check gets quietly disabled. And the names themselves are post-consolidation: the
`python-version` matrices are gone, so the contexts are bare job names with no `(3.12)` suffix. A
context that never reports blocks a PR forever, so **read the names off a completed run before
changing this set**, never off a doc:

```bash
gh pr view <n> --json statusCheckRollup --jq '.statusCheckRollup[] | .name'
```

### Checking whether `main` is protected — use the rulesets endpoint

**`gh api repos/user/ai-cli-utils/branches/main/protection` returns `404 Branch not protected` even
when `main` is fully protected.** That endpoint reports only *classic* branch protection. This repo
uses a **ruleset** (`main-protection`), and rulesets do not surface there at all. The 404 is not
evidence of anything.

That is not a hypothetical trap: it was read as "there is no protection on `main`" once already.
Commands that tell the truth:

```bash
# Every rule in force on the branch, whatever the mechanism
gh api repos/user/ai-cli-utils/rules/branches/main --jq '.[].type'

# The ruleset itself, including the required contexts
gh api repos/user/ai-cli-utils/rulesets --jq '.[] | "\(.id) \(.name) \(.enforcement)"'
gh api repos/user/ai-cli-utils/rulesets/<id>

# Cheapest one-line answer
gh api repos/user/ai-cli-utils/branches/main --jq '.protected'
```

Add rules by `PUT`ting the ruleset, which **replaces** it — send the existing rules and
`bypass_actors` back or you will silently drop them. The ruleset also enforces
`required_linear_history`, `deletion` and `non_fast_forward`.

Repository admins keep `bypass_mode: always`. That is what preserves the direct-push path for
commits touching only `.beads/`, and it means a flaky required check holds a merge rather than
hard-locking the repo.

## Merging through the queue

Pull requests to `main` merge through a [Mergify](https://docs.mergify.com/) merge queue, configured
in `.mergify.yml`. Every pull request is admitted on its own, with no label to add, once it is
open against `main`, is not a draft, has no conflict, comes from a branch of this repository rather
than a fork, and has `lint`, `test`, `test-macos` and `test-windows` green on its own head. Mergify
then tests it on top of `main` and every pull request queued ahead of it, two candidates at a
time, and squashes it once the same four checks are green on that combined candidate. Those are
the four required checks above, so the queue and the branch rules agree. The candidate runs on the same workflows as any pull
request, so the selective plan applies to it too (see
[A merge-queue candidate](#a-merge-queue-candidate)).

A candidate is judged on its whole diff, which includes the pull requests queued ahead of it, and
the plan names the queued pull request behind each refusal (see
[A merge-queue candidate](#a-merge-queue-candidate)). When a candidate fails, Mergify drops its pull
request from the queue and checks the candidates behind it again without it.

- A new push takes the pull request out of the queue; it is admitted again once its own checks are
  green on the new head.
- A draft stays out of the queue until it is marked ready. It is the only opt-out: a pull request
  that waits on something is a draft whose description opens with what it waits for.
- `merge-priority` moves a pull request to the front, for a fix to a red `main`.
- A red candidate drops its pull request from the queue and the rest carry on. Fix it and push.
- A pull request from a fork is never admitted, because its code would run with this repository's
  credentials.
- The squash commit is the pull request's title with its number, and its description as the body.
  It lists no commits and adds no `Co-authored-by` trailers, so a commit made under another git
  identity in the branch never puts that name or address on `main`.

The queue is the only normal merge route, so nothing else merges a pull request beside it.

### Merging directly when the queue is broken

A direct merge is for recovery only: Mergify, its GitHub App or the queue itself is broken, and
merges must continue. It is never a way past a red check; a pull request whose own checks are red
waits for a fix whatever the state of the queue.

1. Pause the queue, so it cannot merge at the same time as you. Queued pull requests keep their
   places.

   ```sh
   mergify queue pause -r <owner>/<repo> --reason "<why the queue is broken>" --yes-i-am-sure
   ```

   Read `mergify queue status -r <owner>/<repo>` back and confirm it reports the pause before you
   go on.
2. Merge the pull request directly, with its four required checks green on its head.
3. Unpause the queue with `mergify queue unpause -r <owner>/<repo>`. It carries on with the pull
   requests still queued, testing each on top of the new `main`.

Pause the queue rather than turning every queued pull request back into a draft: a pause keeps the
queue's order, and lifting it cannot re-admit a pull request someone held on purpose.

## `test-windows` survives an MSYS2 download outage

`test-windows` runs its tests in an MSYS2 shell set up by `msys2/setup-msys2`. Its default,
`release: true`, downloads the MSYS2 installer from GitHub Releases on every run, and that download
answered `Unexpected HTTP response: 504` on all three of the action's own retries (about 30 seconds
in total) on 2026-11-09. The job failed before any test ran; a re-run passed.

A failed attempt now waits and tries again. Attempt 1 is the action's default: it downloads the
installer and installs it under `RUNNER_TEMP` on the D: drive. After a 2-minute wait, attempt 2 does
the same into its own `location`, because the action refuses to install over the directory a failed
attempt leaves behind. After 4 more minutes, attempt 3 sets `release: false`. That reuses the MSYS2
the Windows runner image ships at `C:\msys64` and needs no download, and `update: true` brings it to
the same current packages through pacman, which moves to the next mirror on its own when one fails.
The first two attempts carry `continue-on-error: true`, and each later step is gated on the previous
attempt's `outcome == 'failure'`, so only a failure of attempt 3 fails the job.

`C:\msys64` is the last resort rather than the first choice. An earlier version of this fix used it
on every run, and two of the three runs that did hit the 40-minute job cap partway through pytest,
reaching 80% of the suite after about 2,200 seconds where comparable runs from D: got there in about
1,500. A direct benchmark in one job found no difference between the two drives in process start,
MSYS2 fork or tmux server start-up, so the cause is not pinned down. Running from D: in the normal
case keeps the job identical to what it was before the retries existed.

A run that needed a retry still reports `test-windows` as passed. The retry shows up as a failed
`msys2-attempt-1` step with an error annotation on the run page, which is where to look when
Windows runs start taking several minutes longer than usual.

## Windows suite runtime: two shards

`test-windows` used to be one job running the whole suite. By 2026-11 its pytest step took 34 to 39
minutes against the job's 40-minute cap: 33m56s, 35m04s and 34m52s on three `main` runs, and 35m51s
and 39m04s on a PR, where the second was cancelled mid-suite at 40m12s with no test failing. MSYS2
setup took 35 to 45 seconds each time, so the suite itself was the cost.

Measured on 2026-11-09, on `main`'s tree:

| Configuration | xdist workers | Suite time |
|---|---|---|
| `-n auto` (probe run 42684654867) | 2 | 1413 s |
| `-n auto` (`main` run 42585808128, same commit) | 2 | 2089 s |
| `-n logical` (PR run 42700237036) | 4 | 1330 s |
| `-n logical` (dispatch run 42700316295) | 4 | 1371 s |

Three things follow from that table:

- `-n auto` counts physical cores, and the 4-vCPU `windows-latest` runner reports 2.
- Doubling the workers saved about 5%, because each test took about twice as long: the slowest copier
  tests went from 17 s to 32-36 s. The suite is CPU-bound on this runner, not waiting on I/O.
- The same commit and worker count took 1413 s on one runner and 2089 s on another. Runner speed is
  what moves the total, and nothing in the suite controls it.

The slowest areas were the copier-update tests (real git and copier subprocesses) and the
session-name family, whose fixtures build a real bare git remote for every test. No test had a
Windows-specific sleep or timeout to scale.

So the job now runs as a two-job matrix, `test-windows (shard 1/2)` and `(shard 2/2)`. The
repo-root plugin `pytest_ci_shard.py` (`-p pytest_ci_shard --ci-shard=INDEX/COUNT`) assigns each
test to a shard by a CRC-32 of its node id, so the shards are disjoint, cover the suite and need no
coordination. It is hand-rolled because pytest-split and pytest-test-groups split by position in
the collected order when there is no stored durations file, and pytest-randomly shuffles that order
with a different seed in each job. pytest-shard hashes too, but has had no release since 2020.
A small `test-windows` job that `needs` both shards is what reports the required check, so the
ruleset is unchanged. It runs under `always()`, so a failed or cancelled shard turns it red
instead of leaving it skipped.

The 40-minute cap stays. Each shard carries half the work, so even the slowest runner measured leaves
it well under the cap. The cost is a second MSYS2 setup per run, which doubles the exposure to a
transient MSYS2 download failure. The step also passes `--durations=15` and omits `-q`, so every log
shows the worker count and the slowest tests.

### Twelve Windows shards since 2026-11-16

The session-name registry's real-Dolt test cases are slow on Windows, and they pushed both
Windows shards past the 40-minute cap at 46% and 62% (PR #582). Four shards were not enough
either. In run 43758174269, shard 1/4 finished in 36 minutes with 24 failures, and shards 2/4 to
4/4 were cancelled at the cap at about 84%. Of the 73 Dolt cases in shard 1/4, 22 failed because a
`dolt clone` overran its 60-second budget. Those cases took 70 to 137 seconds each, against 12 to
24 seconds for the same cases on macOS. No `dolt fetch`, `push`, `sql` or `reset` overran its own
budget. Most Dolt cases clone the registry at least once, for their observer and for each other
machine they simulate, so Windows pays that clone cost many times in every shard.

The product now gives a clone its own budget, `[session_names] registry_clone_timeout_seconds`,
which defaults to 300 seconds on Windows and 60 elsewhere. A clone is also the only remote call a
host's first read makes, with no fetch straight after it. Cases that used to stop at 60 seconds
now run to the end, so each shard's work goes up. The Windows matrix therefore runs eight shards,
`(shard 1/8)` to `(8/8)`, under the same `test-windows` rollup check. That halves the work of a
four-shard shard, which projects to about 25 minutes from the 4/4 shards' pace. Every Dolt case
still runs on Windows: none is skipped or deselected.

Eight shards were not enough either. In run 43786033751 the eight Windows shards took 20 to 34
minutes, and shard 5/8 was cancelled at the cap at about 95% with no failing test. In the same
run, three Dolt cases were killed by the suite-wide 300-second per-test bound. That bound uses
pytest-timeout's thread method, which ends the worker with `os._exit`, so xdist reported each
kill as a crashed worker. Real-Dolt cases now get a 900-second bound of their own
(`DOLT_TEST_TIMEOUT_S` in `tests/conftest.py`), and the Windows matrix runs twelve shards,
`(shard 1/12)` to `(12/12)`. At shard 5/8's pace, about 42 minutes for an eighth of the
suite, a twelfth takes about 28 minutes.

On 2026-12-06 the longest of twelve Windows shards still ran 24 minutes, past half the
40-minute cap, so a full run now splits into up to twenty shards of about 1260 measured
seconds each (`[shards.windows]` in `config/test-selection.toml`). The measurements are in
the selective-testing plan's "Shard retune (AC-9.2)" section.

Twenty shards still left a Windows shard at 26 minutes, because the node-id hash balanced test
counts, not seconds, and a few real-Dolt cases of several minutes each drew the same shard. The
Windows and macOS shard steps now pass `--ci-shard-durations` with their OS's per-test table, and
`pytest_ci_shard` places the timed tests longest first on the least-loaded shard; a test the
table does not name keeps its hash shard. The module docstring states the rule.

## macOS suite runtime: two shards

`test-macos` had a 45-minute cap and one job. Healthy runs on `main` took 42 minutes by
2026-11-15 (PR #583: 16:54 to 17:36 UTC), and a pull request adding the session-name
registry's real-Dolt test cases was cancelled at the cap at 83% with no failing test. It now
runs the same way as Windows: `test-macos (shard 1/2)` and `(shard 2/2)` split the suite with
`pytest_ci_shard`, and a small `test-macos` job that `needs` both reports the required check
under `always()`. The 45-minute cap stays and applies to each shard. A full run passed that cap
at 94% on two shards in 2026-11, before a fix stopped restart tests waiting out a relaunch
timeout. After that fix a full run's tests take about 46 minutes in all, so the planner splits a
full macOS run into up to four shards (`[shards.macos]` in
`config/test-selection.toml`): two shards left the longest at 31 minutes on 2026-12-06, past
half the cap.

## A stuck or crashed test shard

Every test shard's pytest step loads `pytest_session_deadline` with `config/ci-session-deadlines.toml`. The table
holds one deadline per lane, in seconds from the start of the session, and a grace:

| Lane | Deadline | Job cap |
|---|---|---|
| Linux | 90 min | none set, so GitHub's 360 min |
| macOS | 35 min | 45 min |
| Windows | 30 min | 40 min |

At the deadline each xdist worker writes the test it is running, or the last one it ran, and every thread's stack. The
controller then writes its own stacks and interrupts pytest as a Ctrl-C would, so the shard still prints its summary
and writes `junit.xml`. A run that has not ended a minute later exits with status 2 after a second dump. A shard that
fails this way shows `session deadline of N s reached` in its log; the stacks under it say where each process was.

A worker that dies is named at once, as `[gw2] crashed while running <test id>`, under xdist's own
`[gw2] node down` line. A pytest-timeout kill inside a worker is one such death. Its `Timeout` banner and thread stacks
appear just above that line, written to the worker's stderr because a worker's stdout is discarded. `tests/test_ci_session_deadline_contract.py` keeps each lane's deadline, its grace and five
minutes of setup inside the job's `timeout-minutes`. Raise a job's cap and its deadline together. The measured stall
that led to this is in `docs/bugs/ci-shard-stall-leaves-no-evidence.md`.

## bash 3.2 on Linux

The session-shell signal tests in `tests/test_stale_session_reaper.py` run under bash, zsh and
bash 3.2, the macOS `/bin/bash`, which drops a SIGINT that arrives during a foreground command
where bash 5 and zsh handle it. On a GitHub-hosted Linux shard, `ci.yml` builds GNU bash 3.2.57
from the ftp.gnu.org tarball, checks it against a pinned SHA-256, caches the binary with
`actions/cache` keyed on the version, OS and architecture, and exports `AI_CLI_TEST_BASH32` for
pytest. Locally, set `AI_CLI_TEST_BASH32` to a bash 3.2 binary to run those cases; without it, or
with a binary that does not report version 3.2, they skip with the reason. A self-hosted attempt
skips the build, so its bash 3.2 cases skip too. The GitHub-hosted Linux shard does not install zsh,
so the zsh cases run on macOS and on a developer host that has zsh, and skip on Linux CI.

## Mergify Test Engine upload (pilot)

`mergify-test-engine-upload` in `ci.yml` sends the Linux shards' JUnit reports to Mergify Test
Engine. It runs after `test-linux-shard` (under `always()`, so failed runs are reported too),
downloads only the `junit-linux-*` artifacts and never checks out the repository. It
authenticates with the job's GitHub OIDC token: the job alone has `id-token: write` (and
`actions: read`), and no Mergify secret is used. It runs on pushes and on pull requests from
branches in this repository; a pull request from a fork skips it. The job and its upload step
are `continue-on-error`, the step exits 0 when the OIDC endpoint or the reports are missing, and
the job is not a required check, so a Mergify outage never blocks a merge. The CLI is pinned
(`mergify-cli` in the job's `uv tool run --from`). `tests/test_ci_mergify_junit_upload_contract.py`
holds all of this.

## Session checklist

1. Treat CI results as meaningful. A failure is a code or workflow problem.
2. The local gate (`ruff check`, `ruff format --check`, `pytest`) remains the fast pre-push signal;
   CI is the cross-platform one, and it covers Windows, which no local run on Linux or macOS does.
3. Do not restrict the CI workflows to `workflow_dispatch` again without evidence that hosted jobs cannot
   execute — and "the checks are red" is not that evidence.

## A note on dispatching manually

`gh workflow run ci.yml --ref main`, authenticated with a fine-grained personal access token, can
return `HTTP 403: Resource not accessible by personal access token`. That is a **PAT scope** limit (the token lacks `Actions: write`), not a repository or
billing condition. Grant that permission if manual dispatch is needed, or push to a branch and let
the `pull_request` trigger do it.
