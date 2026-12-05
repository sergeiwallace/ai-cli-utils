---
title: "[AI-CLI-2ntqu] A registry git failure said only 'failed:' when git died without stderr"
category: bugs
tags: [bug, session, name-registry, git, diagnostics]
status: fix-deployed
severity: P2
task: AI-CLI-2ntqu
---

# [AI-CLI-2ntqu] A registry git failure said only "failed:" when git died without stderr

**Status:** fix-deployed

**Severity:** P2

**Created:** 2026-12-01

**Task:** `AI-CLI-2ntqu`

## Symptoms

A session launch refused while creating its worktree, with a message that named no cause:

```text
worktree: Error: could not create or reuse the isolated session worktree; refusing to launch
in the repository root. name registry rule refused 'myrepo-host-ada'. Fix: git cat-file
--batch failed:  Re-run once the git worktree error above is resolved.
```

The text after `failed:` was empty. The next launch, a few minutes later, succeeded. Other
git readers on the same host failed in the same window, so git itself was failing, but the
message gave no way to tell a killed git from a refused one.

## Root cause

`FleetRegistry._git` in `src/ai_cli/name_registry.py` raised `RegistryError` with git's
stderr and nothing else. A git that is killed by a signal, or that exits non-zero without
writing to stderr, produced `git cat-file --batch failed: ` followed by nothing. The exit
status, which is the only evidence such a failure leaves, was dropped.

No caller parses the message text, so the change below cannot alter control flow.

## Fix

`_git_failure_cause` formats the failure as the signal name when git was killed
(`killed by SIGKILL`) or the exit status otherwise (`exit status 3`), followed by stderr when
there is any, or `nothing on stderr` when there is none.

## Regression test

`test_given_git_killed_or_silent_when_the_registry_reads_blobs_then_the_error_names_the_cause`
in `tests/test_name_registry.py` puts a `/bin/sh` stand-in for `git` first on `PATH`. It is
the real git for every subcommand except `cat-file`, where it either kills itself with
`SIGKILL` or exits 3 with no output. It then drives the registry's own git call against a
real repository.

- RED at the unfixed code: both cases failed with `Actual message: 'git cat-file --batch failed: '`,
  the message the launch printed.
- GREEN after the fix: both cases pass.
- The test is skipped on Windows, where a POSIX signal and a `/bin/sh` stand-in do not exist.

The registry test file and the repository hygiene, skip-hygiene, CLI-docs and process
hygiene scans pass serially: 281 passed.

## Rejected hypotheses

- **The registry refused the name.** The message is built as a naming-rule refusal, but its
  cause is the git error it wraps; the same name was accepted on the next launch.
- **The test file's slow regeneration test is caused by this change.** It timed out once in
  a full-file run on a loaded host, and passed alone. With a real git first on `PATH` instead
  of a slow host wrapper, the whole file passed in under 13 minutes. Nothing reads the
  message text.

## Prevention

A failure message built from a subprocess must carry its exit status. Stderr is optional
evidence; the status is not, and a process killed from outside leaves nothing else.
