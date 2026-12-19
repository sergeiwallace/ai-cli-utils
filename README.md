# ai-cli-utils

[![PyPI](https://img.shields.io/pypi/v/ai-cli-utils)](https://pypi.org/project/ai-cli-utils/)
[![Python](https://img.shields.io/pypi/pyversions/ai-cli-utils)](https://pypi.org/project/ai-cli-utils/)
[![License](https://img.shields.io/pypi/l/ai-cli-utils)](https://github.com/sergeiwallace/ai-cli-utils/blob/main/LICENSE) <!-- public-hygiene: allow -->
[![CI](https://img.shields.io/github/actions/workflow/status/sergeiwallace/ai-cli-utils/ci.yml?label=CI)](https://github.com/sergeiwallace/ai-cli-utils/actions) <!-- public-hygiene: allow -->
[![Code style: ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![codecov](https://codecov.io/gh/sergeiwallace/ai-cli-utils/graph/badge.svg)](https://codecov.io/gh/sergeiwallace/ai-cli-utils) <!-- public-hygiene: allow -->

Unified AI session manager and automation toolkit for Claude Code, Antigravity (`agy`), pi, and Codex.

<video src="demo/demo-20260420-053045-1cdf560.mp4" autoplay loop muted playsinline width="100%"></video>

*Four iTerm2 panes: launching Claude Code (`ai c 1`), Antigravity (`ai g 1`), pi (`ai p 1`), and Codex (`ai cx 1`), then browsing active sessions with `ai ls` and checking token quota with `ai quota status`.*

Run several AI coding agents in parallel, each in its own tmux session and git worktree, on this machine or a remote one. `ai` names each session, resumes its conversation, restarts the agent when it exits and records why a session ended, so it can bring the session back after a closed terminal or a reboot. Every command and subcommand supports `-h`/`--help`.

## What it does

`ai-cli-utils` installs one command, `ai`, that wraps [Claude Code](https://docs.anthropic.com/en/docs/claude-code), Antigravity (`agy`), [pi](https://github.com/badlogic/pi-mono) and [Codex](https://developers.openai.com/codex/cli/). `ai c NAME` (or `ai g`, `ai p`, `ai cx`) starts the agent in a tmux session called NAME, in the worktree `.worktrees/NAME` of the current repository, under a supervisor script that resumes the same conversation each time the agent restarts. Running the same command again attaches to the session when it is already running, and `ai c NAME -r` resumes a stopped one.

Around that it keeps a machine-local registry of sessions and their run state, a session-name registry shared between machines, and tools to rename, adopt, retire and delete sessions. Remote sessions run over mosh or SSH, and the agents' own conversation and memory files can be synced between machines through git.

## How it works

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

A launch checks that the installed package is current, resolves the session's name and the conversation to resume, prepares the worktree, records the launch in the session registry, and starts tmux running a generated supervisor script. The supervisor runs the agent and restarts it after it exits. Without tmux, the launch runs the agent directly in the terminal (bare mode). A remote launch (`-R`) connects to the remote host and runs the same launch there.

[docs/architecture.md](docs/architecture.md) describes each sub-system and its modules, with a sequence diagram of `ai c` and a diagram of the session lifecycle.

## Features

| Feature | Description |
|---------|-------------|
| **Session launch** | `ai c 1`, `ai g 1`, `ai p 1`, `ai cx 1` start Claude Code, Antigravity, Pi or Codex in a named tmux session; the same command attaches to a running session, and `-r` resumes a stopped one |
| **Auto-restart** | The session's supervisor restarts the agent when it exits, resuming the same conversation; Ctrl+C in the stop window or `ai exit-session` ends the session |
| **Git worktree isolation** | Each session gets its own worktree, `.worktrees/NAME` on branch `wt-NAME`, so parallel sessions never share a branch |
| **Human session names** | `ai c` names each new session with a short human first name (for example `ada`) from a shared registry (git ref, Dolt or SQLite); `ai locate-session` finds which host holds one, and `ai reconcile-names` frees the names of retired sessions |
| **Session migration** | `ai migrate-session OLD NEW` renames a session and carries its worktree, branch, transcripts, virtual environments, tasks and issues; `--finish` completes whatever was left while the new session ran |
| **Session lifecycle** | `ai sessions list/stop/wind-down/relaunch` with durable run state per session; `ai -X/--restart-session` restarts a session behind safety gates; `ai sessions relaunch --boot` brings sessions back after a reboot |
| **Retire and delete** | `ai retire-session` removes a dead session's worktree after anchoring its branch tips; `ai delete-session` removes every artifact of a session and frees its name |
| **Session recovery** | `ai audit-sessions`, `ai adopt-session`, and `ai migrate-transcript` find, adopt, and move resumable sessions safely, including ones started outside `ai` |
| **Launch extensions** | Run your own commands before every `ai c` session starts, configured in `config.toml` and kept in any repository you choose; each warns or stops the launch on failure ([guide](docs/guides/launch-extensions.md)) |
| **Setup and updates** | `ai setup` and `ai doctor` check and install the native tools sessions need (direnv, tmux, zsh); each launch reinstalls the package when its source has changed; `ai update` and `ai upgrade` update a clone or a PyPI install |
| **Remote sessions** | `ai c -R -m <alias>` runs a session on a configured or SSH-discovered machine via mosh or SSH, switching transport when a VPN comes up or goes down; `ai ssh [alias]` opens a matching shell |
| **Cross-machine sync** | `ai sync push/pull` syncs Claude Code memory, conversations, and task lists between machines |
| **Messaging** | Heartbeats, events, and sync notifications over NATS, or over a local SQLite event bus (the default on Windows) |
| **Notifications** | Multi-channel notification delivery (Discord or Slack webhook, a configured command, OS native) with parallel dispatch, OS fallback, and persistent delivery log (`ai notifications log/list`) |
| **Quota and usage** | `ai quota status/history` and statusline segments for Claude and Antigravity usage; `ai cc-usage push/status` sends per-call Claude Code token events to a usage-tracking API |
| **Stale-session reaper** | `ai c` keeps an independent, heartbeat-corroborated watcher running in observe mode; set `mode = "reap"` explicitly to enable reaping |
| **Process hygiene** | `ai ps` inspects and cleans up stale ai-cli processes and PID files |
| **Session picker** | `ai ls` is an fzf-powered session picker sorted by activity; `ai attach <name>` attaches directly |
| **SSH tunnels** | `ai tunnel start/stop/status` keeps persistent tunnels via autossh (auto-reconnects on drop); `ai cdp` manages Chrome DevTools Protocol browsers |
| **iTerm2 restore (macOS)** | `ai iterm2 restore` reopens recorded sessions in their panes after a terminal quit or a reboot, recording why each one ended |
| **iTerm2 layouts (macOS)** | `ai layout <name>` applies YAML-driven window/tab/pane definitions: nested splits, startup commands, per-tab profiles |
| **iTerm2 titles, colors and icons (macOS)** | Sets the iTerm2 session name and keeps it fixed, gives each session a unique tab color from a configurable palette, and tints a per-session icon to match |

## Installation

### macOS and Linux

Install [uv](https://docs.astral.sh/uv/) with your OS package manager first:

```bash
# macOS
brew install uv
# Debian/Ubuntu
sudo apt install uv
# Fedora
sudo dnf install uv
```

Then install the package:

```bash
uv tool install ai-cli-utils
```

Or with pipx:

```bash
pipx install ai-cli-utils
```

If `ai` is not on your `PATH` after installing (common on a fresh macOS shell), run `uv tool update-shell` (or `pipx ensurepath`) and open a new terminal.

### Windows (experimental)

Windows use via [MSYS2](https://www.msys2.org/) + Git Bash is experimental. The
Windows-specific session-launch paths exist, but real tmux-server integration and
the interactive launch lifecycle (keyboard interrupts, bare-mode display, and
stale-worktree recovery) are not verified on Windows. That integration suite is
skipped after it hung in Windows CI. Use the following setup with that limitation
in mind. Before installing:

1. Install [MSYS2](https://www.msys2.org/) and add it to your PATH.
2. Install tmux inside MSYS2: `pacman -S tmux`
3. Install Python 3.14 from [python.org](https://www.python.org/downloads/) (the standard Windows installer).
4. Install [uv](https://docs.astral.sh/uv/) from PowerShell:

   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```

5. Restart Git Bash, then install the package: `uv tool install ai-cli-utils` (or `pipx install ai-cli-utils`)

#### Notifications and the event bus on Windows

Toast notifications need no extra install: the toast library, Windows-Toasts, is a
Windows-only dependency of the base package. A notification sent with a link opens
it when the toast is clicked, even after the command that sent it has exited:

```bash
ai notifications send -t "Build finished" -b "All tests passed" -u https://example.com/pr/1
```

A link's scheme must be listed in `[notifications] url_schemes` (`https`, `http`,
`file` and `vscode` by default). A link with any other scheme is dropped, and the
notification is sent without it.

Windows attributes these toasts to Command Prompt unless they carry a registered
app identity (an AUMID). To show your own name, register one with the
`register_hkey_aumid` command that ships with Windows-Toasts. It writes under your
own user's registry keys and needs no administrator rights. From PowerShell:

```powershell
uvx --from windows-toasts register_hkey_aumid --app_id ExampleCompany.AiCliUtils --name "ai-cli-utils"
```

Add `--icon C:\path\to\icon.ico` to show an icon, and run the same command with
`--remove` in place of `--name` to undo it. Then set the AUMID in `config.toml`:

```toml
[notifications.windows]
app_id = "ExampleCompany.AiCliUtils"
```

With `app_id` empty, the default, toasts use the library's default identity.

On Windows the event bus defaults to the local SQLite backend, so heartbeats,
session events and sync notifications work without a NATS server and open no
port. `[messaging] backend = "auto"` resolves to `local` on Windows and to `nats`
on Linux and macOS. The local bus keeps its events in
`%LOCALAPPDATA%\ai-cli-utils\bus\events.db` and reaches only processes on the same
machine; git sync still carries state between machines. To use a NATS server on
Windows instead, set:

```toml
[messaging]
backend = "nats"
```

The key is read each time a command opens the bus, so the next command uses the
new value. For a NATS server on another host, forward its port yourself, for
example with `ssh -NL 4222:localhost:4222 user@nats.example.com`, and keep
`backend = "nats"`.

### Install from a local clone

Install uv first using the instructions for your operating system above, then clone and install the repository.

#### macOS and Linux

```bash
git clone <repository-url>
cd ai-cli-utils
uv tool install .
ai --version
```

#### Windows (MSYS2 / Git Bash)

After installing uv from PowerShell, open Git Bash and run:

```bash
git clone <repository-url>
cd ai-cli-utils
uv tool install .
ai --version
```

**Unavailable or unverified on Windows:**

- Real tmux-server session integration, including keyboard interrupts, bare-mode
  display, and stale-worktree recovery (unverified; automated coverage is skipped)
- `ai c -R` / remote sessions (requires SSH + mosh)
- `ai tunnel` (requires autossh)
- iTerm2 color slot management (macOS-only)

## Quick Start

```bash
# Verify install
ai --version

# Check the native tools sessions need (tmux, zsh, the agent CLIs) and install what it can
ai doctor

# Register the current repository once with a short session/task prefix
ai register -p . -x myproj

# Launch Claude Code session 1
ai c 1

# Launch a second session in parallel (isolated worktree)
ai c 2

# Launch Antigravity (agy) session
ai g research

# Launch pi or Codex session
ai p planning
ai cx review

# Resume a disconnected session
ai c -r 1

# Run a session on your remote dev server
ai c -R 1

# Sync Claude Code memory to another machine
ai sync push
```

## Usage

### Start, resume, attach

How to start a session and get back to one. `ai -h` prints the same rows. When a session's tmux
session is already running, `ai c NAME` attaches to it, so `ai attach` is not needed for a session
`ai` started.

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

When `ai g NAME` or `ai g NAME -r` relaunches a stopped slot, it resumes the
conversation by ID on the machine running Antigravity. The launcher records a
new conversation's ID when Antigravity confirms it. It can also recover older
conversations whose Antigravity title exactly matches the session name or tmux
slot and whose workspace matches. If several conversations match, the launcher
uses the most recently modified one and prints the chosen ID.

For an older conversation whose title does not identify the slot, use
`ai g NAME -J UUID` to bind a known ID to a missing or unconfirmed slot.
`agy conversations list` lists saved conversations on the host.

### Default model and effort

`ai c`, `ai cx` and `ai g` take a default model and reasoning effort from an optional per-host
policy file, `${XDG_CONFIG_HOME:-~/.config}/ai-fleet/session-model.json`. A flag on the command
line always wins, and a missing or invalid file changes nothing. Fields and precedence:
[session model policy](docs/reference/session-model-policy.md).

### Command index

Every `ai` command and what it does. Each links to its section of the generated
[CLI reference](docs/reference/cli.md), which lists every option in both its short and long form.
This table is generated from the command declarations; run `uv run python scripts/generate_docs.py`
after changing a command's help, never edit it by hand.

<!-- cli-index:begin -->
| Command | Summary |
|---|---|
| [`ai add-name`](docs/reference/cli.md#ai-add-name) | Session names: add a name to the name database without a prompt |
| [`ai adopt-session`](docs/reference/cli.md#ai-adopt-session) | Register a session started outside `ai` for managed resume. |
| [`ai assign-session-ids`](docs/reference/cli.md#ai-assign-session-ids) | Session names: give every existing registry row the current row schema and a permanent session id, in one transaction; a second run finds nothing to assign |
| [`ai attach`](docs/reference/cli.md#ai-attach) | Attach to a tmux session by name |
| [`ai audit-sessions`](docs/reference/cli.md#ai-audit-sessions) | Survey titled Claude Code sessions fleet-wide and report which `ai c <n>` cannot resume |
| [`ai backfill-trust`](docs/reference/cli.md#ai-backfill-trust) | Register Claude Code workspace trust for every repo under a root (fixes 'workspace has not been trusted' permission drops, GH #72896) |
| [`ai c`](docs/reference/cli.md#ai-c) | Launch a Claude Code session. |
| [`ai cc-usage`](docs/reference/cli.md#ai-cc-usage) | Claude Code CLI per-call token usage |
| [`ai cc-usage push`](docs/reference/cli.md#ai-cc-usage-push) | Scan JSONL session files and push new events |
| [`ai cc-usage status`](docs/reference/cli.md#ai-cc-usage-status) | Print cc-usage cursor summary |
| [`ai cdp`](docs/reference/cli.md#ai-cdp) | Chrome DevTools Protocol browser management |
| [`ai cdp start`](docs/reference/cli.md#ai-cdp-start) | Launch Chrome with a CDP port |
| [`ai cdp status`](docs/reference/cli.md#ai-cdp-status) | Show CDP Chrome status |
| [`ai cdp stop`](docs/reference/cli.md#ai-cdp-stop) | Stop a CDP-launched Chrome instance |
| [`ai check-names`](docs/reference/cli.md#ai-check-names) | Session names: report every held name outside the length limits; exit 1 when one is too long |
| [`ai clear-restart-request`](docs/reference/cli.md#ai-clear-restart-request) | Clear a fenced restart request after its recorded target has exited |
| [`ai color`](docs/reference/cli.md#ai-color) | Reassign iTerm2 color for the current ai session |
| [`ai copier-update`](docs/reference/cli.md#ai-copier-update) | Propagate project-template changes to downstream projects |
| [`ai cx`](docs/reference/cli.md#ai-cx) | Launch a Codex session. |
| [`ai delete-session`](docs/reference/cli.md#ai-delete-session) | Delete every artifact of a session and free its name: stop it, retire its worktree, delete its merged branches, archive then remove its transcript, and release its name. |
| [`ai deploy`](docs/reference/cli.md#ai-deploy) | Alias for ai update (historical) |
| [`ai doctor`](docs/reference/cli.md#ai-doctor) | Check the native binaries ai-cli-utils needs, installing what it can |
| [`ai exit-session`](docs/reference/cli.md#ai-exit-session) | Persist a final exit and stop the exact recorded session processes. |
| [`ai explain-restart`](docs/reference/cli.md#ai-explain-restart) | Show current restart settings, facts and recent decisions without writing state. |
| [`ai find-names`](docs/reference/cli.md#ai-find-names) | Session names: find pool names by status, verdict scope, holder and hold state, or show a name's history |
| [`ai freeze-names`](docs/reference/cli.md#ai-freeze-names) | Session names: publish the schema-2 policy snapshot on the old git-tree registry, so no client allocates there, and record the frozen tip in the fleet's Dolt database; refuses if the old ref moved |
| [`ai g`](docs/reference/cli.md#ai-g) | Launch an Antigravity (agy) session. |
| [`ai import-names`](docs/reference/cli.md#ai-import-names) | Session names: copy the old git-tree registry (pool, manual names, held rows, renames) into the fleet's Dolt database in one commit; a second run finds nothing to import |
| [`ai iterm2`](docs/reference/cli.md#ai-iterm2) | iTerm2 session tracking |
| [`ai iterm2 restore`](docs/reference/cli.md#ai-iterm2-restore) | Re-attach the recorded sessions in iTerm2 (macOS) |
| [`ai iterm2 sessions`](docs/reference/cli.md#ai-iterm2-sessions) | List the sessions recorded for iTerm2 restore; prune or refresh them |
| [`ai layout`](docs/reference/cli.md#ai-layout) | Apply an iTerm2 pane layout. |
| [`ai layout list`](docs/reference/cli.md#ai-layout-list) | List the available layout files |
| [`ai layout profiles`](docs/reference/cli.md#ai-layout-profiles) | Regenerate a layout's iTerm2 Dynamic Profiles without relaunching it |
| [`ai layout validate`](docs/reference/cli.md#ai-layout-validate) | Check a layout file against the layout schema without applying it |
| [`ai list-capabilities`](docs/reference/cli.md#ai-list-capabilities) | Print the optional behaviours this launcher has enabled, one per line |
| [`ai list-machines`](docs/reference/cli.md#ai-list-machines) | List configured and SSH-discovered remote machines grouped with their aliases |
| [`ai list-migrations`](docs/reference/cli.md#ai-list-migrations) | Session names: list every recorded rename with its state |
| [`ai list-name-candidates`](docs/reference/cli.md#ai-list-name-candidates) | Session names: count the free names per length and the letter tiers the picker would use |
| [`ai list-names`](docs/reference/cli.md#ai-list-names) | Session names: list every held name with its title, host, client, kind and general status |
| [`ai locate-session`](docs/reference/cli.md#ai-locate-session) | Session names: which host holds a session, whether it is active, and which messaging rung reaches it |
| [`ai ls`](docs/reference/cli.md#ai-ls) | List tmux sessions (fzf picker when available) |
| [`ai memory`](docs/reference/cli.md#ai-memory) | Memory-file watchers and helpers |
| [`ai memory watch`](docs/reference/cli.md#ai-memory-watch) | Run the memory-file watcher daemon |
| [`ai migrate-session`](docs/reference/cli.md#ai-migrate-session) | Rename a managed session or adopt an unmanaged session into a named slot. |
| [`ai migrate-transcript`](docs/reference/cli.md#ai-migrate-transcript) | Move a Claude Code session transcript from one project root to another, such as from a repo root to its worktree |
| [`ai notifications`](docs/reference/cli.md#ai-notifications) | Notification delivery and history |
| [`ai notifications list`](docs/reference/cli.md#ai-notifications-list) | List configured notification channels |
| [`ai notifications log`](docs/reference/cli.md#ai-notifications-log) | Show notification history |
| [`ai notifications send`](docs/reference/cli.md#ai-notifications-send) | Send a notification through the configured channels |
| [`ai p`](docs/reference/cli.md#ai-p) | Launch a Pi session |
| [`ai pr-sweep`](docs/reference/cli.md#ai-pr-sweep) | List open organization PRs past an age and route each to its repo's owner |
| [`ai probe-transcripts`](docs/reference/cli.md#ai-probe-transcripts) | Session names: prove each installed client's transcript probe answers present, absent and unknown |
| [`ai ps`](docs/reference/cli.md#ai-ps) | Process hygiene — show/kill stale ai-cli processes. |
| [`ai ps clean`](docs/reference/cli.md#ai-ps-clean) | Kill orphaned processes after a confirmation prompt; suspect ones only with -f/--force |
| [`ai ps cron`](docs/reference/cli.md#ai-ps-cron) | Non-destructive maintenance: remove stale transport files and refresh the remote cache. |
| [`ai quota`](docs/reference/cli.md#ai-quota) | Claude weekly-quota tracking and statusline helpers |
| [`ai quota history`](docs/reference/cli.md#ai-quota-history) | Print quota history |
| [`ai quota publish`](docs/reference/cli.md#ai-quota-publish) | Publish the statusline's current native quota reading to NATS |
| [`ai quota record`](docs/reference/cli.md#ai-quota-record) | Record a single AI-usage event into the quota DB |
| [`ai quota render-statusline`](docs/reference/cli.md#ai-quota-render-statusline) | Render a single-line TUI statusline from Antigravity stdin JSON and persist quota state |
| [`ai quota status`](docs/reference/cli.md#ai-quota-status) | Print current quota snapshot |
| [`ai quota statusline-part`](docs/reference/cli.md#ai-quota-statusline-part) | Emit the quota section of a client statusline |
| [`ai quota sync`](docs/reference/cli.md#ai-quota-sync) | Sync quota snapshot from the remote server |
| [`ai reassign-name`](docs/reference/cli.md#ai-reassign-name) | Session names: move a name's reconciliation to another host id; the name stays held |
| [`ai reconcile-names`](docs/reference/cli.md#ai-reconcile-names) | Session names: publish offline activations, release names whose worktree and transcript are gone |
| [`ai reconnect`](docs/reference/cli.md#ai-reconnect) | Print reconnect commands for remote tmux sessions |
| [`ai register`](docs/reference/cli.md#ai-register) | Register a repository root and its task prefix |
| [`ai release-name`](docs/reference/cli.md#ai-release-name) | Session names: release one name once its worktree and transcript are both gone |
| [`ai remove-name`](docs/reference/cli.md#ai-remove-name) | Session names: remove a name that was added by hand |
| [`ai resolve-name`](docs/reference/cli.md#ai-resolve-name) | Session names: print the current title of a session title, following every recorded rename |
| [`ai retire-identity`](docs/reference/cli.md#ai-retire-identity) | Retire a registered Claude Code, Codex, or Antigravity session by its title. |
| [`ai retire-session`](docs/reference/cli.md#ai-retire-session) | Retire a dead session's worktree (its home slot `.worktrees/NAME`, or a probe's): anchor its branch tips, then remove the checkout and its registry entry. |
| [`ai rollback-names`](docs/reference/cli.md#ai-rollback-names) | Session names: copy every hold and rename the fleet's Dolt database has and the frozen old tree lacks back onto the old tree in one commit, with Dolt writes off, restoring its schema-1 policy once the policy file names the git tree again; refuses, writing nothing, if one cannot be kept there |
| [`ai seed-name-verdicts`](docs/reference/cli.md#ai-seed-name-verdicts) | Session names: apply the owner's approvals from a seed file, after checking it part by part against the owner-approved oracle the cutover record pins |
| [`ai session-reaper`](docs/reference/cli.md#ai-session-reaper) | Independently managed stale-session reaper |
| [`ai session-reaper start`](docs/reference/cli.md#ai-session-reaper-start) | Register the stale-session reaper with Circus |
| [`ai session-reaper status`](docs/reference/cli.md#ai-session-reaper-status) | Show stale-session reaper status |
| [`ai session-reaper stop`](docs/reference/cli.md#ai-session-reaper-stop) | Stop the stale-session reaper |
| [`ai sessions`](docs/reference/cli.md#ai-sessions) | List sessions and manage their run state, relaunch and publication. |
| [`ai sessions boot-unit`](docs/reference/cli.md#ai-sessions-boot-unit) | Manage the one-shot boot relaunch service (macOS and Linux) |
| [`ai sessions boot-unit install`](docs/reference/cli.md#ai-sessions-boot-unit-install) | Write the boot relaunch service and enable it, or disable and remove it, as session_relaunch.on_boot (or -b/--on-boot) asks |
| [`ai sessions boot-unit status`](docs/reference/cli.md#ai-sessions-boot-unit-status) | Report whether the boot relaunch service is installed, current and enabled |
| [`ai sessions boot-unit uninstall`](docs/reference/cli.md#ai-sessions-boot-unit-uninstall) | Disable and remove the boot relaunch service |
| [`ai sessions census`](docs/reference/cli.md#ai-sessions-census) | Print the live interactive Codex sessions this launcher manages as a JSON array of {thread_id, registry_record_id} rows. |
| [`ai sessions enrol`](docs/reference/cli.md#ai-sessions-enrol) | Give an existing live session a validated restart recipe. |
| [`ai sessions list`](docs/reference/cli.md#ai-sessions-list) | List sessions as a table grouped by host, active sessions first: every session in scope, active and inactive, unless a filter narrows it. |
| [`ai sessions mark`](docs/reference/cli.md#ai-sessions-mark) | Record a session's run state in the registry: running, or exited with a cause (-c) and optional JSON evidence (-e) |
| [`ai sessions policy`](docs/reference/cli.md#ai-sessions-policy) | Set a local session's boot relaunch policy as its owner's choice and queue publication. |
| [`ai sessions prune`](docs/reference/cli.md#ai-sessions-prune) | Check this host's registered sessions against tmux, checkouts, transcripts, heartbeats and name holds. |
| [`ai sessions publish`](docs/reference/cli.md#ai-sessions-publish) | Publish a session snapshot to the configured repo. |
| [`ai sessions publish-timer`](docs/reference/cli.md#ai-sessions-publish-timer) | Manage the background publication timer |
| [`ai sessions publish-timer install`](docs/reference/cli.md#ai-sessions-publish-timer-install) | Install and enable the background timer that publishes session state; removes it instead when no publication repo is configured |
| [`ai sessions publish-timer status`](docs/reference/cli.md#ai-sessions-publish-timer-status) | Report whether the publication timer is installed, current and active |
| [`ai sessions publish-timer uninstall`](docs/reference/cli.md#ai-sessions-publish-timer-uninstall) | Disable and remove the publication timer |
| [`ai sessions relaunch`](docs/reference/cli.md#ai-sessions-relaunch) | Relaunch recorded sessions detached, without a terminal application. |
| [`ai sessions render-title`](docs/reference/cli.md#ai-sessions-render-title) | Render a plain-text terminal window title from Antigravity stdin JSON |
| [`ai sessions repair-policy`](docs/reference/cli.md#ai-sessions-repair-policy) | Give this host's sessions left at an unattributed never the default boot policy auto. |
| [`ai sessions stop`](docs/reference/cli.md#ai-sessions-stop) | Stop a managed session so its wrapper does not relaunch the agent |
| [`ai sessions wind-down`](docs/reference/cli.md#ai-sessions-wind-down) | Stop a running session for a maintenance window. |
| [`ai set-name-status`](docs/reference/cli.md#ai-set-name-status) | Session names: set the general status of one or more names in one commit; only approved names are picked, unreviewed is every name nobody has ruled on, rejected is never picked or taken by hand |
| [`ai set-name-verdict`](docs/reference/cli.md#ai-set-name-verdict) | Session names: approve or reject names for one repository, host or session only; a scoped rejection keeps the name out of picks there, a session approval lets that session take it by hand |
| [`ai set-name-writes`](docs/reference/cli.md#ai-set-name-writes) | Session names: turn ordinary writes to the fleet's Dolt database on or off in one Dolt commit; turning them on refuses unless the policy is schema 2 on Dolt and the old ref still equals its frozen tip |
| [`ai set-restart`](docs/reference/cli.md#ai-set-restart) | Set or clear a session's restart overrides. |
| [`ai setup`](docs/reference/cli.md#ai-setup) | Install direnv, tmux and zsh for sessions; pick this clone's CLAUDE.md |
| [`ai show-launch-logs`](docs/reference/cli.md#ai-show-launch-logs) | Print the newest launch log of SESSION, or list them all with -l/--list. |
| [`ai show-name-config`](docs/reference/cli.md#ai-show-name-config) | Session names: print each naming setting, its value and the layer that set it |
| [`ai ssh`](docs/reference/cli.md#ai-ssh) | Open an interactive SSH shell on ALIAS, or the configured default when omitted |
| [`ai sync`](docs/reference/cli.md#ai-sync) | Sync CC session data (JSONL + memory files) across machines |
| [`ai sync cleanup`](docs/reference/cli.md#ai-sync-cleanup) | Remove stale transcript copies and orphan lock dirs from worktree CC dirs |
| [`ai sync conflicts`](docs/reference/cli.md#ai-sync-conflicts) | List unresolved conflict files and recent conflict log entries |
| [`ai sync pull`](docs/reference/cli.md#ai-sync-pull) | Pull from the staging repo and apply it to the local CC projects dir. |
| [`ai sync push`](docs/reference/cli.md#ai-sync-push) | Push local CC data to the staging repo and server. |
| [`ai sync repair-worktree`](docs/reference/cli.md#ai-sync-repair-worktree) | Copy every conversation from a project's main CC dir into a worktree's CC dir, so the worktree session can resume them. |
| [`ai sync resolve`](docs/reference/cli.md#ai-sync-resolve) | Resolve accumulated conflict files: delete transcript conflict backups and merge memory conflicts. |
| [`ai sync watch`](docs/reference/cli.md#ai-sync-watch) | Listen for pull requests from other machines and run `ai sync pull --force` on each. |
| [`ai sync-names`](docs/reference/cli.md#ai-sync-names) | Session names: regenerate and publish the available-name list when this checkout's naming policy is newer |
| [`ai telemetry`](docs/reference/cli.md#ai-telemetry) | Telemetry writer daemon |
| [`ai telemetry writer`](docs/reference/cli.md#ai-telemetry-writer) | Run the telemetry writer daemon |
| [`ai tunnel`](docs/reference/cli.md#ai-tunnel) | autossh SSH tunnels to the remote server |
| [`ai tunnel start`](docs/reference/cli.md#ai-tunnel-start) | Start an SSH tunnel |
| [`ai tunnel status`](docs/reference/cli.md#ai-tunnel-status) | Show running SSH tunnels |
| [`ai tunnel stop`](docs/reference/cli.md#ai-tunnel-stop) | Stop an SSH tunnel |
| [`ai unretire-identity`](docs/reference/cli.md#ai-unretire-identity) | Restore a retired session name on its owning machine. |
| [`ai update`](docs/reference/cli.md#ai-update) | Update a local-clone install (git pull + uv tool install); PyPI: ai upgrade |
| [`ai upgrade`](docs/reference/cli.md#ai-upgrade) | Upgrade a PyPI install (uv tool upgrade); local clone: ai update |
| [`ai watch-vpn`](docs/reference/cli.md#ai-watch-vpn) | Run the VPN watch daemon |
| [`ai ws`](docs/reference/cli.md#ai-ws) | Workspace-wide operations across all repos |
| [`ai ws pull`](docs/reference/cli.md#ai-ws-pull) | Pull/rebase all repos and worktrees in a VS Code workspace file |
<!-- cli-index:end -->

### Session management

```bash
ai c <name>            # Start/resume Claude Code session
ai g <name>            # Start/resume Antigravity (agy) session
ai p <name>            # Start/resume pi session
ai cx <name>           # Start/resume Codex session
ai c <title> -r        # Resume an existing session by name; refuses, creating nothing, if none exists
ai c -t [NAME]         # Throwaway probe or test session: no name, no canonical worktree, no boot relaunch
ai c -b/--bare         # Run bare (no tmux wrapper)
ai c -A/--split        # Start detached and attach in an iTerm2 split of this pane, keeping focus (macOS)
ai c -o/--once         # Run once (no auto-resume loop)
ai c -n/--notify       # Fire system notifications on task completion
ai c -s/--sandbox      # Explicitly enable sandboxing
ai c -W/--no-worktree  # Disable git worktree isolation
ai c -q/--quiet        # Suppress launch progress (warnings and errors still print)
ai c -v/--verbose      # Add skipped steps, resolved paths and timings to the launch progress
```

Without a terminal on stdin, tmux launches leave the session detached and return 0
after confirming a live pane. Launch failures still return nonzero; attach later
with `ai attach <session-name>`. With a terminal, launches attach as usual.
Bare launches (`-b/--bare`) keep returning the engine's exit status.

Run from a terminal that is already inside tmux, a tmux launch switches that terminal's
tmux client to the new session instead of nesting a second client, and when the session
ends the client goes back to the session it came from, at the shell that ran `ai c`.
Only a client attached to the pane's own session is switched: launched from a pane no
client shows, the new session runs detached, no other terminal moves, and the launch
returns 0 after printing how to attach. Where the server `TMUX` names does not know the
pane, the launch refuses before it reserves a name or touches a worktree; launch from a
terminal outside tmux, or use `-b/--bare` to run the agent in the current pane.

However a tmux session ends, the terminal returns to the shell that ran `ai c` and the
terminal pane stays open; no shell is left inside tmux.

A `-o/--once` session runs the agent on the pane's own terminal and, when the agent ends,
records why (its exit status, the signal that ended it, or why it could not start) in the
launch log, which is the only trace a detached session leaves.

#### Resuming an existing session by name

```bash
ai c myrepo-box-ada -r          # the full title, first-name suffix
ai c ada -r                     # the first name alone
ai c myrepo-box-2 -r            # the full title, legacy index suffix (named before human names)
ai c myrepo-box-chief-1 -r      # a labelled index title
ai c myrepo-box-ada -R -r       # a session on the remote host; add -m MACHINE for another one
ai c -F -r                       # the firstmate on this machine (`ai c -F -R -r` on the remote one)
```

`-r/--resume NAME` reaches the session NAME names on the machine that runs it, whatever
suffix its title uses. A running tmux session is attached. A stopped one, whose tmux
session is gone but whose worktree or Claude Code transcript is still there, is
relaunched under the same title, which resumes its worktree, branch and conversation. A
session named before the name registry has no registry row and is found the same way,
by its worktree. With `-R` the launcher asks the remote host for that session, and the
remote host answers only with one that exists there.

Numbered Codex slots (`ai cx 1`) retain the native thread ID confirmed by Codex's
`SessionStart` hook. Restart uses `codex resume <recorded-id>`, including when a newer
thread exists in the same directory. Version 2 slot records keep confirmed history
separate from an in-flight launch and its process identity. Quitting before the first
prompt no longer strands a slot: after the old writer exits, relaunch logs the abandoned
launch and resumes confirmed history, or starts fresh if none was confirmed. A live
writer collision or unreadable writer identity refuses. Old record schemas also refuse.
A slot with no record resumes the thread that already carries the session's name in
Codex's own index (named by `/rename`), when that thread's rollout is in the slot's
directory. A launch that resumes no named thread is named once by typing `/rename <name>`.

A null hook transcript path leaves the thread live-only. It becomes resumable only
through a later event for that exact thread with a path, or an exact thread-ID rollout
match under the slot's native sessions directory. Otherwise relaunch uses the last
proved resumable thread, or starts fresh. Missing or ambiguous confirmed persisted
history refuses; directory-only slots are never adopted automatically. A live tmux
pane remains attachable independently. The launch trampoline requires POSIX exec;
Windows refuses because writer identity continuity is unverified there.

The versioned hook contract covers Codex 0.169.0, 0.171.0 and 0.172.0; unsupported versions report unknown.
The stable hook command is `ai internal codex-session-confirm`; launch identity travels
through the child environment rather than hook arguments. `ai internal codex-hook-contract`
prints the versioned declaration, key and expected hash for a policy installer to verify
against Codex's `hooks/list` before approving that exact hook. Until installed, normal
hook trust can leave a launch unconfirmed. SessionStart runs at the first accepted turn.
A fresh untrusted Git project still requires separate directory consent. See the
[session-client contract](docs/plans/session-name-identifiers-phase-3-notes.md#codex-slot-identity-contract).

When no session holds NAME, `-r` exits 1 before it reserves a name, creates a worktree,
branch or transcript, or asks the remote host to allocate anything. The refusal lists
the closest existing titles and the command that starts a new session instead. A name
registry that cannot be read is a refusal with the read error, never a new name.
`-d/--dry-run` with `-r` makes the same decision locally and plans an attach, a relaunch
or the refusal; a remote dry run contacts no host, so the remote host decides at launch.

Without `-r`, a positional NAME that is not an existing title is the label of a NEW
session: `ai c cos` starts `myrepo-box-cos-rae`. The launch says so in its `new session`
line before it creates a worktree or a tmux session, so a mistyped resume is visible.
`ai locate-session TITLE` and `ai list-names` also report the sessions named before the
registry, each with the command that resumes it.

#### Probe and test sessions

```bash
ai c -t                         # myrepo-box-probe-1
ai c -t smoke -b                # myrepo-box-probe-smoke-1, bare
ai c -t -d                      # plan the probe launch; writes nothing
```

`-t/--probe` launches a session for a probe or a test run that nothing treats as a
session home. It is named by index under the `probe` label and reserves no first name.
Its worktree is made outside the repository, under the per-user state directory
(`probe-worktrees/<repo>-<digest>/<title>`), and is not recorded in the canonical-worktree
registry, so deletion guards do not protect it and an editor scanning the repository does
not find it. Probes have no run record and stay out of session lists, published snapshots,
boot relaunch, and iTerm2 restore. Older probe records are cleaned up once the session
ends. `-t` refuses `-r`, `-N`,
`-w`, `-u`, `-S`, `-F` and `-R`, each of which would name, reach or host a canonical
session; run `ai c -t` on the remote host itself for a remote probe.

When a test must exercise a canonical session, use the `test` label, for example
`ai cx test --name NAME`. Its title has the form `myrepo-box-test-NAME`; the marker
counts toward the session-name length limit. Automated launches detected through
`CI` or `PYTEST_CURRENT_TEST` warn if neither the marker nor `-t` is present.

Once the probe has exited, `ai retire-session <title>` removes its worktree with the same
checks and anchors as a session home's, keeping its `probe-<title>` branch; the ordinary
git commands (`git -C <repo> worktree remove <path>`, `git -C <repo> branch -d probe-<title>`)
work too. The launcher never removes them itself. A probe is never relaunched at boot,
but inside tmux it restarts after an exit like any session. Design:
[docs/designs/probe-sessions.md](docs/designs/probe-sessions.md).

#### Auto-restart and stopping a session

Inside tmux, the wrapper restarts the agent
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
read at each exit, so an edit applies at the next one. A session whose relaunch policy its
owner set to `never` (`ai sessions policy <slug> never`) is not restarted either, and the
exit says so. A running probe follows `[session] auto_restart`.

#### One systemd scope per session (Linux)

On Linux with a running systemd user manager, the wrapper starts each agent in a transient
scope under a slice of its own session, `ai_cli-<session>.slice`, with the session name
escaped as `systemd-escape` does (`session-1` becomes `ai_cli-session\x2d1.slice`). It runs
`systemd-run --user --scope --quiet --collect --slice=<slice> -- <command>`, outermost, so the
restart, environment and display wrappers still apply inside it.

Claude Code puts the cgroup it runs every Bash tool command in, `claude-code-bash`, next to
its own cgroup. Without a scope every session started from one service shares that cgroup
and its memory limit, so one session's heavy command reclaims and swaps the memory of every
other session's tools. In its own slice each session gets its own `claude-code-bash`. No
memory limit changes; only where the agent runs.

`systemd-run --scope` executes the command in its own process, so the pid the wrapper
records and signals is still the agent's. The wrapper uses a scope only when `systemd-run`
is on `PATH`, `$XDG_RUNTIME_DIR/systemd/private` is a socket (the user manager is running)
and the session state directory is writable. When `systemd-run` fails before it starts the
command (the user bus is unreachable, the scope cannot be created), the agent starts again
at once without a scope, the session prints a warning, and the session stops trying scopes
until its session shell is replaced. A marker file the command writes as it starts tells
those two cases apart from the agent's own exit. When the session ends, it stops its
slice if no process is left in it. If the agent is still exiting, for example after
`tmux kill-session`, a transient user service started with `systemd-run --user` checks the
slice every 0.2 s for up to 10 s and stops it once it is empty, so the user manager keeps no
empty slice. A slice that still has processes, such as one a newer session of the same name
now uses, is never stopped. macOS, Windows and Linux without a systemd
user manager start the agent as before. Turn scopes off with
`[session] per_session_scope = false`; it is read when the session script is written, so an
edit applies at the session's next launch.

#### Restarting an idle Claude Code session

```bash
ai -Y session-1                    # Check every restart gate and passive trigger
ai --restart-check session-1 -j     # The same report as JSON
ai -X session-1                    # Restart by custom title
ai --restart-session <session-uuid> # Or by conversation UUID or tmux session name
ai c 1 -p myproject -X             # Resolve the existing launch slot; create nothing
ai c 1 -R -p myproject -X          # Resolve and restart on the configured remote host
ai -X                              # Inside the target pane: detach, then wait for idle
```

`-X/--restart-session [TARGET]` and `-Y/--restart-check [TARGET]` work at the top
level and on `ai c`. `-j/--json` selects structured output. An absent or ambiguous
target refuses. A self-restart returns immediately after starting a detached helper;
the helper owns the lock and applies the same gates after the current turn ends.
Check mode never signals, injects, refreshes a script or publishes a restart request.

Automation can add `-E/--event-completion` to `-X/--restart-session`, including on
`ai c` and remote restarts. This mode always writes one JSON object to stdout.
It returns 0 with `reason: "started"` after the pinned replacement successfully
executes, without polling session records or waiting for bridge registration.
Launch failure keeps exit 1 and the existing `verification-failed` report.
The caller completes readiness through its session-start or bind event.
On Windows, `started` means the replacement process was spawned. Readiness comes
from the bind event, as on every platform.

The receipt includes `session_id` and `restart_session_id` (the preserved
conversation UUID), `replacement_pid` and `replacement_start_time` (the new
engine process), `engine_pid` and `engine_start_time` (the restart actor, for bind
provenance), and `launch_id` (the existing remote launch identity, or `null`).
Birth times are Unix epoch seconds from the process creation clock. Local and
peer verification remain `UNVERIFIED`. The existing gates still apply; a busy
self-restart or a context gate requiring a compaction pre-step refuses immediately
instead of starting a detached helper or waiting for compaction. Without `-E`,
restart output and exit codes are unchanged.

The command requires a live Claude Code process inside a compatible `ai c`
supervisor, an idle registry and completed transcript turn, no pending background
agents or shells, and no unexplained descendant processes. Configured MCP server
trees are allowed. It requires `remoteControlAtStartup = true` in the effective
user, project and local Claude Code settings, without changing those files.
Unknown evidence refuses. Every transcript record is scanned in 64 KiB chunks;
a temporary disk-backed ledger matches background launches and completions across
the entire history. Only the last 8 MiB of complete main-chain records are retained
for turn, compaction and context checks. Missing tail evidence still refuses.
An individual record over 8 MiB, an incomplete or malformed record, a read failure,
a changing file, or an unmatched launch refuses with `background-work`. There is
no history size limit. Temporary ledger files are removed after the scan.

For an allowlisted npx root, helpers must resolve to the root's recorded Node
interpreter (including npm/npx scripts) or a system shell (`/bin/sh`,
`/usr/bin/bash`, `/usr/bin/sh`). Every file named under `~/.npm/_npx` in helper
arguments must have a verified identity stamp in the same allowlist entry.
Uncertified installations, unrelated executables and unreadable processes refuse
with `background-work`; non-npx entries retain their existing behavior.

Context must be at or below 20 percent, or within one assistant turn of an automatic
compaction. Missing usage and unknown model windows do not count as zero.
`context_window_tokens` wins over transcript window evidence. Otherwise, the latest
main-chain assistant usage row's matching `requestedModel` takes precedence: `[1m]`
selects 1,000,000 for known non-haiku models; an untagged request selects the base
table window (200,000 for known models), even when `message.model` has `[1m]`.
Provider prefixes through the last `anthropic.` and trailing Bedrock `-v<digits>:<digits>`
versions are stripped when comparing bases and looking up windows. A malformed or
mismatched request is ignored: fall back to a `[1m]` suffix on `message.model`
(known non-haiku models only), then the model table. Unknown windows require an
explicit override. The status line assumes 1,000,000 for the Claude 5 family, so
its percentage can differ from this gate's. A manual compaction passes only
through the percentage gate.

When context fails and `pre_step = true`, the configured injection adapter submits
`/save-state` once to the target pane. The command waits up to
`compaction_wait_seconds` for a new main-chain `compact_boundary` record; an older
boundary does not qualify. It then requires `settle_seconds` of idle after the
compaction, and rechecks every gate before preparing the pinned restart. The wait
budget allows that additional idle interval. A busy registry, changed process or
supervisor generation, or lost lock aborts the wait. Background work after
compaction refuses with `background-work`; adapter failures and timeouts refuse
with `context`. With `pre_step = false` or no adapter, failing context refuses
without injection. Check mode never runs the pre-step.

Before the `/save-state` pre-step and again in the final assessment, the restart
checks read-only that the local registry record has a valid boot recipe and that
the registry file, directory and existing lock permit acquiring a generation.
Missing records, missing or invalid recipes, and unavailable generation storage
refuse with `no-boot-recipe`, leaving the agent alive without injection or signals.
The check neither adopts legacy sessions nor writes a generation.

For a refreshed child under a pre-feature supervisor, failed generation acquisition
is counted in `<state dir>/session-begin-failures-<tmux session>`. The child waits
1, 2, 4, 8, 16, then 30 seconds before exit 76; later delays stay at 30 seconds.
A successful acquisition resets the counter. On failure 20 it prints one session
warning and parks in one-second waits without retrying or starting an agent.
SIGTERM exits the parked child with status 143; Ctrl+C (SIGINT) exits it with
status 130, within one wait interval. If the old supervisor relaunches that child,
the retained counter makes another failed acquisition park again. Supervisors
that already pass `AI_CLI_RUN_GENERATION` bypass this compatibility path.

The restart pins the exact conversation before signalling, atomically prepares a
compatible replacement child, and sends SIGTERM only to the verified agent PID.
If necessary, SIGKILL follows after the grace period and another identity and gate
check. The pane and supervisor survive. Unsupported running programs refuse with
`supervisor-upgrade-required`. On macOS, compatibility requires proof that the
running shell loaded the inspected script; an already-refreshed script without
readable running-program evidence can require a separately reviewed migration.
Windows process signalling is unsupported: use the configured injection route,
or the command refuses with `no-mechanism`.

If a restart request is fenced after its target exits, the supervisor prints
`ai clear-restart-request REQUEST_ID --reason 'explain recovery'` (`-r` for short).
This command requires a nonempty reason and refuses while the recorded target PID
still has the same birth identity, or its identity cannot be proved. It records
the reason, actor and proof of target absence or PID reuse in the supervisor's
launch log, then removes only that request file so the waiting loop can continue.
If the log cannot be written, the request remains fenced.

On the next check or restart attempt, a failed request is reconciled to `complete`
under the session lock if a live replacement has the pinned conversation UUID
in the same tmux pane, a different PID from the old agent, a matching
recorded process start time, and `VERIFIED` local evidence. The pane must still
belong to the recorded supervisor generation and birth identity, and that
supervisor must be an ancestor of the replacement. The request records the
reconciliation time, replacement PID and evidence kinds; the result records
`failed: false` with reason `reconciled`. Missing, unreadable, unknown or conflicting
evidence keeps the fence and leaves both files unchanged. Reconciliation preserves
`last_restart`, so the existing cooldown is unchanged and can still refuse a retry.
The cooldown always counts from `last_restart`, which is written before the action,
and applies to every outcome: a verified restart, a failed one and a reconciled one.
No command clears it early.

Restart settings are read on every call from `config.toml`:

```toml
[restart_session]
context_threshold_pct = 20
compaction_fresh_turns = 1
context_window_tokens = 0
settle_seconds = 60
min_uptime_seconds = 1800
cooldown_seconds = 3600
term_grace_seconds = 20
relaunch_timeout_seconds = 180
request_lifetime_floor_seconds = 1 # Shortest life of a prepared restart request
mechanism = "kill"                 # "exit" uses the injection adapter
pre_step = true
compaction_wait_seconds = 1800
auto = false                       # Opt in to automatic restart evaluation
auto_interval_seconds = 600
```

A prepared restart request expires `max(request_lifetime_floor_seconds,
term_grace_seconds + relaunch_timeout_seconds)` seconds after it is written, and a
restart that outlives its request is fenced. The floor must be positive. It only
matters when both waits are near zero: it is then the only time left for the work
around them.

With `auto = true`, each supervisor heartbeat starts a detached
`ai internal restart-auto <tmux session>` evaluator when that session's
`auto_interval_seconds` have elapsed (600 seconds by default). The heartbeat does
not wait for evaluation or restart. Interval reservations and evaluation times
are stored in `<state dir>/restart-session/<tmux session>.auto.json`; scheduling
failures retry on a later interval and do not interrupt heartbeat publication.

The evaluator restarts only for a verified newer native installation or the
rendered `Update installed · Restart to apply` notice, or a positively observed
reachability failure: refused socket connection, missing bridge registration,
wrong user title, or a complete local/remote listing proving absence or wrong
identity. Unknown and unobserved results never become restart triggers with age.
Observer timeouts, failed commands and malformed, stale or truncated listings
remain unknown. A mobile-only failure cannot be detected without independent
observation. Each evaluation appends one JSON line containing the tmux session,
trigger verdicts and outcome to `<state dir>/restart-session/auto.log`.

Session health sampling is separate from `auto`. With the default
`mode = "observe"`, each heartbeat interval also starts the same detached evaluator, which
reads one session's process-tree numbers and logs what a recycle would have been. In
`observe` it never signals, restarts or injects anything; `mode = "act"` is described below
the settings block. Set `mode = "off"` to stop sampling. It reads only
`VmRSS` and `VmSwap` from `/proc/<pid>/status`, CPU ticks from `/proc/<pid>/stat`, the
session's age, and the time one passive connect to its messaging socket takes. It never
opens an environment block, a command line or a transcript. The read-only restart check
that runs beside it does read the session's transcript, so every host on the default now
runs one evaluator per session each `auto_interval_seconds`.

```toml
[restart_session.health]
mode = "observe"                 # "off", "observe" (log only) or "act" (recycle a gated session)
never_sessions = []              # tmux session names never proposed
sample_window_seconds = 60       # Shortest span a CPU rate is measured over
assert_samples = 3               # Consecutive samples before RSS, swap or latency asserts
clear_ratio = 0.8                # An asserted trigger clears at this fraction of its limit
age_hours = 48                   # Age counts only together with sustained wasted CPU
idle_cpu_window_seconds = 1800   # How long CPU must stay above baseline with no transcript growth
idle_baseline_samples = 6        # Settled samples whose median is the session's own baseline
idle_margin_pct = 5.0            # CPU points above that baseline that count as wasted
rss_gib = 3.0                    # Tree RSS; 0 disables the trigger
swap_gib = 0.5                   # Tree swap; 0 disables the trigger
connect_latency_ms = 2000        # Messaging-socket connect time; 0 disables the trigger
pressure_skip_avg10 = 10.0       # Host memory pressure (some avg10) at which the full check is skipped; 0 disables
canary_sessions = []             # In act mode only these tmux sessions may be recycled; empty means every eligible session
health_cooldown_seconds = 21600  # Per-session cooldown after any restart before a health recycle
no_benefit_window_seconds = 7200 # A trigger that asserts again this soon after a health recycle blocks another
max_concurrent = 1               # Host-wide health recycles in flight
min_gap_seconds = 900            # Host-wide spacing between two health recycles
max_per_hour = 2                 # Host-wide health recycles per hour
ledger_retention_days = 14       # Days a per-transcript scan ledger is kept after its last write; a positive integer
```

With `mode = "act"` a session whose metric proposes a recycle and whose guarded check refuses
nothing (not a chief, lander or merge coordinator named in `never_sessions`; idle; no background
work; context gates pass) enters the same guarded restart path as `-X`, detached and automatic,
under the session lock. Before it, the evaluator checks the canary list, the health cooldown, the
no-benefit record, and the host-wide pacing ledger `<state dir>/restart-session/health-host.json`;
and just before the signal it reads host memory pressure again and refuses at or above
`pressure_skip_avg10`. A session the operator exited by hand is never relaunched. A refused
recycle spends no pacing budget. Each attempt appends one `health.log` line with `session`, `at`,
`action` (`recycle` or `skip`) and `reason`. Start with `canary_sessions` naming one idle
non-chief session, then empty it to widen.

Each evaluation writes the running streaks to `<state dir>/restart-session/<tmux session>.health.json`
and appends one JSON line to `<state dir>/restart-session/health.log`: the metrics, each
trigger's verdict, `would_recycle`, and the reasons the guarded check would refuse that
session now. An unreadable metric is reported as unknown and never asserts a trigger; in
`act` mode it vetoes only a recycle proposed by a trigger that reads it, so an unknown
`cpu_baseline` blocks `wasted_cpu` and `age` but not `rss`, `swap` or `responsiveness`. An
invalid `[restart_session.health]` table turns sampling off.

Wasted CPU is CPU above the session's own settled baseline, not an absolute floor: the
baseline is the median of its last `idle_baseline_samples` samples taken while its transcript
did not grow (only the file's size is read), and a sample more than `idle_margin_pct` points
above it never enters the baseline. CPU stays above that line for `idle_cpu_window_seconds`
with no transcript growth before the session counts as wasting CPU; until a full baseline
exists the session is unknown, never idle. The full guarded check runs only for a session a
metric proposes to recycle, plus one other session per interval chosen round robin: that
line carries `"sample": true`, is measurement only and is never acted on. The host memory
pressure is read first on every evaluation; at or above `pressure_skip_avg10` the full check is
skipped for every session, the cheap `/proc` metrics still run, and the line carries
`"evaluated": false` with the refusal `host-pressure`. An unreadable pressure never skips.

Automatic restarts use the same pre-step, idle/background/context gates, shared
lock, conversation pin and cooldown as `-X`. Failed replacement verification
suppresses automatic retries until passive verification succeeds or the operator
retries manually. Enable automation only after every external restart actor uses
the shared lock and cooldown protocol below.

External commands are argv arrays in `restart-session.d/*.toml` beside the config
file. Duplicate adapters refuse. Placeholders are expanded as individual arguments,
without a shell: `{tmux_pane}`, `{tmux_session}`, `{session_id}`, `{title}`, `{command}`.

```toml
[inject]
argv = ["python3", "-m", "example_injector", "--pane", "{tmux_pane}", "--command", "{command}"]

[observer]
argv = ["ssh", "host-b", "list-sessions-as-seen-from-here"]
```

An installer can additionally write `restart-session.d/mcp-servers.toml` to
recognize configured servers whose wrappers exec another program or rewrite the
process title. The file is a trust artifact: generate it from verified installed
server configuration and verified runtime forms, never from arbitrary live
children. The consumer does not generate or learn entries. Missing files preserve
the configured-command/shebang checks. Invalid files or stale/unreadable stamps
refuse with `background-work` and a diagnostic naming the entry and requesting
that the allowlist be regenerated. All entries are validated on every check,
even if a matching process is absent; there is no fallback around stale stamps.

Version 1 has integer `version = 1` and a `servers` array (empty is valid).
Each server requires a unique nonempty string `name`, an absolute canonical
`executable` path, a nonempty string array `argv`, and a nonempty `identities`
array. `argv` must equal the entire process command line returned by
`psutil.Process.cmdline()`, including argv[0] and any blank arguments left by a
rewritten title. argv[0] must be nonempty. There are no wildcards, prefixes,
placeholder expansion, shell parsing or optional arguments. The executable
reported by `psutil.Process.exe()` must resolve to `executable`; trusting argv[0]
alone is insufficient.

Each identity requires an absolute canonical `path` (resolve symlinks before
generating), integer nonnegative byte `size`, and lowercase 64-digit `sha256` of
the file's complete bytes. Paths must be unique within an entry, and the
executable must have a stamp. The installer must also stamp the server's script
and any tool implementation whose upgrade should invalidate the entry, including
scripts hidden by a rewritten title. Their paths in argv, when visible, must be
recorded exactly. Stamp failures require regeneration after verifying the new
installation; never refresh stamps merely to make a live child pass.

For example, an exec-wrapped notifier has argv
`["/opt/example/python", "-P", "/opt/example/notifier.py", "mcp-adapter"]`, executable
`/opt/example/python`, and stamps for both files. A title-rewritten tool can have
argv `["npm exec example-tool", "", ""]`, executable `/opt/example/node`, and stamps
for both node and the installed tool script. Record the actual verified number of
blank arguments; it is not inferred. Use native absolute paths on Windows. A
complete TOML contract example is in
[tests/fixtures/restart_mcp_servers.toml](tests/fixtures/restart_mcp_servers.toml);
its empty-file stamps are placeholders to replace with installation measurements.

Only a matching direct child born from 0 through 60 seconds after the agent is
allowed as a server root; its own subtree is then allowed. Unknown, late or
unreadable roots still refuse, as do unfinished transcript tasks. Installing this
file does not relax registry, background task, turn, context or supervisor gates.

The injection adapter submits `/exit` for `mechanism = "exit"` or unavailable
signal access. It must preserve the session when background work is reported.
A non-zero exit refuses; a zero exit still requires replacement verification.
For `/save-state`, the adapter must return JSON with `state` set to `SENT`,
`STARTED` or `COMPLETED`, `submitted` set to `true`, and exit zero. `QUEUED` with
exit 2, `submitted` set to `true`, and `landing` set to `queued` waits within the
same compaction deadline; without new compaction evidence it refuses with reason
`context`, reporting that save-state was queued and never observed to compact.
`HELD`, invalid queued results and other outcomes refuse immediately without
retrying injection or signalling. The report
includes the adapter's protocol state and exit code; arbitrary diagnostic output
is omitted. A successful submission still requires new compaction evidence and
all restart gates to pass.
During the wait only, an unreadable or changing transcript or an unfinished background launch
skips that pass within the existing compaction deadline and settle extension, resets the
settle interval to require readable evidence with every launch finished, and is named in the timeout
detail if it affected the last pass; pre-injection reads, the final assessment and every other
gate retain their immediate refusals.
The observer returns JSON with `status` (`seen`, `absent`, `unknown`), `complete`,
`observed_at` (epoch seconds or an ISO timestamp with a timezone) and `rows` carrying
`session_id`, `title` and, where available, `bridge_session_id`. Evidence must be
observed during the current invocation and identify the replacement conversation
and expected title. Duplicate or mismatched identities fail. Failed commands,
timeouts, malformed, stale or partial listings remain unknown.

The report separates `local`, `peer`, `message_delivery` and `mobile` verdicts.
Local verification requires the replacement's exact UUID, user title, bridge
registration, passive messaging socket connection and complete local agent listing.
Only agent rows matching the target UUID or title participate in identity checks;
unrelated rows with a missing PID or incomplete identity do not block verification.
A matching row must have a non-empty UUID and title and an integer PID greater
than 1. Malformed matching rows remain unknown, and a replacement-verification
timeout names their invalid fields in the report detail. Duplicate matches and
PID, UUID or title mismatches still fail; incomplete or truncated listings remain
unknown.
Without verified peer evidence the result is non-zero `verification-incomplete`,
even after a local restart. Message delivery and mobile visibility remain
`UNVERIFIED` until independently observed.

All restart actors must hold the same exclusive OS lock at
`<state dir>/restart-session/<tmux session>.lock` through revalidation, any pre-step,
action and verification. Never unlink or replace that lock file. A separate atomic
`<tmux session>.json` records `last_restart`, conversation and outcome, including
failed attempts. Cooldown expiry does not authorize automatic retry after failed
verification. The durable `.request.json` and per-request `.launched` receipt fence
an interrupted or failed resume; no title lookup or fresh-conversation fallback is
allowed. A manual retry validates the same live conversation before replacing its
failed request. An incompatible or no-longer-live target needs operator recovery;
do not remove a request merely to bypass its refusal.

#### Session names

A session's name is its worktree directory (`.worktrees/<name>`), its branch
(`wt-<name>`), its transcript title and its pinned task list. A new session always
takes a human first name (below). Sessions started before first names carry an index
instead, `{repo-alias}-{host-alias}-{optional-slug}-{N}`, and still reattach by it:

```bash
ai c 3          # the existing session myrepo-box-3; refused when no session holds it
```

##### Human session names

With human names on, a new session ends in a short first name instead of `N`:
`{repo-alias}-{host-alias}-[{label}-]{name}`, for example `myrepo-box-ada` or
`myrepo-box-review-ada`. The name is unique on every machine that shares a name
registry, so "the ada session" names one session wherever it runs.

```bash
ai c                # myrepo-box-ada: the shortest free name, then one sharing the alias's letters
ai c review         # myrepo-box-review-ada
ai c -N cleo        # myrepo-box-cleo: choose the name yourself (the label stays positional)
ai c -N cleo review # myrepo-box-review-cleo
ai c ada            # reattaches to myrepo-box-ada if this repo holds it here; never creates it
ai c 3              # the existing index session myrepo-box-3; refused when none holds it
```

| Flag | Effect for this launch |
|---|---|
| `-N/--name NAME` | Use this first name. It is never passed to the engine. |
| `-a/--allow-name` | With `-N`: add the name to the database without asking, keeping a dictionary word in `keep_names`. |
| `-w/--with-name` | With a label, keep a first name after it. |
| `-u/--no-name` | With a label, drop the first name: `myrepo-box-review`. |
| `-S/--session-names` | Use a first name, whatever the config says. |

A name is picked from the name database: a generated list of first names of 3 to 4
letters with common English words removed, plus any name added by hand. The picker
never hands out a held name, a name one typo away from a held name, or a name whose
title would be a prefix of another session's. A name you choose with `-N` passes the
same checks. On a database registry (the local SQLite one, or the fleet's Dolt one) each
name also has a general status, `unreviewed`, `rejected` or `approved`, and may be approved
or rejected for one repository, host or session only. The picker hands out only approved
names that no verdict rejects for the launch, and refuses when the status data cannot be
read. A name you choose needs no approval, but a rejected one needs a session approval,
and a scoped rejection always refuses it. If it is not in the database yet, `ai` asks
`cleo is not in the name database. Add it? [y/n, or type another name]`. The generated
list leaves out every lower-case word in a pinned spell-checker dictionary, so a real
first name that is also a word (dale, dirk) is left out too; choosing one asks
`dale is also an English word. Use it as a name anyway? [y/n, or type another name]`,
and `y` adds it to the name database and to `keep_names` in the published naming
policy in the same registry commit as the reservation, so it is a name for every host
from then on, and a later `ai sync-names` keeps it. At either question, typing another
name checks that name instead. Answering `n`, or choosing a name that is refused, leads
to `Name to use instead, or "auto" to pick one:`, which takes another name (added
without a second question, or prompted again if it is also an English word), `auto`, or
an empty line to cancel with the original refusal reason (exit 2). A value outside the
limits is refused with the limits printed, and the question repeats until a valid answer,
an empty line, end of input or Ctrl-C (exit 130, nothing created). The same interactive
prompt runs on the local terminal for remote `-R` launches as well. Without a terminal
there is no one to ask, so a refused or
unknown name exits 2: `ai c -N NAME --allow-name` answers yes to either question
without asking, and `ai add-name NAME` (with `--allow-word` for a dictionary word) adds
one first. A name held by another session, a repo or host alias, or outside the limits
is refused whatever the flags. A name one edit from a held name is refused too, unless the
owner approved it with `ai add-name --owner-approved NAME`, which keeps it in the published
`keep_names`.

Settings live in `[session_names]` in `config.toml`. A new config file ships every
key there commented out, so the shared registry's `[hosts.<host id>]` and
`[defaults]` decide, and with neither, names are on. Uncomment a key to override
them on one machine. With names off, a launch that would start a new session is
refused, naming the setting that turned them off; an existing index session still
reattaches:

```toml
[session_names]
# enabled = true            # AI_CLI_SESSION_NAMES=1 or 0 overrides it
# name_with_label = "keep"  # or "drop"; AI_CLI_SESSION_NAME_WITH_LABEL overrides it
# min_name_length = 3       # used only where no shared name registry exists
# max_name_length = 4       # used only where no shared name registry exists
# registry_push_timeout_seconds = 60   # one push to a shared registry
# registry_clone_timeout_seconds = 60  # a host's first clone of a Dolt registry (300 on Windows)
```

A fetch of a shared registry runs under the `[retry.registry_fetch]` policy instead
(see [Retries](#retries)).

An older release seeded these four keys active. The first `ai` command after an
upgrade comments out each one that still holds its seeded value, says so on stderr,
and keeps any key you changed. It does this once: a key you set again afterwards stays.

The registry is the first repository under the projects directory that ships
`config/session-names.toml`. That file names a git ref, and every machine reserves
names on it with a fast-forward push, so two machines can never take the same name.
It also sets the length limits for every machine that uses it, plus per-host
`enabled` values in `[hosts.<host id>]` and defaults in `[defaults]`. With
`registry_backend = "dolt"` and `schema = 2` the registry is a Dolt database on its own ref
of that repository's remote (`registry_dolt_ref`, default `refs/dolt/session-names`), reached
through the `dolt` program, which each such machine needs installed. With no such
repository, the registry is a local SQLite file seeded with the shipped list, every name
approved.
`ai show-name-config` prints each setting with the layer that set it.

Offline, a launch takes one of the spare names its machine reserved earlier and
prints `offline: using reserved spare <name> (<cause>)`, where the cause is the fetch or push
failure or the lost race that sent it to the spares, to the terminal and the launch log; with
none left it refuses before
creating anything. The next `ai` command that reaches the registry publishes the
activation.

| Command | Effect |
|---|---|
| `ai show-name-config` | Each naming setting, its value and the layer that set it. |
| `ai add-name NAME [-r/--reason TEXT]` | Add a name to the database without a prompt. |
| `ai remove-name NAME` | Remove a name that was added by hand, unless it is held. |
| `ai sync-names [-d/--dry-run]` | Regenerate the list when this checkout's naming policy is newer than the published one. |
| `ai reconcile-names [-t/--title T] [-d/--dry-run] [-j/--json] [-q/--quarantine INVENTORY]...` | Publish offline activations, release names whose worktree and transcript are both gone, and top up spares. During the Dolt cutover, `-q/--quarantine` instead turns each cutover-quarantined spare a host inventory accounts for back into the spare, or the activation, it proves; with `-d/--dry-run` it reports what it would reconcile and writes nothing. |
| `ai release-name NAME` | Release one name by hand, after the same two absence tests; nothing bypasses them. An unactivated spare has no worktree or transcript to test, so it is released when no offline launch has taken it and only by the host that holds it. |
| `ai reassign-name NAME -t/--to HOST -r/--reason TEXT` | Move a name's reconciliation to another host id; the name stays held. |
| `ai check-names [-j/--json] [-c/--cutover]` | Report every held name outside the length limits, grouped by host with the command to run there; exit 1 when one is too long. `-c/--cutover` instead checks that the fleet's Dolt database holds exactly the frozen old tree, the attested seed and the cache-only quarantines, and exits 1 naming each difference. |
| `ai list-names [-j/--json] [-p/--pool]` | Every held name with its title, host, client, kind and general status, and on this machine whether it runs; then each session here named before the registry (`no name`), with the command that resumes it. JSON lists the registry rows only. `-p/--pool` lists every name in the database with its status and holder. |
| `ai set-name-status -a/--actor WHO [-r/--reason TEXT] STATUS NAME...` | Set the general status (`unreviewed`, `rejected` or `approved`) of every name given, in one write; refuses the whole call when one is not in the database. |
| `ai set-name-verdict -s/--scope repo\|host\|session -v/--value V -a/--actor WHO [-r/--reason TEXT] [-d/--delete] VERDICT NAME...` | Approve or reject names for one repository, host or session only, or remove that verdict. |
| `ai find-names [-s/--status S] [-k/--scope KIND] [-v/--value V] [-m/--machine M] [-t/--state STATE] [-H/--history NAME] [-j/--json]` | Names matching every filter, with their verdicts and holder; `-H/--history` lists every past value of one name (fleet Dolt registry only). |
| `ai list-migrations [-j/--json]` | Every recorded rename and its state. |
| `ai import-names [-f/--from-ref REF] [-d/--dry-run] [-q/--quarantine INVENTORY]...` | Copy the git-ref registry into the fleet's Dolt database in one commit, printing what it holds; a second run finds nothing to import. Each `-q/--quarantine` host inventory holds every cached spare the tree does not hold as `cutover-quarantined` in that commit. After a freeze it refuses a ref that moved from its frozen tip. |
| `ai seed-name-verdicts -f/--file PATH` | Apply the owner's approvals from a seed file, each at the scope it was given, once the file matches the owner-approved oracle the fleet repository pins. |
| `ai freeze-names -p/--pre-freeze-tip SHA [-f/--from-ref REF]` | Publish the schema-2 policy snapshot on the git-ref registry, so no client allocates there, and record the frozen tip in the fleet's Dolt database; refuses if the ref moved since `SHA`. |
| `ai set-name-writes on\|off` | Turn ordinary writes to the fleet's Dolt database on or off in one Dolt commit; `on` refuses, naming each failed check, unless the policy is schema 2 on Dolt and the git ref still equals its frozen tip. |
| `ai rollback-names [-o/--output FILE] [-d/--dry-run]` | With Dolt writes off, copy every hold and rename record the Dolt database has and the frozen git ref lacks back onto that ref in one commit. Once the policy file names the git ref again, that commit also restores the ref's schema-1 policy, so it allocates again; until then the ref stays frozen, and a rerun after the switch restores the policy. Refuses, writing nothing, if the ref moved other than by a rollback or one cannot be kept there. |
| `ai list-name-candidates [-r/--repo ALIAS] [-L/--max-length N]` | Free names per length and the letter tiers the picker would use. |
| `ai locate-session NAME [-j/--json]` | Which host holds a session, whether it is active, its worktree, and the messaging rung that reaches it. |
| `ai probe-transcripts [-j/--json]` | Prove each installed client's transcript probe answers `present` for its newest record, `absent` for a fresh directory and `unknown` for a missing store root; a store with no record yet skips `present`; exit 1 when a case fails. |

`ai locate-session ada` reads the name's registry row, then on the host that holds it
the tmux session, the worktree and the transcript. For a session on another host it runs
`fleet-liveness status --session <title>@<host> --json` and prints the session's record as
its word and rung, e.g. `liveness   live (via git-inbox)`. No record, a record it cannot
read, or a probe that runs past 20 s prints `unknown:` and the reason. It also runs `message-transports resolve --target <title>@<host>
--json` for the rung that reaches it. Both are separate tools; when one is not on `PATH`
the command says so and still prints the row. A title no row holds that names a session
on this host from before the registry (an index title with a worktree under
`<repo>/.worktrees/` or a live tmux session) is reported as an unregistered session with
its state, worktree and resume command, and exits 0.

A name is released by the machine that holds it, once the session's worktree and its
client transcript are both proved gone. A store that cannot be read, or a session that
cannot be matched to its record, holds the name. Existing sessions move to human names
with `ai migrate-session OLD --to-name [NAME]` or, for a whole host,
`ai migrate-session --all --to-names` ([details](docs/tools/cc-session-adoption.md));
`ai adopt-session NAME -m/--name FIRST` adopts an outside session into a human-named slot.

`{repo-alias}` is the repository's registered task prefix (`ai register -x`).
Where it comes from a persistent `config/fleet-projects.toml` registry, from
`ai register -x` or from the registration prompt, it must be lowercase letters
and digits starting with a letter, with single hyphens only between them
(`ai-cli`), and at most that registry's top-level `max_length` (6 when absent;
prefer 3 or fewer). Prefixes already in the per-machine `config.toml` tiers keep
resolving as before.

`{host-alias}` is this machine's short alias (lowercase letters and digits
starting with a letter, at most the file's `max_length`, 5 by default; prefer 3
or fewer), resolved at launch from this machine's host id (`AI_HOST`, then
the `[machine] marker_file` when one is configured, then the `[machine] host_id`
recorded in `config.toml`; never the hostname, see "Machine identity" below) by the
first of these that names it:

1. `<projects>/<environment repo>/config/machine-host-aliases.toml`, when
   `[project] environment_repo` names a checkout that exists (`$PROJECTS_DIR`,
   then `[project] projects_dir`, default `~/projects`). When it names the host,
   no other file is read.
2. `config/machine-host-aliases.toml` in any other repository under the projects
   directory, in directory-name order. A repository joins by shipping the file.
   Two of them giving the host different aliases is refused, naming both.
3. `~/.config/ai-cli-utils/machine-host-aliases.toml`

```toml
max_length = 5

[aliases]
my-host = "box"
```

On a machine none of them names, `ai c` in a terminal asks for the alias, prints
the limit and the full path of the file that sets it, and appends the answer
under `[aliases]` in the first of those files that exists (creating the local
file when none does). The edit is parsed and re-resolved before it replaces the
file, so a bad answer or a malformed result leaves the file untouched. When the
file is in a git checkout, commit and push it so every machine sees it.
`ai c --dry-run` asks and plans but writes nothing. Without a terminal (a hook,
an agent shell, `ai update`) the launch is refused with every path checked, rather than given an
invented alias. Sessions named before the host alias joined the name
(`myrepo-3`) still resolve by slot until they are moved with
`ai migrate-session myrepo-3 myrepo-box-3`; nothing new is created in that form.

A machine whose host id changed keeps its older name-registry rows under the old
id, and their titles under its old alias. List the old ids in any of those files
so the machine still owns them:

```toml
[former_host_ids]
my-host = ["my-host-old"]
```

Every id in one entry is the same machine, whichever is current. `ai c NAME` then
reattaches a session recorded under `my-host-old` by its recorded title, and every
other check of whether a session is this machine's (exit, relaunch at boot,
reconcile, audit) reads the same table. A malformed entry is refused at launch,
naming the file.

Choosing between the two verbs: `ai migrate-session OLD NEW` renames a session
already registered in an `ai` slot (worktree, branch, transcript, tasks, memory,
resume state, and its agent worktrees and `wt/OLD/*` branches in every repo
follow the new name); `ai adopt-session NAME` registers a
session that was started outside `ai`, such as a plain `claude` in the repo root.

```bash
ai migrate-session myrepo-3 myrepo-box-3   # rename a registered slot
ai adopt-session myrepo-box-4              # register a session started outside ai
```

A migration carries everything `ai` keys by the session's name or slot, listed
first by `ai migrate-session -n` ([the full table](docs/tools/cc-session-adoption.md#migrating-a-session-that-already-has-a-slot-ai-migrate-session)).
State owned by other tools joins the same run through a hook file in
`migrate-session.d/` under the config directory: each hook is planned with
`--dry-run` before anything is written, can refuse the migration (under `--finish`
it is skipped and reported as pending instead), and runs after the core moves ([hook contract](docs/reference/migrate-session-hooks.md)). An
`ai adopt-session` that retitles the session runs the same hooks the same way.

A migration that finishes then looks for references to the old name left in code and
config. The `[migrate_session] references_command` in `config.toml`, if set, runs once
with `--old OLD --new NEW` and may rewrite them. Then a scan of the repo's tracked files
lists every remaining reference to OLD, or to one of its tmux session names, as
`file:line`. Any reference left makes the run report `finished with leftovers` and exit 1;
the scan never rewrites anything, and a path matching `references_allow` (a rename map,
a naming example) is not counted ([contract](docs/reference/migrate-session-hooks.md#references-left-after-a-migration)).

`ai c NEW` never starts a session whose recorded migration is partial. Before the
worktree or the session exists, it finishes any migration to NEW this host recorded
unfinished and re-plans the ones recorded finished. If a part is still left, it starts
nothing, prints the parts left, and exits 1. The refusal first names the way back into
the session, `ai c NEW -P` (`-P/--allow-partial-migration`), which starts it anyway and
writes the parts left into the launch log, then the
`ai migrate-session OLD NEW --finish -r REPO` command. A pair whose only part left is the
Beads re-key warns with the `--beads-only` command and starts, since that re-key runs while
NEW is live. A relaunch names `ai sessions relaunch NAME -P`; the remote side of `-R` names
`ai c NEW -R -P`
([guide](docs/tools/ai-cli-usage.md#ai-c),
[details](docs/tools/cc-session-adoption.md#migrating-a-session-that-already-has-a-slot-ai-migrate-session)).

A session that is finished for good has its home slot retired by its owner with
`ai retire-session NAME`; no automatic reap removes a session home. The worktree is the
one NAME's run-state record names, so an exited `ai c -t` probe is retired the same way,
else `.worktrees/NAME`. The command
refuses while the session runs (a Claude Code process, its tmux session, or a
heartbeat fresher than the reaper's `stale_after_seconds`), while the checkout
has uncommitted or untracked work, or while its checked-out commit is in neither
its upstream nor `origin/main`. Otherwise it anchors the tips of the checked-out
branch and `wt-NAME` under `refs/preserved/retire-session/`, runs
`git worktree remove`, drops the canonical-registry entry and appends a row to
`session-retirements.jsonl` in the state directory. The branches and the Claude
Code project directory stay ([details](docs/tools/cc-session-adoption.md#retiring-a-dead-sessions-slot-ai-retire-session)).
It ends with this host's name reconcile for NAME, which releases the name once the
transcript is gone too, or prints why it is held.

```bash
ai retire-session myrepo-3 -n   # what would be removed and preserved, nothing written
ai retire-session myrepo-3      # prompts, then retires
```

To remove everything a session left behind and free its name, run
`ai delete-session NAME`. It runs the existing steps in order: stop the session
(`exit-session`'s path, or, for a session the run-state registry does not record, a
tmux session with exactly its name while this host holds its name row), retire its
worktree (`retire-session`), delete each anchored branch whose tip is contained in its
upstream or `origin/main` (any other is kept and named), copy the client transcript into
`session-deletions/` in the state directory and read it back before removing it, then
release the name. The first refusal stops the chain with that step's own message; a
re-run continues from the first step not yet done. Run on another host, a recorded
remote mirror routes it to the owning host; with no mirror it prints the command to run
there.

```bash
ai delete-session myrepo-3 -n   # every artifact, the step that removes it, and what is kept
ai delete-session myrepo-3      # prompts once, then deletes
```

Each `ai c` launch also starts a background `ai reconcile-names` at most once an hour,
so a name whose worktree and transcript were removed some other way is released too.

#### Machine identity

The host id is `AI_HOST`, then the `[machine] marker_file`, then the
`[machine] host_id` the first identified run recorded. It never comes from the
hostname, which on a cloud host names a lease rather than a machine. When nothing
identifies the machine its host id is `unknown`: `ai` says why, and records
nothing in `config.toml`, so the first run that can identify the machine records
it.

An environment that manages several machines can publish a fleet registry that
folds a former id to the machine's current name. `ai` reads
`ai-fleet/machines.json` under the XDG config directory (`$XDG_CONFIG_HOME`, else
`~/.config`) first, and otherwise the committed `scripts/_fleet_machines.py` in
the `[project] environment_repo` checkout, parsed as data and never run:

```json
{"machines": {"my-host": {}}, "aliases": {"my-host-old": "my-host"}}
```

With that registry, a host id of `my-host-old` from any tier resolves to
`my-host`. A session alias in `machine-host-aliases.toml` also resolves to the
full machine name when it identifies one machine. First-time registration writes
that name. An unlisted `[machine] host_id` remains usable and produces a warning
when a fleet registry is published. The registry still rejects unlisted IDs from
`AI_HOST` or the marker.

A machine whose registry entry says `"quota_record": false` is not recorded by
the statusline's `ai quota record` call; any other machine is.

#### What a new worktree tracks

A new session worktree is based on, and tracks, the branch its repository
integrates through — **not** `main` unconditionally. That branch is resolved
config first, then from the repository's own checkout:

1. the `[worktree_upstream]` entry for the repository, if it has one;
2. otherwise the branch the repository's main checkout is currently on.

So a repository sitting on `main` behaves exactly as before, and one parked on a
long-running workspace branch gets worktrees that track that branch. This matters
for a shared repository on a pull-request workflow, where `main` is the branch
nobody pushes to directly.

```toml
[worktree_upstream]
myproject = "workspace"
```

If the resolved branch does not exist on `origin` — a workspace branch that has
not been pushed yet — the worktree is created with **no upstream** and a warning,
rather than quietly falling back to `origin/main`. A missing upstream makes the
first `git push` stop and ask, which is the safe direction. If the branch exists
nowhere at all, or the repository has no `origin` remote, worktree creation fails
loudly instead of guessing.

`direnv` approves an `.envrc` by its path and its content, so a brand new
worktree's `.envrc` is unapproved even when the repository root's identical copy is
approved, and an approved one is blocked again as soon as a sync or a merge changes
it. When `direnv` is installed, `ai` therefore approves the worktree's `.envrc`
before every agent start: in the launcher once the worktree has been created or
reused and synchronized, and in the session script before the first agent start and
before every restart. Each outcome is written to the launch log, and an approval it
made is also printed.

The scope is exactly the worktrees `ai` creates under `.worktrees/` (and probe
worktrees), only their own `.envrc`, and only when that file is **byte-identical to
the repository root's working copy or to the `.envrc` on the upstream default branch
(`origin/HEAD`)**. The repository root, an `.envrc` inherited from a parent
directory, and worktrees registered anywhere else are never approved automatically:
`ai` vouches for a directory because it created it, which is not something it can
claim about a directory it merely launched in. It does not vouch for content that
exists only in the worktree, such as an edit the session itself made.

Both witnesses are files and refs on this machine, so a session that sets out to
forge one can: it can write the repository root's `.envrc`, or point
`origin/HEAD`'s branch at a commit of its choosing in the `.git` every worktree
shares. The check stops a session or a branch editing its own `.envrc`, not that
deliberate forgery; asking the remote on every agent start would close it at the
cost of a network call that fails offline, so it is left documented.

When `ai` is responsible for the worktree's `.envrc` and cannot approve it, because
its content matches neither copy or `direnv allow` fails, no agent starts without
its environment. The launch stops with an error naming the file and the command to
run after reviewing it (`direnv allow <worktree>`), and a running session stops the
way any other stop ends it, instead of restarting its agent. A check that cannot run
at all (a missing or crashed `ai`) stops a restart the same way, naming its exit status. Note that this requires
a matching copy to *exist*, not to be approved: requiring an approved root would make
the feature do nothing on a host where nothing is approved yet. A worktree `direnv`
has already approved is left alone, and a host with no `direnv`, or a worktree with
no `.envrc`, starts as before. Set `AI_CLI_SKIP_DIRENV=1`, `[direnv] enabled = false`,
or launch with `-D/--no-direnv` to turn approval, and the refusal, off.
Targeted session launches (`ai c <name>`, `ai g <name>`, `ai p <name>`, and `ai cx <name>`) do not pause for
unrelated project-registry discovery prompts.

### Listing sessions

```bash
ai sessions                       # Every session, active and inactive, allowed by the machine profile
ai sessions list -t/--status active -c/--client codex,agy  # Active Codex and Antigravity sessions
ai sessions list -H/--host 'host-*' -n/--name 'c-myproject-*'
ai sessions list -F/--sql-filter "client IN ('codex', 'agy') AND status = 'inactive'"
ai sessions list -S/--scope fleet # All publishing hosts when the machine profile permits it
ai sessions list -C/--columns name,client,status -g/--group-by client -s/--sort-by changed:asc,name
ai sessions list -a/--all         # Drop the [sessions_list] filter for one call
ai sessions list -j/--json        # This host's records with earlier_boot_gone, unfiltered
```

The table groups rows by host (this host first) and puts running sessions at the top of each
group. The `CLIENT` column names each session's client: `Claude Code`, `Codex`, `Antigravity` or
`Pi`. Filter flags of different kinds are ANDed with each other and with the SQL-style filter;
the values of one flag are ORed. On a terminal narrower than the table, the columns split into
blocks printed one under another, each holding `SESSION`, the way pandas prints a wide
table. Other hosts' rows come from timestamped copies of their session records that each host
writes to Git with `ai sessions publish` (see [Session boot relaunch](#session-boot-relaunch)).
Personal profiles include their configured machine host group by default. Work, client, and
unclassified profiles show local records only. For group listing in both directions, configure
the same `[machine] session_group_members` on each host. See the
[session listing configuration](docs/reference/sessions-list-defaults.toml).

### Remote sessions

```bash
ai c -R/--remote <name>            # Connect to remote server (uses config)
ai c -R -p/--project myproject <name>  # Specify remote project directory
ai c -R -m/--remote-machine <alias> <name>  # Select a configured remote machine
ai ssh [alias]                     # Open an interactive shell on that machine
```

#### Codex clipboard from a remote shell (Linux)

Codex copies to the native clipboard through the graphical display. A shell reached over
SSH has no `DISPLAY` or `XAUTHORITY`, so a copy from a Codex session started there fails,
even while you are signed in to the same machine's desktop (for example over remote
desktop). When neither variable is set, each Codex start in a supervised `ai cx` session,
fresh or resumed, looks for your desktop session and gives Codex its display. It uses
the pair only when all of these hold:

- logind (`loginctl`) has exactly one session of your user that is `State=active`,
  `Remote=no` and of `Type` `x11` or `wayland`;
- your systemd user manager (`systemctl --user show-environment`) holds a `DISPLAY` and
  `XAUTHORITY`, and an X11 session that names its display names the same one;
- the `XAUTHORITY` file exists, is owned by you and is not older than the session.

Otherwise Codex starts without them and the launch log says why. A `DISPLAY` or
`XAUTHORITY` you set yourself is kept as it is, and only the Codex process gets the pair:
your shell and the tmux environment are untouched. macOS and Windows are unchanged.

### Session boot relaunch

On macOS and Linux, a boot or login job can run `ai sessions relaunch -b/--boot`
to recreate eligible sessions in detached tmux sessions without opening a terminal application.
Relaunch is off by default; configure
`config.toml` under your ai-cli-utils configuration directory:

```toml
[session_relaunch]
on_boot = true
causes = ["host_reboot", "terminal_quit_or_crash", "maintenance_wind_down"]
network_wait_seconds = 120
network_probe = "api.anthropic.com:443" # Empty disables the network wait
# on_boot_by_family.antigravity = true  # Opt in to Antigravity startup relaunch
```

`on_boot_by_family` defaults to `false` for `antigravity` and `true` for `claude`, `codex`,
and `pi`. Each command reads it from `config.toml` when it runs. The family switch also
applies when iTerm2 startup restore would start a stopped session. Boot replay still
requires `on_boot = true`, and finalized manual exits stay down under either family setting.

```bash
ai sessions boot-unit install -d       # --dry-run: inspect exact unit, path and enable/disable plan
ai sessions boot-unit install          # Apply session_relaunch.on_boot from config.toml
ai sessions boot-unit status           # Check installed bytes and service-manager state
ai sessions boot-unit uninstall        # Disable and remove the unit; leave config.toml intact
ai sessions relaunch -b -d             # --boot --dry-run: print each decision and winning veto
ai sessions relaunch --boot            # Recreate eligible owning-host sessions detached
ai sessions wind-down c-myproject-host-1  # Stop it for maintenance; the next relaunch brings it back
ai sessions list -j                    # --json: inspect recorded run state
ai attach c-myproject-host-1           # Attach later from a terminal
```

`boot-unit install` writes only changed bytes with atomic replacement and reports the number
of mutations. Setting `on_boot = false` and running it again disables and removes the unit;
an unchanged installation reports `0 mutations`. Profile installers can pass
`-b/--on-boot true|false` as the desired state; this does not edit the configuration, which
`relaunch --boot` still reads at run time. Both install and uninstall accept `-d/--dry-run`
without changing files or invoking a service manager.

Linux uses a one-shot systemd user service in the XDG configuration directory. It runs when
the user manager starts; boot before login requires user lingering to be provisioned separately.
macOS uses a `RunAtLoad` LaunchAgent in `~/Library/LaunchAgents` at login, with no `KeepAlive`.
Neither unit opens a terminal application. Both capture the absolute installed `ai` entry point,
`PATH`, `HOME`, and absolute XDG directory overrides at installation; reinstall after moving
the executable or changing that environment. Windows refuses boot-unit management.
The captured `PATH` keeps existing directories in order, removes duplicates and entries with
an exact `.worktrees` or `.direnv` path segment, and always retains the installed `ai` directory.

The command waits for each eligible session's recorded directory and configured TCP endpoint,
up to the timeout. It replays the exact stored session name and local launch recipe, including
destination-owned remote sessions, once-only sessions and bare commands hosted inside tmux.
Incomplete legacy recipes are refused with a diagnostic. A session finally exited back to the
shell by hand stays down; `manual_exit` and `unknown` veto every policy, including `always`.
A session stopped by `ai sessions wind-down` records `maintenance_wind_down` and relaunches
under policy `auto` or `always`, unless a profile's `causes` list leaves it out.
Only a session that was running when the host went down is replayed. An exit recorded before
this boot started (other than a wind-down), a reservation an earlier boot made that never
started, and a run an earlier boot's relaunch already kept down are refused as
`... so it was not running when the host went down`. A run from an earlier boot that this pass
does not replay, once tmux and the process table show it gone, is recorded as exited:
`host_reboot` when the reboot ended it, `unknown` when it was already down, so a later boot
never replays it. `ai sessions mark <name> exited -c host_reboot` also settles such a row by hand.
The command also refuses foreign/remote records, deny-boot safety files, existing tmux sessions,
disabled causes and policy `never`. Each boot attempt is durably reserved before launch and is
never repeated in the same boot, even after launch failure. Decisions are logged and stored in
the registry; configured publication uses the existing publisher. Dry runs write and launch nothing.

Use `ai sessions relaunch <slug>` to explicitly restart one stopped session owned by this host,
detached through its recorded recipe, even if boot relaunch is disabled or its policy is `never`.
Live, unknown, foreign and incomplete records are refused; `-d/--dry-run` previews without changes,
and a slug cannot be combined with `-b/--boot`. Both forms refuse a session whose recorded migration
is partial, as `ai c` does, relaunch the rest and exit 1; `-P/--allow-partial-migration` overrides
that. Use `ai sessions policy <slug> <auto|never|always>`
to change a local session's boot policy and queue publication through the existing background timer.
Every boot policy still leaves manually exited sessions down.

A session's policy is `auto` unless someone chose otherwise. With `session_relaunch.on_boot` on,
`auto` and `always` let boot replay bring the session back after an interrupted run (the two
behave the same today); `never` keeps it down at boot, and an explicit
`ai sessions relaunch <slug>` still starts it. The exit cause is kept apart from the policy:
stopping or exiting a session records why it ended and never changes its policy. Each record's
`relaunch_set_by` says who wrote the policy. `ai sessions policy` writes `owner` and stamps
`relaunch_changed_at`; it leaves `changed_at`, the run-state time `ai sessions list` shows as
`CHANGED`, alone. A launch, enrolment or recovery writes `default` and never replaces an `owner`
value. Probe sessions default to `never`; every other session defaults to `auto`.

Older releases gave every enrolled or recovered session `never` without recording who chose it.
After upgrading, preview and then apply the one-time repair on each host:

```sh
ai sessions repair-policy --dry-run
ai sessions repair-policy
```

It changes each local, non-probe record of this host whose policy is `never` and has no
`relaunch_set_by` to `auto` with `relaunch_set_by = "default"`, and prints one line per record.
A record whose policy has an owner, a probe, and any other policy are left alone, and a second
run changes nothing. A `never` set by hand before this release cannot be told apart from the
old default, so it is repaired too; set it again with `ai sessions policy <slug> never`.

A plain `/exit` inside a managed session is a restart: its wrapper relaunches the agent.
Use `ai sessions stop <name>` to end it for good. It writes the wrapper's stop marker for each
tmux session hosting `<name>` whose wrapper is running, sends SIGTERM to the session's Claude Code
process and to any Claude Code process running under those wrappers, even one whose record still
names an older session after a rename (by its recorded pid, and only when the record's start time
proves which process holds it; one it cannot prove is named as still running, not signalled),
then waits up to `-t/--timeout` seconds (default 30) for the wrapper and agent to exit. The
wrapper records the exit as `manual_exit`, so boot relaunch leaves it down. It reports what it
stopped and exits 1, naming what still runs, if the slot is not empty by then; a name with nothing
running is reported and exits 0. `ai migrate-session` names this command when it refuses a live
session. From Python, `ai_cli.session_commands.stop_session(name)` does the same and returns a
`StopReport`.

A scheduled maintenance job ends a session with `ai sessions wind-down <slug>` instead, using
the registry name that `ai sessions list` prints. It writes `maintenance_wind_down` to the
session's record first, then stops it the way `ai sessions stop` does, so the wrapper saves state
through its normal clean exit; that exit keeps the wind-down's cause instead of `manual_exit`.
It waits up to `-t/--timeout` seconds (default 30) and exits 1 if the session is still running or
its record ended with another cause. A session that is not running, unknown, foreign or remote,
or has no complete boot recipe is refused with exit 1 and nothing written. `-d/--dry-run` runs
the same checks and prints the plan without writing or stopping anything. The next
`ai sessions relaunch --boot` brings the session back. The boot unit runs only at boot, so a
window that ends without a reboot runs `ai sessions relaunch <slug>` for each session it wound
down.

### Enrol an existing session

Use `ai sessions enrol <name>` to give an existing live tmux session a validated restart
recipe. It prints the recipe and gives the session the default boot relaunch policy `auto`,
keeping a policy its owner set. Preview with
`-d/--dry-run`; an already valid recipe is left unchanged. Enrolment only updates registry
bookkeeping: it never signals, restarts or types into the session.

The command first uses the local registry record's launch argv and working directory,
with the launcher's configured host identity. Without a record, a `c-r-*` session must have
a pane leader running its exact generated `<state dir>/sessions/<name>.sh` script; engine,
name and flags come from that script, the directory from the live pane and the host from
`AI_HOST`. Missing or unparseable script data, invalid recipes and a directory mismatch
are refused without changing the registry. Restart still requires every existing gate,
including `remoteControlAtStartup = true`; enrolment does not enable Remote Control.

After the fixed package is available, run these commands in order on **each**
macOS or Linux host, as the user who owns its tmux server:

```sh
uv tool upgrade --reinstall ai-cli-utils
ai sessions enrol --all --dry-run --json
ai sessions enrol --all --json
ai sessions list --json
```

For a source installation, replace the first command with
`uv pip install --python <tool python> .` from the updated package checkout,
where `<tool python>` is the interpreter of the `ai` tool environment
(`Scripts/python.exe` on Windows, `bin/python` elsewhere). It installs into the
existing environment. On Windows, `uv tool install --force` deletes the
environment's packages first and then fails while any `ai` process is running,
leaving `ai` unable to start. `ai update` is not required for this recovery. A package reinstall alone refreshes validated
sessions on their next existing heartbeat or acquisition call; the explicit
enrolment commands also cover sessions without either call.

On Windows with tmux in WSL's default distribution, run in PowerShell:

```powershell
wsl.exe -- uv tool upgrade --reinstall ai-cli-utils
wsl.exe -- ai sessions enrol --all --dry-run --json
wsl.exe -- ai sessions enrol --all --json
wsl.exe -- ai sessions list --json
```

For tmux in Git Bash, run the macOS/Linux commands inside Git Bash instead.
Native Windows without tmux reports
discovery unavailable; boot relaunch remains supported only on macOS and Linux.

The bulk command (`-a/--all`, `-d/--dry-run`, `-j/--json`) reports each session as
`registered`, `already-registered`, or `skipped` with a reason. In a dry run,
`registered` means **would register**; nothing is written. It validates the live
pane's exact generated script, embedded launch metadata, and any saved metadata.
Legacy supervisors and remote-style names are supported. Missing saved metadata
is recoverable when the generated script supplies it; absent or conflicting
evidence, renamed tmux sessions, and foreign ownership are skipped without guessing.
Discovery failures return a nonzero exit status.

Bulk enrolment preserves existing records, ownership, generations and policy;
newly recovered sessions get the default boot policy `auto`. It atomically regenerates
validated stable scripts, including already registered sessions; running shells
retain their current program until the next child launch. It never signals,
restarts or types into a pane. Repeated runs leave current scripts and records
unchanged. To keep a recovered session out of boot replay, use
`ai sessions policy c-session-1 never`; the configured boot and safety gates still apply.

Template refresh after an update, supervisor generation acquisition, heartbeats, and
`ai sessions relaunch --boot` also attempt bulk recovery automatically, reading
configuration at call time. Automatic recovery is best effort and logs its
decisions; use the explicit command to inspect every skip. A stopped supervisor
or unverifiable session still requires operator attention.

Older acquisition scripts can inherit extended keyboard mode from an agent,
encoding Ctrl+C as text instead of delivering SIGINT. The upgraded acquisition
helper resets terminal input before waiting and records a clean stop recognized
by old supervisors. A child already parked permanently after its twentieth
failure runs only shell `sleep`: it cannot execute upgraded helpers or read a
regenerated script. Enrolment can register it and refresh its script, but waking
that particular child requires a separate operator action; these commands do
not restart it. Regeneration prevents that permanent park on future child starts.

### Cross-machine sync

```bash
ai sync push [-m] [-n] [-v] [-f]   # Push state to remote; aborts if remote has newer files (use -f to force)
ai sync pull [-m] [-n] [-v] [-f]   # Pull remote state to local
ai sync conflicts                   # Show unresolved sync conflicts
ai sync watch [-v]                  # Watch for sync events via NATS
```

Flags: `-m`/`--memories-only`, `-n`/`--dry-run`, `-v`/`--verbose`, `-f`/`--force`

Sync includes transcripts, memory, history, and task JSON files under `~/.claude/tasks/<session-name>/`.
On pull, transcript `cwd` and `originalCwd` fields are rewritten to the receiving machine's configured
`[project] projects_dir` (default `~/projects`) so sessions remain resumable across machines.

### Session recovery

```bash
ai audit-sessions                    # Find titled sessions that cannot resume
ai audit-sessions -a/--adopt         # Adopt every safe session
ai adopt-session <name>              # Adopt one session into this repository
ai retire-session <name>             # Retire a dead session's worktree (home slot or probe)
ai delete-session <name>             # Delete every artifact of a session and free its name
ai migrate-transcript <destination>  # Move a transcript between project roots
```

### Session picker

```bash
ai ls              # Interactive fzf session picker (installs fzf via apt if absent)
ai ls -a/--all     # Show all tmux sessions, not just ai-cli sessions
ai attach <name>   # Attach directly to a named tmux session
```

### Firstmate session

One coordinating session per machine that dispatches to your other sessions and surfaces their blockers, with its `FM_HOME` in a per-machine state directory rather than a repository. `-F/--firstmate` is a mode on every engine command, so the chief can be any agent you launch.

The names that tie a chief to your environment are settings in `config.toml`, read on every launch. None has a built-in default: a chief launch that needs one that is unset refuses and names it. The two alias lists are optional: an alias naming a built-in command or an existing option is refused.

```toml
[firstmate]
project = "myenv"                      # the repository every chief launches into
session_name = "chief"                 # the session-name segment that marks a chief
instance_key_prefix = "example-chief"  # registry key: <instance_key_prefix>/<machine-key>
homes_dir = "myenv/firstmate"     # relative to $XDG_STATE_HOME unless absolute or ~
```

A chief always launches into `project`, whatever repository you run the command from. These examples use the settings above, a project whose task prefix is `env`, and host alias `box`:

```bash
ai c chief                  # Claude chief: a new one takes a first name, session env-box-chief-ada, tmux c-env-box-chief-ada
ai c chief-3                # An index chief started before first names: env-box-chief-3; `ai c chief 3` is the same
ai c 3 -F/--firstmate           # The same index chief through the flag
ai c chief -p env           # -p may name the chief's project (by alias, prefix or directory), never another
ai c --firstmate review         # Optional suffix: env-box-chief-review-ada
ai p --firstmate                # Same mode on Pi: tmux p-env-box-chief-ada (likewise `ai g`, `ai cx`)
ai c -F                      # Shorthand for `ai c --firstmate` (takes the same optional suffix or N)
ai c -F -k/--machine-key K  # Machine key naming the chief home (default: $AI_MACHINE_ID)
ai c -F -H/--fm-home DIR    # Use an explicit chief home instead of <homes_dir>/<key>
ai c -F --dry-run           # Print the resolved plan; registers and starts nothing
ai c chief -R -m box        # Run the chief on remote machine `box`: named, homed and registered there
ai c -F -R -m box            # Same, through the shorthand
ai c -F 1 -r -R -p env       # From another machine: attach to or resume chief 1 on the remote machine
ai cx -F -N ada -R -m box   # The chief named ada on `box`: env-box-chief-ada; another running chief is refused
```

To rename the segment, from `chief` to `fm` say, set `session_name = "fm"` and list the old one in `retired_session_names = ["chief"]`. A chief still registered under the old segment keeps working: `ai c -F` attaches to it, and relaunching a stopped one names the move instead, `ai migrate-session env-box-chief-ada env-box-fm-ada`, which keeps its first name, worktree, conversation, registration and Beads issues. A new session named with the old segment is refused.

Every one of these attaches, resumes or creates, decided on the machine the chief runs on (the remote one with `-R`):

| Chief N on that machine | What the command does |
|---|---|
| running (its tmux session has a live process) | attach to the tmux session its registration names (`c-…` or `c-r-…`, however it was launched); nothing is created or re-registered |
| tmux session alive but its process exited, or registered but not running, or (with `-r`) a saved transcript | relaunch under the same name, which resumes its worktree and conversation |
| nothing | create and register it under a first name; refuse a numbered request (`chief-N`), since a new chief never takes an index; with `-r`, refuse with "no resumable chief session …" |
| a different chief is running | refuse, naming the running chief and the command that attaches to it |

An unnumbered request (`ai c -F`, `ai c --firstmate`, `ai c chief`) means whichever chief is running or registered. A `-N/--name NAME` request means the chief named `{session_name}-NAME` only: it attaches to or resumes that chief, creates it when none is running, and refuses while a different chief is running.

The name is `{repo-alias}-{host-alias}-{session_name}-[suffix-]{first name}`, with the first name picked from the name registry like any other new session unless you name it with `-N/--name`; a chief started before first names keeps its index (`env-box-chief-3`) and reattaches by it. The worktree lands at `<project>/.worktrees/` under that name. A positional `chief` or `chief-N` (your `session_name`) is the chief launch itself, with everything `--firstmate` does; any other name carrying that segment (`chief-x`) is refused without the flag, so an ordinary session can never pass for the chief. With no `session_name` configured, no positional name is a chief launch.

Worktree isolation is **on**, like every other session: a session working in a main tree is the exception, not the chief. Pass `-W/--no-worktree` if you want the chief in the repo root instead.

`-k/--machine-key` and `-H/--fm-home` are refused without `-F`, so neither silently applies to an ordinary session. The home must already exist with its `config/message-transports.json` (your environment's installer seeds it); with neither `-k` nor `$AI_MACHINE_ID` set (a non-interactive shell, such as the remote side of `-R`, can miss an rc-file export) the one seeded home under `homes_dir` is used, and several are refused; a chief launch refuses a missing or unseeded home and refuses a second chief while the first is running (it names the command that attaches to it). A chief running in tmux under a registration that names another (a later launch overwrote it and died) is still found by its tmux session name and re-registered when you attach. On launch it records the chief's agent name and tmux target in `<home>/state/chief-session.json` and the schema-2 `<home>/registry.json` (with `chief_instance_key = "<instance_key_prefix>/<machine-key>"`), then hands off to the ordinary launch with `FM_HOME` / `AI_SESSION_ROLE=firstmate` exported into the pane.

A chief does not have to run on the machine it coordinates: cross-machine messaging (Agent Mail, Buzz, git-inbox, native SendMessage) reaches it wherever it runs. With `-R/--remote` (and optionally `-m MACHINE`) the local `ai` only plans the ssh hand-off and forwards `--firstmate`, `-k`, `-H` and `-N`; the remote `ai` resolves the remote machine's chief home, attaches to, resumes or creates the chief there (refusing a different live one), writes the registration there and names the session under the remote host's alias (`c-r-{repo-alias}-{remote-alias}-{session_name}-{index}`). An unnumbered or `-N`-named `-R` request is not allocated a slot on the dispatching side, so the remote host picks its own chief, or checks the named one before it reserves the name. The dispatching machine needs `project` and `session_name` to plan the hand-off; it resolves and writes nothing else, so it needs neither a chief home nor the remote's host alias. Both machines must run an `ai` that accepts `--firstmate`.

### SSH tunnels

Keep a reverse tunnel alive across network drops (useful for remote browser automation via CDP):

```bash
ai tunnel start 9222              # Reverse tunnel: localhost:9222 → server:9222 (auto-reconnects)
ai tunnel start 9222 9223         # Different remote port
ai tunnel start 9222 -L/--forward # Forward tunnel instead of reverse
ai tunnel stop 9222               # Stop the tunnel
ai tunnel status                  # List all active tunnels
```

Requires `autossh` (`brew install autossh` / `apt install autossh`). Host/user from `[remote]` config.

### iTerm2 layouts

```bash
ai layout list                   # List available layouts in ~/.config/iterm2/layouts/
ai layout validate <name>        # Validate YAML schema
ai layout profiles <name>        # Regenerate Dynamic Profiles without relaunching window
ai layout <name>                 # Apply layout: open new iTerm2 window with tabs/panes as defined
```

Layout files live at `~/.config/iterm2/layouts/<name>.yaml`. Each tab can define a base profile, tab color, icon tint, and a root pane with optional nested vertical/horizontal splits, each with a startup directory and command.

### Other commands

```bash
ai ps                    # Show ai-cli processes with health scores; flag suspect/stale ones
ai ps clean              # Kill orphaned processes after a prompt; -f/--force adds suspect ones
ai memory watch          # Watch for Claude Code memory file changes
ai quota publish         # Publish the statusline's native quota reading to NATS
ai telemetry writer      # Run telemetry writer daemon
ai doctor [-n/--dry-run] # Check required native tools, direnv, harness-driven compaction and project alias conflicts
ai register -p <path> -x <prefix>  # Register a repository and task prefix
ai ws pull [-d/--dry-run]          # Pull/rebase repositories in a workspace
ai upgrade            # Upgrade an installed uv tool from PyPI
ai update [-f/--force]   # Update to latest from source; --force also reinstalls all deps
ai update -q/--quiet     # Capture git/uv output; report one line naming the new version
ai update -v/--verbose   # Show the full transcript even when --quiet is also passed
ai reconnect             # Print reconnect commands for remote sessions
```

### Staying current at session launch

`uv tool install` copies the package into its own environment, so a source change
does not take effect until it is reinstalled. `ai c <n>` therefore checks, before
launching, whether the installed build still matches the source — and reinstalls
it if not.

The check is a content fingerprint of the files that ship in the package
(`pyproject.toml` and `src/`), not the repository's current commit. A commit
pointer answers the wrong question in both directions: it advances for commits
that change nothing installed (a docs edit), and it does not move at all for an
uncommitted edit under `src/`, which is the most common way the installed build
goes stale while a change is being tested.

When a reinstall is needed, the launch runs it quietly and prints one line:

```
ai-cli-utils 0.8.0.post20260814190112 installed (cache-bypassing reinstall) in 41.3s: pull 2.1s, install 37.9s, post-install 1.3s
```

The times name the slow step: the pull from origin, the `uv` install, or the work after
it (refreshing live session scripts, deploying bundled config files). Only this
package is reinstalled (`--reinstall-package`); its dependencies are left as they are.

The version carries a `.post<timestamp>` suffix so uv cannot serve a cached build
of an already-seen version; the file on disk is restored to its base version
immediately afterwards. Failures are never quiet — the captured `git`/`uv`
transcript is printed in full on stderr, and the stamp is cleared so the next
launch retries rather than remembering a failed install as done.

Three escape hatches:

- `AI_CLI_SKIP_AUTO_UPDATE=1`: skip launch-time auto-update checks, client
  checkout syncing, and background `uv tool upgrade` (useful for isolated
  canaries, review checkouts, and tests).
- `AI_CLI_UPDATE_VERBOSE=1`: show the whole transcript at launch instead of the
  one-line summary.
- `ai update --force`: reinstall on demand with uv's `--reinstall`, bypassing its
  cache and reinstalling every dependency too, which repairs a damaged one. It
  never consults the fingerprint, so it is the way to force a refresh when the
  installed build is suspect. Only the launch's own automatic update narrows the
  reinstall to this package.

### Launch extensions

`ai c` can run commands of your own before the session starts, such as one that starts a helper process. Each is a table under `[extensions.run.<name>]` in `config.toml` naming the command and the directory it runs in, absolute or relative to `[project] projects_dir`, so the extension's code lives in your own repository and nothing about it is stored here. `on_error` decides whether a failure prints a warning and launches anyway or prints an error and refuses the launch; it has a default for all extensions and a per-extension override. Every attempt is recorded in the launch log. With nothing configured, nothing runs. The configuration, the run contract and a worked example are in [docs/guides/launch-extensions.md](docs/guides/launch-extensions.md).

### Launch output

Every line the launcher prints on its own behalf follows one grammar on stderr, so
a launch can be read at a glance and its log replayed later:

```text
2026-10-13 14:03:07 EDT [launch] start: Starting Claude Code session (local, tmux)
2026-10-13 14:03:07 EDT [launch] install: editable checkout 0.8.0; current
2026-10-13 14:03:07 EDT [launch] tmux: 3.7c at /opt/homebrew/bin/tmux
2026-10-13 14:03:07 EDT [launch] mode: launching inside tmux (tmux is the default session mode)
2026-10-13 14:03:08 EDT [launch] session: resolved myproject-3
2026-10-13 14:03:08 EDT [launch] worktree: creating isolated worktree
2026-10-13 14:03:18 EDT [launch] worktree: still creating isolated worktree (10s elapsed)
2026-10-13 14:03:20 EDT [launch] worktree: created /home/user/src/myproject/.worktrees/myproject-3 (12.4s)
2026-10-13 14:03:21 EDT [launch] handoff: ready, handing off to Claude Code (myproject-3)
```

Each phase is the line's operation (see
[Every output line carries a tag](#every-output-line-carries-a-tag)).

- A phase that may block prints a line before it starts and one with its outcome;
  while it runs, a heartbeat with the elapsed time repeats every 10 seconds so a
  slow worktree sync or remote probe never looks hung. Outcomes that took two
  seconds or more carry their duration.
- `Warning:` and `Error:` lines are never suppressed; `handoff:` is always the last
  line before the launcher hands the terminal to the engine. A phase that fails or is
  interrupted reports it at error or warning level under its own operation.
- `-q/--quiet` keeps only warnings and errors; `-v/--verbose` adds skipped steps,
  resolved paths and every duration.
- Every line starts with the time it was produced, 24-hour, in US Eastern time with
  the zone's abbreviation (`EDT` or `EST`). The time is dim on a terminal and comes
  before the tag, as in Python's `logging` and structlog. Its zone, format, delimiters
  and colour are configurable, and it can be turned off (see
  [Output configuration](#output-configuration)).
- Every element of a line is styled: the tag bold blue, the operation bold cyan,
  `handoff:` bold green, `Warning:` bold yellow and `Error:` bold red. Text a command
  passes in carries no styling of its own; escape sequences in it are removed. The
  elements, their order, delimiters and colours are configurable (see
  [Output configuration](#output-configuration)).
- Colour is used only when stderr is a terminal. Redirected output, CI logs and the
  per-launch log under the state directory receive the plain text. Set `NO_COLOR`
  to any non-empty value (or `TERM=dumb`) to turn colour off on a terminal too.
- Each launch writes a log under the state directory (`launch-logs/`) with every line
  the launch printed, plus the `-v` detail lines and the `-q`-suppressed ones, each
  starting with its time. Anything else written to stderr during the launch, such as a
  traceback, is kept there too. Its first line names what started the launch: the entry
  point (`ai c`, `ai c --is-remote`, a boot relaunch or a requested relaunch) and the
  parent process's pid and first command words. Warnings and errors are also stored in the local
  telemetry database before the launch hands off. The terminal line, the log line and
  the telemetry event come from one record, so they carry the same time, tag,
  operation, level and text (see [Output configuration](#output-configuration)). A log
  directory that cannot be written is skipped; the launch carries on. Once the session
  is running, the lines its session script prints join the same launch's log, and
  its warnings and errors, such as a failed direnv load, also reach telemetry. That
  includes every restart: its `.envrc` approval, resume lookup and restart lines are
  logged with the time each was printed, as the launcher's own are. A reload row is
  stored only once it has escalated.
- When an agent exits during its first 15 seconds, the launch log records its exit
  status and up to 12 recent terminal lines. This applies to managed and one-shot
  tmux panes and bare sessions with a launcher-owned PTY. On a remote launch, SSH
  and mosh also report the saved startup diagnostic when the connection ends.
  Each exit line the log records ends with its cause: `cause: terminal lost` when a
  hangup ended the agent (its pane closed or the client's terminal went away),
  `cause: renderer loss` when it failed in a terminal smaller than 20 by 5 (with the
  size), and `cause: agent exit` otherwise.
  New launch logs are created with owner-only permissions on POSIX systems.
- A launch that crashes writes its traceback into its log as `[launch] crash:` lines
  before it exits, `ai sessions relaunch` and boot relaunches included, and the
  session script started by a relaunch appends to that relaunch's log. Inside tmux,
  what the session script's own programs that are not `ai` print to stderr (the
  `direnv export` that loads `.envrc`, entering the worktree) is logged as
  `[session] stderr:` lines too. The agent's own output goes only to the pane; when it
  exits early, its last lines are logged as above.
- Find and read a session's launch logs with `ai show-launch-logs [SESSION]`: the
  newest log by default, `-n/--number N` for the N newest, `-l/--list` for every
  log with its error and warning counts. SESSION is the name the launch was given
  (`ai c 3` writes `3-<time>-<pid>.log`), the session's name or its tmux session;
  each log names the session it resolved to. Inside a session it needs no argument
  (it reads `AI_SESSION_NAME`), and `AI_CLI_SESSION_LAUNCH_LOG` holds the path of
  the log of the launch that started it, so a session can be told "review your
  launch logs" and read them itself. A remote `-R` session's log is on the remote
  host, where the session runs. The directory is `launch-logs/` under the state
  directory: `$XDG_STATE_HOME/ai-cli-utils` (by default `~/.local/state/ai-cli-utils`)
  on Linux and macOS, `%LOCALAPPDATA%\ai-cli-utils` on Windows. The newest 20 logs
  per launch name are kept.
- `--dry-run` prints its plan of resolved values on stdout instead of launching.
- Every line starts at column 0 of its own row and the process exits on a fresh row,
  even after `ai c -R` reattaches: on a terminal each line ends in CR LF, text from a
  child process has its control characters removed, and when ssh hands the terminal
  back the launcher restores its output settings and moves to a fresh row without
  erasing what the remote side printed.

### Every output line carries a tag

Not only the launcher: every line any `ai` command prints starts with a log type
tag and the operation it belongs to, `[<tag>] <operation>: `. Output from a child
process the launcher runs is relayed under its own tag and the caller's operation
rather than passed through, so the Dolt supervisor's
`dolt_server: healthy (socket accepted)` prints as:

```text
[dolt_server] ensure: healthy (socket accepted)
```

All of it goes through one module, `ai_cli.output`, whose `emit(tag, op, message)`
takes a member of the `Tag` enum and an operation from the configured vocabulary
(see [Output configuration](#output-configuration)), refuses anything else, and owns
the colour rules above. A stdlib logging record names no operation, so it takes the
configured `default` (`[log] general: ...`). [structlog](https://www.structlog.org/) builds one record per
line and [Rich](https://rich.readthedocs.io/) renders its elements, so a line from
the session script, a relayed child process or a nested `ai` command (which hands its
records to the parent as JSON) is styled the same way as any other. Untagged output is a short, named list (`Untagged`), kept so
programs can parse it: `--json` documents, `ai internal` replies, the Claude Code
statusline segment, `-V/--version`, Click's `--help` text and terminal escape
sequences. A test scans the package source and fails on any other way of reaching
the terminal (`print`, `click.echo`, a `sys.stdout`/`sys.stderr` write, a prompting
`input()`, or a child process left to inherit the terminal), and on any styling done
outside the renderer (`click.style`, a Rich import, an ANSI escape literal). The
same test fails any output call that passes no operation, or one outside the shipped
vocabulary.

## Configuration

### Claude Code Session Config

This repo ships two Claude Code session config files:

- **`CLAUDE.md`** — lean config for users with a shared `~/projects/CLAUDE.md` (managed platform setup), where global AI orchestration rules are inherited from there.
- **`CLAUDE-full.md`** — standalone config with all rules included, for everyone else.

Run `ai setup` once after installing. It installs the native tools sessions use (direnv, tmux and zsh) wherever you run it. In a clone of this repository it also detects your environment and configures the right file:

```bash
ai setup
```

Outside a clone, `ai setup` reports the CLAUDE.md step as skipped and exits 0. In a clone, it checks for a shared `~/projects/CLAUDE.md`. If found, it confirms the lean `CLAUDE.md` is correct and takes no action. If not found, it copies `CLAUDE-full.md` → `CLAUDE.md` and marks the file as `assume-unchanged` in git so it won't show as locally modified.

### Tool Config

Configuration lives in `~/.config/ai-cli-utils/config.toml` (on Windows, `config.toml` in the ai-cli-utils folder under `%APPDATA%`). A default config is created on first run. An older `~/.config/ai-cli/` directory is moved to the new name on first use.

```toml
[project]
main_project = "myproject"     # default project directory under ~/projects/
# environment_repo = "myenv"   # sibling repo with your shared tooling (host aliases, dolt_server.py, wake sidecar)

[remote]
default = "server"             # used by `ai c -R`

[remote.machines.server]
host = "1.2.3.4"               # remote dev server
user = "ubuntu"
transport = "mosh"              # "mosh" (default) or "ssh"
# port = 22
# identity_file = "~/.ssh/id_ed25519"

[worktree]
enabled = true                 # git worktree isolation per session
# marker_prefix = "myenv"      # git-config marker namespace `ai migrate-session` rewrites

[machine]
# marker_file = "/etc/myenv/machine"  # host-id file, read when AI_HOST is unset

[firstmate]               # see "Firstmate session"; required by `ai c -F`
# project = "myenv"
# session_name = "chief"
# instance_key_prefix = "example-chief"
# homes_dir = "myenv/firstmate"

[worktree_upstream]
# Integration branch for session worktrees, keyed by repository directory name.
# Omit a repository to use the branch its own checkout is on.
# myproject = "workspace"

[session]
# Limits launch-time auxiliary-state housekeeping only; it never ends tmux sessions.
stale_session_timeout = 15

[stale_session_reaper]
# `ai c` starts this independent watcher when needed; observe is the safe default.
mode = "observe"
# Set `mode = "reap"` only after reviewing observe-mode logs.
stale_after_seconds = 600

[sidecar]
enabled = false                # opt in to the optional wake sidecar
mode = "machine"              # "machine", "session", or "both"
boot = false                   # true when the operating system starts it

[sync]
remote_host = "user@host"      # for cross-machine sync

[behavior]
notify_on_exit = true          # desktop notifications on task completion

[update]
# extra_venvs = []             # optional: additional venv paths to reinstall into after 'ai update'
```

On a local session launch, `ai` runs `agent-wake service ensure --json` to make sure the
machine wake sidecar is running. `agent-wake` is found on `PATH`, and its own service
configuration is authoritative, so the local `[sidecar]` values are ignored while it is
installed. The ensure only starts a unit that is already installed. It is bounded, never
runs for remote launches, and never blocks a session after a sidecar failure. Without
`agent-wake` on `PATH`, setting `enabled = true` prints one notice naming the install
command and continues:

```sh
uv tool install 'agent-wake @ git+https://github.com/sergeiwallace/agent-wake@v0.1.6'  # public-hygiene: allow
```

With `mode = "session"`, each new local tmux session gets a detached `wake-watch`
window running the watcher for that session's name. The window keeps the main window
selected and restarts the watcher two seconds after any exit. `mode = "both"` also
starts the session watcher alongside the machine sidecar. Reattaching leaves existing
windows alone. Bare launches, remote launches, and Windows do not create watcher windows.
The mode comes from `agent-wake service show --json`, and the window runs
`agent-wake service watch --session <name>`, so `agent-wake` must be on `PATH` for either
watcher mode to run.

To add another machine, give it a short alias and select it for one launch with
`ai c -R -m alias` (or `ai c --remote --remote-machine alias`). `-R` alone uses
`[remote] default`. Existing flat `[remote]` configurations remain supported as
one implicit default machine.

### Retries

A launch waits on things it does not control, such as a remote host or the optional
wake sidecar's unit manager. Each such wait, one `[retry.<site>]` table below, runs under
one retry policy from the `[retry]` table of `config.toml`, read on every call, so an
edit applies to the next launch without restarting anything. Attempt *n* may take
`min(timeout_seconds * growth^(n-1), max_timeout_seconds)` seconds; after a failed
attempt the launch waits `min(delay_seconds * growth^(n-1), max_delay_seconds)`, less a
random share of up to `jitter` of it. The whole wait, delays included, ends within
`max_total_seconds`, which cuts each retry's timeout to what remains of it, so a hung
optional step costs a launch no more than that total. The first attempt always gets its
full timeout, so a total shorter than `timeout_seconds` stretches to it. A total too
short for every attempt it allows, or one a single timeout fills, is reported when read,
naming the site and the keys. The shipped sidecar policy holds a launch at most 12 s for
the ensure and 12 s for the show lookup, 24 s together. Only a timeout or a lost connection
is retried. A
definite answer, such as a credential the registry's remote refuses, is reported once
with its cause. When every attempt fails the launch says how many it made and why the
last one failed, and continues where the step was optional.

```toml
[retry]                       # the default for every site
attempts = 3
timeout_seconds = 10
growth = 2.0
max_timeout_seconds = 60
delay_seconds = 1
max_delay_seconds = 10
jitter = 0.5
max_total_seconds = 300

[retry.wake_sidecar]          # the wake-sidecar ensure and show lookup before a local launch
attempts = 2
timeout_seconds = 4
growth = 1.5
max_timeout_seconds = 6
max_total_seconds = 12

[retry.dolt_server]           # the optional Dolt supervisor's ensure, asked once
attempts = 1
timeout_seconds = 120
max_timeout_seconds = 120

[retry.remote_allocation]     # asking a remote host which session `-R` attaches to
attempts = 2
timeout_seconds = 60
max_timeout_seconds = 120

[retry.client_fetch]          # fetching this machine's own checkout before `-R`
timeout_seconds = 20
max_timeout_seconds = 60

[retry.registry_fetch]        # every fetch of a shared name registry
attempts = 2
timeout_seconds = 60
max_timeout_seconds = 120
```

A key your file leaves out takes the shipped value
([src/ai_cli/data/retry.toml](src/ai_cli/data/retry.toml)). The template
([docs/reference/config.toml](docs/reference/config.toml)) leaves `[retry]` out, so a new
config file never pins today's default; this section is where the policy is documented. Your own `[retry]` values
apply to every site, ahead of the shipped per-site tables; a `[retry.<site>]` table of
yours overrides one site. An invalid value is reported, naming the key, and the shipped
value is used.

A credential helper can mark its own failure as worth retrying. A helper's exit status
does not survive git's credential-helper protocol, and when a helper cannot answer, git
prints the same "could not read Username" whether the login was refused or the helper
merely could not reach its identity service. So a helper that failed for a passing reason
prints one stderr line of this form, and a registry or client fetch then retries:

```
<helper-name>: transient: <cause>
```

`<helper-name>` is letters, digits, `_`, `.` or `-`. The line outranks git's follow-on "could
not read Username" or "could not read Password", but never a refusal from the remote
itself: "Authentication failed", an HTTP 401 or 403, or a rejected ssh key stops at once. A
helper failure without the line is reported once as an authentication refusal.

Some waits stay outside the policy, each for its own reason:

- The launch-time `ai update --force --package-only` child has no timeout. It rewrites
  the launcher's own environment, and uv is not atomic about it, so a timeout could leave
  `ai` unable to start; a retry would repeat a whole pull and install. The launch shows a
  "still checking" heartbeat, and the summary line times each step.
- A launch waiting for a peer's update polls that peer's lock for up to 90 seconds. It is a
  wait on another process, not a call that can be asked again.
- A failed auto-update is retried on a later launch, 15 minutes after the first failure and
  doubling to 6 hours. That schedule spans launches and is kept on disk, so each launch
  reads the same wait.
- Launch extensions carry their own `timeout` and `on_error` in `[extensions.run.<name>]`,
  because they run commands of yours that may not be safe to repeat.
- A push to a shared name registry and a host's first Dolt clone keep their single budgets,
  `[session_names] registry_push_timeout_seconds` and `registry_clone_timeout_seconds`. A
  timed-out push may have landed, and the publish loop already re-fetches and retries a
  lost race; a timed-out clone leaves a partial database behind.
- `ai names`' check that a remote Dolt ref exists makes one call on the first
  `[retry.registry_fetch]` timeout. Its failure already has a defined outcome.
- The `AI_HOST` refresh asks a login shell and then tmux, each under
  `[relaunch] host_refresh_timeout_seconds`. When one probe times out the next answers, so
  retrying the first would only delay the answer.
- The session watcher's tmux window is created in one call, because a second call would
  open a second watcher.
- A boot relaunch waits up to `[session_relaunch] network_wait_seconds` for the session's
  directory and the network probe to come up. It polls the host's own readiness until a
  deadline rather than calling something that could answer differently when asked again;
  when the deadline passes, the reason (no directory, or no network) is recorded as why
  that session was not relaunched.
- The relaunch hold, final-exit persistence and the ssh reconnect loop have their own
  configured bounds in `[relaunch]`, `[session_relaunch.exit_persistence]` and `[remote]`.

### Output configuration

An `[output]` table in `config.toml` controls every element of every line an `ai`
command prints: which elements appear, their order, the delimiters around them,
their colours and the patterns their values must match. Without the table, lines
render as shown under [Launch output](#launch-output). Any key you set overrides the
shipped default of the same name; the rest keep their defaults. The shipped defaults,
which list every key:

```toml
[output]
order = ["datetime", "tag", "operation", "level", "description"]
separator = " "

[output.elements.datetime]
enabled = true
format = "%Y-%m-%d %H:%M:%S %Z"
timezone = "America/New_York"
prefix = ""
suffix = ""
style = "dim"
pattern = '^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [A-Z]{2,5}$'

[output.elements.tag]
enabled = true
prefix = "["
suffix = "]"
style = "bold blue"
pattern = '^[a-z0-9_-]+$'

[output.elements.tag.styles]
# transport = "bold magenta"

[output.elements.operation]
enabled = true
required = true
default = "general"
prefix = ""
suffix = ":"
style = "bold cyan"
pattern = '^[a-z][a-z0-9-]*$'
vocabulary = [
    "start", "request", "host", "install", "update", "reexec", "remote", "probe", "transport", "extension",
    "connect", "reconnect", "auth-wait", "network-wait", "session", "worktree", "terminal", "tmux", "direnv",
    "mode", "handoff", "ensure", "reload", "config", "load", "plan", "cleanup", "exit", "general",
    "adopt", "allocate", "apply", "attach", "audit", "check", "compact", "configure", "heartbeat",
    "fetch", "history", "lease", "list", "migrate", "notify", "open", "profiles", "prune", "pull", "push",
    "refresh", "register", "repair", "report", "resolve", "restore", "resume", "retire", "scrape",
    "set", "stage", "status", "stop", "sync", "translate", "usage", "validate", "watch",
    "add", "remove", "spare", "reconcile", "release", "reassign", "locate", "publish", "display", "delete",
]

[output.elements.operation.styles]
handoff = "bold green"

[output.elements.level]
enabled = true
show = ["warning", "error"]
prefix = ""
suffix = ":"
style = ""

[output.elements.level.styles]
warning = "bold yellow"
error = "bold red"

[output.elements.description]
enabled = true
prefix = ""
suffix = ""
style = ""
pattern = '^[^\x00-\x1f\x7f]*$'

[output.progress.reload]
warn_after = 3
error_after = 6

[output.sinks.terminal]
enabled = true

[output.sinks.file]
enabled = true
min_level = "detail"

[output.sinks.telemetry]
enabled = true
min_level = "warning"
```

- `order` lists the elements left to right, and `separator` goes between two that
  are present. An element left out of `order` does not appear. `order` must include
  `description` and may name each element once.
- `elements` holds one table per element. Each element has `enabled`, `prefix` and
  `suffix` (the delimiters written around its value) and `style`.
- `style` is a [Rich style](https://rich.readthedocs.io/en/stable/style.html): attributes
  such as `bold`, `dim`, `italic` and `underline`, a named colour, `color(n)` for the
  256-colour palette, or `#rrggbb`. Rich downgrades a colour the terminal cannot show.
  Colour reaches a terminal only; a pipe, a log file or `NO_COLOR` gets plain text.
- `styles` in the `tag`, `operation` and `level` tables overrides `style` for one tag,
  operation or level by name, for example `transport = "bold magenta"`.
- `pattern` is a regular expression a value must match, checked when the table is
  read. The `tag` pattern must match every tag the package uses. The `operation`
  pattern must match every name in its `vocabulary`. The `datetime` pattern must
  match what `format` renders. The `description` pattern must compile.
- `datetime` is the time a line was produced. `format` is a strftime format using
  the directives every platform supports (`%a %A %b %B %c %d %f %H %I %j %m %M %p
  %S %U %w %W %x %X %y %Y %z %Z %%`). `timezone` is `UTC`, `local` or an IANA zone
  name such as `Europe/Berlin`. The default is `America/New_York`; set
  `timezone = "local"` for the host's own zone. `%Z` shows the zone's abbreviation, so
  a line always says which zone its time is in. The session script's own plain lines,
  printed when the renderer cannot run, use the same format and zone. For a shorter line, set
  `format = "%H:%M:%S"` together with `pattern = '^\d{2}:\d{2}:\d{2}$'`, or turn the
  element off with `enabled = false`. A `format` that renders empty or fails the
  `pattern`, or a `timezone` that names no known zone, is refused when the table is read.
- `tag` is the log type tag, `[launch]` by default. With `enabled = false` lines
  carry no tag.
- `operation` is the step a line belongs to, such as `reconnect:`, `ensure:` or a
  launch phase such as `worktree:`. Every line the package prints names one.
  `vocabulary` lists the allowed operation names: you can add names (for your own
  `ai internal emit` calls) but not remove a shipped one, and a name outside the list is
  refused. `required` decides what a line without an operation shows. With `true` a line that carries no operation (a stdlib logging
  record) renders `default`, which must be in the vocabulary; with `false` such a line
  renders without the element.
- `level` is the `Warning:`/`Error:` label. `show` lists the levels that get a label,
  from `detail`, `info`, `warning` and `error`.
- `description` is the text itself. It cannot be disabled.
- `progress` holds the `reload` table, which sets when the reload row escalates. When a session
  script keeps reloading, its pane shows one row that updates in place with the reason,
  the attempt and the time since the first reload. From `warn_after` consecutive
  reloads the row is a warning; at `error_after` an error line naming the count and
  how to stop the session is also printed and stays in scrollback. Both are whole
  numbers of at least 1, and `error_after` may not be less than `warn_after`.
- `sinks` decides where each line goes. `terminal` is the styled line on the screen.
  `file` is the per-launch log, which gets the same elements as plain text and always
  starts with the datetime, even when the element is off for the terminal; it keeps
  each line at or above its `min_level` (default `detail`, every line). `telemetry`
  stores each line at or above `min_level` (`detail`, `info`, `warning` or `error`) in
  the local telemetry database, in one batch just before the launch hands off or the
  command exits. `[telemetry] enabled = false` also turns it off. Each sink has
  `enabled`.

The table is read again whenever `config.toml` changes, so an edit applies to the next
line, even inside a running `ai c` session. If any part of `[output]` is invalid, none
of it applies: lines render with the shipped defaults and each problem is printed once
as `[config] load: Error: <file>: <key>: <reason>`, for example
`output.elements.tag.style: 'bold blu' is not a valid style`. The command itself
carries on.

### iTerm2 Config

iTerm2 visual identity settings live in `~/.config/ai-cli-utils/iterm2.toml` (created on first use):

```toml
[iterm2.base_profiles]
# Base Dynamic Profile each session type inherits from
cc         = "ClaudeCode"
agy        = "Antigravity"
shell      = "ShellUtility"

[iterm2.project_colors]
# Pin specific projects/sessions to preferred palette colors
# myproject = "purple"
# research  = "teal"

[iterm2.icon_color_overrides]
# Override auto-contrast icon tint per palette color slot
# purple = "#da7756"
```

The color palette (16 entries, configurable) is defined in `[iterm2.palette]`. Each session gets a collision-free slot via lease files. When a tab color is set, the session icon is automatically tinted with a contrasting color (180° HSL hue rotation). When no color is set, the Claude brand orange (`#da7756`) is used as fallback.

## Python API

`from ai_cli import live_codex_sessions` provides a read-only census of live interactive
Codex sessions with a launcher pane binding and a matching local registry record. Each
row has a `thread_id` and a `registry_record_id`, both strings. Dead or ambiguous sessions
are omitted. An empty list means the census found no matches. `None` means a required
source was unavailable.

## Requirements

- Python 3.11 or newer. `requires-python` is `>=3.11`, with no upper bound, so a new Python release
  does not make an already-published version uninstallable. Development and CI run on 3.14 alone —
  that is a separate decision about this repository, not a restriction on installing the package —
  and the shipped source is byte-compiled on 3.11 in CI so the wider claim stays falsifiable.
- [tmux](https://github.com/tmux/tmux) (optional but the default — auto-installed on first launch where a package manager can do it unattended, and a tmux that is installed but cannot load a shared library is repaired by pointing the dynamic loader at the library where it actually is, re-derived on every launch so a wiped system directory heals itself. A launch that still cannot use tmux continues in bare mode, naming the library it could not find. Set `AI_CLI_LIBRARY_PATH` to add a library directory the search does not know about. On Windows, psmux is a native tmux-compatible multiplexer that answers to `tmux`, and is used when installed; nothing installs one unattended there, so a Windows host without psmux (or a WSL/MSYS2 tmux) runs in bare mode: `[session] use_tmux = false`. Where more than one build answers to `tmux`, `[tmux] binary` names the one every call runs. Native Windows also has no pty API, so there the harness cannot drive compaction (the engine's own auto-compact still runs); a launch says so only under `-v`, and `ai doctor` reports it as its `compact` row)
- `zsh` **or** `bash` — the tmux session pane runs the generated session script under zsh when it is installed, and falls back to bash otherwise
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code), Antigravity (`agy`), [pi](https://github.com/badlogic/pi-mono), and/or [Codex](https://developers.openai.com/codex/cli/)
- [direnv](https://direnv.net/) (optional — when installed, sessions start under `direnv exec` so the project `.envrc` is loaded; sessions start normally without it)
- [mosh](https://mosh.org/) (optional, for remote sessions — falls back to SSH; Linux/macOS only)
- [autossh](https://www.harding.motd.ca/autossh/) (optional, for `ai tunnel` — `brew install autossh` / `apt install autossh`; Linux/macOS only)
- [NATS](https://nats.io/) (optional — enables fleet messaging, sync watch, and session events; see [NATS Setup Guide](docs/guides/nats-setup.md))

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, testing, and contribution guidelines.

## License

[MIT](LICENSE) -- AI CLI Utils Contributors

The vendored Claude registration digest and its fixture are distributed under
[Apache-2.0](LICENSE-Apache-2.0). See [the upstream notice](NOTICE.upstream).
