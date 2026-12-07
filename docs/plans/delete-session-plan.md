---
title: "ai delete-session: remove every artifact of one session and free its name"
category: plan
tags: [plan, session-management, names, cleanup]
status: approved
source: "claude-opus-5-5"
template_version: "plan-1.0.0"
related_docs:
  - docs/designs/session-name-registry-dolt.md
  - docs/designs/stale-session-reaper.md
---

<!-- DOC-LINK CONVENTION: link other docs as PLAIN RELATIVE Markdown links with plain link text,
     NO backticks. Never use the vscode://file scheme. -->

# ai delete-session: remove every artifact of one session and free its name

## Founding Ask Coverage

The owner asked for one command that deletes everything a test session left behind (its worktree,
its client transcript and any other artifact) so its name is no longer reserved, and for names to
be freed on their own once a session's worktree and transcript are gone. Cleaning up one test
session by hand took seven steps across two hosts:

| Step | Command used by hand | Why it was needed |
|---|---|---|
| 1 | `ai exit-session NAME` (local, then `--remote`) | Refused: the session was not in the run-state registry |
| 2 | `ai sessions stop NAME` | The tmux session was still running after 30 s |
| 3 | `tmux kill-session` by exact name, on the owning host | The only way left to stop it |
| 4 | `ai retire-session NAME --repo REPO` | Refused until the tmux session was gone |
| 5 | `git branch -d` of the session branch | retire-session keeps branches |
| 6 | `ai release-name NAME` on another host | Refused: only the owning host may test the worktree and transcript |
| 7 | `ai release-name NAME` on the owning host | Succeeded |

| Ask | Coverage |
|---|---|
| One command for every artifact of a named session | D-1, D-2; T-01 to T-04 |
| Works from any host by routing to the owning host | D-3; T-05 |
| Dry run, confirmation, anchored backup of anything not provably empty | D-2, D-4; T-01 to T-03 |
| Names freed on their own, with no manual release | D-5; T-06 |
| Regression tests on every machine profile and operating system | T-01 to T-06 |

**Status:** BUILT (every Decision resolved; no open question). T-01 to T-06 are implemented in `src/ai_cli/session_delete.py` and `src/ai_cli/name_reconcile_trigger.py`.

## Current state

Each step already exists as a guarded command, and each refuses on its own terms:

- `ai exit-session` stops the exact recorded processes, and reaches another host through the
  recorded remote mirror with an acknowledged receipt. A session missing from the run-state
  registry is refused.
- `ai retire-session` anchors the branch tips under `refs/preserved/retire-session/`, then removes
  the checkout and its registry entry. It refuses while the session runs or the checkout holds
  uncommitted work or a commit that is in neither its upstream nor `origin/main`. It keeps the
  branches and leaves the client's project directory in place.
- `ai release-name` releases a row only after two absence tests, the worktree and the client
  transcript (`probe_absence`). Only the row's machine may run them.
- `ai reconcile-names` runs the same tests over every row. Before this plan nothing called it
  automatically: the CLI command was its only caller, so a name stayed held until someone ran it
  by hand on the owning host. D-5 adds the two triggers.

## Design Decisions

### D-1: One command that composes the existing steps

`ai delete-session NAME` runs the existing steps in a fixed order: stop, retire the worktree,
retire the branch, back up and remove the transcript, then release the name. Each step keeps its
own refusal, and the first refusal stops the chain with that step's message and the steps that
already ran. No step gets a bypass. Re-running the command continues from the first step not yet
done, because each step reads current state.

Options: `-n`/`--dry-run`, `-y`/`--yes`, `-r`/`--repo`, `-t`/`--timeout`. The name fits the
repository's {verb}-{noun} rule.

Rejected: a new deletion path beside the existing commands. It would need its own copy of every
liveness and unique-work check, and the two would drift.

### D-2: What each step removes

| Artifact | Step | Rule |
|---|---|---|
| Agent, supervisor and tmux session | stop | `exit-session`'s recorded identities. An unregistered session is stopped only when its tmux session name matches exactly, the name row is held by this host, and no other run-state record names that tmux session. |
| Worktree and its venv | retire-session | Unchanged. The venv lives inside the checkout and goes with it. |
| Session branch | branch retire | Deleted only when its tip is anchored and contained in its upstream or `origin/main`. Otherwise it is kept and named in the report. |
| Run-state and registry rows | retire-session, then stop's record | Unchanged. |
| Client transcript | transcript | Copied into a dated archive under the state directory, read back, then removed through the client adapter. |
| Name row | release | `release_name`, whose absence tests now pass. |

### D-3: Owning-host routing

The command runs where the session lives. Run on another host, it sends a delete request through
the same remote-mirror receipt channel `exit-session --remote` uses, and waits for the owning
host's acknowledged result. With no mirror for the session, it refuses and prints the exact
command to run on the owning host. A dry run from another host returns the owning host's plan
without writing anything.

### D-4: Confirmation and backup

Without `--yes`, the command prints the full plan (each artifact, the step that removes it, and
what is kept) and asks once. `--dry-run` prints the same plan and writes nothing. Everything not
provably empty is kept or archived before removal: branch tips are anchored by retire-session, and
the transcript is archived and read back before removal. The archive path is printed with a
restore command.

### D-5: Names freed on their own

Two triggers run the existing `reconcile` on the owning host, so no manual `release-name` is
needed:

1. `delete-session` and `retire-session` end with `reconcile --title NAME`.
2. Each `ai c` launch starts a background `reconcile-names` on its host, at most once per hour
   (a timestamp in the state directory), so a transcript removed outside this tool still frees its
   name. The launch never waits for it, and a failure is logged, never raised.

## Implementation Tasks

| Task | What | Tests (given, when, then) |
|---|---|---|
| T-01 | `delete-session` command, local path: plan, confirmation, dry run, step chain | A registered dead session on this host is fully removed and its name freed. A live session is refused at stop, with nothing removed. |
| T-02 | Stop for an unregistered session (D-2 rule) | A tmux session with the exact name, held by this host, is stopped. A tmux session named in another session's run-state record is refused. |
| T-03 | Branch retire and transcript archive | A merged, anchored branch is deleted. An unmerged branch is kept and reported. The transcript archive is read back before removal. |
| T-04 | Resume after a refusal | A run that stopped at retire-session continues from that step when re-run. |
| T-05 | Owning-host routing through the remote mirror | A delete from another host acts on the owning host and reports its result. With no mirror it refuses with the owning-host command. |
| T-06 | The two reconcile triggers | A name whose worktree and transcript are gone is released by the next launch's reconcile, with no manual release. |

Every task's tests run on Linux, macOS and Windows CI. Paths come from `pathlib`. The tmux step is
skipped on a host without tmux, with a stated reason.
