"""Session lifecycle and publication commands."""

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click
import portalocker
import psutil
from portalocker.exceptions import LockException

from . import (
    canonical_worktrees,
    config,
    firstmate,
    host_fence,
    name_registry,
    output,
    session_boot_unit,
    session_list_filter,
    session_list_view,
    session_naming,
    session_prune,
    session_publish_timer,
    session_reconcile,
    session_restart_policy,
    session_state_publish,
    tmux_binary,
)
from . import session_registry as registry
from . import session_run_state as state
from .cli_help import HelpGroup
from .live_sessions import live_codex_sessions
from .output import Untagged
from .process_probe import StartTimeMatch, normalize_proc_start, probe_for
from .session_enrol import enrol, heal_live_sessions


@click.group(
    "sessions",
    cls=HelpGroup,
    invoke_without_command=True,
    help="List sessions and manage their run state, relaunch and publication. Bare `ai sessions` runs "
    "`ai sessions list` with the [sessions_list] defaults and the machine profile's visibility limits",
)
@click.pass_context
def sessions(ctx):
    if ctx.invoked_subcommand is None:
        ctx.invoke(list_sessions)


sessions.add_command(enrol)


@sessions.group("_host-fence", hidden=True, help="Manage this boot's automatic launch fence.")
def host_fence_command():
    pass


@host_fence_command.command("take", help="Hold automatic launches for this boot.")
@click.option("-r", "--request-id", required=True, help="Request claiming the launch fence")
def take_host_fence(request_id):
    try:
        host_fence.take(request_id)
    except (ValueError, OSError, registry.RegistryError, LockException) as exc:
        raise click.ClickException(str(exc)) from exc


@host_fence_command.command("release", help="Release an owned launch fence.")
@click.option("-r", "--request-id", required=True, help="Request that owns the launch fence")
def release_host_fence(request_id):
    try:
        host_fence.release(request_id)
    except (ValueError, OSError, registry.RegistryError, LockException) as exc:
        raise click.ClickException(str(exc)) from exc


@host_fence_command.command("status", help="Show the launch fence and pending pre-fence reservations.")
@click.option("-j", "--json", "as_json", is_flag=True, help="Print the fence and reservations as JSON")
def host_fence_status(as_json):
    try:
        result = host_fence.status()
    except (ValueError, OSError, registry.RegistryError, psutil.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        output.raw(Untagged.JSON, json.dumps(result))
    elif result["state"] == "none":
        output.raw(Untagged.INTERNAL_REPLY, "none")
    else:
        label = "held, stale boot" if result["state"] == "stale-boot" else "held"
        output.raw(
            Untagged.INTERNAL_REPLY,
            f"{label} by {result['holder']} (request {result['request_id']}, boot {result['boot_id']})",
        )
        for row in result["reservations"]:
            output.raw(Untagged.INTERNAL_REPLY, f"pending launch: {row['name']} (pid {row['pid']})")


@sessions.command(
    "mark",
    help="Record a session's run state in the registry: running, or exited with a cause (-c) and "
    "optional JSON evidence (-e)",
)
@click.argument("name")
@click.argument("status", type=click.Choice(["running", "exited"]))
@click.option(
    "-c", "--cause", type=click.Choice(registry.EXIT_CAUSES), help="Why the session exited; required with exited"
)
@click.option("-e", "--evidence", default="{}", help="Exit evidence as a JSON object")
@click.option("--generation", hidden=True, help="Internal: the supervisor generation this state change belongs to")
@click.option("--sequence", type=int, hidden=True, help="Internal: the state change's order within its generation")
def mark(name, status, cause, evidence, generation, sequence):
    if status == "exited" and cause is None:
        raise click.UsageError("exited requires -c/--cause")
    try:
        parsed = json.loads(evidence)
    except json.JSONDecodeError as exc:
        raise click.UsageError("-e/--evidence must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise click.UsageError("-e/--evidence must be a JSON object")
    if status == "exited" and generation:
        row = state._find(registry.load_registry(), name)
        if (
            row.get("generation") == generation
            and state.run_state(row) == "exited"
            and state.exit_teardown(row).get("generation") == generation
        ):
            # The exit worker already committed the final state. Preserve its
            # cleanup targets and errors while the supervisor acknowledges it.
            return
    if not state.mark(
        name, status, cause=cause or "unknown", evidence=parsed, generation=generation, sequence=sequence
    ):
        raise click.ClickException("session state persistence refused; retry before returning to the shell")


@sessions.command("_exit-receipt", hidden=True)
@click.argument("name")
@click.argument("generation", required=False)
@click.argument("timeout", type=click.FloatRange(min=0), default=5.0)
def exit_receipt(name, generation, timeout):
    from .session_exit import owning_receipt

    try:
        output.raw(Untagged.JSON, json.dumps(owning_receipt(name, generation, timeout)))
    except (ValueError, OSError, registry.RegistryError) as exc:
        raise click.ClickException(str(exc)) from exc


@sessions.command("_begin", hidden=True)
@click.argument("name")
@click.option("--launch-metadata", hidden=True, help="Generated launcher metadata for registration recovery")
@click.option("--supervisor-pid", type=int, hidden=True, help="Internal: the PID of the session's supervisor process")
@click.option(
    "--full-exit-protocol", is_flag=True, hidden=True, help="Internal: the supervisor speaks the full-exit protocol"
)
def begin(name, launch_metadata, supervisor_pid, full_exit_protocol):
    # Acquisition precedes the generated shell's terminal reset. A previous
    # agent may have left extended keys enabled, encoding Ctrl+C as text. Use
    # the controlling terminal: stdout is a captured generation-token reply.
    previous_int = None
    if os.name == "posix" and re.fullmatch(r"(?:cx|c|g|p)-[A-Za-z0-9_-]+", name):
        import termios

        from .transport import _TERMINAL_RESTORE

        def interrupted(_signum, _frame):
            # Old supervisors already check this file before considering a
            # respawn; they otherwise retry a child's ordinary SIGINT status.
            marker = int_exit_marker(name)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            raise KeyboardInterrupt

        previous_int = signal.signal(signal.SIGINT, interrupted)
        try:
            with ExitStack() as stack:
                terminal_fd = 2
                if not os.isatty(terminal_fd):
                    terminal = stack.enter_context(Path("/dev/tty").open("r+b", buffering=0))
                    terminal_fd = terminal.fileno()
                os.write(terminal_fd, _TERMINAL_RESTORE.encode())
                attrs = termios.tcgetattr(terminal_fd)
                attrs[3] |= termios.ISIG | termios.ICANON | termios.ECHO
                attrs[6][termios.VINTR] = b"\x03"
                termios.tcsetattr(terminal_fd, termios.TCSANOW, attrs)
        except (OSError, termios.error):
            pass
    try:
        recipe = None
        if launch_metadata is not None:
            meta = json.loads(launch_metadata)
            engine = meta["engine"]
            host = state.config.load_config().get("machine", {}).get("host_id") or registry.load_registry()["machine"]
            cwd = meta.get("worktree_dir") or str(Path.cwd())
            if meta["session"] != name or name not in (f"{engine}-{meta['ai_name']}", f"{engine}-r-{meta['ai_name']}"):
                raise ValueError("launch metadata does not match the session identity")
            prefix = meta["project_prefix"]
            if not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", prefix):
                raise ValueError("invalid launch project prefix")
            options = {key: meta.get(key, False) for key in ("sandbox", "is_remote", "notify")}
            if any(not isinstance(value, bool) for value in options.values()):
                raise ValueError("invalid launch options")
            if name.casefold().startswith(f"{engine}-r-"):
                options["is_remote"] = True
            argv = ["ai", engine, name, "--project-prefix", prefix]
            project = meta.get("project_name", "")
            if project:
                argv += ["-p", project]
            for key in ("sandbox", "is_remote", "notify"):
                if options[key]:
                    argv.append("--" + key.replace("_", "-"))
            recipe = {
                "engine": engine,
                "session_name": name,
                "owning_host": host,
                "cwd": cwd,
                "project": project,
                "argv": argv,
                "options": options,
                "extra_args": [],
            }
            if not state.valid_boot_recipe({"name": name, "owning_host": host, "boot_recipe": recipe}):
                raise ValueError("invalid launch recovery recipe")
        heal_live_sessions()
        import psutil

        supervisor = None
        if supervisor_pid is not None:
            parent = psutil.Process(supervisor_pid)
            supervisor = {"pid": parent.pid, "started_at": parent.create_time()}
            if full_exit_protocol:
                supervisor["full_exit_protocol"] = state.FULL_EXIT_PROTOCOL
        output.raw(
            Untagged.INTERNAL_REPLY,
            state.begin(
                name,
                recovery_recipe=recipe,
                supervisor=supervisor,
                authorization=os.environ.get(state.FULL_EXIT_START_ENV, ""),
            ),
        )
    except Exception as exc:
        raise click.ClickException(f"cannot acquire a durable supervisor generation: {exc}") from exc
    finally:
        if previous_int is not None:
            signal.signal(signal.SIGINT, previous_int)


_BIND_TMUX_ATTEMPTS = 4
# Per attempt. Starting the tmux client is itself an exec, which on a loaded host took over
# the 2 s that teardown allows, on every attempt, so the launch ended before its child ran.
_BIND_TMUX_TIMEOUT_SECONDS = 10


@sessions.command("_bind-exit-tmux", hidden=True)
@click.argument("name")
@click.argument("generation")
@click.argument("session_id")
@click.argument("token")
def bind_exit_tmux(name, generation, session_id, token):
    from .session_exit import TmuxIdentity, _tmux_server, full_exit_socket

    if not re.fullmatch(r"\$[0-9]+", session_id) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise click.ClickException("invalid tmux identity")
    # This runs before the supervisor starts its child, and a failure ends the launch, so a tmux
    # server that is merely slow to answer on a loaded host must not be mistaken for a missing one.
    server = None
    for attempt in range(_BIND_TMUX_ATTEMPTS):
        try:
            server = _tmux_server(TmuxIdentity(session_id, token), timeout=_BIND_TMUX_TIMEOUT_SECONDS)
            break
        except ValueError as exc:
            if attempt == _BIND_TMUX_ATTEMPTS - 1:
                raise click.ClickException(str(exc)) from exc
            time.sleep(0.5)
    if server is None:
        raise click.ClickException("tmux ownership is absent")

    def bind(doc):
        row = state._find(doc, name)
        supervisor = row.get("supervisor_identity") or {}
        if row.get("generation") != generation or supervisor.get("generation") != generation:
            raise ValueError("stale supervisor generation")
        supervisor["tmux"] = {"session_id": session_id, "generation": token}
        if supervisor.get("full_exit_protocol") == state.FULL_EXIT_PROTOCOL:
            supervisor["full_exit_tmux"] = full_exit_socket(session_id, server)
        return True

    try:
        registry._mutate(bind, timeout=2)
    except (ValueError, OSError, psutil.Error, registry.RegistryError) as exc:
        raise click.ClickException(str(exc)) from exc


@sessions.command("_supervisor-full-exit", hidden=True)
@click.argument("name")
@click.argument("generation")
@click.argument("supervisor_pid", type=int, required=False)
@click.option("-e", "--explicit-start", is_flag=True, help="Honor explicit authorization for the initial spawn")
def supervisor_full_exit(name, generation, supervisor_pid, explicit_start):
    from . import session_exit

    try:
        doc = registry.load_registry()
        row = next((r for r in doc["sessions"] if r.get("kind") == "local" and r.get("name") == name), None)
        authorization = "explicit" if explicit_start else ""
        if row is None or supervisor_pid is None:
            if row is not None and row.get("generation") != generation:
                raise ValueError("stale supervisor generation")
            held = bool(state.full_exit(row or {}) or host_fence.refusal(doc, authorization))
        else:
            held = session_exit.supervisor_full_exit(name, generation, supervisor_pid, authorization=authorization)
        output.raw(Untagged.INTERNAL_REPLY, "hold" if held else "continue")
    except (ValueError, OSError, psutil.Error, registry.RegistryError, session_exit.LockException) as exc:
        raise click.ClickException(str(exc)) from exc


@sessions.command("_sequence", hidden=True)
def sequence():
    output.raw(Untagged.INTERNAL_REPLY, str(time.monotonic_ns()))


@sessions.command(
    "publish",
    help="Publish a session snapshot to the configured repo. A missing snapshot or a changed "
    "publication host ID publishes immediately. Other updates wait for the debounce window.",
)
@click.option("-n", "--now", is_flag=True, help="Ignore the debounce window")
@click.option("-t", "--tick", is_flag=True, help="Run one publication timer tick")
def publish(now, tick):
    result = session_state_publish.publish(now=now, tick=tick)
    output.emit(output.Tag.SESSIONS, "sync", result.reason)


@sessions.command(
    "census",
    help="Print the live interactive Codex sessions this launcher manages as a JSON array of "
    "{thread_id, registry_record_id} rows. An empty array is a successful census with no live session and "
    "null means a required source could not be read. All three exit 0, so a caller reads the result from "
    "stdout. Read-only",
)
@click.option(
    "-j",
    "--json",
    "as_json",
    is_flag=True,
    expose_value=False,
    help="Accepted for symmetry with `ai sessions list`; the output is always JSON",
)
def census():
    output.raw(Untagged.JSON, json.dumps(live_codex_sessions()))


def _local_host(doc: dict, cfg: dict | None = None) -> str:
    if cfg is None:
        cfg = config.load_config(read_only=True)
    return cfg.get("machine", {}).get("host_id") or doc["machine"]


def _group_hosts(cfg: dict, group_host: str, local: str, published_local: str) -> tuple[dict[str, bool], list[str]]:
    """Resolve remote group members to publication IDs and flag legacy aliases with no ID mapping."""
    members = cfg.get("machine", {}).get("session_group_members")
    if members is None:
        if not group_host:
            with contextlib.suppress(config.RemoteMachineError):
                group_host = config.resolve_remote_machine_alias(cfg) or config.get_remote_machine(cfg).get(
                    "host_id", ""
                )
        if not group_host:
            return {}, [
                "No other machine host group members are configured. "
                "Set [machine] session_group_members on each group host."
            ]
        members = [group_host]
    if not isinstance(members, list):
        return {}, ["Set [machine] session_group_members to a list of publication host IDs."]

    remote = cfg.get("remote", {})
    machines = remote.get("machines", {}) if isinstance(remote, dict) else {}
    fleet = config._fleet_registry_for(cfg)
    hosts = {}
    notes = []
    for index, member in enumerate(members, start=1):
        if member in (local, published_local):
            continue
        alias = isinstance(member, str) and isinstance(machines, dict) and member in machines
        try:
            machine = config.get_remote_machine(cfg, member) if alias else {}
        except config.RemoteMachineError:
            machine = {"host_id": None}
        host = machine.get("host_id", member)
        if not isinstance(host, str) or not session_state_publish.HOST_ID.fullmatch(host):
            name = member if isinstance(member, str) and session_state_publish.HOST_ID.fullmatch(member) else index
            notes.append(
                f"Group member {name}: its publication host ID could not be resolved. "
                "Set the host ID in [machine] session_group_members or [remote.machines.<alias>] host_id."
            )
        else:
            host = (fleet.canonical(host) or host) if fleet else host
            if host not in (local, published_local):
                hosts[host] = hosts.get(host, True) and alias and "host_id" not in machine
    return hosts, notes


def _earlier_boot_gone(record: dict, boot: str | None) -> bool:
    """Whether a running record is from an earlier boot of this host and is proved gone.

    Only the reader's view changes: the record keeps its running state for the boot relaunch.
    """
    if state.run_state(record) != "running" or not boot or record.get("boot_id") in (None, "", boot):
        return False
    return session_reconcile.liveness_blocker(record) is None


def _snapshot_rows(host: str, doc: dict) -> list[session_list_view.Row]:
    rows = []
    for name, fields in doc["sessions"].items():
        if not isinstance(fields, dict) or fields.get("probe"):
            continue
        rows.append(
            session_list_view.Row(
                host=host,
                name=str(name),
                status=str(fields.get("run_state") or "unknown"),
                cause=str(fields.get("cause") or ""),
                changed=str(fields.get("changed_at") or ""),
                relaunch=str(fields.get("relaunch") or "auto"),
                client_id=session_prune.client_for(str(name), fields),
            )
        )
    return rows


_SNAPSHOT_STALE_AFTER = timedelta(days=7)


def _snapshot_note(host: str, published_at: object, now: datetime) -> str:
    try:
        stamp = datetime.fromisoformat(str(published_at))
        if stamp.tzinfo is None:
            raise ValueError
    except ValueError:
        return f"{host}: published snapshot from an unknown time (age unavailable)"
    age = max(now - stamp, timedelta())
    if age.days:
        elapsed = f"{age.days} day{'s' if age.days != 1 else ''}"
    else:
        hours = age.seconds // 3600
        elapsed = f"{hours} hour{'s' if hours != 1 else ''}"
    stale = "; stale" if age > _SNAPSHOT_STALE_AFTER else ""
    return f"{host}: published snapshot from {published_at} ({elapsed} old{stale})"


def _session_sources(*, refresh: bool):
    worktrees, catalog, snapshot, notes = [], None, None, []
    try:
        worktrees = canonical_worktrees.session_entries()
    except canonical_worktrees.CanonicalWorktreeRegistryError:
        notes.append("canonical worktree registry could not be read")
    try:
        catalog = name_registry.discover().registry
        if catalog is not None:
            try:
                snapshot = session_prune.catalog_snapshot(catalog, refresh=refresh)
            except name_registry.RegistryUnreachableError:
                snapshot = session_prune.catalog_snapshot(catalog, refresh=False)
                notes.append("canonical session names could not be refreshed")
    except (name_registry.RegistryError, OSError, ValueError):
        notes.append("canonical session names could not be read")
    return worktrees, catalog, snapshot, notes


def _worktree_repo(entry: dict) -> str:
    raw = entry.get("path")
    if not isinstance(raw, str) or not raw:
        return ""
    path = Path(raw)
    if path.parent.name == ".worktrees" and path.parent.parent.name:
        return path.parent.parent.name
    return ""


def _catalog_metadata(here, snapshot) -> tuple[dict[tuple[str, str], dict], dict[str, dict]]:
    by_host_title: dict[tuple[str, str], dict] = {}
    by_title: dict[str, dict] = {}
    for entry in snapshot.rows.values() if snapshot is not None else ():
        if entry.get("source") in name_registry.RETIREMENT_SOURCES:
            continue
        title = entry.get("title")
        if not isinstance(title, str) or not title:
            continue
        key_title = title.casefold()
        host = entry.get("machine")
        if isinstance(host, str) and host:
            norm_host = here.host if here.matches(host) else host
            by_host_title.setdefault((norm_host, key_title), entry)
        by_title.setdefault(key_title, entry)
    return by_host_title, by_title


def _entry_repo(entry: dict | None) -> str:
    if not isinstance(entry, dict):
        return ""
    for key in ("repo_alias", "repo"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _format_utc_stamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        return value
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry_changed(entry: dict | None) -> str:
    if not isinstance(entry, dict):
        return ""
    for key in ("activated_at", "reserved_at", "last_validated_at", "first_registered_at"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return _format_utc_stamp(value.strip())
    return ""


def _enrich_row(
    row: session_list_view.Row,
    here,
    by_host_title: dict[tuple[str, str], dict],
    by_title: dict[str, dict],
    worktrees_by_title: dict[str, dict],
) -> session_list_view.Row:
    title = state.canonical_name(row.name).casefold()
    cat = by_host_title.get((row.host, title)) or by_title.get(title)
    wt = worktrees_by_title.get(title) if here.matches(row.host) else None
    client_id = row.client_id
    if not client_id:
        client_id = (session_prune.client_for(row.name, cat) if cat else "") or (
            session_prune.client_for(row.name, wt) if wt else ""
        )
    repo = _entry_repo(cat) or row.repo or (_worktree_repo(wt) if wt else "")
    changed = row.changed or _entry_changed(wt) or _entry_changed(cat)
    if client_id == row.client_id and repo == row.repo and changed == row.changed:
        return row
    return session_list_view.Row(
        host=row.host,
        name=row.name,
        status=row.status,
        cause=row.cause,
        changed=changed,
        relaunch=row.relaunch,
        client_id=client_id,
        repo=repo,
    )


def _row_priority(row: session_list_view.Row) -> tuple[int, int, int]:
    canonical = state.canonical_name(row.name)
    return (
        session_list_view._status_rank(row.status),
        0 if row.relaunch else 1,
        0 if row.name != canonical else 1,
    )


def _merge_rows(primary: session_list_view.Row, secondary: session_list_view.Row) -> session_list_view.Row:
    return session_list_view.Row(
        host=primary.host,
        name=primary.name,
        status=primary.status,
        cause=primary.cause or (secondary.cause if primary.status == secondary.status else ""),
        changed=primary.changed or secondary.changed,
        relaunch=primary.relaunch or secondary.relaunch,
        client_id=primary.client_id or secondary.client_id,
        repo=primary.repo or secondary.repo,
    )


def _dedupe_rows(rows: list[session_list_view.Row]) -> list[session_list_view.Row]:
    by_key: dict[tuple[str, str, str], session_list_view.Row] = {}
    for row in rows:
        key = (row.host, row.client, state.canonical_name(row.name).casefold())
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = row
        elif _row_priority(row) < _row_priority(existing):
            by_key[key] = _merge_rows(row, existing)
        else:
            by_key[key] = _merge_rows(existing, row)
    by_host_title: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for key in by_key:
        by_host_title.setdefault((key[0], key[2]), []).append(key)
    for (host, title), keys in by_host_title.items():
        if len(keys) < 2:
            continue
        blank_key = (host, "", title)
        if blank_key in by_key and by_key[blank_key].name.casefold() == title:
            targets = [k for k in keys if k != blank_key]
            best = min(targets, key=lambda k: _row_priority(by_key[k]))
            by_key[best] = _merge_rows(by_key[best], by_key.pop(blank_key))
    return list(by_key.values())


def _canonical_rows(here, wanted, worktrees, snapshot) -> list[session_list_view.Row]:
    rows = [
        session_list_view.Row(
            here.host,
            name,
            "stopped",
            "",
            _entry_changed(entry),
            "",
            session_prune.client_for(name, entry),
            _worktree_repo(entry),
        )
        for entry in worktrees
        if isinstance(name := entry.get("session_name"), str) and name
    ]
    for entry in snapshot.rows.values() if snapshot is not None else ():
        host, name = entry.get("machine"), session_prune.identity_name(entry)
        if not isinstance(host, str) or not host or not name or entry.get("source") in name_registry.RETIREMENT_SOURCES:
            continue
        local = here.matches(host)
        if not local and wanted is not None and host not in wanted:
            continue
        rows.append(
            session_list_view.Row(
                here.host if local else host,
                name,
                "stopped",
                "" if local else "catalog only",
                _entry_changed(entry),
                "",
                session_prune.client_for(name, entry),
                _entry_repo(entry),
            )
        )
    return rows


@sessions.command(
    "prune",
    help="Check this host's registered sessions against tmux, checkouts, transcripts, heartbeats and name holds. "
    "Preview by default. Apply archives inactive probe/test and gone rows before removing them from the list.",
)
@click.option("-d", "--dry-run", is_flag=True, help="Show the evidence without writing anything (default)")
@click.option("-a", "--apply", "apply_changes", is_flag=True, help="Archive and remove eligible local registry rows")
@config.inspection_only()
def prune_sessions(dry_run, apply_changes):
    from .session_retire import RetireError

    if dry_run and apply_changes:
        raise click.UsageError("--dry-run and --apply are mutually exclusive")
    cfg = config.load_config(read_only=True)
    doc = registry.load_registry()
    here = session_naming.machine_identity(_local_host(doc, cfg))
    worktrees, catalog, snapshot, notes = _session_sources(refresh=apply_changes)
    for note in notes:
        output.warning(output.Tag.SESSIONS, "prune", note)
    if not apply_changes and catalog is not None and snapshot is not None and not snapshot.fetched:
        output.emit(output.Tag.SESSIONS, "prune", "Preview uses the last locally available name catalog")
    inventory = session_prune.Inventory(here, cfg, doc["sessions"], worktrees, snapshot)
    rows = []
    candidates = []
    for name, source in sorted(inventory.sources.items()):
        evidence = inventory.evidence(name)
        rows.append(
            [
                name,
                evidence.client or "unknown",
                evidence.classification,
                evidence.tmux,
                evidence.checkout,
                evidence.transcript,
                evidence.heartbeat,
                evidence.identity,
            ]
        )
        if evidence.classification in {"PROBE/TEST", "GONE"}:
            candidates.append((name, source))
    if rows:
        output.table(
            ["SESSION", "CLIENT", "CLASS", "TMUX", "CHECKOUT", "TRANSCRIPT", "HEARTBEAT", "IDENTITY"], [rows], repeat=0
        )
    else:
        output.emit(output.Tag.SESSIONS, "prune", "no local sessions recorded")
    if not apply_changes:
        output.emit(
            output.Tag.SESSIONS, "prune", "Preview only. --apply rechecks and archives PROBE/TEST and GONE rows"
        )
        return
    if notes or catalog is None:
        raise click.ClickException("a registry is unavailable; no rows were removed")
    failures = 0
    for name, source in candidates:
        try:
            session_prune.apply(name, source, cfg, catalog, here)
        except (
            RetireError,
            OSError,
            ValueError,
            registry.RegistryError,
            name_registry.RegistryError,
            canonical_worktrees.CanonicalWorktreeRegistryError,
            LockException,
        ) as exc:
            reason = str(exc) if isinstance(exc, RetireError) else "a registry or filesystem operation failed"
            output.warning(output.Tag.SESSIONS, "prune", f"{name}: {reason}")
            failures += 1
        else:
            output.emit(output.Tag.SESSIONS, "prune", f"Archived {name}")
    if failures:
        raise click.ClickException(f"{failures} candidate(s) could not be pruned")


@sessions.command(
    "list",
    help="List sessions as a table grouped by host, active sessions first: every session in scope, active "
    "and inactive, unless a filter narrows it. Personal profiles include their "
    "machine host group by default. Work, client and unclassified profiles show this host only. "
    "-t/--status, -c/--client, -H/--host and -n/--name keep matching rows; each repeats or takes "
    "comma-separated values, which are ORed, and different filters are ANDed. -F/--sql-filter takes an "
    "SQL WHERE body over host, client, name, status, cause, changed and relaunch, for example "
    "\"client IN ('codex', 'agy') AND status = 'active'\", and replaces the [sessions_list] filter. "
    "-a/--all drops the [sessions_list] filter. Peer snapshots older than seven days "
    "are marked stale. -S/--scope requests host, group or fleet within the machine "
    "profile's limit. -C/--columns sets the exact columns and their order; -C, -g/--group-by and "
    "-s/--sort-by override the [sessions_list] defaults in config.toml. A table wider than the terminal "
    "splits into column blocks, each holding SESSION. A running record from an earlier boot of this host that tmux and the process "
    "table prove gone shows as stale with cause host_reboot. -j/--json prints this host's records, each with "
    "earlier_boot_gone. Rows proved gone are marked in the table",
)
@click.option("-j", "--json", "as_json", is_flag=True, help="Print this host's registry records as JSON")
@click.option(
    "-a",
    "--all",
    "show_all",
    is_flag=True,
    default=None,
    help="List every session in scope, dropping the [sessions_list] filter",
)
@click.option(
    "-t",
    "--status",
    "statuses",
    multiple=True,
    metavar="STATUSES",
    help=f"Keep these statuses: {', '.join((*session_list_view.STATUSES, *session_list_filter.STATUS_GROUPS))}",
)
@click.option(
    "-c",
    "--client",
    "clients",
    multiple=True,
    metavar="CLIENTS",
    help="Keep these clients: claude-code (cc), codex (cx), antigravity (agy) or pi",
)
@click.option("-H", "--host", "hosts", multiple=True, metavar="GLOBS", help="Keep hosts matching these IDs or globs")
@click.option(
    "-r", "--repo", "repos", multiple=True, metavar="GLOBS", help="Keep repos matching these aliases or globs"
)
@click.option(
    "-n", "--name", "names", multiple=True, metavar="GLOBS", help="Keep session names matching these names or globs"
)
@click.option("-F", "--sql-filter", metavar="EXPR", help="Keep rows matching an SQL WHERE body; empty for none")
@click.option(
    "-S",
    "--scope",
    type=click.Choice(session_list_view.SCOPES),
    help="Request this host, its machine host group, or the fleet within the profile's limit",
)
@click.option(
    "-C",
    "--columns",
    metavar="KEYS",
    help=f"Comma-separated columns in display order: {', '.join(session_list_view.FIELDS)}",
)
@click.option(
    "-g",
    "--group-by",
    metavar="KEYS",
    help=f"Comma-separated grouping keys, outer to inner: {', '.join(session_list_view.GROUP_KEYS)}",
)
@click.option(
    "-s",
    "--sort-by",
    metavar="KEYS",
    help=f"Comma-separated sort keys, first key first, each KEY or KEY:asc or KEY:desc: "
    f"{', '.join(session_list_view.SORT_KEYS)}",
)
def list_sessions(
    as_json=False,
    show_all=None,
    statuses=(),
    clients=(),
    hosts=(),
    repos=(),
    names=(),
    sql_filter=None,
    scope=None,
    columns=None,
    group_by=None,
    sort_by=None,
):
    if as_json and scope in ("group", "fleet"):
        raise click.UsageError("-j/--json prints this host's registry only; drop -S/--scope or -j")
    if as_json and (statuses or clients or hosts or repos or names or sql_filter is not None or columns is not None):
        raise click.UsageError(
            "-j/--json prints this host's registry records unfiltered; drop -t, -c, -H, -r, -n, -F and -C, or -j"
        )
    try:
        cfg = config.load_config(read_only=True)
        view = session_list_view.settings(cfg)
        narrowed = ""
        if not as_json:
            configured = scope is not None or "scope" in cfg.get("sessions_list", {})
            scope, narrowed = session_list_view.effective_scope(cfg.get("machine", {}), scope or view["scope"])
            narrowed = narrowed if configured else ""
        if group_by is not None:
            view["group_by"] = session_list_view.parse_group_by(group_by, "-g/--group-by")
        if sort_by is not None:
            view["sort_by"] = session_list_view.parse_sort(sort_by, "-s/--sort-by")
        if columns is not None:
            view["columns"] = session_list_view.parse_columns(columns, "-C/--columns")
        configured_filter = sql_filter is None and not show_all and bool(view["filter"].strip())
        keep = session_list_filter.build(
            {
                "status": ("-t/--status", statuses),
                "client": ("-c/--client", clients),
                "host": ("-H/--host", hosts),
                "repo": ("-r/--repo", repos),
                "name": ("-n/--name", names),
            },
            view["filter"] if configured_filter else sql_filter or "",
            f"[sessions_list] filter in {config.config_file_text()}" if configured_filter else "-F/--sql-filter",
        )
    except (session_list_view.ViewError, session_list_filter.FilterError) as exc:
        raise click.UsageError(str(exc)) from exc
    session_reconcile.reconcile()
    session_reconcile.age_out()
    doc = registry.load_registry()
    boot = registry.current_boot_id()
    runtime_records = [record for record in doc["sessions"] if not record.get("probe")]
    records = [
        {
            "name": r["name"],
            "run_state": state.run_state(r),
            "cause": state.cause(r) if state.run_state(r) == "exited" else "",
            "changed_at": r.get("changed_at", ""),
            "relaunch": r.get("relaunch", "auto"),
            "earlier_boot_gone": _earlier_boot_gone(r, boot),
        }
        for r in runtime_records
    ]
    if as_json:
        output.raw(Untagged.JSON, json.dumps(records))
        return
    local = _local_host(doc, cfg)
    here = session_naming.machine_identity(local)
    worktrees, _, snapshot, source_notes = _session_sources(refresh=True)
    inventory = session_prune.Inventory(here, cfg, runtime_records, worktrees, snapshot, quick=True)
    gone = {
        name
        for name, source in inventory.sources.items()
        if not any(state.run_state(row) in session_list_view.ACTIVE for row in source.records)
        and inventory.evidence(name).classification == "GONE"
    }
    rows = []
    connections = []
    for record, r in zip(runtime_records, records, strict=True):
        local_gone = (
            r["name"] in gone and record.get("kind") == "local" and here.matches(record.get("owning_host") or local)
        )
        row = session_list_view.Row(
            host=local,
            name=r["name"],
            status=session_list_view.STALE if local_gone or r["earlier_boot_gone"] else r["run_state"],
            cause=(
                "no local session evidence"
                if local_gone
                else session_list_view.STALE_CAUSE
                if r["earlier_boot_gone"]
                else r["cause"]
            ),
            changed=r["changed_at"],
            relaunch=r["relaunch"],
            client_id=session_prune.client_for(r["name"], record),
        )
        (connections if record.get("kind") == "remote" else rows).append(row)
    notes = [narrowed] if narrowed else []
    for note in source_notes:
        output.warning(output.Tag.SESSIONS, "list", note)
    wanted: dict[str, bool] | None = {}
    if scope != "host":
        published_local = cfg.get("session_relaunch", {}).get("publish", {}).get("host") or local
        # None means fleet scope. An empty group needs no snapshot fetch.
        wanted, group_notes = (
            _group_hosts(cfg, view["group_host"], local, published_local) if scope == "group" else (None, [])
        )
        notes += group_notes
        if wanted is None or wanted:
            snapshots = session_state_publish.read_snapshots()
            if snapshots.problem:
                notes.append(snapshots.problem)
            hosts = snapshots.hosts if wanted is None else wanted
            now = datetime.now(UTC)
            for host in sorted(hosts):
                if here.matches(host) or host == published_local:
                    continue
                published = snapshots.hosts.get(host)
                if published is None and wanted is not None:
                    former = config.fleet_former_host_ids(host) - {local, published_local}
                    published = next((snapshots.hosts[old] for old in sorted(former) if old in snapshots.hosts), None)
                if published is None:
                    if snapshots.problem:
                        continue
                    if wanted and wanted[host]:
                        notes.append(
                            f"{host}: no snapshot matches this remote alias. "
                            "Set [remote.machines.<alias>] host_id to its publication host ID "
                            "and run `ai sessions publish` on that host."
                        )
                    else:
                        notes.append(
                            f"{host}: no readable session snapshot was published. Run `ai sessions publish` on {host}."
                        )
                    continue
                rows += _snapshot_rows(host, published)
                notes.append(_snapshot_note(host, published.get("published_at"), now))
    group = view["group_by"]
    canonical_rows = [
        session_list_view.Row(
            row.host,
            row.name,
            session_list_view.STALE,
            "no local session evidence",
            row.changed,
            row.relaunch,
            row.client_id,
            row.repo,
        )
        if here.matches(row.host) and row.name in gone
        else row
        for row in _canonical_rows(here, wanted, worktrees, snapshot)
    ]
    peer_identities = {
        (row.client, state.canonical_name(row.name).casefold())
        for row in (*rows, *canonical_rows)
        if not here.matches(row.host)
    }
    rows += [
        conn for conn in connections if (conn.client, state.canonical_name(conn.name).casefold()) not in peer_identities
    ]
    rows += canonical_rows
    by_host_title, by_title = _catalog_metadata(here, snapshot)
    worktrees_by_title = {
        state.canonical_name(name).casefold(): entry
        for entry in worktrees
        if isinstance(name := entry.get("session_name"), str) and name
    }
    enriched = [_enrich_row(row, here, by_host_title, by_title, worktrees_by_title) for row in rows]
    deduped = _dedupe_rows(enriched)
    groups = session_list_view.arrange(
        deduped,
        local_host=local,
        group_by=group,
        sort_by=view["sort_by"],
        keep=keep,
        status_groups=view["status_groups"],
    )
    if groups:
        shown = session_list_view.table(groups, group, view["columns"], status_groups=view["status_groups"])
        output.table(shown.headers, shown.cells, repeat=shown.identity, titles=shown.titles)
    elif keep is not None:
        hint = "; -a/--all drops the [sessions_list] filter" if configured_filter else ""
        output.emit(output.Tag.SESSIONS, "list", f"no sessions match the filters{hint}")
    else:
        output.emit(output.Tag.SESSIONS, "list", "no sessions recorded")
    for note in notes:
        output.emit(output.Tag.SESSIONS, "list", note)


_SESSION_SLUG = r"[A-Za-z0-9_-]+"


def _session_slug(_ctx, _param, value):
    if value is not None and not re.fullmatch(_SESSION_SLUG, value):
        raise click.BadParameter("invalid session name; use only letters, digits, underscores and hyphens")
    return value


@click.command("set-restart", help="Set or clear a session's restart overrides.")
@click.argument("session", callback=_session_slug)
@click.option(
    "-r", "--relaunch", type=click.Choice([*session_restart_policy.MODES, "default"]), help="Process restart policy"
)
@click.option(
    "-a", "--reattach", type=click.Choice([*session_restart_policy.MODES, "default"]), help="Terminal reattach policy"
)
@click.option("-i", "--after", help="Comma-separated machine_reboot and terminal_quit_or_crash values, or default")
def set_restart(session, relaunch, reattach, after):
    updates = {"relaunch": relaunch, "reattach": reattach, "if_running_after": after}
    if all(value is None for value in updates.values()):
        raise click.UsageError("Specify at least one of --relaunch, --reattach or --after")
    if after not in (None, "default"):
        updates["if_running_after"] = [value.strip() for value in after.split(",")]
        if not session_restart_policy._valid_setting("if_running_after", updates["if_running_after"]):
            raise click.BadParameter(
                "expected machine_reboot, terminal_quit_or_crash, or both separated by a comma",
                param_hint="--after",
            )

    def change(doc):
        record = session_restart_policy._find_session(doc, session)
        previous = record.get("restart", {})
        overrides = dict(previous) if isinstance(previous, dict) else {}
        for key, value in updates.items():
            if value == "default":
                overrides.pop(key, None)
            elif value is not None:
                overrides[key] = value
        if overrides == previous:
            return False
        if overrides:
            record["restart"] = overrides
        else:
            record.pop("restart", None)
        return True

    try:
        registry._mutate(change, timeout=2)
    except (ValueError, OSError, registry.RegistryError) as exc:
        raise click.ClickException(str(exc)) from exc
    output.emit(output.Tag.SESSIONS, "session", f"Updated restart settings for {session}")


@click.command(
    "explain-restart", help="Show current restart settings, facts and recent decisions without writing state."
)
@click.argument("session", required=False, callback=_session_slug)
@click.option(
    "-t",
    "--trigger",
    type=click.Choice(session_restart_policy.TRIGGERS),
    default="on_demand",
    show_default=True,
    help="Restart trigger to explain",
)
@click.option("-j", "--json", "as_json", is_flag=True, help="Print JSON")
def explain_restart(session, trigger, as_json):
    try:
        report = session_restart_policy._explain(session, trigger)
    except (ValueError, OSError, registry.RegistryError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        output.raw(Untagged.JSON, json.dumps(report, default=str))
        return
    for decision in report["decisions"]:
        output.emit(output.Tag.SESSIONS, "session", f"Session {decision['session']}")
        for key, value in decision.items():
            if key not in ("session", "stale_keys"):
                output.emit(output.Tag.SESSIONS, "session", f"  {key}: {json.dumps(value, default=str)}")
        for entry in report["history"][decision["session"]]:
            output.emit(output.Tag.SESSIONS, "session", f"  Logged decision: {json.dumps(entry)}")
    for key, replacement in report["stale_keys"].items():
        output.emit(output.Tag.SESSIONS, "session", f"  {key} -> {replacement}")


def int_exit_marker(tmux_session: str) -> Path:
    """The file whose presence tells ``tmux_session``'s supervisor to stop instead of relaunching."""
    return state.config.get_xdg_state_home() / f"session-int-exit-{tmux_session}"


STOP_TIMEOUT_SECONDS = 30.0


@dataclass
class StopReport:
    """What :func:`stop_session` did, and what still runs in the slot afterwards."""

    name: str
    #: tmux sessions whose live supervisor was given the stop marker.
    marked: list[str] = field(default_factory=list)
    supervisors: list[int] = field(default_factory=list)
    #: Claude Code pids sent SIGTERM.
    signalled: list[int] = field(default_factory=list)
    #: Each process or tmux session still in the slot when the wait ended.
    remaining: list[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.marked or self.signalled or self.remaining)

    @property
    def stopped(self) -> bool:
        return not self.remaining


def _pane_pids(tmux_session: str) -> list[int]:
    try:
        listed = subprocess.run(
            tmux_binary.argv("list-panes", "-s", "-t", f"={tmux_session}:", "-F", "#{pane_pid}"),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if listed.returncode != 0:
        return []
    return [int(token) for token in (listed.stdout or "").split() if token.isdigit()]


def _slot_processes(probe, supervisors: dict[int, object]) -> set[int]:
    """The pids running under ``supervisors``, read only while each supervisor is still the captured process."""
    found: set[int] = set()
    for pid, identity in supervisors.items():
        with contextlib.suppress(psutil.Error):
            children = {child.pid for child in psutil.Process(pid).children(recursive=True)}
            if probe.capture_identity(pid) == identity:
                found |= children
    return found


def _agent_identity(probe, session) -> object | None:
    """The process identity of a live Claude Code record, or None when the record cannot prove it."""
    try:
        record = json.loads(session.record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    if probe.start_time_match(session.pid, normalize_proc_start(record.get("procStart"))) is not StartTimeMatch.MATCH:
        return None
    return probe.capture_identity(session.pid)


def stop_session(
    name: str,
    *,
    timeout: float = STOP_TIMEOUT_SECONDS,
    claude_home: Path | None = None,
    poll_seconds: float = 0.2,
) -> StopReport:
    """Stop the session ``name`` so its supervisor exits instead of relaunching the agent.

    A supervisor generated by ``session_script.py`` treats an agent exit as a restart
    unless its stop marker exists, and deletes that marker when it starts, so the
    marker is written only for a tmux session whose supervisor is running now. Then
    each Claude Code process recorded under ``name``, or running under one of those
    supervisors whatever name its record carries (as after a rename), is sent SIGTERM,
    by its pid and only when its record's ``procStart`` proves which process holds
    that pid. The call returns once nothing is left in the slot or ``timeout`` elapses.
    """
    from .session_adopt import live_sessions
    from .session_migrate import _session_variants, _tmux_names

    if not re.fullmatch(_SESSION_SLUG, name):
        raise ValueError(f"invalid session name: {name!r}")
    probe = probe_for()
    report = StopReport(name=name)
    variants = set(_session_variants(name))
    tracked: dict[int, object] = {}
    for tmux_session in sorted(set(_tmux_names()) & variants):
        live = {
            pid: identity
            for pid in _pane_pids(tmux_session)
            if not probe.has_ended(pid) and (identity := probe.capture_identity(pid))
        }
        if not live:
            continue
        marker = int_exit_marker(tmux_session)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("stop\n", encoding="utf-8")
        report.marked.append(tmux_session)
        report.supervisors.extend(live)
        tracked.update(live)
    slot = _slot_processes(probe, tracked)

    def in_slot(session) -> bool:
        return session.name == name or session.pid in slot

    for session in live_sessions(claude_home):
        if not in_slot(session):
            continue
        identity = _agent_identity(probe, session)
        if identity is None:
            continue
        # On Windows os.kill with SIGTERM terminates the process outright; there is no handler to run.
        with contextlib.suppress(ProcessLookupError):
            os.kill(session.pid, signal.SIGTERM)
        report.signalled.append(session.pid)
        tracked[session.pid] = identity

    def occupants() -> list[str]:
        found = [
            f"supervisor pid {pid}"
            for pid in report.supervisors
            if not probe.has_ended(pid) and probe.capture_identity(pid) == tracked[pid]
        ]
        for session in live_sessions(claude_home):
            if not in_slot(session):
                continue
            if session.pid in report.signalled or _agent_identity(probe, session) is not None:
                found.append(f"Claude Code pid {session.pid}")
            else:
                found.append(f"Claude Code pid {session.pid} (its record cannot prove the pid; not signalled)")
        found.extend(f"tmux session {tmux}" for tmux in sorted(set(_tmux_names()) & variants))
        return found

    deadline = time.monotonic() + timeout
    while (remaining := occupants()) and time.monotonic() < deadline:
        time.sleep(poll_seconds)
    report.remaining = remaining
    if report.stopped:
        session_reconcile.reconcile(names=variants)
    return report


@sessions.command("stop", help="Stop a managed session so its wrapper does not relaunch the agent")
@click.argument("name", callback=_session_slug)
@click.option(
    "-t",
    "--timeout",
    type=click.FloatRange(min=0),
    default=STOP_TIMEOUT_SECONDS,
    show_default=True,
    help="Seconds to wait for the session to exit",
)
def stop(name, timeout):
    report = stop_session(name, timeout=timeout)
    if not report.found:
        output.emit(output.Tag.SESSIONS, "stop", f"nothing is running for {name}")
        return
    for tmux_session in report.marked:
        output.emit(output.Tag.SESSIONS, "stop", f"{tmux_session}: stop marker written for its supervisor")
    for pid in report.signalled:
        output.emit(output.Tag.SESSIONS, "stop", f"{name}: sent SIGTERM to Claude Code pid {pid}")
    if report.stopped:
        output.emit(output.Tag.SESSIONS, "stop", f"{name}: stopped; nothing is left running in its slot")
        return
    raise click.ClickException(f"{name}: still running after {timeout:g}s: {', '.join(report.remaining)}")


def _owned_record(doc: dict, slug: str) -> dict:
    matches = [record for record in doc["sessions"] if record.get("name") == slug]
    if not matches:
        raise click.ClickException(f"unknown session: {slug}")
    host = state.config.load_config().get("machine", {}).get("host_id") or doc["machine"]
    here = session_naming.machine_identity(host)
    for record in matches:
        if record.get("kind") == "local" and here.matches(record.get("owning_host")):
            return record
    owners = sorted({str(r.get("owning_host")) for r in matches if r.get("kind") == "local"})
    detail = f"; its owning_host is {', '.join(map(repr, owners))} and this host is {host!r}" if owners else ""
    raise click.ClickException(f"{slug}: foreign or remote session; not owned by this host{detail}")


def _marked_test_worktree(record: dict) -> bool:
    """Prove the marker against this host and the registered owner of the worktree."""
    cwd, name = record.get("cwd"), record.get("name")
    if not isinstance(cwd, str) or not isinstance(name, str):
        return False
    worktree = Path(cwd)
    title = state.canonical_name(name)
    if worktree.name != title or worktree.parent.name != ".worktrees" or not worktree.is_dir():
        return False
    try:
        repo = session_naming.registered_repo_alias(worktree.parent.parent)
        host = session_naming.resolve_host_alias()
        prefix = session_naming.compose_session_name(repo, host, "test") + "-"
        if not title.startswith(prefix):
            return False
        parsed = session_naming.validate_session_name(
            title, repo_alias=repo, host_alias=host, names={title.rsplit("-", 1)[-1]}
        )
        if not parsed.canonical:
            return False
        listed = subprocess.run(
            ["git", "-C", str(worktree.parent.parent), "worktree", "list", "--porcelain", "-z"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        registered = (
            field.removeprefix("worktree ") for field in listed.stdout.split("\0") if field.startswith("worktree ")
        )
        return any(Path(path).resolve() == worktree.resolve() for path in registered)
    except (OSError, subprocess.SubprocessError, session_naming.HostAliasError):
        return False


@sessions.command("_sweep-inventory", hidden=True)
def sweep_inventory():
    """Return owning-host identities needed by a generation-fenced lifecycle sweep."""
    doc = registry.load_registry()
    host = state.config.load_config(read_only=True).get("machine", {}).get("host_id") or doc["machine"]
    here = session_naming.machine_identity(host)
    rows = []
    for record in doc["sessions"]:
        if record.get("kind") != "local" or not here.matches(record.get("owning_host")) or record.get("probe"):
            continue
        supervisor = record.get("supervisor_identity")
        rows.append(
            {key: record.get(key) for key in ("name", "generation", "launched_at", "family")}
            | {
                "run_state": state.run_state(record),
                "test_session": _marked_test_worktree(record),
                "supervisor_started_at": supervisor.get("started_at") if isinstance(supervisor, dict) else None,
            }
        )
    output.raw(Untagged.JSON, json.dumps(rows))


@sessions.command("wind-down")
@click.argument("slug", required=False, callback=_session_slug)
@click.option(
    "-o",
    "--operation",
    type=click.Choice(
        ["contract", "preflight", "arm", "claim-quit", "ack-quit", "complete", "status", "admission", "cancel"]
    ),
    help="Run a full-exit operation with JSON output. Preflight and arm read the request options as JSON from stdin.",
)
@click.option("-g", "--generation", help="Expected launcher generation for the full-exit operation")
@click.option("-r", "--request-id", help="Stable identifier shared by all operations for this full exit")
@click.option(
    "-t",
    "--timeout",
    type=click.FloatRange(min=0),
    default=STOP_TIMEOUT_SECONDS,
    show_default=True,
    help="Seconds to wait for the session to exit",
)
@click.option("-d", "--dry-run", is_flag=True, help="Check the session and print the plan without writing or stopping")
def wind_down(slug, operation, generation, request_id, timeout, dry_run):
    """Stop a running session for a maintenance window.

    With just a session name, stop the session and record maintenance_wind_down so boot replay
    or a named relaunch can bring it back.

    Full-exit callers require protocol version 1 from `ai sessions wind-down -o contract`.
    Bind the request to the current session generation. Preflight and arm read an object with
    `source` (maintenance or handoff), `reboot_auto_launch` (a resolved boolean), and
    `reboot_source`. Arm also needs the absolute path to the checkpoint JSON file. Its
    `name`, `request_id`, `generation`, `conversation_id`, and `agent` (the `pid` and
    `started_at` returned by preflight) bind the saved checkpoint to this exit.

    Proceed with native quit only when claim-quit returns `quit_authorized: true`. After
    submitting quit, report it with ack-quit. Retry complete until it verifies the stopped
    client, supervisor and tmux session, or read the current state with status. Cancel is
    available before quit is claimed. Admission checks automatic actions against the expected
    generation. Only a completed exit with reboot auto-launch enabled can be reserved by boot
    replay on a different boot. An explicit local named launch can supersede a completed exit.
    """
    if operation:
        from . import session_exit, session_restart

        if operation == "contract":
            output.raw(Untagged.JSON, json.dumps({"version": state.FULL_EXIT_PROTOCOL}))
            return
        if (
            dry_run
            or not slug
            or not generation
            or (operation != "admission" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", request_id or ""))
        ):
            raise click.UsageError(
                "full exit requires a session, expected generation and request ID (except admission)"
            )
        try:
            payload = json.loads(sys.stdin.read(65537)) if operation in ("arm", "preflight") else {}
            if not isinstance(payload, dict):
                raise ValueError("full exit expects a JSON object")
            reply = session_exit.full_exit_operation(slug, generation, request_id or "", operation, payload)
        except (
            ValueError,
            OSError,
            RuntimeError,
            psutil.Error,
            subprocess.SubprocessError,
            session_exit.LockException,
            session_restart.Refusal,
        ) as exc:
            reason = "invalid full-exit request JSON" if isinstance(exc, json.JSONDecodeError) else str(exc)
            output.raw(
                Untagged.JSON, json.dumps({"version": state.FULL_EXIT_PROTOCOL, "allowed": False, "error": reason})
            )
            raise click.exceptions.Exit(1) from exc
        output.raw(Untagged.JSON, json.dumps({"version": state.FULL_EXIT_PROTOCOL, **reply}))
        return
    if not slug or generation or request_id:
        raise click.UsageError("provide a session name, or specify a full-exit operation")
    selected = {}

    def change(doc):
        record = _owned_record(doc, slug)
        alive = registry._local_session_alive(slug)
        if alive is None:
            raise click.ClickException(f"{slug}: tmux liveness could not be established")
        if not alive:
            raise click.ClickException(f"{slug}: not running; nothing to wind down")
        refusal = state.boot_recipe_refusal(record)
        if refusal:
            raise click.ClickException(f"{slug}: {refusal}; it could not be relaunched")
        if not dry_run:
            state.request_wind_down(record)
        selected.update(deepcopy(record))
        return True

    if dry_run:
        change(registry.load_registry())
        output.emit(output.Tag.SESSIONS, "session", f"{slug}: would record {state.WIND_DOWN_CAUSE} and stop it")
        return
    registry._mutate(change, timeout=2)
    engine = selected["boot_recipe"]["engine"]
    report = stop_session(slug.removeprefix(f"{engine}-"), timeout=timeout)
    if not report.stopped:
        raise click.ClickException(f"{slug}: still running after {timeout:g}s: {', '.join(report.remaining)}")
    record = _owned_record(registry.load_registry(), slug)
    settled = state.cause(record, registry.current_boot_id())
    if state.run_state(record) != "exited" or settled != state.WIND_DOWN_CAUSE:
        raise click.ClickException(
            f"{slug}: stopped, but its record shows {state.run_state(record)} with cause {settled}"
        )
    output.emit(output.Tag.SESSIONS, "session", f"{slug}: stopped; exit cause {settled} recorded")


@sessions.command("policy")
@click.argument("slug", callback=_session_slug)
@click.argument("policy", type=click.Choice(["auto", "never", "always"]))
def policy(slug, policy):
    """Set a local session's boot relaunch policy as its owner's choice and queue publication.

    No automatic write replaces it afterwards. It records relaunch_changed_at and leaves
    changed_at, the run-state time the list shows, unchanged.
    """

    def change(doc):
        record = _owned_record(doc, slug)
        record.update(relaunch=policy, relaunch_set_by="owner", relaunch_changed_at=registry._now())
        return True

    registry._mutate(change, timeout=2)
    output.emit(output.Tag.SESSIONS, "session", f"{slug}: relaunch policy {policy}")


@sessions.command("repair-policy")
@click.option("-d", "--dry-run", is_flag=True, help="Print what would change without writing")
def repair_policy(dry_run):
    """Give this host's sessions left at an unattributed never the default boot policy auto.

    Enrolment and recovery once wrote never for every session they registered, without
    recording who chose it. Each local record of this host that is not a probe, has policy
    never and has no relaunch_set_by becomes auto with relaunch_set_by default. A policy set
    with `ai sessions policy` records its owner and is left alone. A never set by hand before
    relaunch_set_by existed cannot be told apart and is repaired too, so set it again.
    Running it twice changes nothing the second time.
    """
    found = []

    def change(doc):
        here = session_naming.machine_identity(_local_host(doc))
        for record in doc["sessions"]:
            if (
                record.get("kind") == "local"
                and here.matches(record.get("owning_host"))
                and not record.get("probe")
                and record.get("relaunch") == "never"
                and "relaunch_set_by" not in record
            ):
                found.append(record["name"])
                record.update(relaunch="auto", relaunch_set_by="default")
        return bool(found) and not dry_run

    if dry_run:
        change(registry.load_registry())
    else:
        registry._mutate(change, timeout=2)
    verb = "would set" if dry_run else "set"
    for name in found:
        output.emit(output.Tag.SESSIONS, "session", f"{name}: relaunch policy never {verb} to auto (default)")
    if not found:
        output.emit(output.Tag.SESSIONS, "session", "nothing to repair")


def _launch_recipe(record: dict, *, cause: str | None = None, allow_partial_migration: bool = False) -> None:
    from .launch_logging import create_launch_log
    from .session_launch.launch import _do_session_launch

    recipe = record["boot_recipe"]
    options = recipe["options"]
    argv = recipe["argv"]
    prefix = argv[argv.index("--project-prefix") + 1] if "--project-prefix" in argv else ""
    previous_cwd = Path.cwd()
    # A replay writes a launch log like `ai c` does, and its session script appends to it, so
    # what it reported (a partial migration it started past, a crash) can be read after the fact.
    launch_log = create_launch_log(record["name"], entry=f"relaunch ({cause})" if cause else "boot relaunch")
    previous_sink = output.attach_file_sink(launch_log.write_line)
    role_names = (firstmate.ROLE_ENV, firstmate.FM_HOME_ENV)
    previous_role_env = {name: os.environ.get(name) for name in role_names}
    for name in role_names:
        os.environ.pop(name, None)
    os.environ.update(firstmate.verified_chief_environment(recipe["session_name"]))
    from .launch_permissions import AgyLaunchOverrides

    try:
        os.chdir(recipe["cwd"])
        _do_session_launch(
            engine=recipe["engine"],
            name=recipe["session_name"],
            resume=False,
            once=options.get("once", False),
            bare=False,
            notify=options.get("notify", False),
            sandbox=options.get("sandbox", False),
            unlocked=options.get("unlocked", False),
            no_worktree=True,
            remote=False,
            project=recipe["project"],
            is_remote=(
                bool(options.get("is_remote", False))
                or recipe["session_name"].casefold().startswith(f"{recipe['engine']}-r-")
            ),
            project_prefix_override=prefix,
            extra_args=recipe["extra_args"],
            config=state.config.load_config(),
            no_direnv=options.get("no_direnv", False),
            detached=True,
            replay_recipe=recipe,
            allow_partial_migration=allow_partial_migration,
            launch_reason=(
                cause or record.get("boot_decision", {}).get("cause") or state.cause(record, registry.current_boot_id())
            ),
            launch_log_path=str(launch_log.path) if launch_log.path is not None else None,
            agy_overrides=AgyLaunchOverrides.from_recipe_dict(options.get("agy_options")),
            full_exit_boot=record["generation"] if state.full_exit(record).get("boot_reservation") else "",
        )
    except (Exception, SystemExit) as exc:
        detail = _launch_failure(exc)
        output.error(output.Tag.SESSIONS, "session", f"{record['name']}: {detail}")
        state.LOGGER.error("%s: %s", record["name"], detail)
        if isinstance(exc, Exception):
            launch_log.record_exception(exc)
        raise
    finally:
        output.attach_file_sink(previous_sink)
        launch_log.close()
        os.chdir(previous_cwd)
        for name, value in previous_role_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _launch_failure(exc: BaseException) -> str:
    """The recorded reason a replay did not start: a partial-migration refusal names its finish command."""
    from .session_launch.migration import PartialMigrationRefusal

    if isinstance(exc, PartialMigrationRefusal):
        return f"refused: {exc.reason}"
    detail = " ".join(str(exc).split()).strip()
    if len(detail) > 500:
        detail = detail[:497] + "..."
    if detail:
        return f"launch failed ({type(exc).__name__}: {detail})"
    return f"launch failed ({type(exc).__name__})"


def _boot_check(record: dict, cfg: dict, host: str, boot_id: str | None, booted: float | None = None) -> str | None:
    alive = False
    if (
        cfg["on_boot"]
        and record.get("kind") == "local"
        and session_naming.machine_identity(host).matches(record.get("owning_host"))
        and not state.tombstone_path(record["name"], host).exists()
    ):
        alive = registry._local_session_alive(record["name"])
    return state.boot_veto(record, cfg=cfg, host=host, boot_id=boot_id, alive=alive, booted=booted)


def _earlier_boot_run(record: dict, host: str, boot: str | None) -> bool:
    """Whether ``record`` still claims a run of this host that an earlier boot started."""
    if record.get("kind") != "local" or not session_naming.machine_identity(host).matches(record.get("owning_host")):
        return False
    if not boot or state.full_exit(record):
        return False
    if state.tombstone_path(record["name"], host).exists():
        return False
    current = state.run_state(record)
    if current == "relaunched":
        return record.get("relaunched_boot_id") != boot
    return current in ("running", "unknown") and bool(record.get("boot_id")) and record["boot_id"] != boot


_LIVENESS_VETOES = ("tmux session already exists", "tmux liveness could not be established")


def _settle_earlier_boot_run(doc: dict, record: dict, *, boot: str, veto: str, down: bool) -> None:
    """Record the exit of a run the reboot ended, which this pass does not replay.

    Left as it was, the row would read running for good and a later boot would replay a
    session that was not running then. A run the reboot ended settles as ``host_reboot``;
    one that was already down before the reboot settles as ``unknown``.
    """
    now = registry._now()
    evidence = {
        "source": "boot_relaunch",
        "checked_at": now,
        "boot_id": boot,
        "record_boot_id": record.get("boot_id"),
        "veto": veto,
        "tmux_alive": False,
        "process_alive": False,
    }
    for key in ("exit", "supervisor_exit", "changed_at", "ended_at"):
        if record.get(key) is not None:
            evidence[f"previous_{key}"] = deepcopy(record[key])
    registry.record_exit(
        record["id"], cause="unknown" if down else "host_reboot", evidence=evidence, at=now, _document=doc
    )
    record.update(
        run_state="exited",
        changed_at=now,
        ended_at=now,
        supervisor_exit=dict(record["exit"]),
        transition_seq=max(time.monotonic_ns(), record.get("transition_seq", 0) + 1),
    )


def _wait_for_boot_recipe(recipe: dict, cfg: dict) -> str | None:
    deadline = time.monotonic() + max(0, float(cfg["network_wait_seconds"]))
    while True:
        ready = Path(recipe["cwd"]).is_dir()
        reason = "session directory is unavailable"
        if ready and cfg["network_probe"]:
            reason = "network probe is unavailable"
            try:
                host, port = cfg["network_probe"].rsplit(":", 1)
                with socket.create_connection(
                    (host, int(port)), timeout=max(0.001, min(2, deadline - time.monotonic()))
                ):
                    pass
            except (OSError, ValueError):
                ready = False
        if ready:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return reason
        time.sleep(min(1, remaining))


def _relaunch_named(slug: str, *, dry_run: bool, allow_partial_migration: bool = False) -> None:
    selected = {}

    def select(doc):
        record = _owned_record(doc, slug)
        if refusal := host_fence.refusal(doc) or state.start_refusal(record):
            raise click.ClickException(f"{slug}: {refusal}; use an explicit local named launch")
        alive = registry._local_session_alive(slug)
        if alive is not False:
            reason = "tmux session already exists" if alive else "tmux liveness could not be established"
            raise click.ClickException(f"{slug}: {reason}")
        refusal = state.boot_recipe_refusal(record)
        if refusal:
            raise click.ClickException(f"{slug}: {refusal}")
        if not dry_run:
            now = registry._now()
            record.update(
                changed_at=now,
                relaunch_decision={"cause": "remote_request", "reason": "relaunch requested", "at": now},
            )
        selected.update(deepcopy(record))
        return True

    if dry_run:
        select(registry.load_registry())
        output.emit(output.Tag.SESSIONS, "session", f"{slug}: would relaunch detached: remote_request")
        return
    registry._mutate(select, timeout=2)
    failed = False
    try:
        _launch_recipe(selected, cause="remote_request", allow_partial_migration=allow_partial_migration)
        reason = "relaunched detached"
    except (Exception, SystemExit) as exc:
        reason = _launch_failure(exc)
        failed = True

    def finish(doc):
        record = _owned_record(doc, slug)
        if record.get("relaunch_decision") != selected["relaunch_decision"]:
            return False
        record["relaunch_decision"]["reason"] = reason
        return True

    registry._mutate(finish, timeout=2)
    if failed:
        state.LOGGER.error("%s: %s", slug, reason)
        raise click.ClickException(f"{slug}: {reason}")
    state.LOGGER.info("%s: %s", slug, reason)
    output.emit(output.Tag.SESSIONS, "session", f"{slug}: {reason}")


@sessions.command("relaunch")
@click.argument("slug", required=False, callback=_session_slug)
@click.option("-b", "--boot", is_flag=True, help="Replay eligible owning-host sessions after boot")
@click.option("-d", "--dry-run", is_flag=True, help="Print decisions without writing or launching")
@click.option(
    "-P",
    "--allow-partial-migration",
    is_flag=True,
    help="Relaunch a session even though a recorded migration to its name is partial; the parts left "
    "are written into its launch log",
)
def relaunch(slug, boot, dry_run, allow_partial_migration):
    """Relaunch recorded sessions detached, without a terminal application.

    A session whose recorded migration is partial is refused, with the parts left and the
    command that finishes it; the others still relaunch, and the command exits 1.

    A session whose boot recipe cannot replay is refused as "unsupported or incomplete boot
    recipe: " followed by the first field that failed, in a dry run too. A session recorded
    under another host id is refused naming both host ids.
    """
    if boot == (slug is not None):
        raise click.UsageError("provide either a session name or --boot, never both")
    if sys.platform == "win32":
        raise click.ClickException("boot relaunch is supported on macOS and Linux")
    if slug is not None:
        if not dry_run:
            session_reconcile.reconcile(names={slug})
        _relaunch_named(slug, dry_run=dry_run, allow_partial_migration=allow_partial_migration)
        return
    if refusal := host_fence.refusal(registry.load_registry()):
        output.emit(output.Tag.SESSIONS, "session", refusal)
        return
    if not dry_run:
        session_reconcile.reconcile()
    heal_live_sessions(dry_run=dry_run)
    cfg = state.settings()
    doc = registry.load_registry()
    host = state.config.load_config().get("machine", {}).get("host_id") or doc["machine"]
    boot_id = registry.current_boot_id() if cfg["on_boot"] else None
    this_boot = registry.current_boot_id()
    booted = session_reconcile.boot_time()
    failed = False
    if not cfg["on_boot"]:
        output.emit(output.Tag.SESSIONS, "session", "session_relaunch.on_boot is off")
        state.LOGGER.info("session_relaunch.on_boot is off")
    for snapshot in doc["sessions"]:
        veto = _boot_check(snapshot, cfg, host, boot_id, booted)
        if dry_run:
            reason = veto or f"would relaunch detached: {state.cause(snapshot, boot_id)}"
            output.emit(output.Tag.SESSIONS, "session", f"{snapshot['name']}: {reason}")
            continue
        readiness = _wait_for_boot_recipe(snapshot["boot_recipe"], cfg) if veto is None else None
        # No process survives a reboot; tmux and the process table still prove it before a
        # row that is not replayed is settled.
        gone = (
            veto not in (None, *_LIVENESS_VETOES)
            and _earlier_boot_run(snapshot, host, this_boot)
            and registry._local_session_alive(snapshot["name"]) is False
            and session_reconcile._process_alive(snapshot) is False
        )
        down = gone and state.not_running_at_reboot(snapshot, boot_id=this_boot, booted=None) is not None
        selected = {}

        def reserve(
            current, snapshot=snapshot, readiness=readiness, selected=selected, initial_veto=veto, gone=gone, down=down
        ):
            if refusal := host_fence.refusal(current):
                selected.update(veto=refusal)
                return False
            for record in current["sessions"]:
                if (record.get("kind"), record.get("owning_host"), record.get("name")) != (
                    snapshot.get("kind"),
                    snapshot.get("owning_host"),
                    snapshot.get("name"),
                ):
                    continue
                reason = _boot_check(record, cfg, host, boot_id, booted) or initial_veto or readiness
                if (state.full_exit(snapshot) or state.full_exit(record)) and record.get("generation") != snapshot.get(
                    "generation"
                ):
                    return False
                intent = state.full_exit(record)
                if intent.get("boot_reservation"):
                    selected.update(record=deepcopy(record), veto=reason)
                    return False
                # A concurrent explicit launch can change the recipe during the wait.
                if reason is None and record.get("boot_recipe") != snapshot.get("boot_recipe"):
                    reason = "boot recipe changed during readiness wait"
                record["boot_decision"] = {
                    "boot_id": boot_id,
                    "cause": state.cause(record, boot_id),
                    "reason": reason or "relaunch reserved",
                    "at": registry._now(),
                }
                if reason is None:
                    if intent:
                        intent["boot_reservation"] = boot_id
                        record["relaunched_boot_id"] = boot_id
                    else:
                        record.update(relaunched_boot_id=boot_id, run_state="relaunched", changed_at=registry._now())
                elif (
                    gone
                    and this_boot is not None
                    and reason not in _LIVENESS_VETOES
                    and all(
                        record.get(key) == snapshot.get(key)
                        for key in ("generation", "run_state", "boot_id", "transition_seq", "relaunched_boot_id")
                    )
                ):
                    _settle_earlier_boot_run(current, record, boot=this_boot, veto=reason, down=down)
                selected.update(record=deepcopy(record), veto=reason)
                return True
            return False

        registry._mutate(reserve, timeout=2)
        if not selected:
            continue
        veto = selected["veto"]
        if veto is None:
            record = selected["record"]
            try:
                _launch_recipe(record, allow_partial_migration=allow_partial_migration)
                reason = "relaunched detached"
            except (Exception, SystemExit) as exc:
                reason = f"{_launch_failure(exc)}; boot reservation retained"
                failed = True

            def finish(current, record=record, reason=reason):
                for item in current["sessions"]:
                    if (
                        item.get("kind") == "local"
                        and item.get("name") == record["name"]
                        and session_naming.machine_identity(host).matches(item.get("owning_host"))
                        and item.get("relaunched_boot_id") == boot_id
                    ):
                        decision = item.setdefault("boot_decision", record["boot_decision"])
                        if state.full_exit(record) and item.get("generation") not in (
                            record["generation"],
                            decision.get("replacement_generation"),
                        ):
                            return False
                        if reason == "relaunched detached" and state.full_exit(item):
                            decision["reason"] = "boot launch submitted; awaiting supervisor generation"
                        else:
                            decision["reason"] = reason
                        return True
                return False

            registry._mutate(finish, timeout=2)
        else:
            reason = veto
        state.LOGGER.info("%s: %s", snapshot["name"], reason)
        output.emit(output.Tag.SESSIONS, "session", f"{snapshot['name']}: {reason}")
    if not dry_run and cfg["publish"]["repo"]:
        session_state_publish.publish(tick=True)
    if failed:
        raise click.ClickException("one or more boot launches failed; inspect the recorded decisions")


@sessions.group("publish-timer", help="Manage the background publication timer")
def publish_timer():
    pass


_TIMER_HELP = {
    "install": "Install and enable the background timer that publishes session state; "
    "removes it instead when no publication repo is configured",
    "uninstall": "Disable and remove the publication timer",
    "status": "Report whether the publication timer is installed, current and active",
}


def _timer_command(action):
    @click.command(action, help=_TIMER_HELP[action])
    def command():
        output.emit(output.Tag.SESSIONS, "configure", session_publish_timer.manage(action))

    return command


for _action in ("install", "uninstall", "status"):
    publish_timer.add_command(_timer_command(_action))


@sessions.group("boot-unit", help="Manage the one-shot boot relaunch service (macOS and Linux)")
def boot_unit():
    pass


_BOOT_UNIT_HELP = {
    "install": "Write the boot relaunch service and enable it, or disable and remove it, as "
    "session_relaunch.on_boot (or -b/--on-boot) asks",
    "uninstall": "Disable and remove the boot relaunch service",
    "status": "Report whether the boot relaunch service is installed, current and enabled",
}


def _boot_unit_command(action):
    @click.command(action, help=_BOOT_UNIT_HELP[action])
    @click.option("-d", "--dry-run", is_flag=True, help="Print the unit, path and actions without making changes")
    def command(dry_run, on_boot=None):
        try:
            result = session_boot_unit.manage(action, on_boot=on_boot, dry_run=dry_run)
        except (OSError, RuntimeError, ValueError) as exc:
            message = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
            state.LOGGER.error("boot unit %s failed: %s", action, message)
            raise click.ClickException(f"boot unit failed: {message}") from exc
        if dry_run:
            output.raw(Untagged.SERVICE_UNIT, result)
        else:
            output.emit(output.Tag.SESSIONS, "configure", result)

    if action == "install":
        command = click.option(
            "-b",
            "--on-boot",
            type=bool,
            default=None,
            help="Desired profile state; defaults to session_relaunch.on_boot",
        )(command)
    return command


for _action in ("install", "uninstall", "status"):
    boot_unit.add_command(_boot_unit_command(_action))


def _run_on_this_terminal(command: list[str]) -> int:
    """Run the agent on the terminal this process was given, and return its status.

    The agent inherits stdin, stdout and stderr untouched. An interactive agent decides
    from them whether it is interactive: with stdout captured, Claude Code took the
    launch as ``--print``, refused for want of a prompt and exited at once, so every
    tmux --once session ended as a bare ``[exited]``. This process ignores Ctrl+C while
    the agent runs, so it stays alive to record the exit.
    """
    from .foreground import run_in_foreground

    return run_in_foreground(command)


@sessions.command("_run", hidden=True, context_settings={"ignore_unknown_options": True})
@click.option("-l", "--launch-log", default="", help="Launch log that records why the agent ended")
@click.option("-p", "--probe", is_flag=True, hidden=True, help="Run a throwaway probe")
@click.argument("name")
@click.argument("command", nargs=-1, type=click.UNPROCESSED, required=True)
def run_once(launch_log, name, command, probe):
    """Keep a local lifecycle owner around bare and once-only agent processes."""
    from .launch_logging import AGENT_DIAGNOSTIC_ENV, LAUNCH_LOG_ENV, agent_program, record_agent_exit

    generation = None
    if not probe:
        try:
            generation = state.begin(
                name, command=list(command), authorization=os.environ.pop(state.FULL_EXIT_START_ENV, "")
            )
        except (ValueError, OSError, registry.RegistryError, LockException) as exc:
            raise click.ClickException(str(exc)) from exc
        if not state.mark_running(name, generation=generation, sequence=time.monotonic_ns()):
            raise click.ClickException("startup persistence failed; agent was not started")
    cause = "manual_exit"
    failure: OSError | None = None
    diagnostic_path = os.environ.pop(AGENT_DIAGNOSTIC_ENV, "")
    is_slot_trampoline = any(tok in ("ai_cli.agy_session", "ai_cli.codex_session") for tok in command)
    previous_launch_log_env = os.environ.get(LAUNCH_LOG_ENV)
    if launch_log and is_slot_trampoline:
        os.environ[LAUNCH_LOG_ENV] = launch_log
    started = time.monotonic()
    try:
        status = _run_on_this_terminal(list(command))
    except OSError as exc:
        cause, status, failure = "unknown", 1, exc
    finally:
        if launch_log and is_slot_trampoline:
            if previous_launch_log_env is None:
                os.environ.pop(LAUNCH_LOG_ENV, None)
            else:
                os.environ[LAUNCH_LOG_ENV] = previous_launch_log_env
    record_agent_exit(
        name=name,
        path=launch_log,
        program=agent_program(list(command)),
        status=status,
        elapsed=time.monotonic() - started,
        failure=failure,
        diagnostic_path=diagnostic_path,
        record_clean_exit=True,
    )
    while generation is not None and not state.mark_exited(
        name, cause, {"source": "single-run", "status": status}, generation=generation, sequence=time.monotonic_ns()
    ):
        output.error(output.Tag.SESSIONS, "exit", "session exit persistence failed; retrying local safety write")
        time.sleep(1)
    # A once-only session ends with this process. A client `ai c` switched into it from another
    # tmux session goes back there first, rather than leaving tmux when the session closes.
    pane = os.environ.get("TMUX_PANE", "")
    if os.environ.get("TMUX") and pane:
        from .tmux_ownership import return_switched_client, session_id_of

        own_session = session_id_of(pane)
        if own_session is not None:
            return_switched_client(own_session)
    sys.exit(status)


@sessions.command(
    "render-title",
    help="Render a plain-text terminal window title from Antigravity stdin JSON",
)
def render_title():
    from .agy_quota import cmd_render_agy_title

    sys.exit(cmd_render_agy_title())


@click.command(
    "retire-identity",
    help=(
        "Retire a registered Claude Code, Codex, or Antigravity session by its title. "
        "Stop the session, disable automatic relaunch, clear its run-state records, and reserve its name. "
        "Preserve the worktree and branch. A fresh heartbeat blocks retirement."
    ),
)
@click.argument("name")
def retire_identity_command(name):
    import psutil

    from .session_retire import RetireError, retire_identity

    try:
        retired = retire_identity(name, lambda line: output.emit(output.Tag.RETIRE, "retire", line))
    except (RetireError, OSError, RuntimeError, ValueError, psutil.Error, portalocker.exceptions.LockException) as exc:
        raise click.ClickException(str(exc)) from exc
    output.raw(Untagged.RETIRE_IDENTITY, f"{'retired' if retired else 'already retired'}: {name}")


@click.command(
    "unretire-identity",
    help=(
        "Restore a retired session name on its owning machine. "
        "The name stays held. Launch the session manually after restoring it. "
        "A live process or fresh heartbeat blocks restoration."
    ),
)
@click.argument("name")
@click.option("-d", "--dry-run", is_flag=True, help="Preview restoration using the local registry without writing.")
def unretire_identity_command(name, dry_run):
    import psutil

    from .session_retire import RetireError, unretire_identity

    try:
        restored = unretire_identity(name, dry_run=dry_run)
    except (RetireError, OSError, RuntimeError, ValueError, psutil.Error, portalocker.exceptions.LockException) as exc:
        raise click.ClickException(str(exc)) from exc
    if restored is None:
        output.emit(output.Tag.SESSIONS, "restore", f"not retired: {name}")
    elif dry_run:
        output.emit(output.Tag.SESSIONS, "restore", f"would restore: {name} to a normal held name")
    else:
        engine, relaunch_disabled = restored
        output.emit(output.Tag.SESSIONS, "restore", f"restored: {name}")
        if relaunch_disabled:
            output.emit(
                output.Tag.SESSIONS,
                "restore",
                f"`ai {engine} {name}` relaunches the session. "
                f"`ai sessions policy {engine}-{name} auto` re-enables automatic relaunch.",
            )
        else:
            output.emit(
                output.Tag.SESSIONS, "restore", f"`ai {engine} {name}` relaunches the session and re-enables relaunch."
            )
