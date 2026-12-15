---
title: ai-cli-utils — Architecture
category: design
tags: [architecture, cli, quota, sync, nats, circus]
status: active
source: claude-sonnet-4-6 2026-04-18
template_version: "design-1.0.0"
---
<!-- doc:region name="overview" kind="replaceable" -->

# ai-cli-utils — Architecture

<!-- COMP-128: the ToC sits ABOVE the Executive Summary (it is self-referential otherwise).
  D5 (c): list EVERY `## ` and EVERY `### ` heading in the real doc, with GitHub-style
  anchors (lowercase, spaces→hyphens, punctuation stripped) so they navigate in-window
  (incl. VS Code Remote-SSH). `companion toc check` validates this once COMP-127 lands. If
  all-`###` proves too noisy, fall back to D5 (a) "meaningful `###`" — a deterministic
  OR-rule: include a `###` when it (1) has child `####`, (2) its section body ≥ ~8-10
  lines, (3) its parent `##` is allowlisted (Design Decisions / Open Questions /
  appendices), or (4) matches a pattern (`### D-N`); `<!-- toc:skip -->` /
  `<!-- toc:include -->` on a heading override the heuristic. -->

## Table of Contents

- [Overview](#overview)
- [Module Map](#module-map)
- [Command Groups](#command-groups)
- [Session Listing and Publication](#session-listing-and-publication)
- [Key Data Types](#key-data-types)
- [External Integrations](#external-integrations)
- [Key Design Decisions](#key-design-decisions)
- [Dependencies](#dependencies)

---

## Overview

`ai-cli-utils` is a session manager and automation toolkit for Claude Code, Antigravity CLI (`agy`), Pi, and Codex. It wraps those tools in tmux sessions with numbered sessions, git worktree isolation, mosh/SSH remote access, cross-machine memory sync, and session lifecycle management.

The tool installs as a single `ai` command. There is no server component — all state is local SQLite, local files, an optional local clone of the Dolt session-name registry (reached through the `dolt` program, never `dolt sql-server`), and optionally NATS for cross-machine events.

---

## Module Map

| File | Description |
|------|-------------|
| `_entry.py` | Lightweight CLI entry point (`python -m ai_cli._entry`) that short-circuits latency-sensitive statusline and title hooks (`quota render-statusline`, `sessions render-title`) straight to `agy_quota.py` without importing `main.py` |
| `main.py` | Primary Click CLI entrypoint (`ai` command; ~3,300 lines): command dispatch and the click declarations of every command; hands `ai c`/`ai g`/`ai p`/`ai cx` to `session_cli/`, `ai internal` to `internal_dispatch.py`, `ai update`/`ai deploy` to `self_update.py`, session launch to the `session_launch` package and the `ai migrate-session`/`ai adopt-session` work to `session_migrate_cli.py`, and delegates subsystem logic to the dedicated modules below |
| `output.py` | The one terminal-output interface: `emit(tag, op, message)` requires a `Tag` enum member and an operation from the configured vocabulary, and prefixes every line `[<tag>] <op>: `; `warning`/`error`, tagged prompts, `run_relayed` for child-process output, and `raw(Untagged.<reason>, ...)` for the named machine-readable exceptions. structlog builds one `Record` per line and Rich renders each element; owns TTY / `NO_COLOR` styling and the structured relay of a child `ai`'s records. Each record also goes to the per-launch log file (plain, datetime first, at or above `[output.sinks.file] min_level`) and, at or above `[output.sinks.telemetry] min_level`, to a telemetry buffer stored in one batch by `flush_sinks()` before a handoff or exit ([launcher-output-standard.md](launcher-output-standard.md) T-7). `store()` sends a record to those two sinks only, for the session script's lines, whose `ai internal emit` reply the script prints itself |
| `output_settings.py` | The `[output]` table of `config.toml`: schema, load-time validation and call-time reading for every log-line element (enabled, order, delimiters, styles, patterns, operation vocabulary, datetime format and zone), layered over `data/output.toml`. An invalid table is set aside whole and each error names the file and dotted key; the file is re-read whenever it changes. Without a user table it never imports pydantic ([launcher-output-standard.md](launcher-output-standard.md) T-3) |
| `output_validation.py` | The pydantic schema and checks for a user's `[output]` table, imported only when one exists ([launcher-output-standard.md](launcher-output-standard.md) T-3) |
| `live_display.py` | Placeholder owner of Rich live displays (`Live`, `Progress`, `Status`); the only module the enforcement test lets import them. Its contract arrives with the first live display |
| `launch_reporter.py` | The launch phase grammar (`[launch] Phase: outcome`, heartbeats, elapsed, `Ready:` handoff), written through `output` under `Tag.LAUNCH` |
| `config.py` | XDG path helpers, `load_config`, session map read/write, project registry (loaded from `myproject.toml`) |
| `direnv_setup.py` | Portable checks and approval helpers for project `.envrc` files |
| `doctor_advisories.py` | The advisory rows `ai doctor` prints after its tool checks: the sshd warning and project alias conflicts |
| `git_repair.py` | Detects and repairs missing tracked symlinks, phantom deletions, and bare-worktree configuration |
| `session.py` | Session naming (`c-myproject-1` etc.), worktree creation/cleanup, legacy Gemini UUID/checkpoint lookup |
| `agy_session.py` | Antigravity subscription guard, slot confirmation, and conversation resume |
| `name_registry.py` | The human session-name registry: the allocation, release, migration and status operations, each one change built against the current tip and published by the backend, plus discovery of which backend this host uses ([session-name-registry-dolt.md](session-name-registry-dolt.md)) |
| `name_schema.py` | The registry's six tables written once and rendered as Dolt and SQLite DDL; compiles a change into guarded statements, one per record, and checks the read-back |
| `name_dolt.py` | The fleet registry as a Dolt database on its own ref of the fleet repository, run through the `dolt` CLI under the claim protocol |
| `name_sqlite.py` | The registry of an install with no fleet: a local SQLite file with the same schema, seeded with the shipped names |
| `name_cutover.py` | The fleet cutover from the git-tree registry to Dolt: the freeze, cache-only spare quarantine and its reconciliation, the writes gate, the cutover check and the rollback |
| `name_import.py` | The one-shot import from the git-tree registry and the verdict seed checked against the owner-approved oracle |
| `iterm2.py` | iTerm2 color-slot leases, profile emit escape sequences, tmux `allow-passthrough` config |
| `transport.py` | VPN-aware mosh/SSH loop for `ai c -R`; auto-starts Tailscale on Mac when host unreachable |
| `tunnel.py` | autossh SSH tunnels (`ai tunnel`) and CDP/Chrome debug server (`ai cdp`) |
| `process_manager.py` | Circus daemon bootstrap and the stale-session reaper's lifecycle |
| `process_probe.py` | Per-OS process inspection and termination behind one interface (`ProcessProbe`, resolved by `probe_for`): presence, state, start-time identity, and a bounded termination escalation. `ProcfsProbe` reads Linux `/proc`; `PsutilProbe` covers macOS and Windows. Backs the session-registry liveness check and abandoned-session reclamation, which were Linux-only before it |
| `session_script.py` | `get_engine_script` — bash template that wraps each session's engine loop. Its watcher checks reload/restart markers for `ai g`; its Ctrl+Z watchdog (`SUSPEND_WATCHDOG_SNIPPET`) continues a stopped pane foreground group, since the pane has no job-control shell to run `fg` |
| `quota.py` | Claude quota statusline and publisher; the statusline renders Claude Code's native `rate_limits` values and never starts a process; `ai quota publish` sends the native seven-day reading from the statusline's state file to `quota.snapshot`, `hw.events.usage.claude.snapshot` and NATS KV; nothing scrapes `/usage` |
| `quota_db.py` | SQLite persistence for quota tracking (`~/.local/state/ai-cli/quota.db`); stores usage records, snapshots, weekly reset anchors, and `notification_log` (full delivery history with per-channel success/failure) |
| `cc_usage.py` | CC JSONL scanner for per-call token data; cursor-tracked incremental push to core-cli REST API; defines `CCTokenEvent`, `PushResult` |
| `messaging.py` | Async NATS client wrapper with JetStream; SSH tunnel auto-open on Mac when port 4222 is unreachable; defines `NATSClient`, stream configs, heartbeat/event helpers |
| `sync.py` | Bidirectional CC session data sync (conversation JSONL + memory files) via bare git staging repo over SSH; defines `SyncConfig` |
| `telemetry.py` | Event recording pipeline: caller → NATS JetStream → background writer → SQLite (`~/.ai-cli/telemetry.db`). Launch log records skip the bus: `store_log_records` writes the batch `output.py` buffered straight to the store, taking the write lock first with a 30 ms timeout, its only wait ([launcher-output-standard.md](launcher-output-standard.md) T-7) |
| `memory.py` | inotify/FSEvents-based memory file watcher; debounces MEMORY.md writes; publishes `memory.dream.*` NATS events |
| `notifications.py` | Unified notification delivery: `Notifier` class fires all configured channels in parallel (Discord or Slack webhook, OS native); `NotificationResult` per-channel result tracking; OS fallback fires when all primaries fail, through a configured `[notifications] command` or the native banner; `notify_desktop` is the same OS rung for callers outside `Notifier` (sync conflicts); `NotificationManager` for iTerm2 badge updates via OSC escape sequences |
| `native_banner.py` | The operating system's own desktop banner (osascript, notify-send, Windows toast), used when no notification command is configured |
| `vpn_watch.py` | Circus-managed daemon; polls VPN state; publishes `vpn.state.changed` to NATS |
| `process_hygiene.py` | Orphaned process detection and cleanup for mosh-server, session watchers, autossh, circusd, and nats-server |
| `layout.py` | iTerm2 YAML layout templating; generates Dynamic Profiles; builds windows/panes via iTerm2 Python API |
| `icon_generator.py` | Runtime iTerm2 icon tinting via Pillow; computes complementary HSL tint from tab color |
| `copier_update.py` | Runs `copier update` across all `project-template`-based projects; scans for conflict markers |
| `setup.py` | Detects managed vs. standalone environment; switches `CLAUDE.md` variant accordingly |
| `cc_migrate.py` | Safely moves a Claude Code transcript between project roots |
| `session_adopt.py` | Adopts an externally started Claude Code session into a managed session slot |
| `session_audit.py` | Surveys titled Claude Code sessions and identifies sessions that cannot be resumed by `ai c` |
| `stale_session_reaper.py` | Fail-closed stale tmux session evaluation and explicit reaping |
| `suspended_session.py` | Launcher-side resume of a session Ctrl+Z left stopped: continues a pane foreground group before re-attach, and tells a process suspended in its own terminal (resumed) from an abandoned one left by session exit (reclaimed) |
| `transcript_restore.py` | Runs the configured `[resume_restore] command` before every Claude Code resume, so a transcript a deployment archived (for example `<session-id>.jsonl.zst`) is back in place first; a failure stops the resume ([resume-restore-hook.md](resume-restore-hook.md)) |
| `session_register.py` | Runs the configured `[session_register] command` from the Codex and agy session-start hooks once a launch is confirmed, so a deployment's session registry learns each new session; a failure is one warning line and never refuses the session |
| `trust.py` | Claude Code and Antigravity workspace-trust registration and backfill |
| `workspace.py` | Workspace-wide git pull/rebase operations across repositories and worktrees |
| `_claude_registration.py` | Read-only Claude registration digest computed over caller-supplied identities |
| `adopt_migrate.py` | Plan and adopt an unmanaged conversation into a named session slot |
| `agy_adopt.py` | Adopt an exact Antigravity UUID without modifying its native store |
| `agy_confined_bridge.py` | One-shot confined confirmation bridge for interactive Antigravity sessions |
| `agy_control.py` | Live Antigravity (`agy`) slot attestation bridge; delivery remains on the TUI pane |
| `agy_quota.py` | Antigravity (`agy`) quota ingestion, freshness tracking, NATS sync, and statusline rendering |
| `atomic_file.py` | Cross-platform atomic replacement for state files another process may read |
| `background_attach.py` | Select the live background Claude Code session an `ai c` relaunch should attach to |
| `bounded_run.py` | Run a command under a timeout that terminates the full process tree it started |
| `branch_rename.py` | Rename a local branch after creating a durable backup anchor at its tip |
| `canonical_worktrees.py` | Durable registry for canonical AI session worktrees |
| `cc_adopt.py` | Adopt a stopped, unmanaged Claude Code conversation into a named slot |
| `cli_help.py` | Shared command help text for `ai -h` and generated CLI reference docs |
| `client_checkout.py` | Bring an editable client checkout up to its upstream target before a remote launch |
| `codex_adopt.py` | Adopt a stopped thread from Codex's local session store |
| `codex_control.py` | Live Codex slot attestation bridge; delivery remains on the TUI pane |
| `codex_display.py` | Pass the verified local graphical session display environment to a Codex child |
| `codex_publisher.py` | Launcher side of the Codex notification publisher |
| `codex_session.py` | Codex session identity: confirmed thread per slot and session name management |
| `compact_transport.py` | Resolve the transport used to submit an auto-compact prompt into a session |
| `configured_command.py` | Cross-platform launcher for user-configured commands |
| `control_bridge.py` | Shared readiness wait and diagnostics for POSIX slot control bridges |
| `copier_mirror_lock.py` | Serialize Copier subprocesses sharing a git mirror cache |
| `copier_pr.py` | Publish an isolated template update as a pull request |
| `pr_sweep.py` | Open organization PRs past an age, routed to each repository's owning session |
| `copier_recovery.py` | Verified local backup snapshots and recovery issue filing for failed template updates |
| `direnv_exec.py` | Run an agent under a project's direnv environment across operating systems |
| `event_bus.py` | Event-bus abstraction providing one interface for publishers and subscribers across backends |
| `extensions.py` | Launch extensions: `config.toml` commands executed once before a session starts |
| `firstmate.py` | Chief/firstmate session launch support (`ai c -F`) |
| `fleet_registry.py` | Read-only lookup of machine display names from the machine registry |
| `foreground.py` | Run an interactive program in the terminal foreground and forward signals |
| `git_transport.py` | Classify failed git or Dolt remote output as credential refusal, lost connection, or other |
| `health_pacing.py` | Host-wide pacing for acting health recycles |
| `host_env.py` | Resolve the current launch host from a login shell and the tmux server |
| `internal_actions.py` | Single registry of `ai internal` subcommands read by dispatcher and help screens |
| `internal_dispatch.py` | The `ai internal` fast path: parses and runs each machine-to-machine action outside Click, so session scripts and hooks start in milliseconds; `main.py` imports it only for `ai internal` |
| `iterm2_restore.py` | Re-attach registered sessions after an iTerm2 restart (macOS) |
| `launch_imports.py` | Platform import capability map and actionable import-failure diagnostics |
| `launch_lock.py` | One launch of a session at a time: an OS file lock held from the worktree sync to the tmux handoff, bounded by `[session] launch_lock_timeout_seconds` |
| `launch_logging.py` | Persistent, bounded log files for session-launch and remote-attach diagnostics |
| `launch_log_commands.py` | `ai show-launch-logs`: list and print a session's launch logs, found by the name the launch was given, the session name or its tmux session |
| `migrate_session_help.py` | The help text of `ai migrate-session`, kept out of `main.py` so it stays inside its size ceiling |
| `launch_permissions.py` | Permission mode and Antigravity option resolution for session launches |
| `live_sessions.py` | Read-only census of launcher-managed Codex sessions |
| `migrate_names.py` | Human-name migration (`ai migrate-session OLD --to-name`) and host sweeps |
| `name_commands.py` | `ai` CLI commands that manage session names |
| `name_list.py` | Available-name list download, digest verification, filtering, and generation records |
| `name_prompt.py` | Interactive manual session-name selection (`-N`/`--name`) |
| `name_reconcile_trigger.py` | Rate-limited background trigger for `ai reconcile-names` |
| `native_deps.py` | Shared detection and installer machinery for native dependencies outside pip/uv |
| `pi_adopt.py` | Transfer a saved Pi conversation into the store read by `pi --continue` |
| `pi_session.py` | Pi CLI launch-flag probing and validation |
| `planned_reset.py` | Planned weekly quota reset schedules and banked-credit budget normalization |
| `plugin_refresh.py` | Best-effort Claude Code plugin refresh before interactive agent start |
| `pty_host.py` | Run a bare session's agent on a launcher-owned PTY for prompt submission |
| `remote_machines.py` | Remote machine discovery, alias resolution, grouped views, and interactive picking |
| `retry.py` | Shared bounded retry policy with growing per-attempt timeouts and jittered backoff |
| `self_update.py` | `ai update`, `ai deploy` and the session-launch auto-update: pull, reinstall into the running environment, refresh live session templates; the launch reinstalls only when the packaged source fingerprint changes, backs off after a failure and serializes launchers on an OS lock |
| `session_adopt_renames.py` | Name-keyed migration steps shared with retitling `ai adopt-session` |
| `session_bare_owner.py` | Observe a directly exec'd bare agent without changing its terminal process |
| `session_boot_unit.py` | Install a terminal-independent, one-shot boot relaunch service |
| `session_cli/` | The engine commands `ai c`, `ai g`, `ai p` and `ai cx`: their shared options, the dispatch to an ordinary or a firstmate (chief) launch, the launch-time install check and re-exec, the optional Dolt server and wake sidecar ensures, and `ai attach`. One-way imports: its `command` module uses `chief`, `install` and `services`, and `chief` uses `attach`; none imports `main.py` |
| `session_clients.py` | Unified contract (find, probe, rename, roll back) across AI client session stores |
| `session_commands.py` | Session lifecycle, relaunch, and publication commands |
| `session_delete.py` | Delete every artifact of one session and free its name (`ai delete-session`) |
| `session_enrol.py` | Validate live launch evidence before enrolling relaunch recipes and refreshing scripts |
| `session_exit.py` | Durable, generation-fenced teardown for owning-host sessions |
| `session_health.py` | Read-only health samples for supervised sessions and trigger streak evaluation |
| `host_fence.py` | Boot-scoped fence that holds automatic launches during a batch exit, and the pending-launch reservations |
| `session_launch/` | The session launch behind the engine commands (`_do_session_launch` and its steps): terminal handoffs, Claude Code resume, engine command and scripts, remote allocation, agy single runs, legacy-name migration and session identity; its `launch` module uses the rest and none uses it |
| `session_launch_state.py` | Owning-host launch registration and lifecycle handoff adapters |
| `session_lifecycle.py` | Bound lifecycle CLI subprocesses and retain final-exit veto state |
| `session_lifecycle_script.py` | Shell helpers shared by the persistent supervisor and replaceable child body |
| `session_list_filter.py` | Filter flags and the SQL-style `--sql-filter` expression parser for `ai sessions list` |
| `session_list_view.py` | Row selection, ordering, grouping, and defaults for `ai sessions list` |
| `session_locate.py` | Locate a session by name: owning host, liveness, and reachability |
| `session_migrate.py` | Migrate a registered `ai` session to a new name (`ai migrate-session OLD NEW`) |
| `session_migrate_cli.py` | The helpers behind the `ai migrate-session` and `ai adopt-session` commands: name migration of one session or all, finishing recorded migrations, the installed-build check, migration status and the adoption and migration printouts |
| `session_migrate_agents.py` | Carry a migrated session's agent worktrees and branches across repositories |
| `session_migrate_hooks.py` | External rekey hooks for `ai migrate-session` |
| `session_migrate_issues.py` | Persist issue intent before assignee rekeying and verify comments on retry |
| `session_migrate_links.py` | Inspect and rewrite symlinks inside migrated worktrees referencing the old name |
| `session_migrate_progress.py` | Progress output for slow steps during session migration |
| `session_migrate_references.py` | Rewrite or report remaining references to an old session name after migration |
| `session_migrate_resume.py` | Recover a moved session home from live artifacts rather than completion stamps |
| `session_migrate_status.py` | Determine whether a recorded migration is complete via read-only re-planning |
| `session_migrate_tasks.py` | Preserve task-ID mappings across interrupted copies without trusting stamps |
| `session_model.py` | Default model policy reader and per-client launch flag builders |
| `session_naming.py` | Session name formatting and validation for numbered and human-named slots |
| `session_publish_timer.py` | Install the durable session-publication timer independently of boot relaunch |
| `session_reconcile.py` | Settle vanished local runs without destroying evidence from an earlier boot |
| `session_registry.py` | Machine-local registry of live `ai` sessions and associated terminal panes |
| `session_restart.py` | Restart an idle, supervised Claude Code process without replacing its pane |
| `session_restart_policy.py` | Resolve restart settings and record decisions without dispatching recovery |
| `session_prune.py` | Classify local session registry rows from tmux, checkout, transcript, heartbeat and identity evidence; preview or archive probe/test and gone rows (`ai sessions prune`) |
| `session_retire.py` | Retire a defunct `ai` session's worktree (`ai retire-session`) |
| `session_run_state.py` | Durable supervisor run state independent of terminal tracking and hook evidence |
| `session_state_publish.py` | Publish durable registry snapshots with Git plumbing and no checkout changes |
| `session_title.py` | Compute new session titles when human names are enabled |
| `slot_writer_recovery.py` | Shared slot-writer verification, tmux pane ownership probe, and orphan recovery |
| `tmux_binary.py` | Single configured multiplexer executable used by every launcher tmux call |
| `tmux_ownership.py` | Generation-fenced ownership checks for destructive tmux operations |
| `tmux_setup.py` | Cross-platform tmux bootstrap: detect, version probe, install, or bare fallback |
| `transcript_repath.py` | Bulk repath Claude Code transcripts between filesystem roots |
| `venv_relocate.py` | Rewrite a moved virtual environment so scripts reference its new location |
| `vscode.py` | Validated VS Code Remote-SSH file opening |
| `vscode_interpreter_state.py` | Rewrite or report VS Code per-folder Python interpreter selections on worktree move or retire |
| `windows_ownership.py` | Prevent elevated Windows processes from leaving files unreadable to normal shells |
| `worktree_move.py` | Move a linked git worktree, including ones with initialized submodules |
| `zsh_setup.py` | Cross-platform zsh detection and provisioning for session scripts |
| `data/statusline-command.sh` | Shell script deployed by `ai update`; called by the iTerm2 statusline |

---

## Command Groups

### Session Management
- `ai c [N] [-p PROJECT] [-R]` — launch or resume Claude Code tmux session with git worktree isolation
- `ai g [N] [-p PROJECT]` — launch or resume an Antigravity CLI (`agy`) tmux session
- `ai p [N] [-p PROJECT]` — launch or resume a Pi tmux session
- `ai cx [N] [-p PROJECT]` — launch or resume a Codex tmux session
- `ai ls [-a]` — fzf-powered session picker sorted by activity
- `ai attach SESSION` — attach to named tmux session
- `ai reconnect [N ...]` — print reconnect commands for matching remote sessions
- `ai migrate-transcript DEST` — move a Claude Code transcript to another project root
- `ai adopt-session [NAME]` — adopt a session that was started outside `ai c`
- `ai audit-sessions` — survey titled sessions and identify sessions that cannot be resumed
- `ai list-capabilities` — print the optional behaviours enabled here, one token per line (`transcript-restore`)

### Quota Tracking
- `ai quota publish` — publish the statusline's current native seven-day reading; exits 0 and publishes nothing when the reading is missing or stale
- `ai quota status` — read current quota from SQLite (with KV sync if stale)

### Notifications
- `ai notifications list` — audit configured channels (name, enabled, credentials present/absent)
- `ai notifications log [-n N] [-s SINCE] [-f FROM] [-t TO] [--source TEXT] [--failed]` — query notification delivery history

### CC Token Tracking
- `ai cc-usage push` — scan CC JSONL files, push new token events to core-cli REST API
- `ai cc-usage status` — show cursor state and last-push summary

### Sync
- `ai sync push/pull/conflicts/watch [-m/-f]` — sync CC session data between machines via bare git repo
- `ai ws pull` — pull/rebase the repositories and worktrees in a workspace file

### Daemons / Process Management
- `ai ps [clean]` — inspect and clean up stale ai-cli processes and PID files
- `ai watch-vpn` — Circus-managed VPN state daemon
- `ai memory watch` — start memory file watcher
- `ai telemetry writer` — start NATS-to-SQLite telemetry writer

### Infrastructure / iTerm2
- `ai layout NAME|list|validate|profiles` — YAML-driven window/tab/pane definitions
- `ai color COLOR` — set session tab color and icon tint
- `ai tunnel start|stop|status` — persistent SSH tunnels via autossh
- `ai cdp start|stop|status` — Chrome DevTools Protocol debug server

### Maintenance / Setup
- `ai update` / `ai deploy` — reinstall package in all configured venvs + deploy statusline script
- `ai upgrade` — upgrade a PyPI install with `uv tool upgrade` (a local clone uses `ai update`)
- `ai setup` — check direnv, tmux and zsh wherever it runs; in a clone of this repository, also pick the CLAUDE.md variant for the current environment
- `ai doctor [-d]` — check required native binaries and install supported missing tools
- `ai register PROJECT [-p PREFIX] [-t TYPE]` — register a repository root and task prefix
- `ai copier-update [--project NAME]` — propagate project-template changes to all downstream projects
- `ai ssh [ALIAS]` — open an SSH shell to a configured remote machine
- `ai backfill-trust [-r ROOT]` — register Claude Code workspace trust for repositories under a root
- `ai internal publish SUBJECT PAYLOAD` — raw NATS publish (used by hooks)

---

## Session Listing and Publication

`ai sessions list` shows this host's live registry. A published snapshot is a
timestamped TOML copy of a host's session records. `ai sessions publish` writes
`sessions/<host-id>.toml` to the publication ref named for that host. The reader
fetches snapshot refs over Git and reports each displayed snapshot's age by
printing its publication timestamp. If a fetch fails, the reader reports the
failure and uses any previously fetched snapshots.

The machine profile lives in `[machine]` in the machine-local `config.toml`.
Provisioners that render `[profiles.<profile>.machine]` from a fleet config
can put the same keys there. The listing reads the machine-local values on
every invocation. `profile_class = "personal"`
permits `group` by default. Work, client, and unclassified profiles are limited
to `host`. A personal profile can set `sessions_list_scope = "host"` to restrict
listing or explicitly set `"fleet"` to permit a fleet listing. The CLI flag takes
precedence over `[sessions_list] scope`, and the machine profile bounds both.

For a symmetric view, set `[machine] session_group_members` to the same list
of host IDs on every group member. The current host is always included, even
when it has no outbound remote configured. Where no membership list is set,
the reader uses `[sessions_list] group_host` or the configured default remote
machine. An entry that names a configured SSH alias resolves through that
machine's `host_id`. A `host_id` must match the publication ID, including any
`[session_relaunch.publish] host` override.

### Session Listing Acceptance Criteria

- When a personal group member runs the list, the command shall show its live
  rows and the published rows of each available group member, including when
  the caller has no outbound SSH target.
- When an SSH alias differs from the publication ID, the command shall use the
  configured host ID to find the snapshot.
- If a group member cannot be resolved or read, then the command shall name
  the problem and the corrective action, show available rows, and exit zero.
- While the effective scope is `host`, the command shall show only records from
  the local registry and skip fetching snapshots, even when a flag requests a
  wider scope on a work or client profile.
- The command shall preserve table ordering, active-state filtering, snapshot
  timestamps, cached reads on fetch failure, and local-only JSON. Existing
  wider listings require a personal profile. Fleet access requires explicit
  profile permission so an unclassified host defaults to the local registry.

## Key Data Types

| Type | Module | Key Fields |
|------|--------|------------|
| `QuotaSnapshot` | `quota.py` | `weekly_all_models_pct`, `session_pct`, `weekly_sonnet_pct`, `extra_pct`, `reset_at` |
| `CCTokenEvent` | `cc_usage.py` | `id`, `session_id`, `project_path`, `machine`, `model`, `input_tokens`, `cache_creation_tokens`, `cache_read_tokens`, `output_tokens`, `occurred_at` |
| `PushResult` | `cc_usage.py` | Push outcome summary (event count, errors) |
| `SyncConfig` | `sync.py` | `staging_dir`, `remote_url`, `local_prefix`, `remote_host`, `source_machine` |

---

## External Integrations

### NATS JetStream

| Subject | Publisher | Description |
|---------|-----------|-------------|
| `fleet.worker.{session_id}.heartbeat` | `messaging.py` | Per-session heartbeat |
| `quota.threshold.{50\|75\|90}` | `quota.py` | Claude quota threshold alerts |
| `quota.snapshot` | `quota.py` | Legacy cross-machine quota sync |
| `hw.events.usage.claude.snapshot` | `quota.py` | Claude quota snapshot (core-cli ingest) |
| `memory.dream.started/completed` | `memory.py` | Memory consolidation lifecycle |

**NATS KV bucket `core_state`:**
- `quota.claude.current` — latest `QuotaSnapshot` JSON; written by `quota.py`, read by statusline and `ai quota status`

### REST API (optional)
- `POST /api/v1/usage/cc/ingest` — CC token events from `cc_usage.py`
- `GET /api/v1/usage/claude/current` — read Claude quota tier (used by companion)

### SQLite Databases
- `~/.local/state/ai-cli/quota.db` — quota snapshots, usage records, weekly state
- `~/.ai-cli/telemetry.db` — telemetry events with subject/machine/session index

### External Processes / Services
- **tmux** (via `libtmux`) — session creation and attachment
- **Circus** — process supervisor for the VPN-watch and stale-session reaper daemons
- **SSH/mosh** — remote session launch; SSH tunnels for NATS access on Mac
- **Antigravity CLI** (`agy` binary) — launches Antigravity tmux sessions through `ai g`
- **watchdog** — inotify/FSEvents for memory file watching and sync watch
- **fzf** — interactive session picker in `ai ls`
- **copier** — project template propagation in `ai copier-update`

### Files on Disk
- `~/.claude/projects/` — CC session JSONL files (scanned by `cc_usage.py`, synced by `sync.py`)
- `~/.local/state/ai-cli-utils/cc-usage-cursor.json` — per-session JSONL scan cursors

---

## Key Design Decisions

**Removed Gemini API wrapper** — v0.7.0 removed `ai gemini`, `gemini.py`, and `research.py`. `ai g` launches the installed Antigravity CLI (`agy`) in a tmux session.

**Dual-path quota state** — `quota.py` writes each snapshot to both NATS KV (`quota.claude.current`) and local SQLite. The statusline reads KV first with a 300ms thread timeout, falls back to SQLite. This keeps Mac and Hetzner statuslines aligned without every machine reading its own quota.

**Git worktree isolation** — each `ai c N` session runs in `.worktrees/session-N/` on branch `wt-session-N`, **created at, and tracking, the repository's integration branch**. That branch resolves from the `[worktree_upstream]` config table if the repository declares one, otherwise from the branch the repository's own main checkout is on — so a repository on `main` is created at and tracks `origin/main`, unchanged. Created and destroyed by `main.py`.

Base and upstream are resolved together, from one call, so they can never disagree. Three properties are deliberate:

- The base is the *remote-tracking* ref of that branch, never the local tip. `git worktree add -b` defaults its start-point to the main tree's current HEAD, which silently produces a branch that is not review-clean (BUG-004).
- Neither base nor upstream is hardcoded to `main`, and no repository name is special-cased in source. Pointing every worktree at `origin/main` aims routine session work at the branch a pull-request-workflow repository forbids pushing to.
- Where the branch cannot be resolved on `origin`, the worktree gets **no upstream** plus a warning — never a fallback to `origin/main`. A missing upstream makes `git push` stop and ask. A branch that exists nowhere, a detached HEAD, or a missing `origin` remote is a hard failure, never a fallback to HEAD.

Note that `git worktree add -b <branch> <remote-tracking-ref>` attaches an upstream *by itself* via git's default `branch.autoSetupMerge`, so it is a second upstream writer in this path: declining to attach one has to actively clear it.

A probe launch (`ai c -t`) is the one exception to `.worktrees/`: its worktree is made under the per-user state directory, outside the repository, and it is never recorded in the canonical-worktree registry, never given a first name and never relaunched at boot. Design: [probe-sessions.md](probe-sessions.md).

**CC session sync via bare git** — `sync.py` uses a bare git repo as the transport for CC JSONL + memory files between machines. Conflict detection is file-level mtime comparison logged to `~/.claude-sync-conflicts.log`.

**Cursor-based CC token tracking** — `cc_usage.py` tracks last-seen `occurred_at` per session UUID in `cc-usage-cursor.json`. Only entries newer than the cursor are pushed. Idempotent: core-cli ingest deduplicates by `event_id`.

**Every output line is tagged, by construction** — all terminal output goes through `output.py`. A line cannot be emitted without a `Tag` member (refused at runtime with `TypeError`) or without an operation from the vocabulary (`ValueError`), child processes run on the launch path are captured and relayed under their own tag, and `tests/test_output_enforcement.py` AST-scans the package for any other route to the terminal (`print`, `click.echo`, `sys.stdout`/`sys.stderr` writes, prompting `input()`, inherited child output) and for any output call whose operation is not a literal from the shipped vocabulary. Its allowlists are named in the test: `output.py`, the launch-log stderr mirror, and the interactive ssh/mosh/`sudo -v` handoffs. Plan: `docs/plans/tagged-output-enforcement-plan.md`. Next revision (draft: one structured record per line with datetime and operation elements, `[output]` configuration, line discipline, and shared log-file and telemetry sinks): [launcher-output-standard.md](launcher-output-standard.md).

**Click command group dispatch** — command routing uses a `@click.group()` tree. `ai internal` is kept as a pre-Click fast path for bash hook performance (avoids Click startup overhead), in `internal_dispatch.py`. Migrated from `if sys.argv[1] == ...` argparse hybrid in the `main.py` refactor and the Click migration. Click is the only framework, and the `ai` CLI does not move to Typer: [cli-framework.md](cli-framework.md).

**Machine self-awareness via `AI_HOST`** — NATS tunnel auto-open, SSH command routing, and sync source labeling all branch on the `AI_HOST` env var (`mac`, `hetzner`).

**XDG-compliant paths with migration** — config at `$XDG_CONFIG_HOME/ai-cli-utils/`, state at `$XDG_STATE_HOME/ai-cli-utils/`. `_migrate_xdg_dir()` auto-renames old `ai-cli` dirs on first access.

---

## Dependencies

| Package | Role |
|---------|------|
| `nats-py>=2.9.0` | NATS/JetStream messaging |
| `circus>=0.18.0` | Process supervisor for daemon management |
| `libtmux>=0.30.0` | tmux session/window/pane control |
| `watchdog>=4.0.0` | inotify/FSEvents for file watching |
| `pyyaml>=6.0` | Layout YAML parsing |
| `pillow>=10.0` | iTerm2 icon tinting |
| `pydantic` | (optional) Layout file schema validation |

<!-- /doc:region name="overview" -->

<!-- doc:region name="decisions" kind="replaceable" -->

(empty — populated as work progresses)

<!-- /doc:region name="decisions" -->

<!-- doc:region name="feedback_rounds" kind="append_only" -->

(empty — populated as work progresses)

<!-- /doc:region name="feedback_rounds" -->

<!-- doc:region name="approval_log" kind="append_only" -->

(empty — populated as work progresses)

<!-- /doc:region name="approval_log" -->
