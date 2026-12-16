"""Codex session identity: a confirmed thread per numbered slot, and its name.

A numbered interactive slot is bound to the native thread its own ``SessionStart`` hook
confirms (:func:`prepare`, :func:`confirm`). Only identity metadata is retained. Process
identity guards launch collisions, not authorization; attaching to a live pane stays
independent.

Codex has no launch-time option or config key that names a thread. A name is set by
``/rename``, which appends ``{"id", "thread_name", "updated_at"}`` to
``$CODEX_HOME/session_index.jsonl``; the newest non-empty entry for an id is its name.
Codex's own picker and its ``codex resume <name>`` lookup skip a thread that has had no
turn, while ``codex resume <id>`` opens it. So the launcher resolves the name to an id
itself (:func:`find_thread`), and types ``/rename <name>`` only when no thread carries the
name yet (:func:`name_session`). A slot with no record adopts the thread that carries its
session's name, once the native store proves that thread is this directory's.

Design: docs/designs/codex-session-naming.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import portalocker

from . import output, session_model, slot_writer_recovery, tmux_binary
from .atomic_file import replace_file, write_private
from .launch_permissions import SESSION_NAME_ENV as SESSION_NAME_ENV
from .output import Untagged
from .process_probe import normalize_proc_start, probe_for
from .session_clients import PRESENT, Codex

SCHEMA_VERSION = 2
PROVEN_VERSIONS = {"0.169.0", "0.171.0", "0.172.0"}
CLIENT_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")
HOOK_COMMAND = "ai internal codex-session-confirm"
HOOK_DECLARATION = 'hooks.SessionStart=[{hooks=[{type="command",command=' + json.dumps(HOOK_COMMAND) + "}]}]"
SLOT_RECORD_ENV = "AI_CLI_CODEX_SLOT_RECORD"
LAUNCH_TOKEN_ENV = "AI_CLI_CODEX_LAUNCH_TOKEN"
PROMPT_FILE_ENV = "AI_CLI_CODEX_PROMPT_FILE"
PUBLISHER_ENV = "AI_CLI_CODEX_PUBLISHER"
"""``<wrapper pid>:<launch id>``, exported by a session script built with a notification publisher."""
UPDATE_CHECK_OFF = ["-c", "check_for_update_on_startup=false"]
"""Keeps a supervised Codex from stopping at its interactive update prompt, which nothing in a detached pane can answer."""
ATTACHED_ENV = "AI_CLI_CODEX_ATTACHED"
EVENT_COMPLETION_OPTIONS = ("-E", "--event-completion")


def codex_passthrough_args(args: Sequence[str]) -> list[str]:
    """Keep launcher event options out of Codex argv, including in older launch recipes."""
    native = []
    for index, arg in enumerate(args):
        if arg == "--":
            native.extend(args[index:])
            break
        if arg not in EVENT_COMPLETION_OPTIONS:
            native.append(arg)
    return native


def hook_contract() -> dict:
    """Describe the pinned launch boundary; this does not grant hook trust."""
    # Codex 0.169.0 normalizes omitted timeout/async to 600/false and omits
    # absent optional fields before hashing recursively sorted compact JSON.
    group = tomllib.loads(HOOK_DECLARATION)["hooks"]["SessionStart"][0]
    handler = {**group["hooks"][0], "timeout": 600, "async": False}
    identity = {"event_name": "session_start", "hooks": [handler]}
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    key = "/<session-flags>/config.toml:session_start:0:0"
    return {
        "schema_version": 1,
        "supported_client_versions": sorted(PROVEN_VERSIONS),
        "event": "SessionStart",
        "command": HOOK_COMMAND,
        "declaration": HOOK_DECLARATION,
        "position": {"group": 0, "handler": 0},
        "keys": {"linux": key, "macos": key},
        "expected_hash": "sha256:" + hashlib.sha256(encoded).hexdigest(),
    }


class IdentityError(ValueError):
    """The slot cannot safely identify a resumable native thread."""


class AttachedThreadError(IdentityError):
    """A marked hook lacks a matching enrollment for its launch."""


def _thread_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value) is not None


def _read(path: Path) -> dict:
    if os.name == "nt":
        text = path.read_text(encoding="utf-8")
    else:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise IdentityError("Codex slot directory must be owned by the current user")
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, encoding="utf-8") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise IdentityError("Codex slot must be an owned regular file")
                text = stream.read()
        finally:
            os.close(directory)
    doc = json.loads(text)
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION:
        raise IdentityError("Codex slot schema is incompatible; identity is unknown")
    if not {"phase", "thread_id", "rollout_path", "result", "resumable", "in_flight"} <= doc.keys():
        raise IdentityError("Codex slot record is incomplete; identity is unknown")
    launch = doc.get("in_flight")
    if (
        not isinstance(doc.get("slot"), str)
        or not isinstance(doc.get("cwd"), str)
        or not Path(doc["cwd"]).is_absolute()
        or doc.get("phase") not in ("confirmed", "unconfirmed")
        or not isinstance(launch, dict)
        or not isinstance(launch.get("token"), str)
        or not launch["token"]
        or not isinstance(launch.get("launched_at"), str)
        or not isinstance(launch.get("client_version"), str)
        or not isinstance(launch.get("route"), str)
        or not isinstance(doc.get("client_version"), str)
        or doc.get("execution_mode") != "interactive"
        or not isinstance(doc.get("route"), str)
    ):
        raise IdentityError("Codex slot record is malformed; identity is unknown")
    try:
        launched_at = datetime.fromisoformat(launch["launched_at"])
    except ValueError:
        raise IdentityError("Codex launch time is malformed") from None
    if launched_at.tzinfo is None:
        raise IdentityError("Codex launch time has no timezone")
    if "attached_thread_id" in launch and not _thread_id(launch["attached_thread_id"]):
        raise IdentityError("Codex attached thread identity is malformed")
    if doc["phase"] == "confirmed":
        if not _thread_id(doc.get("thread_id")) or doc.get("result") not in ("confirmed", "live-only"):
            raise IdentityError("Codex confirmed identity is malformed")
        if (doc["result"] == "confirmed" and not _rollout(doc.get("rollout_path"))) or (
            doc["result"] == "live-only" and doc.get("rollout_path") is not None
        ):
            raise IdentityError("Codex confirmed rollout identity is malformed")
    elif doc.get("thread_id") is not None or doc.get("rollout_path") is not None or doc.get("result") != "unconfirmed":
        raise IdentityError("Codex unconfirmed identity is malformed")
    saved = doc.get("resumable")
    if saved is not None and (
        not isinstance(saved, dict) or not _thread_id(saved.get("thread_id")) or not _rollout(saved.get("rollout_path"))
    ):
        raise IdentityError("Codex saved resumable identity is malformed")
    if (doc["phase"] == "unconfirmed" and saved is not None) or (
        doc["result"] == "confirmed" and saved != {"thread_id": doc["thread_id"], "rollout_path": doc["rollout_path"]}
    ):
        raise IdentityError("Codex committed identity and resumable fallback are inconsistent")
    _recorded_writer(launch)
    return doc


def _rollout(value: object) -> bool:
    return isinstance(value, str) and bool(value) and Path(value).is_absolute()


def _writer() -> dict:
    probe = probe_for()
    pid = os.getpid()
    identity = probe.capture_identity(pid)
    if identity is None:
        raise IdentityError("Codex writer identity unavailable on this platform")
    return {"pid": pid, "backend": identity.backend, "start_time": identity.marker}


def _recorded_writer(launch: dict) -> tuple[dict, int, int | float]:
    """Validate stored identity without interpreting unreadable values as death."""
    writer = launch.get("writer")
    if not isinstance(writer, dict):
        raise IdentityError("Codex writer identity missing; launch refused")
    pid, start = writer.get("pid"), normalize_proc_start(writer.get("start_time"))
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or not 0 < pid <= 0xFFFFFFFF
        or not isinstance(start, (int, float))
        or isinstance(start, bool)
        or not 0 < start < 2**64
        or not math.isfinite(start)
        or writer.get("backend") not in ("procfs", "psutil")
    ):
        raise IdentityError("Codex writer identity malformed; launch refused")
    return writer, pid, start


def _check_writer(launch: dict, *, slot: str = "") -> None:
    """Return on proven death/reuse or after retiring a proven-orphaned tmux writer."""
    writer, pid, start = _recorded_writer(launch)
    slot_writer_recovery.check_or_recover_writer(
        launch,
        writer=writer,
        pid=pid,
        start=start,
        client_label="Codex",
        slot=slot,
        error_cls=IdentityError,
        probe=probe_for(),
    )


def _open_private_directory(path: Path) -> int:
    """Open and secure the owned directory without following its final component."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise IdentityError("Codex slot directory must be owned by the current user")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _private_directory(path: Path) -> None:
    if os.name == "nt":
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return
    os.close(_open_private_directory(path))


def _write(path: Path, doc: dict) -> None:
    if os.name == "nt":
        _private_directory(path.parent)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".pending", dir=path.parent)
        staged = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(doc, indent=2) + "\n")
            replace_file(staged, path)
        finally:
            staged.unlink(missing_ok=True)
        return
    directory = _open_private_directory(path.parent)
    staged_name = f".{path.name}.{secrets.token_hex(16)}.pending"
    fd = -1
    try:
        try:
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise IdentityError("Codex slot must be an owned regular file")
        fd = os.open(staged_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            stream.write(json.dumps(doc, indent=2) + "\n")
        os.replace(staged_name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        if fd != -1:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staged_name, dir_fd=directory)
        os.close(directory)


def _client() -> Codex:
    # CODEX_HOME relocates the native store, not the launcher's slot records.
    root = os.environ.get("CODEX_HOME")
    if not root:
        return Codex()

    class LocatedCodex(Codex):
        def store_root(self) -> Path:
            return Path(root).expanduser() / "sessions"

    return LocatedCodex()


def prepare(
    path: Path,
    cwd: Path,
    slot: str,
    *,
    fresh: bool,
    route: str,
    client_version: str,
    start_fresh: str | None = None,
    name: str | None = None,
) -> tuple[str, str, str, str]:
    """Reserve this process's launch while preserving committed identity.

    A slot with no record resumes the thread that carries the session's ``name`` (a
    session named before slots were recorded, or by hand with ``/rename``), but only when
    the native store proves that thread is this directory's. Its own ``SessionStart``
    then confirms it like any other launch.
    """
    if start_fresh is not None and start_fresh != slot:
        raise IdentityError("start-fresh session does not match this launch")
    path = path.absolute()
    if "\n" in str(path) or "\r" in str(path):
        raise IdentityError("Codex slot path cannot be represented in the launcher reply")
    if not CLIENT_VERSION.fullmatch(client_version):
        raise IdentityError("Codex client version is unreadable; identity result is unknown")
    _private_directory(path.parent)
    with portalocker.Lock(str(path) + ".lock", timeout=5):
        doc = _read(path) if path.exists() else None
        target = "new"
        decision = None
        if doc is not None:
            if doc.get("slot") != slot or doc.get("cwd") != str(cwd.resolve()):
                raise IdentityError("Codex slot identity does not match this launch")
            _check_writer(doc["in_flight"], slot=slot)
            if start_fresh is not None:
                raise IdentityError("start-fresh requires a missing slot record; existing identity is preserved")
            if doc["phase"] == "confirmed":
                probe = _client().probe_thread(cwd, doc["thread_id"])
                if probe.state == PRESENT:
                    if doc["result"] == "live-only":
                        doc.update(rollout_path=probe.reason, result="confirmed")
                        doc["resumable"] = {"thread_id": doc["thread_id"], "rollout_path": probe.reason}
                    target = doc["thread_id"]
                elif doc["result"] == "confirmed":
                    raise IdentityError(probe.reason)
                elif doc["resumable"] is not None:
                    saved = doc["resumable"]
                    proof = _client().probe_thread(cwd, saved["thread_id"])
                    if proof.state != PRESENT:
                        raise IdentityError(proof.reason)
                    target = saved["thread_id"]
            decision = "resume-confirmed" if target != "new" else "abandoned-unconfirmed; start-fresh"
        else:
            named = find_thread(name) if name and start_fresh is None else None
            if named is not None and _client().probe_thread(cwd, named).state == PRESENT:
                target = named
            elif start_fresh is None and (not fresh or _client().records_for(cwd)):
                raise IdentityError(
                    "Codex slot has no client-confirmed thread; refusing directory-based adoption. "
                    "With owner approval, repeat this operation with --start-fresh SESSION naming this exact slot."
                )
            # Approval applies only to creating this missing record in this call.
            # Nothing is persisted in launch recipes or the native client store.
            doc = {
                "schema_version": SCHEMA_VERSION,
                "slot": slot,
                "cwd": str(cwd.resolve()),
                "phase": "unconfirmed",
                "thread_id": None,
                "rollout_path": None,
                "result": "unconfirmed",
                "resumable": None,
                "client_version": client_version,
                "execution_mode": "interactive",
                "route": route,
            }
        doc["in_flight"] = {
            "token": secrets.token_hex(16),
            "writer": _writer(),
            "launched_at": datetime.now(UTC).isoformat(),
            "client_version": client_version,
            "route": route,
        }
        _write(path, doc)
        if decision:
            output.warning(output.Tag.SESSION, "session", f"Codex slot {slot}: abandoned launch; {decision}.")
        return target, HOOK_DECLARATION, str(path), doc["in_flight"]["token"]


def enroll_attached_thread(path: Path, launch_digest: str, thread: str) -> None:
    """Record the attached thread for the monitor's exact launch."""
    if not _thread_id(thread):
        raise IdentityError("Codex attached thread identity is malformed")
    with portalocker.Lock(str(path) + ".lock", timeout=5):
        doc = _read(path)
        launch = doc["in_flight"]
        if hashlib.sha256(launch["token"].encode()).hexdigest() != launch_digest:
            raise IdentityError("stale Codex launch enrollment refused")
        attached = launch.get("attached_thread_id")
        if attached is None:
            launch["attached_thread_id"] = thread
            _write(path, doc)
        elif attached != thread:
            raise IdentityError("Codex launch already has an enrolled attached thread")


def confirm(path: Path, token: str, event: object) -> None:
    """Bind a native SessionStart to the current launch, retaining resume proof."""
    if not token or not path.is_file():
        raise IdentityError("missing Codex launch confirmation identity")
    with portalocker.Lock(str(path) + ".lock", timeout=5):
        doc = _read(path)
        if doc["in_flight"]["token"] != token:
            raise IdentityError("stale Codex launch confirmation refused")
        if not isinstance(event, dict) or event.get("hook_event_name") != "SessionStart":
            raise IdentityError("unsupported Codex confirmation event")
        thread = event.get("session_id")
        cwd = event.get("cwd")
        rollout = event.get("transcript_path")
        if (
            not _thread_id(thread)
            or not isinstance(cwd, str)
            or Path(cwd).resolve() != Path(doc["cwd"])
            or not (rollout is None or _rollout(rollout))
            or "transcript_path" not in event
        ):
            raise IdentityError("Codex confirmation identity is incompatible with the launch")
        if ATTACHED_ENV in os.environ:
            attached = doc["in_flight"].get("attached_thread_id")
            if attached is None:
                raise AttachedThreadError("Codex attached thread has not been enrolled")
            if thread != attached:
                raise AttachedThreadError("Codex confirmation does not match the enrolled attached thread")
        if not CLIENT_VERSION.fullmatch(str(doc["in_flight"]["client_version"])):
            raise IdentityError("unreadable Codex client confirmation")
        if rollout:
            doc["resumable"] = {"thread_id": thread, "rollout_path": rollout}
        doc.update(
            phase="confirmed",
            thread_id=thread,
            rollout_path=rollout,
            result="confirmed" if rollout else "live-only",
            client_version=doc["in_flight"]["client_version"],
            route=doc["in_flight"]["route"],
        )
        from .codex_control import notify

        # The bridge must read the confirmed record during its handshake. Stage
        # the original bytes first so a refusal can roll back by atomic rename,
        # without needing another serialization or file write after rejection.
        with tempfile.TemporaryDirectory(prefix=".codex-confirm-", dir=path.parent) as root:
            rollback = Path(root) / path.name
            write_private(rollback, path.read_bytes())
            try:
                _write(path, doc)
                notify(path, token)
            except BaseException:
                replace_file(rollback, path)
                raise


def confirm_from_environment(args: list[str]) -> int:
    """Read hook identity privately; report refusals without exception contents."""
    try:
        record = os.environ.get(SLOT_RECORD_ENV)
        token = os.environ.get(LAUNCH_TOKEN_ENV)
        if args or not record or not token:
            raise IdentityError("missing Codex launch environment")
        confirm(Path(record), token, json.load(sys.stdin))
    except AttachedThreadError as exc:
        output.error(output.Tag.SESSION, "session", f"Codex identity unknown: {exc}.")
        return 1
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, portalocker.LockException):
        output.error(output.Tag.SESSION, "session", "Codex identity unknown: launch confirmation refused.")
        return 1
    from .session_register import register

    register("codex")
    return 0


INDEX_FILE = "session_index.jsonl"
READY_MARKER = "? for shortcuts"
"""The idle footer Codex draws once its composer takes input. The ``›`` prompt line is
drawn earlier, while Codex is still loading, and keys typed then are lost or queued."""
READY_WAIT_SECONDS = 30.0
CONFIRM_WAIT_SECONDS = 120.0
"""A ``/rename`` submitted while Codex is still starting is queued until startup ends, and
a first start in a new Codex home installs its app-server first (measured: the name landed
28 s after launch). The namer is detached, so a long wait costs nothing."""
POLL_SECONDS = 0.5
SUBMIT_SETTLE_SECONDS = 0.5
"""A pause between the typed command and its Enter, so a TUI that treats a fast burst of
keys as a paste does not take the Enter as a newline inside it."""
FIFO_START_SECONDS = 5.0
"""The bare pty path has no screen to read, so it waits this long before typing."""
BINDINGS_DIR = "pane-bindings"
BIND_WAIT_SECONDS = READY_WAIT_SECONDS + CONFIRM_WAIT_SECONDS
_TMUX_TIMEOUT_SECONDS = 5.0


def codex_home() -> Path:
    """Codex's state directory: ``$CODEX_HOME``, else ``~/.codex`` on every OS."""
    configured = os.environ.get("CODEX_HOME", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def _index_entries(home: Path) -> list[dict]:
    try:
        text = (home / INDEX_FILE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return _parse_index(text)


def _parse_index(text: str, *, strict: bool = False) -> list[dict]:
    entries = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            if strict:
                raise
            continue
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("thread_name"), str):
            entries.append(entry)
        elif strict:
            raise ValueError("invalid Codex session index entry")
    return entries


def _current_thread_names(entries: list[dict]) -> Iterator[tuple[str, str]]:
    seen: set[str] = set()
    for entry in reversed(entries):
        thread_id, thread_name = entry["id"], entry["thread_name"].strip()
        if thread_name and thread_id not in seen:
            seen.add(thread_id)
            yield thread_id, thread_name


def _has_rollout(home: Path, thread_id: str) -> bool:
    sessions = home / "sessions"
    if not sessions.is_dir():
        return False
    return any(sessions.rglob(f"rollout-*{thread_id}.jsonl")) or any(sessions.rglob(f"rollout-*{thread_id}.jsonl.zst"))


def find_thread(name: str, home: Path | None = None, *, resumable: bool = True) -> str | None:
    """The id of the newest resumable Codex thread whose current name is ``name``.

    A thread counts only while its newest non-empty index entry still says ``name`` (a
    later ``/rename`` moves it away) and, when ``resumable``, its rollout is still under
    ``sessions/`` (an archived or deleted thread cannot be resumed there). A running
    thread is named before Codex saves its rollout, so :func:`bind_pane` passes
    ``resumable=False``.
    """
    name = name.strip()
    if not name:
        return None
    home = home or codex_home()
    for thread_id, thread_name in _current_thread_names(_index_entries(home)):
        if thread_name == name and (not resumable or _has_rollout(home, thread_id)):
            return thread_id
    return None


def bind_pane(
    name: str,
    pane: str,
    *,
    home: Path | None = None,
    wait_seconds: float | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    now: Callable[[], float] | None = None,
) -> str | None:
    """Record which tmux pane runs the Codex thread named ``name``.

    A tool process inside Codex sees its thread id (``CODEX_THREAD_ID``) but inherits
    ``TMUX_PANE`` from whatever first started Codex's long-lived app-server, which can name
    a pane that has since closed. The launcher owns the pane, so it writes
    ``$CODEX_HOME/pane-bindings/<thread id>.json`` holding ``thread_id``, ``pane_id``,
    ``tmux_session`` and ``written_at``, for such a tool to find its own pane. It runs on
    every launch and relaunch in the pane, so the record follows the live pane. A new
    session has no thread id until its name is recorded, so this waits for the name.
    Returns None once written, else the reason it was not.
    """
    if not pane.startswith("%"):
        return "no tmux pane to bind"
    home = home or codex_home()
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    wait_seconds = BIND_WAIT_SECONDS if wait_seconds is None else wait_seconds
    deadline = monotonic() + wait_seconds
    while (thread_id := find_thread(name, home, resumable=False)) is None:
        if monotonic() >= deadline:
            return f"no Codex thread carried the name within {wait_seconds:.0f}s"
        sleep(POLL_SECONDS)
    shown = _tmux("display-message", "-p", "-t", pane, "#{session_name}")
    session = shown.stdout.strip() if shown is not None and shown.returncode == 0 else ""
    if not session:
        return f"tmux does not report pane {pane}"
    record = {"thread_id": thread_id, "pane_id": pane, "tmux_session": session, "written_at": (now or time.time)()}
    directory = home / BINDINGS_DIR
    target = directory / f"{thread_id}.json"
    staging = directory / f".{thread_id}.{os.getpid()}.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(record), encoding="utf-8")
        replace_file(staging, target)
    except OSError as exc:
        staging.unlink(missing_ok=True)
        return f"could not write {target}: {exc}"
    return None


def _index_size(home: Path) -> int:
    try:
        return (home / INDEX_FILE).stat().st_size
    except OSError:
        return 0


def _named_since(home: Path, name: str, offset: int) -> bool:
    """Whether the index gained an entry naming ``name`` after byte ``offset``."""
    try:
        with (home / INDEX_FILE).open("rb") as handle:
            handle.seek(offset)
            added = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    for line in added.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and str(entry.get("thread_name", "")).strip() == name:
            return True
    return False


def _tmux(*args: str) -> subprocess.CompletedProcess | None:
    tmux = tmux_binary.which()
    if not tmux:
        return None
    try:
        return subprocess.run([tmux, *args], capture_output=True, text=True, timeout=_TMUX_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _ready(tmux_target: str) -> bool:
    captured = _tmux("capture-pane", "-p", "-t", tmux_target)
    return captured is not None and captured.returncode == 0 and READY_MARKER in captured.stdout


def _type_tmux(tmux_target: str, text: str, sleep: Callable[[float], None]) -> bool:
    typed = _tmux("send-keys", "-t", tmux_target, "-l", text)
    if typed is None or typed.returncode != 0:
        return False
    sleep(SUBMIT_SETTLE_SECONDS)
    submitted = _tmux("send-keys", "-t", tmux_target, "Enter")
    return submitted is not None and submitted.returncode == 0


def _type_fifo(fifo: Path, text: str, sleep: Callable[[float], None]) -> bool:
    """Write ``text`` and a carriage return into the bare pty's submission FIFO.

    The FIFO is opened non-blocking, so one no launcher holds open fails at once instead
    of hanging the namer.
    """
    try:
        fd = os.open(fifo, os.O_WRONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return False
    try:
        os.write(fd, text.encode("utf-8"))
        sleep(SUBMIT_SETTLE_SECONDS)
        os.write(fd, b"\r")
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def name_session(
    name: str,
    *,
    tmux_target: str | None = None,
    fifo: Path | None = None,
    prompt_file: Path | None = None,
    home: Path | None = None,
    ready_wait_seconds: float | None = None,
    confirm_wait_seconds: float | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> str | None:
    """Type ``/rename <name>`` into a newly started Codex, then confirm it from the index.

    Exactly one of ``tmux_target`` and ``fifo`` names the input path. On tmux it waits for
    Codex's idle footer first; the bare pty path has no screen, so it waits a fixed time.
    A ``prompt_file`` (a relaunch's resume prompt) is pasted only once the name is
    confirmed, so the ``/rename`` is not queued behind a turn; the file is removed either
    way. Returns None once Codex recorded the name, else the reason it did not.
    """
    home = home or codex_home()
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    ready_wait_seconds = READY_WAIT_SECONDS if ready_wait_seconds is None else ready_wait_seconds
    confirm_wait_seconds = CONFIRM_WAIT_SECONDS if confirm_wait_seconds is None else confirm_wait_seconds
    try:
        prompt = prompt_file.read_text(encoding="utf-8") if prompt_file is not None else None
    except OSError:
        prompt = None
    if prompt_file is not None:
        prompt_file.unlink(missing_ok=True)

    if tmux_target is not None:
        deadline = monotonic() + ready_wait_seconds
        while not _ready(tmux_target):
            if monotonic() >= deadline:
                return f"Codex never showed its input prompt within {ready_wait_seconds:.0f}s, so it was not named"
            sleep(POLL_SECONDS)
    else:
        sleep(FIFO_START_SECONDS)

    offset = _index_size(home)
    command = f"/rename {name}"
    if tmux_target is not None:
        typed = _type_tmux(tmux_target, command, sleep)
    elif fifo is not None:
        typed = _type_fifo(fifo, command, sleep)
    else:
        return "no input path to type into"
    if not typed:
        return "could not type the rename command into the session"

    deadline = monotonic() + confirm_wait_seconds
    while not _named_since(home, name, offset):
        if monotonic() >= deadline:
            return f"Codex did not record the name within {confirm_wait_seconds:.0f}s"
        sleep(POLL_SECONDS)

    if prompt and prompt.strip():
        if tmux_target is not None:
            from .background_attach import _paste

            delivered = _paste(tmux_target, prompt, sleep)
        else:
            delivered = fifo is not None and _type_fifo(fifo, prompt.removesuffix("\n"), sleep)
        if not delivered:
            return "the session was named, but the resume prompt could not be typed"
    return None


def _take_prompt() -> str | None:
    """Read and remove the resume prompt the session script left, and keep it from Codex's environment."""
    path = os.environ.pop(PROMPT_FILE_ENV, "")
    if not path:
        return None
    try:
        prompt = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    finally:
        Path(path).unlink(missing_ok=True)
    return prompt if prompt.strip() else None


_HELP_TIMEOUT_SECONDS = 10.0


def exclusive_process_flags(codex: str = "codex", cache_dir: Path | None = None) -> list[str]:
    """``["--no-daemon"]`` when the installed Codex offers it, else nothing.

    By default Codex 0.169 starts one shared app-server daemon that every TUI on the host
    connects to, so tool processes would descend from that shared server rather than from
    the session's own Codex. ``--no-daemon`` keeps each session in its own process. An
    older Codex without the option would refuse it, so it is passed only when ``codex
    --help`` lists it. The answer is cached per binary (resolved path, size, mtime), so the
    help runs once per Codex install, and the probe is bounded so a Codex that does not
    answer ``--help`` cannot stall a launch. The probe reads no stdin: the launch runs in
    the session's pane, and the probe must never take its keystrokes.
    """
    path = shutil.which(codex)
    if path is None:
        return []
    resolved = Path(path).resolve()
    try:
        stat = resolved.stat()
    except OSError:
        return []
    key = f"{resolved}\t{stat.st_size}\t{stat.st_mtime_ns}"
    cache = (cache_dir or _flags_cache_dir()) / "codex-exclusive-flags"
    try:
        cached_key, _, cached_flags = cache.read_text(encoding="utf-8").partition("\n")
        if cached_key == key:
            return cached_flags.split()
    except OSError:
        pass
    try:
        shown = subprocess.run(
            [path, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_HELP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    flags = ["--no-daemon"] if "--no-daemon" in shown.stdout else []
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(f"{key}\n{' '.join(flags)}", encoding="utf-8")
    except OSError:
        pass
    return flags


def _publisher_attach(slot: str, config: str, server_config: Sequence[str] = ()) -> list[str] | None:
    """The TUI's app-server attach arguments when a notification publisher accepts this launch.

    The session script hands the trampoline ``PUBLISHER_ENV`` only when it was built with a
    ``[codex.publisher] command``; with none, the publisher module is not even imported.
    docs/designs/codex-notification-publisher.md.
    """
    launch = os.environ.pop(PUBLISHER_ENV, "")
    if not launch:
        return None
    from .codex_publisher import attach

    try:
        return attach(launch, slot, os.environ.get(SESSION_NAME_ENV, "").strip() or slot, config, server_config)
    except (OSError, ValueError) as exc:
        output.warning(output.Tag.SESSION, "notify", f"Codex notifications are unavailable for this session: {exc}")
        return None


def _flags_cache_dir() -> Path:
    from .config import get_xdg_state_home

    return get_xdg_state_home()


def _codex_launch_model_flags(session_name: str, extra_args: list[str]) -> list[str]:
    policy = session_model.load_policy()
    if policy is None:
        return []
    return session_model.codex_launch_flags(
        policy,
        is_firstmate=session_model.is_firstmate_session(
            session_name, chief_session_name=session_model.read_firstmate_session_name()
        ),
        existing_args=extra_args,
    )


def warn_unrestored_model(extra_args: list[str]) -> None:
    has_model, has_effort = session_model._codex_existing_overrides(session_model._iter_option_args(extra_args))
    missing = [name for name, present in (("model", has_model), ("reasoning effort", has_effort)) if not present]
    if missing:
        output.warning(
            output.Tag.SESSION,
            "session",
            f"Could not restore the previous {', '.join(missing)}; this resume may use different settings.",
        )


def resume_model_flags(thread_id: str, extra_args: list[str]) -> list[str]:
    """Recover the last recorded turn's model settings for this exact thread."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", thread_id):
        warn_unrestored_model(extra_args)
        return []
    paths = list((codex_home() / "sessions").rglob(f"rollout-*{thread_id}.jsonl"))
    if len(paths) != 1:
        warn_unrestored_model(extra_args)
        return []
    latest = None
    try:
        with paths[0].open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "turn_context":
                    payload = event.get("payload")
                    if isinstance(payload, dict):
                        latest = payload
    except (OSError, UnicodeError):
        warn_unrestored_model(extra_args)
        return []
    if latest is None:
        warn_unrestored_model(extra_args)
        return []
    has_model, has_effort = session_model._codex_existing_overrides(session_model._iter_option_args(extra_args))
    flags = []
    model, effort = latest.get("model"), latest.get("effort")
    collaboration = latest.get("collaboration_mode")
    if effort is None and isinstance(collaboration, dict):
        settings = collaboration.get("settings")
        if isinstance(settings, dict):
            effort = settings.get("reasoning_effort")
    if not has_model and isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9._/-]+", model):
        flags.extend(["-m", model])
    if not has_effort and effort in ("minimal", "low", "medium", "high", "xhigh"):
        flags.extend(["-c", f'model_reasoning_effort="{effort}"'])
    warn_unrestored_model([*flags, *extra_args])
    return flags


def main(argv: list[str] | None = None) -> int:
    from .launch_permissions import codex_permission_config, codex_permission_flags, codex_workspace_config

    raw = list(sys.argv[1:] if argv is None else argv)
    with slot_writer_recovery.trampoline_launch_log() as close_launch_log:
        try:
            extra_args: list[str] = []
            if "--" in raw:
                sep = raw.index("--")
                extra_args = codex_passthrough_args(raw[sep + 1 :])
                raw = raw[:sep]
            start_fresh = None
            sandbox = False
            if len(raw) < 6 or raw[0] not in {"prepare", "launch"}:
                raise IdentityError("invalid Codex identity operation")
            args = raw[:6]
            rest = raw[6:]
            idx = 0
            while idx < len(rest):
                tok = rest[idx]
                if tok in {"-F", "--start-fresh"} and idx + 1 < len(rest):
                    start_fresh = rest[idx + 1]
                    idx += 2
                elif tok in {"-s", "--sandbox"}:
                    sandbox = True
                    idx += 1
                elif tok in {"-U", "--unlocked"}:
                    sandbox = False
                    idx += 1
                else:
                    raise IdentityError("invalid Codex identity operation")
            # Windows exec cannot preserve writer identity; recovery approval
            # obeys the same POSIX launch boundary as ordinary launches.
            if args[0] == "launch" and os.name != "posix":
                raise IdentityError("Codex writer exec identity unsupported on this platform")
            version = subprocess.run(["codex", "--version"], capture_output=True, text=True, check=False, timeout=10)
            match = re.fullmatch(r"codex-cli ([0-9.]+)\s*", version.stdout) if version.returncode == 0 else None
            session_name = os.environ.get(SESSION_NAME_ENV, "").strip() or None
            perm_flags = codex_permission_flags(sandbox=sandbox, extra_args=extra_args)
            workspace = (
                codex_workspace_config(Path(args[2]), session_name)
                if args[0] == "launch" and sandbox and perm_flags
                else []
            )
            target, config, record, token = prepare(
                Path(args[1]),
                Path(args[2]),
                args[3],
                fresh=args[4] == "true",
                route=args[5],
                client_version=match[1] if match else "unknown",
                start_fresh=start_fresh,
                name=session_name,
            )
            if args[0] == "launch":
                os.environ.pop(ATTACHED_ENV, None)
                os.environ[SLOT_RECORD_ENV] = record
                os.environ[LAUNCH_TOKEN_ENV] = token
                from .codex_control import start
                from .control_bridge import ControlBridgeUnavailableError

                try:
                    start(Path(record))
                except ControlBridgeUnavailableError as exc:
                    raise IdentityError(str(exc)) from exc
                attached = _publisher_attach(
                    args[3], config, [*codex_permission_config(sandbox=sandbox, extra_args=extra_args), *workspace]
                )
                own = attached or exclusive_process_flags()
                local_permissions = [] if attached else [*perm_flags, *workspace]
                saved_flags = resume_model_flags(target, extra_args) if target != "new" else []
                model_flags = saved_flags + _codex_launch_model_flags(
                    session_name or args[3], [*saved_flags, *extra_args]
                )
                command = ["codex", "-c", config, *UPDATE_CHECK_OFF, *local_permissions, *model_flags]
                command.extend(["resume", *own, target] if target != "new" else own)
                command.extend(extra_args)
                prompt = _take_prompt()
                if prompt:
                    command.append(prompt)
                # POSIX exec preserves pid and birth marker, including through
                # executable shims. No child can run before the reservation exists.
                from .session_launch.terminal import _exec_handoff

                close_launch_log()
                _exec_handoff(command[0], command)
            output.raw(Untagged.INTERNAL_REPLY, target)
            output.raw(Untagged.INTERNAL_REPLY, config)
            output.raw(Untagged.INTERNAL_REPLY, record)
            output.raw(Untagged.INTERNAL_REPLY, token)
        except IdentityError as exc:
            output.error(output.Tag.SESSION, "session", f"Codex identity unknown: {exc}")
            return 76 if raw[:1] == ["launch"] else 1
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            portalocker.LockException,
            subprocess.TimeoutExpired,
        ):
            # Never echo event payloads, child output, or exception text from JSON parsing.
            output.error(
                output.Tag.SESSION,
                "session",
                "Codex identity unknown: launch/resume refused; keep a live pane attached or inspect the slot record.",
            )
            return 76 if raw[:1] == ["launch"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
