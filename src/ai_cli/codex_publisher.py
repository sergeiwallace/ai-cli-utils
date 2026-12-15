"""The launcher side of the Codex notification publisher.

A supervised ``ai cx`` session calls an external publisher, configured as
``[codex.publisher] command``, through synchronous phases so another tool can deliver
notices into the session's Codex thread. Two pieces run here:

- :func:`attach`, in the ``codex_session launch`` trampoline before it execs the TUI: it
  calls ``begin``, starts ``codex app-server`` as the trampoline's own child (so the hooks
  it runs descend from the launch the slot record names), proves it with ``running``, and
  returns the TUI's attach arguments.
- :func:`monitor`, a child of the session script started beside the launch: it enrolls the
  thread, refreshes it, and calls ``finish`` and stops the engine when the script ends it.

The trampoline tells the monitor what it attached through a small per-launch handoff file.

Design: docs/designs/codex-notification-publisher.md.

Depends on: config.py, output.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import portalocker

from . import config as _config
from . import configured_command
from . import output as _out
from .atomic_file import replace_file
from .codex_session import ATTACHED_ENV, LAUNCH_TOKEN_ENV, SLOT_RECORD_ENV, enroll_attached_thread
from .git_repair import _git_env
from .internal_actions import internal_usage
from .output import Tag

SCHEMA_VERSION = 1
MAX_REQUEST_BYTES = 16384
MAX_RESPONSE_BYTES = 65536
RESPONSE_KEYS = frozenset({"schemaVersion", "phase", "status", "reason", "possiblyPersisted", "recordId", "socketPath"})
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_LAUNCH = re.compile(r"([1-9][0-9]*):([A-Za-z0-9-]{1,64})")
HEARTBEAT_SECONDS = 30
"""The session heartbeat's interval; the monitor ticks at it, or at refresh_seconds when shorter."""
NOTICE = "Codex notifications are unavailable for this session"
_POLL_SECONDS = 0.2
_ENROLL_POLL_SECONDS = 1.0
_RETRY_DELAYS = (1, 2, 4)
_PENDING_REASONS = {
    "begin": ("registry-busy",),
    "enroll": ("thread-not-loaded",),
    "refresh": ("thread-not-loaded", "registry-busy"),
}
_ENGINE_STOP_SECONDS = 5.0
_STATE_RETENTION_SECONDS = 7 * 86400


@dataclass(frozen=True)
class Settings:
    command: tuple[str, ...]
    timeout_ms: int
    refresh_seconds: int
    enroll_window_seconds: int
    remote_flag: str
    lease_seconds: int | None = None


@dataclass(frozen=True)
class PhaseResult:
    """``outcome``: accepted, pending, unavailable, invalid, uncertain, not-started or interrupted."""

    outcome: str
    reason: str
    response: dict | None = None


def load_settings(*, report: bool) -> Settings | None:
    """The publisher settings read now, or ``None`` when it is off or its config is invalid."""
    try:
        section = _config.read_codex_publisher_config(_config.load_config(read_only=True))
    except ValueError as exc:
        if report:
            _out.warning(Tag.CONFIG, "load", f"{exc}; Codex notifications are off for this launch")
        return None
    if not section["command"]:
        return None
    lease = section.get("lease_seconds")
    refresh = section["refresh_seconds"]
    timeout = section["timeout_ms"]
    if lease is not None:
        refresh = min(refresh, 10, lease // 3)
    return Settings(
        tuple(section["command"]),
        timeout,
        refresh,
        section["enroll_window_seconds"],
        section["remote_flag"],
        lease,
    )


def _reject_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON the publisher may send")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _parse_response(raw: bytes, phase: str) -> dict | None:
    """The one response object on stdout when it has exactly the fixed keys, else ``None``."""
    if len(raw) > MAX_RESPONSE_BYTES:
        return None
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_reject_constant)
    except ValueError:
        return None
    if not isinstance(value, dict) or set(value) != RESPONSE_KEYS:
        return None
    version = value["schemaVersion"]
    if type(version) is not int or version != SCHEMA_VERSION or value["phase"] != phase:
        return None
    status = value["status"]
    if status not in ("accepted", "unavailable", "pending") or not isinstance(value["reason"], str):
        return None
    if not isinstance(value["possiblyPersisted"], bool):
        return None
    record_id, socket_path = value["recordId"], value["socketPath"]
    if record_id is not None and not (isinstance(record_id, str) and _UUID.fullmatch(record_id)):
        return None
    if socket_path is not None and not (isinstance(socket_path, str) and Path(socket_path).is_absolute()):
        return None
    return value


def _kill_group(child: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    for stream in (child.stdin, child.stdout, child.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _record_diagnostics(phase: str, stderr: bytes) -> None:
    for line in stderr.decode("utf-8", "replace").splitlines()[:20]:
        if line.strip():
            _out.emit(Tag.SESSION, "notify", f"publisher {phase}: {line}", err=True, terminal=False)


def run_phase(
    settings: Settings, phase: str, request: dict, *, cancelled: Callable[[], bool] | None = None
) -> PhaseResult:
    """Run ``<command> <phase>`` with ``request`` on stdin, bounded by ``timeout_ms``.

    The child leads its own process group, so a timeout or cancellation kills it and
    anything it started, and the launcher reaps it. A timeout or unreadable answer leaves
    the outcome uncertain.
    """
    payload = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_REQUEST_BYTES:
        return PhaseResult("invalid", f"the {phase} request is over {MAX_REQUEST_BYTES} bytes")
    try:
        child = subprocess.Popen(
            configured_command.resolve([*settings.command, phase]),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return PhaseResult("not-started", f"the publisher could not be started ({exc.strerror or exc})")
    timeout_ms = settings.timeout_ms
    if phase == "refresh" and settings.lease_seconds is not None:
        timeout_ms = min(timeout_ms, 15000, settings.lease_seconds * 1000 // 3)
    deadline = time.monotonic() + timeout_ms / 1000
    pending_input: bytes | None = payload
    while True:
        if cancelled is not None and cancelled():
            _kill_group(child)
            return PhaseResult("interrupted", f"the publisher's {phase} was interrupted by shutdown")
        remaining = max(0.0, deadline - time.monotonic())
        try:
            stdout, stderr = child.communicate(
                pending_input, timeout=remaining if cancelled is None else min(_POLL_SECONDS, remaining)
            )
            break
        except subprocess.TimeoutExpired:
            if cancelled is None or time.monotonic() >= deadline:
                _kill_group(child)
                return PhaseResult("uncertain", f"the publisher's {phase} did not answer within {timeout_ms} ms")
            pending_input = None
    _record_diagnostics(phase, stderr)
    response = _parse_response(stdout, phase)
    if response is None:
        return PhaseResult("uncertain", f"the publisher's {phase} answer could not be read")
    status, reason, code = response["status"], response["reason"], child.returncode
    if code == 0 and status == "accepted":
        return PhaseResult("accepted", reason, response)
    if code == 2 and status != "pending":
        return PhaseResult("invalid", reason, response)
    if (
        code == 3
        and status == "pending"
        and reason in _PENDING_REASONS.get(phase, ())
        and (
            phase != "begin"
            or (not response["possiblyPersisted"] and response["recordId"] is None and response["socketPath"] is None)
        )
    ):
        return PhaseResult("pending", reason, response)
    if code == 3 and status == "unavailable":
        return PhaseResult("unavailable", reason, response)
    return PhaseResult("uncertain", reason or f"exit {code}", response)


def _state_dir() -> Path:
    return _config.get_xdg_state_home() / "codex-publisher"


def _state_path(tmux_session: str, generation: str) -> Path:
    digest = hashlib.sha256(f"{tmux_session}\0{generation}".encode()).hexdigest()[:32]
    return _state_dir() / f"{digest}.json"


def _handoff_path(launch_id: str) -> Path:
    return _state_dir() / f"launch-{launch_id}.json"


def _load_json(path: Path) -> dict | None:
    with contextlib.suppress(OSError, ValueError):
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return loaded
    return None


def _load_state(path: Path) -> dict:
    state = {"notice": False, "closed": False, "record": None, "begin_failures": 0, "begin_retry_at": 0}
    loaded = _load_json(path) or {}
    state |= {key: loaded[key] for key in state if key in loaded}
    return state


def _save_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(f".{os.getpid()}.tmp")
    scratch.write_text(json.dumps(value), encoding="utf-8")
    replace_file(scratch, path)


def _prune_states(keep: Path) -> None:
    cutoff = time.time() - _STATE_RETENTION_SECONDS
    with contextlib.suppress(OSError):
        for entry in _state_dir().glob("*.json"):
            with contextlib.suppress(OSError):
                if entry != keep and entry.stat().st_mtime < cutoff:
                    entry.unlink()


def _notice(path: Path, state: dict, detail: str) -> None:
    """Say once per run generation that notifications are unavailable."""
    if state["notice"]:
        return
    state["notice"] = True
    _save_json(path, state)
    _out.warning(Tag.SESSION, "notify", f"{NOTICE}: {detail}. The session keeps running.")


def _defect(phase: str) -> str:
    return f"the publisher refused the launcher's {phase} request as invalid, a launcher defect; please report it"


def _refusal(phase: str, result: PhaseResult) -> str:
    return _defect(phase) if result.outcome == "invalid" and result.response else result.reason


def _finish(settings: Settings, path: Path, state: dict) -> None:
    """Call finish once for the live record, if there is one."""
    record = state.get("record")
    if not record:
        return
    state["record"] = None
    _save_json(path, state)
    result = run_phase(settings, "finish", {"schemaVersion": SCHEMA_VERSION, "recordId": record["recordId"]})
    if result.outcome != "accepted":
        _out.emit(Tag.SESSION, "notify", f"publisher finish: {result.reason}", err=True, terminal=False)


def _git_roots(cwd: str) -> tuple[str, str]:
    def ask(*args: str) -> str:
        try:
            done = subprocess.run(
                ["git", "-C", cwd, "rev-parse", *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                env=_git_env(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""

    worktree_root = ask("--show-toplevel") or cwd
    common = ask("--path-format=absolute", "--git-common-dir")
    repo_root = str(Path(common).parent) if common else worktree_root
    return worktree_root, repo_root


def _process_token(pid: int) -> float | None:
    """The process's birth time while it is alive; ``None`` once it is gone or a zombie."""
    import psutil

    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        return process.create_time()
    except (psutil.Error, OSError):
        return None


def _same_process(pid: int, token: float | None) -> bool:
    return token is not None and _process_token(pid) == token


def _stop_process(pid: int, token: float | None) -> None:
    """SIGTERM the engine, then SIGKILL it if it outlives the grace period; never another process."""
    if not _same_process(pid, token):
        return
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + _ENGINE_STOP_SECONDS
    while _same_process(pid, token) and time.monotonic() < deadline:
        time.sleep(0.05)
    if _same_process(pid, token):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _stop_child(engine: subprocess.Popen) -> None:
    if engine.poll() is None:
        engine.terminate()
        try:
            engine.wait(timeout=_ENGINE_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            engine.kill()
            engine.wait()


def _socket_answers(socket_path: str, engine: subprocess.Popen, timeout_ms: int) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline and engine.poll() is None:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(socket_path)
        except OSError:
            time.sleep(0.05)
        else:
            return True
        finally:
            probe.close()
    return False


def _begin(settings: Settings, path: Path, state: dict, generation: str, request: dict) -> dict | None:
    """The accepted record (``recordId``, ``socketPath``), or ``None`` after handling a refusal."""
    result = run_phase(settings, "begin", request)
    if result.outcome == "accepted" and result.response:
        record_id, socket_path = result.response["recordId"], result.response["socketPath"]
        if record_id and socket_path:
            state.update(record={"recordId": record_id, "socketPath": socket_path}, begin_failures=0, begin_retry_at=0)
            _save_json(path, state)
            return state["record"]
        result = PhaseResult("uncertain", "the publisher accepted begin without a record or socket")
    if result.outcome == "unavailable" and (
        result.response is None or result.response["possiblyPersisted"] or result.response["recordId"] is not None
    ):
        result = PhaseResult("uncertain", result.reason)
    if result.outcome == "uncertain":
        reconcile = run_phase(
            settings,
            "reconcile",
            {
                "schemaVersion": SCHEMA_VERSION,
                "launcherRunGeneration": generation,
                "wrapperPid": request["wrapperPid"],
            },
        )
        if reconcile.outcome != "accepted":
            _out.emit(Tag.SESSION, "notify", f"publisher reconcile: {reconcile.reason}", err=True, terminal=False)
    if result.outcome in {"pending", "uncertain", "not-started"}:
        failures = min(state["begin_failures"] + 1, len(_RETRY_DELAYS))
        state.update(begin_failures=failures, begin_retry_at=time.monotonic() + _RETRY_DELAYS[failures - 1])
    else:
        state.update(closed=result.outcome == "invalid", begin_failures=0, begin_retry_at=0)
    _save_json(path, state)
    _notice(path, state, _refusal("begin", result))
    return None


def attach(
    launch: str,
    tmux_session: str,
    ai_name: str,
    hook_config: str,
    server_config: Sequence[str] = (),
) -> list[str] | None:
    """The TUI's attach arguments once the publisher accepts this launch, else ``None``.

    ``launch`` is the session script's ``<wrapper pid>:<launch id>``. Run by the trampoline
    before it execs the TUI: begin, then the engine as this process's own child, then
    running. Every refusal or failure returns ``None``, and the TUI launches as before.
    """
    if sys.platform == "win32":
        return None
    parsed = _LAUNCH.fullmatch(launch)
    if parsed is None:
        return None
    settings = load_settings(report=True)
    if settings is None:
        return None
    wrapper_pid, launch_id = int(parsed[1]), parsed[2]
    handoff = _handoff_path(launch_id)
    generation = os.environ.get("AI_CLI_RUN_GENERATION", "")
    path = _state_path(tmux_session, generation)
    state = _load_state(path)
    if not generation or state["closed"] or time.monotonic() < state["begin_retry_at"]:
        _save_json(handoff, {"attached": False})
        return None
    _prune_states(path)
    cwd = str(Path.cwd())
    worktree_root, repo_root = _git_roots(cwd)
    in_tmux = bool(os.environ.get("TMUX"))
    request = {
        "schemaVersion": SCHEMA_VERSION,
        "sessionName": ai_name,
        "launcherRunGeneration": generation,
        "wrapperPid": wrapper_pid,
        "worktreeRoot": worktree_root,
        "cwd": cwd,
        "repoRoot": repo_root,
        "tmuxSession": tmux_session if in_tmux else "",
        "paneId": os.environ.get("TMUX_PANE", "") if in_tmux else "",
    }
    record = _begin(settings, path, state, generation, request)
    if record is None:
        _save_json(handoff, {"attached": False})
        return None
    socket_path = record["socketPath"]
    try:
        engine = subprocess.Popen(
            ["codex", "-c", hook_config, *server_config, "app-server", "--listen", f"unix://{socket_path}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, ATTACHED_ENV: "1"},
        )
    except OSError as exc:
        _finish(settings, path, state)
        _notice(path, state, f"the Codex app-server could not be started ({exc.strerror or exc})")
        _save_json(handoff, {"attached": False})
        return None
    if not _socket_answers(socket_path, engine, settings.timeout_ms):
        result = PhaseResult("unavailable", f"the Codex app-server did not answer within {settings.timeout_ms} ms")
    else:
        result = run_phase(
            settings,
            "running",
            {"schemaVersion": SCHEMA_VERSION, "recordId": record["recordId"], "enginePid": engine.pid},
        )
    if result.outcome != "accepted":
        _finish(settings, path, state)
        _stop_child(engine)
        _notice(path, state, _refusal("running", result))
        _save_json(handoff, {"attached": False})
        return None
    _save_json(
        handoff,
        {
            "attached": True,
            "recordId": record["recordId"],
            "enginePid": engine.pid,
            "engineStart": _process_token(engine.pid),
            "socketPath": socket_path,
            "slotRecord": os.environ.get(SLOT_RECORD_ENV),
            "slotLaunch": hashlib.sha256(os.environ.get(LAUNCH_TOKEN_ENV, "").encode()).hexdigest(),
        },
    )
    return [settings.remote_flag, f"unix://{socket_path}"]


def _read_handoff(path: Path) -> dict | None:
    handoff = _load_json(path)
    if handoff is not None:
        with contextlib.suppress(OSError):
            path.unlink()
    return handoff


async def _loaded_thread(socket_path: str, timeout_ms: int) -> str:
    """Read a singleton, unpaginated loaded-thread list from the private app-server."""
    from tornado.netutil import Resolver
    from tornado.websocket import websocket_connect

    class UnixResolver(Resolver):
        async def resolve(self, host, port, family=socket.AF_UNSPEC):
            return [(socket.AF_UNIX, socket_path)]

    async with asyncio.timeout(timeout_ms / 1000):
        connection = await websocket_connect(
            "ws://localhost/", resolver=UnixResolver(), max_message_size=MAX_RESPONSE_BYTES
        )

        async def request(request_id: int, method: str, params: dict) -> dict:
            await connection.write_message({"id": request_id, "method": method, "params": params})
            while (raw := await connection.read_message()) is not None:
                reply = json.loads(raw, object_pairs_hook=_unique_keys, parse_constant=_reject_constant)
                if isinstance(reply, dict) and type(reply.get("id")) is int and reply["id"] == request_id:
                    if "error" not in reply and isinstance(reply.get("result"), dict):
                        return reply["result"]
                    break
            raise ValueError("Codex app-server request refused")

        try:
            await request(
                1,
                "initialize",
                {"clientInfo": {"name": "ai-cli-utils", "version": "1"}, "capabilities": {"experimentalApi": True}},
            )
            await connection.write_message({"method": "initialized"})
            result = await request(2, "thread/loaded/list", {"limit": 2})
        finally:
            connection.close()

    threads = result.get("data")
    if not isinstance(threads, list) or len(threads) != 1 or result.get("nextCursor") is not None:
        raise ValueError("Codex loaded thread identity is ambiguous or missing")
    return threads[0]


def _enroll_slot(handoff: dict, timeout_ms: int) -> bool:
    from tornado.httpclient import HTTPClientError
    from tornado.websocket import WebSocketError

    try:
        thread = asyncio.run(_loaded_thread(handoff["socketPath"], timeout_ms))
        enroll_attached_thread(Path(handoff["slotRecord"]), handoff["slotLaunch"], thread)
    except (KeyError, OSError, TypeError, ValueError, portalocker.LockException, HTTPClientError, WebSocketError):
        return False
    return True


def monitor(tmux_session: str, wrapper_pid: int, launch_id: str) -> int:
    """Enroll the session's thread, then refresh it, until the session script stops this.

    It waits for the trampoline's handoff. SIGTERM (the TUI has exited) calls finish and then
    stops the engine. If the session script itself is gone, this stops the engine and does
    not call finish: no caller is left that descends from the wrapper the record names.
    """
    stop = {"requested": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(requested=True))
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if sys.platform == "win32":
        return 0
    settings = load_settings(report=False)
    if settings is None:
        return 0
    wrapper = _process_token(wrapper_pid)
    handoff_path = _handoff_path(launch_id)
    handoff = None
    while handoff is None:
        handoff = _read_handoff(handoff_path)
        if handoff is None and (stop["requested"] or not _same_process(wrapper_pid, wrapper)):
            return 0
        if handoff is None:
            time.sleep(_POLL_SECONDS)
    if handoff.get("attached") is not True:
        return 0
    path = _state_path(tmux_session, os.environ.get("AI_CLI_RUN_GENERATION", ""))
    state = _load_state(path)
    engine_pid, engine = handoff["enginePid"], handoff["engineStart"]
    request = {"schemaVersion": SCHEMA_VERSION, "recordId": handoff["recordId"], "enginePid": engine_pid}
    tick = min(HEARTBEAT_SECONDS, settings.refresh_seconds)
    started = time.monotonic()
    enroll_tick = min(tick, settings.enroll_window_seconds / 2, _ENROLL_POLL_SECONDS)
    next_tick = started + enroll_tick
    enrolled = False
    last_refresh = started
    refresh_failures = 0
    active = True

    def stopping() -> bool:
        return stop["requested"] or not _same_process(wrapper_pid, wrapper)

    while True:
        if stop["requested"]:
            _finish(settings, path, state)
            _stop_process(engine_pid, engine)
            return 0
        if not _same_process(wrapper_pid, wrapper):
            _stop_process(engine_pid, engine)
            _notice(path, state, "the session shell exited before the session ended")
            return 0
        now = time.monotonic()
        if active and now >= next_tick:
            next_tick = now + tick if enrolled else min(now + enroll_tick, started + settings.enroll_window_seconds)
            if not enrolled:
                if now - started >= settings.enroll_window_seconds:
                    _finish(settings, path, state)
                    _notice(
                        path,
                        state,
                        f"no Codex thread was loaded within enroll_window_seconds ({settings.enroll_window_seconds})",
                    )
                    active = False
                else:
                    result = run_phase(settings, "enroll", request)
                    if result.outcome == "accepted":
                        if _enroll_slot(handoff, settings.timeout_ms):
                            enrolled, last_refresh = True, time.monotonic()
                            next_tick = last_refresh + tick
                            if settings.lease_seconds is not None:
                                last_refresh -= settings.refresh_seconds
                                next_tick = time.monotonic()
                        else:
                            result = PhaseResult("unavailable", "the attached Codex thread could not be identified")
                            active = _give_up(settings, path, state, "enroll", result)
                    elif result.outcome != "pending":
                        active = _give_up(settings, path, state, "enroll", result)
            elif now - last_refresh >= settings.refresh_seconds:
                refresh_started = time.monotonic()
                result = run_phase(settings, "refresh", request, cancelled=stopping)
                if result.outcome == "interrupted":
                    continue
                if result.outcome == "accepted":
                    last_refresh = refresh_started if settings.lease_seconds is not None else time.monotonic()
                    refresh_failures = 0
                    next_tick = last_refresh + tick
                elif result.outcome == "unavailable":
                    active = _give_up(settings, path, state, "refresh", result)
                else:
                    next_tick = time.monotonic() + _RETRY_DELAYS[refresh_failures]
                    refresh_failures = min(refresh_failures + 1, len(_RETRY_DELAYS) - 1)
        time.sleep(_POLL_SECONDS)


def _give_up(settings: Settings, path: Path, state: dict, phase: str, result: PhaseResult) -> bool:
    _finish(settings, path, state)
    _notice(path, state, _refusal(phase, result))
    return False


USAGE = internal_usage("codex-publisher")


def main(argv: list[str]) -> int:
    """``ai internal codex-publisher monitor ...``, run by the session script."""
    if len(argv) == 4 and argv[0] == "monitor" and argv[2].isdigit() and _LAUNCH.fullmatch(f"1:{argv[3]}"):
        return monitor(argv[1], int(argv[2]), argv[3])
    _out.emit(Tag.INTERNAL, "usage", USAGE, err=True)
    return 1
