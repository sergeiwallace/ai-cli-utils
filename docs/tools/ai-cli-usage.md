---
title: ai CLI guide
category: tools
tags: [ai-cli, cli, tmux, session-management, reference]
status: current
source: internal
---

# ai CLI guide

This guide explains how the main `ai` commands behave and how to configure them. Every command's
usage line, description and options, each in both its short and long form, are in the generated
[CLI reference](../reference/cli.md). Options are listed there, not here.

`ai -h`, `ai --help`, `ai COMMAND -h` and `ai COMMAND --help` all print the same text, at every
level of the command tree: the start rows and the one-line command index below, then a complete
reference of every command and subcommand with its usage line, full description and every option
with its help and default, and every `ai internal` action the session scripts and hooks run, with its
arguments. It is generated from the command declarations and the internal action table each time it
prints, and it includes the hidden commands and options other tools pass to `ai`. The generated
[CLI reference](../reference/cli.md) holds the same commands, options and actions.

The help runs to thousands of lines, so on a terminal it opens in a pager: `$PAGER` when set,
else `less` or `more`. Search it with `/` in `less`, and quit with `q`. Piped or redirected
(`ai c -h | grep -- -P`, `ai -h > help.txt`), it prints unchanged.

## Table of Contents

- [Start, resume, attach](#start-resume-attach)
- [Command index](#command-index)
- [Overview](#overview)
- [Session Management](#session-management)
  - [ai c](#ai-c)
  - [ai c -F](#ai-cos)
  - [ai ls](#ai-ls)
  - [ai attach](#ai-attach)
  - [ai sessions](#ai-sessions)
  - [ai reconnect](#ai-reconnect)
  - [ai ssh](#ai-ssh)
- [Daemon Commands](#daemon-commands)
  - [ai memory watch](#ai-memory-watch)
  - [ai telemetry writer](#ai-telemetry-writer)
  - [ai notifications](#ai-notifications)
- [Sync Commands](#ai-sync)
- [Utility Commands](#utility-commands)
  - [Removed ai gemini command](#removed-ai-gemini-command)
  - [ai cc-usage](#ai-cc-usage)
  - [ai layout](#ai-layout)
  - [ai color](#ai-color)
  - [ai iterm2 sessions](#ai-iterm2-sessions)
  - [ai iterm2 restore](#ai-iterm2-restore)
  - [ai cdp](#ai-cdp)
  - [ai tunnel](#ai-tunnel)
  - [ai copier-update](#ai-copier-update)
  - [ai update](#ai-update)
  - [ai setup](#ai-setup)
  - [ai ps](#ai-ps)
  - [ai upgrade](#ai-upgrade)
- [Internal Commands](#internal-commands)

---

## Start, resume, attach

`ai -h` prints the same rows. When a session's tmux session is already running, `ai c NAME`
attaches to it (detaching any other client), so `ai attach` is not needed for a session `ai`
started.

<!-- start-resume-attach:begin -->
| Command | What it does |
|---|---|
| `ai c NAME` | Start a Claude Code session named NAME. When NAME's tmux session is already running, attach to it instead; `ai attach` is not needed for a session `ai` started |
| `ai g NAME` | The same for Antigravity (`agy`); `ai p NAME` for Pi and `ai cx NAME` for Codex |
| `ai c NAME -r` | Resume NAME's existing session, running or stopped (NAME is its title, first name or index); refuses, creating nothing, when no session holds NAME |
| `ai c NAME -R -r` | The same on the default remote machine; -m ALIAS picks another configured machine |
| `ai c -t NAME` | Start a throwaway probe session: it holds no first name, its worktree lives outside the repo, it is never a session home and it is never relaunched at boot |
| `ai c NAME -P` | Start NAME even though a recorded migration to it is partial (-P/--allow-partial-migration); the parts left go into the launch log. To finish the migration instead, run the `ai migrate-session OLD NEW --finish` command the refusal prints |
| `ai c -F -r` | Resume this machine's firstmate session |
| `ai sessions` | List every session, active and inactive, within the machine profile's visibility limit. Filter with `ai sessions list -t active -c codex` or `-F "client = 'agy'"` |
<!-- start-resume-attach:end -->

## Command index

Every command and subcommand with its one-line use, as `ai -h` lists them. Each links to its
section of the [CLI reference](../reference/cli.md).

<!-- cli-index:begin -->
| Command | Summary |
|---|---|
| [`ai add-name`](../reference/cli.md#ai-add-name) | Session names: add a name to the name database without a prompt |
| [`ai adopt-session`](../reference/cli.md#ai-adopt-session) | Register a session started outside `ai` for managed resume. |
| [`ai assign-session-ids`](../reference/cli.md#ai-assign-session-ids) | Session names: give every existing registry row the current row schema and a permanent session id, in one transaction; a second run finds nothing to assign |
| [`ai attach`](../reference/cli.md#ai-attach) | Attach to a tmux session by name |
| [`ai audit-sessions`](../reference/cli.md#ai-audit-sessions) | Survey titled Claude Code sessions fleet-wide and report which `ai c <n>` cannot resume |
| [`ai backfill-trust`](../reference/cli.md#ai-backfill-trust) | Register Claude Code workspace trust for every repo under a root (fixes 'workspace has not been trusted' permission drops, GH #72896) |
| [`ai c`](../reference/cli.md#ai-c) | Launch a Claude Code session. |
| [`ai cc-usage`](../reference/cli.md#ai-cc-usage) | Claude Code CLI per-call token usage |
| [`ai cc-usage push`](../reference/cli.md#ai-cc-usage-push) | Scan JSONL session files and push new events |
| [`ai cc-usage status`](../reference/cli.md#ai-cc-usage-status) | Print cc-usage cursor summary |
| [`ai cdp`](../reference/cli.md#ai-cdp) | Chrome DevTools Protocol browser management |
| [`ai cdp start`](../reference/cli.md#ai-cdp-start) | Launch Chrome with a CDP port |
| [`ai cdp status`](../reference/cli.md#ai-cdp-status) | Show CDP Chrome status |
| [`ai cdp stop`](../reference/cli.md#ai-cdp-stop) | Stop a CDP-launched Chrome instance |
| [`ai check-names`](../reference/cli.md#ai-check-names) | Session names: report every held name outside the length limits; exit 1 when one is too long |
| [`ai clear-restart-request`](../reference/cli.md#ai-clear-restart-request) | Clear a fenced restart request after its recorded target has exited |
| [`ai color`](../reference/cli.md#ai-color) | Reassign iTerm2 color for the current ai session |
| [`ai copier-update`](../reference/cli.md#ai-copier-update) | Propagate project-template changes to downstream projects |
| [`ai cx`](../reference/cli.md#ai-cx) | Launch a Codex session. |
| [`ai delete-session`](../reference/cli.md#ai-delete-session) | Delete every artifact of a session and free its name: stop it, retire its worktree, delete its merged branches, archive then remove its transcript, and release its name. |
| [`ai deploy`](../reference/cli.md#ai-deploy) | Alias for ai update (historical) |
| [`ai doctor`](../reference/cli.md#ai-doctor) | Check the native binaries ai-cli-utils needs, installing what it can |
| [`ai exit-session`](../reference/cli.md#ai-exit-session) | Persist a final exit and stop the exact recorded session processes. |
| [`ai explain-restart`](../reference/cli.md#ai-explain-restart) | Show current restart settings, facts and recent decisions without writing state. |
| [`ai find-names`](../reference/cli.md#ai-find-names) | Session names: find pool names by status, verdict scope, holder and hold state, or show a name's history |
| [`ai freeze-names`](../reference/cli.md#ai-freeze-names) | Session names: publish the schema-2 policy snapshot on the old git-tree registry, so no client allocates there, and record the frozen tip in the fleet's Dolt database; refuses if the old ref moved |
| [`ai g`](../reference/cli.md#ai-g) | Launch an Antigravity (agy) session. |
| [`ai import-names`](../reference/cli.md#ai-import-names) | Session names: copy the old git-tree registry (pool, manual names, held rows, renames) into the fleet's Dolt database in one commit; a second run finds nothing to import |
| [`ai iterm2`](../reference/cli.md#ai-iterm2) | iTerm2 session tracking |
| [`ai iterm2 restore`](../reference/cli.md#ai-iterm2-restore) | Re-attach the recorded sessions in iTerm2 (macOS) |
| [`ai iterm2 sessions`](../reference/cli.md#ai-iterm2-sessions) | List the sessions recorded for iTerm2 restore; prune or refresh them |
| [`ai layout`](../reference/cli.md#ai-layout) | Apply an iTerm2 pane layout. |
| [`ai layout list`](../reference/cli.md#ai-layout-list) | List the available layout files |
| [`ai layout profiles`](../reference/cli.md#ai-layout-profiles) | Regenerate a layout's iTerm2 Dynamic Profiles without relaunching it |
| [`ai layout validate`](../reference/cli.md#ai-layout-validate) | Check a layout file against the layout schema without applying it |
| [`ai list-capabilities`](../reference/cli.md#ai-list-capabilities) | Print the optional behaviours this launcher has enabled, one per line |
| [`ai list-machines`](../reference/cli.md#ai-list-machines) | List configured and SSH-discovered remote machines grouped with their aliases |
| [`ai list-migrations`](../reference/cli.md#ai-list-migrations) | Session names: list every recorded rename with its state |
| [`ai list-name-candidates`](../reference/cli.md#ai-list-name-candidates) | Session names: count the free names per length and the letter tiers the picker would use |
| [`ai list-names`](../reference/cli.md#ai-list-names) | Session names: list every held name with its title, host, client, kind and general status |
| [`ai locate-session`](../reference/cli.md#ai-locate-session) | Session names: which host holds a session, whether it is active, and which messaging rung reaches it |
| [`ai ls`](../reference/cli.md#ai-ls) | List tmux sessions (fzf picker when available) |
| [`ai memory`](../reference/cli.md#ai-memory) | Memory-file watchers and helpers |
| [`ai memory watch`](../reference/cli.md#ai-memory-watch) | Run the memory-file watcher daemon |
| [`ai migrate-session`](../reference/cli.md#ai-migrate-session) | Rename a managed session or adopt an unmanaged session into a named slot. |
| [`ai migrate-transcript`](../reference/cli.md#ai-migrate-transcript) | Move a Claude Code session transcript from one project root to another, such as from a repo root to its worktree |
| [`ai notifications`](../reference/cli.md#ai-notifications) | Notification delivery and history |
| [`ai notifications list`](../reference/cli.md#ai-notifications-list) | List configured notification channels |
| [`ai notifications log`](../reference/cli.md#ai-notifications-log) | Show notification history |
| [`ai notifications send`](../reference/cli.md#ai-notifications-send) | Send a notification through the configured channels |
| [`ai p`](../reference/cli.md#ai-p) | Launch a Pi session |
| [`ai pr-sweep`](../reference/cli.md#ai-pr-sweep) | List open organization PRs past an age and route each to its repo's owner |
| [`ai probe-transcripts`](../reference/cli.md#ai-probe-transcripts) | Session names: prove each installed client's transcript probe answers present, absent and unknown |
| [`ai ps`](../reference/cli.md#ai-ps) | Process hygiene — show/kill stale ai-cli processes. |
| [`ai ps clean`](../reference/cli.md#ai-ps-clean) | Kill orphaned processes after a confirmation prompt; suspect ones only with -f/--force |
| [`ai ps cron`](../reference/cli.md#ai-ps-cron) | Non-destructive maintenance: remove stale transport files and refresh the remote cache. |
| [`ai quota`](../reference/cli.md#ai-quota) | Claude weekly-quota tracking and statusline helpers |
| [`ai quota history`](../reference/cli.md#ai-quota-history) | Print quota history |
| [`ai quota publish`](../reference/cli.md#ai-quota-publish) | Publish the statusline's current native quota reading to NATS |
| [`ai quota record`](../reference/cli.md#ai-quota-record) | Record a single AI-usage event into the quota DB |
| [`ai quota render-statusline`](../reference/cli.md#ai-quota-render-statusline) | Render a single-line TUI statusline from Antigravity stdin JSON and persist quota state |
| [`ai quota status`](../reference/cli.md#ai-quota-status) | Print current quota snapshot |
| [`ai quota statusline-part`](../reference/cli.md#ai-quota-statusline-part) | Emit the quota section of a client statusline |
| [`ai quota sync`](../reference/cli.md#ai-quota-sync) | Sync quota snapshot from the remote server |
| [`ai reassign-name`](../reference/cli.md#ai-reassign-name) | Session names: move a name's reconciliation to another host id; the name stays held |
| [`ai reconcile-names`](../reference/cli.md#ai-reconcile-names) | Session names: publish offline activations, release names whose worktree and transcript are gone |
| [`ai reconnect`](../reference/cli.md#ai-reconnect) | Print reconnect commands for remote tmux sessions |
| [`ai register`](../reference/cli.md#ai-register) | Register a repository root and its task prefix |
| [`ai release-name`](../reference/cli.md#ai-release-name) | Session names: release one name once its worktree and transcript are both gone |
| [`ai remove-name`](../reference/cli.md#ai-remove-name) | Session names: remove a name that was added by hand |
| [`ai resolve-name`](../reference/cli.md#ai-resolve-name) | Session names: print the current title of a session title, following every recorded rename |
| [`ai retire-identity`](../reference/cli.md#ai-retire-identity) | Retire a registered Claude Code, Codex, or Antigravity session by its title. |
| [`ai retire-session`](../reference/cli.md#ai-retire-session) | Retire a dead session's worktree (its home slot `.worktrees/NAME`, or a probe's): anchor its branch tips, then remove the checkout and its registry entry. |
| [`ai rollback-names`](../reference/cli.md#ai-rollback-names) | Session names: copy every hold and rename the fleet's Dolt database has and the frozen old tree lacks back onto the old tree in one commit, with Dolt writes off, restoring its schema-1 policy once the policy file names the git tree again; refuses, writing nothing, if one cannot be kept there |
| [`ai seed-name-verdicts`](../reference/cli.md#ai-seed-name-verdicts) | Session names: apply the owner's approvals from a seed file, after checking it part by part against the owner-approved oracle the cutover record pins |
| [`ai session-reaper`](../reference/cli.md#ai-session-reaper) | Independently managed stale-session reaper |
| [`ai session-reaper start`](../reference/cli.md#ai-session-reaper-start) | Register the stale-session reaper with Circus |
| [`ai session-reaper status`](../reference/cli.md#ai-session-reaper-status) | Show stale-session reaper status |
| [`ai session-reaper stop`](../reference/cli.md#ai-session-reaper-stop) | Stop the stale-session reaper |
| [`ai sessions`](../reference/cli.md#ai-sessions) | List sessions and manage their run state, relaunch and publication. |
| [`ai sessions boot-unit`](../reference/cli.md#ai-sessions-boot-unit) | Manage the one-shot boot relaunch service (macOS and Linux) |
| [`ai sessions boot-unit install`](../reference/cli.md#ai-sessions-boot-unit-install) | Write the boot relaunch service and enable it, or disable and remove it, as session_relaunch.on_boot (or -b/--on-boot) asks |
| [`ai sessions boot-unit status`](../reference/cli.md#ai-sessions-boot-unit-status) | Report whether the boot relaunch service is installed, current and enabled |
| [`ai sessions boot-unit uninstall`](../reference/cli.md#ai-sessions-boot-unit-uninstall) | Disable and remove the boot relaunch service |
| [`ai sessions census`](../reference/cli.md#ai-sessions-census) | Print the live interactive Codex sessions this launcher manages as a JSON array of {thread_id, registry_record_id} rows. |
| [`ai sessions enrol`](../reference/cli.md#ai-sessions-enrol) | Give an existing live session a validated restart recipe. |
| [`ai sessions list`](../reference/cli.md#ai-sessions-list) | List sessions as a table grouped by host, active sessions first: every session in scope, active and inactive, unless a filter narrows it. |
| [`ai sessions mark`](../reference/cli.md#ai-sessions-mark) | Record a session's run state in the registry: running, or exited with a cause (-c) and optional JSON evidence (-e) |
| [`ai sessions policy`](../reference/cli.md#ai-sessions-policy) | Set a local session's boot relaunch policy as its owner's choice and queue publication. |
| [`ai sessions prune`](../reference/cli.md#ai-sessions-prune) | Check this host's registered sessions against tmux, checkouts, transcripts, heartbeats and name holds. |
| [`ai sessions publish`](../reference/cli.md#ai-sessions-publish) | Publish a session snapshot to the configured repo. |
| [`ai sessions publish-timer`](../reference/cli.md#ai-sessions-publish-timer) | Manage the background publication timer |
| [`ai sessions publish-timer install`](../reference/cli.md#ai-sessions-publish-timer-install) | Install and enable the background timer that publishes session state; removes it instead when no publication repo is configured |
| [`ai sessions publish-timer status`](../reference/cli.md#ai-sessions-publish-timer-status) | Report whether the publication timer is installed, current and active |
| [`ai sessions publish-timer uninstall`](../reference/cli.md#ai-sessions-publish-timer-uninstall) | Disable and remove the publication timer |
| [`ai sessions relaunch`](../reference/cli.md#ai-sessions-relaunch) | Relaunch recorded sessions detached, without a terminal application. |
| [`ai sessions render-title`](../reference/cli.md#ai-sessions-render-title) | Render a plain-text terminal window title from Antigravity stdin JSON |
| [`ai sessions repair-policy`](../reference/cli.md#ai-sessions-repair-policy) | Give this host's sessions left at an unattributed never the default boot policy auto. |
| [`ai sessions stop`](../reference/cli.md#ai-sessions-stop) | Stop a managed session so its wrapper does not relaunch the agent |
| [`ai sessions wind-down`](../reference/cli.md#ai-sessions-wind-down) | Stop a running session for a maintenance window. |
| [`ai set-name-status`](../reference/cli.md#ai-set-name-status) | Session names: set the general status of one or more names in one commit; only approved names are picked, unreviewed is every name nobody has ruled on, rejected is never picked or taken by hand |
| [`ai set-name-verdict`](../reference/cli.md#ai-set-name-verdict) | Session names: approve or reject names for one repository, host or session only; a scoped rejection keeps the name out of picks there, a session approval lets that session take it by hand |
| [`ai set-name-writes`](../reference/cli.md#ai-set-name-writes) | Session names: turn ordinary writes to the fleet's Dolt database on or off in one Dolt commit; turning them on refuses unless the policy is schema 2 on Dolt and the old ref still equals its frozen tip |
| [`ai set-restart`](../reference/cli.md#ai-set-restart) | Set or clear a session's restart overrides. |
| [`ai setup`](../reference/cli.md#ai-setup) | Install direnv, tmux and zsh for sessions; pick this clone's CLAUDE.md |
| [`ai show-launch-logs`](../reference/cli.md#ai-show-launch-logs) | Print the newest launch log of SESSION, or list them all with -l/--list. |
| [`ai show-name-config`](../reference/cli.md#ai-show-name-config) | Session names: print each naming setting, its value and the layer that set it |
| [`ai ssh`](../reference/cli.md#ai-ssh) | Open an interactive SSH shell on ALIAS, or the configured default when omitted |
| [`ai sync`](../reference/cli.md#ai-sync) | Sync CC session data (JSONL + memory files) across machines |
| [`ai sync cleanup`](../reference/cli.md#ai-sync-cleanup) | Remove stale transcript copies and orphan lock dirs from worktree CC dirs |
| [`ai sync conflicts`](../reference/cli.md#ai-sync-conflicts) | List unresolved conflict files and recent conflict log entries |
| [`ai sync pull`](../reference/cli.md#ai-sync-pull) | Pull from the staging repo and apply it to the local CC projects dir. |
| [`ai sync push`](../reference/cli.md#ai-sync-push) | Push local CC data to the staging repo and server. |
| [`ai sync repair-worktree`](../reference/cli.md#ai-sync-repair-worktree) | Copy every conversation from a project's main CC dir into a worktree's CC dir, so the worktree session can resume them. |
| [`ai sync resolve`](../reference/cli.md#ai-sync-resolve) | Resolve accumulated conflict files: delete transcript conflict backups and merge memory conflicts. |
| [`ai sync watch`](../reference/cli.md#ai-sync-watch) | Listen for pull requests from other machines and run `ai sync pull --force` on each. |
| [`ai sync-names`](../reference/cli.md#ai-sync-names) | Session names: regenerate and publish the available-name list when this checkout's naming policy is newer |
| [`ai telemetry`](../reference/cli.md#ai-telemetry) | Telemetry writer daemon |
| [`ai telemetry writer`](../reference/cli.md#ai-telemetry-writer) | Run the telemetry writer daemon |
| [`ai tunnel`](../reference/cli.md#ai-tunnel) | autossh SSH tunnels to the remote server |
| [`ai tunnel start`](../reference/cli.md#ai-tunnel-start) | Start an SSH tunnel |
| [`ai tunnel status`](../reference/cli.md#ai-tunnel-status) | Show running SSH tunnels |
| [`ai tunnel stop`](../reference/cli.md#ai-tunnel-stop) | Stop an SSH tunnel |
| [`ai unretire-identity`](../reference/cli.md#ai-unretire-identity) | Restore a retired session name on its owning machine. |
| [`ai update`](../reference/cli.md#ai-update) | Update a local-clone install (git pull + uv tool install); PyPI: ai upgrade |
| [`ai upgrade`](../reference/cli.md#ai-upgrade) | Upgrade a PyPI install (uv tool upgrade); local clone: ai update |
| [`ai watch-vpn`](../reference/cli.md#ai-watch-vpn) | Run the VPN watch daemon |
| [`ai ws`](../reference/cli.md#ai-ws) | Workspace-wide operations across all repos |
| [`ai ws pull`](../reference/cli.md#ai-ws-pull) | Pull/rebase all repos and worktrees in a VS Code workspace file |
<!-- cli-index:end -->

---

## Overview

`ai` is the unified CLI for Claude Code, Antigravity (`agy`), Pi, and Codex sessions. Entry point: `src/ai_cli/main.py:cli()`.

```bash
ai --version   # print installed version
ai -V          # same, short form
```

### Platform support

- **Linux / macOS**: full feature set.
- **Windows (MSYS2 / Git Bash)**: experimental. The Windows-specific session-launch paths exist, but real tmux-server integration is unverified and its integration suite is skipped after a Windows CI hang. Requires tmux installed via MSYS2 (`pacman -S tmux`). Remote sessions (`ai c -R`) and `ai ssh` work over a `transport = "ssh"` remote, using the `ssh` first on PATH (Git for Windows' or the Windows OpenSSH Client), with reconnect and the exit receipt as on POSIX; Windows has no SIGHUP, so closing the terminal window ends the launcher without its exit cleanup (detach instead). The mosh transport is untested on Windows; SSH tunnels (`ai tunnel`) and iTerm2 color slot management are unavailable. Desktop notifications use Windows toasts with no extra install.

Subcommands are dispatched through a Click command-group tree, so `--help` works at every level (e.g. `ai tunnel --help`, `ai quota --help`). The only pre-Click fast path is `ai internal <action>`, which is reserved for machine-to-machine bash-hook callers.

### Module layout

Behaviour is split across focused modules so `main.py` stays thin:

| Module | Purpose |
|--------|---------|
| `ai_cli.config` | XDG paths, `load_config`, session map, project registry |
| `ai_cli.session` | session naming, worktree ops, transcript/checkpoint helpers |
| `ai_cli.agy_session` | Antigravity (`agy`) subscription guard, slot confirmation, exact `--conversation` resume |
| `ai_cli.iterm2` | iTerm2 color slots, profile emit, tmux passthrough |
| `ai_cli.icon_generator` | tinted PNG generation and Dynamic Profile JSON |
| `ai_cli.transport` | VPN-aware mosh/SSH transport loop, Tailscale recovery |
| `ai_cli.tunnel` | autossh SSH tunnels, CDP (Chrome DevTools) management |
| `ai_cli.process_manager` | Circus daemon bootstrap and quota-watch lifecycle |
| `ai_cli.session_script` | bash template that wraps each session's engine loop and runs its in-shell watcher |
| `ai_cli.main` | CLI dispatch + session launch + update/deploy helpers |

---

## Session Management

### ai c

```bash
ai c [N|LABEL|NAME|TITLE] [-r] [-N NAME] [-w|-u] [-S|-I] [-p PROJECT] [-R] [-d|--dry-run] [--verbose]
ai c -t [NAME] [-b] [-W] [-p PROJECT] [-d|--dry-run]
```

Launch (or resume) a Claude Code session in a tmux worktree. The primary command.

- `N` — session number (default: auto-assigned). Creates worktree `.worktrees/<title>` on branch `wt-<title>`.
- `LABEL` — an optional label the title carries: `ai c review` is `myrepo-box-review-ada` with human
  names on, `myrepo-box-review-1` without.
- `NAME` — a human name this repo already holds on this host reattaches to that session
  (`ai c ada`). If another client owns the name, the launch exits before creating a session
  or worktree. The error shows the owner and lists the names reserved for the requested
  client in that repository on that host, or says there are none. With `-R`, the remote
  host checks its own registry before the launcher opens the session.
- `-r`/`--resume`: resume the existing session NAME or TITLE names, or refuse. TITLE is
  the full title with either suffix style: a first name (`myrepo-box-ada`) or a legacy
  index from before human names (`myrepo-box-2`, `myrepo-box-chief-1`). A running tmux
  session is attached. A stopped one, with its worktree or Claude Code transcript still on
  disk, is relaunched under the same title, which resumes its worktree, branch and
  conversation. When nothing holds the name, the launch exits 1 before it reserves a name,
  creates a worktree, branch or transcript, or asks a remote host to allocate one, and
  lists the closest existing titles and the command that starts a new session. An
  unreadable name registry refuses with its read error. With `-R`, the remote host answers
  the same question for its own sessions (`ai c myrepo-box-ada -R -r`); the firstmate
  resumes with `ai c -F -r` or `ai c -F -R -r`. With `-d`, the plan is the attach, the
  relaunch or the refusal; a remote dry run contacts no host, so the remote host decides
  at launch. Design: [session-resume-by-name.md](../designs/session-resume-by-name.md).
- `-t`/`--probe`: launch a throwaway probe or test session that nothing treats as a
  session home. It is titled `myrepo-box-probe-1` (`myrepo-box-probe-NAME-1` with a NAME)
  by index and reserves no first name. Its worktree is made under the per-user state
  directory (`probe-worktrees/<repo>-<digest>/<title>`), outside the repository, and is not
  recorded as a canonical session worktree. Probes stay out of the session registry, lists,
  snapshots, boot relaunch, and iTerm2 restore. Older probe records are cleaned up once the
  session ends. Refused with `-r`, `-N`, `-w`, `-u`, `-S`, `-F` and `-R`. Remove the worktree
  with `git worktree remove` once the probe has exited. Design:
  [probe-sessions.md](../designs/probe-sessions.md).
- `-N`/`--name NAME` — name the new session with this first name. It is checked like a picked
  one; a name not yet in the name database asks to be added. Never passed to the engine.
- `-w`/`--with-name`, `-u`/`--no-name` — with a label, keep or drop the first name for this launch.
- `-S`/`--session-names` — use human names for this launch, whatever the config says. With
  names off, a new session is refused rather than given an index; an existing index session
  still reattaches.
- `-p PROJECT` — the project to launch in, given either as a registered task prefix or as the
  name of a repository directory under the projects directory. The launcher enters that
  directory before it creates the worktree, and refuses the launch when the directory is not
  there — naming the resolved path and the host it was sought on — rather than continuing in
  whatever directory it started in. A value that is neither a registered prefix nor an
  existing repository is reported as unknown input.
- `-R` — remote session: mosh + tmux on the configured remote host (auto-switches to SSH when VPN is active)
- `-d`/`--dry-run` — print the resolved launch plan and exit. Reports the values you cannot
  read off the command line: the session index actually free, the tmux-vs-bare decision
  after config and the tmux preflight, the worktree path and branch. It returns above
  every write, so it creates no worktree or branch, registers no workspace trust, reaps
  no stale sessions, and does not auto-update the CLI.
- `-P`/`--allow-partial-migration` — start the session even though a recorded migration to
  it is partial. See "A launch refused by a partial migration" below.
- `-X`/`--restart-session [TARGET]` — restart an existing idle managed Claude Code
  session by title, conversation UUID or tmux session name; also available at the top level.
- `-Y`/`--restart-check [TARGET]` — check the restart gates without acting.
- `-j`/`--json` — print the restart report as JSON.
- `-E`/`--event-completion` — with `-X`, always print a JSON launch receipt to stdout
  and return after successful replacement exec, leaving readiness to a later bind event.
  There is no session-record polling, registration wait, detached idle wait or compaction
  pre-step in this mode. It returns 0 with `reason: "started"`; launch failure retains
  exit 1 and the existing `verification-failed` report. The receipt carries the preserved
  UUID as `session_id` and `restart_session_id`, the replacement's `replacement_pid` and
  `replacement_start_time`, the restart actor's `engine_pid` and `engine_start_time`,
  and the existing remote `launch_id` or `null`. Birth times are Unix epoch seconds.
  Local and peer verification remain `UNVERIFIED`. Without this flag, the usual restart
  verification, output and exit codes apply. Remote `ai c -R -X -E` forwards the mode.

**A launch refused by a partial migration.** Before it starts a session, `ai c` finishes
any `ai migrate-session` this host recorded for the session's name. When something is
still left over (a hook that refuses, a file still named after the old name), the launch
is refused and starts nothing. Usually the session itself moved fine and is still usable,
for example to fix the leftover. So the refusal names two commands, in this order:

1. The way back into the session: the same launch with `-P`/`--allow-partial-migration`.
   It starts the session anyway, prints one warning per partial migration and writes the
   parts left into the launch log. The pair stays partial on the ledger.
2. The command that finishes the migration: `ai migrate-session OLD NEW --finish -r REPO`.

```text
[launch] migrate: Error: refusing to launch myrepo-box-ada: the migration myrepo-3 -> myrepo-box-ada is partial; parts left: hook notes (failed: ...); to use myrepo-box-ada now, start it with `ai c myrepo-box-ada -P` (-P/--allow-partial-migration), which records the parts left in its launch log; or finish the migration with `ai migrate-session myrepo-3 myrepo-box-ada --finish -r /home/user/projects/myrepo`, then launch again
```

Which way back the refusal names depends on how the launch started:

| Launch | Way back the refusal names |
| --- | --- |
| `ai c NAME` (also `ai g`, `ai p`, `ai cx`) | `ai c NAME -P` |
| `ai sessions relaunch NAME`, or a boot relaunch | `ai sessions relaunch NAME -P` (detached) or `ai c NAME -P` |
| `ai c NAME -R`, refused on the remote host | `ai c NAME -R -P`, run from the launching machine; the finish command runs on the remote host |

`-P` is read only from that one command line, never from config, the environment or a
boot recipe. It does not override the refusal for a migration ledger written by a newer
`ai` (run `ai update --force`). `ai migrate-session -s NAME` lists what is left, read-only.
Details: [Migrating a session that already has a slot](cc-session-adoption.md#migrating-a-session-that-already-has-a-slot-ai-migrate-session).

**Launch logs.** Every launch attempt writes one log file, so a failed launch can be read
afterwards, by you or by the session itself, without copying terminal output:

- Where: `launch-logs/` under the state directory, `$XDG_STATE_HOME/ai-cli-utils` (by
  default `~/.local/state/ai-cli-utils`) on Linux and macOS, `%LOCALAPPDATA%\ai-cli-utils`
  on Windows. A file is named after what the launch was given, then its time and process
  id (`ai c 3` writes `3-20260115T183000.000000Z-4242.log`), and the newest 20 per name
  are kept. A remote `-R` session's log is on the remote host, where it runs.
- Before tmux: every line the launcher prints, refusals included (a partial migration, a
  worktree git error, a missing engine), and a crash's traceback as `[launch] crash:`
  lines. Once the launch knows its session, it writes
  `launch log for session NAME (tmux session TMUX)`. `ai sessions relaunch` and boot
  relaunches write their own log the same way.
- Inside tmux: the session script's records (its `.envrc` approval, resume lookup,
  restarts), the stderr of the programs it runs that are not `ai` as `[session] stderr:`
  lines, the agent's exit status, and the agent's last 12 lines when it exits within 15
  seconds. The agent's own output otherwise goes only to the pane.

`ai show-launch-logs [SESSION]` prints the newest log of SESSION; `-n/--number N` prints
the N newest and `-l/--list` lists every one with its error and warning counts. SESSION is
the name the launch was given, the session's name or its tmux session. Inside a session it
needs no argument: it reads `AI_SESSION_NAME`, and `AI_CLI_SESSION_LAUNCH_LOG` holds the
path of the log of the launch that started the session. So a session can be asked to
"review your launch logs" and fix what they show. It exits 1, naming the directory, when no
log matches.

Session naming convention: the title is `{repo-alias}-{host-alias}-[{label}-]{N}`, or with
human names `{repo-alias}-{host-alias}-[{label}-]{name}`; its tmux session is `c-<title>` (local) or
`c-r-<title>` (remote). See README § Session names for how a name is picked and reserved.
The name records which machine launched the session. `ai c <name> -R` attaches to a live
session of that name on the remote host whichever way it was launched, so a session the
remote host started itself (`c-<project>-<name>`) is attached, not duplicated as a
`c-r-` session; only a slot with no live session is allocated as `c-r-`.
A slot whose remote-host session is registered there but not running (stopped with the host,
before its boot relaunch brings it back) is refused instead: a `c-r-` session in that worktree
would share it with the relaunched one. Wait for the host's relaunch, or pass `-T/--take-over`
to launch anyway; the takeover is recorded and the host's boot relaunch skips that session until
it is started again on the host.
Without `-r`, a positional word that is not an existing title labels a NEW session, and the
launch prints `new session <title>` before it creates a worktree or a tmux session, so a
mistyped resume (`ai c cos` meant as `ai c <title> -r`) is visible.

Every alias lookup refreshes the local host identity before naming, including engine
launches, `ai c -F`, remote allocation, migration, audit labels and name commands.
The single source order is:
a fresh login shell run without inherited `AI_HOST`, then the global tmux environment, then
the inherited `AI_HOST` only when neither fresh source answers. Each fresh probe is bounded
by `[relaunch] host_refresh_timeout_seconds`. On Linux and macOS the login shell runs in a
session of its own with no controlling terminal, and its whole process group is killed on
timeout or as soon as the `ai` process that started it exits, however it exits. If the
remaining identity has no host alias, `[naming] legacy_convention` controls whether allocation uses the old name form or refuses;
a refusal names the host id it tried and, when replaced, the inherited id.

The user config file (`$XDG_CONFIG_HOME/ai-cli-utils/config.toml`, defaulting to
`~/.config/ai-cli-utils/config.toml`; `%APPDATA%/ai-cli-utils/config.toml` on Windows) <!-- gitignored-path-ok: names the user's config file location, not evidence -->
is read on every launch; no restart is needed.
Choose the conventions per machine in its `[naming]` table:

| Mode | `alias_convention` | `legacy_convention` |
| --- | --- | --- |
| Both (default) | `true` | `"full"` |
| Alias only | `true` | `"off"` |
| Legacy only | `false` | `"full"` |
| Neither (refuse new launches) | `false` | `"off"` |

With aliases enabled, `"reach"` reaches existing legacy slots but requires an alias for a
new name. `alias_convention = false` with `legacy_convention = "reach"` is invalid;
change the latter to `"full"` or `"off"`. Invalid values and disabled naming report the
config keys to change. `ai c -F` and `--firstmate` use the same policy as ordinary engine
launches, including legacy fallback when no alias resolves. `auto_migrate` controls only
fresh interactive legacy-slot migration; automatic restarts and recipe replay retain the
recorded identity without a migration or alias prompt.

**Plugin refresh before Claude Code starts.** Configure the plugins to refresh in
the same machine config file:

```toml
[launch]
refresh_plugins = ["example-plugin@example-marketplace"]
```

The default is `refresh_plugins = []`, which runs no plugin commands. The launcher
reads this list before each Claude Code start, including every wrapper auto-restart,
so changing it takes effect at the next start. For each `name@marketplace`, it runs
`claude plugin list --json` to record the installed version, then
`claude plugin marketplace update marketplace`, `claude plugin update name@marketplace`,
and another list to record the resulting version. The launch log contains
`Plugin refresh name@marketplace: before -> after`; an unavailable version reads `unknown`.
Each command has a 10-second timeout. A failed command or timeout logs one warning
and launch continues with the available installation. Missing `claude` skips the
refresh silently. This also applies to bare and one-shot launches.

**An appended system prompt for Claude Code.** Every Claude Code launch, tmux, bare and
one-shot alike, adds `--append-system-prompt-file <path>` when the configured file exists:

```toml
[claude]
append_system_prompt_file = "~/.claude/system-prompt-append.md"
```

That path is the default, so the key only needs setting to change it. `~` is expanded and
the absolute path is passed. The launcher reads the key on every launch and whenever it
regenerates a session's script. When the file does not exist the launch goes ahead without the flag;
if you set the key yourself, it also prints one warning naming the missing path. `""` or
`false` turns it off. An `--append-system-prompt-file` or `--append-system-prompt` you pass
on the command line is kept and no second one is added. Codex, Antigravity and pi launches
are unaffected.

On Windows, a launch from an elevated (Administrator) terminal is refused. Files created
from an elevated terminal are owned by `BUILTIN\Administrators`, and git then refuses those
repositories from a normal terminal ("detected dubious ownership"), so later launches cannot
create their worktree. Set `allow_elevated = true` under `[launch]` to launch elevated anyway;
`AI_CLI_ALLOW_ELEVATED=1` does the same for hosted CI runners, which run elevated.
When git does refuse a repository inside your profile for that reason, the launcher gives it
back to the current user (`icacls /setowner /T`) before it creates the worktree, and a
worktree it still cannot create is reported with git's own error.

Before a remote launch, when this machine's `ai` is an editable install, the launcher
fetches `origin/main` into that checkout (bounded by a 20 s timeout) and fast-forwards a
checkout that is behind, then restarts itself on the new code. The remote host's copy
is updated separately, so without this a client-side fix never reached the machine
running the client. It only fast-forwards a checkout that is clean and on `main`; a
dirty, diverged or other-branch checkout is left exactly as it was, the `Install:` line
says how far behind it is, and a warning names the checkout and the one command that
fixes it. A fetch that fails or times out reads `could not check origin/main` and the
launch continues.

Auto-runs `git pull --rebase --autostash` at session start to keep worktree current.

Before setting up the virtual environment, the launcher initializes submodules recursively
in the session worktree. If Git cannot initialize a submodule, the launch reports the
failure. Fix the submodule access and relaunch to retry setup in the same worktree.

**How the launcher decides between tmux and bare.** In order: `[session] use_tmux`
wins outright if the machine sets it; with no setting tmux is the default rather than
an opt-in; a tmux that cannot be used gets one recovery attempt, described below; and
if it still cannot be used the launch continues in bare mode with a notice naming what
was lost. A missing tmux is not by itself fatal — tmux is an enhancement, and a missing
enhancement must not block a launch — but the launch still has to come away with *some*
way to submit the auto-compact prompt; see "The submission transport is required" below.
Windows skips the recovery because nothing installs a tmux there unattended; psmux,
the native one, is installed by hand and used when present. The
decision is made **after argument validation and before any worktree is created**, so a
launch that has to fall back does not leave a worktree behind first.

The question asked is always whether tmux *runs*, never whether it is on `PATH`. `ai
doctor` runs `tmux -V` too, so a build that resolves and then dies on a missing shared
library reads as unusable instead of `OK`.

**Which tmux.** `[tmux] binary` in config.toml names the multiplexer executable that
every tmux call runs: the launch and its preflight, `ai attach`, `ai ls`, every query,
and the supervisor script inside the session. `[tmux.hosts.<host id>] binary` sets it
for one machine (its `[machine] host_id`) and wins over the global value there. Both
are read on every call. Unset or empty, the launcher runs `tmux` and PATH decides. Set
it where more than one build answers to `tmux`, such as a Windows machine with psmux,
which installs `tmux.exe`, `pmux.exe` and `psmux.exe`, beside an MSYS2 tmux: one path
here makes every shell on the machine run the same build, so a session is never
started by one build and queried by another. A bare name is looked up on PATH; a path
is used as given. A configured binary that does not exist is refused by name, citing
the file and table that set it: `ai c` exits before creating anything (unless
`-b/--bare`), and the tmux on PATH is never run in its place.

**Recovering an unusable tmux.** Two different faults, two different answers:

- **tmux is absent** — one unattended install attempt (rootless managers first:
  micromamba/conda/brew, then the system ones when running as root), verified by
  executing the result rather than by looking for the file.
- **tmux is present but cannot load a shared library** — the launcher reads the loader's
  own error, looks for the named library in directories around tmux's own install prefix
  (`<prefix>/lib`, `<prefix>/lib64`, and one nesting level below for extracted
  self-contained bundles), prepends what it finds to `LD_LIBRARY_PATH`
  (`DYLD_LIBRARY_PATH` on macOS), and re-runs tmux to prove the repair worked. Nothing is
  installed or written to disk, and a repair that cannot be demonstrated is undone.
  Because it is re-derived on every invocation, a host whose system libraries are removed
  by a restart recovers on the next launch with no action from you. No package manager is
  invoked for this fault: a freshly installed tmux elsewhere would not displace the broken
  one on `PATH`, so the install could not be verified to have fixed anything.

  Set **`AI_CLI_LIBRARY_PATH`** to name a library directory this search does not know
  about; it is tried first. The `export` line for making a successful repair permanent in
  ordinary shells is printed by `ai doctor`.

A tmux that runs but answers `tmux -V` in an unexpected shape is reported as
*unconfirmed*, not unusable, and the launch stays under tmux — losing detach/reattach over
an unparsed version string would be worse than the fault being guarded against.

**The submission transport is required: tmux OR a harness-owned pty.** A session's
auto-compact prompt is submitted through the terminal that owns the engine process, and
a running process's controlling terminal cannot be relocated into one it does not already
own — so the transport is settled at launch or never. Either satisfies the requirement:
tmux where tmux hosts the session, and a harness-owned pty on the bare paths. There are three outcomes:

1. **A transport resolves** and the launch proceeds.
2. **A transport was achievable here and is not available** — `[session] use_pty = false`
   with no tmux, or a pty that would not allocate. The launch is **refused**, naming what
   each side failed on, before any worktree, branch or session record exists. A session
   started without a transport does not fail now, it fails hours later when it fills its
   context and the harness has no way to compact it.
3. **No transport is implementable on this platform at all.** `os.openpty` is POSIX-only,
   so a Windows host without tmux can satisfy neither side however it is configured. This
   **proceeds**, with one notice naming the upgrade path.

Case 3 does not refuse, and not out of politeness: a condition no in-process action can
satisfy is not a guard, and refusing would strand `ai c` on every Windows host. What is
lost there is harness-*driven* compaction (the harness choosing when, so it can
checkpoint first), not compaction itself — the engine's own auto-compact needs no
terminal and still applies. tmux runs on Windows under MSYS2/Cygwin/WSL, so the upgrade
is reachable; a native pseudo-console (ConPTY) would also serve but needs a dependency
this package does not carry.

Set `[session] use_pty = false` to make tmux the only accepted transport; every bare
launch is then refused rather than started without a managed compaction path. That is an
explicit opt-out, so it refuses on every platform, including ones with no pty API.

The pty carries the submission and nothing else. On the pty path the launcher stays
running instead of exec'ing the engine: it starts the engine on a pty it owns, puts your
terminal in raw mode and copies bytes both ways unchanged. Text written to the session's
FIFO, `$XDG_STATE_HOME/ai-cli-utils/pty/<session>.in` (mode `0600`, also passed to the
engine as `AI_CLI_SUBMIT_FIFO`), is read by the engine as if typed, for example
`printf '/compact\r' > "$AI_CLI_SUBMIT_FIFO"`. A submitter gets no screen to read back, so
it confirms a compaction from the transcript, not the pane. Beside the FIFO,
`<session>.input-at` (mode `0600`) holds the epoch time, in seconds, of your last keystroke,
or of the launch if you have not typed yet. A submitter reads it to avoid writing over a
draft you have started. Text from the FIFO does not change it.

- **Resize:** SIGWINCH on the launcher copies your window size onto the pty, and the engine
  gets its own SIGWINCH.
- **Ctrl-C:** your terminal is raw, so the key arrives at the engine's pty as the byte
  `0x03`; the engine handles it as it would in a plain terminal. The launcher is never
  interrupted.
- **SIGTERM / SIGHUP:** forwarded to the engine. The launcher waits for it to exit,
  restores your terminal, removes the FIFO and exits `128 + signum`. Otherwise it exits
  with the engine's own status.

The pty path deliberately provides **no detach/reattach and no scrollback**. Those are
what tmux is for, and reimplementing them here would be reimplementing a multiplexer
badly. `TIOCSTI` is never used: it is privileged and denied on macOS.

**Bare mode (`-b`, or `[session] use_tmux = false`):** worktree isolation, `--name`,
and conversation resume all still apply — tmux is not a prerequisite for any of them.
A bare launch creates `.worktrees/<project>-N` on branch `wt-<project>-N`, `cd`s into
it, pins `CLAUDE_CODE_TASK_LIST_ID` to the session name, and passes `--continue` when
a transcript titled for this session already exists. The one thing bare mode cannot
offer is the auto-resume *loop*: nothing supervises the process, so when the engine
exits the session is over. Auto-index assignment also switches source — with tmux it
probes live sessions, in bare mode it scans `.worktrees/` and treats a directory with
no live engine process as a reusable slot.

**Auto-restart and stopping a session:** inside tmux, the wrapper restarts the agent
whenever it exits, resuming the same conversation. That includes `/exit`, Ctrl+D and Claude
Code's own double Ctrl+C, which all exit with status 0. After a clean exit the wrapper prints
`Agent exited; restarting in 3s. Press Ctrl+C to stop.`; one Ctrl+C in that window ends the
session and returns to the shell you launched from. `ai exit-session` ends it from inside or
from another terminal. A clean exit in the first three seconds of a run ends the session
without a restart. An agent starts only in a terminal of at least 20 columns by 5 rows. In a smaller pane, such
as an editor split dragged very narrow, the wrapper prints `Waiting to start the agent: ...` and
starts it once the pane is wider; Ctrl+C twice there stops the session instead. Set the window with
`[session] restart_stop_window_seconds` (default 3,
0 restarts at once) and turn restarts off with `[session] auto_restart = false`; both are
read at each exit, so an edit applies at the next one. With restarts off, an exit ends the
session and returns to the shell you launched from, the same as every other ending.

**iTerm2 Session Name and Session Title:** when running inside iTerm2, each session automatically configures two tmux options on the new (or resumed) pane:

- `allow-passthrough all` — enables DCS passthrough so iTerm2-specific escape sequences (OSC 1, `SetProfile`, etc.) sent from inside tmux reach the outer terminal. Without this, name-setting sequences are silently dropped.
- `automatic-rename off` — prevents tmux from sending OSC 0/2 sequences for the running process name (e.g. `zsh`, `claude`), which would override the session name and flip the Session Title dropdown from "Name" to "Shell".

The result: the Session Name field in iTerm2's Edit Session → General tab is always set to the tmux session name (e.g. `c-ai-cli-2`, `c-r-session-1`), and the Session Title dropdown stays on "Name".

### ai g

```bash
ai g [N] [-p PROJECT] [-K|--confined] [-R] [-d|--dry-run] [--verbose]
```

Launch (or resume) an Antigravity (`agy`) session in a tmux loop. Same flags as `ai c`, plus `-K`/`--confined`.

By default, interactive `ai g` launches `agy` directly with the full host environment (matching `ai c` and `ai cx`). `[agy] command` selects the native Antigravity executable and its default arguments. Quote paths containing spaces in `command`.

**Opt-in Linux confinement (`-K`/`--confined` or `[agy] confined = true`):** pass `-K`/`--confined` (or set `confined = true` under `[agy]` in `config.toml`) to wrap Linux interactive launches through `agy-run interactive` and the one-shot `/agy-bridge` socket. Confined mode requires Linux, an `agy-run` with interactive bridge support (override the executable with `[agy] launcher`), and persistent session state outside `/tmp` and `/run` when setting `XDG_STATE_HOME`.

**Subscription-only billing guard:** before handing off to `agy`, `ai g` verifies that the Antigravity OAuth token exists at `~/.gemini/antigravity-cli/antigravity-oauth-token` (or probes `agy models` on OS credential stores), refuses custom `modelProvider` API-key overrides in `~/.gemini/antigravity-cli/settings.json`, and strips `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENAI_USE_VERTEXAI`, and `AGY_ADC_AUTH` from the child environment so sessions cannot silently fall back to pay-per-token API billing.

**Exact conversation binding and resume.** `ai g` installs a confirmation plugin at `~/.gemini/config/plugins/ai-cli-slot-confirm/`. In direct (default) mode the hook runs `ai internal agy-session-confirm`; in confined mode (`-K`/`--confined` or `[agy] confined = true`), configure `agy-run` to mount the plugin directory read-only and the hook confirms through the one-shot `/agy-bridge` socket. Fresh sessions confirm at `SessionStart`. Resumed sessions attach immediately and confirm on their first `PreInvocation` turn (or `SessionStart`). The host keeps the verified native conversation ID in the per-slot record and uses it for exact `--conversation <id>` resumes. Pass `--start-fresh` or `--adopt-conversation <id>` to recover explicitly.

**Headless print mode:** when `-p`/`--print` is passed through to `agy`, an explicit `--mode` flag is required so unattended runs never inherit the interactive default.

### ai c -F

```bash
ai c -F [SUFFIX|N] [-k|--machine-key KEY] [-H|--fm-home DIR] [-R] [-m MACHINE] [-r] [-d|--dry-run]
ai c -F|--firstmate [SUFFIX|N] ...     # the same launch on any engine: ai c, ai g, ai p, ai cx
```

Attach to, resume or launch this machine's one firstmate session (with `-R`, the remote
machine's). It needs the `[firstmate]` settings in `config.toml`; the first four have no
built-in default, and a launch that needs one that is unset exits 1 and names it:

| Setting | Used for |
|---|---|
| `project` | the repository every chief launches into, whatever the cwd; `-p` may name it but no other project |
| `session_name` | the session-name segment that marks a chief: `ai c <session_name>[-N]` is the chief launch itself |
| `retired_session_names` | optional: segments that marked a chief before `session_name`; a chief registered under one still attaches and is told to `ai migrate-session` when relaunched, and a new session named with one is refused |
| `instance_key_prefix` | the registry's `chief_instance_key`, written as `<instance_key_prefix>/<machine-key>` |
| `homes_dir` | the directory of per-machine chief homes, relative to `$XDG_STATE_HOME` unless absolute or `~`; not needed with `-H` |

- `-k`/`--machine-key KEY` — machine key naming the chief home (default `$AI_MACHINE_ID`, else
  the one seeded home under `homes_dir`).
- `-H`/`--fm-home DIR` — an explicit chief home.
- `-R` — run the chief on the remote machine; the dispatching machine reads only `project` and
  `session_name`, and the remote `ai` resolves and registers everything else.
- `-N`/`--name NAME` — the chief named NAME (`<session_name>-NAME`), carried to the remote
  machine with `-R`; a different running chief is refused, never attached to.

Both `-k` and `-H` are refused without `-F`/`--firstmate` or `ai c -F`. The full behaviour (attach,
resume, create, one chief per machine) is in the README's "Firstmate session" section.

### ai ls

```bash
ai ls [--all]
```

Interactive tmux session picker using fzf. Shows `ai-cli` sessions by default (matching `_AI_SESSION_RE`). `--all` shows all tmux sessions.

- If fzf is available: launches interactive picker → attaches to selected session via `os.execvp`
- If fzf is absent and `apt` is available: installs fzf automatically, then launches picker
- If fzf is unavailable: prints a numbered list with project name and age, followed by `ai attach <name>` hint

Display columns: session name, age (e.g. `5m`, `2h`, `3d`). Sorted by most-recently-active first.

### ai attach

```bash
ai attach <session-name>
```

Thin wrapper: validates the session exists, then replaces the current process with `tmux attach-session -t <name>` via `os.execvp`.

Exits with error if no session named `<session-name>` exists.

### ai sessions

Use `ai set-restart` to set a session's restart overrides and `ai explain-restart` to inspect its
effective settings and decision history. See the [session restart guide](../session-restart.md).

```bash
ai sessions [list] [-a] [-t STATUSES] [-c CLIENTS] [-H GLOBS] [-n GLOBS] [-F EXPR]
            [-S host|group|fleet] [-C KEYS] [-g host|status|relaunch|client|none] [-s KEYS] [-j]
```

Bare `ai sessions` runs `ai sessions list` with the `[sessions_list]` defaults. It prints one table
with the columns `HOST`, `CLIENT`, `SESSION`, `STATUS`, `CAUSE`, `CHANGED` and `RELAUNCH`, grouped by
host with this host first, and sorted by status (`running`, `relaunched`, `stale`, `unknown`,
`exited`) and then by name. Every session in scope is listed, active and inactive, including the
canonical registry's stopped sessions, unless a filter narrows it. A record from an earlier boot
of this host that still says `running`, but whose tmux session and processes are both gone, shows
as `stale` with cause `host_reboot`; the record itself is not rewritten, so the boot relaunch keeps
its evidence. The proof is the one the migration preflight uses, and a row whose liveness cannot
be proved still shows `running`. `CLIENT` is `Claude Code`, `Codex`, `Antigravity` or `Pi`, from
the session name's prefix. `CHANGED` is the time of the session's last run-state change; a policy
change does not move it. `RELAUNCH` is the boot relaunch policy (`auto`, `always` or `never`).

Filters keep the rows that match every filter given. Each flag repeats or takes comma-separated
values, which are ORed:

- `-t/--status` takes `running`, `relaunched`, `stale`, `unknown`, `exited`, `stopped`, `remote`,
  or the groups `active` (running or relaunched) and `inactive` (everything else).
- `-c/--client` takes `claude-code` (`claude`, `cc`), `codex` (`cx`), `antigravity` (`agy`) or
  `pi`, or the column text.
- `-H/--host` and `-n/--name` take an ID or name, or a glob such as `c-myproject-*`.
- `-F/--sql-filter` takes the body of an SQL `WHERE` clause over `host`, `client`, `name` (or
  `session`), `status`, `cause`, `changed` and `relaunch`, with `=`, `!=`, `<>`, `<`, `<=`, `>`,
  `>=`, `IN (...)`, `LIKE` (`%` and `_`, with an optional one-character `ESCAPE`), `NOT`, `AND`,
  `OR` and parentheses. Comparison is case-insensitive; `active`, `inactive` and the client
  aliases work as in the flags, for `=`, `IN` and `LIKE` alike (`status LIKE 'active'`,
  `client LIKE 'cx'`); `status` and `client` take no ordering comparison. A malformed expression
  is refused naming its position. The [design](../designs/sessions-list-filters-and-columns.md)
  has the grammar.

```bash
ai sessions list -t active -c codex,agy
ai sessions list -F "client IN ('codex', 'agy') AND status = 'inactive'"
ai sessions list -F "changed >= '2026-01-01' AND name LIKE 'c-myproject-%'"
ai sessions list -F "name LIKE 'p!_%' ESCAPE '!'"
```

- `-C/--columns` sets exactly the displayed columns and their order, from `host`, `client`,
  `name`, `status`, `cause`, `changed` and `relaunch`. Rows stay grouped: a shown grouping
  column names its group on the group's first row, and a grouping column left out of the list
  gives each group a title row such as `HOST: host-a` instead.
- On a terminal narrower than the table, the columns split into blocks printed one under another,
  the way pandas prints a wide DataFrame: every block holds `SESSION` (or the first column when
  `SESSION` is not shown), each later block starts with it, and every header but the last ends
  in ` \`. On a pipe the table stays one block, so each row stays one line.

- `-S/--scope` requests `host`, `group`, or `fleet`, within the profile's visibility limit.
  Local rows come from the live registry. Other hosts' rows come from snapshots, timestamped
  copies of their session records. Each host writes its snapshot with `ai sessions publish` to
  `[session_relaunch.publish] repo`. A missing snapshot or changed publication ID publishes on
  the next call or timer tick, regardless of the dirty state and debounce window. The reader
  fetches with a 15-second bound and prints each
  snapshot's time under the table. A missing group snapshot produces a hint to publish it.
- `-g/--group-by` and `-s/--sort-by` choose the grouping column (`client` included) and a
  comma-separated list of sort keys (`status`, `name`, `changed` newest first, `host` this host
  first, `relaunch`, `client`, `cause`), each optionally `KEY:asc` or `KEY:desc`.
- `-a/--all` drops the `[sessions_list]` filter for one call; the filter flags on the same
  command line still apply.
- `-j/--json` prints this host's registry records, each with `earlier_boot_gone` (`true` for a
  row the table shows as `stale`, whose `run_state` stays `running`); it ignores `-a`, `-g` and
  `-s`, and refuses `-S group`, `-S fleet`, the filter flags and `-C`. `relaunch_set_by` and
  `relaunch_changed_at` are in the registry file itself ([fields](../iterm2-persistence.md)).

The defaults live in `[sessions_list]` in `config.toml`. A flag overrides the corresponding
default within the machine profile's limit; `-F` replaces `filter`.

```toml
[sessions_list]
group_by = "host"
sort_by = ["status", "name"]
scope = "group"
group_host = ""  # fallback member ID or alias, otherwise the default remote machine
columns = ["host", "client", "name", "status", "cause", "changed", "relaunch"]
filter = ""       # an SQL WHERE body; "status = 'active'" lists running sessions only
```

The `show_all` key is retired. A `config.toml` written before this change still says
`show_all = false`; the list ignores it, prints one warning naming its replacement, and lists
every session. Delete the line, or set `filter = "status = 'active'"` to keep a running-only
default.

Set `[machine] profile_class = "personal"` and set `session_group_members = ["host-a", "host-b"]`
on both hosts to list the group in both directions. These are publication host IDs. If a group
entry or the default remote machine uses an SSH alias, set its `[remote.machines.<alias>] host_id`
to the ID used to publish its snapshot. Former host IDs in the fleet registry resolve to the
current host, and the list can show its former snapshot while it awaits a new one.
Personal profiles default to `group` and can restrict the
scope to `host` or explicitly permit `fleet` with `[machine] sessions_list_scope`. Work, client,
and unclassified profiles always use `host`. When the profile narrows a scope set by `-S/--scope` or
`[sessions_list] scope`, the list ends with one line naming the reason and the key to set. The
retired `pair_host` key is refused with a message naming its replacement, `group_host`.

[docs/reference/sessions-list-defaults.toml](../reference/sessions-list-defaults.toml) documents
each key.

### ai sessions policy

```bash
ai sessions policy <slug> <auto|never|always>
ai sessions repair-policy [-d]
```

`ai sessions policy` sets a local session's boot relaunch policy as its owner's choice: it writes
`relaunch`, `relaunch_set_by = "owner"` and `relaunch_changed_at`, and queues publication. It does
not touch `changed_at`, so `ai sessions list` keeps showing the last run-state change under
`CHANGED`. No launch, enrolment or recovery replaces an owner's policy. Without one, a registered
session gets `auto` with `relaunch_set_by = "default"`. Exiting or stopping a session records its exit cause and never
changes its policy; a `manual_exit` or `unknown` cause keeps it down at boot whatever the policy.

`ai sessions repair-policy` is a one-time repair for records written by older releases, which gave
every enrolled or recovered session `never` without recording who chose it. It sets each local,
non-probe record of this host whose policy is `never` and has no `relaunch_set_by` to `auto` with
`relaunch_set_by = "default"`, and prints one line per record. `-d/--dry-run` prints the same lines
and writes nothing. A second run changes nothing. A `never` set by hand before the
`relaunch_set_by` field existed looks the same as the old default and is repaired too; set it
again with `ai sessions policy <slug> never`.

### ai reconnect

```bash
ai reconnect [session_numbers...]
```

Lists remote tmux sessions (sessions starting with `c-r-`) on the configured remote host via SSH and prints the `ai c N -R` commands to reconnect to each.

- No args: all remote sessions
- `ai reconnect 1 3`: only sessions ending in `-1` or `-3`

Reads `[remote] host` and `[remote] user` from `~/.config/ai-cli/config.toml`.

### ai ssh

```bash
ai ssh [alias]
```

Opens an interactive SSH shell on a configured `[remote.machines.<alias>]` host. Without an alias, uses `[remote] default` (or the sole configured alias).

---

## Daemon Commands

### ai memory watch

```bash
ai memory watch
```

Starts the memory file watcher daemon. Watches `~/.claude/` for write activity and publishes `dream.started` / `dream.completed` events to NATS JetStream. Used to coordinate sync pausing during active memory writes.

Acquires PID file `memory-watch` — only one instance runs at a time. It stops on its own once that PID file is removed or names another process, for example when the home it was started for is deleted.

### ai telemetry writer

```bash
ai telemetry writer
```

Starts the telemetry writer daemon. Subscribes to NATS subject `telemetry.action.*` (durable consumer) and persists events to a local SQLite database at `~/.local/state/ai-cli/telemetry.db`.

Acquires PID file `telemetry-writer`.

### ai notifications

```bash
ai notifications list
ai notifications log [-n N] [-s SINCE] [-S/--source SRC] [-F/--failed]
```

`list` prints configured channels (Discord, OS fallback) and whether their credentials are present. `log` shows delivery history from the `notification_log` table in `~/.local/state/ai-cli/quota.db`. Filters: `--last N`, `--since 2h|30m|1d|yesterday|ISO`, `--from`/`--to` date range, `--source` (e.g. `quota-watch`), `--failed` for rows with at least one failed channel.

---

## ai sync

```bash
ai sync push [-m|--memories-only] [-n|--dry-run] [-v|--verbose] [-f|--force]
ai sync pull [-m|--memories-only] [-n|--dry-run] [-v|--verbose] [-f|--force] [-p|--prefer-remote]
ai sync conflicts
ai sync resolve [-n|--dry-run] [-v|--verbose]
ai sync watch [-a|--auto] [-v|--verbose]
ai sync cleanup [-n|--dry-run] [-v|--verbose]
ai sync repair-worktree <project> <worktree> [-n|--dry-run] [-v|--verbose]
```

Bidirectional sync of Claude Code session data between local and remote host.

**Scope — what `ai sync` handles:**
- `~/.claude/projects/` — per-project JSONL conversation files and memory files
- `~/.claude/history.jsonl` — prompt history (translated for cross-machine path differences)

**Out of scope — what `ai sync` does NOT handle:**
- Git-tracked files (config, hooks, scripts) — use `git pull/push` in the relevant repo

This boundary exists because `ai sync` is for CC session migration (conversations, memories, history) — not for config management. Files tracked in git are authoritative in git; syncing them outside git creates conflicts and dirty working trees.

- `pull` — fetch remote state to local staging, apply to `~/.claude/`
- `push` — package local state and push to remote. Before committing, fetches origin and checks whether remote has newer versions of any files being modified. Aborts with an error listing the affected files if so — run `ai sync pull` first. Use `--force` / `-f` to bypass.
- `watch` — long-running listener: runs `ai sync pull --force` each time another machine asks for a pull over NATS. A session launch starts it with `--auto`, which exits at once when `[sync] auto_watch` is off. It holds PID file `sync-watch` and stops on its own once that file is removed or names another process.

Each action's options: [CLI reference](../reference/cli.md#ai-sync).

---

## ai ws

```bash
ai ws pull [--workspace PATH] [--remote] [--dry-run] [--verbose]
ai ws pull -w PATH
ai ws pull -r
ai ws pull -d
ai ws pull -v
```

Pull/rebase all repos and their worktrees listed in a VS Code `.code-workspace` file in one command.

**Primary use case:** after arriving at the Mac from Hetzner work, sync all repos without clicking each Source Control sync button.

**Behaviour:**

- Clean main tree → `git pull --rebase`
- Dirty main tree → `git stash push`, pull, `git stash pop` (logged with `⚠`)
- Clean worktrees → pulled
- Dirty worktrees → skipped (`↷`), never stashed — active sessions may have uncommitted work
- Non-existent or non-git folders → silently skipped or warned

Options: [`ai ws pull` in the CLI reference](../reference/cli.md#ai-ws-pull).

**Config** (`~/.config/ai-cli-utils/config.toml`):

```toml
[workspace]
local_path = "~/projects/myproject/core-cli-local.code-workspace"
remote_path = "~/projects/myproject/core-cli-remote.code-workspace"
```

Default falls back to `core-cli-local.code-workspace` if not configured.

**Example output:**

```text
Workspace: ~/projects/myproject/core-cli-local.code-workspace (13 repos)

  ✓  myproject          main
  ✓  companion            main   +  .worktrees/session-1   .worktrees/session-2
  ⚠  core-cli         main  (stashed+pulled)
  ✓  ai-cli-utils    main
  ↷  ai-cli-utils/ai-cli-1  (dirty, skipped)

Done: 11 pulled, 1 stashed+pulled, 1 skipped (dirty)
```

---

## Utility Commands

### Copier update environments

In an isolated update, Git submodules are initialized recursively before dependencies are installed. A Python project at the root with `pyproject.toml` and `uv.lock` is prepared with `uv sync --frozen --all-extras --dev`, and when the root has one, directories below it are not synced (a nested directory such as a template tree may name a path dependency that only exists after an export). Without a root Python project, each directory one level below that has both files is prepared the same way; when there is exactly one, its environment is created at the worktree root so root-level hooks can find it. JavaScript projects at the root or one directory below with `package.json` and a supported lockfile receive their corresponding frozen install. After dependency installs, the same package manager runs any declared `e2e:install` script once in its package directory. This covers the project package and workspaces declared by literal paths or `dir/*` patterns. A failed script stops the update before commit or push. Projects with other layouts or additional tool requirements must provide those separately.

### Removed ai gemini command

`ai gemini`, `src/ai_cli/gemini.py`, and `src/ai_cli/research.py` were removed in v0.7.0. The command no longer has a replacement in this package. Use `ai g` to launch an installed Antigravity (`agy`) CLI in a managed tmux session.

The historical implementation used API-key fallback, research-depth orchestration, and JSONL logging. Those behaviors and their configuration options are no longer provided by `ai-cli-utils`. This note preserves the removal context; the release history records the complete retired interface.

### ai cc-usage

```bash
ai cc-usage push [-d/--dry-run]
ai cc-usage status
```

Scan Claude Code session JSONL files and push per-call token usage events to a configured REST API backend.

**`push`** scans `~/.claude/projects/` for assistant message entries not yet pushed (tracked by a cursor file), and POSTs them in batches of 500 to `/api/v1/usage/cc/ingest`. On success, the cursor is advanced so subsequent runs only send new events. `--dry-run` / `-d` scans and counts without pushing or advancing the cursor.

**`status`** prints the number of sessions tracked by the cursor and the timestamp of the last successful push.

**Config** (`~/.config/ai-cli-utils/config.toml`):

```toml
[core-cli]
api_url = "https://your-backend-host"
api_key  = "hw-api-..."
```

Both `api_url` and `api_key` must be set for `push` to run.

**State file:** `~/.local/state/ai-cli-utils/cc-usage-cursor.json` — maps session UUID → last pushed `occurred_at` ISO timestamp.

---

### ai layout

```bash
ai layout list
ai layout validate <name>
ai layout profiles <name>
ai layout <name>
```

`list`, `validate` and `profiles` are reserved; any other first argument is a layout name.

YAML-driven iTerm2 window/tab/pane layout system. Layout files live at `~/.config/iterm2/layouts/<name>.yaml`.

- `list` — list available layout files, showing tab names and description for each
- `validate <name>` — validate YAML schema without applying (exits 0 on success, 1 on error)
- `profiles <name>` — regenerate Dynamic Profile JSON files for all tabs in the layout without rebuilding the window (useful after color or icon changes)
- `<name>` — apply a layout: generates Dynamic Profiles, then launches a new iTerm2 window via the Python API with tabs and pane splits as defined

Layout YAML schema supports nested pane splits (vertical/horizontal), per-tab base profiles, tab colors, icon color overrides, and arbitrary startup commands per pane. See `docs/designs/iterm2-layout-system.md`.

### ai color

```bash
ai color <palette-name|#hex>
```

Ad hoc reassignment of the current session's iTerm2 tab color. Takes a palette color name (e.g., `purple`, `teal`) or a hex value (e.g., `#5e35b1`). Updates the tab color immediately via `SetColors` escape sequence and rewrites the session's Dynamic Profile JSON.

### ai iterm2 sessions

```bash
ai iterm2 sessions [-p|--prune [-P|--probe-remote]] [-r|--refresh] [-j|--json]
```

Lists the sessions `ai c` has recorded, local and remote, with the iTerm2 window, tab and pane each was last seen in. `--prune` removes records whose session is proved gone (`--probe-remote` also asks each remote host over ssh), `--refresh` re-reads every position in one AppleScript pass (macOS), and `--json` prints the registry as stored. The registry, its lifecycle and the `[iterm2.persistence]` switches are described in [iTerm2 session persistence](../iterm2-persistence.md).

### ai iterm2 restore

```bash
ai iterm2 restore [-s|--startup] [-d|--dry-run] [-o|--only local|remote] [-a|--arrangement NAME]
```

Re-attaches the recorded sessions after an iTerm2 restart (macOS). It opens the saved arrangement on demand, then types each session's `ai` command into its recorded pane when that pane is an idle shell (it never opens a tab or window, and at startup relaunches nothing when any session survived the restart), and prints one `restored`, `skipped` or `dead` line per session. `--dry-run` prints the plan and changes nothing; `--startup` is the form iTerm2's startup hook runs. Off unless `[iterm2.persistence.restore] enabled = true`; see [Restore](../iterm2-persistence.md#restore-ai-iterm2-restore).

### ai watch-vpn

```bash
ai watch-vpn
```

Internal entry point for the Circus-managed VPN state watcher. **Not intended for direct human invocation** — started and stopped automatically by `ai c -R` sessions.

Polls `_is_vpn_active()` every `remote.vpn_poll_interval` seconds (default: 3). On state change, waits 2 seconds (debounce) and re-checks. If the change is confirmed, publishes `{"vpn": bool, "ts": ...}` to NATS subject `vpn.state.changed`. All active `ai c -R` transport loops subscribe to this subject and switch between mosh and SSH accordingly.

**Transport selection logic (mosh-first):**
1. VPN active → SSH (direct IP via `[remote] vpn_host`)
2. VPN inactive → mosh (Tailscale/LAN IP via `[remote] host`)
3. Mosh fails in under 60s with non-zero exit → check if Tailscale is reachable:
   - **Tailscale unreachable (macOS):** launches `Tailscale.app`, polls for 20s until reachable, then retries mosh
   - **Tailscale still unreachable or non-macOS:** falls back to SSH
4. VPN detected after mosh starts (NATS event or direct poll) → terminate mosh, switch to SSH

Logs VPN transitions to `~/.local/state/ai-cli-utils/vpn-transitions.log` (JSONL).

**Connection durability.** On the `transport = "ssh"` path a dropped link no
longer ends the session. The remote side runs under `tmux`, so a drop leaves it detached and
intact — `ai c -R` reattaches, bounded by `[remote] reconnect_attempts` (default 10) with
`reconnect_backoff` seconds before the first retry, doubling to a 30s cap. A clean exit (ssh
0) or an interrupt (130) is treated as *you* ending the session and is never reconnected;
anything else, 255 above all, is a transport failure. mosh needs none of this: it survives a
dropped link and a roaming address by design.

The budget bounds **one outage**, not the session's lifetime. A connection
that stayed up for `[remote] reconnect_stable_seconds` (default 300) was working, so the drop
that ends it starts a fresh budget and a fresh backoff. Before this, a session that had
reattached cleanly nine times over several days gave up on its tenth brief blip, while its
remote tmux session and agent kept running. However the runner ends (`clean_exit`,
`interrupted`, `gave_up`), it writes the verdict, last ssh exit code, failed-attempt count,
total drops, credential-fault count, the resolved `cause` (`transport` or `auth`) and
`last_error` (the last lines ssh or its `ProxyCommand` printed to stderr) to
`~/.local/state/ai-cli-utils/transport-outcomes/<session>.json`, and that record is kept
after the launcher exits. One file therefore holds both the launcher's exit 255 and the
`ProxyCommand`'s reason for it.

The record also names the launcher that wrote it: `pid`, `launched_at`, `code_commit` (the
`ai update` commit it started on) and `code_version`. It is rewritten at every drop with the
verdict `reconnecting` (or `awaiting_auth` during a credential outage), so listing
`transport-outcomes/` shows how close each running launcher is to giving up, not only how
the finished ones ended. Each drop notice says how long the connection had held (`Connection
lost (ssh exit 255) after 4h02m connected`), which separates a fresh drop after a working
connection from one more failure in a flapping outage.

**A running launcher keeps the code it started with.** `ai update` replaces the installed
code, but a launcher that has been reattaching for days still runs what it imported at
launch, including an older reconnect ladder. When the installed commit has moved past the
loaded one, the next drop warns once per update, naming both commits. Reattaching with the
same command loads the new code and costs nothing, because the remote session keeps running.

**A credential outage is not a dropped link.** An expired SSO token behind a
`ProxyCommand` fails as fast as a dead host and with the same exit 255, so ten quick
attempts used to run out in minutes while the token stayed expired. ssh's stderr is now
relayed live and also read: an attempt whose stderr matches `[remote]
reconnect_auth_patterns` (by default expired tokens, a failed SSO refresh and
`Permission denied (`) does not spend `reconnect_attempts`. Instead it asks you to
re-authenticate and retries on a 30s backoff doubling to 15 minutes, for up to `[remote]
reconnect_auth_wait_seconds` (default 14400, four hours) of continuous credential failure,
then reattaches by itself once a login succeeds.

**A local network outage is not a dropped link either.** When this machine's own network is
down, every attempt fails at once with `Network is unreachable`, `No route to host`, `Could
not resolve hostname` or a connect timeout. After a laptop wakes, wifi or VPN can take
longer to return than the whole attempt budget lasts. An attempt whose stderr matches
`[remote] reconnect_network_patterns` does not spend `reconnect_attempts`. It retries on a
5s backoff doubling to 60s for up to `[remote] reconnect_network_wait_seconds` (default
14400) of continuous network failure, then reattaches by itself. While it waits, the outcome
record reads verdict `awaiting_network`, cause `network`. When the wait runs out it says so
under `network-wait:` and leaves verdict `gave_up`, cause `network`.

**A client host that kills or starves its own ssh is not a dropped link either.** On a
machine loaded far past its core count, ssh children can die by a signal (the runner sees
exit -9 for SIGKILL) and new attempts time out during banner exchange, while the remote
session keeps running. An attempt killed by a signal, or whose stderr matches `[remote]
reconnect_local_patterns` (by default `timed out during banner exchange`), does not spend
`reconnect_attempts`. It says which of the two happened and, when the 1-minute load is at
least twice the core count, that this machine is overloaded. It retries on a jittered 5s
backoff doubling to 60s for up to `[remote] reconnect_local_wait_seconds` (default 14400),
then reattaches by itself. While it waits, the outcome record reads verdict
`awaiting_local`, cause `local`; when the wait runs out it says so under `local-wait:`.
These patterns are checked before the credential and network patterns.

**A remote launch that refuses is not a dropped link.** When the remote `ai`
refuses to launch (a chief home it cannot find, a session that must be migrated first), it
exits 78 rather than 1. ssh relays that status, and the ladder stops on it with one message
under the remote's own reason, verdict `refused`, cause `remote_launch`, instead of
retrying the same refusal `reconnect_attempts` times.

Among transport faults it stays deliberately indifferent to *why* the link dropped, because
from the client side an intermediary's idle timeout, its absolute session cap and a real
network failure are not distinguishable — reattaching covers all three.

The interactive session also sets `ServerAliveInterval` (default 30s) and
`ServerAliveCountMax` (default 3), configurable as `[remote] server_alive_interval` and
`server_alive_count_max`. That is **hardening, not the fix** for the above: it makes
behaviour independent of whatever `~/.ssh/config` a machine carries, and stops an idle
session being collected by a NAT or firewall that reaps silent flows. On the setup that
produced the original report, `ssh -G` showed those options were *already* in effect, so a
missing keepalive was not the cause there. The effective give-up time is
`interval × count_max`.

**Terminal restore on exit.** Both transports restore the local terminal when a session
ends, however it ended. A remote `tmux` or agent enables mouse reporting, bracketed paste,
focus reporting and an extended key mode, and clears them only on its own clean exit — so a
dropped connection used to leave them set locally, at which point mouse movement arrives in
your shell as literal text like `35;66;6M` (an SGR mouse report) and the only fix was
killing the terminal. The mosh path restores in the transport loop's `finally`; the pure-SSH
path appends the restore to its own `zsh -c` command line, because that path `exec`s and no
Python cleanup survives it.

### ai cdp

```bash
ai cdp start [-p|--port N] [-P|--profile NAME] [-I|--no-incognito] [-t|--tunnel] [-L|--forward]
ai cdp stop  [-p|--port N] [-P|--profile NAME] [-t|--tunnel]
ai cdp status [-p|--port N] [-P|--profile NAME]
```

Launches and manages a Chrome, Chromium or Microsoft Edge instance with the Chrome DevTools
Protocol (CDP) remote debugging endpoint exposed. Useful for attaching Playwright,
agent-browser, or any CDP-capable tool to a browser session without managing browser flags
manually. Edge is supported because some managed endpoints ship Edge and no Chrome; being
Chromium-derived it takes the same flags and is found by the same port scan, so nothing
downstream distinguishes them.

- `start` launches Chrome in the background with the selected user-data directory and port.
  Use `-I`/`--no-incognito` to keep sign-ins across browser restarts. If another process
  holds the requested port, use the port reported by `start` in subsequent commands.
  - `-t`/`--tunnel` — also starts an SSH tunnel for the CDP port after Chrome launches.
    Defaults to a **reverse tunnel** (`-R`) so remote machines can reach the local Chrome
    via `localhost:<port>`. Pass `-L`/`--forward` to use a forward tunnel instead.
- `stop` terminates the registered browser and removes its PID and launch attestation.
  Omit `--port` to use the configured default. Pass `-t`/`--tunnel` to also stop the SSH
  tunnel on that port.
- `status` lists registered processes for the selected profile and removes stale records.
  Pass `--port` to check a specific port. Omit `--profile` to list the default profile's processes.

Profile names accept ASCII letters, digits, underscores, and hyphens. Names are case-insensitive.
If `[cdp].profile_dir` ends in `automation`, `--profile account-2` uses the sibling directory
`automation-account-2` and keeps its own process records. Use a different port for each
running profile.

```bash
ai cdp start --profile account-2 --port 9333 --no-incognito
ai cdp status --profile account-2
ai cdp stop --profile account-2 --port 9333
```

See the reference for [`ai cdp start`](../reference/cli.md#ai-cdp-start),
[`ai cdp status`](../reference/cli.md#ai-cdp-status), and [`ai cdp stop`](../reference/cli.md#ai-cdp-stop).

**Config (`[cdp]` section in `config.toml`):**

```toml
[cdp]
# binary_path = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
# profile_dir = "~/.local/share/ai-cli-utils/chrome-profiles/automation"
# port = 9222
# wm_class = "cdp-chrome"
```

On Linux, `wm_class` sets the browser window class and Wayland app ID. It defaults to
`cdp-chrome`. Match it to your desktop launcher's `StartupWMClass` to group the window
under that launcher in the dock.

Browser binary auto-detected in this order: `binary_path` config key → well-known
macOS/Linux/Windows paths → `shutil.which` across common executable names. Within the
well-known paths the order is **Chrome, then Chromium, then Microsoft Edge**, so a machine
carrying Chrome keeps resolving to it; Edge is only chosen when neither Chrome nor Chromium
is present.

Every launch also passes **`--remote-allow-origins=*`**. Chromium and Edge 111+ reject a
DevTools WebSocket handshake whose `Origin` header is not explicitly allowed, and the
rejection presents as a **hang rather than an error**, so a client that sends an `Origin`
gets no diagnostic at all. The wildcard is bounded by the port: `--remote-debugging-port`
binds loopback only, so reaching the endpoint already requires local access.

### ai tunnel

```bash
ai tunnel start <local-port> [remote-port] [--forward]
ai tunnel stop <port>
ai tunnel status
```

Persistent SSH reverse tunnel backed by autossh. Automatically reconnects on network drop or broken pipe.

- `start` — launches `autossh -M 0 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -N -R {remote}:localhost:{local} {user}@{host}`. Writes PID to `~/.local/state/ai-cli/tunnel-{port}.pid`.
- `--forward` — use `-L` (forward) instead of `-R` (reverse, default).
- `remote-port` — defaults to `local-port` if omitted.
- `stop` — sends SIGTERM, removes PID file. Silent if not running.
- `status` — lists alive/dead tunnels, cleans stale PID files.

Requires `autossh` (`brew install autossh` / `apt install autossh`). Reads host/user from `[remote]` config section.

### ai copier-update

`ai copier-update` serializes its Copier calls using `copier-mirror.lock` alongside the Git
mirrors in the Copier cache. The lock follows `COPIER_CACHE_DIR` when set. The command reports
when it has to wait and fails the project if the lock is still held after 900 seconds. Set
`AI_CLI_COPIER_MIRROR_LOCK_TIMEOUT` to change the wait limit in seconds.

Each run reads `config/canonical-readme-sync.toml` from the fleet's canonical source repository
under the configured projects directory. Set `canonical_source_repo` in `[copier_update]` in
`config.toml` to override the packaged default. When updating the source repository, both isolated
and direct updates skip the files that the template mirrors from that repository. The per-project
line lists the skipped paths and the reason. Other projects still receive the template copies. If
the command cannot read the mapping, `ai copier-update` prints one warning and continues without
mirror exclusions.

Isolated updates normally push to `main`. If the fleet project registry lists `main` in
`gated_branches`, the command goes straight to the pull request route. It does the same when
the repository's own `.mergify.yml` on `main` defines a merge queue (`merge_queue` or
`queue_rules`), because a direct push skips the queue's merge conditions and restarts every
queued pull request. It also takes that route when Git reports `worktree push refused` during
a push to `main`.

The pull request route uses `copier-update/<short-template-sha>` as the head branch and
targets `main`. It reports an existing open pull request for that head, or uses `gh` to
open one. If the remote branch already exists, the command reuses it. The run summary shows
the pull request number and URL. A pending pull request counts as success.

With publishing enabled, the command checks GitHub for archived repositories before preparing
updates. If the host explicitly rejects publication because a repository is archived or read-only,
a clean temporary checkout is removed and the project counts as skipped. Skipped projects appear
in the summary and contribute zero failures. Other pull request publication failures go through
recovery, which saves a verified backup anchor, files a recovery issue, and returns a nonzero exit code.

A project with no `.beads/` of its own, because its work is tracked in another repository's
store, never gets a store created. When its entry in the fleet project registry
(`config/fleet-projects.toml`) names that store with `beads_store`, and the store repository is
checked out beside the project, the command files the issue there with
`bd-new --repo <store repository>`. An entry that also sets `beads_store_prefix` adds
`--store <prefix>`, so the issue lands in that sub-store (for example `DG` for
`<store repository>/dg`). With no registry entry, or no checkout of the named repository, the
command keeps the issue body under the project's Git directory (`.git/copier-update-recovery/`)
and prints the `bd-new` command that files it, with `STORE_REPO` standing for the repository
whose store tracks that work. The run still reports the conflict, parity or push failure with
its backup anchor.

### ai update

```bash
ai update [--force]
```

Reinstalls `ai-cli-utils` from source. Bumps the version to `{base}.post{timestamp}` so uv sees it as a new package, runs `uv tool install --force`, then restores `pyproject.toml`.

- `--force` — additionally passes `--reinstall` to reinstall all dependencies (not just ai-cli-utils). Use for corrupt-environment recovery.
- `deploy` is kept as an alias for backward compatibility.
- On Mac (`AI_HOST=mac`): runs `git pull --rebase` first.

### ai setup

```bash
ai setup
```

Detects the runtime environment and configures the Claude Code session config (`CLAUDE.md`) accordingly.

- **Managed platform detected** (`~/projects/CLAUDE.md` exists): confirms `CLAUDE.md` (lean version) is correct — the shared AI orchestration rules are inherited from `~/projects/CLAUDE.md`. No file changes made.
- **Standalone install**: copies `CLAUDE-full.md` → `CLAUDE.md` (standalone config with all rules), then runs `git update-index --assume-unchanged CLAUDE.md` so the swap doesn't show as a local modification.

Run once after cloning or installing. Safe to re-run at any time.

### ai ps

```bash
ai ps [-r|--refresh]
ai ps clean [-f|--force]
ai ps cron
```

Process hygiene inspector. `ai ps` lists every ai-cli-related process on this machine and the configured remote host with an orphan score and a verdict, and only reads.

**Scoring:** each process is assigned a score based on tmux session presence, PID file state, and age. Higher score = more suspect. A score of 80 or more is orphaned; 40 to 79 is suspect.

- `ai ps -r` re-checks the remote host over SSH instead of using the cached result.
- `ai ps clean` kills orphaned processes after a confirmation prompt; `-f` also kills suspect ones and skips the prompt.
- `ai ps cron` is the non-destructive maintenance a session launch runs: it removes stale transport files and refreshes the remote cache, and never kills a process.

### ai upgrade

```bash
ai upgrade
```

Upgrades the installed `ai-cli-utils` tool with `uv tool upgrade ai-cli-utils`. To install from a source tree, use `ai update`, which installs into the running tool environment.

---

## Internal Commands

```bash
ai internal <action> [args...]  # docs-example: skip
```

Used by hooks and scripts — not for direct human use.

| Action | Args | Purpose |
|--------|------|---------|
| `start` | `engine ai_name uuid` | Record session start event |
| `stop` | `session_id` | Record session stop event |
| `cleanup-worktree` | `path` | Remove stale worktree |
| `send-message` | `session_id msg` | Send message to session via NATS |
| `notify` | `session_id event_type` | Publish session notification |
| `publish` | `subject payload` | Raw NATS publish |
| `publish-event` | `session_id event_type` | Publish fleet event |
| `publish-heartbeat` | `session_id json` | Publish worker heartbeat |
| `publish-session-event` | `session_id verb` | Publish session started/stopped |
| `cleanup-session-files` | `ai_name` | Remove session-specific icon PNG and Dynamic Profile JSON; called by EXIT trap on session end |
