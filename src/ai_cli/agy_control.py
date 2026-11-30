"""Antigravity slot confirmation and host-only tmux control.

The confined hook's one-shot listener authenticates a kernel-proved descendant
of the launch trampoline. The host control listener serves live tmux delivery
for the life of that launch and is outside the sandbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import select
import shlex
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

import portalocker
import psutil

from . import output
from .output import Untagged

BRIDGE_SANDBOX_PATH = "/agy-bridge"
_REFERENCE = r"slot-[0-9a-f]{16}"
_MESSAGE_LIMIT = 65536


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


def start_confined(directory: Path, reference: str) -> subprocess.Popen[bytes]:
    child = subprocess.Popen(
        [sys.executable, "-m", "ai_cli.agy_control", "confined", str(directory), reference],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert child.stdout is not None
    try:
        if not select.select([child.stdout], [], [], 5)[0] or child.stdout.readline(32) != b"ready\n":
            raise ValueError("confined confirmation bridge unavailable")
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
        from ai_harness.session_registry import PeerRegistrationProof, RecordRefused, register_peer  # type: ignore[reportMissingImports]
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


def contract() -> dict:
    return {
        "schema_version": 1,
        "record_glob": "*.agy.*.control-v1.json",
        "directory": "ai-cli-utils/sessions",
        "transport": "unix-json-line",
        "methods": ["get", "confirm"],
        "max_bytes": 65536,
        "delivery": "tmux-pane",
        "slot_schema_version": 1,
    }


def identity(pid: int) -> dict:
    process = psutil.Process(pid)
    if process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
        raise ValueError("dead process")
    return {"pid": pid, "procStart": f"{process.create_time():.6f}"}


def live(value: dict) -> bool:
    try:
        return identity(value["pid"]) == value
    except (psutil.Error, OSError, ValueError, KeyError, TypeError):
        return False


def _peer(connection: socket.socket) -> tuple[int, int]:
    # Platform-specific peer credential extraction on POSIX Unix-domain sockets.
    if sys.platform.startswith("linux"):
        pid, uid, _gid = struct.unpack("iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return pid, uid
    if sys.platform == "darwin":
        import ctypes

        (pid,) = struct.unpack("i", connection.getsockopt(0, 2, 4))
        uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
        if ctypes.CDLL(None).getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
            raise OSError("peer credentials unavailable")
        return pid, uid.value
    raise OSError("peer credentials unavailable")


def _is_descendant(pid: int, owner_pid: int) -> bool:
    return any(parent.pid == owner_pid for parent in psutil.Process(pid).parents())


def request(path: str, message: dict) -> dict:
    # Unix-domain sockets are POSIX-only; Windows does not start a live bridge.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(path)
        connection.sendall(json.dumps(message).encode() + b"\n")
        with connection.makefile("rb") as reader:
            raw = reader.readline(contract()["max_bytes"] + 1)
        if len(raw) > contract()["max_bytes"] or not raw.endswith(b"\n"):
            raise ValueError("invalid control reply")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("invalid control reply")
        return result


def notify(record: Path, token: str) -> None:
    """Notify a live bridge of confirmation; a missing bridge preserves diagnostic prepare behavior."""
    if os.name != "posix":
        return
    generation = hashlib.sha256(token.encode()).hexdigest()
    path = record.with_name(f"{record.stem}.{generation}.control-v1.json")
    if not path.exists():
        return
    metadata = json.loads(path.read_text(encoding="utf-8"))
    if request(metadata["path"], {"method": "confirm", "token": token}) != {"confirmed": True}:
        raise ValueError("live control confirmation refused")


def start(record: Path) -> bool:
    """Start the listener before exec and report whether it pre-bound the resume target."""
    if os.name != "posix" or not os.environ.get("TMUX_PANE"):
        return False
    child = subprocess.Popen(
        [sys.executable, "-m", "ai_cli.agy_control", str(record)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert child.stdout is not None
        ready, _, _ = select.select([child.stdout], [], [], 5)
        reply = child.stdout.readline(32) if ready else b""
        if reply not in {b"ready\n", b"ready bound\n"}:
            raise ValueError("live control bridge unavailable")
        return reply == b"ready bound\n"
    except BaseException:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)
        raise
    finally:
        if child.stdout is not None:
            child.stdout.close()


def _binding_from(doc: dict) -> dict | None:
    if doc.get("phase") == "confirmed" and isinstance(doc.get("conversation_id"), str) and doc["conversation_id"]:
        return {key: doc.get(key) for key in ("conversation_id", "transcript_path", "cwd")}
    return None


def serve(record: Path) -> None:
    from .agy_session import _read

    doc = _read(record)
    token = doc["in_flight"]["token"]
    owner = identity(os.getppid())
    if owner["pid"] != doc["in_flight"]["writer"]["pid"]:
        raise ValueError("bridge owner mismatch")
    generation = hashlib.sha256(token.encode()).hexdigest()
    published = record.with_name(f"{record.stem}.{generation}.control-v1.json")
    # Corroborated --conversation resumes do not re-fire SessionStart; pre-bind their verified ID.
    binding = _binding_from(doc)
    # Own short private directory: macOS Unix sockets have a 104-byte limit.
    with tempfile.TemporaryDirectory(prefix="ai-agy-control-", dir="/tmp") as root:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            path = str(Path(root) / "s")
            listener.bind(path)
            listener.listen(8)
            listener.settimeout(0.2)
            metadata = {
                "schema_version": 1,
                "generation": generation,
                "slot_record": str(record),
                "path": path,
                "owner": owner,
                "listener": identity(os.getpid()),
                "pane_id": os.environ["TMUX_PANE"],
            }
            encoded = json.dumps(metadata) + "\n"
            with published.open("x", encoding="utf-8") as handle:
                published.chmod(0o600)
                handle.write(encoded)
            prebound = (
                binding is not None and binding["conversation_id"] == doc["in_flight"]["expected_conversation_id"]
            )
            output.raw(Untagged.INTERNAL_REPLY, "ready bound" if prebound else "ready")
            try:
                while live(owner) and os.getppid() == owner["pid"]:
                    try:
                        connection, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with connection:
                        connection.settimeout(1)
                        try:
                            pid, uid = _peer(connection)
                            if uid != os.geteuid():
                                continue
                            with connection.makefile("rb") as reader:
                                raw = reader.readline(contract()["max_bytes"] + 1)
                            if len(raw) > contract()["max_bytes"] or not raw.endswith(b"\n"):
                                continue
                            query = json.loads(raw)
                            if not isinstance(query, dict):
                                continue
                            current = _read(record)
                            if current["in_flight"]["token"] != token or not live(owner):
                                break
                            if query.get("method") == "confirm":
                                if (
                                    query.get("token") != token
                                    or not _is_descendant(pid, owner["pid"])
                                    or current["phase"] != "confirmed"
                                ):
                                    reply = {"confirmed": False}
                                else:
                                    binding = _binding_from(current)
                                    reply = {"confirmed": binding is not None}
                            elif query.get("method") == "get":
                                if binding is not None and any(
                                    current.get(key) != value for key, value in binding.items()
                                ):
                                    binding = None
                                reply = {
                                    **metadata,
                                    "phase": "waiting" if binding else "unconfirmed",
                                    "binding": binding,
                                }
                            else:
                                reply = {"refused": True}
                            connection.sendall(json.dumps(reply).encode() + b"\n")
                        except (OSError, ValueError, KeyError, TypeError, psutil.Error):
                            continue
            finally:
                # Delete only this generation's unchanged publication.
                if published.is_file() and published.read_text(encoding="utf-8") == encoded:
                    published.unlink()


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["confined"]:
            serve_confined(Path(sys.argv[2]), sys.argv[3])
        else:
            serve(Path(sys.argv[1]))
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        raise SystemExit(1) from None
