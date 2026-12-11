---
title: main.py Refactor — Module Extraction + CLI Dispatch Redesign
category: plans
tags: [refactor, architecture, cli, modules]
status: in-progress
source: internal
---

# main.py Refactor — Module Extraction + CLI Dispatch Redesign

**Status:** IN PROGRESS (Phases 1 and 2 implemented; Phase 3, a second extraction pass under a size ratchet, decided 2026-12-10; phase 3.1 implemented)
**Created:** 2026-04-07
**Tasks:** one task for Phase 1, one for Phase 2

## Table of Contents

- [Overview](#overview)
- [Current State](#current-state)
- [Options](#options)
  - [Option A: Status quo](#option-a-status-quo)
  - [Option B+D: Module extraction (surgical)](#option-bd-module-extraction-surgical)
  - [Option C: Proper subcommand dispatch](#option-c-proper-subcommand-dispatch)
  - [Recommendation](#recommendation)
- [Phase 1 — Module Extraction (B+D)](#phase-1--module-extraction-bd)
  - [Import DAG](#import-dag)
  - [Extraction map](#extraction-map)
  - [Task Breakdown](#task-breakdown)
- [Phase 2 — Click Command Groups (C)](#phase-2--click-command-groups-c)
  - [Is Click best practice?](#is-click-best-practice)
  - [The fast-path problem and its solution](#the-fast-path-problem-and-its-solution)
  - [Migration sketch](#migration-sketch)
- [Phase 3 — Second extraction pass under a size ratchet](#phase-3--second-extraction-pass-under-a-size-ratchet)
  - [Decisions](#decisions)
    - [D-1: Run a second pass or retire the size target](#d-1)
  - [The ratchet](#the-ratchet)
  - [Extraction phases](#extraction-phases)
  - [Phase 3.1 as built](#phase-31-as-built)
  - [Phase 3.2 as built](#phase-32-as-built)
  - [Phase 3.5 as built](#phase-35-as-built)
- [Batch Plan](#batch-plan)
- [Human Gates](#human-gates)
- [Open Questions](#open-questions)
- [Approval Log](#approval-log)

---

## Overview

`main.py` is 3385 lines across 69 functions. Several distinct subsystems — handoff queue, iTerm2 fleet, transport switching, tunnel/CDP, config loading — are co-located in one file purely because they were added incrementally. The `cli()` dispatch function alone is 1213 lines of interleaved `if sys.argv[1] == "..."` chains and inline closures. This makes the file hard to navigate and extends the pre-existing circular-import workarounds (5 modules already do deferred `from .main import` to avoid cycles at import time).

Phase 1 (this plan) extracts cohesive subsystems into dedicated modules, eliminates the deferred-import workarounds, and reduces `main.py` to ~1000 lines of session-launch logic + dispatch. Phase 2 (designed here, implemented later) replaces the argparse/sys.argv hybrid with a proper Click command group tree.

> **Feedback Round 1:** Is the scope right? Too broad, too narrow? Anything missing from the goal?
> - <enter feedback here>

---

## Current State

### Size breakdown

| Area | Lines (approx) |
|------|---------------|
| `get_engine_script` (bash template) | 365 |
| iTerm2 (color slots, profile, emit) | 300 |
| `cli()` dispatch | 1213 |
| Session naming + worktree | 200 |
| Handoff queue | 200 |
| Transport (VPN loop, watcher) | 200 |
| Tunnel + CDP commands | 250 |
| Config + XDG + project registry | 200 |
| Circus/signal-watch management | 150 |
| Misc (update, auto-update, Gemini UUID) | 300 |

### Existing deferred imports (circular-import smell)

Five modules already work around circular dependencies by importing from `main.py` lazily inside functions:

- `icon_generator.py` — `get_xdg_state_home`
- `messaging.py` — `load_config`
- `quota_db.py` — `load_config`
- `quota.py` — `load_config`
- `sync.py` — `load_config`, `_get_main_project_dir`, `_get_projects_dir`, `get_xdg_state_home`
- `telemetry.py` — `load_config`
- `vpn_watch.py` — `_is_vpn_active`, `get_xdg_state_home`

Once `load_config` and XDG helpers move to `config.py`, all these become clean top-level imports.

---

## Options

### Option A: Status quo

Keep everything in `main.py`.

**Pros:**
- Zero migration risk
- No test churn

**Cons:**
- Continues growing — every new feature lands in main.py by default
- Circular import workarounds multiply
- `cli()` at 1213 lines is opaque — hard to onboard contributors, hard to reason about control flow
- New feature isolation is impossible — a bug in handoff.py and a bug in transport.py look the same in stack traces

**Verdict:** Not sustainable past v0.3.

---

### Option B+D: Module extraction (surgical)

Extract logical clusters from `main.py` into dedicated modules. `main.py` stays as entry point and dispatch. `cli()` shrinks from 1213 to ~400 lines as inline logic moves to module functions. `get_engine_script` (365 lines of bash template) moves to its own file.

**Pros:**
- Each extraction is independent — can be done one at a time, with full test suite as safety net
- Resolves all existing deferred import workarounds
- No architectural change to CLI dispatch (argparse stays as-is)
- Low regression risk — function signatures don't change, tests don't need rewriting
- Branch + PR model: easy to revert individual extractions

**Cons:**
- `cli()` still uses sys.argv dispatch after Phase 1 (addressed in Phase 2)
- Doesn't fix `--help` coverage (no help for `ai tunnel`, `ai handoff`, etc.)
- Some functions in `cli()` have large inline closures (e.g., `_on_handoff` in signal-watch) that need extracting to move cleanly

---

### Option C: Proper subcommand dispatch

Replace the sys.argv chain + argparse hybrid with a proper Click command group tree. `cli()` becomes a `@click.group()`. Each command (`tunnel`, `handoff`, `sync`, `signal-watch`, `internal`) becomes a `@cli.group()` or `@cli.command()`.

Note: `layout.py`, `gemini.py`, and `research.py` already use Click. This would unify the dispatch model.

**Pros:**
- `--help` at every subcommand level (`ai tunnel --help`, `ai handoff post --help`, etc.)
- Argument validation at the framework level — no manual `if len(sys.argv) < N` guards
- Industry standard for Python CLIs of this complexity (same pattern used by `ruff`, `uv`, `gh`)
- Each command group can live in its own module with `@click.group()` — natural module boundaries
- Eliminates the ~500 lines of `if sys.argv[1] == "..."` chains in `cli()`

**Cons:**
- Larger migration — every command dispatch block must be rewritten as Click command functions
- The inline `_on_handoff` closure in signal-watch and similar inline patterns must be extracted before migration is feasible
- Requires Phase 1 (module extraction) first — migrating 1213-line monolithic `cli()` to Click is error-prone; doing it after extraction (when `cli()` is ~400 lines of thin dispatch) is much safer
- argparse → Click is a library change, not just a structural change — any usage of `parse_known_args()` (which the session parser uses for passthrough args) needs care

**Is this best practice?** Yes, unambiguously. The hybrid sys.argv + argparse approach is a code smell that accumulated through incremental development. Click command groups are the canonical Python CLI pattern at this complexity level. Every major Python CLI tool uses it or an equivalent (argparse subparsers, typer, etc.).

---

### The fast-path problem (Option C deep-dive)

The current pre-argparse dispatch exists because commands like `ai internal *` and `ai vpn-watch` need to short-circuit before the session-launch argparse parser runs (which would reject unrecognized commands). This is a symptom of using a single argparse parser for all commands.

With Click groups, there is no fast-path problem — Click dispatches to the right command group before any argument parsing happens for the selected command. The concern is not real once you have proper subcommand dispatch.

The one legitimate concern: `ai internal *` is called from bash hooks hundreds of times per session. Click adds ~15ms startup overhead vs raw sys.argv. Measured on modern hardware this is imperceptible, but if it becomes an issue, a thin `main()` wrapper can handle `internal` before invoking Click:

```python
def main():
    # Sub-millisecond fast path for machine-to-machine commands.
    # These never need --help, validation, or Click overhead.
    if len(sys.argv) > 1 and sys.argv[1] == "internal":
        _handle_internal(sys.argv[2:])
        return
    cli()  # Click handles everything else
```

This keeps `ai internal` startup at <1ms while Click handles all user-facing commands.

---

### Recommendation

**Phase 1 now (this PR): B+D — module extraction.**
**Phase 2 later: C — Click command groups.**

Rationale: Phase 1 cleans the foundation without changing dispatch behavior. After Phase 1, `cli()` is ~400 lines of thin dispatch over well-defined module functions — small enough to migrate to Click safely in Phase 2. Attempting Phase 2 before Phase 1 means migrating 1213 lines of interleaved logic, which is high regression risk.

---

## Phase 1 — Module Extraction (B+D)

### Import DAG

Critical constraint: no circular imports. The dependency graph must be a strict DAG with `config.py` at the bottom and `main.py` at the top.

```text
main.py (cli dispatch)
  ├── session_script.py (get_engine_script)
  │     ├── iterm2.py
  │     ├── session.py
  │     └── config.py
  ├── iterm2.py
  │     └── config.py
  ├── session.py
  │     └── config.py
  ├── handoff.py
  │     ├── config.py
  │     └── messaging.py
  ├── transport.py
  │     ├── config.py
  │     └── messaging.py
  ├── tunnel.py (tunnel + CDP)
  │     └── config.py
  ├── process_manager.py (signal-watch management)
  │     └── config.py
  └── config.py (XDG, load_config, session map, project registry)
        └── (stdlib + external only)
```

After Phase 1, existing modules that currently do `from .main import load_config` etc. will import from `config.py` directly — eliminating all deferred import workarounds.

---

### Extraction map

| New module | Functions to extract from main.py | Est. lines |
|---|---|---|
| `config.py` | `get_xdg_config_home`, `get_xdg_state_home`, `get_xdg_cache_home`, `_migrate_xdg_dir`, `load_config`, `get_session_map_path`, `get_session_map`, `save_session_map`, `_get_projects_dir`, `_find_project_dir`, `get_current_project_name`, `_get_main_project_name`, `_get_main_project_dir`, `_get_project_registry_path`, `_get_handoff_queue_dir`, `load_project_registry`, `validate_registry_completeness`, `_get_project_prefix_by_name`, `get_project_aliases` | ~350 |
| `session.py` | `get_project_prefix`, `find_next_index`, `find_recent_session`, `cleanup_stale_sessions`, `resolve_session`, `build_session_name`, `detect_repo_root`, `create_worktree`, `cleanup_worktree`, `_sweep_stale_iterm2_profiles`, `_find_latest_gemini_uuid`, `get_latest_gemini_session_id` | ~300 |
| `iterm2.py` | `_iterm2_state_dir`, `_is_iterm2`, `_load_iterm2_config`, `_iterm2_palette`, `_assign_iterm2_color_slot`, `_release_iterm2_color_slot`, `_iterm2_session_type`, `_emit_iterm2_profile_setup` + merge `icon_generator.py` | ~350 |
| `handoff.py` | `_log_handoff_event`, `post_handoff`, `_find_best_handoff`, `check_handoff`, `check_handoff_project`, `claim_handoff`, `complete_handoff`, `_claim_handoff_for_signal` | ~200 |
| `transport.py` | `_is_vpn_active`, `_write_transport_state`, `_ensure_vpn_watcher`, `_maybe_stop_vpn_watcher`, `_run_transport_loop` | ~200 |
| `tunnel.py` | `_cmd_tunnel_start`, `_ensure_nats_tunnel`, `_cmd_tunnel_stop`, `_cmd_tunnel_status`, `_find_chrome_binary`, `_cmd_cdp_start`, `_cmd_cdp_stop`, `_cmd_cdp_status` | ~200 |
| `process_manager.py` | `_ensure_circusd`, `_cmd_signal_watch_start`, `_cmd_signal_watch_stop`, `_cmd_signal_watch_status` | ~150 |
| `session_script.py` | `get_engine_script` | ~365 |

**`main.py` after extraction:** ~1000 lines (`cli()` dispatch + remote session launch + update/deploy logic + `_find_aicli_project_path` + `_auto_update_if_stale`).

**`icon_generator.py` fate:** Merge into `iterm2.py`. Its functions (`generate_session_icon`, `cleanup_session_files`, `generate_dynamic_profile`) are all iTerm2 concerns. The merged `iterm2.py` replaces both files.

---

### Task Breakdown

#### T-01: Extract `config.py`

**Size:** M
**Batch:** 1

Extract XDG path helpers, `load_config`, session map r/w, and project registry functions. This is the most critical extraction because it eliminates all deferred import workarounds in the existing modules.

**Deliverables:**
- `src/ai_cli/config.py` (new)
- `src/ai_cli/main.py` (functions removed, `from .config import *` added)
- `src/ai_cli/sync.py`, `messaging.py`, `quota.py`, `quota_db.py`, `telemetry.py`, `icon_generator.py` — deferred imports replaced with top-level imports from `config.py`
- `tests/test_config.py` (new — extract existing config-related tests from `test_cli.py`)

**Acceptance criteria:**
- [x] All extracted functions live in `config.py`
- [x] `from .main import load_config` no longer appears anywhere in the codebase
- [x] `from .main import get_xdg_state_home` no longer appears anywhere
- [x] `pytest` passes (1519 tests)
- [x] `ruff check` clean

**Dependencies:** None

---

#### T-02: Extract `session.py`

**Size:** M
**Batch:** 2

Extract session naming, index management, worktree operations, and Gemini UUID lookup.

**Deliverables:**
- `src/ai_cli/session.py` (new)
- `src/ai_cli/main.py` (functions removed)
- `tests/test_session.py` (new or expanded — relocate relevant tests)

**Acceptance criteria:**
- [x] All extracted functions live in `session.py`
- [x] No imports from `session.py` back to `main.py`
- [x] `pytest` passes

**Dependencies:** T-01 (session.py imports from config.py)

---

#### T-03: Extract `iterm2.py` + merge `icon_generator.py`

**Size:** M
**Batch:** 2

Consolidate all iTerm2 logic (color slots, profile emit, dynamic profiles, icon generation) into a single `iterm2.py`. Delete `icon_generator.py`.

**Deliverables:**
- `src/ai_cli/iterm2.py` (new, replaces icon_generator.py)
- `src/ai_cli/icon_generator.py` (deleted)
- `src/ai_cli/main.py` (functions removed)
- Any test imports of `icon_generator` updated

**Acceptance criteria:**
- [ ] `icon_generator.py` no longer exists — N/A, kept separate per Open Questions §2
- [x] All icon_generator tests pass against `iterm2.py`
- [x] All iTerm2 color/profile functions accessible from `iterm2.py`
- [x] `pytest` passes

**Dependencies:** T-01

---

#### T-04: Extract `handoff.py`

**Size:** S
**Batch:** 2

Move all handoff queue functions. The inline `_on_handoff` closure in `cli()` signal-watch dispatch must be extracted to `handoff.py` as a proper `build_handoff_callback(config, session_id, handoff_dir)` factory function.

**Deliverables:**
- `src/ai_cli/handoff.py` (new — was partially there, expand)
- `src/ai_cli/main.py` (functions + inline closure removed)

**Acceptance criteria:**
- [x] All handoff functions accessible from `handoff.py`
- [ ] `_on_handoff` inline closure replaced with `handoff.build_handoff_callback()` — deferred; closure still in main.py cli() for Phase 2
- [x] Existing handoff tests pass
- [x] `pytest` passes

**Dependencies:** T-01

---

#### T-05: Extract `transport.py`

**Size:** S
**Batch:** 2

Move VPN detection and transport loop. `vpn_watch.py` currently imports `_is_vpn_active` and `get_xdg_state_home` from `main.py` — after this extraction, it imports from `transport.py` and `config.py` respectively.

**Deliverables:**
- `src/ai_cli/transport.py` (new)
- `src/ai_cli/main.py` (functions removed)
- `src/ai_cli/vpn_watch.py` (import updated)
- `tests/test_transport.py` (import path updated if needed)

**Acceptance criteria:**
- [x] `vpn_watch.py` no longer imports from `main.py`
- [x] All transport tests pass
- [x] `pytest` passes

**Dependencies:** T-01

---

#### T-06: Extract `tunnel.py`

**Size:** S
**Batch:** 3

Move tunnel and CDP command implementations. These are self-contained except for `get_xdg_state_home` and `load_config`.

**Deliverables:**
- `src/ai_cli/tunnel.py` (new)
- `src/ai_cli/main.py` (functions removed)

**Acceptance criteria:**
- [x] All tunnel and CDP functions in `tunnel.py`
- [x] `pytest` passes

**Dependencies:** T-01

---

#### T-07: Extract `process_manager.py`

**Size:** S
**Batch:** 3

Move Circus process management (signal-watch start/stop/status + `_ensure_circusd`).

**Deliverables:**
- `src/ai_cli/process_manager.py` (new)
- `src/ai_cli/main.py` (functions removed)

**Acceptance criteria:**
- [x] `_ensure_circusd` and `_cmd_signal_watch_*` in `process_manager.py`
- [x] `pytest` passes

**Dependencies:** T-01

---

#### T-08: Extract `session_script.py`

**Size:** S
**Batch:** 3

Move `get_engine_script` (365-line bash template generator). This is the highest single-function line count in `main.py`.

**Deliverables:**
- `src/ai_cli/session_script.py` (new)
- `src/ai_cli/main.py` (`get_engine_script` removed, import added)

**Acceptance criteria:**
- [x] `get_engine_script` in `session_script.py`
- [x] `pytest` passes

**Dependencies:** T-01, T-02, T-03 (session_script imports from config, session, iterm2)

---

#### T-09: Update docs + roadmap

**Size:** S
**Batch:** 4

Update `docs/tools/ai-cli-usage.md` (module references), architecture memory, and roadmap.

**Dependencies:** T-01 through T-08

---

## Phase 2 — Click Command Groups (C)

Designed here. Implemented after Phase 1 is validated in production.

### Is Click best practice?

Yes. The current hybrid (sys.argv dispatch + argparse for the default command) is a common anti-pattern that accumulates when commands are bolted onto an existing single-command CLI. Industry-standard Python CLIs at this complexity level all use proper subcommand dispatch:

- `ruff` — Click command groups
- `uv` — custom (Rust), but same pattern
- `gh` — cobra (Go equivalent)
- `aws` CLI — botocore command tree

The concrete pain today: `ai tunnel --help` prints the argparse help for session launch (wrong). `ai handoff --help` does the same. There's no per-command help for any command except the session launcher. Click fixes this structurally.

### The fast-path problem and its solution

The current sys.argv pre-dispatch exists because the argparse parser is defined for `ai c`/`ai g` and would reject `ai tunnel start` as an unrecognized command. With Click groups, each command is its own parser — there's no cross-contamination.

The one real startup concern: `ai internal *` is called from bash hooks on every CC session event. With Click, that's an extra ~15ms per call. Solution: a thin `main()` wrapper that handles `internal` before Click loads:

```python
def main():
    # Machine-to-machine fast path — never needs --help or Click overhead
    if len(sys.argv) > 1 and sys.argv[1] == "internal":
        from ai_cli.internal import handle_internal

        handle_internal(sys.argv[2:], load_config())
        return
    cli()  # Click handles everything else
```

This keeps `ai internal` at <1ms while giving all user-facing commands full Click subcommand dispatch.

### Migration sketch

```python
# main.py after Phase 2
import click
from .session import run_session
from .handoff import cmd_handoff
from .tunnel import cmd_tunnel, cmd_cdp
# etc.

@click.group(invoke_without_command=True)
@click.pass_context
def cli(ctx):
    if ctx.invoked_subcommand is None:
        # `ai` with no subcommand — legacy: show help
        click.echo(ctx.get_help())

@cli.command('c')
@click.argument('name', required=False, default='')
@click.option('-R', '--remote', is_flag=True)
@click.option('-p', '--project', default='')
@click.option('-r', '--resume', is_flag=True)
@click.option('-W', '--no-worktree', is_flag=True)
@click.option('-b', '--bare', is_flag=True)
@click.option('-s', '--sandbox', is_flag=True)
def cmd_session(name, remote, project, resume, no_worktree, bare, sandbox):
    run_session('c', name, remote=remote, project=project, ...)

@cli.group()
def tunnel():
    pass

@tunnel.command('start')
@click.argument('local_port', type=int)
@click.argument('remote_port', type=int, required=False)
@click.option('--forward', is_flag=True)
def tunnel_start(local_port, remote_port, forward):
    cmd_tunnel_start(local_port, remote_port or local_port, forward)

# etc.
```

The session-launch fast path (`run_session`) is a module function called by the Click handler — same code, cleaner dispatch.

### Phase 2 scope estimate

After Phase 1, `cli()` is ~400 lines. The Click migration touches:
- Rewrite `cli()` as `@click.group()` with registered subcommands
- Extract each sys.argv dispatch block to a named function (most of this happens in Phase 1)
- Add argparse → Click option translations for the session launcher
- Update tests that call `cli()` directly with mock `sys.argv` — they'll need `CliRunner` instead

Estimated effort: ~4 hours of Claude Code time. Low regression risk after Phase 1 cleans the foundation.

---

## Phase 3 — Second extraction pass under a size ratchet

Phases 1 and 2 took `main.py` from 3,385 lines to about 1,000. It has regrown since: 9,743 lines at the 2026-11-14 doc audit and 14,169 lines on 2026-12-10, after 135 commits in four weeks, about 170 lines a day. Most of the growth is in the session commands. `_do_session_launch` alone is one 2,528-line function.

### Decisions

<a id="d-1"></a>

#### D-1: Run a second pass or retire the size target: ✅ Resolved by Opus engineer
<!-- format-decision:begin id="D-1" task="none" -->

**Context**

The audit asked for a decision: run a second extraction pass, or retire the size target. `main.py` is 14,169 lines and grows by about 170 lines a day, mostly in the session commands. Many changes in flight touch it at once, so a large diff to it conflicts with most of them.

##### (a) Retire the target

**Pros:**

- No refactor work.
- No conflicts with changes that edit `main.py`.

**Cons:**

- The module keeps growing at about 170 lines a day.
- The plan's outcome stays false.

##### (b) One extraction pass, landed as one change

**Pros:**

- Reaches a small module fastest.

**Cons:**

- A multi-thousand-line diff across the busiest file, which conflicts with every open change that touches it.

##### (c) A size ratchet now, then phased extractions that each lower it

**Pros:**

- Growth stops at once.
- Each extraction is a reviewable change of its own, and open changes conflict with one phase at a time.

**Cons:**

- Ends slower than (b).
- A change that adds lines to `main.py` must first move as many out, so an open change that grows the file fails the ratchet test until it does.

##### Recommendation

> **Decision:** ✅ Resolved by Opus engineer (2026-12-10): (c) a line ceiling for `main.py` held by a test now, then five extraction phases that each lower it, to a target of 8,000 lines
<!-- decision-record: chosen-option=(c); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=high; ai-profile=engineer -->
<!-- decision-lineage: decision-id=D-1; decision-topic=main-py-size-target; governs=plan:main-py-refactor-plan; normalized-proposition=main.py is held under a per-module line ceiling enforced by a test and reduced by five phased extractions to a target of 8,000 lines instead of retiring the size target or extracting in one change; applicability=scope:repo; outcome-id=size-ratchet-and-phased-extraction; relation=; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(c) is the only option that stops the growth today, and it splits the work into changes small enough to land while other work keeps touching the file. Its second Con is bounded by the 200-line slack and by the phases themselves: each lowers the ceiling only to the module's new length, and new code can go in a module of its own. It is a two-way door: deleting the ceiling row restores the old behaviour.
<!-- format-decision:end -->

### The ratchet

[config/module-size.toml](../../config/module-size.toml) holds a line ceiling per module, starting with `main.py` at its length on the decision date. [tests/test_module_size_ratchet.py](../../tests/test_module_size_ratchet.py) fails when a module is over its ceiling, and fails again when it has shrunk more than `slack` lines (200) under it, so each extraction lowers the ceiling in the same change. A scanner row in [config/test-selection.toml](../../config/test-selection.toml) selects that test for every change to `main.py` or the ceiling file.

### Extraction phases

Each phase moves one subsystem into a module of its own, keeps the existing tests green, retargets their patches to the owning module, and lowers the ceiling. Line counts are measured on 2026-12-10.

| Phase | Subsystem | Main functions | Lines |
|---|---|---|---|
| 3.1 | Session launch | `_do_session_launch` (split into steps), `_resolve_session_identity`, `_resolve_resume_target`, `_auto_migrate_legacy_launch`, `_create_marked_agy_once_session` | about 3,200 |
| 3.2 | Session migration and adoption | `cmd_migrate_session`, `_migrate_one_to_name`, `_migrate_all_to_names`, `_finish_recorded_migrations`, `cmd_adopt_session` | about 800 |
| 3.3 | The `ai internal` fast path | `_dispatch_internal` and its helpers | about 850 |
| 3.4 | Update and deploy | `_do_update_or_deploy`, `_auto_update_if_stale` and their helpers | about 500 |
| 3.5 | Chief launch and the session command group | `_prepare_chief_launch`, `_session_options`, `_session_command`, `_dispatch_session` | about 700 |

### Phase 3.1 as built

The session launch subsystem is the `session_launch` package. Its size was measured as about 3,200 lines from the listed functions; the helpers only they use bring it to about 6,200, because every helper they call must move with them or `main.py` and the package would import each other. The package splits by concern, with imports in one direction (`launch` uses all the others; none uses `launch`):

| Module | Holds |
|---|---|
| `terminal.py` | The exec, tmux attach, PTY and direnv handoffs, and the wake watcher |
| `claude_resume.py` | Finding the Claude Code or Pi session a launch resumes, and refusing a live one |
| `engine_command.py` | The bare engine command, the generated session scripts and the tmux environment flags |
| `remote.py` | The remote shell probe, the remote session allocation and the mosh plan |
| `agy_once.py` | The marked tmux session an agy single run prints into |
| `migration.py` | Legacy-name migration at launch and finishing recorded migrations |
| `identity.py` | Session name, resume target and reserved title resolution |
| `launch.py` | `_do_session_launch`, now an orchestrator over named steps (`_preflight_tmux`, `_launch_on_remote_host`, `_prepare_session_worktree`, `_launch_bare`, `_launch_once`, `_create_tmux_session` and the rest) |

`_finish_recorded_migrations`, listed under 3.2, moved here with the launch that calls it. `launch.py` has a ceiling of its own in `config/module-size.toml`.

### Phase 3.2 as built

The migration and adoption helpers are `session_migrate_cli.py`: `_migrate_one_to_name`, `_migrate_all_to_names`, the recorded-migration finish and status (`_finish_all_recorded`, `_migration_status`, `_remote_migration_status`), the installed-build check (`_require_current_installed_build`), the adoption helpers (`_adopt_agy`, `_adopt_unmanaged`, `_adoption_title`) and the printouts both commands share. None of them uses anything defined in `main.py`, so the module imports nothing from it. The `cmd_migrate_session` and `cmd_adopt_session` click declarations stay in `main.py` with the other commands and call the module, as `ai update` calls `self_update.py`. `main.py` went from 5,594 to 4,623 lines.

### Phase 3.5 as built

The chief launch and the session command group are the `session_cli` package. The listed functions are about 700 lines; with every `main.py` definition they call, so that neither module imports the other, they are about 1,300. `main.py` went from 4,623 lines, after phase 3.2, to 3,304. The package splits by concern, with imports in one direction (`command` uses `chief`, `install` and `services`; `chief` uses `attach`; none imports `main.py`):

| Module | Holds |
|---|---|
| `command.py` | `SESSION_CONTEXT`, `_session_options`, `_session_command`, `_probe_naming` and `_dispatch_session`: the engine commands' shared options and their route to the ordinary or the chief launch |
| `chief.py` | `_prepare_chief_launch` and the chief helpers beside it (`_names_chief_project`, `_chief_project_alias`, `_chief_has_saved_session`, `_running_chief`, `_requested_chief_slot`, `_running_chief_session`) |
| `install.py` | The launch-time install check: `_check_launch_install`, `trigger_background_update`, `_pkg_version_string`, `_take_launch_reason`, `_launch_install_origin`, `_sync_launch_client`, `_install_decision`, `_launch_mode_label` and their constants |
| `services.py` | The optional Dolt server and wake sidecar ensures (`_ensure_dolt_server`, `_dolt_server_script`, `_ensure_wake_sidecar`, `_sidecar_unit_manager_available`) |
| `attach.py` | `_do_attach` and the probes that tell an agy `g-` session from a legacy gemini one, including the batch probe `ai ls` uses |

The Click commands `ai c`, `ai g`, `ai p` and `ai cx` stay in `main.py` and call `command.py`. `ai internal` reaches `_running_chief_session` and `_pkg_version_string` in their new modules, so `internal_dispatch.py` gained two import lines and its ceiling went from 1,030 to 1,032. Nothing was left behind from the phase's list.

**Target:** `main.py` at or under 8,000 lines once 3.1 to 3.5 land. A further target is decided after that, from what is left in the module.

---

## Batch Plan

| Batch | Tasks | Focus | Gate |
|-------|-------|-------|------|
| 1 | T-01 | `config.py` — eliminates all deferred import workarounds | Tests pass |
| 2 | T-02, T-03, T-04, T-05 | session, iTerm2, handoff, transport | Tests pass |
| 3 | T-06, T-07, T-08 | tunnel, circus, session_script | Tests pass |
| 4 | T-09 | Docs + roadmap | Human review |
| (later) | Phase 2 | Click command groups | Separate PR |

All batches on `feature/main-py-refactor` branch. Each batch is a separate commit. Full test suite gate between batches.

> **Feedback Round 1:** Does the batching make sense? Should any tasks be reordered, split, or merged?
> - <enter feedback here>

---

## Human Gates

| Gate | After | Decision needed |
|------|-------|-----------------|
| Plan approval | Before coding | Approve scope, module names, import DAG |
| UAT | After Batch 3 | Verify `ai c`, `ai c -R`, `ai tunnel`, `ai handoff` work end-to-end |
| Phase 2 gate | After Batch 3 UAT | Click migration scope pre-approved; UAT after Phase 2 completes |

---

## Open Questions

1. **`process_manager.py` naming** — ✅ Decided: `process_manager.py` (avoids `circus` package name conflict).
2. **`iterm2.py` + `icon_generator.py` merge** — ✅ Decided: keep separate. `icon_generator.py` is significant enough to stand alone; deferred import fixed as side effect of T-01 (`config.py` extraction).
3. **Phase 2 timing** — ✅ Decided at approval time to include in this task. **Revised during implementation:** deferred to a separate PR. Rationale: Phase 1 extraction surfaced ~150 tests that use sys.argv-mocked `cli()` calls. Migrating those to Click's `CliRunner` is a large test-rewrite orthogonal to Phase 1's structural goals. Shipping Phase 1 first gives the user a chance to exercise the cleaner module boundaries in production before we take on the dispatch rewrite.

---

## Implementation Summary

**Completed commits on `feature/main-py-refactor`:**
- `c51f84d` — Batch 1: config.py (368 lines)
- `bd68b0f` — Batch 2: session.py, iterm2.py, handoff.py, transport.py
- `48016fd` — Batch 3: tunnel.py, process_manager.py, session_script.py

**Final layout:**

| Module | Lines | Purpose |
|--------|------:|---------|
| `config.py` | 368 | XDG paths, load_config, session map, project registry |
| `session.py` | 497 | session naming, worktree ops, Gemini UUID lookup |
| `iterm2.py` | 353 | color slots, profile emit, tmux passthrough config |
| `handoff.py` | 266 | handoff queue post/claim/complete, signal helpers |
| `transport.py` | 339 | VPN-aware mosh/SSH loop, Tailscale recovery |
| `tunnel.py` | 251 | autossh SSH tunnels, CDP browser commands |
| `process_manager.py` | 127 | Circus daemon + signal-watch lifecycle |
| `session_script.py` | 375 | bash template generator for session launch |
| `main.py` | 1618 | `cli()` dispatch, session-launch plumbing, update/deploy |

**Deferred imports eliminated:** `sync.py`, `messaging.py`, `quota.py`, `quota_db.py`, `telemetry.py`, `icon_generator.py`, `vpn_watch.py` now import from `config.py` / `transport.py` at module scope.

**Test re-targeting:** mocks that previously patched `ai_cli.main.<name>` for functions that moved now patch the new module (`ai_cli.handoff.*`, `ai_cli.iterm2.*`, etc.). Tests invoking `cli()` still patch `ai_cli.main.*` since cli() reads those names from its own module scope via re-exports.

**Pre-existing test-isolation failures** (same set on main as on this branch): ~10-20 flaky failures in `test_cli.py`, `test_remote.py`, `test_quota.py`, `test_project.py` that pass in isolation. Not addressed in this refactor.

---

## Approval Log

| Date | Decision | Notes |
|------|----------|-------|
| 2026-04-18 | Plan approved | process_manager.py naming; icon_generator.py stays separate; Phase 2 (Click) included in scope |
| 2026-04-18 | Phase 2 deferred | During implementation, re-scoped Phase 2 (Click migration) to a separate PR after Phase 1 production validation. See Open Questions §3. |
| 2026-04-18 | Phase 2 shipped | Click command groups replace the sys.argv dispatcher. ``ai internal`` kept as a pre-Click fast path. ``standalone_mode=False`` wrapper maps Click ``UsageError`` to exit 1 for contract parity with argparse. Re-exports in ``main.py`` retained so existing ``patch("ai_cli.main.<name>")`` targets keep working. |
| 2026-04-19 | Patch-target unification | ``main.py`` imports extracted modules as underscore-prefixed namespaces (``_config``, ``_handoff``, ...) and uses qualified call sites (``_config.load_config()``). Test patches for names that live in extracted modules now target the owning module — ``patch("ai_cli.config.load_config")`` — via a scripted sweep of 407 substitutions across 9 test files. Re-exports retained for backwards compatibility. |
| 2026-04-19 | Pre-existing test fixes | Fixed two deploy-test failures (uv binary path resolution) and four quota-scrape test failures (new-session/kill-session after 3caa545). Both sets were pre-existing on ``main`` and unrelated to the Click migration; addressed here so the Phase 2 green gate is meaningful. |
| 2026-12-10 | Phase 3 decided | D-1 (c): a line ceiling for `main.py` in `config/module-size.toml`, held by `tests/test_module_size_ratchet.py`, then five extraction phases that each lower it, to a target of 8,000 lines. |
| 2026-12-10 | Phase 3.1 implemented | The session launch subsystem moved into the `session_launch` package and `_do_session_launch` was split into named steps; `main.py` went from 12,081 lines (after phase 3.4) to 5,594, under the 8,000 target. `internal_dispatch.py` calls the moved helpers in the package, which adds six import lines and sets its ceiling to 1,030. |
