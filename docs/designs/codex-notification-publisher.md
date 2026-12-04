---
title: Codex notification publisher, launcher side
category: design
tags: [design, codex, notifications, session-script]
status: ACTIVE
template_version: "design-1.0.0"
---

<!-- doc:region name="overview" kind="replaceable" -->

# Codex notification publisher, launcher side

A supervised `ai cx` session can let a separate tool deliver notices into its Codex thread.
That tool, the notification publisher, is not part of this package. The launcher only calls it,
through a small closed command-line contract, when `[codex.publisher] command` is set. With no
command the session launches Codex exactly as before and no phase is ever called.

Scope: supervised (tmux) `ai cx` sessions on Linux and macOS. Bare launches build their own
command and never call the publisher. Windows is skipped because the publisher's transport is a
Unix socket. Any further narrowing (which hosts the publisher accepts) is the publisher's
decision, reported back as a refusal.

## Where it hooks in

The code is `src/ai_cli/codex_publisher.py`, called from two places in a supervised launch:

- The launch trampoline, `python -m ai_cli.codex_session launch`, which reserves the slot
  record and then execs Codex, calls `attach` just before that exec. `attach` runs begin,
  starts the app-server as the trampoline's own child, runs running, and returns the TUI's
  attach arguments, which replace `--no-daemon` in the exec'd command.
- The session script's `_run_codex` starts `ai internal codex-publisher monitor` in the
  background just before the launch, as the script's own child. The trampoline hands it the
  record and engine through a per-launch file. After the launch returns, the script sends the
  monitor SIGTERM and waits for it.

The session script passes the trampoline `AI_CLI_CODEX_PUBLISHER=<wrapper pid>:<launch id>`.
The trampoline removes it from its environment before anything else runs, so Codex never sees
it.

These lines (the monitor start, the export, the unset and the TERM and wait) go into a Codex
session script only when `[codex.publisher] command` is set when the script is built, read
through the same settings loader the monitor uses. With no command the generated script is
byte-identical to a launcher without the publisher: no monitor starts, nothing is exported,
and the trampoline never imports the publisher module. Other engines' scripts and Windows
never carry them.

A script can outlive a config change, since the supervisor restarts the agent from the script
it already runs:

- Built with a command that is later removed: the monitor and `attach` read the config again
  at call time, find no command, and return at once. Nothing is called and the TUI launches
  as before; only the short-lived monitor process remains.
- Built without a command that is later added: the publisher is not used until the script is
  next generated (a new `ai cx` launch, or a restart path that regenerates the script from the
  session's metadata).
- An invalid value when the script is built prints one message naming the key and leaves the
  lines out.

The engine is the trampoline's child for a reason. Codex runs the slot's `SessionStart` hook
inside the app-server, and the hook confirms the slot only when it carries the launch's record
and token and descends from the launch's writer process (`docs/designs/codex-session-naming.md`).
An app-server started by the session script would have neither, so every attached launch
would leave its slot unconfirmed. The monitor is the script's child for the opposite reason:
once the TUI exits the trampoline's pid is gone, and a finish must still come from a
descendant of the wrapper.

## The contract

Each phase runs `<command> <phase>` as a descendant of the session script: begin, running and
reconcile under the launch trampoline, enroll, refresh and finish under the monitor. The child gets one UTF-8
JSON object on stdin, at most 16384 bytes encoded; a larger request is never sent. It starts
in its own process group. When `timeout_ms` passes, the launcher kills that whole group and
reaps the child. The child prints one JSON object on stdout with exactly these keys:
`schemaVersion`, `phase`, `status`, `reason`, `possiblyPersisted`, `recordId`, `socketPath`.
Diagnostics on stderr go to the launch log, not the terminal.

The publisher may run its own internal worker in a separate process group, so the
launcher's group kill does not reach it directly. Containing that worker is the publisher's
job: the worker must exit when its CLI dies (for example by watching a pipe whose write end
the CLI holds), and the launcher never kills or deletes anything beyond the phase child's own
group. An acceptance case stays open until it passes against a real publisher: kill the
phase child's group mid-phase, then check that the worker's group is gone within 2 seconds and
that the launcher touched no socket or record file. The unit tests use a fake publisher with
no internal worker, so they do not cover this case.

| Exit | Meaning | Launcher action |
| --- | --- | --- |
| 0 | accepted (`status` must be `accepted`) | continue |
| 2 | invalid request | close begin for the generation or retry during refresh |
| 3 | definite refusal (`status` is `unavailable`) | after begin, finish the publisher record |
| 3 | retryable no-write result (`status` is `pending`) | retry begin, enroll or refresh on its phase schedule |
| 4 | partial write may have persisted | handle the phase as uncertain |

The launcher accepts `thread-not-loaded` on enroll and refresh, and `registry-busy` on begin and
refresh. `registry-busy` means contention prevented the publisher from completing registry work
within its time limit. A `pending` reply requires exit 3 and one of those reasons for the
current phase. On begin it also requires `possiblyPersisted` set to `false` and null `recordId`
and `socketPath`. Other `pending` replies leave the outcome uncertain.

A timeout, an exit code outside these, or stdout that does not parse against the seven keys
(an unknown, missing or duplicate key, two values, a non-integer `schemaVersion`, a `phase`
other than the one asked) leaves the outcome uncertain locally. Exit 4 is reserved for
a publisher reporting a partial write.

Requests, all with `schemaVersion` 1:

| Phase | Fields |
| --- | --- |
| begin | `sessionName`, `launcherRunGeneration`, `wrapperPid`, `worktreeRoot`, `cwd`, `repoRoot`, `tmuxSession`, `paneId` |
| running, enroll, refresh | `recordId`, `enginePid` |
| finish | `recordId` |
| reconcile | `launcherRunGeneration`, `wrapperPid` |

`launcherRunGeneration` is the supervisor's run generation (`AI_CLI_RUN_GENERATION`).
`wrapperPid` is the pid of the session script's child body, the shell that runs the launch;
every phase child and the engine descend from it. `tmuxSession` and `paneId` are empty outside
tmux. `worktreeRoot` is the checkout's top level and `repoRoot` the main checkout (the parent
of git's common directory); outside git both are the working directory.

## The sequence

1. **begin.** On acceptance the response carries `recordId` and `socketPath`.
2. **Engine.** The trampoline starts `codex -c <hook declaration> app-server --listen
   unix://<socketPath>` as its own child, with the slot's launch record and token in its
   environment. It sets `AI_CLI_CODEX_ATTACHED` only for that app-server and waits up to
   `timeout_ms` for the socket to accept a connection.
3. **running** proves the engine (`enginePid` is the app-server's pid). It does not need a
   thread: a fresh app-server has none until the TUI starts one.
4. **TUI.** The trampoline execs Codex as before (fresh or `resume <thread>`), with
   `<remote_flag> unix://<socketPath>` in place of `--no-daemon`.
5. **enroll.** The background monitor, once the trampoline's handoff names the record, ticks every `min(30, refresh_seconds)` seconds, where 30 s
   is the session heartbeat's interval. It calls enroll on each tick until enroll is accepted.
   An exit-3 answer with status `pending` and reason `thread-not-loaded` means the TUI has not
   loaded its thread yet, so the monitor keeps ticking. When `enroll_window_seconds` passes
   first, the monitor calls finish and prints the notice. After enroll is accepted, the monitor
   asks the private app-server for `thread/loaded/list`. It requires exactly one loaded thread
   and no next page. It records that ID under `in_flight.attached_thread_id` in the slot, using
   the slot lock and atomic write. An empty, ambiguous or unreadable list leaves the slot
   unchanged and finishes publisher enrollment with a notice.
6. **refresh** every `refresh_seconds` once enrolled. The publisher uses exit 3 with
   `unavailable` to report definite loss of the pinned identity. A validated refusal stops
   refreshing immediately, calls finish and reports the reason. For other outcomes, including
   `pending`, timeouts, exit 4, unreadable replies and errors starting the publisher, the
   monitor retries after 1, 2 and then 4 seconds, with further retries every 4 seconds while
   the launch is live. An accepted refresh resumes the normal interval and resets the next
   retry delay to one second. Only an accepted refresh renews the publisher's delivery lease.
   The monitor checks for shutdown every 0.2 seconds during backoff and in-flight refreshes.
   If the session is ending during a refresh, the monitor kills the phase's process group.
7. **finish** when the TUI exits: the script sends the monitor SIGTERM, and the monitor calls
   finish and then stops the engine (SIGTERM, then SIGKILL after 5 seconds, only while the
   pid still has the engine's start time). If the session script dies, the monitor sees
   it gone, stops the engine and prints the notice. It does not call finish: no caller is left
   that descends from the wrapper the record names, so the publisher's own stale-record cleanup
   removes the record.

Failure paths. Every one of them leaves the user's session running.

- begin `unavailable` with exit 3, `possiblyPersisted` false and no `recordId`: Codex launches
  as before with no app-server and one notice. The next agent restart under the same supervisor
  may try begin again.
- begin `unavailable` with exit 3 and `possiblyPersisted` true or a `recordId`: handled like
  exit 4 below, since a record may exist.
- begin `pending`: Codex starts without an app-server, and the generation stays open for
  the next restart. Pending uses the same backoff as an uncertain outcome. Reconciliation
  applies when the outcome is uncertain and a reservation may exist.
- begin exit 2, or a request over the stdin bound: the same, and no later begin for the
  generation.
- begin exit 4, a timeout, or an unreadable answer (including a `recordId` that is not a
  canonical UUID, or a `socketPath` that is not absolute): `reconcile` runs once for that
  attempt and Codex launches without an app-server. Only a new launch trampoline can retry
  begin because it must attach before it execs Codex. After each uncertain attempt, the next
  begin is eligible after a delay of 1, 2 or 4 seconds, capped at 4 seconds on further failures.
  A restart that arrives sooner launches without attachment. The same delays apply if the
  publisher could not be started. In that case there is no phase to reconcile.
- running refused, or the app-server not answering: finish, stop the engine, launch as before.

The attached app-server's `SessionStart` hook confirms only the thread recorded for that
launch. A hook that arrives before enrollment or carries a different thread ID leaves the
slot unchanged. Enrollment records the ID once per launch, and existing version-2 slot
records can omit the field. Launches using `--no-daemon` retain their existing `SessionStart`
handling for `/new` and `/resume`.

The singleton lookup relies on the TUI loading its thread before any other client loads one.
An attached TUI can start a turn before the monitor enrolls. If its hook arrives too early,
recording the thread ID later leaves a fresh slot unconfirmed until a matching hook arrives.

The "Codex notifications are unavailable for this session" notice is printed at most once per
run generation, across the agent restarts one supervisor makes. The launcher never deletes a
socket; socket cleanup is the publisher's, and only for its own generation. A refusal on
stdout never revokes delivery by itself. Revocation is the publisher's job, and the launcher
only stops calling refresh and calls finish.

An attached TUI runs its tools under the session's app-server, not under the TUI process the
launcher attests. Its agent identity is therefore recorded as `shared-daemon`, the same as
a Codex without `--no-daemon`. So `ai exit-session` from inside such a session needs the
session name passed.

Per-generation state (the live record, begin's retry deadline and failure count, whether begin
is closed, and whether the notice was shown)
lives in `$XDG_STATE_HOME/ai-cli-utils/codex-publisher/`, one small file per generation. The
trampoline's handoff to the monitor is `launch-<launch id>.json` in the same directory, which
the monitor removes once read. Files there older than seven days are pruned when a new begin
runs.

## Configuration

`[codex.publisher]` in `config.toml`, read on every call. The config template names the
table with no values; the keys are documented here:

| Key | Default | Meaning |
| --- | --- | --- |
| `command` | `[]` (off) | the publisher's argv |
| `timeout_ms` | 15000 | outer bound on each phase, 1 to 600000; keep it above the publisher's own bound |
| `refresh_seconds` | 60 | refresh cadence once enrolled, 1 to 86400 |
| `enroll_window_seconds` | 600 | how long to keep asking to enroll, 1 to 86400 |
| `remote_flag` | `--remote` | the Codex TUI option that attaches it to the app-server |

Each number must be a whole number in range. Any invalid value turns the publisher off for
that launch, with one message naming the key, and the session still starts.

`codex app-server --listen unix://PATH` was measured on Codex CLI 0.169.0. On 0.172.0,
`codex --remote` attached a TUI whose thread appeared in `thread/loaded/list` before its
first turn. The app-server ran the configured `SessionStart` hook on that turn.

<!-- /doc:region name="overview" -->
