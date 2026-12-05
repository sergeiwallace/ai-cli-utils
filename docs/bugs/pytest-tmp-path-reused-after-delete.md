---
title: "A test's fresh tmp_path already held another test's files on a macOS CI worker"
category: bug
tags: [bug, tests, pytest, xdist, tmp_path, macos, ci]
status: fixed
template_version: "bug-1.0.0"
---

<!-- doc:region name="summary" kind="replaceable" -->

# A test's fresh tmp_path already held another test's files on a macOS CI worker

**Status:** fixed: a test is never handed a path an earlier test in the same process was given. The process that
wrote into the reused path was not identified.

**Severity:** P2: an intermittent setup error on the macOS CI leg that fails a run whose tests all pass

**Created:** 2026-12-05

## Summary

A macOS CI shard (run 47563368278, attempt 1) ended `3537 passed, 50 skipped, 2 warnings, 1 error`. The error was in
the setup of `test_given_no_published_generation_when_migrated_for_real_then_it_refuses_naming_sync_names[git-args0]`:

```text
tests/test_migrate_to_name.py:502: in unpublished
    (tmp_path / "fleet").mkdir()
FileExistsError: [Errno 17] File exists: '<temp>/aipt/pytest-of-runner/pytest-0/popen-gw2/test_given_no_published_genera0/fleet'
```

pytest names a test's directory after the first 30 characters of the test name and the highest number already on disk
plus one. `tmp_path_retention_policy = "failed"` deletes a passing test's directory at teardown, so the number of a
deleted directory is free again. The eight cases of the three `test_given_no_published_generation_...` tests share
those 30 characters, and a serial run of them measured all eight receiving the same path,
`.../test_given_no_published_genera0`.

pytest's `make_numbered_dir` creates the numbered directory with a plain `mkdir` and moves to the next number if it
exists, so `genera0` was new when the failing test got it. Its fixture chain (the autouse fixtures, `registry_backend`
and `slot`) never creates `fleet`; a Python audit hook on every `mkdir` and write-open under a `fleet` path saw none
outside a test's own call. The `fleet` directory therefore came from something still writing under the path an
earlier test had been given. The shard's JUnit report lists `...[dolt-args1]`, a test with the same 30-character
prefix, two entries before the failing one, and the failing test's whole record took 0.304 s, so the write landed
within the failing test's setup.

## What was ruled out on Linux

None of these reproduced the late write, so the writer is specific to the macOS runner (git 2.56.1, Dolt 2.3.4,
slower process start) or to its timing:

1. No process outlived a test. After each of the eight tests' teardown, no process that started during the test had
   the test's path in its arguments, working directory or environment.
2. No file changed after teardown. With every `tmp_path` kept (`-o tmp_path_retention_policy=all`), no file or
   directory under any of the eight paths had an mtime or ctime later than its test's teardown.
3. Dolt waits for its git children. With `GIT_TRACE2_EVENT` on every git process and a timing shim around `dolt`,
   every git process Dolt 2.7.7 and Dolt 2.3.4 started exited before its `dolt` call returned.
4. The detached `git maintenance run --auto --detach` processes did no work. The receive-pack of each push into the
   fixture's bare remote starts one, and so do the fixture's own commits and clones. Each exited within a millisecond,
   and it works on paths relative to a working directory the teardown removes.
5. Load did not reproduce it. Three runs of the file on four workers, and the eight tests run twelve times each on
   three workers, passed.

<!-- /doc:region -->

## Fix

The session-scoped autouse fixture `_tmp_path_never_reused` in `tests/conftest.py` replaces the `make_numbered_dir`
that `_pytest.tmpdir` uses for `tmp_path` and `tmp_path_factory.mktemp` with `_make_numbered_dir_never_reused`. It
takes the next number past both the highest on disk and the highest this process has already handed out for that
prefix, so a passed test's deleted directory number is never reused. A late write then lands in a directory no live
test owns, which pytest removes with the base directory at the end of the run. The base directory's own `pytest-N`
numbering is unchanged.

The fixture reaches every test, so the `tmp-path-never-reused` row under `[[conftest_guards]]` in
`config/test-selection.toml` declares it and its helper, with the tests that drive them, and a change to either
selects those tests instead of failing the plan closed.

## Regression tests

`tests/test_tmp_path_isolation.py` drives a real serial inner pytest run of two tests whose names share their first
30 characters. The first passes and its path is kept, as a late writer would keep it. The second writes `fleet` under
that kept path, then makes `fleet` in its own `tmp_path`. Without the fix both are the same path and the inner run
fails with the CI error, `FileExistsError: ... test_inner_given_a_shared_tmp_0/fleet`.

## Verification

- `tests/test_tmp_path_isolation.py`: `1 failed` at the base commit, `1 passed, 2 skipped` with the fix.
- The eight `test_given_no_published_generation_...` cases, run serially, now get `genera0` to `genera7`.
- `tests/test_migrate_to_name.py -n 4`: five runs in a row passed.
- The whole suite, `-n 8`: `10186 passed, 209 skipped, 1 xfailed`.
