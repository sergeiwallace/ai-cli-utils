---
title: "migrate-session recreated the legacy <host>--<session>-agents container name"
category: bugs
tags: [bug, worktree, migrate-session, naming]
status: fix-deployed
severity: P1
---

# migrate-session recreated the legacy host-prefixed agents container

**Status:** fix-deployed

**Severity:** P1

**Created:** 2026-12-14

## Symptoms

Agent worktree containers named `<host>--<session>-agents` kept appearing beside the
canonical `<session>-agents` containers, even after every tool that creates agent
worktrees had moved to the canonical name.

## Root cause

Two producers wrote the host-prefixed form. One lives outside this package and was
fixed there. The other was `migrate-session` in this package: when a session was
renamed, its plan moved `<host>--OLD-agents/<leaf>` to `<host>--NEW-agents/<leaf>`.
Three places derived the new container by swapping only the session part of the name:

- `_host_containers` in `src/ai_cli/session_migrate_agents.py`, which plans the
  worktree moves;
- the recorded-cwd mapping in `_plan_project_dirs` in the same file, which plans the
  Claude Code project directory renames;
- `pairs_for` in `src/ai_cli/session_migrate_links.py`, which plans the symlink
  rewrites.

So every rename of a session that still had a host-prefixed container wrote a new
directory under the legacy name, and the tests pinned that behaviour.

## Fix

All three now map `<host>--OLD-agents` to the canonical `NEW-agents` container. Because
a plain `OLD-agents` container and one or more host-prefixed ones can now land in the
same place, the worktree plan records each destination it has already planned and marks
a second move to the same path as a conflict (`SKIPPED (target exists)`), so both
worktrees stay where they are and the run reports it.

A host-prefixed container left under a new session name by an earlier version
(`<host>--NEW-agents`) is not moved by this fix; the links planner still maps a stale
link into it to where it actually is.

## Verification

- `tests/test_session_migrate_agents.py` pins the canonical destination for a
  host-prefixed worktree (dry run, migrate and `--finish`) and for a reaped agent's
  project directory.
- A new test pins the shared-leaf conflict. It fails without the planned-destination
  check.
