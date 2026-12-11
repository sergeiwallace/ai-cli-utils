"""Attaching to a running tmux session, and telling an agy session from a legacy gemini one."""

import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import NoReturn

from .. import config as _config
from .. import output as _out
from .. import tmux_binary
from ..output import Tag
from ..session_launch import agy_once as _agy_once
from ..session_launch import claude_resume as _claude_resume
from ..session_launch import terminal as _terminal

_G_CLIENT_EXEC_EXTS = (".exe", ".cmd", ".bat", ".ps1", ".com")


_G_PANE_QUERY_FORMAT = f"#{{{_agy_once._TMUX_CLIENT_OPTION}}}\t#{{pane_current_command}}"


_G_ALL_PANES_QUERY_FORMAT = f"#{{session_name}}\t{_G_PANE_QUERY_FORMAT}"


def _classify_g_command_name(token: str) -> str | None:
    cleaned = token.strip().strip("\"'")
    if not cleaned:
        return None
    base = re.split(r"[/\\]", cleaned)[-1].lower()
    for ext in _G_CLIENT_EXEC_EXTS:
        if base.endswith(ext) and len(base) > len(ext):
            base = base[: -len(ext)]
            break
    if base in ("agy", "antigravity"):
        return "agy"
    if base == "gemini":
        return "gemini"
    return None


def _decode_tmux_stdout(raw_out: bytes | str | None) -> str | None:
    if isinstance(raw_out, bytes):
        return raw_out.decode("utf-8", errors="replace")
    if isinstance(raw_out, str):
        return raw_out
    return None


def _client_from_pane_rows(rows: Sequence[tuple[str, str]]) -> str | None:
    found: set[str] = set()
    for marker, current_cmd in rows:
        if marker:
            return marker if marker in ("agy", "gemini") else None
        client = _classify_g_command_name(current_cmd)
        if client is not None:
            found.add(client)
    return next(iter(found)) if len(found) == 1 else None


def _probe_g_session_client_from_tmux(session_name: str, *, socket: str | None = None) -> str | None:
    """Fallback client detection for a live ``g-`` tmux session lacking metadata files."""
    try:
        res = subprocess.run(
            tmux_binary.argv_for_socket(
                socket, "list-panes", "-s", "-t", f"={session_name}:", "-F", _G_PANE_QUERY_FORMAT
            ),
            capture_output=True,
            text=False,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    stdout = _decode_tmux_stdout(res.stdout)
    if stdout is None:
        return None

    rows: list[tuple[str, str]] = []
    for line in stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        rows.append((parts[0], parts[1]))
    return _client_from_pane_rows(rows)


def _probe_all_g_session_clients_from_tmux(sockets: Sequence[str] | None = None) -> dict[str, str | None]:
    """Batch-probe live ``g-`` tmux sessions across sockets in one ``list-panes -a`` call per socket."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    for sock in sockets or (tmux_binary.DEFAULT_SOCKET,):
        try:
            res = subprocess.run(
                tmux_binary.argv_for_socket(sock, "list-panes", "-a", "-F", _G_ALL_PANES_QUERY_FORMAT),
                capture_output=True,
                text=False,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode != 0:
            continue
        stdout = _decode_tmux_stdout(res.stdout)
        if stdout is None:
            continue
        for line in stdout.splitlines():
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) != 3 or not parts[0].startswith("g-"):
                continue
            grouped.setdefault(parts[0], []).append((parts[1], parts[2]))
    return {name: _client_from_pane_rows(rows) for name, rows in grouped.items()}


def _g_session_client_from_files(session_name: str) -> str | None:
    state = _config.get_xdg_state_home()
    if (state / "sessions" / f"{session_name}.agy.json").is_file():
        return "agy"
    meta_path = state / f"session-meta-{session_name}.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if isinstance(meta, dict):
            if meta.get("agy_cmd"):
                return "agy"
            if meta.get("engine") == "g":
                return "gemini"
    return None


def _g_session_client(
    session_name: str,
    *,
    live_pane_clients: Mapping[str, str | None] | None = None,
    socket: str | None = None,
) -> str | None:
    """Identify whether a ``g-`` tmux session belongs to Antigravity (``agy``) or legacy ``gemini``."""
    if not session_name.startswith("g-"):
        return None
    from_files = _g_session_client_from_files(session_name)
    if from_files is not None:
        return from_files
    if live_pane_clients is not None:
        return live_pane_clients.get(session_name)
    return _probe_g_session_client_from_tmux(session_name, socket=socket)


def _do_attach(session_name: str) -> NoReturn:
    tmux_target = f"={session_name}" if session_name.startswith("g-") else session_name
    matched_sockets: list[str] = []
    first_error: tuple[str, int, object] | None = None
    for sock in tmux_binary.discover_sockets():
        try:
            argv = tmux_binary.argv_for_socket(sock, "has-session", "-t", tmux_target)
        except tmux_binary.TmuxBinaryMissing as exc:
            _out.emit(Tag.ATTACH, "attach", str(exc), err=True)
            sys.exit(1)
        try:
            check = subprocess.run(argv, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            _out.emit(Tag.ATTACH, "attach", f"tmux executable not found: {argv[0]}", err=True)
            sys.exit(1)
        if check.returncode == 0:
            matched_sockets.append(sock)
            continue
        stderr = getattr(check, "stderr", None)
        if not (check.returncode == 1 and tmux_binary.is_session_absent_error(stderr)) and first_error is None:
            first_error = (argv[0], check.returncode, stderr)
    if len(matched_sockets) > 1:
        names = ", ".join(matched_sockets)
        _out.emit(
            Tag.ATTACH,
            "attach",
            f"Session '{session_name}' exists on multiple tmux sockets ({names}). "
            f"Attach explicitly with: tmux -L <socket> attach-session -t {tmux_target}",
            err=True,
        )
        sys.exit(1)
    if not matched_sockets:
        if first_error is not None:
            err_bin, err_code, err_stderr = first_error
            detail = tmux_binary.stderr_text(err_stderr) or f"exit status {err_code}"
            resolved = tmux_binary.which() or err_bin
            _out.emit(
                Tag.ATTACH,
                "attach",
                f"tmux ({resolved}) failed while checking '{session_name}': {detail}. "
                "If another tmux build started the running server, set [tmux] binary in config.toml.",
                err=True,
            )
            sys.exit(1)
        _out.emit(Tag.ATTACH, "attach", f"No tmux session named '{session_name}'", err=True)
        sys.exit(1)
    target_socket = None if matched_sockets[0] == tmux_binary.DEFAULT_SOCKET else matched_sockets[0]
    client = _g_session_client(session_name, socket=target_socket) if target_socket else _g_session_client(session_name)
    if client == "agy":
        _out.emit(Tag.ATTACH, "attach", f"Attaching to {session_name} [agy]")
    elif client == "gemini":
        _out.emit(Tag.ATTACH, "attach", f"Attaching to {session_name} [legacy gemini]")
    if target_socket:
        _claude_resume._resume_suspended_panes(session_name, socket=target_socket)
        _terminal._attach_terminal(tmux_target, socket=target_socket)
    else:
        _claude_resume._resume_suspended_panes(session_name)
        _terminal._attach_terminal(tmux_target)
