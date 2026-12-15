---
title: Architecture
category: designs
tags: [architecture, overview, session-management]
status: current
source: repository
---

# Architecture

`ai-cli-utils` installs one command, `ai`. Its main job is to start an AI coding agent (Claude Code, Antigravity `agy`, Pi or Codex) inside a tmux session, in a git worktree of its own, and to resume or restart that session later, on this machine or on a remote one. Everything else in the package supports that job: session names, a registry of live sessions, cross-machine sync, notifications, quota tracking and installation.

This page describes how the code is laid out and how the parts connect. The design record, [designs/architecture.md](designs/architecture.md), has a one-row description of every module, the key data types and the design decisions. For what each command does and every option it takes, read the [README](../README.md) and the generated [CLI reference](reference/cli.md). The diagrams below are Mermaid, which GitHub renders in place; rendered copies are in [images/architecture](images/architecture/).

## Overview

```mermaid
flowchart TB
    user([User or terminal]) --> cli["ai CLI<br/>main.py"]
    cli --> launchCmds["Launch commands<br/>ai c, g, p, cx"]
    cli --> mgmtCmds["Session commands<br/>sessions, names, migrate, retire"]
    cli --> toolCmds["Tool commands<br/>sync, tunnel, quota, update"]
    launchCmds --> launch["Session launch<br/>session_launch/"]
    launch --> wt["Worktrees and git<br/>session.py, git_repair.py"]
    launch --> names["Session names<br/>name_registry.py"]
    launch --> reg["Session registry and run state<br/>session_registry.py"]
    mgmtCmds --> reg
    launch --> sup["Session supervisor script<br/>session_script.py"]
    sup --> tmux[[tmux]]
    sup --> agents[["Agent CLIs<br/>claude, agy, pi, codex"]]
    wt --> git[[git]]
    launch --> remote[["ssh or mosh<br/>to a remote host"]]
    toolCmds --> bus[["Event bus<br/>NATS or local SQLite"]]
```

The `ai` entry point ([`main.py`](../src/ai_cli/main.py), `cli()`) has two paths:

- `ai internal ...` is a fast path for machine-to-machine calls. The generated session scripts and hooks run it many times per session, so it skips Click and dispatches straight from [`internal_dispatch.py`](../src/ai_cli/internal_dispatch.py) through the action table in [`internal_actions.py`](../src/ai_cli/internal_actions.py).
- Every other command goes through one Click group. `main.py` declares most commands itself and adds the `sessions` group from [`session_commands.py`](../src/ai_cli/session_commands.py) and the session-name commands from [`name_commands.py`](../src/ai_cli/name_commands.py). The launch commands `ai c`, `ai g`, `ai p` and `ai cx` share one set of options and one dispatcher in [`session_cli/command.py`](../src/ai_cli/session_cli/command.py).

[`config.py`](../src/ai_cli/config.py) is the foundation module: it imports no other `ai_cli` module and every other module may import it. All terminal output goes through [`output.py`](../src/ai_cli/output.py).

## The main flow: `ai c NAME`

`ai c NAME` starts a Claude Code session called NAME, or attaches to it when its tmux session is already running. `ai g`, `ai p` and `ai cx` run the same flow for the other agents.

```mermaid
sequenceDiagram
    actor U as User
    participant C as ai c (session_cli)
    participant L as Session launch
    participant N as Names and registry
    participant W as Worktree (git)
    participant T as tmux
    participant S as Supervisor script
    participant A as Agent CLI
    U->>C: ai c NAME
    C->>C: install check, re-exec if the package changed
    C->>C: reaper, launch extensions
    C->>L: launch(engine, name, options)
    L->>L: preflight direnv and tmux (bare mode if no tmux)
    alt remote launch (-R)
        L->>L: ssh or mosh to the host, which runs ai c --is-remote there
        Note over L: the local launch ends here
    end
    L->>N: resolve the session name and resume target
    L->>T: has-session NAME?
    alt session already running
        L->>T: attach
    else new or stopped session
        L->>W: create or sync .worktrees/NAME
        L->>N: record the launch and run state
        L->>L: write the session script
        L->>T: new-session running the script, then attach
        T->>S: run the script in the pane
        S->>A: start the agent, resuming its conversation
        A-->>S: agent exits
        S->>S: restart after the stop window, or end on Ctrl+C
    end
```

Step by step, with the module that owns each step:

1. Option parsing and the launch-time install check: [`session_cli/command.py`](../src/ai_cli/session_cli/command.py) and [`session_cli/install.py`](../src/ai_cli/session_cli/install.py). When the installed package is older than its source checkout, [`self_update.py`](../src/ai_cli/self_update.py) reinstalls it and the launch re-executes itself on the new code.
2. Before the launch itself: the optional services in [`session_cli/services.py`](../src/ai_cli/session_cli/services.py), the stale-session reaper ([`process_manager.py`](../src/ai_cli/process_manager.py)) and any configured [launch extensions](guides/launch-extensions.md) ([`extensions.py`](../src/ai_cli/extensions.py)).
3. Preflights: direnv ([`direnv_setup.py`](../src/ai_cli/direnv_setup.py)) and tmux ([`tmux_setup.py`](../src/ai_cli/tmux_setup.py)). Without tmux the launch continues in bare mode instead of failing.
4. A remote launch (`-R`) hands off here to the remote host ([`session_launch/remote.py`](../src/ai_cli/session_launch/remote.py), [`transport.py`](../src/ai_cli/transport.py)), which runs the same command with `--is-remote`.
5. Identity: the session name, the conversation to resume and the title, in [`session_launch/identity.py`](../src/ai_cli/session_launch/identity.py) and [`session_launch/claude_resume.py`](../src/ai_cli/session_launch/claude_resume.py).
6. A running tmux session is attached to. Otherwise the launch takes the per-session lock ([`launch_lock.py`](../src/ai_cli/launch_lock.py)), prepares the worktree, records the launch ([`session_launch_state.py`](../src/ai_cli/session_launch_state.py), [`session_run_state.py`](../src/ai_cli/session_run_state.py)), writes the session script ([`session_script.py`](../src/ai_cli/session_script.py), [`session_launch/engine_command.py`](../src/ai_cli/session_launch/engine_command.py)) and creates the tmux session that runs it.
7. The terminal handoff ([`session_launch/terminal.py`](../src/ai_cli/session_launch/terminal.py)) attaches the user's terminal, or in bare mode runs the agent directly or on a launcher-owned pty ([`pty_host.py`](../src/ai_cli/pty_host.py)).

The whole flow lives in [`session_launch/launch.py`](../src/ai_cli/session_launch/launch.py), `_do_session_launch()`.

## Session lifecycle

A session's run state is recorded in the machine-local session registry, so it outlives the terminal and the tmux client. The supervisor script restarts the agent when it exits, and the registry records why a session ended, which decides whether it is relaunched later.

```mermaid
stateDiagram-v2
    [*] --> Launching: ai c NAME
    Launching --> Running: supervisor starts the agent
    Running --> StopWindow: agent exits
    StopWindow --> Running: window elapses
    StopWindow --> Exited: Ctrl+C, or auto_restart off
    Running --> Detached: terminal closed
    Detached --> Running: ai c NAME or ai attach
    Running --> Exited: ai exit-session or stop
    Running --> Exited: wind-down or reboot
    Exited --> Launching: ai c NAME -r, ai sessions relaunch, boot relaunch
    Exited --> Retired: retire or delete
    Retired --> [*]
```

The exit causes the registry records are `manual_exit`, `terminal_quit_or_crash`, `host_reboot`, `maintenance_wind_down` and `unknown` ([`session_registry.py`](../src/ai_cli/session_registry.py), `EXIT_CAUSES`). The restart settings that act on them are described in [session-restart.md](session-restart.md).

### Integrating an external work queue

Keep three questions separate when a scheduler drives `ai`. Which task can this worker change? Which conversation has the context? Which process is currently running it? A session name is useful for finding a conversation again. Two clients can still be given the same name by an external caller.

| Observation | Action for the caller | Evidence before continuing |
| --- | --- | --- |
| A matching process is running | Reuse it on its registered host. Reattach only when interaction is needed. | Match the project, client, worktree and current run. A visible pane alone cannot confirm that a task started. |
| The process exited with saved state | Check [restart policy](session-restart.md) and resume the same client if supported. | Match the saved conversation and current task owner. Respect a deliberate exit. |
| A second worker must take over | Stop assigning new work to the first worker. Save the revision, unfinished step and verification result. Have the receiver acknowledge that checkpoint. | Transfer the task once in the external queue. Reject writes from the previous owner even if its terminal reconnects. |
| No eligible worker exists | Check capacity before starting another process. Reserve a distinct name for each new worker. | Recheck the task after acquiring the slot. Release the slot if another worker already owns the task. |

For example, if a launcher loses the response to a request for `session-1`, first inspect the registry and the task record. Reuse the original task ID on retry. An external scheduler should require a fresh ownership check before a write, including after a restart. The queue supplies that check. The local registry supplies process identity.

For a controlled shutdown, finish the task or confirm a handoff before using the normal exit path. Check that the intended client and its owned pane have stopped. Leave unrelated panes alone. For a different client, pass a checkpoint it can read and verify the first useful action. Native conversation formats can differ between clients.

## Sub-systems

### CLI and command tree

What it is for: one `ai` command with a consistent help screen and exit contract, and a fast internal path for scripts.

- [`main.py`](../src/ai_cli/main.py): the Click group, most command declarations, and `cli()`.
- [`cli_help.py`](../src/ai_cli/cli_help.py): command text shared by `ai -h` and the generated CLI reference.
- [`session_cli/`](../src/ai_cli/session_cli/): the launch commands, their options, the chief launch (`ai c -F`, [`session_cli/chief.py`](../src/ai_cli/session_cli/chief.py) with [`firstmate.py`](../src/ai_cli/firstmate.py)) and attaching ([`session_cli/attach.py`](../src/ai_cli/session_cli/attach.py)).
- [`session_commands.py`](../src/ai_cli/session_commands.py): the `ai sessions` group.
- [`name_commands.py`](../src/ai_cli/name_commands.py): the session-name commands.
- [`internal_dispatch.py`](../src/ai_cli/internal_dispatch.py), [`internal_actions.py`](../src/ai_cli/internal_actions.py): the `ai internal` fast path.
- [`launch_imports.py`](../src/ai_cli/launch_imports.py): which modules a platform can import, and the one-line message when an install is replaced under a running command.

Connects to: every other sub-system. `scripts/generate_docs.py` reads the Click tree to build [reference/cli.md](reference/cli.md) and the README command index.

### Session launch

What it is for: turning `ai c NAME` into a running agent in the right directory, with the right flags, under a supervisor.

- [`session_launch/launch.py`](../src/ai_cli/session_launch/launch.py): the launch flow.
- [`session_launch/identity.py`](../src/ai_cli/session_launch/identity.py), [`session_launch/claude_resume.py`](../src/ai_cli/session_launch/claude_resume.py): which session and conversation a launch means.
- [`session_launch/engine_command.py`](../src/ai_cli/session_launch/engine_command.py), [`session_script.py`](../src/ai_cli/session_script.py): the agent command and the generated bash supervisor script that runs and restarts it.
- [`session_launch/migration.py`](../src/ai_cli/session_launch/migration.py): finishing recorded renames at launch.
- [`session_launch/agy_once.py`](../src/ai_cli/session_launch/agy_once.py): the single-run Antigravity launch.
- [`launch_permissions.py`](../src/ai_cli/launch_permissions.py), [`session_model.py`](../src/ai_cli/session_model.py): permission mode and default model flags per agent.
- [`launch_lock.py`](../src/ai_cli/launch_lock.py), [`host_fence.py`](../src/ai_cli/host_fence.py): one launch of a session at a time, and boot-scoped launch admission.
- [`extensions.py`](../src/ai_cli/extensions.py), [`plugin_refresh.py`](../src/ai_cli/plugin_refresh.py), [`trust.py`](../src/ai_cli/trust.py), [`transcript_restore.py`](../src/ai_cli/transcript_restore.py), [`direnv_exec.py`](../src/ai_cli/direnv_exec.py): steps that run before the agent starts.

Connects to: worktrees, names, the registry, the tmux layer and, for `-R`, remote hosts.

### Agent clients

What it is for: hiding the differences between Claude Code, Antigravity, Pi and Codex. Each agent keeps its conversations in its own store with its own ids and titles.

- [`session_clients.py`](../src/ai_cli/session_clients.py): one contract over every client's session store: find, probe, rename, roll back.
- [`codex_session.py`](../src/ai_cli/codex_session.py), [`agy_session.py`](../src/ai_cli/agy_session.py), [`pi_session.py`](../src/ai_cli/pi_session.py): per-client identity, slot and flag handling.
- [`codex_control.py`](../src/ai_cli/codex_control.py), [`agy_control.py`](../src/ai_cli/agy_control.py), [`agy_confined_bridge.py`](../src/ai_cli/agy_confined_bridge.py), [`control_bridge.py`](../src/ai_cli/control_bridge.py): live slot attestation bridges.
- [`codex_publisher.py`](../src/ai_cli/codex_publisher.py), [`codex_display.py`](../src/ai_cli/codex_display.py), [`live_sessions.py`](../src/ai_cli/live_sessions.py): Codex notifications, display and the census of live Codex sessions.

Connects to: session launch (flags and resume targets), adoption, names (a name is released only when its transcript is gone).

### tmux and the terminal

What it is for: keeping a session alive across detach and reattach, dropped SSH connections and closed terminals.

- [`tmux_binary.py`](../src/ai_cli/tmux_binary.py): the one place the tmux executable is chosen (`[tmux] binary`).
- [`tmux_setup.py`](../src/ai_cli/tmux_setup.py): detect or install tmux, else fall back to bare mode.
- [`tmux_ownership.py`](../src/ai_cli/tmux_ownership.py), [`slot_writer_recovery.py`](../src/ai_cli/slot_writer_recovery.py): ownership checks before any destructive tmux operation.
- [`session_launch/terminal.py`](../src/ai_cli/session_launch/terminal.py): the handoff to tmux, exec or the pty host.
- [`pty_host.py`](../src/ai_cli/pty_host.py), [`compact_transport.py`](../src/ai_cli/compact_transport.py): submitting a prompt into a session, over tmux or a launcher-owned pty (POSIX only).
- [`background_attach.py`](../src/ai_cli/background_attach.py), [`suspended_session.py`](../src/ai_cli/suspended_session.py), [`foreground.py`](../src/ai_cli/foreground.py): reattaching to a background session, and resuming one that Ctrl+Z stopped.

Connects to: session launch (creates the tmux session), the registry (records which pane holds a session), recovery.

### Worktrees and git

What it is for: giving each session its own checkout, so parallel sessions never share a branch. A session's home is `<repo>/.worktrees/<name>` on branch `wt-<name>`.

- [`session.py`](../src/ai_cli/session.py): worktree creation, the session index and repo detection.
- [`canonical_worktrees.py`](../src/ai_cli/canonical_worktrees.py): the durable registry of session worktrees.
- [`git_repair.py`](../src/ai_cli/git_repair.py), [`git_transport.py`](../src/ai_cli/git_transport.py): bounded git subprocesses, branch sync, repair of broken worktree state, and reading why a remote call failed.
- [`worktree_move.py`](../src/ai_cli/worktree_move.py), [`branch_rename.py`](../src/ai_cli/branch_rename.py), [`venv_relocate.py`](../src/ai_cli/venv_relocate.py), [`vscode_interpreter_state.py`](../src/ai_cli/vscode_interpreter_state.py): moving a worktree and everything that names its path.
- [`session_retire.py`](../src/ai_cli/session_retire.py), [`session_delete.py`](../src/ai_cli/session_delete.py): `ai retire-session` and `ai delete-session`.
- [`workspace.py`](../src/ai_cli/workspace.py): `ai ws pull` across every repo in a workspace file.

Connects to: session launch, migration (which moves worktrees and branches), names (a name is held while its worktree exists).

### Session names and migration

What it is for: unique session names across every machine that shares a registry, and renaming a session without losing its work.

- [`session_naming.py`](../src/ai_cli/session_naming.py), [`session_title.py`](../src/ai_cli/session_title.py), [`name_prompt.py`](../src/ai_cli/name_prompt.py): building names (`{repo-alias}-{host-alias}-{slug}-{N}`, or a human first name).
- [`name_registry.py`](../src/ai_cli/name_registry.py): the registry of available and held names, kept as one git ref.
- [`name_dolt.py`](../src/ai_cli/name_dolt.py), [`name_sqlite.py`](../src/ai_cli/name_sqlite.py), [`name_schema.py`](../src/ai_cli/name_schema.py), [`name_import.py`](../src/ai_cli/name_import.py): the Dolt backend, the local SQLite backend for an install with no shared registry, their shared schema and the one-shot import.
- [`name_list.py`](../src/ai_cli/name_list.py), [`name_reconcile_trigger.py`](../src/ai_cli/name_reconcile_trigger.py), [`session_locate.py`](../src/ai_cli/session_locate.py), [`fleet_registry.py`](../src/ai_cli/fleet_registry.py): the name list, background reconciliation, finding which host holds a session, and machine ids.
- [`session_migrate.py`](../src/ai_cli/session_migrate.py) and the `session_migrate_*.py` modules, [`session_migrate_cli.py`](../src/ai_cli/session_migrate_cli.py), [`migrate_names.py`](../src/ai_cli/migrate_names.py): `ai migrate-session`, which carries a session's worktree, branches, transcripts, virtual environments, tasks and issues to a new name.

Connects to: session launch (picks and holds a name), worktrees, agent clients (rename transcripts), git (the registry ref).

### Session registry, lifecycle and recovery

What it is for: knowing which sessions exist, whether each is running, why it ended, and bringing it back.

- [`session_registry.py`](../src/ai_cli/session_registry.py): the machine-local registry of sessions and the terminal pane each occupies.
- [`session_run_state.py`](../src/ai_cli/session_run_state.py), [`session_launch_state.py`](../src/ai_cli/session_launch_state.py), [`session_lifecycle.py`](../src/ai_cli/session_lifecycle.py), [`session_lifecycle_script.py`](../src/ai_cli/session_lifecycle_script.py): durable run state and the shell helpers the supervisor uses to record it.
- [`session_exit.py`](../src/ai_cli/session_exit.py), [`session_reconcile.py`](../src/ai_cli/session_reconcile.py): `ai exit-session`, and settling runs that vanished, for example at a reboot.
- [`session_restart.py`](../src/ai_cli/session_restart.py), [`session_restart_policy.py`](../src/ai_cli/session_restart_policy.py), [`session_health.py`](../src/ai_cli/session_health.py), [`health_pacing.py`](../src/ai_cli/health_pacing.py): restarting an idle Claude Code process, restart settings, and health samples.
- [`session_boot_unit.py`](../src/ai_cli/session_boot_unit.py), [`session_publish_timer.py`](../src/ai_cli/session_publish_timer.py), [`session_state_publish.py`](../src/ai_cli/session_state_publish.py): boot relaunch and publishing session state to a git repo.
- [`session_enrol.py`](../src/ai_cli/session_enrol.py), [`session_register.py`](../src/ai_cli/session_register.py), [`session_list_view.py`](../src/ai_cli/session_list_view.py), [`session_list_filter.py`](../src/ai_cli/session_list_filter.py): enrolling an existing session, the `[session_register]` hook, and `ai sessions list` with its filters ([design](designs/sessions-list-filters-and-columns.md)).
- [`stale_session_reaper.py`](../src/ai_cli/stale_session_reaper.py): the independent watcher for stale tmux sessions (observe mode by default).

Connects to: session launch (records each launch), tmux (pane ownership), names and worktrees (retire and delete), the event bus (heartbeats).

### Adoption and transcripts

What it is for: taking a conversation started outside `ai`, or one stranded under another project root, and making it resumable by name.

- [`session_adopt.py`](../src/ai_cli/session_adopt.py), [`session_audit.py`](../src/ai_cli/session_audit.py), [`adopt_migrate.py`](../src/ai_cli/adopt_migrate.py), [`session_adopt_renames.py`](../src/ai_cli/session_adopt_renames.py): `ai adopt-session` and `ai audit-sessions`.
- [`cc_adopt.py`](../src/ai_cli/cc_adopt.py), [`codex_adopt.py`](../src/ai_cli/codex_adopt.py), [`agy_adopt.py`](../src/ai_cli/agy_adopt.py), [`pi_adopt.py`](../src/ai_cli/pi_adopt.py): one adopter per agent.
- [`cc_migrate.py`](../src/ai_cli/cc_migrate.py), [`transcript_repath.py`](../src/ai_cli/transcript_repath.py), [`_claude_registration.py`](../src/ai_cli/_claude_registration.py): moving Claude Code transcripts between project roots (`ai migrate-transcript`).

Connects to: agent clients, names, the registry.

### Remote hosts and tunnels

What it is for: running a session on another machine as if it were local, and keeping the connection up across network changes.

- [`remote_machines.py`](../src/ai_cli/remote_machines.py): machine discovery from config and `~/.ssh/config`, aliases, and the picker behind `ai list-machines` and `ai ssh`.
- [`session_launch/remote.py`](../src/ai_cli/session_launch/remote.py), [`client_checkout.py`](../src/ai_cli/client_checkout.py), [`host_env.py`](../src/ai_cli/host_env.py): the remote launch plan, bringing an editable client checkout up to date first, and the launch host's environment.
- [`transport.py`](../src/ai_cli/transport.py), [`vpn_watch.py`](../src/ai_cli/vpn_watch.py): the mosh or SSH transport loop, which switches when a VPN comes up or goes down.
- [`tunnel.py`](../src/ai_cli/tunnel.py): autossh tunnels (`ai tunnel`) and Chrome DevTools Protocol browsers (`ai cdp`).
- [`vscode.py`](../src/ai_cli/vscode.py): opening a file over VS Code Remote-SSH.

Connects to: session launch (the `-R` handoff), the event bus (VPN state changes), background processes.

### Cross-machine sync

What it is for: moving Claude Code memory, conversations and task lists between machines, which are not git repos of their own.

- [`sync.py`](../src/ai_cli/sync.py): `ai sync push/pull` through a git staging repo with a bare repo on a server.
- [`memory.py`](../src/ai_cli/memory.py): the memory-file watcher (`ai memory watch`, Linux inotify).

Connects to: git, ssh, the event bus (`ai sync watch` listens for pull requests from other machines).

### Messaging, notifications and usage

What it is for: telling other processes and the user what sessions are doing, and tracking agent usage.

- [`event_bus.py`](../src/ai_cli/event_bus.py), [`messaging.py`](../src/ai_cli/messaging.py): one publish and subscribe interface over NATS or a local SQLite bus (`[messaging] backend`; `auto` is local on Windows and NATS elsewhere).
- [`notifications.py`](../src/ai_cli/notifications.py), [`native_banner.py`](../src/ai_cli/native_banner.py): webhook, configured-command and OS-native notifications, with a delivery log.
- [`quota.py`](../src/ai_cli/quota.py), [`quota_db.py`](../src/ai_cli/quota_db.py), [`planned_reset.py`](../src/ai_cli/planned_reset.py), [`agy_quota.py`](../src/ai_cli/agy_quota.py): Claude and Antigravity quota readings and statusline segments.
- [`cc_usage.py`](../src/ai_cli/cc_usage.py), [`telemetry.py`](../src/ai_cli/telemetry.py): per-call token events and local telemetry.

Connects to: the registry and supervisor (heartbeats and session events), remote hosts (the NATS tunnel), background processes.

### Background processes and hygiene

What it is for: the long-running helpers (reaper, watchers, tunnels) and cleaning up after processes that outlived their session.

- [`process_manager.py`](../src/ai_cli/process_manager.py): the Circus daemon that runs persistent helpers.
- [`process_hygiene.py`](../src/ai_cli/process_hygiene.py), [`process_probe.py`](../src/ai_cli/process_probe.py): `ai ps`, and cross-platform process inspection and termination.
- [`bounded_run.py`](../src/ai_cli/bounded_run.py), [`retry.py`](../src/ai_cli/retry.py): one timeout that ends a whole process tree, and one retry policy for every bounded wait.

Connects to: the stale-session reaper, tunnels, the VPN watcher, the memory watcher.

### Install, update and setup

What it is for: getting the native tools a session needs and keeping the package current.

- [`self_update.py`](../src/ai_cli/self_update.py), [`session_cli/install.py`](../src/ai_cli/session_cli/install.py): `ai update`, `ai upgrade` and the launch-time auto-update.
- [`setup.py`](../src/ai_cli/setup.py), [`native_deps.py`](../src/ai_cli/native_deps.py), [`tmux_setup.py`](../src/ai_cli/tmux_setup.py), [`direnv_setup.py`](../src/ai_cli/direnv_setup.py), [`zsh_setup.py`](../src/ai_cli/zsh_setup.py), [`doctor_advisories.py`](../src/ai_cli/doctor_advisories.py): `ai setup` and `ai doctor`, and the tools that pip and uv cannot supply.
- [`copier_update.py`](../src/ai_cli/copier_update.py), [`copier_pr.py`](../src/ai_cli/copier_pr.py), [`copier_recovery.py`](../src/ai_cli/copier_recovery.py), [`copier_mirror_lock.py`](../src/ai_cli/copier_mirror_lock.py): `ai copier-update`, which applies a project template's changes to downstream projects.

Connects to: session launch (the install check runs first), configuration.

### Configuration

What it is for: one place for paths and settings. Settings live in `config.toml` under the XDG config home.

- [`config.py`](../src/ai_cli/config.py): XDG paths, config loading, the session map, the project registry and machine identity.
- [`output_settings.py`](../src/ai_cli/output_settings.py), [`output_validation.py`](../src/ai_cli/output_validation.py): the `[output]` table.
- [`data/`](../src/ai_cli/data/): packaged defaults ([`output.toml`](../src/ai_cli/data/output.toml), [`retry.toml`](../src/ai_cli/data/retry.toml)), the session-name list and the statusline script.
- [`configured_command.py`](../src/ai_cli/configured_command.py), [`atomic_file.py`](../src/ai_cli/atomic_file.py): running a user-configured command on every OS, and replacing a state file another process may be reading.

Connects to: every sub-system. Example files are in [reference/](reference/).

### Output and logging

What it is for: one line format for everything the CLI prints, and a persistent log of each launch.

- [`output.py`](../src/ai_cli/output.py): every printed line is `<datetime> [<tag>] <operation>: <text>`; untagged output must use a named reason.
- [`launch_logging.py`](../src/ai_cli/launch_logging.py), [`launch_reporter.py`](../src/ai_cli/launch_reporter.py): bounded launch log files and the launch's progress lines.
- [`live_display.py`](../src/ai_cli/live_display.py): the one owner of Rich live displays.

Connects to: every sub-system that prints.

### Platform layers

What it is for: one tool on macOS, Linux and Windows. Platform-specific code is kept in its own modules where possible.

- macOS: [`iterm2.py`](../src/ai_cli/iterm2.py), [`iterm2_restore.py`](../src/ai_cli/iterm2_restore.py), [`layout.py`](../src/ai_cli/layout.py), [`icon_generator.py`](../src/ai_cli/icon_generator.py) for iTerm2 colors, titles, layouts and restore; a LaunchAgent for boot relaunch ([`session_boot_unit.py`](../src/ai_cli/session_boot_unit.py)).
- Linux: systemd user units for boot relaunch and publication, one systemd scope per session in the supervisor script ([`session_script.py`](../src/ai_cli/session_script.py)), [`codex_display.py`](../src/ai_cli/codex_display.py) for a Codex child's graphical display, and inotify in [`memory.py`](../src/ai_cli/memory.py).
- Windows (experimental): [`windows_ownership.py`](../src/ai_cli/windows_ownership.py), the `[tmux] binary` setting for psmux ([`tmux_binary.py`](../src/ai_cli/tmux_binary.py)), the local SQLite event bus, and PATHEXT-aware agent lookup in [`direnv_exec.py`](../src/ai_cli/direnv_exec.py). The pty host is POSIX only ([`launch_imports.py`](../src/ai_cli/launch_imports.py) lists the POSIX-only modules).

## Where to read next

- [README](../README.md): installation, quick start and the command index.
- [reference/cli.md](reference/cli.md): every command and option, generated from the code.
- [designs/architecture.md](designs/architecture.md): the module map, data types, external integrations and design decisions.
- [session-restart.md](session-restart.md) and [iterm2-persistence.md](iterm2-persistence.md): restart settings and iTerm2 restore.
- [guides/](guides/): launch extensions, NATS setup and resume restore.
