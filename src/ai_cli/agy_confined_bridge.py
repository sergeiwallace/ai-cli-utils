"""One-shot confined confirmation bridge for interactive Antigravity sessions.

The confined hook listener authenticates a kernel-proved descendant of the
launch trampoline, confirms the slot record, and registers the peer outside
the sandbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

import portalocker
import psutil

from . import output
from .agy_control import _peer, identity, live
from .control_bridge import await_bridge_ready
from .output import Untagged

BRIDGE_SANDBOX_PATH = "/agy-bridge"
_REFERENCE = r"slot-[0-9a-f]{16}"
_MESSAGE_LIMIT = 65536


def _is_descendant(pid: int, owner_pid: int) -> bool:
    return any(parent.pid == owner_pid for parent in psutil.Process(pid).parents())


def confined_hook_command(record_env: str, token_env: str) -> str:
    source = f"""
import json, os, re, socket, sys
ref = os.environ.get({record_env!r}, '')
token = os.environ.get({token_env!r}, '')
if not re.fullmatch({_REFERENCE!r}, ref) or not token:
    print('{{}}')
    sys.exit(0)
try:
    incoming = json.load(sys.stdin)
    event = {{key: incoming.get(key) for key in
             ('hookEventName', 'invocationNum', 'conversationId', 'cwd', 'transcriptPath')}}
    if event.get('hookEventName') == 'PreInvocation' and event.get('invocationNum') != 0:
        print('{{}}')
        sys.exit(0)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(10)
        conn.connect({BRIDGE_SANDBOX_PATH!r} + '/' + ref)
        conn.sendall(json.dumps(dict(method='confirm', token=token, event=event)).encode() + b'\\n')
        with conn.makefile('rb') as stream:
            reply = json.loads(stream.readline(256))
    if reply != {{'confirmed': True}}:
        raise ValueError()
except (FileNotFoundError, ConnectionRefusedError):
    pass
except (OSError, ValueError, AttributeError):
    print('Antigravity session confirmation or registration refused.', file=sys.stderr)
    sys.exit(1)
print('{{}}')
"""
    return f"exec python3 -B -c {shlex.quote(source)}"


def start_confined(directory: Path, reference: str, *, timeout: float | None = None) -> subprocess.Popen[bytes]:
    child = subprocess.Popen(
        [sys.executable, "-m", "ai_cli.agy_confined_bridge", str(directory), reference],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert child.stdout is not None
    try:
        await_bridge_ready(
            child,
            {b"ready\n"},
            timeout=timeout,
            label="confined confirmation bridge",
        )
    except BaseException:
        stop_confined(child)
        raise
    finally:
        child.stdout.close()
    return child


def stop_confined(child: subprocess.Popen[bytes]) -> None:
    if child.stdin is not None and not child.stdin.closed:
        with suppress(BrokenPipeError):
            child.stdin.close()
    try:
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        child.terminate()
        child.wait(timeout=5)


def _end_confined(_signum: int, _frame: object) -> None:
    raise SystemExit(0)


def new_bridge(record: Path) -> tuple[Path, str]:
    state = record.parent.resolve()
    if any(state.is_relative_to(root) for root in (Path("/tmp"), Path("/run"))):
        raise ValueError("bridge state must be outside /tmp and /run; set XDG_STATE_HOME to a persistent directory")
    state.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="agy-bridge-", dir=state)), f"slot-{secrets.token_hex(8)}"


def publish_pin(directory: Path, name: str, pane: str | None, token: str, child_pid: int) -> dict:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name) is None:
        raise ValueError("invalid registration name")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
        raise ValueError("unsafe peer pin directory")
    runner = identity(os.getpid())
    pin = {
        "name": name,
        "runner_pid": runner["pid"],
        "runner_proc_start": runner["procStart"],
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
        "pane_id": pane,
        "generation": hashlib.sha256(token.encode()).hexdigest(),
        "bridge": {**identity(child_pid), "executable": str(Path(f"/proc/{child_pid}/exe").readlink())},
    }
    with tempfile.TemporaryDirectory(prefix=".pin-", dir=directory) as staging:
        stage = Path(staging) / "pin"
        descriptor = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(pin, stream)
        stage.replace(directory / f"{name}.agy.json")
    return pin


def _register_confined(pin: dict, peer: dict) -> None:
    from . import config

    try:
        from ai_harness.session_registry import (  # type: ignore[reportMissingImports]
            PeerRegistrationProof,
            RecordRefused,
            register_peer,
        )
    except ImportError:
        raise ValueError("install a harness version with peer registration in the launcher environment") from None

    proof = PeerRegistrationProof(
        peer_pid=peer["pid"],
        peer_proc_start=peer["procStart"],
        runner_pid=pin["runner_pid"],
        runner_proc_start=pin["runner_proc_start"],
        boot_id=pin["boot_id"],
        pane_id=pin["pane_id"],
        generation=pin["generation"],
    )
    try:
        register_peer(
            pin["name"],
            proof,
            machine=config.load_config(read_only=True).get("machine", {}).get("host_id"),
            name_source="launcher-attested",
        )
    except RecordRefused as exc:
        reason = exc.reason if re.fullmatch(r"[a-z-]{1,48}", str(exc.reason)) else "registry refusal"
        raise ValueError(reason) from None


def _handle_confined(record: Path, pin: dict, token: str, peer: dict, query: object) -> tuple[bool, dict]:
    from .agy_session import confirm

    refused = {"confirmed": False}
    if (
        not isinstance(query, dict)
        or set(query) != {"method", "token", "event"}
        or query["method"] not in ("confirm", "register")
        or not isinstance(query["token"], str)
        or not secrets.compare_digest(query["token"].encode(), token.encode())
        or not _is_descendant(peer["pid"], pin["runner_pid"])
    ):
        return False, refused
    try:
        confirm(record, token, query["event"], confined=True)
    except (OSError, ValueError, portalocker.LockException):
        return False, refused
    try:
        _register_confined(pin, peer)
    except ValueError as exc:
        output.error(output.Tag.SESSION, "session", f"Antigravity registration refused: {exc}.")
        return True, refused
    return True, {"confirmed": True}


def _serve_confined(listener: socket.socket, owner: dict, record: Path, pin: dict, token: str) -> None:
    while live(owner) and os.getppid() == owner["pid"]:
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        with connection:
            finished = False
            connection.settimeout(1)
            try:
                pid, uid = _peer(connection)
                if uid != os.geteuid():
                    continue
                peer = identity(pid)
                with connection.makefile("rb") as stream:
                    raw = stream.readline(_MESSAGE_LIMIT + 1)
                if len(raw) > _MESSAGE_LIMIT or not raw.endswith(b"\n"):
                    continue
                if live(owner) and live(peer):
                    finished, reply = _handle_confined(record, pin, token, peer, json.loads(raw))
                    connection.sendall(json.dumps(reply).encode() + b"\n")
            except (OSError, ValueError, psutil.Error):
                pass
            if finished:
                return


def serve_confined(directory: Path, reference: str) -> None:
    if re.fullmatch(_REFERENCE, reference) is None:
        raise ValueError("invalid bridge reference")
    owner = identity(os.getppid())
    signal.signal(signal.SIGTERM, _end_confined)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(f"/proc/self/fd/{descriptor}/{reference}")
            socket_identity = os.stat(reference, dir_fd=descriptor, follow_symlinks=False)
            listener.listen(8)
            listener.settimeout(0.2)
            output.raw(Untagged.INTERNAL_REPLY, "ready")
            try:
                record, pin, token = json.load(sys.stdin)
                if owner == {"pid": pin["runner_pid"], "procStart": pin["runner_proc_start"]}:
                    _serve_confined(listener, owner, Path(record), pin, token)
            finally:
                try:
                    current = os.stat(reference, dir_fd=descriptor, follow_symlinks=False)
                    if os.path.samestat(socket_identity, current):
                        os.unlink(reference, dir_fd=descriptor)
                except FileNotFoundError:
                    pass
    finally:
        try:
            if os.path.samestat(os.fstat(descriptor), directory.lstat()):
                directory.rmdir()
        except OSError:
            pass
        os.close(descriptor)


if __name__ == "__main__":
    try:
        serve_confined(Path(sys.argv[1]), sys.argv[2])
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        raise SystemExit(1) from None
