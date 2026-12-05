---
title: "Windows notifications with deep links, a NATS substitute on Windows, and Windows-safe session state"
category: research
tags: [research, windows, notifications, toast, event-bus, nats, sqlite, state]
status: complete
source: "claude-opus-5-5-2026-12-05"
template_version: "research-1.2.0"
related_docs:
  - docs/plans/windows-notifications-and-local-event-bus-plan.md
  - docs/plans/windows-support-plan.md
  - docs/designs/notification-system.md
  - docs/designs/event-driven-platform.md
---

<!-- DOC-LINK CONVENTION: link other docs as PLAIN RELATIVE Markdown links with plain link text,
     NO backticks. Never use the vscode://file scheme. -->

# Windows notifications with deep links, a NATS substitute on Windows, and Windows-safe session state

## Founding Ask Coverage

`founding_ask_ref`: N/A. This research comes from a backlog item on the roadmap. No owner request in
the owner's own words started it, so there is no raw founding-ask record to cover. The backlog
item's three targets are covered as follows (non-authoritative index):

| Backlog target | Coverage |
|---|---|
| Toast notifications with deep link support (the item names plyer) | [Section 2](#2-windows-toast-libraries), [Comparison](#comparison) table A |
| A lightweight file-based or SQLite event bus as a NATS substitute on Windows | [Sections 3](#3-what-the-nats-code-does-today-and-what-breaks-on-windows) and [4](#4-event-bus-options-on-windows), table B |
| Session state persistence compatible with Windows paths and filesystem semantics | [Section 5](#5-session-state-on-windows-what-is-done-and-what-is-left) |

**Status:** complete

**Created:** 2026-12-05

## Table of Contents

- [Context](#context)
- [Temporal Scope](#temporal-scope)
- [Executive Summary](#executive-summary)
- [1. What the package does on Windows today](#1-what-the-package-does-on-windows-today)
- [2. Windows toast libraries](#2-windows-toast-libraries)
  - [2.1 How a click can open something](#21-how-a-click-can-open-something)
  - [2.2 Candidates](#22-candidates)
  - [2.3 When to use](#23-when-to-use)
- [3. What the NATS code does today and what breaks on Windows](#3-what-the-nats-code-does-today-and-what-breaks-on-windows)
- [4. Event bus options on Windows](#4-event-bus-options-on-windows)
  - [4.1 NATS server on Windows](#41-nats-server-on-windows)
  - [4.2 SQLite-backed queues](#42-sqlite-backed-queues)
  - [4.3 A SQLite event log built on the standard library](#43-a-sqlite-event-log-built-on-the-standard-library)
  - [4.4 A file-drop directory with a watcher](#44-a-file-drop-directory-with-a-watcher)
  - [4.5 Named pipes](#45-named-pipes)
  - [4.6 When to use](#46-when-to-use)
- [5. Session state on Windows: what is done and what is left](#5-session-state-on-windows-what-is-done-and-what-is-left)
- [Gaps, blindspots and emergent findings](#gaps-blindspots-and-emergent-findings)
- [Comparison](#comparison)
- [Recommendation](#recommendation)
- [Open Questions](#open-questions)
- [Sources](#sources)
- [Appendix: Research Prompt](#appendix-research-prompt)

<!-- doc:region name="context" kind="immutable" -->

## Context

The package has three Windows gaps that one backlog item groups together. Its Windows desktop alert
uses plyer and cannot open anything on click. Its event-driven features assume a NATS server that
nothing provides or supervises on Windows. Its session state files were made path-portable in an
earlier Windows pass, but nobody has checked them against Windows file-sharing rules. This document
compares the open-source options for the first two, inventories what is already done for the third,
and feeds the plan in
[windows-notifications-and-local-event-bus-plan.md](../plans/windows-notifications-and-local-event-bus-plan.md).

Repository facts were measured on commit `217f4c3c` of `main` (2026-12-05). External facts were
fetched on 2026-12-05.

**Primary period:** 2025 to 2026
**Source weighting:** current package metadata and official documentation first; repository code
second; older material only where a library has had no release since.

<!-- /doc:region name="context" -->

<!-- doc:region name="body" kind="replaceable" -->

## Temporal Scope

Package facts (version, release date, licence, Python range) come from PyPI metadata fetched on
2026-12-05, and so are current to that day. Two candidates, plyer and winotify, have had no release
since 2022, and their dates are reported as found. Microsoft's URI-scheme registration page dates
from 2021 and is still the current reference for the registry layout.

## Executive Summary

Use Windows-Toasts for Windows toasts. It is released and maintained (1.4.0, 2026-11-23), Apache-2.0,
and supports Python 3.11 to 3.15. Its `launch_action` opens a URL or any protocol through Windows
itself, so the link still works after the sending CLI process has exited and the toast is sitting
in Action Center [VERIFIABLE][^1][^2]. plyer, the current backend, last released in 2022, has no
click action, and its Python classifiers stop at 3.11 [VERIFIABLE][^14][^15].

On Windows, replace NATS with a small SQLite event log built on the standard library, behind one
event-bus interface. NATS itself runs on Windows [VERIFIABLE][^21], but nothing in the package
installs, starts or supervises a server. The SQLite queue libraries on PyPI are work queues: each
message goes to one consumer. They cannot reproduce the JetStream pattern the code relies on, where
several named durable consumers each see every message, and they offer no key-value store
[VERIFIABLE][^25][^26].

For session state, the path, locking and process-check work is done. One Windows hazard is left. A
file cannot be replaced while another process has it open, and the registry reader takes no lock
([session_registry.py:89](../../src/ai_cli/session_registry.py)). Only one of the 45 single-argument
`replace` call sites in `src/` handles that failure today.

## 1. What the package does on Windows today

- `_send_os_notification` calls `plyer.notification.notify(title, message, app_name)` on Windows
  and passes no click target ([notifications.py:236](../../src/ai_cli/notifications.py)). plyer
  comes from the optional `notify-win` extra ([pyproject.toml](../../pyproject.toml)).
- If plyer is missing, the function returns `success=True` anyway, because the `ImportError` branch
  falls through to the success return. The notification log then records the OS channel as
  delivered when nothing was shown. A test pins this behaviour today
  (`test_when_win32_and_plyer_not_installed_then_returns_success` in
  [test_notifications.py](../../tests/test_notifications.py)).
- `Notifier.send` and `_send_os_notification` take no URL or action parameter. The only in-package
  caller of `Notifier` is `ai notifications list` ([main.py:9732](../../src/ai_cli/main.py)). No
  `ai notifications send` command exists, so a script or another project repository has no CLI
  route to fire a notification.
- `windows-support-plan.md` marks the signal-watch NATS daemon out of scope on Windows
  ([windows-support-plan.md](../plans/windows-support-plan.md), "Out of scope"). That daemon was
  later retired with the handoff system
  ([circus-signal-watch-plan.md](../plans/circus-signal-watch-plan.md)), but the other NATS users
  listed in section 3 are live.

## 2. Windows toast libraries

### 2.1 How a click can open something

Windows offers three activation types on a toast body, a button or a header. Foreground activation
launches the sending app, background activation runs its background task, and protocol activation
launches a different app through a URI [VERIFIABLE][^17]. Only protocol activation fits a CLI.
Foreground and background activation need a registered COM activator or a process that is still
running, and a short-lived `ai` call has exited before anyone clicks.

The Windows-Toasts documentation says that protocol activation needs no activator, works from Action
Center and after the script exits, and works with any AUMID [VERIFIABLE][^2]. A deep link can
therefore use `https:`, `file:` or any scheme a handler is registered for, such as an editor's own
scheme.

A custom scheme for the package itself, for example one that focuses a session, is a registry entry
with a `URL Protocol` value and a `shell\open\command` key [VERIFIABLE][^18]. Per-user entries under
`HKEY_CURRENT_USER\Software\Classes` take part in the merged `HKEY_CLASSES_ROOT` view
[VERIFIABLE][^19], so registration needs no administrator rights [INFERENCE: HKCU is writable by
the user, and the merged view includes every HKCU subkey]. Microsoft warns that the handler receives
the URI from untrusted sources and must validate it, and that quotes and backslashes in the URI can
inject extra command-line arguments [VERIFIABLE][^18].

The AppUserModelID (AUMID) decides the app name and icon a toast shows. Windows-Toasts defaults to
the Command Prompt's AUMID, so toasts are attributed to "Command Prompt" until a custom AUMID is
registered for the current user with its `register_hkey` helper [VERIFIABLE][^3][^4].

### 2.2 Candidates

**Windows-Toasts** (`windows-toasts` on PyPI). Version 1.4.0 was released 2026-11-23 under
Apache-2.0, needs Python 3.11 or later, and lists classifiers for 3.11 to 3.15 [VERIFIABLE][^1].
Its dependencies are five pywinrt projection packages [VERIFIABLE][^1]. Five releases ran from
2024-05 to 2026-11, and 1.4.0 added activators and pywinrt 4 support [VERIFIABLE][^5]. The repository
has 146 stars [VERIFIABLE][^6]. `launch_action` on a toast, or `launch` on a button, opens a URL or
protocol [VERIFIABLE][^2][^7]. Python callbacks (`on_activated`) run only while the script runs,
unless an activator is registered [VERIFIABLE][^2][^3].

**win11toast** (`win11toast`). Version 0.36.3 was released 2026-01-17 under MIT. The package
declares no `requires_python` and no per-version classifiers [VERIFIABLE][^8]. It pulls in twelve
pywinrt packages, OCR, media playback and speech synthesis among them [VERIFIABLE][^8]. `on_click`
accepts a URL, and buttons accept `activationType: protocol` [VERIFIABLE][^8]. The repository has 338
stars and 30 open issues [VERIFIABLE][^9].

**winotify** (`winotify`). Version 1.1.0 was released 2022-02-07 under MIT. Its only version
classifier is Python 3.7 [VERIFIABLE][^10]. It shows toasts by running PowerShell, and its
`add_actions(label, launch)` buttons and the `launch` target open URLs [VERIFIABLE][^10]. It has had
no release in nearly four years.

**desktop-notifier** (`desktop-notifier`). Version 6.3.0 was released 2026-11-29 under MIT, for
Python 3.11 to 3.15, on macOS, Linux and Windows [VERIFIABLE][^11][^12]. On Windows it uses pywinrt
[VERIFIABLE][^11]. Clicks and buttons trigger Python callbacks, and "a running event loop is required
to respond to user interactions" [VERIFIABLE][^13]. Neither the README nor the package description
documents opening a URL or protocol on click [NO SOURCE]. For a CLI that exits right after sending,
that leaves no working click.

**plyer** (`plyer`). Version 2.1.0 was released 2022-11-12 under MIT, with classifiers up to Python
3.11 [VERIFIABLE][^14]. Its Windows notification backend calls a `balloon_tip` helper on a new thread
and defines no click handler or URL parameter [VERIFIABLE][^15]. The package runs its tests on
Python 3.14, three minor versions past plyer's last declared one.

**BurntToast** (PowerShell module). The repository is archived, and its owner says it "is no longer
maintained" [VERIFIABLE][^16]. It is MIT-licensed and needs PowerShell, which the earlier Windows
decision ruled out as a dependency ([windows-support-plan.md](../plans/windows-support-plan.md),
D2).

### 2.3 When to use

Windows-Toasts fits any case where a click must open a URL, a file or a registered scheme after the
sender has gone. win11toast offers the same protocol activation, but it declares no Python range, and
its documentation does not say whether a click works after the sender exits. desktop-notifier would be the choice for one library across all
three operating systems with in-process callbacks, but this package needs neither.

## 3. What the NATS code does today and what breaks on Windows

`messaging.NATSClient` wraps nats-py with JetStream streams for eight subject families
([messaging.py:16](../../src/ai_cli/messaging.py)). It is used for four kinds of traffic:

| Pattern | Users (file) |
|---|---|
| Fire-and-forget publish | heartbeats, session and fleet events, `ai internal publish` ([main.py:3105](../../src/ai_cli/main.py) to 3260), telemetry ([telemetry.py:174](../../src/ai_cli/telemetry.py)), memory-dream events ([memory.py:89](../../src/ai_cli/memory.py)), sync-pull request ([sync.py:2464](../../src/ai_cli/sync.py)) |
| Durable named consumer (JetStream) | `sync-watch` on `sync.pull.requested` ([sync.py:2941](../../src/ai_cli/sync.py)), `telemetry-writer` on `telemetry.action.>` ([telemetry.py:224](../../src/ai_cli/telemetry.py)), the quota-snapshot subscriber ([main.py:3343](../../src/ai_cli/main.py)) |
| Plain subscribe through the raw client | [sync.py:2311](../../src/ai_cli/sync.py), `vpn.state.changed` ([transport.py:886](../../src/ai_cli/transport.py)) |
| JetStream key-value bucket `hw_state` | quota reading and publishing ([quota.py:454](../../src/ai_cli/quota.py), 597), Antigravity quota ([agy_quota.py:375](../../src/ai_cli/agy_quota.py), 524) |

The session script starts `ai sync watch --auto` and `ai memory watch` in the background on every
launch ([session_script.py:1690](../../src/ai_cli/session_script.py)). That script runs under Git
Bash on Windows.

What is Windows-specific:

- No code in `src/` starts or supervises `nats-server`. `git grep nats-server -- src` matches only
  the process-hygiene report. On Linux and macOS the server comes from the host, through systemd,
  launchd or a container. Windows has no such default.
- With nothing listening, every publish is a failed connect. `NATSClient.connect` tries three times
  and sleeps 1 s and then 2 s between attempts ([messaging.py:141](../../src/ai_cli/messaging.py)),
  so each short-lived publisher spends at least 3 s before giving up [INFERENCE: from the retry
  loop; not measured on a Windows host]. Heartbeats run that path on every cycle.
- The SSH tunnel uses `ssh -fNL` ([messaging.py:81](../../src/ai_cli/messaging.py)). How Windows
  OpenSSH treats `-f` was not checked [NO SOURCE].
- Circus, the daemon supervisor, uses `ipc://` endpoints
  ([process_manager.py:51](../../src/ai_cli/process_manager.py)). libzmq says its IPC transport "is
  currently only implemented on operating systems that provide UNIX domain sockets"
  [VERIFIABLE][^30]. The stale-session reaper already refuses native Windows for that reason
  ([process_manager.py:22](../../src/ai_cli/process_manager.py)), so any bus design for Windows must
  not depend on circusd.

The client library is not the problem. nats-py is pure Python, Apache-2.0, at 2.17.0 (2026-11-17)
[VERIFIABLE][^24]. Its PyPI metadata lists no operating-system classifier [VERIFIABLE][^24], so its
Windows support is an inference from it being pure Python plus asyncio [INFERENCE].

## 4. Event bus options on Windows

The substitute has to provide what the callers in section 3 use: publish, plain subscribe, named
durable consumers that each see every message and resume where they stopped, and a small key-value
store. It also has to run without administrator rights and without a supervisor process.

### 4.1 NATS server on Windows

`nats-server` v2.15.3 (2026-11-11) ships `windows-amd64`, `windows-arm64` and `windows-386` zip
builds [VERIFIABLE][^21], under Apache-2.0 [VERIFIABLE][^22]. A third-party PyPI package,
`nats-server-bin`, repackages the binary as wheels, including Windows amd64 and arm64 builds; its
owner is an individual, not the NATS project [VERIFIABLE][^23]. The official page on running the
server as a Windows service no longer resolves, so whether a service install needs administrator
rights was not confirmed [NO SOURCE].

The fit is exact, because every caller works unchanged. The cost is one more long-running native
process per user, which something must start at logon and restart on a crash. On Windows that
something is a service install, which likely needs administrator rights [INFERENCE], or a Task
Scheduler entry the package would have to create. It also brings a listening TCP port.

### 4.2 SQLite-backed queues

**litequeue** 0.14 (2026-07-31, MIT) needs Python 3.12 or later. It treats messages as tasks: a
`pop()` locks a message for one worker, and one database file holds one queue [VERIFIABLE][^25].
That 3.12 floor is above the package's `>=3.11`.

**persist-queue** 1.1.0 (2025-10-25, BSD) offers `SQLiteAckQueue` with ack, nack and failure
marking. It claims full Windows support, but documents thread safety only, not multi-process safety
[VERIFIABLE][^26]. Its examples share one queue among workers, so each item reaches one consumer
[INFERENCE: from the examples; fan-out is not documented].

Neither offers fan-out to several named durable consumers or a key-value store. Wrapping either one
would mean one queue per consumer and a publisher that writes to every queue. That is more code than
the log in 4.3, with less to show for it.

### 4.3 A SQLite event log built on the standard library

This is an append-only `events` table, a `consumers` table that holds each named consumer's last
delivered id, and a `kv` table. It needs only the standard library's `sqlite3`. WAL mode lets
readers and the single writer run concurrently, and it requires every process to be on the same
host [VERIFIABLE][^27], which a host-local bus is anyway. The SQLite page does not state Windows
support for WAL in so many words, though it names `FlushFileBuffers()` as the Windows sync call
[VERIFIABLE][^27]. The package already keeps SQLite databases in the state directory on every
platform ([quota_db.py:81](../../src/ai_cli/quota_db.py), [name_sqlite.py:44](../../src/ai_cli/name_sqlite.py)).

SQLite has no cross-process change notification, so subscribers need a wake signal. watchdog is
already a hard dependency ([pyproject.toml](../../pyproject.toml)). Its 7.1.1 release (2026-11-20,
Apache-2.0, Python 3.11 or later) watches directories on Windows through `ReadDirectoryChangesW`
[VERIFIABLE][^28]. A publisher can touch a bell file after each commit, and subscribers can watch the
bus directory, with a slow poll as a backstop if a wake is lost.

Subject wildcards (`*` and `>`) have to be matched in Python. That is a small, well-specified
function, and it can be tested against the same subjects the NATS path uses.

This is the only option in this section that has to be built. Section 4.2 shows why: no adoptable
SQLite library delivers every message to each named consumer, and none has a key-value store.

### 4.4 A file-drop directory with a watcher

Each event is a file, written to a temporary name and renamed into place. Each consumer keeps a
cursor, and a watcher wakes consumers. It is durable and easy to inspect. On Windows, though, a
rename or delete fails while another process has the file open. The repository already works around
that failure for session scripts ([main.py:2101](../../src/ai_cli/main.py)) and log pruning
([launch_logging.py:198](../../src/ai_cli/launch_logging.py)). Retention, ordering and atomic
cursor updates would all be rebuilt by hand, and SQLite already provides them.

### 4.5 Named pipes

The standard library supports Windows named pipes through `multiprocessing.connection`, with
`AF_PIPE` addresses of the form `\\.\pipe\PipeName` [VERIFIABLE][^29]. A pipe is point-to-point. A
pub/sub bus over pipes needs a broker process that stays up, which is the supervision problem of
4.1 again, and it holds no messages for a consumer that is not running.

### 4.6 When to use

Use the SQLite log for any host where no NATS server is running, which is every Windows host by
default. Keep NATS where a server exists, and where events must cross machines through the tunnel.
Named pipes and a file-drop directory solve no problem here that SQLite does not solve better.

## 5. Session state on Windows: what is done and what is left

Already done, so the plan must not redo it:

- Config, state, cache and data directories resolve to `%APPDATA%` and `%LOCALAPPDATA%` on Windows
  ([config.py:329](../../src/ai_cli/config.py), [config.py:494](../../src/ai_cli/config.py) to 515).
- File locks use portalocker everywhere, and `fcntl` is gone (windows-support-plan T-02). The
  registry lock is [session_registry.py:141](../../src/ai_cli/session_registry.py).
- Process-existence checks use psutil (windows-support-plan T-04).
- The registry writer skips the POSIX-only directory `fsync` on Windows
  ([session_registry.py:169](../../src/ai_cli/session_registry.py)).
- The batch-notification lock lives in `tempfile.gettempdir()`
  ([notifications.py:255](../../src/ai_cli/notifications.py)).
- Windows CI runs the full suite on `windows-latest` with Python 3.14
  ([ci-windows.yml](../../.github/workflows/ci-windows.yml)).

What is left:

- **Replace against a lockless reader.** `load_registry()` reads the registry without taking its
  lock ([session_registry.py:89](../../src/ai_cli/session_registry.py)), while `_write` replaces it
  with `Path.replace` ([session_registry.py:168](../../src/ai_cli/session_registry.py)). On Windows a
  replace fails with `PermissionError` while another process holds the target open. The repository
  handles that failure in one place, the session-script writer
  ([main.py:2101](../../src/ai_cli/main.py)), and its comment and `_RUNNING_FILES_REFUSE_REPLACE =
  os.name == "nt"` ([main.py:2073](../../src/ai_cli/main.py)) record the cause. `git grep` finds 45
  single-argument `replace` calls in 28 files under `src/`, and only that one handles the failure.
  Not every call writes a file that another process reads; classifying them is plan work.
- **No adoptable helper exists.** The usual library, atomicwrites, was archived on 2022-07-16. Its
  author recommends the standard library's `os.replace` instead [VERIFIABLE][^31][^32], and that is
  the call that fails here. A bounded retry on `PermissionError`, used only on Windows, is a few
  lines and belongs in one shared helper.
- **Per-session file names.** Several state files are named after the session
  ([session_restart.py:108](../../src/ai_cli/session_restart.py),
  [transport.py:536](../../src/ai_cli/transport.py), [sync.py:2837](../../src/ai_cli/sync.py),
  [main.py:4628](../../src/ai_cli/main.py)). NTFS compares names without regard to case, and Windows
  reserves device names such as `CON` and `NUL` [HEURISTIC]. Two sessions whose names differ only in
  case would share one file on Windows [INFERENCE]. In practice session names carry a lowercase
  prefix, so whether this happens was not measured.

## Gaps, blindspots and emergent findings

- **Truthful failure.** The plyer branch reports success when nothing was shown (section 1). That
  defect matters more than the library choice, because the notification log is the only record of
  delivery. Any replacement must return `success=False` when no backend is available.
- **The bus is local.** Every option except NATS with the SSH tunnel is host-local. Events that cross
  machines today ride the tunnel or the git staging repository
  ([event-driven-platform.md](../designs/event-driven-platform.md), Decision 3). A Windows host on
  the local bus loses only tunnel delivery, and git sync still works.
- **Wheel availability not checked.** The pywinrt packages declare Python 3.11 to 3.15
  [VERIFIABLE][^20], but this run did not confirm a `cp314` `win_amd64` wheel for every projection
  package Windows-Toasts needs [NO SOURCE]. A missing wheel would mean a source build on Windows, so
  the plan's first task resolves the lock on Windows CI before anything else.
- **AUMID attribution.** Without a registered AUMID, toasts read "Command Prompt" [VERIFIABLE][^4].
  Registering one is a per-user registry write. Windows-Toasts ships a `register_hkey_aumid` command
  for it [VERIFIABLE][^3], so the package can document that command and need not write the registry
  itself.
- **Not measured.** The 3 s connect cost per publish on a Windows host without NATS is derived from
  code, not timed. The frequency of the replace race is also unknown; no Windows failure log was
  available.

## Comparison

Table A, toast libraries. "Click after exit" means a click opens its target after the sending
process has ended.

| Criterion | Windows-Toasts | win11toast | winotify | desktop-notifier | plyer | BurntToast |
|---|---|---|---|---|---|---|
| Latest release | 1.4.0, 2026-11-23 | 0.36.3, 2026-01-17 | 1.1.0, 2022-02-07 | 6.3.0, 2026-11-29 | 2.1.0, 2022-11-12 | v1.1.0, archived |
| Licence | Apache-2.0 | MIT | MIT | MIT | MIT | MIT |
| Python declared | >=3.11 (3.11 to 3.15) | none | 3.7 classifier | >=3.11 (3.11 to 3.15) | up to 3.11 | PowerShell |
| Mechanism | pywinrt, 5 packages | pywinrt, 12 packages | PowerShell | pywinrt | balloon tip | PowerShell |
| Click opens URL or protocol | yes, `launch_action` | yes, `on_click` URL | yes, `launch` | not documented | no | not documented |
| Click after exit | yes, documented | yes, protocol type [INFERENCE] | yes, protocol [INFERENCE] | no, needs event loop | no | not documented |
| Maintenance signal | 5 releases 2024 to 2026, 146 stars | 338 stars, 30 open issues | none since 2022 | active, 161 stars | none since 2022 | archived |
| Fit for this package | best | works; no declared Python range | stale, PowerShell | wrong click model | no deep links | ruled out |

Table B, event bus on Windows.

| Criterion | NATS server | litequeue | persist-queue | SQLite log (stdlib) | File-drop + watchdog | Named pipes |
|---|---|---|---|---|---|---|
| Licence | Apache-2.0 | MIT | BSD | Python and SQLite (public domain) | n/a | stdlib |
| Fan-out to named durable consumers | yes | no, work queue | no, work queue [INFERENCE] | yes, cursor per consumer | yes, hand-built | no |
| Key-value store | yes, JetStream KV | no | no | yes, one table | hand-built | no |
| New dependency | native binary | yes, needs Python 3.12 | yes | none (watchdog already present) | none | none |
| Needs a supervised process | yes | no | no | no | no | yes, a broker |
| Durable across restarts | yes | yes | yes | yes | yes | no |
| Cross-machine | yes, with tunnel | no | no | no | no | no |
| Caller change | none | adapter plus fan-out | adapter plus fan-out | one interface | one interface | broker plus interface |
| Built or adopted | adopted | adopted, wrong shape | adopted, wrong shape | built, about 300 lines [INFERENCE] | built | built |

## Recommendation

1. Replace plyer with Windows-Toasts, as a hard dependency limited to `sys_platform == 'win32'`
   (the same pattern `tzdata` uses in [pyproject.toml](../../pyproject.toml)). Use `launch_action`
   for the deep link. Return `success=False` when the library cannot be imported.
2. Add a `url` argument to `Notifier.send` and an `ai notifications send` command so scripts and
   other repositories can fire a notification with a link. Accept only allow-listed schemes,
   because the URI goes to a handler that runs on click.
3. Put one event-bus interface in front of `NATSClient`, with two backends: the existing NATS one
   and a SQLite event log. A config key selects the backend at call time, and on Windows the
   default is the SQLite log.
4. Add one Windows-safe replace helper with a bounded retry on `PermissionError`. Adopt it at every
   state file that another process reads. Do not redo the path, lock or process-check work.
5. Keep NATS selectable on Windows for anyone who runs a server, but do not install or supervise
   one from the package.

The plan doc carries these as decisions with acceptance criteria:
[windows-notifications-and-local-event-bus-plan.md](../plans/windows-notifications-and-local-event-bus-plan.md).

## Open Questions

1. How does Windows OpenSSH treat `ssh -f`? This run found no source. The plan avoids the question
   by not starting the tunnel on Windows (plan D-11).
2. Does every pywinrt projection package Windows-Toasts needs publish a `cp314` `win_amd64` wheel?
   Not checked here. The plan's first task resolves the lock on Windows CI to answer it.
3. Can a hosted Windows CI runner display a toast? Unknown. The plan's real toast test accepts a
   clean failure, and a desktop check covers display.

Three scope questions came up during the research: a package-owned URI scheme, a subscriber that
turns bus events into toasts, and the tunnel on Windows. Each had concrete options, so the plan
resolves them as decisions D-12, D-13 and D-11.

## Sources

[^1]: Python Package Index. (2026). [Windows-Toasts 1.4.0 project metadata (JSON)](https://pypi.org/pypi/windows-toasts/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Version, date, licence, Python range, dependencies.)
[^2]: DatGuy1. (2026). [Activation and background buttons](https://windows-toasts.readthedocs.io/en/latest/activation.html). Windows-Toasts documentation. Verified accessible (HTTP 200) 2026-12-05. (Protocol activation without an activator, after the script exits, with any AUMID.)
[^3]: DatGuy1. (2026). [Interactable toasts](https://windows-toasts.readthedocs.io/en/latest/interactable.html). Windows-Toasts documentation. Verified accessible (HTTP 200) 2026-12-05. (Callbacks run only while the script runs; default AUMID is the command prompt's.)
[^4]: DatGuy1. (2026). [Custom AUMIDs](https://windows-toasts.readthedocs.io/en/latest/custom_aumid.html). Windows-Toasts documentation. Verified accessible (HTTP 200) 2026-12-05. (`register_hkey` registers an AUMID for the current user.)
[^5]: DatGuy1. (2026). [CHANGELOG](https://github.com/DatGuy1/Windows-Toasts/blob/main/CHANGELOG.rst). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Release history 1.1.1 to 1.4.0.)
[^6]: DatGuy1. (2026). [Windows-Toasts repository](https://github.com/DatGuy1/Windows-Toasts). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Stars, licence, minimal example.)
[^7]: DatGuy1. (2026). [Advanced usage: open a website on click](https://windows-toasts.readthedocs.io/en/latest/advanced_usage.html). Windows-Toasts documentation. Verified accessible (HTTP 200) 2026-12-05. (`launch_action` opens a URL when the toast is pressed.)
[^8]: Python Package Index. (2026). [win11toast 0.36.3 project metadata (JSON)](https://pypi.org/pypi/win11toast/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Version, licence, missing `requires_python`, dependencies, `on_click` and protocol buttons.)
[^9]: GitHub30. (2026). [win11toast repository](https://github.com/GitHub30/win11toast). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Stars and open issues.)
[^10]: Python Package Index. (2022). [winotify 1.1.0 project metadata (JSON)](https://pypi.org/pypi/winotify/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Version, date, PowerShell mechanism, `launch` actions.)
[^11]: Python Package Index. (2026). [desktop-notifier project metadata (JSON)](https://pypi.org/pypi/desktop-notifier/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Licence, Python range, Windows pywinrt dependencies.)
[^12]: Python Package Index. (2026). [desktop-notifier project page](https://pypi.org/project/desktop-notifier/). PyPI. Verified accessible (HTTP 200) 2026-12-05. (6.3.0 released 2026-11-29.)
[^13]: Schott, S. (2026). [desktop-notifier repository](https://github.com/samschott/desktop-notifier). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Callbacks need a running event loop; stars.)
[^14]: Python Package Index. (2022). [plyer 2.1.0 project metadata (JSON)](https://pypi.org/pypi/plyer/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Version, date, classifiers up to 3.11.)
[^15]: Kivy. (2022). [plyer Windows notification backend](https://github.com/kivy/plyer/blob/master/plyer/platforms/win/notification.py). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Calls `balloon_tip` on a thread; no click parameters.)
[^16]: Windos. (2025). [BurntToast repository](https://github.com/Windos/BurntToast). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Archived; "no longer maintained".)
[^17]: Microsoft. (2026). [App notification content schema](https://learn.microsoft.com/en-us/windows/apps/develop/notifications/app-notifications/app-notifications-schema). Microsoft Learn. Verified accessible (HTTP 200) 2026-12-05. (Foreground, Background and Protocol activation types.)
[^18]: Microsoft. (2021). [Registering an Application to a URI Scheme](https://learn.microsoft.com/en-us/previous-versions/windows/internet-explorer/ie-developer/platform-apis/aa767914(v=vs.85)). Microsoft Learn. Verified accessible (HTTP 200) 2026-12-05. (Registry layout and the security warning about untrusted URIs.)
[^19]: Microsoft. (2025). [Merged View of HKEY_CLASSES_ROOT](https://learn.microsoft.com/en-us/windows/win32/sysinfo/merged-view-of-hkey-classes-root). Microsoft Learn. Verified accessible (HTTP 200) 2026-12-05. (HKCR merges HKLM and HKCU `Software\Classes`.)
[^20]: Python Package Index. (2026). [winrt-runtime project metadata (JSON)](https://pypi.org/pypi/winrt-runtime/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Latest 4.2.1, MIT, Python 3.11 to 3.15, Windows only.)
[^21]: NATS. (2026). [nats-server latest release (GitHub API)](https://api.github.com/repos/nats-io/nats-server/releases/latest). GitHub. Verified accessible (HTTP 200) 2026-12-05. (v2.15.3, 2026-11-11, Windows amd64, arm64 and 386 assets.)
[^22]: NATS. (2026). [nats-server repository](https://github.com/nats-io/nats-server). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Apache 2.0 licence.)
[^23]: Python Package Index. (2026). [nats-server-bin project metadata (JSON)](https://pypi.org/pypi/nats-server-bin/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Third-party repackaging with Windows wheels.)
[^24]: Python Package Index. (2026). [nats-py project metadata (JSON)](https://pypi.org/pypi/nats-py/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (2.17.0, Apache-2.0, no OS classifier.)
[^25]: Python Package Index. (2026). [litequeue project metadata (JSON)](https://pypi.org/pypi/litequeue/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (0.14, MIT, Python 3.12 or later, task semantics.)
[^26]: Python Package Index. (2025). [persist-queue project metadata (JSON)](https://pypi.org/pypi/persist-queue/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (1.1.0, BSD, `SQLiteAckQueue`, thread safety only.)
[^27]: SQLite. (2025). [Write-Ahead Logging](https://www.sqlite.org/wal.html). sqlite.org. Verified accessible (HTTP 200) 2026-12-05. (Concurrent readers and one writer; same host only.)
[^28]: Python Package Index. (2026). [watchdog project metadata (JSON)](https://pypi.org/pypi/watchdog/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (7.1.1, Apache-2.0, `ReadDirectoryChangesW` backends.)
[^29]: Python Software Foundation. (2026). [multiprocessing: Address Formats](https://docs.python.org/3/library/multiprocessing.html#address-formats). Python documentation. Verified accessible (HTTP 200) 2026-12-05. (`AF_PIPE` named-pipe addresses.)
[^30]: ZeroMQ. (2025). [zmq_ipc: ZMQ local inter-process communication transport](https://libzmq.readthedocs.io/en/latest/zmq_ipc.html). libzmq documentation. Verified accessible (HTTP 200) 2026-12-05. (IPC only where UNIX domain sockets exist.)
[^31]: Unterwaditzer, M. (2022). [python-atomicwrites repository](https://github.com/untitaker/python-atomicwrites). GitHub. Verified accessible (HTTP 200) 2026-12-05. (Archived 2022-07-16; recommends `os.replace`.)
[^32]: Python Package Index. (2022). [atomicwrites project metadata (JSON)](https://pypi.org/pypi/atomicwrites/json). PyPI. Verified accessible (HTTP 200) 2026-12-05. (Last release 1.4.1, 2022-07-08.)

<!-- /doc:region name="body" -->

<!-- doc:region name="appendix_research_prompt" kind="immutable" -->

## Appendix: Research Prompt

**Registry ID:** none (no prompt registry on this host); run `windows-notify-2026-12-05`
**Model:** Claude Opus 5.5 (`us.anthropic.claude-opus-5-5`), one researcher, no sub-agents
**Date:** 2026-12-05

Method: ad-hoc web research with `WebFetch` (no web search on this host) against PyPI JSON metadata,
official documentation and GitHub pages, plus `git grep` over this repository at `217f4c3c`. The
brief below is the launch text with private paths and tracker ids removed.

```text
Write one research doc and one plan doc for a public open-source package. Backlog item: design and
implement a Windows-compatible notification and backend system that replaces the Mac/Linux-specific
NATS patterns. Targets: (1) plyer-based toast notifications with deep link support, (2) a
lightweight file-based or SQLite event bus as a NATS substitute on Windows, (3) session state
persistence compatible with Windows paths and filesystem semantics. Plan doc required before
implementation. This launch covers the research doc and the plan doc only; no implementation.

Read first, in full: src/ai_cli/notifications.py and tests/test_notifications.py;
docs/designs/notification-system.md, docs/designs/event-driven-platform.md,
docs/plans/windows-support-plan.md, docs/plans/circus-signal-watch-plan.md,
docs/plans/cross-session-signaling-plan.md, docs/plans/quota-watch-nats-listener-plan.md. Find how
session state is persisted today and whether it already handles Windows paths; say what is already
done so the plan does not redo it.

Research doc: an adopt-before-build comparison. Cover at least Windows toast libraries that support
click-through actions or deep links (for example windows-toasts, win11toast, winotify,
desktop-notifier, plyer, BurntToast via PowerShell), each with maintenance status, licence, Python
version support and whether a click can launch a command or URI; and event-bus options on Windows
(NATS server on Windows, a SQLite-backed queue such as litequeue or persist-queue, a plain file-drop
directory with a watcher such as watchdog, named pipes). Prefer popular, well-maintained, free
options. Cite every source with a working URL; mark any claim you could not verify.

Grounding: classify every major claim as VERIFIABLE (with a footnote to a source fetched in this
session), HEURISTIC, INFERENCE (reasoning in text, no footnote) or NO SOURCE. Never invent a
citation. Treat the named libraries and questions as a floor, not a ceiling, and report gaps and
contrary evidence in their own section.
```

<!-- /doc:region name="appendix_research_prompt" -->
