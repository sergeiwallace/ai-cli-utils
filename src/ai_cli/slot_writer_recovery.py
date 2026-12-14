"""Shared slot-writer verification, tmux pane ownership probe, and orphan recovery.

Used by both :mod:`ai_cli.agy_session` and :mod:`ai_cli.codex_session` when checking
an existing slot record's recorded ``in_flight.writer``, and by :mod:`ai_cli.main`
before creating a new tmux session so a live writer hosted in another tmux session
is reattached instead of collided with.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shlex
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import launch_logging, output, tmux_binary
from .process_probe import ProcessProbe, StartTimeMatch, TerminalStatus, normalize_proc_start, probe_for

TMUX_ROUTES = frozenset({"local-tmux", "paired-host-tmux"})
DEFAULT_TERM_TIMEOUT_SECONDS = 5.0
DEFAULT_KILL_TIMEOUT_SECONDS = 2.0
POLL_INTERVAL_SECONDS = 0.05
_TMUX_PROBE_TIMEOUT_SECONDS = 5.0
_PANE_LIST_FORMAT = "#{session_name}\t#{pane_pid}"


@dataclass(frozen=True)
class TmuxPaneOwner:
    """A live tmux pane that hosts (directly or as an ancestor) a slot writer process."""

    session_name: str
    pane_pid: int
    socket: str | None = None
    pid: int = 0


@dataclass(frozen=True)
class TmuxOwnershipProbe:
    """Tri-state result of probing tmux servers for a process's owning pane."""

    status: Literal["owned", "not_owned", "unverifiable"]
    owner: TmuxPaneOwner | None = None
    detail: str = ""


def _is_posix() -> bool:
    return os.name == "posix"


def _tmux_socket_dir() -> Path | None:
    if not _is_posix() or not hasattr(os, "getuid"):
        return None
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    return Path(base) / f"tmux-{os.getuid()}"


def discover_tmux_sockets() -> list[str | None]:
    """Return ``[None, ...]`` covering the default tmux client target plus any extra ``ai-cli-*`` sockets."""
    if not _is_posix():
        return []
    sockets: list[str | None] = [None]
    seen_resolved: set[str] = set()
    env_tmux = os.environ.get("TMUX", "")
    env_socket = env_tmux.split(",", 1)[0].strip() if env_tmux else ""
    if env_socket:
        with contextlib.suppress(OSError):
            seen_resolved.add(str(Path(env_socket).resolve()))
    socket_dir = _tmux_socket_dir()
    if socket_dir is None or not socket_dir.is_dir():
        return sockets
    try:
        entries = sorted(socket_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return sockets
    for entry in entries:
        is_default_extra = bool(env_socket) and entry.name == "default"
        if not (is_default_extra or entry.name.startswith("ai-cli-")):
            continue
        try:
            st = entry.stat()
            resolved = str(entry.resolve())
        except OSError:
            continue
        if not stat.S_ISSOCK(st.st_mode) or resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        sockets.append(str(entry))
    return sockets


def _is_dead_tmux_socket_error(stderr: object) -> bool:
    if tmux_binary.is_no_server_error(stderr):
        return True
    text = tmux_binary.stderr_text(stderr).lower()
    return "error connecting" in text and "connection refused" in text


def probe_tmux_panes(socket_path: str | None = None) -> tuple[dict[int, str], bool]:
    """List ``{pane_pid: session_name}`` from one tmux server, returning ``(panes, probed_cleanly)``."""
    args = (["-S", socket_path] if socket_path else []) + ["list-panes", "-a", "-F", _PANE_LIST_FORMAT]
    try:
        argv = tmux_binary.argv(*args)
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=_TMUX_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, False
    if result.returncode != 0:
        return {}, _is_dead_tmux_socket_error(result.stderr)
    panes: dict[int, str] = {}
    for line in (result.stdout or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 2:
            return {}, False
        session_name, raw_pid = parts[0].strip(), parts[1].strip()
        if not session_name or not raw_pid.isascii() or not raw_pid.isdecimal():
            return {}, False
        pane_pid = int(raw_pid)
        if pane_pid <= 0:
            return {}, False
        panes[pane_pid] = session_name
    return panes, True


def find_tmux_owner_for_pid(pid: int, probe: ProcessProbe | None = None) -> TmuxOwnershipProbe:
    """Check whether ``pid`` is a live tmux pane process or a descendant of one."""
    if not _is_posix():
        return TmuxOwnershipProbe("unverifiable", detail="non-POSIX platform")
    try:
        if tmux_binary.which() is None:
            return TmuxOwnershipProbe("unverifiable", detail="tmux binary not found")
    except OSError:
        return TmuxOwnershipProbe("unverifiable", detail="tmux binary unavailable")
    active_probe = probe if probe is not None else probe_for()
    ancestors, complete = active_probe.ancestors(pid)
    lineage = [pid, *ancestors]
    all_clean = True
    for sock in discover_tmux_sockets():
        panes, clean = probe_tmux_panes(sock)
        if not clean:
            all_clean = False
        for candidate in lineage:
            session_name = panes.get(candidate)
            if session_name is not None:
                return TmuxOwnershipProbe(
                    "owned",
                    owner=TmuxPaneOwner(session_name=session_name, pane_pid=candidate, socket=sock, pid=pid),
                )
    if not all_clean:
        return TmuxOwnershipProbe("unverifiable", detail="tmux server probe failed")
    if not complete:
        return TmuxOwnershipProbe("unverifiable", detail="process ancestor chain unreadable")
    return TmuxOwnershipProbe("not_owned")


def _extract_writer_fields(launch: object) -> tuple[str, int, int | float] | None:
    if not isinstance(launch, dict):
        return None
    writer = launch.get("writer")
    if not isinstance(writer, dict):
        return None
    pid = writer.get("pid")
    start = normalize_proc_start(writer.get("start_time"))
    backend = writer.get("backend")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or not 0 < pid <= 0xFFFFFFFF
        or not isinstance(start, (int, float))
        or isinstance(start, bool)
        or not 0 < start < 2**64
        or not math.isfinite(start)
        or backend not in ("procfs", "psutil")
    ):
        return None
    return backend, pid, start


def find_live_writer_tmux_owner(record_path: Path, *, probe: ProcessProbe | None = None) -> TmuxPaneOwner | None:
    """Return the live tmux pane hosting ``record_path``'s recorded writer, or None."""
    if not _is_posix() or not record_path.is_file():
        return None
    try:
        doc = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    fields = _extract_writer_fields(doc.get("in_flight"))
    if fields is None:
        return None
    backend, pid, start = fields
    active_probe = probe if probe is not None else probe_for()
    if not active_probe.is_present(pid):
        return None
    current = active_probe.capture_identity(pid)
    if current is None or current.backend != backend:
        return None
    if active_probe.start_time_match(pid, start) is not StartTimeMatch.MATCH:
        return None
    ownership = find_tmux_owner_for_pid(pid, probe=active_probe)
    if ownership.status == "owned":
        return ownership.owner
    return None


def _writer_gone_or_reused(probe: ProcessProbe, pid: int, backend: str, start: int | float) -> bool:
    if probe.has_ended(pid):
        return True
    current = probe.capture_identity(pid)
    if current is None or current.backend != backend:
        return False
    match = probe.start_time_match(pid, start)
    return match is StartTimeMatch.UNPROVEN and current.marker != start


def _wait_for_writer_exit(
    probe: ProcessProbe,
    pid: int,
    backend: str,
    start: int | float,
    timeout: float,
) -> bool:
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        if _writer_gone_or_reused(probe, pid, backend, start):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_SECONDS)


def _signal_verified_writer(probe: ProcessProbe, pid: int, backend: str, start: int | float, sig: int) -> bool:
    """Send ``sig`` to ``pid`` only after confirming start-time identity matches; return False on permission error."""
    current = probe.capture_identity(pid)
    if current is None or current.backend != backend:
        return True
    if probe.start_time_match(pid, start) is not StartTimeMatch.MATCH:
        return True
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False
    return True


def _attach_hint(owner: TmuxPaneOwner) -> str:
    if owner.socket:
        return f"tmux -S {shlex.quote(owner.socket)} attach -t ={owner.session_name}"
    return f"tmux attach -t ={owner.session_name}"


def _manual_end_hint(probe: ProcessProbe, pid: int) -> str:
    hint = getattr(probe, "manual_end_hint", None)
    return str(hint(pid)) if callable(hint) else f"kill -TERM {pid}"


def check_or_recover_writer(
    launch: dict,
    *,
    writer: dict,
    pid: int,
    start: int | float,
    client_label: str,
    slot: str,
    error_cls: type[Exception],
    probe: ProcessProbe | None = None,
    term_timeout: float | None = None,
    kill_timeout: float | None = None,
) -> None:
    """Verify a slot's recorded writer, retiring a proven-orphaned tmux writer or failing closed."""
    active_probe = probe if probe is not None else probe_for()
    if not active_probe.is_present(pid):
        return
    current = active_probe.capture_identity(pid)
    if current is None or current.backend != writer["backend"]:
        raise error_cls(f"{client_label} writer identity unreadable or backend changed; launch refused")
    match = active_probe.start_time_match(pid, start)
    if match is not StartTimeMatch.MATCH:
        if match is not StartTimeMatch.UNPROVEN or current.marker == start:
            raise error_cls(f"{client_label} writer identity cannot be compared; launch refused")
        return

    if not _is_posix():
        raise error_cls(
            f"{client_label} writer is live (pid {pid}); slot collision refused. "
            f"Stop pid {pid} ({_manual_end_hint(active_probe, pid)}) before relaunching."
        )

    route = launch.get("route")
    if route not in TMUX_ROUTES:
        raise error_cls(
            f"{client_label} writer is live (pid {pid}, route {route!r}); slot collision refused. "
            f"Return to that terminal or stop pid {pid} ({_manual_end_hint(active_probe, pid)}) before relaunching."
        )

    if not hasattr(active_probe, "ancestors") or not hasattr(active_probe, "controlling_terminal"):
        raise error_cls(f"{client_label} writer is live (pid {pid}); slot collision refused.")

    my_pid = os.getpid()
    writer_ancestors, _ = active_probe.ancestors(pid)
    self_ancestors, _ = active_probe.ancestors(my_pid)
    if pid == my_pid or pid in self_ancestors or my_pid in writer_ancestors:
        raise error_cls(
            f"{client_label} writer is live (pid {pid}); slot collision refused. "
            "Exit the active session before relaunching."
        )

    ownership = find_tmux_owner_for_pid(pid, probe=active_probe)
    if ownership.status == "owned" and ownership.owner is not None:
        raise error_cls(
            f"{client_label} writer is live (pid {pid}) in tmux session '{ownership.owner.session_name}'; "
            f"slot collision refused. Attach with `{_attach_hint(ownership.owner)}`."
        )
    if ownership.status != "not_owned":
        raise error_cls(
            f"{client_label} writer is live (pid {pid}) and tmux ownership could not be verified "
            f"({ownership.detail}); slot collision refused. Inspect pid {pid} or stop it with "
            f"{_manual_end_hint(active_probe, pid)} before relaunching."
        )

    tty_info = active_probe.controlling_terminal(pid)
    if tty_info.status is TerminalStatus.PRESENT:
        raise error_cls(
            f"{client_label} writer is live (pid {pid}, terminal {tty_info.device}); slot collision refused. "
            f"Return to that terminal or stop pid {pid} ({_manual_end_hint(active_probe, pid)}) before relaunching."
        )
    if tty_info.status is not TerminalStatus.NONE:
        raise error_cls(
            f"{client_label} writer is live (pid {pid}) and its controlling terminal could not be verified; "
            f"slot collision refused. Inspect pid {pid} or stop it with {_manual_end_hint(active_probe, pid)} "
            "before relaunching."
        )

    grace_term = DEFAULT_TERM_TIMEOUT_SECONDS if term_timeout is None else term_timeout
    grace_kill = DEFAULT_KILL_TIMEOUT_SECONDS if kill_timeout is None else kill_timeout
    backend = str(writer["backend"])
    if not _signal_verified_writer(active_probe, pid, backend, start, signal.SIGTERM):
        raise error_cls(
            f"{client_label} orphaned writer (pid {pid}) could not be signaled with SIGTERM; "
            f"slot collision refused. Stop it manually with {_manual_end_hint(active_probe, pid)} and retry."
        )
    if active_probe.is_abandoned(pid) and hasattr(signal, "SIGCONT"):
        _signal_verified_writer(active_probe, pid, backend, start, signal.SIGCONT)

    signal_used = "SIGTERM"
    if not _wait_for_writer_exit(active_probe, pid, backend, start, grace_term):
        signal_used = "SIGTERM/SIGKILL"
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if not _signal_verified_writer(active_probe, pid, backend, start, sigkill):
            raise error_cls(
                f"{client_label} orphaned writer (pid {pid}) could not be signaled with SIGKILL; "
                f"slot collision refused. Stop it manually with {_manual_end_hint(active_probe, pid)} and retry."
            )
        _wait_for_writer_exit(active_probe, pid, backend, start, grace_kill)

    if not _writer_gone_or_reused(active_probe, pid, backend, start):
        raise error_cls(
            f"{client_label} orphaned writer (pid {pid}) did not exit after {signal_used}; "
            f"slot collision refused. Stop it manually with {_manual_end_hint(active_probe, pid)} and retry."
        )

    slot_label = f" slot {slot}" if slot else ""
    output.warning(
        output.Tag.SESSION,
        "session",
        f"{client_label}{slot_label}: retired orphaned writer pid {pid} "
        f"(no live tmux pane or controlling terminal) via {signal_used}; resuming saved session.",
    )


@contextlib.contextmanager
def trampoline_launch_log() -> Iterator[Callable[[], None]]:
    """Attach the active launch log for a slot trampoline and strip the env var before exec."""
    log_path = os.environ.pop(launch_logging.LAUNCH_LOG_ENV, "")
    launch_log = launch_logging.open_launch_log(log_path) if log_path else None
    previous_sink = output.attach_file_sink(launch_log.write_line) if launch_log is not None else None
    closed = False

    def close_log() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        output.flush_sinks()
        if launch_log is not None:
            output.attach_file_sink(previous_sink)
            launch_log.close()

    try:
        yield close_log
    finally:
        close_log()
