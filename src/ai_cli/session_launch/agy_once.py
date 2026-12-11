"""Create the marked tmux session an agy single-run launch prints into."""

import contextlib
import secrets
import subprocess
import sys
from collections.abc import Callable

from .. import agy_session as _agy_session
from .. import session_registry as _session_registry
from .. import tmux_binary
from .. import tmux_ownership as _tmux_ownership
from ..launch_reporter import LaunchReporter

_TMUX_CLIENT_OPTION = "@ai_cli_client"


def _verify_live_agy_tmux_session(session_name: str, *, socket: str | None = None) -> str | None:
    """Verify a live ``g-`` tmux session carries the authoritative ``@ai_cli_client agy`` marker.

    Trusts only the tmux session option written by ``ai g`` at creation time; refuses when
    the query fails, when the marker is missing (including pre-marker sessions), or when it
    names another client.
    """
    try:
        res = subprocess.run(
            tmux_binary.argv_for_socket(socket, "show-options", "-t", f"={session_name}:", "-v", _TMUX_CLIENT_OPTION),
            capture_output=True,
            text=False,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return (
            f"cannot attach to {session_name} with ai g: failed to read tmux {_TMUX_CLIENT_OPTION} marker. "
            f"Relaunch with `ai g` or inspect with `ai attach {session_name}`."
        )
    raw_out = res.stdout
    if isinstance(raw_out, bytes):
        if sys.platform == "win32":
            # Platform-specific Windows psmux emits CRLF line endings.
            trimmed = (
                raw_out[:-2] if raw_out.endswith(b"\r\n") else (raw_out[:-1] if raw_out.endswith(b"\n") else raw_out)
            )
        else:
            trimmed = raw_out[:-1] if raw_out.endswith(b"\n") else raw_out
        marker = trimmed.decode("utf-8", errors="replace") if res.returncode == 0 else ""
    else:
        trimmed_str = raw_out[:-1] if raw_out.endswith("\n") else raw_out
        marker = trimmed_str if res.returncode == 0 else ""
    if marker == "agy":
        return None
    if marker:
        return (
            f"cannot attach to {session_name} with ai g: tmux session marker {_TMUX_CLIENT_OPTION} is {marker!r}, "
            f"not 'agy'. Relaunch with `ai g` or inspect with `ai attach {session_name}`."
        )
    return (
        f"cannot attach to {session_name} with ai g: tmux session is missing the {_TMUX_CLIENT_OPTION}=agy marker. "
        f"Relaunch with `ai g` or inspect with `ai attach {session_name}`."
    )


def _is_agy_replay_command(command: list[str]) -> bool:
    """Return True only when a saved bare replay recipe's launcher prefix runs ``python -m ai_cli.agy_session launch``."""
    return _agy_session.is_agy_replay_command(command)


_TMUX_ONCE_SETUP_TIMEOUT_SECONDS = 10.0


def _cleanup_failed_agy_once_session(
    session_name: str,
    *,
    created_session_id: str | None,
    generation: str | None,
    identity: _tmux_ownership.TmuxSessionIdentity | None,
    socket: str | None = None,
) -> None:
    """Tear down an unstarted one-shot placeholder session without touching unrelated sessions."""
    tmux_cmd = tmux_binary.command(socket=socket) if socket else None
    if identity is not None:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if tmux_cmd:
                _tmux_ownership.kill_owned_tmux_session(identity, tmux_command=tmux_cmd)
            else:
                _tmux_ownership.kill_owned_tmux_session(identity)
        return
    if created_session_id is not None:
        if generation is not None:
            provisional = _tmux_ownership.TmuxSessionIdentity(created_session_id, session_name, generation)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                killed_provisional = (
                    _tmux_ownership.kill_owned_tmux_session(provisional, tmux_command=tmux_cmd)
                    if tmux_cmd
                    else _tmux_ownership.kill_owned_tmux_session(provisional)
                )
                if killed_provisional:
                    return
        if tmux_cmd:
            _tmux_ownership.kill_unmarked_tmux_placeholder(
                created_session_id,
                session_name,
                tmux_command=tmux_cmd,
                timeout=_TMUX_ONCE_SETUP_TIMEOUT_SECONDS,
            )
        else:
            _tmux_ownership.kill_unmarked_tmux_placeholder(
                created_session_id,
                session_name,
                timeout=_TMUX_ONCE_SETUP_TIMEOUT_SECONDS,
            )
        return
    # new-session -d -s <session_name> just returned 0 (so the name did not exist before),
    # but tmux returned an unexpanded or unusable session id.
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            tmux_binary.argv_for_socket(socket, "kill-session", "-t", f"={session_name}"),
            capture_output=True,
            check=False,
            timeout=_TMUX_ONCE_SETUP_TIMEOUT_SECONDS,
        )


def _recorded_single_run_exit_status(session_name: str) -> int | None:
    """Return the exit status recorded by ``sessions _run`` for this launch of ``session_name``."""
    try:
        doc = _session_registry.load_registry()
    except Exception:
        return None
    for record in doc.get("sessions", ()):
        if record.get("kind") != "local" or record.get("name") != session_name:
            continue
        if record.get("run_state") != "exited":
            continue
        exit_info = record.get("supervisor_exit") or record.get("exit")
        if not isinstance(exit_info, dict):
            continue
        launched_at = record.get("launched_at")
        exit_at = exit_info.get("at")
        if isinstance(launched_at, str) and launched_at and (not isinstance(exit_at, str) or exit_at < launched_at):
            continue
        evidence = exit_info.get("evidence")
        if isinstance(evidence, dict) and evidence.get("source") == "single-run":
            status = evidence.get("status")
            if isinstance(status, int) and not isinstance(status, bool):
                return status
    return None


def _handle_once_session_exited_before_attach(
    session_id: str,
    launch_log_path: str | None,
    reporter: LaunchReporter,
) -> None:
    """Report cleanly when a fast-exiting one-shot tmux session ends before attach-session."""
    status = _recorded_single_run_exit_status(session_id)
    log_suffix = f" (see {launch_log_path})" if launch_log_path else ""
    if status == 0:
        reporter.phase("session").outcome(f"one-shot session '{session_id}' finished before attach{log_suffix}")
        return
    if status is not None:
        reporter.error(
            "session",
            f"one-shot session '{session_id}' exited with status {status} before attach{log_suffix}",
        )
        exit_code = status if status > 0 else (128 - status if status < 0 else 1)
        sys.exit(exit_code)
    reporter.error(
        "session",
        f"one-shot session '{session_id}' exited before attach{log_suffix}",
    )
    sys.exit(1)


def _create_marked_agy_once_session(
    session_id: str,
    tmux_env_flags: list[str],
    session_shell: str,
    pane_command: str,
    *,
    pre_respawn: Callable[[_tmux_ownership.TmuxSessionIdentity], None] | None = None,
    socket: str | None = None,
) -> _tmux_ownership.TmuxSessionIdentity:
    """Create a detached one-shot ``ai g`` tmux session with ownership-fenced ``@ai_cli_client agy`` before startup."""
    tmux_cmd = tmux_binary.command(socket=socket) if socket else None
    try:
        result = subprocess.run(
            tmux_binary.argv_for_socket(
                socket,
                "new-session",
                "-d",
                "-P",
                "-F",
                "#{session_id}",
                "-s",
                session_id,
                *tmux_env_flags,
                "--",
                session_shell,
                "-c",
                "sleep 60",
            ),
            capture_output=True,
            text=True,
            check=False,
            timeout=_TMUX_ONCE_SETUP_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            result = subprocess.run(
                tmux_binary.argv_for_socket(
                    socket,
                    "new-session",
                    "-d",
                    "-P",
                    "-F",
                    "#{session_id}",
                    "-s",
                    session_id,
                    *tmux_env_flags,
                    session_shell,
                    "-c",
                    "sleep 60",
                ),
                capture_output=True,
                text=True,
                check=False,
                timeout=_TMUX_ONCE_SETUP_TIMEOUT_SECONDS,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"could not create one-shot tmux session '{session_id}': {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"could not create one-shot tmux session '{session_id}'")

    created_session_id: str | None = None
    generation: str | None = None
    identity: _tmux_ownership.TmuxSessionIdentity | None = None
    started = False
    try:
        id_status, candidate_id = _tmux_ownership.classify_new_session_output(
            result.stdout if isinstance(result.stdout, str) else ""
        )
        if id_status != "ok":
            raise RuntimeError(f"failed to establish ownership of tmux session '{session_id}'")
        created_session_id = candidate_id
        generation = secrets.token_urlsafe(32)
        gen_marked = subprocess.run(
            tmux_binary.argv_for_socket(
                socket, "set-option", "-t", created_session_id, "@ai_cli_session_generation", generation
            ),
            capture_output=True,
            check=False,
            timeout=_TMUX_ONCE_SETUP_TIMEOUT_SECONDS,
        )
        if gen_marked.returncode != 0:
            raise RuntimeError(f"failed to establish ownership of tmux session '{session_id}'")
        identity = (
            _tmux_ownership.capture_tmux_session_identity(
                created_session_id, expected_generation=generation, tmux_command=tmux_cmd
            )
            if tmux_cmd
            else _tmux_ownership.capture_tmux_session_identity(created_session_id, expected_generation=generation)
        )
        if identity is None:
            raise RuntimeError(f"failed to establish ownership of tmux session '{session_id}'")
        marked_client = (
            _tmux_ownership.set_owned_tmux_option(identity, _TMUX_CLIENT_OPTION, "agy", tmux_command=tmux_cmd)
            if tmux_cmd
            else _tmux_ownership.set_owned_tmux_option(identity, _TMUX_CLIENT_OPTION, "agy")
        )
        if not marked_client:
            raise RuntimeError(f"failed to mark tmux session '{session_id}' as Antigravity (agy)")
        if pre_respawn is not None:
            pre_respawn(identity)
        respawned = (
            _tmux_ownership.respawn_owned_tmux_pane(
                identity, (session_shell, "-c", pane_command), tmux_command=tmux_cmd
            )
            if tmux_cmd
            else _tmux_ownership.respawn_owned_tmux_pane(identity, (session_shell, "-c", pane_command))
        )
        if not respawned:
            raise RuntimeError(f"failed to start Antigravity one-shot session in tmux session '{session_id}'")
        started = True
        return identity
    except BaseException as exc:
        if not started:
            _cleanup_failed_agy_once_session(
                session_id,
                created_session_id=created_session_id,
                generation=generation,
                identity=identity,
                socket=socket,
            )
        if isinstance(exc, (OSError, subprocess.SubprocessError)):
            raise RuntimeError(f"failed to initialize one-shot tmux session '{session_id}': {exc}") from exc
        raise
