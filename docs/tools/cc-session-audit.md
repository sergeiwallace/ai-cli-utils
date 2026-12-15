# `ai audit-sessions` — survey titled Claude Code sessions, and drive their adoption

`ai adopt-session` fixes **one** session whose name and location you already know.
`ai audit-sessions` answers the questions you have to ask before that: which titled
sessions exist, where do they really live, and which ones will `ai c <n>` fail to
resume?

It is read-only by default. With `-a/--adopt` it drives adoption for everything
safe to adopt, delegating to the same code path as `ai adopt-session` — so every
refusal that command makes, this one makes too.

## Usage

```sh
ai audit-sessions                        # survey everything, write nothing
ai audit-sessions -r /path/to/myproject  # only sessions owned by one repo
ai audit-sessions -t myproject-2         # only one title
ai audit-sessions -a -n                  # show what adoption would do, write nothing
ai audit-sessions -a                     # adopt, after a confirmation prompt
ai audit-sessions -a -y                  # adopt without the prompt
ai audit-sessions -t myproject-2 -b      # clear a stale worktree binding, nothing else
```

## Options

| Short | Long | Meaning |
| --- | --- | --- |
| `-r` | `--repo` | Report only sessions owned by this repo root (default: every repo found) |
| `-t` | `--title` | Report only the session with this exact title |
| `-a` | `--adopt` | Adopt every session that is safe to adopt |
| `-n` | `--dry-run` | With `-a`: show what would be adopted without writing anything |
| `-y` | `--yes` | Skip the confirmation prompt (never covers a title collision) |
| `-N` | `--naming` | Read-only naming census across slots, registry and launch artifacts |
| `-b` | `--clear-stale-bindings` | Clear stale worktree bindings in place, without adopting (live bindings are left alone) |

## What it reports

Per session: the title, the transcript path, its line count and size, the working
directory it recorded, the repo that owns it, whether it already sits in its
`.worktrees/<title>` slot, whether a process is currently running it, and whether
`ai c <n>` actually resolves it from that slot.

Two conditions get called out separately:

* **Title collisions** — one title claimed by more than one transcript, listed
  with every claimant. Reported in the survey itself, before any adoption is
  attempted.
* **Skips** — each session that is not safe to adopt, with the specific reason
  (live, colliding, already adopted, no recorded cwd, no owning repo, or a title
  that is not `<prefix>-<index>` and so cannot be addressed by `ai c <n>`).

## How discovery works, and why it matters

The survey scans **outward from `~/.claude/projects/`**, not inward from a list of
repositories.

That direction is the point. Walking known repos means enumerating every place a
session might sit — the repo root, `<repo>/.worktrees/<name>`,
`<repo>/.claude/worktrees/<id>` (Claude Code's own agent worktrees), and whatever
convention appears next — and any place nobody thought to enumerate is silently
missing from the report. That is exactly the defect this command was written to
catch: a session documented as living at a repo root actually lived in an agent
worktree, and adopting it by title from the root failed with "no transcript titled
X" until its real directory was supplied by hand.

Every session, wherever it ran, has a project directory under
`~/.claude/projects/`, and each transcript records the working directory it ran in.
So the transcripts are the census and the repo is *derived* from the recorded cwd.
Nothing has to be supplied by the caller.

Attribution uses path shape first: anything under `<repo>/.worktrees/` or
`<repo>/.claude/worktrees/` belongs to `<repo>` by construction, whether or not
that directory still exists — a cleaned-up worktree must still be attributed,
because its transcript outlives it. Only when neither convention appears does it
walk up looking for a repository marker.

### What counts as "already adopted"

Adoptedness is decided by **where the transcript file sits** — whether its project
directory is the one the worktree slot slugifies to — and by whether `ai c` actually
resolves it. It is deliberately *not* decided from the `cwd` recorded in the
transcript's records.

The distinction is not academic. An adoption moves the transcript into the slot's
project directory, which is what makes `ai c <n>` resolve it, and rewrites the cwd
fields it needs to — but a long transcript legitimately keeps thousands of
historical cwds pointing at wherever the session originally ran, including
sub-agent paths under `.claude/worktrees/agent-*`. One real session carried 5062
records with the old repo-root cwd against 140 rewritten ones, and was resuming
perfectly. Judging from the cwd majority reports such a session as still needing
adoption, which is the wrong answer: re-adopting a working session is at best a
no-op and at worst disturbs one that currently resumes.

`slug-mismatch` still reports the cwd-versus-directory comparison, because "this
transcript still carries pre-adopt cwds" is worth seeing. It is informational only
and never drives the adoptable/skip decision.

### The slug is one-way

A project directory name is the working directory with every non-alphanumeric
character replaced by `-`, so `/home/user/my_proj` and `/home/user/my-proj`
slugify identically and the mapping cannot be inverted. The recorded cwd is
therefore the only reliable source of a session's real path. It is *checked*
against its containing directory by re-slugifying it; a mismatch is reported as
`slug-mismatch`, which means the transcript was moved without its cwd fields being
rewritten.

## Worktree bindings

A session that ever entered a worktree mid-conversation records a
`worktree-state` entry whose `worktreeSession` holds the worktree path and the
directory to return to (`originalCwd`). While that binding is non-null, leaving
the worktree makes Claude Code rename the transcript into the project directory
of `originalCwd`. Adoption clears it (see
[`cc-session-adoption.md`](cc-session-adoption.md) step 2b), but a session that
is already in the right project directory and was never adopted can still carry
one, and the next worktree exit moves it out.

The survey reports every session whose **last** `worktree-state` record is
non-null, under `Worktree bindings`, with the worktree path, the directory it
returns to, and whether the binding is live or stale. The session line carries
`LIVE-worktree-binding` or `stale-worktree-binding`.

`-b/--clear-stale-bindings` rewrites each stale binding to
`worktreeSession: null`, which is what Claude Code writes on a clean exit. It does
not move the transcript and does not touch any `cwd` or `relocated` field. Combine
it with `-t` or `-r` to narrow it to one session or one repo. The survey without
`-b` is the preview, so `-b` cannot be combined with `-n`, `-a` or `-N`.

A binding is **live**, and left alone, when its `worktreePath` still exists **and**
the transcript's most recent `cwd` lies inside it. Claude Code stamps each
conversation record with the directory the session was in, so the last stamp is
where the session is, or was when it stopped. An existing worktree the session has
since left is not in use, and a worktree that no longer exists cannot be returned
to, so either half failing makes the binding stale. A session with a running
process is refused as well, live or stale, because rewriting a transcript under
its writer races it.

The rewrite goes to a sibling temp file followed by an atomic replace, so a
failure leaves the original intact and the temp file is removed. A transcript with
nothing to change is not written at all, so a second run reports
`0 record(s) cleared` and leaves the file's inode and mtime as they were.

The relocation behaviour this relies on was observed against Claude Code
2.1.223. If a later version moves the rename from the worktree-exit path into
the resume path, re-verify both this repair and the adoption-time fix.

## Refusals are reported, never routed around

Two refusals belong to the adoption module and stay there:

* **A duplicate title is an unconditional gate.** `ai c` resolves a title by
  scanning newest-first for the first matching `customTitle`, so two transcripts
  claiming one title make resume nondeterministic — it would silently pick one of
  two conversations. A human has to choose which one keeps the name.
  **`-y/--yes` does not cover this**, by design.
* **A live session is refused.** Adopting one moves its transcript out from under
  a running process that still has it open.

`audit-sessions` classifies both *before* calling the adopter, so a bulk run reports
them as expected skips and keeps going. One refusal never aborts the batch. The
adopter's own gates remain the authority and still fire regardless.

A duplicate title is skipped wherever it occurs, including across repos: titles
double as worktree directory names and as the argument to `ai c`, so a duplicate
anywhere is a human decision.

## Exit codes

`0` when nothing was skipped and nothing refused; `1` when any session was skipped
or any adoption was refused, so a script can tell "all clean" from "needs a human".
A survey with no `-a` exits `0`. With `-b`, `0` unless a rewrite failed; a
refused live binding or running session is an expected skip.

## See also

* [`cc-session-adoption.md`](cc-session-adoption.md) — what an adoption actually
  moves, and the full inventory of session state
* [`cc-session-migration.md`](cc-session-migration.md) — moving a single
  transcript between project roots

## Naming census

`ai audit-sessions -N` (or `--naming`) cross-checks session slots against the
last locally available name-registry tree and the machine's registered aliases.
It also reports orphan scripts, watcher/worktree locks and task namespaces,
launcher metadata disagreements, mismatched transcript titles and attached
branches, and human names within one edit on the same machine. Slot discovery
is independent of transcripts, so an abandoned directory with no conversation
or registry row still appears. `-r/--repo` limits repository checks and
`-t/--title` limits the reported identity; global orphan artifacts remain
visible when their owning repository cannot be established.

This mode is always read-only and refuses `-a/--adopt`. It does not fetch or
initialize the name registry, repair Git metadata, migrate configuration, or
remove anything. Exit status is `1` when violations are found, otherwise `0`.
`probe`/`test` segments and registered label-only titles are noncanonical;
`<session>-agents` is a container rather than a session home. Legacy names are
reported even while the configured migration window still permits reaching
them. See [the naming validation inventory](../bugs/session-naming-validation.md)
for the grammar, enforcement boundaries and compatibility limits.
