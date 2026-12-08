# Migrating a Claude Code session between project roots (`ai migrate-transcript`)

> Move a Claude Code conversation that was started in one directory (typically a
> repo root) into another directory's session store (typically a `.worktrees/<name>`
> worktree), so `ai c <n>` launched there resumes it with full history.

## The problem

Claude Code keys all per-conversation state to the session's **working directory**.
Each transcript is a JSONL file under:

```
~/.claude/projects/<slug>/<session-uuid>.jsonl
```

where `<slug>` is the absolute cwd with every non-alphanumeric character replaced
by `-` (so `/home/user/projects/myproject` → `-home-user-projects-myproject`).
A session run at the repo root and a session run inside that repo's
`.worktrees/myproject-2` worktree therefore live in **two different project
directories**, and neither launch can see the other's history.

`ai c 2` (bare mode) resumes a session like this:

1. compute the worktree path (creating `.worktrees/myproject-2` if needed),
2. scan **that worktree's** project directory for the newest transcript whose
   current (last) `customTitle` equals the ai_name (`myproject-2`),
3. launch `claude --resume <session-id>` with the match's UUID.

The tmux session supervisor resolves its resume target the same way, through
`ai internal resolve-continue-target <worktree> <ai_name>`.

After `ai migrate-session OLD NEW`, a session that was still running when it was
migrated writes its old title back into its transcript, so the transcript it
lives in reads OLD and the scan in step 2 misses it. When this host's
`session-migrations.jsonl` records a migration from OLD to NEW, the resume takes
the newest transcript currently titled OLD instead, as long as every transcript
titled NEW was started after that migration. A transcript titled NEW that is
older than the migration is the session's own retitled history and still wins.

A session relaunched under NEW before its migration finished starts a second
transcript titled NEW, which can then be the most recently active one. The
ledger names the transcripts each migration moved, so when several transcripts
are titled NEW the resume takes the newest moved one, and its note names each
transcript it skipped because no migration moved it. A slot with no migration on
record still resumes the most recently active transcript titled NEW.

So if the conversation you want was actually run at the repo root — e.g. a plain
`claude --name myproject-2` after `ai c 2` failed to launch — its transcript sits
in the repo root's project directory where step 2 can never find it. The fix is
to migrate the transcript (and its sidecar data) into the worktree's project
directory, rewriting the recorded working-directory fields on the way.

## Usage

Run from the repo root the session was started in (or pass `-s/--source`):

```bash
# What would happen (recommended first):
ai migrate-transcript .worktrees/myproject-2 --title myproject-2 --dry-run

# Do it (move semantics — source transcript is removed after verification):
ai migrate-transcript .worktrees/myproject-2 --title myproject-2

# Then resume it:
ai c 2
```

### Options

| Option | Meaning |
|---|---|
| `DEST` (argument) | Destination project root — the worktree directory. Must already exist. |
| `-t/--title NAME` | Select the source session by its `customTitle` (the `--name` it was launched with). Newest match wins, same as resume. |
| `-u/--uuid UUID` | Select by session UUID instead (exact — it is the transcript filename). Wins over `--title` when both are given. |
| `-s/--source DIR` | Project root the session ran in. Default: current directory. |
| `-k/--keep-source` | Copy instead of move — leave the source transcript and sidecar in place. Note both copies then share a UUID; resuming both will fork histories. |
| `-p/--preserve-cwd` | Skip the cwd rewrite (see below). |
| `-d/--dry-run` | Report what would be migrated (file, line count, rewrite count) without writing. |
| `-f/--force` | Overwrite an existing destination transcript with the same UUID. |

## What migration does

1. **Locates the source transcript** in the source root's project directory, by
   `customTitle` (newest-first scan, identical to the resume matcher) or UUID.
2. **Rewrites recorded working directories**: each JSONL record's top-level
   `cwd` and `originalCwd` fields that equal the source root, or live under it,
   are rewritten to the destination root (subpaths keep their suffix — a
   sub-agent record with `cwd=<root>/docs` becomes `<dest>/docs`). Lines that
   don't parse as JSON, and paths outside the source root, are byte-preserved.
   Conversation *content* mentioning old paths is deliberately untouched.
3. **Writes the destination transcript** into the destination project directory
   (created `0700` if absent, matching Claude Code's layout), preserving the
   source file's mtime so `--continue`'s newest-first ordering stays honest.
4. **Verifies** the destination line count matches before touching the source.
5. **Moves the sidecar directory** `<uuid>/` (sub-agent transcripts,
   tool-results) alongside the transcript.
6. **Removes the source** (unless `--keep-source`).

### Why the cwd rewrite matters (and when to skip it)

Claude Code reads the transcript's recorded `cwd` on resume for context (the
session's shell still starts wherever you launched it, but hooks, statuslines,
and the session's own self-description read the recorded value). Migrating a
root session into a worktree without the rewrite leaves the conversation
believing it lives at the root — the exact confusion worktree isolation exists
to prevent. `--preserve-cwd` exists for the forensic case: archiving a
transcript into another directory while keeping it as a faithful record.

### What is deliberately NOT migrated

- **The project `memory/` directory** (auto-memory, `MEMORY.md`): it is shared
  by *all* sessions in the source project directory, including ones still
  running there. Moving it would strand them. If the destination should carry
  the memory too, copy the relevant files manually.
- **UUID-keyed state outside the project dir** (`~/.claude/todos/`,
  `~/.claude/teams/session-<uuid>/`, statusline state): keyed by session UUID,
  which migration does not change — they keep working wherever the transcript
  lives.
- **CC task namespaces** (`~/.claude/tasks/<namespace>/`): a session launched
  without a pinned task list writes tasks under a namespace derived from its
  UUID rather than its name, so `ai c` does not see them after a bare migration.

For the full job — worktree creation, the task-namespace merge, auto-memory, the
duplicate-title gate, and a post-move check that `ai c` really resolves the
result — use `ai adopt-session`, which reuses this module for the transcript
step: [cc-session-adoption.md](cc-session-adoption.md).

## Safety properties

- Selector required — the command never guesses which session you meant.
- Destination must exist; it never creates a worktree for you.
- An existing destination transcript with the same UUID is an error without
  `--force` (that means the session already lives there — migrating over it
  would destroy history).
- The source is deleted only after the destination is written and re-verified;
  any failure leaves the source untouched.
- A title/worktree-name mismatch (migrating `myproject-2` into
  `.worktrees/myproject-7`) is a warning, not an error — resume matches by
  title first, so the transcript may only be picked up via the mtime fallback.

## Verifying a migration

```bash
# 1. Transcript landed:
ls ~/.claude/projects/<dest-slug>/<uuid>.jsonl

# 2. Every line still parses and cwds point at the worktree:
python3 -c "
import json,sys
[json.loads(l) for l in open(sys.argv[1]) if l.strip()]
print('ok')" ~/.claude/projects/<dest-slug>/<uuid>.jsonl

# 3. Resume finds it:
ai c <n>       # then check the conversation history is present
```

Implementation: `src/ai_cli/cc_migrate.py` (library, stdlib-only) and the
`migrate-transcript` command in `src/ai_cli/main.py`. Tests: `tests/test_cc_migrate.py`.

## Migrating an unmanaged session

Exit the unmanaged Claude Code session, then run from any directory. Pass
its current conversation name or UUID, the target repository root, and a first
name to reserve.

```sh
ai migrate-session session-1 -e claude -r ~/projects/myproject -t ada -n
ai migrate-session session-1 -e claude -r ~/projects/myproject -t ada -y
cd ~/projects/myproject
ai c ada -r
```

Use `-C/--source PATH` to restrict the search to the original workspace. The
preview lists the qualified worktree, first name, client records and Beads
issues the plan will carry. See the equivalent
[`ai adopt-session` command](cc-session-adoption.md#adopting-a-stopped-claude-code-conversation-from-any-directory)
for the artifacts carried to the new slot.

For a stopped Codex CLI, desktop, or `codex app-server --remote-control`
conversation, use `-e cx` and its exact thread ID or unique name.

```sh
ai migrate-session "example thread" -e cx -r ~/projects/myrepo -t ada -n
ai migrate-session "example thread" -e cx -r ~/projects/myrepo -t ada -y
cd ~/projects/myrepo
ai cx ada -r
```

Follow the same store and shutdown requirements as for
[Codex adoption](cc-session-adoption.md#adopting-a-codex-conversation).

For Antigravity, stop the conversation and close its tmux session on the host
that owns it. Pass the conversation UUID as the selector.

```sh
ai migrate-session 11111111-2222-4333-8444-555555555555 -e agy -r ~/projects/myproject -t ada -n
ai migrate-session 11111111-2222-4333-8444-555555555555 -e agy -r ~/projects/myproject -t ada
ai g ada -r -p myproject
```

If the UUID matches multiple workspaces, add `-C/--source` with the original
workspace. Approval binds the UUID to the new worktree and keeps the native
conversation and its artifacts in the Antigravity store.

For Pi, exit the session and use `-e pi` with its ID, exact title, or JSONL
path. Both commands use the same transfer, including the saved history,
in-record extension state, and Beads re-key described in the
[Pi adoption guide](cc-session-adoption.md#adopting-a-pi-session).

```sh
ai migrate-session session-1 -e pi -r ~/projects/myproject -t ada -n
ai migrate-session session-1 -e pi -r ~/projects/myproject -t ada -y
cd ~/projects/myproject
ai p ada -r
```

Each adapter-backed transfer records the pair in the migration ledger and runs the
same verification check as a slot rename, so `ai migrate-session --status` reads a
completed transfer as verified finished. If an adapter-backed transfer fails after
reserving the name, repeat the same command or finish the remaining parts with
`ai migrate-session --finish`. The local ownership receipt ties the reservation to
the selected conversation. If the process stopped before writing that receipt,
resolve the held name through the name registry before retrying.

## Repeating a session rename

`migrate-transcript` above moves conversations between roots. To retry an entire
session rename, repeat `ai migrate-session OLD -t NAME -y`, including after a
partial failure. It checks existing parts and reports a final `part | status`
table. Exit 0 means complete (or a valid dry-run plan), 1 means partial and
retryable, and 2 means refused or invalid usage. Named dry runs validate the name
and run hook preflights. See [session rename recovery](cc-session-adoption.md#repeating-the-original-migration-command).
