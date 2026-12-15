"""Machine-local registry of live ``ai`` sessions and the iTerm2 pane each one occupies.

A record is written when ``ai c`` hands a session off (before the local exec into tmux,
before the remote dial) and is removed only when the session it describes is proved
gone. An iTerm2 quit hangs up the ssh client and detaches the tmux client, and neither
is evidence that the session itself ended, so neither removes a record.

Depends on: config.py, iterm2.py
"""

import contextlib
import fnmatch
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import portalocker

from . import config as _config
from . import iterm2 as _iterm2
from . import session as _session
from . import tmux_binary
from .atomic_file import replace_file
from .config import get_remote_machine, get_xdg_state_home

LOGGER = logging.getLogger(__name__)

#: Schema 2 added each record's ``exit`` and ``boot_id``. A schema-1 file is read with both
#: null and is written back as schema 2 by the next change, never by a read alone.
SCHEMA_VERSION = 2
_READABLE_SCHEMAS = (1, 2)
REGISTRY_FILENAME = "iterm2-sessions.json"
#: Why a session's previous run ended.
#: ``maintenance_wind_down`` is a clean exit a scheduled maintenance job asked for; it relaunches.
EXIT_CAUSES = ("manual_exit", "terminal_quit_or_crash", "host_reboot", "maintenance_wind_down", "unknown")
LINUX_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
#: Bound on the one read-only ``sysctl`` call that reads the macOS boot identity.
BOOT_ID_TIMEOUT_SECONDS = 5
#: Bound on the one AppleScript pass a refresh makes; iTerm2 that does not answer in
#: this long is skipped rather than waited on.
REFRESH_TIMEOUT_SECONDS = 5
#: The same bound for the refresh a launch hands to a detached process: nothing waits
#: on it, so it can outlast the slow tail of a loaded host (measured above 10 s).
DEFERRED_REFRESH_TIMEOUT_SECONDS = 60
#: Bound on one ``--probe-remote`` dial.
PROBE_TIMEOUT_SECONDS = 20
LOCAL_INVENTORY_TIMEOUT_SECONDS = 2

# ``ITERM_SESSION_ID`` is ``w<W>t<T>p<P>:<UUID>``.
_ITERM_SESSION_ID = re.compile(r"^w(\d+)t(\d+)p(\d+):([0-9A-Fa-f-]{8,})$")


class RegistryError(RuntimeError):
    """The registry file exists but cannot be used as a registry."""


def registry_path() -> Path:
    """Return the registry file path (``<XDG state>/iterm2-sessions.json``)."""
    return get_xdg_state_home() / REGISTRY_FILENAME


def parse_iterm_session_id(value: str | None) -> dict | None:
    """Parse ``ITERM_SESSION_ID`` into a position, or return None when absent or malformed."""
    match = _ITERM_SESSION_ID.match(value or "")
    if match is None:
        return None
    window, tab, pane, session_uuid = match.groups()
    return {"session_uuid": session_uuid, "window": int(window), "tab": int(tab), "pane": int(pane)}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty_registry() -> dict:
    return {"schema": SCHEMA_VERSION, "machine": _config.detect_machine_profile()["host_id"], "sessions": []}


def load_registry() -> dict:
    """Return the registry document; an absent file reads as an empty registry and is not created."""
    path = registry_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_registry()
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RegistryError(f"{path} is not valid JSON ({exc.msg}); move it aside to start a new registry") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("sessions"), list):
        raise RegistryError(f"{path} is not a session registry")
    if doc.get("schema") not in _READABLE_SCHEMAS:
        readable = " or ".join(str(s) for s in _READABLE_SCHEMAS)
        raise RegistryError(f"{path} has schema {doc.get('schema')!r}; this version reads schema {readable}")
    doc["schema"] = SCHEMA_VERSION
    for record in doc["sessions"]:
        if isinstance(record, dict):
            record.setdefault("exit", None)
    return doc


def current_boot_id() -> str | None:
    """This host's boot identity, or None when it cannot be read (and on Windows).

    Linux: the kernel's per-boot ``boot_id``. macOS: ``kern.bootsessionuuid``, read with
    one read-only ``sysctl`` call that only ever runs on macOS.
    """
    if sys.platform.startswith("linux"):
        try:
            return LINUX_BOOT_ID_PATH.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                capture_output=True,
                text=True,
                check=False,
                timeout=BOOT_ID_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return (result.stdout or "").strip() or None
    return None


@contextlib.contextmanager
def _locked(timeout: float | None = None) -> Iterator[Path]:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = path.with_name(f"{path.name}.lock")
    if timeout is not None:
        with portalocker.Lock(lock_path, mode="a", timeout=timeout):
            yield path
    else:
        with lock_path.open("a") as lock_fd:
            portalocker.lock(lock_fd, portalocker.LOCK_EX)
            try:
                yield path
            finally:
                portalocker.unlock(lock_fd)


def _write(path: Path, doc: dict) -> None:
    """Replace the registry atomically; mkstemp creates the temp file owner-only (0600)."""
    doc["machine"] = _config.detect_machine_profile()["host_id"]
    fd, temp_name = tempfile.mkstemp(prefix=".iterm2-sessions-", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        replace_file(temp_path, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _mutate(
    change: Callable[[dict], bool],
    *,
    dirty: bool = True,
    write_failure: Callable[[dict], None] | None = None,
    timeout: float | None = None,
    after_write: Callable[[], None] | None = None,
) -> None:
    """Apply ``change`` to the registry under the lock; it returns whether to write."""
    with _locked(timeout) as path:
        doc = load_registry()
        if change(doc):
            if dirty:
                doc["dirty_revision"] = doc.get("dirty_revision", 0) + 1
            try:
                _write(path, doc)
            except OSError:
                if write_failure is None:
                    raise
                write_failure(doc)
            else:
                if after_write is not None:
                    after_write()


def _remote_alias(record: dict) -> str | None:
    remote = record.get("remote")
    return remote.get("alias") if isinstance(remote, dict) else None


def _same_session(a: dict, b: dict) -> bool:
    return a.get("kind") == b.get("kind") and a.get("name") == b.get("name") and _remote_alias(a) == _remote_alias(b)


def _not_tracked_because(kind: str, name: str, config: dict) -> str | None:
    tracking = config["tracking"]
    if not config["enabled"]:
        return "[iterm2.persistence] enabled = false"
    if not tracking["enabled"]:
        return "[iterm2.persistence.tracking] enabled = false"
    if kind == "local" and not tracking["include_local"]:
        return "[iterm2.persistence.tracking] include_local = false"
    if kind == "remote" and not tracking["include_remote"]:
        return "[iterm2.persistence.tracking] include_remote = false"
    if tracking["include"] and not any(fnmatch.fnmatchcase(name, glob) for glob in tracking["include"]):
        return f"[iterm2.persistence.tracking] include {tracking['include']!r} has no matching glob"
    for glob in tracking["exclude"]:
        if fnmatch.fnmatchcase(name, glob):
            return f"[iterm2.persistence.tracking] exclude glob {glob!r} matches"
    return None


def _new_record(
    *,
    kind: str,
    name: str,
    relaunch_argv: list[str],
    cwd: str | None,
    remote: dict | None,
    iterm2: dict | None,
    launcher_pid: int | None,
) -> dict:
    from .session_run_state import family_for

    engine = relaunch_argv[1] if len(relaunch_argv) > 1 and Path(relaunch_argv[0]).stem == "ai" else None
    family = family_for(name, engine)
    now = _now()
    return {
        "id": str(uuid.uuid4()),
        "kind": kind,
        "name": name,
        **({"family": family} if family else {}),
        "relaunch_argv": list(relaunch_argv),
        "cwd": cwd,
        "remote": remote,
        "iterm2": iterm2,
        "launched_at": now,
        "refreshed_at": now,
        "launcher_pid": launcher_pid,
        "ended_at": None,
        "exit": None,
        "boot_id": current_boot_id(),
    }


DURABLE_FIELDS = (
    "restart",
    "relaunch",
    "relaunch_set_by",
    "relaunch_changed_at",
    "probe",
    "relaunched_boot_id",
    "boot_decision",
    "relaunch_decision",
    "run_state",
    "changed_at",
    "generation",
    "transition_seq",
    "boot_recipe",
    "supervisor_exit",
    "supervisor_identity",
    "wind_down",
    "exited_unroutable",
    "family",
    "canonical_name",
    "agent_identity",
    "owning_host",
    "ended_at",
    "exit",
    "boot_id",
)


def record_launch(
    *,
    kind: str,
    name: str,
    relaunch_argv: list[str],
    cwd: str | None,
    remote: dict | None,
    tty: str,
    iterm_session_id: str | None,
    launcher_pid: int,
    config: dict,
) -> dict | None:
    """Write one record for a launch and return it, or return None when config filters it out.

    A later launch of the same session replaces its earlier record, so one session has
    one record however often it is re-attached.
    """
    reason = _not_tracked_because(kind, name, config)
    if reason is not None:
        LOGGER.debug("session %s not recorded in the iTerm2 session registry: %s", name, reason)
        return None
    position = parse_iterm_session_id(iterm_session_id)
    record = _new_record(
        kind=kind,
        name=name,
        relaunch_argv=relaunch_argv,
        cwd=cwd,
        remote=remote,
        iterm2=None if position is None else {**position, "tty": tty or None},
        launcher_pid=launcher_pid,
    )

    def upsert(doc: dict) -> bool:
        for previous in doc["sessions"]:
            if _same_session(previous, record):
                for key in DURABLE_FIELDS:
                    if key in previous:
                        record[key] = previous[key]
        doc["sessions"] = [r for r in doc["sessions"] if not _same_session(r, record)] + [record]
        return True

    _mutate(upsert)
    return record


def _matches_ended_target(
    record: dict,
    *,
    kind: str | None,
    name: str | None,
    remote_alias: str | None,
    remote_session: str | None,
) -> bool:
    if kind is None or record.get("kind") != kind:
        return False
    if remote_session is not None:
        remote = record.get("remote")
        if not isinstance(remote, dict) or remote.get("session") != remote_session:
            return False
        return remote_alias is None or remote.get("alias") == remote_alias
    if name is not None:
        if record.get("name") != name:
            return False
        return remote_alias is None or _remote_alias(record) == remote_alias
    return False


def mark_ended(
    record_id: str,
    *,
    kind: str | None = None,
    name: str | None = None,
    remote_alias: str | None = None,
    remote_session: str | None = None,
    launcher_pid: int | None = None,
) -> None:
    """Mark a record as cleanly ended (a manual exit) so the next prune removes it."""
    if not registry_path().exists():
        return

    def mark(doc: dict) -> bool:
        from .session_run_state import full_exit

        target = next((r for r in doc["sessions"] if r.get("id") == record_id), None)
        if target is None and launcher_pid is not None:
            target = next((r for r in doc["sessions"] if r.get("launcher_pid") == launcher_pid), None)
        if target is None:
            target = next(
                (
                    r
                    for r in doc["sessions"]
                    if _matches_ended_target(
                        r,
                        kind=kind,
                        name=name,
                        remote_alias=remote_alias,
                        remote_session=remote_session,
                    )
                ),
                None,
            )
        if target is None or full_exit(target):
            return False
        now = _now()
        if not target.get("ended_at"):
            target["ended_at"] = now
        if target.get("exit") is None:
            target["exit"] = {"cause": "manual_exit", "at": now, "evidence": {"source": "on_clean_exit"}}
        return True

    _mutate(mark)


def record_exit(
    name_or_id: str,
    *,
    cause: str,
    evidence: dict,
    at: str | None = None,
    proved_dead: bool = False,
    _document: dict | None = None,
) -> list[dict]:
    """Set the ``exit`` of every record whose id or name is ``name_or_id``; return those records.

    Also sets ``ended_at`` when it is unset. An empty list means nothing matched and
    nothing was written.

    ``proved_dead`` (the restore sweep, which found the tmux session gone) also moves the run
    state to ``exited``: ``session_run_state.run_state`` reads ``run_state`` before ``exit``, so
    a record the sweep proved dead kept reading running for every reader. Without
    it the exit is evidence only, as a hook's ``-x`` report is: a hook never overrides the
    supervisor's run state or its transition sequence.
    """
    if cause not in EXIT_CAUSES:
        raise ValueError(f"cause must be one of {', '.join(EXIT_CAUSES)}, got {cause!r}")
    if _document is None and not registry_path().exists():
        return []
    stamp = at or _now()
    marked: list[dict] = []

    def mark(doc: dict) -> bool:
        from .session_run_state import full_exit

        for record in doc["sessions"]:
            if name_or_id in (record.get("id"), record.get("name")):
                if _document is None and full_exit(record):
                    continue
                record["exit"] = {"cause": cause, "at": stamp, "evidence": dict(evidence)}
                if not record.get("ended_at"):
                    record["ended_at"] = stamp
                if proved_dead and record.get("run_state") != "exited":
                    # Ordered after the stored transition, as an unsequenced manual one is: the
                    # supervisor that would have written it died with its tmux session.
                    record.update(
                        run_state="exited",
                        changed_at=stamp,
                        supervisor_exit=dict(record["exit"]),
                        transition_seq=max(time.monotonic_ns(), record.get("transition_seq", 0) + 1),
                    )
                marked.append(record)
        return bool(marked)

    if _document is None:
        _mutate(mark)
    else:
        mark(_document)
    return marked


def remove(record_ids: Iterable[str]) -> None:
    """Remove the records with these ids (ones a caller has already proved gone)."""
    ids = set(record_ids)
    if not ids or not registry_path().exists():
        return

    def drop(doc: dict) -> bool:
        kept = [r for r in doc["sessions"] if r.get("id") not in ids or r.get("boot_recipe")]
        changed = len(kept) != len(doc["sessions"])
        doc["sessions"] = kept
        return changed

    _mutate(drop)


@dataclass(frozen=True)
class TrackOutcome:
    """What recording a launch produced: the record id (None when not recorded) and any warning."""

    record_id: str | None
    warning: str | None = None


def track_launch(*, kind: str, name: str, relaunch_argv: list[str], remote: dict | None = None) -> TrackOutcome:
    """Record the launch running in this process, then refresh other records' positions if configured.

    Raises on any failure; the launcher turns that into one warning and launches anyway.
    """
    config = _iterm2.load_persistence_config()
    tty = _iterm2._current_pane_tty()
    record = record_launch(
        kind=kind,
        name=name,
        relaunch_argv=relaunch_argv,
        cwd=str(Path.cwd()),
        remote=remote,
        tty=tty,
        iterm_session_id=os.environ.get("ITERM_SESSION_ID"),
        launcher_pid=os.getpid(),
        config=config,
    )
    if record is None:
        return TrackOutcome(None)
    # Only from a launch running in an iTerm2 pane: elsewhere there is no pane to map and
    # the AppleScript call would ask for an Automation grant the user never gave.
    if config["tracking"]["refresh_on_launch"] and sys.platform == "darwin" and _iterm2._is_iterm2() and tty:
        # The new record is excluded: its session has no client yet, or (on a re-attach)
        # a client in the pane it is about to leave, so ITERM_SESSION_ID is the truth.
        # The pass is an Apple Event a busy iTerm2 can take seconds to answer, so it runs
        # in a detached process and the launch does not wait for it.
        return TrackOutcome(record["id"], _defer_refresh(record["id"]))
    return TrackOutcome(record["id"])


def _defer_refresh(skip_id: str) -> str | None:
    """Start ``ai internal refresh-iterm2-sessions <skip_id>`` detached; a warning if it could not start."""
    try:
        _iterm2._spawn_detached([sys.executable, "-m", "ai_cli.main", "internal", "refresh-iterm2-sessions", skip_id])
    except OSError as exc:
        return f"position refresh not started ({exc}); run `ai iterm2 sessions --refresh` to update positions"
    return None


def _tmux_absent_without_binary() -> bool | None:
    """Prove no user tmux server survived removal of its executable, or stay unknown."""
    import psutil

    try:
        user = psutil.Process().username()
        for process in psutil.process_iter(["name", "username", "status"]):
            info = process.info
            if info.get("status") in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                continue
            if info.get("username") not in {user, None}:
                continue
            if not info.get("name") or not info.get("username"):
                return None
            if info["name"].split(":", 1)[0].removesuffix(".exe") == "tmux":
                return None
    except (psutil.Error, OSError, SystemError):
        # SystemError: on POSIX, process_iter's name() reads the argv of a process named 15 or
        # more characters, and psutil on macOS can raise SystemError reading another process's
        # argv (sysctl KERN_PROCARGS2). The scan then cannot prove tmux gone.
        return None
    return False


def _local_session_alive(name: str, *, missing_binary_is_absent: bool = True) -> bool | None:
    """Probe exact tmux liveness on every discovered socket, optionally proving absence after executable removal.

    A session on a version-keyed upgrade socket is live too, so absence needs every socket's
    reply. Prune requires a tmux reply and disables the process-table fallback.
    """
    answers = []
    for socket in tmux_binary.discover_sockets():
        answer = _socket_session_alive(socket, name, missing_binary_is_absent=missing_binary_is_absent)
        if answer is True:
            return True
        answers.append(answer)
    return False if all(answer is False for answer in answers) else None


def local_tmux_inventory() -> tuple[set[str], bool]:
    """List sessions once across local sockets, with a shared deadline for absence proof."""
    names: set[str] = set()
    complete = True
    deadline = time.monotonic() + LOCAL_INVENTORY_TIMEOUT_SECONDS
    for socket in tmux_binary.discover_sockets():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return names, False
        try:
            result = subprocess.run(
                tmux_binary.argv_for_socket(socket, "list-sessions", "-F", "#{session_name}"),
                capture_output=True,
                text=True,
                check=False,
                timeout=remaining,
            )
        except FileNotFoundError:
            return names, False
        except (OSError, subprocess.TimeoutExpired):
            return names, False
        if result.returncode == 0:
            names.update(result.stdout.splitlines())
        elif result.returncode != 1 or not _tmux_reports_absence(result.stderr):
            complete = False
    return names, complete


def _tmux_reports_absence(error: str) -> bool:
    return any(reason in error for reason in ("can't find session", "no server running", "no sessions")) or (
        "error connecting" in error and "No such file or directory" in error
    )


def _socket_session_alive(socket: str, name: str, *, missing_binary_is_absent: bool) -> bool | None:
    try:
        result = subprocess.run(
            tmux_binary.argv_for_socket(socket, "has-session", "-t", f"={name}"),
            capture_output=True,
            check=False,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return _tmux_absent_without_binary() if missing_binary_is_absent else None
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return True
    if result.returncode != 1:
        return None
    error = result.stderr or b""
    if isinstance(error, bytes):
        error = error.decode("utf-8", errors="replace")
    return False if _tmux_reports_absence(error) else None


_TMUX_VERSION_MISMATCH_MARKERS = ("server exited unexpectedly", "protocol version mismatch")
_SESSION_PREFIXES = ("cx-r-", "c-r-", "g-r-", "p-r-", "cx-", "c-", "g-", "p-")


def _remote_ssh_prefix(config: dict, alias: str) -> list[str] | None:
    """Build the non-interactive SSH argv prefix for a remote alias, or None if unconfigured."""
    try:
        machine = get_remote_machine(config, alias)
    except ValueError:
        return None
    host = machine.get("vpn_host") or machine.get("host")
    if not host:
        return None
    ssh_args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", str(machine.get("port", 22))]
    if machine.get("identity_file"):
        ssh_args += ["-i", str(Path(machine["identity_file"]).expanduser())]
    ssh_args.append(f"{machine.get('user', 'ubuntu')}@{host}")
    return ssh_args


def _is_tmux_version_mismatch(stderr: object) -> bool:
    """Return True when tmux stderr indicates a client/server protocol mismatch rather than session absence."""
    if isinstance(stderr, bytes):
        text = stderr.decode("utf-8", errors="replace").lower()
    elif isinstance(stderr, str):
        text = stderr.lower()
    else:
        return False
    return any(marker in text for marker in _TMUX_VERSION_MISMATCH_MARKERS)


def _remote_session_alive(record: dict, config: dict) -> bool | None:
    """Ask the remote host's tmux for the session; None when the host could not be asked.

    tmux answers 1 for "no such session" and for "no server running", and either means
    the session is gone. ssh's own failures are 255 and prove nothing about the session.
    The command names the remote host's tmux, found by its own PATH: this host's
    ``[tmux] binary`` does not apply there. When a bare remote ``tmux`` reports a client/server
    version mismatch (for example system ``/usr/bin/tmux`` talking to a newer user-installed
    server), retry once with ``$HOME/.local/bin`` prepended on PATH and treat a persistent
    mismatch as inconclusive rather than dead.
    """
    remote = record.get("remote") or {}
    ssh_prefix = _remote_ssh_prefix(config, str(remote.get("alias") or ""))
    if ssh_prefix is None:
        return None
    target = shlex.quote("=" + remote["session"])
    ssh_args = [*ssh_prefix, f"{tmux_binary.REMOTE} has-session -t {target}"]
    try:
        result = subprocess.run(ssh_args, capture_output=True, check=False, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return True
    if result.returncode != 1:
        return None
    if not _is_tmux_version_mismatch(result.stderr):
        return False
    retry_args = [*ssh_prefix, f'PATH="$HOME/.local/bin:$PATH" {tmux_binary.REMOTE} has-session -t {target}']
    try:
        retry = subprocess.run(retry_args, capture_output=True, check=False, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if retry.returncode == 0:
        return True
    if retry.returncode == 1 and not _is_tmux_version_mismatch(retry.stderr):
        return False
    return None


def _parse_migration_renames(text: str) -> dict[str, str]:
    """Parse ``session-migrations.jsonl`` content into an ``old -> new`` rename map."""
    renames: dict[str, str] = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            old = row.get("old")
            new = row.get("new")
            if isinstance(old, str) and isinstance(new, str) and old and new and old != new:
                renames[old] = new
    return renames


def local_migration_renames() -> dict[str, str]:
    """Read this host's ``session-migrations.jsonl`` ledger as an ``old -> new`` map."""
    ledger = get_xdg_state_home() / "session-migrations.jsonl"
    try:
        text = ledger.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    return _parse_migration_renames(text)


def _remote_migration_renames(alias: str, config: dict) -> dict[str, str]:
    """Read the remote host's session-migrations ledger as an ``old -> new`` map."""
    ssh_prefix = _remote_ssh_prefix(config, alias)
    if ssh_prefix is None:
        return {}
    cmd = [
        *ssh_prefix,
        'cat "${XDG_STATE_HOME:-$HOME/.local/state}/ai-cli-utils/session-migrations.jsonl" 2>/dev/null || true',
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, check=False, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    raw = result.stdout
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        return {}
    return _parse_migration_renames(text)


def _follow_rename_chain(name: str, renames: dict[str, str]) -> str | None:
    """Follow transitive ``old -> new`` entries in ``renames`` with cycle protection."""
    current = name
    seen = {current}
    while current in renames:
        nxt = renames[current]
        if nxt in seen:
            break
        seen.add(nxt)
        current = nxt
    return current if current != name else None


def _resolve_renamed_session(session_name: str, renames: dict[str, str]) -> str | None:
    """Return the migrated remote tmux session name for ``session_name``, or None."""
    direct = _follow_rename_chain(session_name, renames)
    if direct is not None:
        return direct
    for prefix in _SESSION_PREFIXES:
        if session_name.startswith(prefix):
            base = session_name.removeprefix(prefix)
            migrated = _follow_rename_chain(base, renames)
            if migrated is not None:
                return migrated if migrated.startswith(_SESSION_PREFIXES) else f"{prefix}{migrated}"
    return None


def _probe_remote_record(
    record: dict, remote_config: dict, rename_cache: dict[str, dict[str, str]]
) -> tuple[bool | None, str | None]:
    """Probe whether ``record``'s remote tmux session is alive, following host-side renames."""
    alive = _remote_session_alive(record, remote_config)
    if alive is not False:
        return alive, None
    remote = record.get("remote") or {}
    old_session = str(remote.get("session") or "")
    alias = str(remote.get("alias") or "")
    if alias not in rename_cache:
        rename_cache[alias] = _remote_migration_renames(alias, remote_config)
    renamed = _resolve_renamed_session(old_session, rename_cache[alias])
    if not renamed:
        return False, None
    renamed_record = {**record, "remote": {**remote, "session": renamed}}
    renamed_alive = _remote_session_alive(renamed_record, remote_config)
    if renamed_alive is True:
        return True, renamed
    return renamed_alive, None


def _death_reason(
    record: dict,
    probe_remote: bool,
    remote_config: dict,
    *,
    rename_cache: dict[str, dict[str, str]] | None = None,
) -> tuple[str | None, str | None]:
    if record.get("kind") == "local":
        alive = _local_session_alive(str(record.get("name", "")), missing_binary_is_absent=False)
        return ("tmux session no longer exists" if alive is False else None), None
    if record.get("ended_at"):
        return "remote session exited cleanly", None
    if probe_remote and isinstance(record.get("remote"), dict) and record["remote"].get("session"):
        cache = {} if rename_cache is None else rename_cache
        alive, renamed = _probe_remote_record(record, remote_config, cache)
        if renamed is not None:
            return None, renamed
        return ("remote probe found no such tmux session" if alive is False else None), None
    return None, None


def _bare_probe_running(record: dict) -> bool:
    """A bare probe has no tmux session to ask, so its own process, in this boot, is the evidence."""
    import psutil

    recipe = record.get("boot_recipe") or {}
    pid = record.get("launcher_pid")
    return bool(
        (recipe.get("options") or {}).get("bare")
        and record.get("run_state") == "running"
        and record.get("boot_id") == current_boot_id()
        and isinstance(pid, int)
        and psutil.pid_exists(pid)
    )


def prune(
    *, probe_remote: bool = False, remote_config: dict | None = None, dry_run: bool = False
) -> list[tuple[dict, str]]:
    """Remove records whose session is proved gone; return each removed record with its reason.

    Local: ``tmux has-session`` fails (a detached session is alive). Remote: a clean exit
    was recorded, or ``probe_remote`` asked the remote tmux and it has no such session.
    When a remote session was renamed on its host and is still live under the migrated
    name, the record is kept and its ``remote.session`` (and matching ``name``) updated.
    A record with a boot recipe is kept for boot relaunch, unless it is a probe session's.
    With ``dry_run`` the same verdicts are returned and the registry is not written.
    """
    if not registry_path().exists():
        return []
    snapshot = load_registry()["sessions"]
    verdicts: dict[str, str] = {}
    renames_to_apply: dict[str, tuple[str, str]] = {}
    rename_cache: dict[str, dict[str, str]] = {}
    for record in snapshot:
        reason, renamed = _death_reason(record, probe_remote, remote_config or {}, rename_cache=rename_cache)
        rid = record.get("id")
        if reason is not None and rid:
            verdicts[rid] = reason
        elif renamed is not None and rid:
            old_session = str((record.get("remote") or {}).get("session") or "")
            renames_to_apply[rid] = (old_session, renamed)
    removed: list[tuple[dict, str]] = []
    if (not verdicts and not renames_to_apply) or dry_run:
        return [(record, verdicts[record.get("id")]) for record in snapshot if record.get("id") in verdicts]

    def apply(doc: dict) -> bool:
        kept = []
        changed = False
        for record in doc["sessions"]:
            rid = record.get("id")
            prunable = not record.get("boot_recipe") or (record.get("probe") and not _bare_probe_running(record))
            if rid in verdicts and prunable:
                removed.append((record, verdicts[rid]))
                changed = True
                continue
            if rid in renames_to_apply and isinstance(record.get("remote"), dict):
                old_session, new_session = renames_to_apply[rid]
                if record["remote"].get("session") == old_session:
                    record["remote"]["session"] = new_session
                    if record.get("name") == old_session:
                        record["name"] = new_session
                    argv = record.get("relaunch_argv")
                    if isinstance(argv, list) and argv:
                        old_base = old_session
                        new_base = new_session
                        for prefix in _SESSION_PREFIXES:
                            if old_session.startswith(prefix):
                                old_base = old_session.removeprefix(prefix)
                                break
                        for prefix in _SESSION_PREFIXES:
                            if new_session.startswith(prefix):
                                new_base = new_session.removeprefix(prefix)
                                break
                        replacements = {old_session: new_session, old_base: new_base}
                        record["relaunch_argv"] = [
                            replacements.get(arg, arg) if isinstance(arg, str) else arg for arg in argv
                        ]
                    changed = True
            kept.append(record)
        doc["sessions"] = kept
        return changed

    _mutate(apply)
    return removed


def _launcher_tty(record: dict) -> str:
    """The controlling tty of a still-running launcher (the live ssh client's pane), or ""."""
    import psutil

    pid = record.get("launcher_pid")
    if not isinstance(pid, int):
        return ""
    try:
        proc = psutil.Process(pid)
        launched = datetime.strptime(str(record.get("launched_at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        # A process younger than the launch is an unrelated one that reused the pid.
        if proc.create_time() > launched.timestamp() + 1:
            return ""
        return proc.terminal() or ""
    except (psutil.Error, AttributeError, ValueError):
        return ""


def _current_tty(record: dict) -> str:
    if record.get("kind") == "local":
        try:
            return _iterm2._iterm_pane_tty_for_tmux_session(str(record.get("name", "")))
        except OSError:
            return ""
    return _launcher_tty(record)


@dataclass(frozen=True)
class RefreshOutcome:
    """Result of one position refresh: how many records moved, or why the pass was skipped."""

    updated: int
    total: int
    skipped: str | None = None

    def summary(self) -> str:
        return self.skipped or f"refreshed {self.updated} of {self.total} recorded position(s)"


def refresh(skip_ids: Iterable[str] = (), *, timeout: float = REFRESH_TIMEOUT_SECONDS) -> RefreshOutcome:
    """Update each record's window/tab/pane from the pane its session occupies now.

    One AppleScript pass maps every iTerm2 pane's tty to its position. A record whose
    current tty is not found keeps its last known position. When iTerm2 cannot be asked
    the registry is left exactly as it was.
    """
    if not registry_path().exists():
        return RefreshOutcome(0, 0)
    skip = set(skip_ids)
    records = [r for r in load_registry()["sessions"] if r.get("id") not in skip]
    if not records:
        return RefreshOutcome(0, 0)
    if sys.platform != "darwin":
        return RefreshOutcome(0, len(records), "refresh skipped (iTerm2 is macOS-only)")
    current = {r["id"]: tty for r in records if (tty := _current_tty(r))}
    try:
        panes = _iterm2._iterm2_panes_by_tty(timeout)
    except _iterm2.Iterm2PaneLookupError as exc:
        return RefreshOutcome(0, len(records), f"refresh skipped ({exc})")
    positions = {record_id: {**panes[tty], "tty": tty} for record_id, tty in current.items() if tty in panes}
    if not positions:
        return RefreshOutcome(0, len(records))
    now = _now()
    updated: list[str] = []

    def apply(doc: dict) -> bool:
        for record in doc["sessions"]:
            position = positions.get(record.get("id"))
            if position is not None:
                record["iterm2"] = position
                record["refreshed_at"] = now
                updated.append(record["id"])
        return bool(updated)

    _mutate(apply)
    return RefreshOutcome(len(updated), len(records))


# --- Adopting sessions that predate the registry (D-10) ------------------------------

#: Bound on the one ``tmux list-sessions`` call adoption makes.
ADOPT_TMUX_TIMEOUT_SECONDS = 5
# A short-flag cluster carrying -R (``-R``, ``-Rr``); ``--remote`` is matched exactly.
_REMOTE_SHORT_FLAG = re.compile(r"^-[A-Za-z]*R[A-Za-z]*$")


class AdoptRefused(RuntimeError):
    """Configuration turns tracking off, so nothing may be adopted; the message names the key."""


@dataclass
class AdoptLine:
    """One candidate session and what adoption did (or, in a dry run, would do) with it."""

    verdict: str  # "adopted" | "already recorded" | "skipped"
    label: str
    reason: str = ""
    record: dict | None = None
    note: str = ""
    tty: str = ""
    started: float | None = None  # the launcher process's start time (remote)


@dataclass(frozen=True)
class AdoptOutcome:
    lines: list[AdoptLine]
    notes: list[str]

    def count(self, verdict: str) -> int:
        return sum(1 for line in self.lines if line.verdict == verdict)


def _is_slot(value: str) -> bool:
    """A slot a launch maps back to one existing session: ``N``, ``<label>-N``, or a human-named one."""
    from .name_registry import discover, known_names

    if not value:
        return False
    tail = value.rsplit("-", 1)[-1]
    if value.isdigit() or tail.isdigit():
        return True
    try:
        registry = discover().registry
    except RuntimeError:
        registry = None
    return tail.isalpha() and tail in known_names(registry)


def _local_candidate(name: str, projects: dict[str, str]) -> AdoptLine:
    """Derive the ``ai c -p <project> <slot>`` that re-attaches tmux session ``name``.

    The prefix and the slot are split against the registered prefixes, never by
    position: prefixes and slot names both contain hyphens, so only a registry match
    tells them apart, and anything but exactly one match is skipped.
    """
    if name.casefold().startswith("c-r-"):
        return AdoptLine(
            "skipped", name, "c-r- names a session another machine launched here; that machine re-attaches it"
        )
    body = name[2:]
    matches = [
        (prefix, project, body[len(prefix) + 1 :])
        for prefix, project in sorted(projects.items())
        if body.casefold().startswith(f"{prefix}-") and _is_slot(body[len(prefix) + 1 :])
    ]
    if not matches:
        return AdoptLine("skipped", name, "no registered project prefix splits it into c-<prefix>-<n>")
    if len(matches) > 1:
        return AdoptLine("skipped", name, f"ambiguous: prefixes {', '.join(m[0] for m in matches)} all match")
    prefix, project, slot = matches[0]
    # The relaunch resolves -p exactly this way; proving it lands on the same prefix is
    # what makes `ai c -p <project> <slot>` re-attach this session rather than mint one.
    try:
        resolved = _config.resolve_project_prefix_by_name(_config.resolve_project_alias(project))
    except _config.ProjectPrefixError as exc:
        return AdoptLine("skipped", name, f"-p {project} does not resolve ({exc})")
    if resolved.casefold() != prefix:
        return AdoptLine("skipped", name, f"-p {project} resolves to prefix {resolved!r}, not {prefix!r}")
    record = _new_record(
        kind="local",
        name=name,
        relaunch_argv=["ai", "c", "-p", project, slot],
        cwd=None,
        remote=None,
        iterm2=None,
        launcher_pid=None,
    )
    return AdoptLine("adopted", name, record=record)


def _local_candidates() -> tuple[list[AdoptLine], list[str]]:
    try:
        result = subprocess.run(
            tmux_binary.argv("list-sessions", "-F", "#{session_name}"),
            capture_output=True,
            text=True,
            check=False,
            timeout=ADOPT_TMUX_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], [f"local sessions not scanned (tmux could not be run: {exc})"]
    # tmux exits 1 with "no server running" when there are no sessions at all.
    listed = (result.stdout or "").splitlines() if result.returncode == 0 else []
    names = [n for n in listed if n.startswith("c-")]
    if not names:
        return [], []
    try:
        projects = _config.registered_project_names()
    except _config.ProjectPrefixError as exc:
        return [AdoptLine("skipped", n, f"project registry unreadable ({exc})") for n in names], []
    return [_local_candidate(n, projects) for n in names], []


def _ai_args(cmdline: list[str] | None) -> list[str] | None:
    """The arguments after ``ai`` when ``cmdline`` runs the ``ai`` entry point, else None."""
    if not cmdline:
        return None
    if Path(cmdline[0]).stem.lower() == "ai":
        return list(cmdline[1:])
    if len(cmdline) > 1 and Path(cmdline[0]).stem.lower().startswith("python") and Path(cmdline[1]).stem == "ai":
        return list(cmdline[2:])
    return None


def _is_remote_launch(args: list[str]) -> bool:
    return bool(args) and args[0] == "c" and any(a == "--remote" or _REMOTE_SHORT_FLAG.match(a) for a in args[1:])


def _remote_session(project: str, slot: str) -> tuple[str | None, str]:
    """The remote tmux name the launcher derives for an explicit slot, or (None, why not)."""
    if not project:
        return None, "no -p in the argv, so the remote prefix came from the launcher's directory"
    if not slot.isdigit():
        return None, "no numeric slot in the argv, so the remote host allocated it"
    try:
        prefix = _config.resolve_project_prefix_by_name(_config.resolve_project_alias(project))
    except _config.ProjectPrefixError as exc:
        return None, f"-p {project} does not resolve ({exc})"
    return _session._new_session_display_name("c", prefix, slot, True), ""


def _remote_candidate(
    proc, args: list[str], parse_launch: Callable[[list[str]], dict], remote_config: dict
) -> AdoptLine:
    pid = proc.info["pid"]
    label = f"pid {pid}"
    try:
        params = parse_launch(args[1:])
    except ValueError as exc:
        return AdoptLine("skipped", label, f"argv does not parse as ai c -R ({exc})")
    if not params.get("remote"):
        return AdoptLine("skipped", label, "argv does not parse as an ai c -R invocation")
    extra = params.get("extra_args") or []
    slot = str(params.get("name") or (extra[0] if extra else ""))
    try:
        alias = _config.resolve_remote_machine_alias(remote_config, str(params.get("remote_machine") or ""))
    except _config.RemoteMachineError as exc:
        return AdoptLine("skipped", label, f"remote machine does not resolve ({exc})")
    session, why = _remote_session(str(params.get("project") or ""), slot)
    import psutil

    relaunch_argv = ["ai", *args]
    try:
        cwd = proc.cwd()
    except (psutil.Error, OSError):
        cwd = None
    record = _new_record(
        kind="remote",
        name=session or shlex.join(relaunch_argv),
        relaunch_argv=relaunch_argv,
        cwd=cwd,
        remote={"alias": alias, "session": session},
        iterm2=None,
        launcher_pid=pid,
    )
    note = "" if session else f"remote session unknown: {why}"
    return AdoptLine(
        "adopted",
        session or label,
        record=record,
        note=note,
        tty=proc.info.get("terminal") or "",
        started=proc.info.get("create_time"),
    )


def _remote_candidates(parse_launch: Callable[[list[str]], dict], remote_config: dict) -> list[AdoptLine]:
    """One line per live ``ai c -R`` launcher (never its ssh child), from one process pass."""
    import psutil

    me = os.getpid()
    try:
        user = psutil.Process(me).username()
    except psutil.Error:
        user = None
    lines: list[AdoptLine] = []
    # Arguments and name are read below, not by process_iter, so a failing read affects only that
    # process instead of ending the scan. psutil on macOS can raise SystemError reading another
    # process's arguments (sysctl KERN_PROCARGS2), and name() reads them too for a name of 15 or
    # more characters.
    procs = psutil.process_iter(["pid", "terminal", "username", "create_time"])
    for proc in sorted(procs, key=lambda p: p.info["pid"]):
        info = proc.info
        if info["pid"] == me:
            continue
        try:
            cmdline = proc.cmdline()
        except (psutil.AccessDenied, psutil.ZombieProcess, OSError, SystemError):
            cmdline = None
        except psutil.NoSuchProcess:
            continue
        if cmdline is None:
            # Unreadable argv. Reported only where it could be a launcher (this user's
            # python or ai process on a terminal), and never guessed at.
            try:
                name = proc.name().lower()
            except (psutil.Error, OSError, SystemError):
                name = ""
            if info.get("terminal") and info.get("username") == user and ("python" in name or name == "ai"):
                lines.append(AdoptLine("skipped", f"pid {info['pid']}", "argv cannot be read"))
            continue
        args = _ai_args(cmdline)
        if args is not None and _is_remote_launch(args):
            lines.append(_remote_candidate(proc, args, parse_launch, remote_config))
    return lines


def _already_recorded(existing: dict, line: AdoptLine) -> bool:
    """Same kind and name, or (remote) the same launcher process a launch already recorded.

    A pid match counts only when the record was written after the process started, so a
    record left by an earlier process that held the same pid is not mistaken for it.
    """
    record = line.record or {}
    if _same_session(existing, record):
        return True
    if record.get("kind") != "remote" or existing.get("kind") != "remote" or line.started is None:
        return False
    if existing.get("launcher_pid") != record.get("launcher_pid"):
        return False
    try:
        written = datetime.strptime(str(existing.get("launched_at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    return written.timestamp() + 1 >= line.started


def _fill_positions(lines: list[AdoptLine]) -> list[str]:
    """Set each new record's iTerm2 position from its tty, in one AppleScript pass (macOS)."""
    for line in lines:
        if line.record is not None and line.record["kind"] == "local":
            try:
                line.tty = _iterm2._iterm_pane_tty_for_tmux_session(line.record["name"])
            except OSError:
                line.tty = ""
    wanted = [line for line in lines if line.record is not None and line.tty]
    if not wanted or sys.platform != "darwin":
        return []
    try:
        panes = _iterm2._iterm2_panes_by_tty(REFRESH_TIMEOUT_SECONDS)
    except _iterm2.Iterm2PaneLookupError as exc:
        return [f"positions not read ({exc}); run `ai iterm2 sessions --refresh` once iTerm2 answers"]
    for line in wanted:
        if line.record is not None and line.tty in panes:
            line.record["iterm2"] = {**panes[line.tty], "tty": line.tty}
    return []


def adopt(*, parse_launch: Callable[[list[str]], dict], remote_config: dict, dry_run: bool = False) -> AdoptOutcome:
    """Record the live ``ai c`` sessions that have no record yet (they predate the registry).

    Local: every tmux session named ``c-<prefix>-<n>``. Remote: every live process whose
    argv is an ``ai c -R`` launch, read with ``parse_launch`` (the ``ai c`` option
    parser). A session already recorded is left unchanged; a candidate whose relaunch
    command cannot be derived is skipped with the reason. With ``dry_run`` the same
    verdicts are returned and nothing is written or created.
    """
    config = _iterm2.load_persistence_config()
    if not config["enabled"]:
        raise AdoptRefused("[iterm2.persistence] enabled = false")
    if not config["tracking"]["enabled"]:
        raise AdoptRefused("[iterm2.persistence.tracking] enabled = false")
    lines, notes = _local_candidates()
    lines += _remote_candidates(parse_launch, remote_config)
    for line in lines:
        if line.record is not None and (rule := _not_tracked_because(line.record["kind"], line.record["name"], config)):
            line.verdict, line.reason, line.record = "skipped", rule, None
    notes += _fill_positions(lines)

    def classify(doc: dict) -> bool:
        added = False
        for line in lines:
            if line.record is None:
                continue
            if any(_already_recorded(existing, line) for existing in doc["sessions"]):
                line.verdict = "already recorded"
            else:
                doc["sessions"].append(line.record)
                added = True
        return added

    if dry_run:
        classify(load_registry())
    else:
        _mutate(classify)
    return AdoptOutcome(lines, notes)
