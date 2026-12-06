---
title: "Windows toasts with deep links, a local event bus in place of NATS, and Windows-safe session state"
category: plan
tags: [plan, windows, notifications, toast, event-bus, nats, sqlite, state]
status: complete
source: "claude-opus-5-5"
template_version: "plan-1.0.0"
related_docs:
  - docs/research/windows-notifications-and-event-bus.md
  - docs/plans/windows-support-plan.md
  - docs/designs/notification-system.md
  - docs/designs/event-driven-platform.md
---

<!-- DOC-LINK CONVENTION: link other docs as PLAIN RELATIVE Markdown links with plain link text,
     NO backticks. Never use the vscode://file scheme. -->

# Windows toasts with deep links, a local event bus in place of NATS, and Windows-safe session state

## Founding Ask Coverage

`founding_ask_ref`: N/A. This plan implements a roadmap backlog item, not an owner request in the
owner's own words, so no raw founding-ask record exists. The item's three targets map to the plan
as follows (non-authoritative index):

| Backlog target | Coverage |
|---|---|
| (1) Toast notifications with deep link support | D-1 to D-4; T-01, T-02, T-03 |
| (2) A file-based or SQLite event bus as a NATS substitute on Windows | D-5 to D-8, D-11; T-04 to T-07 |
| (3) Session state persistence compatible with Windows paths and filesystem semantics | D-9, D-10; T-08, T-09 |

> **Post-build review:** backlog-target-changed: (1) "plyer-based toast notifications": cannot be
> built with plyer: its Windows backend has no click target, and its last release (2022) declares
> Python up to 3.11 against this package's 3.14. The target, a toast with a deep link, is kept and
> built on Windows-Toasts (D-1). Evidence:
> [research section 2.2](../research/windows-notifications-and-event-bus.md#22-candidates).

**Status:** COMPLETE (every Decision resolved; no open question). T-01 to T-10 have landed on
main; the Implementation Audit below maps each task to its merge commit.

**Created:** 2026-12-05

## Table of Contents

- [Summary for a wide audience](#summary-for-a-wide-audience)
- [Overview](#overview)
  - [In scope](#in-scope)
  - [Out of scope](#out-of-scope)
  - [What is already done](#what-is-already-done)
  - [Components](#components)
  - [Configuration](#configuration)
- [Options and prior art](#options-and-prior-art)
- [Task Breakdown](#task-breakdown)
  - [Phase 1: Windows toasts with deep links](#phase-1-windows-toasts-with-deep-links)
  - [Phase 2: The event-bus seam and the local backend](#phase-2-the-event-bus-seam-and-the-local-backend)
  - [Phase 3: Windows-safe session state](#phase-3-windows-safe-session-state)
- [Batch Plan](#batch-plan)
- [Test Plan](#test-plan)
- [Risks](#risks)
- [Implementation Audit](#implementation-audit)
- [Human Gates](#human-gates)
- [Decisions](#decisions)
  - [Decision Summary](#decision-summary)
  - [Decision Details](#decision-details)
  - [D-1: Windows toast library](#d-1)
  - [D-2: How the toast library is installed](#d-2)
  - [D-3: Deep link shape](#d-3)
  - [D-4: App identity (AUMID)](#d-4)
  - [D-5: NATS substitute on Windows](#d-5)
  - [D-6: How the backend is chosen](#d-6)
  - [D-7: The integration seam](#d-7)
  - [D-8: Local bus delivery semantics](#d-8)
  - [D-9: Replacing a file another process has open](#d-9)
  - [D-10: Per-session file names on Windows](#d-10)
  - [D-11: Remote NATS from a Windows host](#d-11)
  - [D-12: A package-owned URI scheme](#d-12)
  - [D-13: Bus events as toasts](#d-13)
- [Open Questions](#open-questions)
- [Approval Log](#approval-log)

## Summary for a wide audience

On Windows, a desktop notification from this package will open a link when it is clicked, even after
the command that sent it has finished. Scripts and other projects get a command to send one.
Features that depend on a NATS message server will work on Windows without one, using a small
database file instead. Linux and macOS keep using NATS exactly as before. Session state on Windows
stops failing when two programs touch the same file at once. Nobody needs to install anything
extra on any platform.

## Overview

On Windows, a desktop alert from this package cannot link anywhere, and it reports success even
when nothing was shown. Event-driven features try to reach a NATS server that nothing on Windows
provides, so each publish spends seconds on a connect that cannot succeed. Session state files
can fail to save while another process is reading them.

This plan fixes each gap with the smallest adopted or built piece the research supports:

1. Windows toasts move from plyer to Windows-Toasts, with a `url` that opens on click through
   Windows protocol activation. An `ai notifications send` command lets scripts and other project
   repositories use the same path.
2. One event-bus interface sits in front of the existing NATS client, with a second backend, a
   SQLite event log in the state directory. On Windows the SQLite backend is the default.
3. One Windows-safe file-replace helper covers every state file that another process reads, and
   per-session names are checked against Windows file-naming rules at launch.

Modular build model: this is not a new sub-system. The SQLite bus is a second backend of the
package's existing messaging layer, about 300 lines, with no use outside this package's own
publishers and subscribers. It extends `messaging.py` and `notifications.py`. The other callers that
share the problem are the 17 `NATSClient(` call sites listed in T-06, and the 45 file-replace call
sites inventoried in T-08.

### In scope

| Area | Change |
|---|---|
| `notifications.py` | Windows branch on Windows-Toasts; `url` on `Notifier.send`; truthful failure |
| `main.py` notifications group | new `ai notifications send` |
| new `event_bus.py` | `EventBus` interface, NATS backend, SQLite backend, `open_bus()` |
| NATS callers | move to `open_bus()`; no raw `nc` or `js` access outside the NATS backend |
| new `atomic_file.py` | Windows-safe replace with a bounded retry |
| state writers | adopt the helper where another process reads the file |
| launch path | refuse session names Windows cannot store as distinct files |
| `pyproject.toml` | add `windows-toasts` for `win32`; drop plyer and the `notify-win` extra |
| docs | README Windows section; dated notes in the notification and event-driven designs |

### Out of scope

- Installing, starting or supervising `nats-server` on any platform (D-5).
- The SSH tunnel to a remote NATS server on Windows (D-11).
- Cross-machine delivery on the local bus. Cross-machine flows keep using NATS with the tunnel, or
  git sync, as they do today.
- A package-owned URI scheme (D-12) and a subscriber that turns bus events into toasts (D-13).
- New macOS and Linux toast backends. They gain only the URL as body text (D-3).

### What is already done

These were measured on commit `217f4c3c` and are not redone here
([research section 5](../research/windows-notifications-and-event-bus.md#5-session-state-on-windows-what-is-done-and-what-is-left)):

- Config, state, cache and data directories resolve under `%APPDATA%` and `%LOCALAPPDATA%` on
  Windows ([config.py:329](../../src/ai_cli/config.py), [config.py:494](../../src/ai_cli/config.py)).
- Locks use portalocker, process checks use psutil, and `fcntl` and `os.kill(pid, 0)` are gone
  ([windows-support-plan.md](windows-support-plan.md), T-02 and T-04).
- The registry writer skips the POSIX directory `fsync` on Windows
  ([session_registry.py:169](../../src/ai_cli/session_registry.py)).
- The session-script writer survives a refused replace ([main.py:2101](../../src/ai_cli/main.py)).
  D-9 generalises that pattern and leaves that writer as it is.
- Windows CI runs the suite on `windows-latest` with Python 3.14
  ([ci-windows.yml](../../.github/workflows/ci-windows.yml)).

### Components

| Component | Role | Talks to |
|---|---|---|
| `ai notifications send` | CLI entry point for scripts and other repositories | `Notifier.send` |
| `Notifier.send(title, body, url)` | fires the configured channels in parallel; OS fallback when all fail | Discord or Slack webhook; `_send_os_notification` |
| `_send_os_notification` | one desktop alert per platform | Windows-Toasts on `win32` (`launch_action = url`); `osascript` on macOS; `notify-send` on Linux |
| `open_bus(config)` | reads `[messaging] backend` at call time and returns an `EventBus` | `NatsBus` or `LocalBus` |
| `NatsBus` | wraps the existing `NATSClient`, unchanged | a NATS server |
| `LocalBus` | SQLite event log, durable consumer cursors, key-value table | the `events.db` database in the bus directory; touches the `bell` file there after each commit |
| watchdog observer | wakes waiting `LocalBus` subscribers when `bus/bell` changes | the bus directory |
| `replace_file(src, dst)` | `Path.replace` with a bounded retry on Windows sharing violations | every shared state file |

`open_bus()` reads `[messaging] backend` each time it is called. `auto`, the default, resolves to
`local` on `win32` and to `nats` everywhere else, so Linux and macOS behave as they do today.

The SQLite backend keeps its database at `get_xdg_state_home() / "bus" / "events.db"`, which is
`%LOCALAPPDATA%\ai-cli-utils\bus\events.db` on Windows. It holds three tables:

| Table | Columns | Purpose |
|---|---|---|
| `events` | `id INTEGER PRIMARY KEY AUTOINCREMENT`, `subject TEXT`, `payload TEXT` (JSON), `ts REAL` | append-only log |
| `consumers` | `name TEXT PRIMARY KEY`, `subject TEXT`, `last_id INTEGER` | one cursor per durable consumer |
| `kv` | `bucket TEXT`, `key TEXT`, `value TEXT` (JSON), `updated_at REAL`, primary key (`bucket`, `key`) | replaces the JetStream `hw_state` bucket |

### Configuration

Every key is read at call time, never captured at launch, so an edit applies to the next call.

```toml
[messaging]
# auto: local on Windows, nats elsewhere. nats: the existing NATS client. local: the SQLite bus.
backend = "auto"
nats_servers = ["nats://localhost:4222"]   # existing key, unchanged

[messaging.local]
retention_days = 7          # events older than this are pruned
max_events = 100000         # and the log never holds more than this many
poll_seconds = 2.0          # backstop when a watchdog wake is missed

[notifications]
os_fallback = true          # existing key, unchanged
url_schemes = ["https", "http", "file", "vscode"]   # schemes a notification link may use

[notifications.windows]
app_id = ""                 # a registered AUMID; empty uses the library default
```

## Options and prior art

The options research is
[windows-notifications-and-event-bus.md](../research/windows-notifications-and-event-bus.md). It
compares six toast libraries (Windows-Toasts, win11toast, winotify, desktop-notifier, plyer,
BurntToast) and six event-bus options (NATS server on Windows, litequeue, persist-queue, a SQLite
log on the standard library, a file-drop directory with watchdog, and named pipes). Every candidate
is free and open source. No paid or freemium product fits a host-local message log or a local
Windows toast. A hosted broker would need a network and an account for a local CLI, so none was
evaluated.

What the plan adopts, and what it builds:

| Need | Adopted, configured or built | Why |
|---|---|---|
| Windows toast with a deep link | Windows-Toasts, adopted as is | Only maintained library whose click opens a URL after the sender exits (D-1) |
| AUMID registration | Windows-Toasts' `register_hkey_aumid` command, documented | The package writes no registry keys (D-4) |
| Directory wake on Windows | watchdog, already a dependency | `ReadDirectoryChangesW` backend |
| Event log with named durable consumers and a key-value table | built on stdlib `sqlite3` | litequeue and persist-queue are work queues, and neither has a key-value store; NATS needs a supervised server (D-5) |
| Replace with retry on Windows | built, one small helper | atomicwrites is archived, and its author points to `os.replace`, the call that fails here (D-9) |

## Task Breakdown

AC style: EARS (`When`, `While`, `If ... then`). Every AC names its observable result, and each
public function changed has at least one failure-path AC. Each task is one Beads issue. Tasks are
listed in dependency order within each phase.

### Phase 1: Windows toasts with deep links

#### T-01: Windows-Toasts replaces plyer, with truthful failure

**Landed:** pull request #949.

**Size:** S

**Deliverables:** `pyproject.toml`, `uv.lock`, `src/ai_cli/notifications.py`,
`tests/test_notifications.py`.

- [x] AC-1.1 When the lock is resolved, `uv.lock` shall contain `windows-toasts` with marker
  `sys_platform == 'win32'` and shall not contain `plyer`. `pyproject.toml` shall have no
  `notify-win` extra.
- [x] AC-1.2 When `uv sync --locked` runs on the Windows CI job with Python 3.14, it shall install
  `windows-toasts` and its pywinrt dependencies from wheels, with no source build. This is checked
  first. If it fails, the task stops and reports the missing wheel.
- [x] AC-1.3 When `_send_os_notification(title, body)` runs on `win32`, the system shall show one
  toast whose text fields are `[title, body]` through Windows-Toasts, and return
  `NotificationResult(channel="os", success=True)`.
- [x] AC-1.4 If `windows_toasts` cannot be imported on `win32`, then the system shall return
  `success=False` with an `error` naming the missing package, and `Notifier.send` shall log the OS
  channel as failed. This replaces the current test that expects success.
- [x] AC-1.5 If `show_toast` raises, then the system shall return `success=False` with the
  exception text and shall not raise.
- [x] AC-1.6 Parity: when the platform is `darwin` or `linux`, the system shall call `osascript` or
  `notify-send` with the same arguments as before this change.
- [x] AC-1.7 When `_send_os_notification` runs on `win32`, it shall not call `subprocess.run`.

**Dependencies:** none.

#### T-02: `url` deep links through `Notifier`

**Landed:** pull request #970.

**Size:** M

**Deliverables:** `src/ai_cli/notifications.py`, `src/ai_cli/quota_db.py` (log column),
`src/ai_cli/config.py` (template keys), `tests/test_notifications.py`.

- [x] AC-2.1 When `Notifier.send(..., url="https://example.com/pr/1")` runs on `win32`, the toast
  shall carry `launch_action == "https://example.com/pr/1"`.
- [x] AC-2.2 When the same call runs on `darwin` or `linux`, the OS notification body shall end
  with a line containing exactly the URL.
- [x] AC-2.3 When the Discord channel sends with a `url`, the posted text shall end with the URL.
- [x] AC-2.4 If the URL's scheme is not in `[notifications] url_schemes`, then the system shall
  send the notification without the link, and each channel result's `error` shall name the refused
  scheme.
- [x] AC-2.5 If `url_schemes` is absent, then the allowed schemes shall be `https`, `http`, `file`
  and `vscode`.
- [x] AC-2.6 When `[notifications.windows] app_id` is non-empty, the system shall use
  `InteractableWindowsToaster` with that AUMID. When it is empty, the system shall use
  `WindowsToaster`.
- [x] AC-2.7 When `url` is omitted, every channel's output shall be byte-identical to its output
  before this change.
- [x] AC-2.8 When `ai notifications log` lists a notification sent with a URL, the row shall show
  the URL. `notification_log` gains a nullable `url` column through the existing migration path.

**Dependencies:** T-01.

#### T-03: `ai notifications send`

**Landed:** pull request #995.

**Size:** S

**Deliverables:** `src/ai_cli/main.py`, generated CLI docs, a new `tests/test_notifications_cli.py`.

Options, each with a short and a long form: `-t/--title` (required), `-b/--body` (required),
`-u/--url`, `-p/--priority` (`urgent`, `high`, `default`, `low`), `-c/--channel` (repeatable),
`-S/--source` (the same letter as `ai notifications log -S`). The command name follows the
group-noun, subcommand-verb rule.

- [x] AC-3.1 When `ai notifications send -t T -b B -u https://example.com` runs, the system shall
  call `Notifier.send` with those values and exit 0 if at least one channel succeeded.
- [x] AC-3.2 If every attempted channel fails, then the command shall exit 1 and print one line
  per failed channel with its error.
- [x] AC-3.3 If `-t` or `-b` is missing, then the command shall exit 2 with click's usage error
  and send nothing.
- [x] AC-3.4 When `-c discord` is given, only the Discord channel shall be attempted, plus the OS
  fallback under the existing fallback rule.
- [x] AC-3.5 When the command runs, it shall print only tagged output lines, as the output
  contract requires.

**Dependencies:** T-02.

### Phase 2: The event-bus seam and the local backend

#### T-04: `EventBus` interface and the NATS backend

**Landed:** pull request #956.

**Size:** M

**Deliverables:** new `src/ai_cli/event_bus.py`, `src/ai_cli/config.py` (template keys), a new
`tests/test_event_bus.py`.

- [x] AC-4.1 When `open_bus()` is called with `backend = "nats"`, it shall return a `NatsBus` that
  wraps `NATSClient` with the configured `nats_servers`.
- [x] AC-4.2 When `backend = "auto"` and `sys.platform` is `linux` or `darwin`, `open_bus()` shall
  return a `NatsBus`. When it is `win32`, it shall return a `LocalBus`.
- [x] AC-4.3 If `backend` is any other value, then `open_bus()` shall raise `ValueError` naming the
  allowed values. Callers keep their existing non-fatal handling.
- [x] AC-4.4 When the config file changes `backend` between two `open_bus()` calls in one process,
  the second call shall use the new value.
- [x] AC-4.5 Parity: for each `NATSClient` operation the callers use today (`publish`,
  `publish_event`, `publish_heartbeat`, `subscribe`, `subscribe_durable`, and key-value get and put
  on `hw_state`), `NatsBus` shall produce the same subject, payload and stream as the direct call.
- [x] AC-4.6 If NATS is unreachable, then `NatsBus.publish` shall return `False` without raising,
  as `NATSClient._publish` does.

**Dependencies:** none. It can run in parallel with Phase 1.

#### T-05: `LocalBus`, the SQLite event log

**Landed:** pull request #967.

**Size:** L

**Deliverables:** `src/ai_cli/event_bus.py`, a new `tests/test_event_bus_local.py`.

- [x] AC-5.1 When `publish(subject, payload)` returns `True`, one row with that subject and the
  JSON payload shall exist in `events`, and the modification time of `bell` shall be no earlier
  than the insert.
- [x] AC-5.2 When two processes each run `subscribe_durable` with different consumer names on the
  same subject, each shall receive every message published after its consumer was created, in
  publish order.
- [x] AC-5.3 When a durable consumer's process exits and a new process subscribes with the same
  name, the new process shall receive the messages published while none was running, and no
  message that was already delivered and acknowledged.
- [x] AC-5.4 If a durable consumer's callback raises, then the cursor shall not advance past that
  message, and the next subscription with that name shall receive it again.
- [x] AC-5.5 When `subscribe(subject, cb)` starts, it shall receive only messages published after
  it started.
- [x] AC-5.6 Subject wildcards shall match as this table states:

  <!-- ac-format: decision-table -->

  | Pattern | Subject | Matches |
  |---|---|---|
  | `telemetry.action.>` | `telemetry.action.launch` | yes |
  | `telemetry.action.>` | `telemetry.action` | no |
  | `fleet.worker.*.heartbeat` | `fleet.worker.session-1.heartbeat` | yes |
  | `fleet.worker.*.heartbeat` | `fleet.worker.a.b.heartbeat` | no |
  | `sync.pull.requested` | `sync.pull.requested` | yes |
  | `sync.>` | `quota.snapshot` | no |

  <!-- /ac-format -->

- [x] AC-5.7 When a message is published while a subscriber is waiting, the callback shall run
  within 1 second on Linux, macOS and Windows CI.
- [x] AC-5.8 If the watchdog wake is lost (simulated by stopping the observer), then the callback
  shall still run within `poll_seconds + 1` seconds.
- [x] AC-5.9 When `kv_put(bucket, key, value)` is followed by `kv_get(bucket, key)` from another
  process, the second call shall return `value`. If the key is absent, then `kv_get` shall return
  `None`.
- [x] AC-5.10 When rows are older than `retention_days` or the count exceeds `max_events`,
  publishing shall delete the excess oldest rows. A durable consumer whose cursor was pruned past
  shall resume at the oldest remaining row and log one warning with its name and the skipped count.
- [x] AC-5.11 If another writer holds the database lock for less than the busy timeout, then
  `publish` shall wait and succeed. If the lock is held longer, then `publish` shall return `False`
  without raising.
- [x] AC-5.12 When 20 processes publish 50 messages each at the same time, `events` shall hold
  exactly 1000 rows with distinct ids.
- [x] AC-5.13 If the resolved bus path is a UNC path (it starts with two backslashes), then
  `LocalBus` shall refuse to open it, with an error stating that the bus needs a local disk.

**Dependencies:** T-04.

#### T-06: Move every NATS caller onto `open_bus()`

**Landed:** pull request #993.

**Size:** M

**Deliverables:** the files in the inventory below, and their tests.

Inventory at `217f4c3c`, 17 `NATSClient(` call sites outside `messaging.py`. Re-measure with
`git grep -n "NATSClient(" -- src` before starting.

| File (call sites) | Use | Moves to |
|---|---|---|
| `main.py` (5): internal `publish-event`, `publish-heartbeat`, `publish-session-event`, `publish`, and `_internal_quota_subscriber` | publish; durable `quota.snapshot` | `bus.publish`; `bus.subscribe_durable` |
| `sync.py` (3): sync watch, sync push, and a raw `client.nc.subscribe` | durable, publish, plain | `bus.subscribe_durable`, `bus.publish`, `bus.subscribe` |
| `telemetry.py` (2) | publish; durable `telemetry.action.>` | `bus.publish`, `bus.subscribe_durable` |
| `quota.py` (2), `agy_quota.py` (2) | `js.key_value("hw_state")` | `bus.kv_get`, `bus.kv_put` |
| `memory.py` (1) | publish dream events | `bus.publish` |
| `transport.py` (1), `vpn_watch.py` (1) | plain `vpn.state.changed` | `bus.subscribe`, `bus.publish` |

- [x] AC-6.1 When the change lands, `git grep -n -E "NATSClient\(|\.nc\.|\.js\." -- src` shall match
  only `messaging.py` and `event_bus.py`.
- [x] AC-6.2 Parity: each caller's existing tests shall pass with `backend = "nats"` and their
  assertions unchanged. A fake that sat below the bus seam, on the raw NATS client, may move to the
  client methods the bus calls. Amended 2026-12-06: ten caller tests faked the raw client, which
  AC-6.1 forbids in callers, so those fakes moved and no assertion changed.
- [x] AC-6.3 When `backend = "local"`, `ai sync push` in one process shall trigger the `sync-watch`
  consumer's pull in another process on the same host.
- [x] AC-6.4 When `backend = "local"`, a quota reading published with `kv_put` shall be what the
  statusline read path returns.
- [x] AC-6.5 If the bus is unavailable, then every publisher shall stay non-fatal, as it is today,
  and exit with its current exit code.

**Dependencies:** T-05.

#### T-07: Windows defaults, end to end

**Size:** S

**Deliverables:** `src/ai_cli/messaging.py` (tunnel skip), the Windows CI test, and the config
template comment.

- [x] AC-7.1 When `ai internal publish-heartbeat` runs on Windows with the default config, it shall
  finish without any TCP connect to port 4222, in under 1 second of wall time on Windows CI. The
  failing connect it replaces costs at least 3 seconds in retry sleeps alone.
- [x] AC-7.2 When `NATSClient.connect` runs on `win32`, it shall not start `ssh` (D-11).
- [x] AC-7.3 When a Windows CI job publishes from one `ai` process while a durable consumer runs in
  another, the consumer shall receive the message. This is a real two-process test, with no mocks.

**Dependencies:** T-06.

### Phase 3: Windows-safe session state

#### T-08: `replace_file` and its adoption

**Landed:** pull request #951.

**Size:** M

**Deliverables:** new `src/ai_cli/atomic_file.py`, the adopting modules, a new
`tests/test_atomic_file.py`.

- [x] AC-8.1 When `replace_file(src, dst)` runs on `linux` or `darwin`, it shall call
  `Path.replace` once and propagate any error unchanged.
- [x] AC-8.2 When `Path.replace` raises `PermissionError` on `win32` and a later attempt succeeds
  within 1 second in total, `replace_file` shall return normally, and `dst` shall hold `src`'s
  content.
- [x] AC-8.3 If every attempt fails for 1 second in total, then `replace_file` shall raise the last
  `PermissionError`, and `src` shall still exist.
- [x] AC-8.4 When a Windows CI test holds `dst` open for reading in one thread for 200 ms while
  another thread calls `replace_file`, the replace shall succeed after the reader closes. This uses
  a real file, with no mocks.
- [x] AC-8.5 The task records, for each of the 45 single-argument `replace` calls found by
  `git grep -n -E "\.replace\([^,()\"']+\)|os\.replace\(" -- src`, whether another process reads
  the target. Every call whose target is read elsewhere shall use `replace_file`. The session-script
  writer in `main.py` keeps its move-aside fallback.
- [x] AC-8.6 When `session_registry._write` runs on Windows while another process calls
  `load_registry()` in a loop, 100 consecutive writes shall all succeed.

**Dependencies:** none.

#### T-09: Per-session file names on Windows

**Landed:** pull request #950.

**Size:** S

**Deliverables:** the launch path's name check, and its launch tests.

- [x] AC-9.1 If, on `win32`, a launch's session name differs from another valid name only in case,
  then the launch shall be refused before any state file is written. Already met on every platform:
  the session charset rule accepts only lowercase ASCII letters, digits and single hyphens, so a
  case variant is refused at launch and two names can never differ only in case.
- [x] AC-9.2 If, on `win32`, a launch is given a reserved device name (`CON`, `PRN`, `AUX`, `NUL`,
  `COM1` to `COM9`, `LPT1` to `LPT9`), then the session's file stem shall not be that name. Already
  met: every session title starts with the owning repository's alias and a hyphen and carries no
  dot, so a reserved word only ever appears inside a longer stem such as `myrepo-host-con-1`.
- [x] AC-9.3 Parity: on `linux` and `darwin`, the same names are accepted and refused as on
  `win32`, because the name grammar is not platform-specific.

Amended 2026-12-05: the first draft of these criteria assumed that mixed-case names could launch.
They cannot, so T-09 adds no Windows-only check. Its tests,
`tests/test_session_names_windows.py`, pin both guarantees at the launch entry point with the
platform set to `win32`, so a later change to the name grammar that reopens either collision fails
them.

**Dependencies:** none.

#### T-10: Documentation

**Size:** S

**Deliverables:** `README.md`, [notification-system.md](../designs/notification-system.md),
[event-driven-platform.md](../designs/event-driven-platform.md),
[windows-support-plan.md](windows-support-plan.md), and this plan's status.

- [x] AC-10.1 The README's Windows section shall state that toasts need no extra install, show how
  to register an AUMID with `register_hkey_aumid` and set `app_id`, and state that the event bus
  defaults to the local SQLite backend on Windows.
- [x] AC-10.2 The two design docs shall each carry a dated update note pointing to this plan. The
  Windows support plan's "Out of scope" entry for NATS shall point here.
- [x] AC-10.3 `scripts/generate_docs.py --check` shall pass with the new command documented.

**Dependencies:** T-03, T-07, T-09.

## Batch Plan

| Batch | Tasks | Gate (automated) |
|---|---|---|
| 1 | T-01, T-04, T-08, T-09 | CI green on Linux, macOS and Windows; AC-1.2 checked first |
| 2 | T-02, T-05 | CI green; AC-5.7 latency met on all three |
| 3 | T-03, T-06 | CI green; parity ACs 4.5 and 6.2 |
| 4 | T-07, T-10 | Windows CI two-process test green |

Phase 3 has no dependency on the other phases, so it can land in any batch.

## Test Plan

Tests start from what each piece is for, at its real entry point.

- **Notifications.** CLI tests run `ai notifications send` through click's runner with a fake
  `windows_toasts` module in `sys.modules`, on all three CI operating systems. They assert on the
  `Toast` the fake received (`text_fields`, `launch_action`). On the Windows CI job, a test marked
  `skipif(sys.platform != "win32")` imports the real library, builds the real `Toast` and calls
  `show_toast`. It asserts either a clean success or a clean `success=False`, because a hosted
  runner may have no notification platform. T-01 records which one happens.
- **Event bus.** `LocalBus` tests use a real SQLite file under `tmp_path` and real child processes,
  with no mocked database. The redelivery, latency and concurrency ACs (5.2 to 5.4, 5.7, 5.12) run
  on Linux, macOS and Windows CI. `NatsBus` parity tests patch `nats.connect` at the library
  boundary, as the current messaging tests do.
- **State.** `replace_file` has a cross-platform fault-injection test (a `PermissionError` raised
  twice, then success) and the Windows-only real open-file test of AC-8.4.
- **Selection.** For changes to each module, `scripts/select_tests.py plan` must list the new test
  files. Run it locally on each PR to confirm the Windows shard picks them up.
- **Conventions.** Test names follow `test_{given}_{when}_{then}`. No `# pragma: no cover` is
  added.

## Risks

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| 1 | No pywinrt wheel for Python 3.14 on Windows | Install needs a compiler | AC-1.2 runs first. If it fails, pin to the newest version with wheels, or stop and report |
| 2 | Toasts cannot display on a hosted CI runner | The real toast test cannot prove display | The test asserts a clean result either way. Display and click-through are checked once on a Windows desktop in the built review |
| 3 | A durable consumer is offline longer than retention | Messages are skipped | AC-5.10 logs a warning with the count; retention is configurable |
| 4 | The state directory is redirected to a network share | WAL does not work across hosts | AC-5.13 refuses a UNC bus path with a clear error |
| 5 | A handler for an allowed scheme acts on a crafted URL | An unwanted action on click | The scheme allow-list (D-3), and no package-owned scheme (D-12) |

## Implementation Audit

Every AC in the Task Breakdown is checked. Each task landed in one squash commit on main:

| Task | Pull request | Merge commit |
|---|---|---|
| T-01 | #949 | `e1c04795` |
| T-02 | #970 | `8fe86342` |
| T-03 | #995 | `c95344ce` |
| T-04 | #956 | `fc9fd634` |
| T-05 | #967 | `68cd98a1` |
| T-06 | #993 | `69470b93` |
| T-07 | #1001 | `b3523f4b` |
| T-08 | #951 | `cb48d33c` |
| T-09 | #950 | `58b9164a` |
| T-10 | #1002 | `ffb4ecc0` |

AC-7.1 times `ai internal publish-heartbeat` from after the CLI has been imported, so the 1 second
bound covers the command and leaves out Python interpreter start-up. Interpreter start-up alone
varies widely between hosted runners.

**Audit completed:** 2026-12-06.

## Human Gates

| Gate | After | Decision needed |
|------|-------|-----------------|
| Plan approval | none needed | Every Decision is resolved and no Open Question remains, so the plan is approved as written |
| Built review | After it is merged, released and live-verified | The maintainer reviews the AI's decisions D-1 to D-13 and checks one toast and its click-through on a Windows desktop |

## Decisions

### Decision Summary

| # | Decision | Options Considered | Recommended (AI) | Chosen | Diverged? | Rationale | Status |
|---|----------|-------------------|------------------|--------|-----------|-----------|--------|
| D-1 | Windows toast library | (a) Windows-Toasts, (b) win11toast, (c) desktop-notifier, (d) keep plyer | (a) | | | Only maintained library whose click opens a URL after the sender exits | Resolved (AI) |
| D-2 | How it is installed | (a) `win32`-marked hard dependency, (b) optional extra | (a) | | | The skipped extra is why toasts fail silently today | Resolved (AI) |
| D-3 | Deep link shape | (a) one `url` opened on click, (b) a list of buttons | (a) | | | Covers every current use with one parameter | Resolved (AI) |
| D-4 | App identity | (a) library default plus an optional configured AUMID, (b) the package registers its own | (a) | | | No unasked registry write | Resolved (AI) |
| D-5 | NATS substitute on Windows | (a) SQLite log on the stdlib, (b) NATS server, (c) litequeue or persist-queue, (d) file-drop, (e) named pipes | (a) | | | Only option with fan-out, durability and a key-value store and no supervised process | Resolved (AI) |
| D-6 | Backend selection | (a) config key with an `auto` default, (b) probe port 4222 per call | (a) | | | Deterministic; no connect cost per call | Resolved (AI) |
| D-7 | Integration seam | (a) one `EventBus` interface, (b) a Windows branch per call site | (a) | | | One place decides the backend | Resolved (AI) |
| D-8 | Local bus semantics | (a) at-least-once, new-only plain subscribe, bounded retention, (b) exactly-once | (a) | | | Same guarantees the callers have from JetStream | Resolved (AI) |
| D-9 | Replace against an open reader | (a) one helper with a bounded retry, (b) every reader takes the lock | (a) | | | Covers files with no lock and readers in other tools | Resolved (AI) |
| D-10 | Per-session file names | (a) refuse colliding and reserved names on Windows, (b) encode names into safe stems | (a) | | | No path migration on any platform | Resolved (AI) |
| D-11 | Remote NATS from Windows | (a) no package-managed tunnel on Windows, (b) port the tunnel | (a) | | | `ssh -f` on Windows is unverified, and nobody has asked for it | Resolved (AI) |
| D-12 | Package-owned URI scheme | (a) none, (b) opt-in registration command, (c) register at install | (a) | | | No caller needs it (YAGNI) | Resolved (AI) |
| D-13 | Bus events as toasts | (a) none, (b) a `notify.>` subscriber | (a) | | | No publisher emits notification events (YAGNI) | Resolved (AI) |

Every decision was resolved by Claude Opus 5.5 (`us.anthropic.claude-opus-5-5`) on 2026-12-05.
The Chosen column stays empty until the built review.

### Decision Details

<a id="d-1"></a>

#### D-1: Windows toast library, `✅ Resolved: (a) Windows-Toasts`

<!-- format-decision:begin id="D-1" task="none" -->
**Context.** The Windows branch uses plyer, which cannot carry a click target. The backlog item asks
for deep links. A CLI process has exited by the time anyone clicks, so the link must be handled by
Windows itself.

##### (a) Windows-Toasts

**Pros:**

- Released 2026-11-23 (1.4.0), Apache-2.0, Python 3.11 to 3.15, five releases since 2024.
- `launch_action` opens a URL or protocol through Windows, so the link works after the `ai` process
  has exited and from Action Center, with any AUMID.
- No PowerShell.

**Cons:**

- Depends on native pywinrt wheels; a missing wheel for the dev Python would force a source build.
- 146 stars, a smaller community than win11toast's.

##### (b) win11toast

**Pros:**

- Protocol activation through `on_click` and protocol-type buttons; 338 stars.

**Cons:**

- Declares no supported Python range.
- Its documentation does not state that a click works after the sender exits.

##### (c) desktop-notifier

**Pros:**

- One library for macOS, Linux and Windows; actively released (6.3.0, 2026-11-29).

**Cons:**

- Clicks run Python callbacks that need a running event loop, so a click on a toast from a CLI call
  that has exited does nothing. Opening a URL on click is not documented.

##### (d) Keep plyer

**Pros:**

- No change.

**Cons:**

- No click target; last release 2022; classifiers stop at Python 3.11.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) Windows-Toasts
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-1; decision-topic=windows-toast-library; governs=code:src/ai_cli/notifications.py; normalized-proposition=windows toasts use windows-toasts launch_action for deep links; applicability=platform:win32; outcome-id=windows-toasts; relation=different-question; related-decision-id=windows-support/D2; supersedes=windows-support/D2; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

It is the only maintained candidate whose click works after the sender has exited, which is the
requirement. Mitigations: AC-1.2 resolves the lock on Windows CI before any other work, so a
missing wheel stops the task at its first step instead of breaking installs. The small community is
bounded by the library's narrow surface: the package uses `Toast`, `launch_action` and two toaster
classes, and a replacement would touch only `_send_os_notification`. Criterion: reversibility (a
two-way door contained in one function). Confidence: high.
<!-- format-decision:end -->

---

<a id="d-2"></a>

#### D-2: How the toast library is installed, `✅ Resolved: (a) win32-marked hard dependency`

<!-- format-decision:begin id="D-2" task="none" -->
**Context.** plyer ships as the optional `notify-win` extra, and a missing extra produces the silent
"success" the research found.

##### (a) A hard dependency marked `sys_platform == 'win32'`

**Pros:**

- Windows users get working toasts with a plain install; Linux and macOS install nothing extra.
- Same pattern as `tzdata` in [pyproject.toml](../../pyproject.toml).

**Cons:**

- Every Windows install pulls the pywinrt wheels, even with notifications turned off.

##### (b) Keep an optional extra

**Pros:**

- A smaller base install.

**Cons:**

- The missing extra is why toasts fail silently today. A step most users skip is not a working
  default.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) A hard dependency marked `sys_platform == 'win32'`
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-2; decision-topic=windows-toast-packaging; governs=config:pyproject.toml; normalized-proposition=windows-toasts is a win32-marked hard dependency and the notify-win extra is removed; applicability=platform:win32; outcome-id=hard-dependency; relation=different-question; related-decision-id=windows-support/D2; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

plyer and the `notify-win` extra are removed outright, with no compatibility shim (pre-v1). The
listed Con is the cost of a dependency, which is not weighed against a working default. Unused
wheels cost disk space and nothing else, because the import happens only inside
`_send_os_notification`. Criterion: cost of the wrong simple option, since the extra is the defect.
Confidence: high.
<!-- format-decision:end -->

---

<a id="d-3"></a>

#### D-3: Deep link shape, `✅ Resolved: (a) one url opened on click`

<!-- format-decision:begin id="D-3" task="none" -->
**Context.** `Notifier.send` has no link parameter. The link has to mean something on every
channel, and Windows hands it to whatever handler owns its scheme.

##### (a) One `url`, opened when the toast body is clicked

**Pros:**

- Covers the uses: open a pull request, a log file, or a file in an editor.
- One parameter on `Notifier.send` and one CLI option.

**Cons:**

- No toasts with several actions.

##### (b) A list of buttons, each with its own target

**Pros:**

- Richer toasts.

**Cons:**

- No caller needs it yet, and `osascript` and `notify-send` cannot give it the same meaning.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) One `url`, opened when the toast body is clicked
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-3; decision-topic=notification-deep-link-shape; governs=code:src/ai_cli/notifications.py; normalized-proposition=Notifier.send takes one optional url checked against an allow-list of schemes; applicability=platform:all; outcome-id=single-url; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

`url` is checked against `[notifications] url_schemes` before use. Windows opens it on click. On
macOS, Linux and the Discord channel it is appended to the body as the last line, so the link is
not lost. A URL whose scheme is not allowed is dropped, the notification still goes out, and each
channel result's `error` names the refused scheme. The allow-list exists because Microsoft warns
that a scheme handler receives untrusted input. Mitigation of the Con: `url` is a keyword
parameter, so adding `actions` later changes no existing caller. Criterion: YAGNI for the button
list. Confidence: high.
<!-- format-decision:end -->

---

<a id="d-4"></a>

#### D-4: App identity (AUMID), `✅ Resolved: (a) library default plus an optional configured AUMID`

<!-- format-decision:begin id="D-4" task="none" -->
**Context.** The AUMID decides the name and icon a toast shows. Without a registered one,
Windows-Toasts attributes toasts to Command Prompt.

##### (a) Library default, with an optional configured AUMID

`WindowsToaster("ai-cli-utils")` by default; `InteractableWindowsToaster("ai-cli-utils", app_id)`
when `[notifications.windows] app_id` is set.

**Pros:**

- The package writes nothing to the registry.
- A user who wants the package's own name and icon runs the library's `register_hkey_aumid` once
  and sets one config key.

**Cons:**

- By default, toasts are attributed to "Command Prompt".

##### (b) The package registers its own AUMID on first use

**Pros:**

- A proper name and icon with no user step.

**Cons:**

- An unasked registry write on every Windows install, plus an unregister path to maintain.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) Library default, with an optional configured AUMID
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-4; decision-topic=windows-toast-aumid; governs=code:src/ai_cli/notifications.py; normalized-proposition=the package never writes the registry and uses a configured AUMID when one is set; applicability=platform:win32; outcome-id=configured-aumid; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Mitigation of the Con: the toast's title is the notification title, so the content is clear, and the
README (T-10) documents the one command that sets the package's own name. Criterion: blast radius,
since a registry write reaches outside the package. Confidence: high.
<!-- format-decision:end -->

---

<a id="d-5"></a>

#### D-5: NATS substitute on Windows, `✅ Resolved: (a) SQLite event log on the standard library`

<!-- format-decision:begin id="D-5" task="none" -->
**Context.** Callers need publish, plain subscribe, named durable consumers that each see every
message, and a key-value store. Nothing in the package starts a NATS server, and Windows has no
default supervisor to start one.

##### (a) A SQLite event log on the standard library, woken by watchdog

**Pros:**

- Provides every pattern the callers use, including fan-out to named durable consumers and a
  key-value table.
- No supervised process and no listening port; runs without administrator rights.
- Testable with real processes on all three CI operating systems.

**Cons:**

- Built, not adopted: about 300 lines to maintain.
- Host-local only.

##### (b) NATS server on Windows

**Pros:**

- Official Windows builds; no caller changes at all.

**Cons:**

- Something must install, start and restart a native server per user. On Windows that means a
  service install, which likely needs administrator rights, or a scheduled task the package would
  own.

##### (c) litequeue or persist-queue

**Pros:**

- Adopted, SQLite-backed and durable.

**Cons:**

- Work-queue semantics: each message reaches one consumer.
- litequeue needs Python 3.12, above the package's 3.11 floor.
- Neither has a key-value store.

##### (d) File-drop directory with watchdog

**Pros:**

- Durable and easy to inspect.

**Cons:**

- Windows refuses a rename or delete while a reader holds the file open.
- Ordering, retention and cursors would be rebuilt by hand.

##### (e) Named pipes

**Pros:**

- In the standard library (`multiprocessing.connection`, `AF_PIPE`).

**Cons:**

- Point-to-point. A broker process must stay up, and nothing is held for a consumer that is down.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) A SQLite event log on the standard library, woken by watchdog
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-5; decision-topic=windows-event-bus; governs=code:src/ai_cli/event_bus.py; normalized-proposition=a stdlib sqlite event log replaces nats on windows by default; applicability=platform:win32; outcome-id=sqlite-log; relation=different-question; related-decision-id=event-driven-platform/D2; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Built because no adoptable candidate meets the fan-out and key-value requirement without a
supervised server. Mitigations: the build cost is bounded by T-05's ACs, which pin the semantics to
the JetStream behaviour the callers already rely on. Being host-local matches what the callers use
today, since cross-machine delivery rides the tunnel or git sync. NATS stays selectable on Windows
through `backend = "nats"` for anyone who runs a server. Criterion: cost of the wrong simple option.
A NATS dependency with no supervisor leaves every Windows publisher paying a failed connect.
Confidence: high.
<!-- format-decision:end -->

---

<a id="d-6"></a>

#### D-6: How the backend is chosen, `✅ Resolved: (a) config key with an auto default`

<!-- format-decision:begin id="D-6" task="none" -->
**Context.** Linux and macOS must keep NATS. Windows needs the local bus without setup.

##### (a) `[messaging] backend`, with `auto` as the default

**Pros:**

- Deterministic: one host uses one backend, so events never split between two stores.
- `auto` keeps Linux and macOS exactly as they are and makes Windows work with no setup.

**Cons:**

- A Windows user with a NATS server must set `backend = "nats"`.

##### (b) Probe `localhost:4222` on each call and fall back to local

**Pros:**

- No configuration.

**Cons:**

- Adds a connect attempt to every call, which is the cost this plan removes.
- A server that comes and goes would scatter events across two stores.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) `[messaging] backend`, with `auto` as the default
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-6; decision-topic=event-bus-backend-selection; governs=config:messaging.backend; normalized-proposition=the messaging backend is a config key read at call time with an auto default that resolves by platform; applicability=platform:all; outcome-id=config-auto; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Mitigation of the Con: the config template and the README (T-10) state the one key to set, and the
key is read at call time, so changing it needs no restart. Criterion: reversibility. Confidence:
high.
<!-- format-decision:end -->

---

<a id="d-7"></a>

#### D-7: The integration seam, `✅ Resolved: (a) one EventBus interface`

<!-- format-decision:begin id="D-7" task="none" -->
**Context.** Seventeen call sites construct `NATSClient` directly, and several reach into its raw
`nc` and `js` attributes.

##### (a) One `EventBus` interface used by every caller

```python
class EventBus(Protocol):
    async def publish(self, subject: str, payload: dict) -> bool: ...
    async def subscribe(self, subject: str, callback: Callable[[dict], Awaitable[None]]) -> None: ...
    async def subscribe_durable(
        self, subject: str, consumer: str, callback: Callable[[dict], Awaitable[None]]
    ) -> None: ...
    async def kv_get(self, bucket: str, key: str) -> dict | None: ...
    async def kv_put(self, bucket: str, key: str, value: dict) -> bool: ...
    async def close(self) -> None: ...


def open_bus(config: dict | None = None) -> EventBus: ...
```

`NatsBus` wraps the existing `NATSClient` and keeps its connect, tunnel, stream and fallback
behaviour unchanged. The method names match the client's current ones, so most call sites change
one constructor line.

**Pros:**

- One place decides the backend; no platform branches at call sites.
- The NATS-only details (`nc`, `js`, streams, tunnel) stop leaking into callers.

**Cons:**

- Touches every NATS caller.

##### (b) A Windows branch at each call site

**Pros:**

- Smaller first change.

**Cons:**

- Seventeen call sites each grow two code paths, and every new caller has to remember the branch.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) One `EventBus` interface used by every caller
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-7; decision-topic=event-bus-integration-seam; governs=code:src/ai_cli/event_bus.py; normalized-proposition=every publisher and subscriber goes through open_bus and no caller touches the raw nats client; applicability=platform:all; outcome-id=eventbus-interface; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Mitigation of the Con: T-06 moves the callers in one task with a parity AC per caller (AC-6.2), and
AC-6.1 makes the boundary a grep that fails if a raw client use comes back. Criterion: expected
lifetime, since every future caller pays the branch under (b). Confidence: high.
<!-- format-decision:end -->

---

<a id="d-8"></a>

#### D-8: Local bus delivery semantics, `✅ Resolved: (a) at-least-once with bounded retention`

<!-- format-decision:begin id="D-8" task="none" -->
**Context.** Callers rely on JetStream's durable consumers (acknowledged after the callback) and on
core subscribe (new messages only).

##### (a) At-least-once durable consumers, new-only plain subscribe, bounded retention

- `publish` inserts one row in a transaction, then touches `bell` in the bus directory.
- `subscribe_durable(subject, consumer, cb)` creates the consumer's cursor at the current maximum id
  the first time, then delivers each matching row after its cursor in id order. The cursor advances
  only after `cb` returns, so a crash redelivers the row. This matches the acknowledge-after-callback
  order in `NATSClient.subscribe_durable`.
- `subscribe(subject, cb)` delivers only rows published after it started, matching NATS core
  subscribe.
- Subjects use NATS wildcards: `*` matches one token and `>` matches one or more trailing tokens.
- Subscribers wait on a watchdog event for the bus directory, with `poll_seconds` as a backstop.
- Publishing prunes rows older than `retention_days` and beyond `max_events`, at most once a minute
  per process.
- The database uses WAL mode and a 5-second busy timeout.

**Pros:**

- Same guarantees the callers already have from JetStream.

**Cons:**

- A redelivered message can be processed twice, as with NATS today.
- A consumer offline longer than retention misses messages.

##### (b) Exactly-once

**Pros:**

- No duplicates.

**Cons:**

- Needs the callback's side effect inside the bus transaction, which no caller can offer.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) At-least-once durable consumers, new-only plain subscribe, bounded retention
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-8; decision-topic=local-bus-delivery-semantics; governs=code:src/ai_cli/event_bus.py; normalized-proposition=local durable consumers are at-least-once with a cursor advanced after the callback; applicability=backend:local; outcome-id=at-least-once; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Mitigations: duplicates are already tolerated by every current durable consumer, because JetStream
redelivers the same way. A consumer that falls behind retention resumes at the oldest row and logs
one warning with its name and the count skipped (AC-5.10), and `retention_days` is configurable.
Criterion: blast radius, since the semantics must match what callers already assume. Confidence:
high.
<!-- format-decision:end -->

---

<a id="d-9"></a>

#### D-9: Replacing a file another process has open, `✅ Resolved: (a) one helper with a bounded retry`

<!-- format-decision:begin id="D-9" task="none" -->
**Context.** `load_registry()` reads without the lock while `_write` replaces the file, and Windows
refuses a replace while the target is open. Only one of 45 replace call sites handles that today.

##### (a) One helper, `replace_file(src, dst)`, with a bounded retry on Windows

On `win32`, a `PermissionError` from `Path.replace` is retried with growing waits for at most one
second in total, then re-raised. On other platforms it is a plain `Path.replace`.

**Pros:**

- A lockless reader holds a file open for milliseconds, so a short retry clears the race.
- One tested helper replaces per-site handling.
- No reader has to change.

**Cons:**

- A reader that holds the file open longer than a second still fails the write.

##### (b) Every reader takes the registry lock

**Pros:**

- Removes the race at its source for the registry.

**Cons:**

- Covers only files that have a lock, and readers in other tools cannot be made to take it.
- Serialises reads on every platform.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) One helper, `replace_file(src, dst)`, with a bounded retry on Windows
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-9; decision-topic=windows-file-replace; governs=code:src/ai_cli/atomic_file.py; normalized-proposition=shared state files are replaced through one helper that retries a windows sharing violation for at most one second; applicability=platform:win32; outcome-id=replace-helper; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

The helper is adopted at every state file another process reads, as inventoried in T-08. The
session-script writer keeps its own move-aside fallback, because a running script stays open for
its whole run. Mitigation of the Con: the residual failure is bounded and visible. After one second
the helper raises the real `PermissionError` and leaves `src` in place (AC-8.3), so the caller's
existing error handling reports it and no data is lost. Criterion: blast radius. Confidence: high.
<!-- format-decision:end -->

---

<a id="d-10"></a>

#### D-10: Per-session file names on Windows, `✅ Resolved: (a) refuse colliding and reserved names on Windows`

<!-- format-decision:begin id="D-10" task="none" -->
**Context.** Several state files are named after the session. NTFS compares names without case and
reserves device names, so two names valid on Linux can map to one file on Windows.

##### (a) Refuse names Windows cannot store as distinct files

On `win32`, a launch is refused when its name equals an existing record's name compared without
case, or when its stem is a reserved device name.

**Pros:**

- No change to file names on any platform, so no migration.
- Fails at launch, before any state file is written.

**Cons:**

- A name valid on Linux can be refused on Windows.

##### (b) Encode names into case-safe, reserved-safe stems

**Pros:**

- Every name works everywhere.

**Cons:**

- Changes every per-session path on every platform, which needs a migration of existing state.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) Refuse names Windows cannot store as distinct files
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-10; decision-topic=windows-session-file-names; governs=code:launch-name-check; normalized-proposition=on windows a launch refuses a case-colliding or reserved session name; applicability=platform:win32; outcome-id=refuse-at-launch; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Mitigation of the Con: the refusal message names the colliding session or the rule (AC-9.1,
AC-9.2), so the user picks another name at once. Session names in practice carry a lowercase
prefix, so the refusal should be rare. Criterion: reversibility, since encoding names is a one-way
migration. Confidence: medium. How often real names collide was not measured.

Amended 2026-12-05: implementing T-09 found that the existing name grammar already rules out both
collisions, so option (a) needs no new check. See T-09.
<!-- format-decision:end -->

---

<a id="d-11"></a>

#### D-11: Remote NATS from a Windows host, `✅ Resolved: (a) no package-managed tunnel on Windows`

<!-- format-decision:begin id="D-11" task="none" -->
**Context.** `NATSClient` opens `ssh -fNL` to reach a remote server. How Windows OpenSSH treats
`-f` was not verified, and Windows has no circusd to supervise a long-running child.

##### (a) No package-managed tunnel on Windows

`NATSClient._open_ssh_tunnel` is skipped on `win32`. A Windows user who wants remote NATS runs
their own forward and sets `backend = "nats"`.

**Pros:**

- Avoids `ssh -f` on a platform where its behaviour is unverified.

**Cons:**

- Tunnel-based cross-machine events need a manual forward on Windows.

##### (b) Port the tunnel, holding `ssh -NL` as a child process

**Pros:**

- Parity with macOS and Linux.

**Cons:**

- Needs a supervised long-running child on a platform without circusd.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) No package-managed tunnel on Windows
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-11; decision-topic=windows-remote-nats; governs=code:src/ai_cli/messaging.py; normalized-proposition=the nats ssh tunnel is not started on windows; applicability=platform:win32; outcome-id=no-tunnel; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Mitigation of the Con: git sync, the existing cross-machine transport, works on Windows unchanged.
The README (T-10) shows the manual `ssh -NL` forward for anyone who wants NATS events from another
host. Criterion: YAGNI, since no Windows user has asked for tunnel delivery. Confidence: high.
<!-- format-decision:end -->

---

<a id="d-12"></a>

#### D-12: A package-owned URI scheme, `✅ Resolved: (a) none`

<!-- format-decision:begin id="D-12" task="none" -->
**Context.** A scheme such as `ai-cli-utils:` could let a toast click focus a session. A per-user
registration under `HKCU\Software\Classes` needs no administrator rights, but its handler receives
untrusted input.

##### (a) None; links use existing schemes only

**Pros:**

- No registry write and no handler that parses untrusted URIs.

**Cons:**

- A toast cannot focus a session or run a package action on click.

##### (b) An opt-in `ai notifications register-scheme` command

**Pros:**

- Session-focused deep links for users who opt in.

**Cons:**

- A URI handler that must validate every argument and confirm any state change, as Microsoft
  advises.

##### (c) Register at install time

**Pros:**

- Works with no user step.

**Cons:**

- An unasked registry write, with the same handler risk as (b).

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) None; links use existing schemes only
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-12; decision-topic=package-uri-scheme; governs=scope:notifications; normalized-proposition=the package registers no uri scheme; applicability=platform:win32; outcome-id=none; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

No caller needs a package action on click. Mitigation of the Con: `url` already accepts any
allow-listed scheme, so adding `ai-cli-utils` to `url_schemes` later is a config change once a
handler exists, and no call site changes. Criterion: YAGNI. Confidence: high.
<!-- format-decision:end -->

---

<a id="d-13"></a>

#### D-13: Bus events as toasts, `✅ Resolved: (a) none`

<!-- format-decision:begin id="D-13" task="none" -->
**Context.** The event-driven design names a notification subscriber, but no publisher emits a
notification event on any platform today.

##### (a) None; senders call `Notifier` or `ai notifications send` directly

**Pros:**

- One delivery path, already logged in `notification_log`.

**Cons:**

- A sender on another host cannot raise a toast here through the bus.

##### (b) An `ai notifications watch` durable consumer on `notify.>`

**Pros:**

- Durable, decoupled delivery once a publisher exists.

**Cons:**

- A long-running process to supervise, with no publisher to feed it.

##### Recommendation

> **Decision:** ✅ Resolved by Claude Opus 5.5: (a) None; senders call `Notifier` or `ai notifications send` directly
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=high; ai-profile=researcher -->
<!-- decision-lineage: decision-id=windows-notify/D-13; decision-topic=bus-to-toast-subscriber; governs=scope:notifications; normalized-proposition=no subscriber turns bus events into notifications; applicability=platform:all; outcome-id=none; relation=different-question; related-decision-id=event-driven-platform/D5; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Mitigation of the Con: the local bus is host-local anyway, so a remote sender gains nothing from a
subscriber here. `ai notifications send` over SSH reaches the host directly. Once a publisher
exists, (b) is one durable consumer on the `EventBus` interface. Criterion: YAGNI. Confidence:
high.
<!-- format-decision:end -->

---

> **Feedback Round 1:** Your feedback on each decision:
>
> - <enter feedback here>

## Open Questions

None remain. The two scope questions found during research, a package-owned URI scheme and a
bus-to-toast subscriber, were reducible to options and are resolved as D-12 and D-13.

## Approval Log

| Date | Decision | Actor | Notes |
|------|----------|-------|-------|
| 2026-12-05 | D-1 to D-13 | Claude Opus 5.5 | Resolved from the research doc; plan drafted. No human choice recorded yet |
| 2026-12-06 | AC-6.2 | Claude Opus 5.5 | Amended when T-06 landed: caller tests keep their assertions unchanged, and a fake below the bus seam may move to the client methods the bus calls. Ten caller tests faked the raw NATS client, which AC-6.1 forbids in callers |
| 2026-12-06 | Status | Claude Opus 5.5 | T-01 to T-06, T-08, T-09 and T-10 landed on main; T-07 remains |
| 2026-12-06 | Status | Claude Opus 5.5 | T-07 landed (#1001); the plan is complete and the Implementation Audit is filled in |
