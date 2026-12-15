"""Re-attach the sessions in the iTerm2 session registry after an iTerm2 restart (macOS).

The registry supplies the sessions, a saved iTerm2 arrangement supplies the window
shape, and tmux (locally) or the remote host's tmux supplies survival. Each selected
session is brought back by typing its recorded ``relaunch_argv`` into its own recorded
pane, and only when that pane is still an idle shell; restore never opens a tab or a
window. Everything iTerm2 is asked to do goes through AppleScript, except restoring a
saved arrangement by name, which only iTerm2's ``it2`` utility can do.

Depends on: iterm2.py, session_registry.py
"""

import fnmatch
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import iterm2 as _iterm2
from . import session_registry as _session_registry
from . import session_run_state as _state

IT2_PATH = Path("/Applications/iTerm.app/Contents/Resources/utilities/it2")
#: Bound on each AppleScript call; iTerm2 that does not answer in this long stops the run.
ITERM2_TIMEOUT_SECONDS = 10
#: Bound on each ``it2`` call. ``it2`` can raise iTerm2's API permission prompt, which no
#: script can answer, so a call that outlives this is treated as "it2 unavailable".
IT2_TIMEOUT_SECONDS = 15
#: On ``--startup``, how long to wait for iTerm2 to open its first window before
#: giving up on in-place fill (and restoring no session).
STARTUP_WAIT_SECONDS = 15
#: Bound on the one ``ps`` pass that finds idle shells.
PS_TIMEOUT_SECONDS = 5
MENU_PATH = "Window > Restore Window Arrangement"

#: Set on every relaunch of a session whose exit cause is known, so the launch on the far
#: end can record why it was relaunched.
LAUNCH_REASON_VAR = "AI_CLI_LAUNCH_REASON"
#: Set beside ``LAUNCH_REASON_VAR`` in a session's first agent, to the same value: the reason
#: belongs to that session, so an ``ai c`` run from inside it does not treat it as its own.
INHERITED_LAUNCH_REASON_VAR = "AI_CLI_INHERITED_LAUNCH_REASON"

_SECTION = "[iterm2.persistence.restore]"
_SHELLS = frozenset({"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh", "nu", "xonsh"})


class Iterm2NotAnswering(RuntimeError):
    """iTerm2 timed out, is not running, or refused an AppleScript call; the message says which."""


@dataclass
class _Entry:
    record: dict
    verdict: str  # "restore" | "skipped"
    detail: str = ""
    tty: str | None = None  # the existing pane to type into

    @property
    def name(self) -> str:
        return str(self.record.get("name", "?"))


def _disabled_by(config: dict, startup: bool) -> str | None:
    """The key that turns this run off, "" for a silent exit, or None to proceed."""
    if not config["enabled"]:
        return "[iterm2.persistence] enabled=false"
    settings = config["restore"]
    if not settings["enabled"]:
        return f"{_SECTION} enabled=false"
    if startup and not settings["on_startup"]:
        return ""
    if not startup and not settings["on_demand"]:
        return f"{_SECTION} on_demand=false"
    return None


def _skip_rule(record: dict, settings: dict, only: str | None) -> str | None:
    kind = record.get("kind")
    name = str(record.get("name", ""))
    if record.get("probe"):
        return "probe session"
    if only and kind != only:
        return f"--only {only}"
    if kind == "local" and not settings["include_local"]:
        return "include_local=false"
    if kind == "remote" and not settings["include_remote"]:
        return "include_remote=false"
    if settings["include"] and not any(fnmatch.fnmatchcase(name, glob) for glob in settings["include"]):
        return f"include {settings['include']!r} has no matching glob"
    for glob in settings["exclude"]:
        if fnmatch.fnmatchcase(name, glob):
            return f"exclude glob {glob!r} matches"
    if kind == "remote":
        remote = record.get("remote")
        if not isinstance(remote, dict) or not remote.get("session"):
            return "remote session unknown; re-dial it by hand"
        if settings["remote_hosts"]:
            alias = _session_registry._remote_alias(record) or ""
            if alias not in settings["remote_hosts"]:
                return f"remote_hosts does not list {alias!r}"
    return None


def _exit_cause(record: dict) -> str:
    recorded = record.get("exit")
    cause = recorded.get("cause") if isinstance(recorded, dict) else None
    return cause if cause in _session_registry.EXIT_CAUSES else "unknown"


def _swept_exit(record: dict, reason: str, boot_id: str | None, now: str) -> dict:
    """The exit to record for a record proved dead that has none.

    A recorded clean remote exit is a manual one. Otherwise a boot identity that differs
    from this boot's means the host rebooted, the same one means the terminal (or the
    session's tmux server) went away, and a missing one leaves the cause unknown.
    """
    stored = record.get("boot_id")
    if record.get("ended_at"):
        cause = "manual_exit"
    elif not stored or not boot_id:
        cause = "unknown"
    else:
        cause = "host_reboot" if stored != boot_id else "terminal_quit_or_crash"
    evidence = {"source": "restore-sweep", "reason": reason, "boot_id": boot_id, "record_boot_id": stored}
    return {"cause": cause, "at": now, "evidence": evidence}


def _relaunch_rule(cause: str, scenarios: dict) -> str | None:
    """Why a dead record with ``cause`` is not relaunched, or None when it is."""
    toggle = {"unknown": "terminal_quit_or_crash", "maintenance_wind_down": "host_reboot"}.get(cause, cause)
    if scenarios[toggle]:
        return None
    label = f"cause={cause}" if toggle == cause else f"cause={cause} follows {toggle}"
    return f"{label}; restore.relaunch.scenarios.{toggle} = false"


def _position_key(record: dict) -> tuple:
    position = record.get("iterm2")
    if isinstance(position, dict):
        return (0, position.get("window", 0), position.get("tab", 0), position.get("pane", 0))
    return (1, 0, 0, 0)


def _where(pane: dict) -> str:
    return f"window {pane['window']} tab {pane['tab']} pane {pane['pane']}"


def _select(records: list[dict], settings: dict, only: str | None) -> tuple[list[_Entry], list[_Entry]]:
    """Split live records into (to restore, in recorded-position order) and skipped."""
    skipped: list[_Entry] = []
    chosen: list[dict] = []
    for record in records:
        rule = _skip_rule(record, settings, only)
        if rule is None:
            chosen.append(record)
        else:
            skipped.append(_Entry(record, "skipped", rule))
    chosen.sort(key=lambda r: str(r.get("refreshed_at") or ""), reverse=True)
    limit = settings["max_sessions"]
    if limit and len(chosen) > limit:
        skipped += [_Entry(r, "skipped", f"max_sessions={limit}") for r in chosen[limit:]]
        chosen = chosen[:limit]
    chosen.sort(key=_position_key)
    return [_Entry(r, "restore") for r in chosen], skipped


def _idle_shell_ttys() -> set[str]:
    """Ttys whose foreground process group is only a shell, from one ``ps`` pass.

    A pane at its prompt has the shell as its only foreground (``+``) process; a pane
    running tmux, ssh or Claude Code has that program in the foreground instead. Any
    failure answers "no idle panes", so the caller types into no pane it could not
    inspect.
    """
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "tty=,stat=,comm="],
            capture_output=True,
            text=True,
            check=False,
            timeout=PS_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if result.returncode != 0:
        return set()
    foreground: dict[str, list[str]] = {}
    for line in (result.stdout or "").splitlines():
        fields = line.split(None, 2)
        if len(fields) != 3 or "+" not in fields[1] or fields[0] in ("?", "??"):
            continue
        tty, _, comm = fields
        foreground.setdefault(f"/dev/{tty}", []).append(Path(comm.strip()).name.lstrip("-"))
    return {tty for tty, comms in foreground.items() if comms and all(c in _SHELLS for c in comms)}


def _resolve_pane(position: dict, panes: dict[str, dict]) -> str | None:
    """The tty of the pane a record names: by session UUID, else by window/tab/pane.

    An arrangement restore assigns new UUIDs, so the position is the fallback; it is the
    last refreshed position when a refresh ran, else the launch-time one.
    """
    session_uuid = position.get("session_uuid")
    for tty, pane in panes.items():
        if session_uuid and pane.get("session_uuid") == session_uuid:
            return tty
    wanted = (position.get("window"), position.get("tab"), position.get("pane"))
    for tty, pane in panes.items():
        if (pane["window"], pane["tab"], pane["pane"]) == wanted:
            return tty
    return None


def _relaunch_target(record: dict) -> tuple:
    """What a record's relaunch would attach to: the same command from the same directory."""
    return (record.get("kind"), record.get("cwd"), tuple(str(p) for p in record.get("relaunch_argv") or []))


def _placed(
    selected: list[_Entry], settings: dict, startup: bool, echo: Callable[[str], None], boot_settings: dict | None
) -> tuple[list[_Entry], list[_Entry]]:
    """Choose the existing pane each session goes back into; return (to restore, skipped).

    Restore never opens a tab or a window: a session goes back only into its own recorded
    pane, and only when that pane is an idle shell. A session that already has a client
    is skipped, and so is any record whose ``relaunch_argv`` would attach to the same
    session as an open one or as one already chosen, because re-running it re-attaches
    with ``attach-session -d`` and pulls the session out of the pane showing it.

    At ``--startup``, a session that survived the restart means iTerm2 kept the processes
    of its panes, so every session that was running when iTerm2 quit is still open, and a
    record without a client was not running then and is not relaunched.
    """
    fill = settings["fill_arrangement"]
    panes = _list_panes(startup, echo) if selected else {}
    idle = _idle_shell_ttys() if fill and panes else set()
    current = {id(e): _session_registry._current_tty(e.record) for e in selected}
    skipped: list[_Entry] = []
    open_targets: dict[tuple, tuple[str, str]] = {}
    for chosen in selected:
        tty = current[id(chosen)]
        if tty:
            shown = f" ({_where(panes[tty])})" if tty in panes else ""
            skipped.append(_Entry(chosen.record, "skipped", f"already open on {tty}{shown}"))
            open_targets.setdefault(_relaunch_target(chosen.record), (chosen.name, tty))
    survivors = len(skipped)
    chosen_targets: dict[tuple, str] = {}
    placements: dict[int, _Entry] = {}
    claimed: set[str] = set()
    by_recency = sorted(selected, key=lambda e: str(e.record.get("refreshed_at") or ""), reverse=True)
    for chosen in by_recency:
        if current[id(chosen)]:
            continue
        record = chosen.record
        target = _relaunch_target(record)
        position = record.get("iterm2")
        tty = _resolve_pane(position, panes) if fill and isinstance(position, dict) else None
        if target in open_targets:
            twin, twin_tty = open_targets[target]
            reason = f"relaunches the same session as {twin}, already open on {twin_tty}"
        elif startup and survivors:
            reason = (
                f"not running when iTerm2 quit: {survivors} session{'s' if survivors != 1 else ''} "
                "survived the restart, so iTerm2 kept every session that was"
            )
        elif target in chosen_targets:
            reason = f"relaunches the same session as {chosen_targets[target]}"
        elif not fill:
            reason = "fill_arrangement = false; restore opens no new tab"
        elif tty and tty in idle and tty not in claimed:
            if (
                boot_settings is not None
                and (reason := _startup_relaunch_veto(record, boot_settings))
                and (record.get("kind") != "local" or _session_registry._local_session_alive(chosen.name) is not True)
            ):
                skipped.append(_Entry(record, "skipped", reason))
                continue
            claimed.add(tty)
            chosen_targets[target] = chosen.name
            placements[id(chosen)] = _Entry(record, "restore", _where(panes[tty]), tty)
            continue
        else:
            reason = "no idle shell pane at its recorded position; restore opens no new tab"
        skipped.append(_Entry(record, "skipped", reason))
    entries = [placements[id(e)] for e in selected if id(e) in placements]
    return entries, skipped


def _startup_relaunch_veto(record: dict, boot_settings: dict) -> str | None:
    if _state.cause(record) == "manual_exit":
        return "cause=manual_exit; finalized exit forbids startup relaunch"
    return _state.boot_family_veto(record, boot_settings)


def _shell_command(record: dict, cause: str | None = None) -> str:
    """The text typed into the pane: ``cd <cwd> && [AI_CLI_LAUNCH_REASON=<cause>] <relaunch_argv>``.

    The directory matters because a launch without ``-p`` takes its project from it. The
    reason prefixes the ``ai`` command itself, so it is in that process's environment.
    """
    command = shlex.join(str(part) for part in record.get("relaunch_argv") or [])
    if cause or record.get("generation"):
        command = f"{LAUNCH_REASON_VAR}={shlex.quote(cause or 'terminal_restore')} {command}"
    cwd = record.get("cwd")
    return f"cd {shlex.quote(str(cwd))} && {command}" if cwd else command


def _applescript_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _osascript(script: str) -> str:
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=ITERM2_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise Iterm2NotAnswering(f"iTerm2 did not answer in {ITERM2_TIMEOUT_SECONDS}s") from exc
    except OSError as exc:
        raise Iterm2NotAnswering(f"osascript could not run: {exc}") from exc
    output = (result.stdout or "").strip()
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        raise Iterm2NotAnswering(f"osascript exited {result.returncode}{f': {detail[-1]}' if detail else ''}")
    if output == "not-running":
        raise Iterm2NotAnswering("iTerm2 is not running")
    return output


def _write_into_pane(tty: str, text: str) -> bool:
    """Type ``text`` into the pane on ``tty``; False when that pane no longer exists."""
    script = f"""if application "iTerm2" is not running then return "not-running"
tell application "iTerm2"
    repeat with w in windows
        repeat with t in tabs of w
            repeat with s in sessions of t
                if tty of s is "{_applescript_text(tty)}" then
                    tell s to write text "{_applescript_text(text)}"
                    return "ok"
                end if
            end repeat
        end repeat
    end repeat
end tell
return "miss"
"""
    return _osascript(script) == "ok"


def _it2(*args: str) -> subprocess.CompletedProcess | None:
    """Run ``it2``; None when it is absent, cannot run, or did not finish (an unanswered prompt)."""
    if not IT2_PATH.exists():
        return None
    try:
        return subprocess.run(
            [str(IT2_PATH), *args], capture_output=True, text=True, check=False, timeout=IT2_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _saved_arrangements(listing: str) -> list[str]:
    return [line.strip()[2:].strip() for line in listing.splitlines() if line.strip().startswith("- ")]


def _restore_arrangement(name: str, use_it2: bool) -> str:
    """Open the saved arrangement ``name`` on demand and return the line describing what happened."""
    manual = f"arrangement: open it via {MENU_PATH} > {name}"
    if not use_it2:
        return manual
    listing = _it2("window", "arrange", "list")
    if listing is None or listing.returncode != 0:
        return f"{manual} (it2 is unavailable or was refused)"
    saved = _saved_arrangements(listing.stdout or "")
    if name not in saved:
        known = ", ".join(repr(a) for a in saved) or "none"
        return f"arrangement: {name!r} is not a saved arrangement (saved: {known}); restoring sessions only"
    restored = _it2("window", "arrange", "restore", name)
    if restored is None or restored.returncode != 0:
        return f"{manual} (it2 could not restore it)"
    return f"arrangement: restored {name!r} with it2"


def _not_reopened(name: str, survivors: int) -> str:
    sessions = f"{survivors} session{'s' if survivors != 1 else ''}"
    return f"arrangement: {name!r} not opened: {sessions} survived the restart, so iTerm2 restored its windows"


def _arrangement_plan(name: str, settings: dict, survivors: int) -> str:
    if survivors:
        return _not_reopened(name, survivors)
    if settings["use_it2"]:
        return f"arrangement: would restore {name!r} with it2"
    return f"arrangement: open it via {MENU_PATH} > {name}"


def _list_panes(startup: bool, echo: Callable[[str], None]) -> dict[str, dict]:
    """One AppleScript pass over iTerm2's panes; empty (so nothing is placed) when it cannot be read.

    At startup iTerm2 may still be opening its arrangement, so an empty answer is retried
    once a second for up to :data:`STARTUP_WAIT_SECONDS`.
    """
    for attempt in range(STARTUP_WAIT_SECONDS + 1):
        try:
            panes = _iterm2._iterm2_panes_by_tty(ITERM2_TIMEOUT_SECONDS)
        except _iterm2.Iterm2PaneLookupError as exc:
            echo(f"panes: not read ({exc}); no session is restored")
            return {}
        if panes or not startup or attempt == STARTUP_WAIT_SECONDS:
            return panes
        time.sleep(1)
    return {}


def _line(entry: _Entry) -> str:
    verdict = "restored" if entry.verdict == "restore" else entry.verdict
    return f"{entry.name}: {verdict} ({entry.detail})"


def restore(
    *,
    startup: bool,
    dry_run: bool,
    only: str | None,
    arrangement: str | None,
    echo: Callable[[str], None],
    ask: Callable[[str], bool],
) -> int:
    """Run ``ai iterm2 restore`` and return its exit status.

    Raises :class:`ai_cli.iterm2.PersistenceConfigError` for a bad config key and
    :class:`ai_cli.session_registry.RegistryError` for an unreadable registry.
    """
    if sys.platform != "darwin":
        echo("restore is macOS/iTerm2 only")
        return 0
    from . import session_run_state as state

    config = _iterm2.load_persistence_config()
    disabled = _disabled_by(config, startup)
    if disabled is not None:
        if disabled:
            echo(f"restore disabled by {disabled}")
        return 0
    settings = config["restore"]
    relaunch = settings["relaunch"]
    previewing = dry_run or (settings["confirm"] and not startup)
    try:
        boot_settings = _state.settings(read_only=True) if startup and relaunch["on_terminal_reopen"] else None
    except ValueError as exc:
        raise _iterm2.PersistenceConfigError(str(exc)) from exc

    # The sweep: a record proved dead with no exit cause gets one before anything is
    # filtered. A record whose session is alive is never classified (it is re-attached).
    dead = _session_registry.prune(dry_run=True)
    boot_id = _session_registry.current_boot_id()
    now = _session_registry._now()
    swept: list[dict] = []
    for record, reason in dead:
        if record.get("exit") is None and not state.full_exit(record):
            record["exit"] = _swept_exit(record, reason, boot_id, now)
            swept.append(record)
            verb = "would record exit" if previewing else "exit recorded"
            echo(f"{record.get('name', '?')}: {verb} (cause={record['exit']['cause']}; {reason})")

    def commit_sweep() -> None:
        for record in swept:
            exit_ = record["exit"]
            _session_registry.record_exit(
                record["id"], cause=exit_["cause"], evidence=exit_["evidence"], at=now, proved_dead=True
            )

    if not previewing:
        commit_sweep()
    if startup and not relaunch["on_terminal_reopen"]:
        echo("relaunch disabled: restore.relaunch.on_terminal_reopen = false")
        return 0

    causes: dict[str, str] = {}
    filtered: list[_Entry] = []
    retained: list[_Entry] = []
    for record, _ in dead:
        if boot_settings is not None and (rule := _startup_relaunch_veto(record, boot_settings)) is not None:
            retained.append(_Entry(record, "skipped", rule))
            continue
        cause = _exit_cause(record)
        rule = (
            "full exit blocks terminal restore"
            if state.full_exit(record)
            else _relaunch_rule(cause, relaunch["scenarios"])
        )
        if rule is None:
            causes[record.get("id")] = cause
        else:
            filtered.append(_Entry(record, "skipped", rule))
    dead_ids = {r.get("id") for r, _ in dead}
    snapshot = _session_registry.load_registry()["sessions"]
    if not snapshot:
        echo(f"sessions: none recorded in {_session_registry.registry_path()}")
    live = []
    for record in snapshot:
        if record.get("id") in dead_ids:
            continue
        if state.full_exit(record):
            filtered.append(_Entry(record, "skipped", "full exit blocks terminal restore"))
        else:
            live.append(record)
    relaunchable = live + [r for r, _ in dead if r.get("id") in causes]
    selected, skipped = _select(relaunchable, settings, only)
    # D-12 (c): at --startup the default arrangement opens only on a cold start. A session
    # that survived means iTerm2's own restoration brought its windows back, and opening
    # the arrangement on top would duplicate them.
    survivors = sum(1 for e in selected if _session_registry._current_tty(e.record)) if startup else 0
    if settings["mode"] == "arrangement":
        skipped += [_Entry(e.record, "skipped", 'mode="arrangement"') for e in selected]
        selected = []
    name = arrangement if arrangement is not None else settings["default_arrangement"]
    wants_arrangement = bool(name) and "arrangement" in settings["mode"]

    if previewing:
        entries, already_open = _placed(selected, settings, startup, echo, boot_settings)
        if wants_arrangement:
            echo(_arrangement_plan(name, settings, survivors))
        for entry in entries:
            command = _shell_command(entry.record, causes.get(entry.record.get("id")))
            echo(f"{entry.name}: would restore ({entry.detail}): {command}")
        for entry in already_open + skipped + filtered + retained:
            echo(_line(entry))
        if dry_run:
            return 0
        if not ask(f"Restore {len(entries)} session(s)?"):
            echo("restore cancelled; nothing changed")
            return 0
        commit_sweep()
    _session_registry.remove(e.record.get("id") for e in filtered if not state.full_exit(e.record))

    if wants_arrangement and survivors:
        echo(_not_reopened(name, survivors))
    elif wants_arrangement:
        echo(_restore_arrangement(name, settings["use_it2"]))
    entries, not_placed = _placed(selected, settings, startup, echo, boot_settings)
    for index, entry in enumerate(entries):
        if index:
            time.sleep(settings["stagger_seconds"])
        cause = causes.get(entry.record.get("id"))
        text = _shell_command(entry.record, cause)
        current = next(
            (row for row in _session_registry.load_registry()["sessions"] if row.get("id") == entry.record.get("id")),
            {},
        )
        if state.full_exit(current) or (
            entry.record.get("generation") and (entry.record["generation"] != current.get("generation"))
        ):
            echo(_line(_Entry(entry.record, "skipped", "full exit or changed generation blocks terminal restore")))
            continue
        # Seconds can pass between the plan and this write; a pane where a session has
        # started since is a live session, and typing into it would be read as its input.
        if entry.tty not in _idle_shell_ttys():
            echo(_line(_Entry(entry.record, "skipped", f"the pane on {entry.tty} is no longer an idle shell")))
            continue
        try:
            written = _write_into_pane(entry.tty, text)
        except Iterm2NotAnswering as exc:
            echo(f"stopped: {exc}; the sessions below stay in the registry")
            for remaining in entries[index:]:
                echo(f"{remaining.name}: not restored ({exc})")
            return 1
        if not written:
            echo(_line(_Entry(entry.record, "skipped", f"the pane on {entry.tty} no longer exists")))
            continue
        if cause:
            entry.detail += f"; cause={cause}"
        echo(_line(entry))
    for entry in not_placed + skipped + filtered + retained:
        echo(_line(entry))
    return 0
