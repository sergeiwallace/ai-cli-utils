"""VPN-aware transport switching for remote sessions.

Depends on: config.py, session_script.py, messaging.py, process_manager.py (lazy).
"""

import asyncio
import contextlib
import json
import os
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import portalocker
import psutil

from . import output as _out
from .atomic_file import replace_file
from .config import get_xdg_state_home
from .output import Tag, Untagged
from .session_restart import _atomic_json
from .session_script import _current_update_commit

# Module-level alias so tests can patch _monotonic without affecting asyncio internals
_monotonic = time.monotonic

#: Terminal modes a remote ``tmux`` or agent turns ON for the duration of a session and
#: turns back OFF only on its own clean exit. A dropped connection never gives it that
#: chance, so the LOCAL terminal keeps them and starts reading ordinary input as protocol:
#: mouse motion arrives as a typed ``CSI < 35 ; 66 ; 6 M``, a paste arrives wrapped in
#: ``200~``/``201~``, and switching windows emits a stray ``I`` or ``O``. The operator's
#: only recourse was killing the terminal.
#:
#: The whole set goes out unconditionally rather than being tracked, because the disable
#: form is idempotent and harmless for a mode that was never set -- and tracking would
#: require knowing what the remote did, which is exactly what a dropped connection denies.
#: Tracking modes are disabled BEFORE their coordinate encodings: clearing the encoding
#: first can leave a report already in flight to be decoded the old way.
_TERMINAL_RESTORE = (
    "\x1b[?1000l"  # mouse: X10/normal tracking
    "\x1b[?1002l"  # mouse: button-event tracking
    "\x1b[?1003l"  # mouse: any-event (motion) tracking
    "\x1b[?1005l"  # mouse: UTF-8 coordinate encoding
    "\x1b[?1006l"  # mouse: SGR coordinate encoding -- the one in the report
    "\x1b[?1015l"  # mouse: urxvt coordinate encoding
    "\x1b[?1004l"  # focus in/out reporting
    "\x1b[?2004l"  # bracketed paste
    # The kitty keyboard protocol keeps one flag stack per screen, and every agent that
    # died without popping leaves an entry: a pop larger than the stack empties it and
    # resets its flags, so it runs on the alternate screen and again on the main one.
    "\x1b[<99u"  # empty the alternate screen's kitty keyboard stack
    "\x1b[?1049l"  # leave the alternate screen
    "\x1b[<99u"  # empty the main screen's kitty keyboard stack
    "\x1b[?7h"  # re-enable autowrap
    "\x1b[?25h"  # show the cursor
    "\x1b[>4;0m"  # xterm modifyOtherKeys off
    "\x1b[0m"  # reset colour and attribute state
)


_WINDOWS_STD_INPUT_HANDLE = -10


def flush_terminal_input(stdin=None) -> None:
    """Discard unread bytes queued on a terminal input stream.

    Best-effort and OS-agnostic: uses ``termios.tcflush(..., TCIFLUSH)`` on POSIX
    and ``FlushConsoleInputBuffer`` on Windows consoles, doing nothing when *stdin*
    is not a terminal.
    """
    target = sys.stdin if stdin is None else stdin
    if target is None or not _out.stream_is_tty(file=target):
        return
    if os.name == "nt":
        try:
            import ctypes

            win_dll = getattr(ctypes, "WinDLL", None)
            if win_dll is None:
                return
            kernel32 = win_dll("kernel32", use_last_error=True)
            get_std_handle = kernel32.GetStdHandle
            get_std_handle.argtypes = [ctypes.c_uint32]
            get_std_handle.restype = ctypes.c_void_p
            flush_buffer = kernel32.FlushConsoleInputBuffer
            flush_buffer.argtypes = [ctypes.c_void_p]
            flush_buffer.restype = ctypes.c_int
            handle = get_std_handle(_WINDOWS_STD_INPUT_HANDLE & 0xFFFFFFFF)
            invalid_handle = ctypes.c_void_p(-1).value
            if handle and handle != invalid_handle:
                flush_buffer(handle)
        except (ImportError, AttributeError, OSError, ValueError):
            pass
        return
    try:
        import termios
    except ImportError:
        return
    with contextlib.suppress(termios.error, OSError, ValueError, AttributeError):
        termios.tcflush(target.fileno(), termios.TCIFLUSH)


def restore_terminal(stream=None) -> None:
    """Undo the terminal modes a remote session left set, on the way out.

    Writes nothing unless *stream* is a real terminal. These are control sequences, so a
    redirected or piped run would otherwise corrupt its own output with them -- and a run
    that is not attached to a terminal has no terminal state to repair in the first place.
    """
    try:
        if not _out.stream_is_tty(file=stream):
            return
        _out.raw(Untagged.TERMINAL_CONTROL, _TERMINAL_RESTORE, file=stream, nl=False)
        # After autowrap is back on: restore OPOST/ONLCR and fence a fresh row.
        _out.reclaim_terminal(stream)
    except (OSError, ValueError):
        # A stream already closed or detached by the time we unwind is not worth raising
        # over: the session has ended and there is no longer anything to protect.
        pass


#: ssh exit codes that mean the OPERATOR ended the session, so reconnecting would fight the
#: user rather than help. 0 is a clean detach or a finished remote command; 130 is SIGINT.
#: Everything else -- 255 above all, which is ssh's own "connection failed or was lost" --
#: is a transport failure, and the remote tmux session is still sitting there detached.
_SSH_OPERATOR_EXIT_CODES = frozenset({0, 130})

#: The exit status the remote ``ai`` uses when it refused to launch (a missing chief home, a
#: session that must be migrated first, ...). ssh relays it unchanged, and it is not a
#: dropped link: every reattach would be refused the same way, so the ladder stops on it.
#: 78 is ``EX_CONFIG`` from BSD ``sysexits.h``; neither ssh nor tmux exits with it.
REMOTE_LAUNCH_REFUSED_EXIT = 78

#: Default remote ``ai`` exit codes that are terminal for every engine (never a dropped link).
#: Callers may pass additional engine-specific terminal codes (for example exit 77 for
#: Antigravity headless empty-print results) via ``terminal_exit_codes``.
DEFAULT_REMOTE_TERMINAL_EXIT_CODES: frozenset[int] = frozenset({REMOTE_LAUNCH_REFUSED_EXIT})

#: stderr text that marks a failed attempt as a CREDENTIAL fault rather than a lost link.
#: ssh exits 255 for both, so its own stderr and its ``ProxyCommand``'s (which inherits it)
#: are the only place the two differ. Matched case-insensitively.
DEFAULT_AUTH_FAULT_PATTERNS = (
    r"token (has |is )?expired",
    r"expiredtoken",
    r"refresh failed",
    r"unauthorizedexception",
    r"sso session.*expired",
    r"permission denied \(",
)

DEFAULT_NETWORK_FAULT_PATTERNS = (
    r"network is unreachable",
    r"network is down",
    r"no route to host",
    r"host is down",
    r"could not resolve hostname",
    r"temporary failure in name resolution",
    r"name or service not known",
    r"nodename nor servname provided",
    r"no such host is known",
    r"connection timed out",
    r"operation timed out",
    r"could not connect to the endpoint url",
)

DEFAULT_LOCAL_FAULT_PATTERNS = (r"timed out during banner exchange",)

_OVERLOADED_LOAD_PER_CORE = 2.0

_STDERR_TAIL_LINES = 20


class _StderrTee:
    """Capture a transport attempt's stderr while still relaying it live to the operator.

    The child writes to a temporary FILE rather than a pipe: a ``ControlPersist`` master
    or a ``ProxyCommand`` it forks inherits the descriptor and can outlive the attempt, and
    a pipe reader would then wait for an EOF that never comes. Tailing a file needs no EOF.
    """

    def __init__(self) -> None:
        fd, path = tempfile.mkstemp(prefix="ai-ssh-stderr-")
        self._path = Path(path)
        self.sink = os.fdopen(fd, "wb", buffering=0)
        self._reader = self._path.open("rb")
        self._pending = b""
        self.ended_mid_line = False
        self.lines: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._follow, daemon=True)
        self._thread.start()

    def _drain(self, final: bool = False) -> None:
        self._pending += self._reader.read()
        *complete, self._pending = self._pending.split(b"\n")
        if final and self._pending:
            self.ended_mid_line = True
            complete.append(self._pending)
            self._pending = b""
        text = "\n".join(line.decode(errors="replace").rstrip("\r") for line in complete)
        if text.strip():
            _out.relay(Tag.TRANSPORT, "connect", text)
            self.lines.extend(line for line in text.splitlines() if line.strip())

    def _follow(self) -> None:
        while not self._stop.wait(0.1):
            with contextlib.suppress(OSError, ValueError):
                self._drain()

    def close(self) -> None:
        """Stop following and relay what is left."""
        self._stop.set()
        self._thread.join()
        with contextlib.suppress(OSError, ValueError):
            self._drain(final=True)
        for handle in (self.sink, self._reader):
            with contextlib.suppress(OSError):
                handle.close()
        # A surviving ControlPersist master may still hold the file open; on Windows that
        # blocks the unlink, and a leftover temp file is not worth failing over.
        with contextlib.suppress(OSError):
            self._path.unlink()


@contextlib.contextmanager
def _logged_transport_stderr():
    """Keep transport stderr in the output sink without taking over the terminal."""
    tee = None
    with contextlib.suppress(OSError):
        tee = _StderrTee()
    with _out.foreign_terminal():
        try:
            yield tee
        finally:
            if tee is not None:
                tee.close()


class _Terminated(SystemExit):
    """A SIGTERM or SIGHUP the runner unwound for; the process exits ``128 + signum``."""

    def __init__(self, signum: int) -> None:
        super().__init__(128 + signum)
        self.signum = signum


#: The signals that end a remote session's launcher. Windows has no SIGHUP.
_TERMINATION_SIGNALS = tuple(getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name))


@contextlib.contextmanager
def _terminate_after_child():
    """Turn SIGTERM and SIGHUP into an unwind that lets the attached child exit first.

    With no handler, either signal ended Python inside the ssh call, so the runner's
    ``finally`` never restored the terminal, ran the cleanup or recorded an outcome.
    Raising from the handler is worse: ``subprocess.call`` SIGKILLs its
    child on any exception, and a killed ssh never takes the terminal out of raw mode.
    So while a child runs, the handler only forwards the signal to it and returns; the
    wait then finishes on the child's own exit, and the yielded check raises
    :class:`_Terminated` from the loop. With no child running it raises at once.

    Yields that check. Signal handlers can only be set from the main thread; elsewhere
    the check never fires and the default actions stand.
    """
    pending: list[int] = []

    def check() -> None:
        if pending:
            raise _Terminated(pending[0])

    if threading.current_thread() is not threading.main_thread():
        yield check
        return

    def forward(signum: int, _frame: object) -> None:
        pending.append(signum)
        children = psutil.Process().children()
        for child in children:
            with contextlib.suppress(psutil.Error):
                child.send_signal(signum)
        if not children:
            raise _Terminated(signum)

    previous = {signum: signal.signal(signum, forward) for signum in _TERMINATION_SIGNALS}
    try:
        yield check
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _matches_any(stderr_tail: str, patterns: Sequence[str]) -> bool:
    return any(re.search(pattern, stderr_tail, re.IGNORECASE) for pattern in patterns)


class _OutageWait:
    """A fault class that waits on its own bounded clock instead of spending the attempt budget.

    A credential fault and a down local network both fail every reattach in seconds, and
    neither is fixed by retrying sooner, so each gets a slower backoff for up to
    ``wait_seconds`` of continuous failure. Any other outcome resets it.

    ``signal_exits`` also matches an attempt whose ssh child was killed by a signal
    (a negative return code), which carries no stderr to match.
    """

    def __init__(
        self,
        cause: str,
        patterns: Sequence[str],
        wait_seconds: float,
        backoff_seconds: float,
        max_backoff_seconds: float,
        *,
        faults: int = 0,
        elapsed: float | None = None,
        delay: float | None = None,
        signal_exits: bool = False,
    ) -> None:
        self.cause = cause
        self.signal_exits = signal_exits
        self.patterns = tuple(patterns)
        self.wait_seconds = float(wait_seconds)
        self.backoff_seconds = float(backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self.faults = faults
        self.since: float | None = (_monotonic() - float(elapsed)) if elapsed is not None else None
        self.delay = float(delay) if delay is not None else self.backoff_seconds

    @property
    def verdict(self) -> str:
        return f"awaiting_{self.cause}"

    def matches(self, returncode: int, stderr_tail: str) -> bool:
        return (self.signal_exits and returncode < 0) or _matches_any(stderr_tail, self.patterns)

    def elapsed(self) -> float | None:
        return (_monotonic() - self.since) if self.since is not None else None

    def reset(self) -> None:
        self.since = None
        self.delay = self.backoff_seconds

    def begin(self) -> float:
        """Count one more fault and return how long this outage has lasted."""
        self.faults += 1
        if self.since is None:
            self.since = _monotonic()
        return _monotonic() - self.since

    def advance(self) -> None:
        self.delay = min(self.delay * 2, self.max_backoff_seconds)


def _outage_wait_handoff(waits: Sequence[_OutageWait]) -> dict[str, Any]:
    """Each wait's progress, for a reconnect ladder handed to a re-exec'd launcher."""
    fields: dict[str, Any] = {}
    for wait in waits:
        fields[f"{wait.cause}_faults"] = wait.faults
        fields[f"{wait.cause}_elapsed"] = wait.elapsed()
        fields[f"{wait.cause}_delay"] = wait.delay
    return fields


def _match_outage_wait(waits: Sequence[_OutageWait], returncode: int, stderr_tail: str) -> _OutageWait | None:
    """The first wait that matches the attempt's exit and stderr; every other wait's outage ends."""
    matched = next((wait for wait in waits if wait.matches(returncode, stderr_tail)), None)
    for wait in waits:
        if wait is not matched:
            wait.reset()
    return matched


def _local_load_note() -> str:
    """Say this machine is overloaded when its load average shows it, else nothing."""
    try:
        load = os.getloadavg()[0]
    except (AttributeError, OSError):
        return ""
    cores = os.cpu_count() or 1
    if load < _OVERLOADED_LOAD_PER_CORE * cores:
        return ""
    return f"; this machine is overloaded (load {load:.1f} on {cores} cores)"


def _local_fault_line(returncode: int) -> str:
    if returncode < 0:
        return f"ssh was {_transport_exit_label(returncode)} on this machine"
    return f"The ssh handshake timed out during banner exchange (ssh exit {returncode})"


def _emit_outage_wait(wait: _OutageWait, returncode: int, connected: str, stderr_tail: str, delay: float) -> None:
    retry = (
        f"retrying in {delay:.0f}s, for up to {wait.wait_seconds / 60:.0f} minutes. "
        "This does not use the reconnect budget."
    )
    if wait.cause == "local":
        _out.emit(
            Tag.TRANSPORT,
            "local-wait",
            f"\n{_local_fault_line(returncode)} after {connected} connected{_local_load_note()}. "
            f"The remote session keeps running; {retry}",
            err=True,
        )
        return
    if wait.cause == "auth":
        _out.emit(
            Tag.TRANSPORT,
            "auth-wait",
            f"\nConnection refused on expired or rejected credentials (ssh exit {returncode}) "
            f"after {connected} connected. Re-authenticate (see the message above); {retry}",
            err=True,
        )
        return
    reason = _remote_failure_line(stderr_tail)
    reason_note = f" ({reason})" if reason else ""
    _out.emit(
        Tag.TRANSPORT,
        "network-wait",
        f"\nNetwork unreachable from this machine (ssh exit {returncode}) after {connected} "
        f"connected{reason_note}. Waiting for the network to return; {retry}",
        err=True,
    )


def _emit_outage_gave_up(wait: _OutageWait, returncode: int, waited: float) -> None:
    if wait.cause == "local":
        _out.error(
            Tag.TRANSPORT,
            "local-wait",
            f"\n{_local_fault_line(returncode)}, and this machine kept failing ssh for {waited / 60:.0f} "
            "minutes — giving up. The remote session is most likely still running; reattach with the "
            "same command once this machine has recovered.",
        )
        return
    if wait.cause == "auth":
        _out.error(
            Tag.TRANSPORT,
            "auth-wait",
            f"\nConnection refused on expired or rejected credentials (ssh exit {returncode}) "
            f"for {waited / 60:.0f} minutes — giving up. The remote session is most likely "
            "still running; re-authenticate, then reattach with the same command.",
        )
        return
    _out.error(
        Tag.TRANSPORT,
        "network-wait",
        f"\nNetwork unreachable from this machine (ssh exit {returncode}) for {waited / 60:.0f} "
        "minutes — giving up. The remote session is most likely still running; reattach with "
        "the same command once the network is back.",
    )


def _jittered_backoff(delay: float, spread: float = 0.25) -> float:
    """Return *delay* plus bounded positive jitter to avoid simultaneous reconnect storms."""
    if delay <= 0 or spread <= 0:
        return max(0.0, delay)
    return delay * (1.0 + random.uniform(0.0, spread))


_MIN_RECOMMENDED_MAX_STARTUPS = 30
_MAX_STARTUPS_DIRECTIVE = re.compile(r"^\s*MaxStartups\s+(\S+)", re.IGNORECASE)


def _parse_max_startups_start(spec: str) -> int | None:
    head = spec.split(":", 1)[0].strip()
    return int(head) if head.isdigit() else None


def _read_effective_max_startups(sshd_config_path: Path, sshd_config_dir: Path) -> str | None:
    candidates: list[Path] = []
    if sshd_config_dir.is_dir():
        with contextlib.suppress(OSError):
            candidates.extend(sorted(sshd_config_dir.glob("*.conf")))
    if sshd_config_path.is_file():
        candidates.append(sshd_config_path)
    for path in candidates:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = _MAX_STARTUPS_DIRECTIVE.match(stripped)
            if match:
                return match.group(1)
    return None


def check_local_sshd_max_startups(
    *,
    sshd_config_path: Path = Path("/etc/ssh/sshd_config"),
    sshd_config_dir: Path = Path("/etc/ssh/sshd_config.d"),
    sshd_binary: str | None = None,
) -> str | None:
    """Return an advisory when local sshd MaxStartups is too low for concurrent sessions."""
    if sshd_binary is None:
        sshd_binary = shutil.which("sshd") or ("/usr/sbin/sshd" if Path("/usr/sbin/sshd").is_file() else None)
    if not sshd_binary:
        return None
    if not sshd_config_path.is_file() and not sshd_config_dir.is_dir():
        return None
    spec = _read_effective_max_startups(sshd_config_path, sshd_config_dir) or "10:30:100"
    start_limit = _parse_max_startups_start(spec)
    if start_limit is None or start_limit >= _MIN_RECOMMENDED_MAX_STARTUPS:
        return None
    return (
        f"MaxStartups is {spec} (drops concurrent SSH handshakes above {start_limit}); "
        "set `MaxStartups 60:30:200` in /etc/ssh/sshd_config.d/99-ai-cli.conf and reload sshd"
    )


def _emit_terminal_remote_exit(returncode: int, diagnostic: str = "") -> None:
    """Emit an actionable error for a deterministic remote refusal or terminal exit."""
    restore_terminal()
    failure = _remote_failure_line(diagnostic)
    if returncode == REMOTE_LAUNCH_REFUSED_EXIT:
        if failure:
            message = (
                f"\nThe remote host refused to launch the session: {failure}. "
                "Not reattaching, since every retry would be refused the same way. "
                "Fix that, then re-run the same command."
            )
        else:
            message = (
                "\nThe remote host refused to launch the session (exit 78), and no remote diagnostic was "
                "returned — check the remote host's launch log under "
                "~/.local/state/ai-cli-utils/launch-logs/ for the exact reason. "
                "Not reattaching, since every retry would be refused the same way."
            )
    elif failure:
        message = (
            f"\nThe remote command ended with terminal status {returncode}: {failure}. "
            "Not reattaching to avoid re-running the request."
        )
    else:
        message = (
            f"\nThe remote command ended with terminal status {returncode} (no remote diagnostic "
            "was returned; check ~/.local/state/ai-cli-utils/launch-logs/ on the remote host). "
            "Not reattaching to avoid re-running the request."
        )
    _out.error(Tag.TRANSPORT, "connect", message)


def _format_uptime(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _installed_package_version() -> str:
    try:
        from importlib.metadata import version

        return version("ai-cli-utils")
    except Exception:
        return "unknown"


RECONNECT_HANDOFF_SCHEMA_VERSION = 1


def _reconnect_handoff_dir() -> Path:
    return get_xdg_state_home() / "transport-handoffs"


def _write_reconnect_handoff(payload: dict[str, Any]) -> Path:
    directory = _reconnect_handoff_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"handoff-{os.getpid()}-{secrets.token_hex(6)}.json"
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=f".{target.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, default=str)
            handle.write("\n")
        if os.name != "nt":
            tmp_path.chmod(0o600)
        replace_file(tmp_path, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def load_reconnect_handoff(path: Path) -> dict[str, Any]:
    """Read, validate, and consume a reconnect handoff JSON file."""
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("reconnect handoff payload must be a JSON object")
    if data.get("schema_version") != RECONNECT_HANDOFF_SCHEMA_VERSION:
        raise ValueError(f"unsupported reconnect handoff schema_version: {data.get('schema_version')!r}")
    if data.get("mode") not in {"ssh", "loop"}:
        raise ValueError(f"unsupported reconnect handoff mode: {data.get('mode')!r}")
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    return data


def _reconnect_reexec_argv(handoff_path: Path) -> list[str]:
    if Path(sys.executable).exists():
        return [sys.executable, "-P", "-m", "ai_cli.main", "internal", "resume-reconnect", str(handoff_path)]
    ai_bin = shutil.which("ai")
    if ai_bin:
        return [ai_bin, "internal", "resume-reconnect", str(handoff_path)]
    return [sys.executable, "-P", "-m", "ai_cli.main", "internal", "resume-reconnect", str(handoff_path)]


def _exec_reconnect_handoff(handoff_path: Path) -> NoReturn:
    from .session_launch import terminal as _terminal

    argv = _reconnect_reexec_argv(handoff_path)
    _terminal._exec_handoff(argv[0], argv)


def _try_reexec_reconnect(
    payload: dict[str, Any],
    *,
    loaded_commit: str,
    installed_commit: str,
    before_exec: Callable[[], None] | None = None,
) -> bool:
    """Replace this process with fresh code for the reconnect loop on POSIX; return False on fallback."""
    if sys.platform == "win32":
        return False
    handoff_path: Path | None = None
    try:
        handoff_path = _write_reconnect_handoff(payload)
        if before_exec is not None:
            before_exec()
        _out.emit(
            Tag.TRANSPORT,
            "reconnect",
            f"reloading ai-cli-utils {installed_commit[:12]} (was {loaded_commit[:12]}) into the reconnect loop — "
            "the remote session keeps running.",
            err=True,
        )
        _exec_reconnect_handoff(handoff_path)
    except OSError as exc:
        if handoff_path is not None:
            with contextlib.suppress(OSError):
                handoff_path.unlink(missing_ok=True)
        _out.warning(
            Tag.TRANSPORT,
            "reconnect",
            f"could not reload ai-cli-utils {installed_commit[:12]} ({exc}); continuing in-process on "
            f"{loaded_commit[:12]}.",
        )
        return False


def outage_wait_settings(remote_cfg: dict) -> dict[str, Any]:
    """The ``[remote]`` outage-wait settings, as keyword arguments for :func:`run_ssh_with_reconnect`."""
    return {
        "auth_wait_seconds": remote_cfg.get("reconnect_auth_wait_seconds", 4 * 3600),
        "auth_fault_patterns": remote_cfg.get("reconnect_auth_patterns", DEFAULT_AUTH_FAULT_PATTERNS),
        "network_wait_seconds": remote_cfg.get("reconnect_network_wait_seconds", 4 * 3600),
        "network_fault_patterns": remote_cfg.get("reconnect_network_patterns", DEFAULT_NETWORK_FAULT_PATTERNS),
        "local_wait_seconds": remote_cfg.get("reconnect_local_wait_seconds", 4 * 3600),
        "local_fault_patterns": remote_cfg.get("reconnect_local_patterns", DEFAULT_LOCAL_FAULT_PATTERNS),
    }


def handoff_outage_wait_settings(state: dict) -> dict[str, Any]:
    """The outage-wait arguments a reconnect handoff carries, for :func:`run_ssh_with_reconnect`."""
    settings: dict[str, Any] = {}
    for cause, backoff, max_backoff, patterns in (
        ("auth", 30.0, 900.0, DEFAULT_AUTH_FAULT_PATTERNS),
        ("network", 5.0, 60.0, DEFAULT_NETWORK_FAULT_PATTERNS),
        ("local", 5.0, 60.0, DEFAULT_LOCAL_FAULT_PATTERNS),
    ):
        settings[f"{cause}_wait_seconds"] = float(state.get(f"{cause}_wait_seconds", 4 * 3600.0))
        settings[f"{cause}_backoff_seconds"] = float(state.get(f"{cause}_backoff_seconds", backoff))
        settings[f"max_{cause}_backoff_seconds"] = float(state.get(f"max_{cause}_backoff_seconds", max_backoff))
        settings[f"{cause}_fault_patterns"] = tuple(state.get(f"{cause}_fault_patterns") or patterns)
    return settings


def run_ssh_with_reconnect(
    ssh_args: list[str],
    cleanup_cmd: list[str],
    max_attempts: int = 10,
    backoff_seconds: float = 2.0,
    max_backoff_seconds: float = 30.0,
    on_clean_exit: Callable[[], None] | None = None,
    stable_seconds: float = 300.0,
    outcome_path: Path | None = None,
    auth_wait_seconds: float = 4 * 3600.0,
    auth_backoff_seconds: float = 30.0,
    max_auth_backoff_seconds: float = 900.0,
    auth_fault_patterns: Sequence[str] = DEFAULT_AUTH_FAULT_PATTERNS,
    network_wait_seconds: float = 4 * 3600.0,
    network_backoff_seconds: float = 5.0,
    max_network_backoff_seconds: float = 60.0,
    network_fault_patterns: Sequence[str] = DEFAULT_NETWORK_FAULT_PATTERNS,
    local_wait_seconds: float = 4 * 3600.0,
    local_backoff_seconds: float = 5.0,
    max_local_backoff_seconds: float = 60.0,
    local_fault_patterns: Sequence[str] = DEFAULT_LOCAL_FAULT_PATTERNS,
    on_exit_receipt: Callable[[], bool] | None = None,
    diagnostic_ssh_args: list[str] | None = None,
    remote_diagnostic_file: str = "",
    terminal_exit_codes: Collection[int] = DEFAULT_REMOTE_TERMINAL_EXIT_CODES,
    record_id: str | None = None,
    _handoff: dict[str, Any] | None = None,
) -> int:
    """Run the interactive SSH session, reattaching if the connection drops.

    The pure-SSH transport previously ``execvp``'d a single ``ssh`` and therefore ended the
    moment that connection died, even though **nothing on the remote side had ended**: the
    session runs under ``tmux`` there, so a dropped link leaves it detached and intact and
    reattaching costs nothing and loses nothing. The mosh path already loops; this path did
    not, which is why a transport blip ended the operator's session outright.

    Among transport faults this is deliberately indifferent to *why* the link dropped. The measured environment
    reaches its host through a ``ProxyCommand`` with ``ControlPersist`` in play, and an
    intermediary's idle timeout, its absolute session cap and a genuine network drop are
    not distinguishable from this side -- so reattaching covers all three, where tuning a
    keepalive covers only the first.

    Returns ssh's last exit code. Reconnects are bounded and backed off so a host that is
    genuinely gone produces a handful of attempts rather than an infinite loop.

    ``on_clean_exit`` runs once when ssh exited 0, the one status that means the remote
    session itself ended. Every other way out (130, a dropped link, giving up) leaves the
    remote session presumed alive and does not call it.

    The attempt budget bounds one outage, not the session's lifetime: an ssh run that stayed
    up for ``stable_seconds`` was a working connection, so the drop that ended it starts a
    fresh budget and a fresh backoff. Counting every drop since launch is what ended
    sessions that had reattached cleanly for days on their tenth brief blip.

    ``outcome_path``, when given, receives a JSON record of how the runner ended (verdict,
    exit code, attempt, drop, credential-fault and network-fault counts, the resolved cause and the last stderr ssh or its
    ``ProxyCommand`` printed). It is written on every way out and never deleted, so the
    outcome survives the process that reported it.

    A failed attempt whose stderr matches ``auth_fault_patterns`` is a CREDENTIAL fault: an
    expired SSO token fails as fast as a dead host and with the same exit 255, but no
    number of quick retries fixes it, and only a human re-login does. Those attempts never
    spend ``max_attempts``; the runner asks for re-authentication and keeps retrying on its
    own slower backoff for up to ``auth_wait_seconds`` of continuous credential failure,
    which must outlast the credential's own lifetime.

    A failed attempt whose stderr instead matches ``network_fault_patterns`` (no route, no
    name resolution, a connect timeout) is THIS machine's network being down, as after a
    laptop wakes before its wifi or VPN is back. It waits the same way, on its own
    ``network_wait_seconds`` clock, records cause ``network`` and gives up visibly when that
    clock runs out.

    A failed attempt whose ssh child was killed by a signal (a negative return code, such as
    -9 for SIGKILL), or whose stderr matches ``local_fault_patterns`` (a handshake that timed
    out during banner exchange), is THIS machine killing or starving its own ssh, as on a
    host loaded far past its core count. It waits on its own ``local_wait_seconds`` clock,
    names the signal or the timeout and the load, and records cause ``local``.

    The outcome record also carries this process's id, launch time and the ``ai update``
    commit it started on, and it is rewritten at every drop (verdict ``reconnecting``,
    ``awaiting_auth`` or ``awaiting_network``), so a ladder still running has its budget on disk. A running process
    keeps the code it imported: when the installed commit has moved past the loaded one, the
    next drop says so once per installed commit, since a fix to this very ladder reaches an
    existing session only through a fresh launch.
    """
    terminal_exits = frozenset(terminal_exit_codes) | DEFAULT_REMOTE_TERMINAL_EXIT_CODES
    loaded_commit = _current_update_commit()
    launched_at = (
        str(_handoff.get("launched_at")) if _handoff and _handoff.get("launched_at") else datetime.now(UTC).isoformat()
    )
    identity = {
        "pid": os.getpid(),
        "launched_at": launched_at,
        "code_commit": loaded_commit,
        "code_version": _installed_package_version(),
    }
    stale_reported_for = str(_handoff.get("target_commit") or "") if _handoff else ""

    def record(state: str) -> None:
        if outcome_path is not None:
            _write_transport_outcome(
                outcome_path,
                verdict=state,
                last_exit_code=returncode,
                failed_attempts=attempt,
                drops=drops,
                auth_faults=auth_wait.faults,
                network_faults=network_wait.faults,
                local_faults=local_wait.faults,
                cause=cause,
                last_error=last_error,
                **identity,
            )

    handoff = _handoff or {}
    local_wait = _OutageWait(
        "local",
        local_fault_patterns,
        local_wait_seconds,
        local_backoff_seconds,
        max_local_backoff_seconds,
        faults=int(handoff.get("local_faults", 0)),
        elapsed=handoff.get("local_elapsed"),
        delay=handoff.get("local_delay"),
        signal_exits=True,
    )
    attempt = int(handoff.get("attempt", 0))
    drops = int(handoff.get("drops", 0))
    auth_wait = _OutageWait(
        "auth",
        auth_fault_patterns,
        auth_wait_seconds,
        auth_backoff_seconds,
        max_auth_backoff_seconds,
        faults=int(handoff.get("auth_faults", 0)),
        elapsed=handoff.get("auth_elapsed"),
        delay=handoff.get("auth_delay"),
    )
    network_wait = _OutageWait(
        "network",
        network_fault_patterns,
        network_wait_seconds,
        network_backoff_seconds,
        max_network_backoff_seconds,
        faults=int(handoff.get("network_faults", 0)),
        elapsed=handoff.get("network_elapsed"),
        delay=handoff.get("network_delay"),
    )
    outage_waits = (local_wait, auth_wait, network_wait)
    delay = float(_handoff.get("delay", backoff_seconds)) if _handoff else backoff_seconds
    returncode = int(_handoff.get("last_exit_code", 0)) if _handoff else 0
    verdict = "error"
    cause: str | None = _handoff.get("cause") if _handoff else None
    last_error = str(_handoff.get("last_error", "")) if _handoff else ""
    pending_drop: dict[str, Any] | None = _handoff.get("pending_drop") if _handoff else None
    with _terminate_after_child() as raise_if_terminated:
        try:
            while True:
                if pending_drop is not None:
                    returncode = int(pending_drop.get("returncode", 255))
                    elapsed = float(pending_drop.get("elapsed", 0.0))
                    stderr_tail = str(pending_drop.get("stderr_tail", ""))
                    if stderr_tail:
                        last_error = stderr_tail
                    pending_drop = None
                    restore_terminal()
                else:
                    started = _monotonic()
                    # ssh holds the terminal in raw mode for the attempt, so the tee's relayed
                    # lines must clear their row and end in CR LF themselves.
                    with _logged_transport_stderr() as tee:
                        returncode = subprocess.call(ssh_args, stderr=tee.sink if tee is not None else None)
                    elapsed = _monotonic() - started
                    stderr_tail = "\n".join(tee.lines) if tee is not None else ""
                    # A signal forwarded to ssh ends the attempt; unwind rather than reconnect.
                    raise_if_terminated()
                    if on_exit_receipt is not None and on_exit_receipt():
                        returncode = 0
                        verdict = "clean_exit"
                        break
                    if stderr_tail:
                        last_error = stderr_tail
                    if returncode in _SSH_OPERATOR_EXIT_CODES:
                        verdict = "clean_exit" if returncode == 0 else "interrupted"
                        cause = None
                        break
                    if returncode in terminal_exits:
                        verdict = "refused"
                        cause = "remote_launch"
                        restore_terminal()
                        diagnostic = ""
                        if diagnostic_ssh_args and remote_diagnostic_file:
                            _, diagnostic = _report_remote_diagnostic(diagnostic_ssh_args, remote_diagnostic_file)
                            if diagnostic:
                                last_error = diagnostic
                        _emit_terminal_remote_exit(returncode, diagnostic)
                        break
                    # Restore before printing, so every notice below is readable even when the drop
                    # left the terminal in a remote application's input modes.
                    restore_terminal()
                    installed_commit = _current_update_commit()
                    if loaded_commit and installed_commit not in ("", loaded_commit, stale_reported_for):
                        stale_reported_for = installed_commit
                        handoff_payload: dict[str, Any] = {
                            "schema_version": RECONNECT_HANDOFF_SCHEMA_VERSION,
                            "mode": "ssh",
                            "from_commit": loaded_commit,
                            "target_commit": installed_commit,
                            "launched_at": launched_at,
                            "ssh_args": list(ssh_args),
                            "cleanup_cmd": list(cleanup_cmd),
                            "max_attempts": max_attempts,
                            "backoff_seconds": backoff_seconds,
                            "max_backoff_seconds": max_backoff_seconds,
                            "stable_seconds": stable_seconds,
                            "outcome_path": str(outcome_path) if outcome_path is not None else None,
                            "auth_wait_seconds": auth_wait_seconds,
                            "auth_backoff_seconds": auth_backoff_seconds,
                            "max_auth_backoff_seconds": max_auth_backoff_seconds,
                            "auth_fault_patterns": list(auth_fault_patterns),
                            "network_wait_seconds": network_wait_seconds,
                            "network_backoff_seconds": network_backoff_seconds,
                            "max_network_backoff_seconds": max_network_backoff_seconds,
                            "network_fault_patterns": list(network_fault_patterns),
                            "local_wait_seconds": local_wait_seconds,
                            "local_backoff_seconds": local_backoff_seconds,
                            "max_local_backoff_seconds": max_local_backoff_seconds,
                            "local_fault_patterns": list(local_fault_patterns),
                            "diagnostic_ssh_args": list(diagnostic_ssh_args) if diagnostic_ssh_args else None,
                            "remote_diagnostic_file": remote_diagnostic_file,
                            "terminal_exit_codes": sorted(terminal_exits),
                            "record_id": record_id,
                            "launch_log_path": os.environ.get("AI_CLI_LAUNCH_LOG", ""),
                            "attempt": attempt,
                            "drops": drops,
                            **_outage_wait_handoff(outage_waits),
                            "delay": delay,
                            "last_error": last_error,
                            "last_exit_code": returncode,
                            "cause": cause,
                            "pending_drop": {
                                "returncode": returncode,
                                "elapsed": elapsed,
                                "stderr_tail": stderr_tail,
                            },
                        }
                        if not _try_reexec_reconnect(
                            handoff_payload,
                            loaded_commit=loaded_commit,
                            installed_commit=installed_commit,
                        ):
                            _out.warning(
                                Tag.TRANSPORT,
                                "reconnect",
                                f"this launcher is running ai-cli-utils {loaded_commit[:12]}, older than the installed "
                                f"{installed_commit[:12]}; fixes since then are not active in it. Reattach with the same "
                                "command to load them -- the remote session keeps running.",
                            )
                drops += 1
                connected = _format_uptime(elapsed)
                # A run that stayed up was a working connection: whatever ended it starts a
                # fresh outage, for the transport budget and every outage wait alike.
                if elapsed >= stable_seconds:
                    attempt = 0
                    delay = backoff_seconds
                    for outage in outage_waits:
                        outage.reset()
                outage = _match_outage_wait(outage_waits, returncode, stderr_tail)
                if outage is not None:
                    cause = outage.cause
                    waited = outage.begin()
                    if waited >= outage.wait_seconds:
                        verdict = "gave_up"
                        _emit_outage_gave_up(outage, returncode, waited)
                        break
                    record(outage.verdict)
                    wait_delay = _jittered_backoff(outage.delay)
                    _emit_outage_wait(outage, returncode, connected, stderr_tail, wait_delay)
                    time.sleep(wait_delay)
                    outage.advance()
                    continue
                cause = "transport"
                attempt += 1
                if attempt >= max_attempts:
                    verdict = "gave_up"
                    reason_line = _remote_failure_line(last_error)
                    reason_note = f" ({reason_line})" if reason_line else ""
                    _out.emit(
                        Tag.TRANSPORT,
                        "reconnect",
                        f"\nConnection lost (ssh exit {returncode}) after {connected} connected{reason_note}, and "
                        f"{max_attempts} reconnect attempts did not restore it — giving up. The remote session is most "
                        "likely still running; reattach with the same command.",
                        err=True,
                    )
                    break
                record("reconnecting")
                wait_delay = _jittered_backoff(delay)
                _out.emit(
                    Tag.TRANSPORT,
                    "reconnect",
                    f"\nConnection lost (ssh exit {returncode}) after {connected} connected — reattaching "
                    f"in {wait_delay:.0f}s (attempt {attempt}/{max_attempts})...",
                    err=True,
                )
                time.sleep(wait_delay)
                delay = min(delay * 2, max_backoff_seconds)
            if returncode == 0:
                returncode, diagnostic = _report_ssh_clean_exit(
                    diagnostic_ssh_args, remote_diagnostic_file, terminal_exits, last_error
                )
                if diagnostic:
                    last_error = diagnostic
                if returncode:
                    verdict = "refused" if returncode in terminal_exits else "interrupted"
                    cause = "remote_launch"
            if returncode == 0 and on_clean_exit is not None:
                on_clean_exit()
        except _Terminated:
            verdict = "terminated"
            raise
        finally:
            restore_terminal()
            record(verdict)
            subprocess.run(cleanup_cmd, capture_output=True, check=False)
    return returncode


def transport_outcome_path(session: str) -> Path:
    """Where the SSH runner records how *session*'s connection ended."""
    return get_xdg_state_home() / "transport-outcomes" / f"{session}.json"


def _write_transport_outcome(path: Path, **fields) -> None:
    """Record the runner's terminal outcome. A write failure never masks the session's exit."""
    record = {"session": path.stem, **fields, "ended_at": datetime.now(UTC).isoformat()}
    # Replaced, never rewritten in place: a client killed mid-write left a 0-byte
    # record when this truncated the file first.
    with contextlib.suppress(OSError):
        _atomic_json(path, record)


#: Seconds one VPN probe (``mullvad status`` or ``ifconfig``) may take; past it, detection
#: answers no VPN.
VPN_PROBE_TIMEOUT_SECONDS = 2


def _read_vpn_cache(path: Path, ttl: float) -> bool | None:
    """Read a fresh, well-formed answer; reject future timestamps after clock changes."""
    try:
        state = json.loads(path.read_text())
        if not isinstance(state, dict) or not isinstance(state.get("active"), bool):
            return None
        checked_at = state.get("checked_at")
        if (
            isinstance(checked_at, (int, float))
            and not isinstance(checked_at, bool)
            and 0 <= time.time() - checked_at < ttl
        ):
            return state["active"]
    except (OSError, ValueError, OverflowError):
        pass
    return None


def _write_vpn_cache(path: Path, active: bool) -> None:
    """Publish the complete answer atomically, without affecting detection on failure."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", prefix=".vpn-state-", suffix=".tmp", dir=path.parent, delete=False
        ) as f:
            temporary = Path(f.name)
            json.dump({"active": active, "checked_at": time.time()}, f)
        replace_file(temporary, path)
    except OSError:
        pass
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)


def _is_vpn_active(cache_ttl: float = 0) -> bool:
    """Share detection between transport sessions for their configured polling interval.

    A separate lock file serializes readers and refreshers across processes, including
    the cache recheck after waiting. Callers outside the transport loop keep uncached
    detection by default. Filesystem failures fall back to direct detection.
    """
    if cache_ttl <= 0:
        return _detect_vpn_active()
    active = None
    try:
        state_dir = get_xdg_state_home()
        state_dir.mkdir(parents=True, exist_ok=True)
        path = state_dir / "vpn-state.json"
        with (state_dir / "vpn-state.lock").open("a") as lock:
            portalocker.lock(lock, portalocker.LOCK_EX)
            try:
                active = _read_vpn_cache(path, cache_ttl)
                if active is None:
                    active = _detect_vpn_active()
                    _write_vpn_cache(path, active)
            finally:
                portalocker.unlock(lock)
    except (OSError, portalocker.exceptions.LockException):
        pass
    return _detect_vpn_active() if active is None else active


def _detect_vpn_active() -> bool:
    """Return True if a VPN (Mullvad or any tunnel interface) is currently active.

    Checks Mullvad CLI first (fast, authoritative). Falls back to scanning
    network interfaces for active tunnel devices (utun*, tun*) which covers
    other VPN clients.  Returns False on any error so mosh is never
    blocked by a detection failure.
    """
    try:
        mullvad = shutil.which("mullvad")
        if mullvad:
            result = subprocess.run(
                ["mullvad", "status"],
                capture_output=True,
                text=True,
                timeout=VPN_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
            return "Connected" in result.stdout
        # Fallback: check for active tunnel interfaces via ifconfig
        result = subprocess.run(
            ["ifconfig"],
            capture_output=True,
            text=True,
            timeout=VPN_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
        import re as _re

        # Look for utun/tun interfaces that have an inet address (i.e. are up)
        iface_blocks = _re.split(r"^(\S+)", result.stdout, flags=_re.MULTILINE)
        for i in range(1, len(iface_blocks) - 1, 2):
            name = iface_blocks[i]
            body = iface_blocks[i + 1]
            if name.startswith(("utun", "tun")) and "inet " in body:
                return True
        return False
    except Exception:
        return False


def _write_transport_state(
    path: Path,
    session: str,
    parent_pid: int,
    child_pid: int,
    transport: str,
) -> None:
    """Write transport state JSON for this session. Cleaned up in finally block."""
    state = {
        "parent_pid": parent_pid,
        "child_pid": child_pid,
        "transport": transport,
        "session": session,
        "started_at": datetime.now(UTC).isoformat(),
    }
    path.write_text(json.dumps(state))


def _transport_state_launcher_gone(state: dict) -> bool:
    """Whether the launcher that wrote *state* has provably exited.

    The pid alone is not proof after a reboot, which reuses pids: a process that started
    after the record was written is a different process.
    """
    pid = state.get("parent_pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        created = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, OSError):
        return False
    try:
        written = datetime.fromisoformat(str(state.get("started_at"))).timestamp()
    except (TypeError, ValueError):
        return False
    return created > written + 1


def live_transport_states(state_dir: Path) -> list[dict]:
    """The transport state records of launchers still running; a proved-dead one is removed.

    A launcher killed by SIGKILL never reaches the unlink after its transport child, so its
    record stays behind and would otherwise read as a live session. A record that cannot be
    read may belong to a launcher writing it right now, so it is kept and counted as live.
    """
    states: list[dict] = []
    for path in state_dir.glob("transport-*.json"):
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            states.append({})
            continue
        if not isinstance(state, dict):
            states.append({})
        elif _transport_state_launcher_gone(state):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        else:
            states.append(state)
    return states


def _ensure_vpn_watcher(config: dict) -> None:
    """Start the watch-vpn Circus watcher if not already running.

    Called by the first ``ai c -R`` session before entering the transport loop.
    Subsequent sessions see existing transport-*.json files and skip this.
    """
    state_dir = get_xdg_state_home()
    # If other transport sessions exist they already started the watcher
    if live_transport_states(state_dir):
        return
    with contextlib.suppress(Exception):  # Non-fatal — transport loop still works without watcher
        from .process_manager import _ensure_circusd

        endpoint = _ensure_circusd()
        from circus.client import CircusClient

        client = CircusClient(endpoint=endpoint, timeout=5.0)
        # Check if already running
        with contextlib.suppress(Exception):  # Not covered: requires CircusClient.send_message to raise mid-call
            result = client.send_message("status")
            statuses = result.get("statuses", {}) if isinstance(result, dict) else {}
            if "watch-vpn" in statuses:
                return
        ai_bin = shutil.which("ai") or "ai"
        client.send_message(
            "add",
            name="watch-vpn",
            cmd=f"{ai_bin} watch-vpn",
            options={
                "copy_env": True,
                "respawn": True,
                "singleton": True,
                "autostart": True,
            },
            start=True,
        )


def _maybe_stop_vpn_watcher() -> None:
    """Stop the watch-vpn Circus watcher if no transport sessions remain."""
    state_dir = get_xdg_state_home()
    if live_transport_states(state_dir):
        return  # Other sessions still active
    with contextlib.suppress(Exception):
        endpoint = f"ipc://{state_dir}/circus.endpoint"
        from circus.client import CircusClient

        CircusClient(endpoint=endpoint, timeout=2.0).send_message("rm", name="watch-vpn")


async def _ensure_tailscale_up(host: str, timeout: int = 20) -> bool:
    """Try to start Tailscale and wait for *host* to become TCP-reachable.

    On macOS, checks whether Tailscale.app is already running:
    - If running but host unreachable: waits without relaunching (routes may still be settling).
    - If not running: starts Tailscale in the background (no GUI window) via ``open -gj``.

    Polls until *host*:22 is reachable or *timeout* seconds elapse.
    Returns True if *host*:22 becomes reachable before the deadline.
    """
    import socket as _socket

    def _reachable() -> bool:
        try:
            s = _socket.create_connection((host, 22), timeout=3.0)
            s.close()
            return True
        except OSError:
            return False

    def _tailscale_running() -> bool:
        result = subprocess.run(["pgrep", "-f", "Tailscale.app"], capture_output=True, check=False)
        return result.returncode == 0

    if await asyncio.to_thread(_reachable):
        return True

    if sys.platform != "darwin":
        return False  # auto-start only implemented for macOS

    if await asyncio.to_thread(_tailscale_running):
        _out.emit(Tag.TRANSPORT, "connect", "\nTailscale running but host not yet reachable — waiting...", err=True)
    else:
        _out.emit(Tag.TRANSPORT, "connect", "\nTailscale not running — starting in background...", err=True)
        # -g: don't bring to foreground; -j: launch hidden (no window)
        await asyncio.to_thread(subprocess.run, ["open", "-gj", "-a", "Tailscale"], capture_output=True)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(1)
        if await asyncio.to_thread(_reachable):
            return True

    return False


#: The first line the diagnostic read prints when the remote command recorded a nonzero exit.
_REMOTE_STATUS_PREFIX = "remote-exit-status: "
_REMOTE_INTERRUPTED_PREFIX = "remote-interrupted: "
_REMOTE_LAUNCH_LOG_MARKER = "remote-launch-log:"
_REMOTE_DIAGNOSTIC_READ_TIMEOUT_SECONDS = 60
_SIGNAL_NAMES = {1: "SIGHUP", 2: "SIGINT", 3: "SIGQUIT", 6: "SIGABRT", 9: "SIGKILL", 13: "SIGPIPE", 15: "SIGTERM"}


def _transport_exit_label(status: int | None) -> str:
    if status is None:
        return "no remote exit status recorded"
    if status < 0 and sys.platform != "win32":
        sig = _SIGNAL_NAMES.get(-status)
        return f"killed by {sig or f'signal {-status}'}"
    if 128 < status < 255:
        sig = _SIGNAL_NAMES.get(status - 128)
        if sig:
            return f"exit {status} ({sig})"
    return f"exit {status}"


def _last_step_line(*sources: str) -> str:
    for text in sources:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return ""


def _read_remote_diagnostic_detail(
    diagnostic_ssh_args: list[str], remote_diagnostic_file: str
) -> tuple[int | None, str, bool, bool]:
    """Consume the remote status and diagnostics. The last flag marks a captured launcher refusal."""
    diagnostic_command = (
        f'diagnostic_file="$HOME/{remote_diagnostic_file}"; '
        'if test -f "$diagnostic_file.status"; then '
        f'printf "{_REMOTE_STATUS_PREFIX}%s\\n" "$(cat "$diagnostic_file.status")"; '
        'rm -f "$diagnostic_file.status"; '
        'elif test -f "$diagnostic_file"; then '
        f'printf "{_REMOTE_INTERRUPTED_PREFIX}1\\n"; fi; '
        'if test -f "$diagnostic_file"; then '
        'tail -n 50 "$diagnostic_file" && rm -f "$diagnostic_file"; fi; '
        'if test -f "$diagnostic_file.agent"; then '
        'tail -n 50 "$diagnostic_file.agent" && rm -f "$diagnostic_file.agent"; fi; '
        'if test -f "$diagnostic_file.launch"; then '
        f'printf "\\n%s\\n" "{_REMOTE_LAUNCH_LOG_MARKER}"; '
        'tail -n 50 "$diagnostic_file.launch" && rm -f "$diagnostic_file.launch"; fi'
    )
    try:
        result = subprocess.run(
            [*diagnostic_ssh_args, diagnostic_command],
            capture_output=True,
            text=True,
            timeout=_REMOTE_DIAGNOSTIC_READ_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, "", False, False
    if not isinstance(result.stdout, str):
        return None, "", False, False
    lines = result.stdout.strip().splitlines()
    status: int | None = None
    interrupted = False
    if lines and lines[0].startswith(_REMOTE_STATUS_PREFIX):
        value = lines.pop(0)[len(_REMOTE_STATUS_PREFIX) :].strip()
        status = int(value) if value.isdigit() else None
    elif lines and lines[0].startswith(_REMOTE_INTERRUPTED_PREFIX):
        lines.pop(0)
        interrupted = True
    raw = "\n".join(lines).strip()
    if _REMOTE_LAUNCH_LOG_MARKER in lines:
        boundary = lines.index(_REMOTE_LAUNCH_LOG_MARKER)
        raw = "\n".join(lines[:boundary]).strip()
        failure = _remote_failure_line("\n".join(lines[boundary + 1 :]))
        if status == REMOTE_LAUNCH_REFUSED_EXIT and re.search(r"\berror:|\brefusing\b", failure, re.IGNORECASE):
            return status, failure, interrupted, True
    return status, raw, interrupted, False


def _read_remote_diagnostic(diagnostic_ssh_args: list[str], remote_diagnostic_file: str) -> tuple[int | None, str]:
    """``(the remote command's recorded exit status or None, its saved diagnostic)``, both then removed.

    One read-only SSH command reads what the mosh wrapper left (:func:`ai_cli.session_launch.remote._mosh_remote_command`):
    the ``.status`` file a nonzero exit writes, the last 50 stderr lines, and the recorded
    agent startup diagnostic. tmux can exit successfully even when the agent did not.
    """
    status, diagnostic, _, _ = _read_remote_diagnostic_detail(diagnostic_ssh_args, remote_diagnostic_file)
    return status, diagnostic


def _report_remote_diagnostic_detail(ssh_args: list[str], path: str) -> tuple[int | None, str, bool]:
    status, diagnostic, interrupted, captured_refusal = _read_remote_diagnostic_detail(ssh_args, path)
    if diagnostic and not captured_refusal:
        restore_terminal()
        kind = "error" if (status or interrupted) else "diagnostic"
        _out.emit(Tag.TRANSPORT, "connect", f"\nRemote command {kind}:\n{diagnostic}", err=True)
    return status, diagnostic, interrupted


def _report_remote_diagnostic(ssh_args: list[str], path: str) -> tuple[int | None, str]:
    status, diagnostic, _ = _report_remote_diagnostic_detail(ssh_args, path)
    return status, diagnostic


def _remote_failure_line(diagnostic: str) -> str:
    """The line of a remote command's stderr that says why it failed.

    The last line naming an error, else the last line: later lines are often warnings
    (a daemon that did not start) printed after the failure that ended the launch.
    """
    lines = [line.strip() for line in diagnostic.splitlines() if line.strip()]
    errors = [line for line in lines if re.search(r"\berror:", line, re.IGNORECASE)]
    if not errors:
        errors = [line for line in lines if re.search(r"\berror\b", line, re.IGNORECASE)]
    return (errors or lines or [""])[-1]


def _report_ssh_clean_exit(
    diagnostic_args: list[str] | None, diagnostic_file: str, terminal_exits: Collection[int], stderr: str
) -> tuple[int, str]:
    """Check whether SSH's zero status hid a remote failure."""
    if not diagnostic_args or not diagnostic_file:
        return 0, ""
    status, diagnostic, interrupted = _report_remote_diagnostic_detail(diagnostic_args, diagnostic_file)
    if status and status in terminal_exits:
        _emit_terminal_remote_exit(status, diagnostic)
    elif status or interrupted:
        step = _last_step_line(diagnostic, stderr)
        step_note = f" after {step!r}" if step else ""
        _out.error(
            Tag.TRANSPORT,
            "connect",
            f"Remote launch was interrupted before a session started{step_note} ({_transport_exit_label(status)}).",
        )
    return status or int(interrupted), diagnostic


async def _run_transport_loop(
    ssh_args: list[str],
    mosh_args: list[str],
    cleanup_cmd: list[str],
    session_name: str,
    config: dict,
    tailscale_host: str = "",
    diagnostic_ssh_args: list[str] | None = None,
    remote_diagnostic_file: str = "",
    on_exit_receipt: Callable[[], bool] | None = None,
    on_clean_exit: Callable[[], None] | None = None,
    ssh_diagnostic_args: list[str] | None = None,
    terminal_exit_codes: Collection[int] = DEFAULT_REMOTE_TERMINAL_EXIT_CODES,
    record_id: str | None = None,
    _handoff: dict[str, Any] | None = None,
) -> int:
    """Run the mosh/SSH transport loop with VPN-aware switching; return the exit status to leave with.

    0 for a session that ended normally; the remote command's own status when it recorded a
    nonzero one (mosh carries none back, so the wrapper writes it, see
    :func:`_read_remote_diagnostic`); 1 when the loop gave up.

    Subscribes to ``vpn.state.changed`` on the event bus. When a message arrives the
    active transport child is terminated and the loop restarts with the correct
    transport for the current VPN state. Falls back gracefully when the bus is
    unavailable — transport still works, just without live switching.

    *tailscale_host* — when set, the loop will attempt to start Tailscale
    automatically before falling back to SSH if mosh fails fast without VPN.
    """
    from .config import get_remote_machine
    from .event_bus import open_bus

    remote_cfg = get_remote_machine(config)
    _vpn_poll_interval = remote_cfg.get("vpn_poll_interval", 3)
    max_attempts = int(remote_cfg.get("reconnect_attempts", 10))
    backoff_seconds = float(remote_cfg.get("reconnect_backoff", 2.0))
    max_backoff_seconds = 30.0
    stable_seconds = float(remote_cfg.get("reconnect_stable_seconds", 300))
    auth_wait_seconds = float(remote_cfg.get("reconnect_auth_wait_seconds", 4 * 3600))
    auth_backoff_seconds = 30.0
    max_auth_backoff_seconds = 900.0
    auth_fault_patterns = remote_cfg.get("reconnect_auth_patterns", DEFAULT_AUTH_FAULT_PATTERNS)
    network_wait_seconds = float(remote_cfg.get("reconnect_network_wait_seconds", 4 * 3600))
    network_fault_patterns = remote_cfg.get("reconnect_network_patterns", DEFAULT_NETWORK_FAULT_PATTERNS)
    local_wait_seconds = float(remote_cfg.get("reconnect_local_wait_seconds", 4 * 3600))
    local_fault_patterns = remote_cfg.get("reconnect_local_patterns", DEFAULT_LOCAL_FAULT_PATTERNS)
    terminal_exits = frozenset(terminal_exit_codes) | DEFAULT_REMOTE_TERMINAL_EXIT_CODES

    state_dir = get_xdg_state_home()
    transport_file = state_dir / f"transport-{session_name}.json"
    outcome_path = transport_outcome_path(session_name)
    loaded_commit = _current_update_commit()
    launched_at = (
        str(_handoff.get("launched_at")) if _handoff and _handoff.get("launched_at") else datetime.now(UTC).isoformat()
    )
    identity = {
        "pid": os.getpid(),
        "launched_at": launched_at,
        "code_commit": loaded_commit,
        "code_version": _installed_package_version(),
    }
    stale_reported_for = str(_handoff.get("target_commit") or "") if _handoff else ""
    ssh_attempt = int(_handoff.get("attempt", 0)) if _handoff else 0
    ssh_drops = int(_handoff.get("drops", 0)) if _handoff else 0
    handoff = _handoff or {}
    ssh_auth_wait = _OutageWait(
        "auth",
        auth_fault_patterns,
        auth_wait_seconds,
        auth_backoff_seconds,
        max_auth_backoff_seconds,
        faults=int(handoff.get("auth_faults", 0)),
        elapsed=handoff.get("auth_elapsed"),
        delay=handoff.get("auth_delay"),
    )
    ssh_network_wait = _OutageWait(
        "network",
        network_fault_patterns,
        network_wait_seconds,
        5.0,
        60.0,
        faults=int(handoff.get("network_faults", 0)),
        elapsed=handoff.get("network_elapsed"),
        delay=handoff.get("network_delay"),
    )
    ssh_local_wait = _OutageWait(
        "local",
        local_fault_patterns,
        local_wait_seconds,
        5.0,
        60.0,
        faults=int(handoff.get("local_faults", 0)),
        elapsed=handoff.get("local_elapsed"),
        delay=handoff.get("local_delay"),
        signal_exits=True,
    )
    ssh_outage_waits = (ssh_local_wait, ssh_auth_wait, ssh_network_wait)
    ssh_delay = float(_handoff.get("delay", backoff_seconds)) if _handoff else backoff_seconds
    ssh_last_error = str(_handoff.get("last_error", "")) if _handoff else ""
    ssh_last_exit = int(_handoff.get("last_exit_code", 0)) if _handoff else 0
    ssh_verdict = "clean_exit"
    ssh_cause: str | None = _handoff.get("cause") if _handoff else None
    ssh_ran = bool(_handoff.get("ssh_ran", False)) if _handoff else False
    pending_ssh_drop: dict[str, Any] | None = _handoff.get("pending_drop") if _handoff else None

    def record_ssh_outcome(state: str) -> None:
        if ssh_ran:
            _write_transport_outcome(
                outcome_path,
                verdict=state,
                last_exit_code=ssh_last_exit,
                failed_attempts=ssh_attempt,
                drops=ssh_drops,
                auth_faults=ssh_auth_wait.faults,
                network_faults=ssh_network_wait.faults,
                local_faults=ssh_local_wait.faults,
                cause=ssh_cause,
                last_error=ssh_last_error,
                **identity,
            )

    async def finish_ssh_operator_exit(stderr: str) -> int:
        nonlocal ssh_last_exit, ssh_last_error, ssh_verdict, ssh_cause
        ssh_cause = None
        if ssh_last_exit == 0 and ssh_diagnostic_args and remote_diagnostic_file:
            ssh_last_exit, diagnostic = await asyncio.to_thread(
                _report_ssh_clean_exit, ssh_diagnostic_args, remote_diagnostic_file, terminal_exits, stderr
            )
            if diagnostic:
                ssh_last_error = diagnostic
            if ssh_last_exit:
                ssh_cause = "remote_launch"
        if ssh_last_exit in terminal_exits:
            ssh_verdict = "refused"
        elif ssh_last_exit:
            ssh_verdict = "interrupted"
        else:
            ssh_verdict = "clean_exit"
        return ssh_last_exit

    vpn_changed = asyncio.Event()

    async def _on_vpn_change(_data):
        vpn_changed.set()

    try:
        bus = open_bus(config)
    except Exception as exc:
        _out.emit(Tag.TRANSPORT, "connect", f"event bus not opened, no live VPN switching: {exc}", err=True)
        bus = None
    listener = asyncio.create_task(bus.subscribe("vpn.state.changed", _on_vpn_change)) if bus else None
    if listener is not None:
        await asyncio.wait({listener}, timeout=0)

    force_ssh = False
    # Bounds the "Tailscale might just be starting up" retry below to a single
    # attempt. _ensure_tailscale_up only proves the SSH/TCP control path is
    # reachable -- it says nothing about mosh's separate UDP data channel, so a
    # host where that channel is blocked (e.g. firewalld not opening
    # 60000-61000/udp for the tailscale0 interface) always reports "reachable"
    # and mosh always fails again immediately, which retried unboundedly here
    # before this cap.
    tailscale_retries = 0
    exit_code = 0
    with _terminate_after_child() as raise_if_terminated:
        try:
            while True:
                if pending_ssh_drop is not None:
                    ssh_ran = True
                    ssh_last_exit = int(pending_ssh_drop.get("returncode", 255))
                    elapsed = float(pending_ssh_drop.get("elapsed", 0.0))
                    stderr_tail = str(pending_ssh_drop.get("stderr_tail", ""))
                    if stderr_tail:
                        ssh_last_error = stderr_tail
                    pending_ssh_drop = None
                    restore_terminal()
                    ssh_drops += 1
                    connected = _format_uptime(elapsed)
                    if elapsed >= stable_seconds:
                        ssh_attempt = 0
                        ssh_delay = backoff_seconds
                        for outage in ssh_outage_waits:
                            outage.reset()
                    outage = _match_outage_wait(ssh_outage_waits, ssh_last_exit, stderr_tail)
                    if outage is not None:
                        ssh_cause = outage.cause
                        waited = outage.begin()
                        if waited >= outage.wait_seconds:
                            ssh_verdict = "gave_up"
                            _emit_outage_gave_up(outage, ssh_last_exit, waited)
                            exit_code = ssh_last_exit
                            break
                        record_ssh_outcome(outage.verdict)
                        wait_delay = _jittered_backoff(outage.delay)
                        _emit_outage_wait(outage, ssh_last_exit, connected, stderr_tail, wait_delay)
                        await asyncio.sleep(wait_delay)
                        outage.advance()
                        continue
                    ssh_cause = "transport"
                    ssh_attempt += 1
                    if ssh_attempt >= max_attempts:
                        ssh_verdict = "gave_up"
                        reason_line = _remote_failure_line(ssh_last_error)
                        reason_note = f" ({reason_line})" if reason_line else ""
                        _out.error(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nConnection lost (ssh exit {ssh_last_exit}) after {connected} connected{reason_note}, "
                            f"and {max_attempts} reconnect attempts did not restore it — giving up. The remote session "
                            "is most likely still running; reattach with the same command.",
                        )
                        exit_code = ssh_last_exit
                        break
                    record_ssh_outcome("reconnecting")
                    wait_delay = _jittered_backoff(ssh_delay)
                    _out.emit(
                        Tag.TRANSPORT,
                        "reconnect",
                        f"\nConnection lost (ssh exit {ssh_last_exit}) after {connected} connected — reattaching "
                        f"in {wait_delay:.0f}s (attempt {ssh_attempt}/{max_attempts})...",
                        err=True,
                    )
                    await asyncio.sleep(wait_delay)
                    ssh_delay = min(ssh_delay * 2, max_backoff_seconds)
                    continue
                vpn_active = await asyncio.to_thread(_is_vpn_active, _vpn_poll_interval)
                vpn_changed.clear()

                args = ssh_args if (vpn_active or force_ssh) else mosh_args
                transport_type = "ssh" if (vpn_active or force_ssh) else "mosh"
                force_ssh = False
                _out.emit(
                    Tag.TRANSPORT,
                    "connect",
                    f"\n{'VPN active' if vpn_active else 'No VPN'} — connecting via {transport_type}...",
                    err=True,
                )

                with _logged_transport_stderr() as tee:
                    proc = subprocess.Popen(args, stderr=tee.sink if tee is not None else None)
                    _write_transport_state(transport_file, session_name, os.getpid(), proc.pid, transport_type)

                    start_time = _monotonic()
                    _vpn_poll_ticks = 0
                    _vpn_poll_every = max(1, int(_vpn_poll_interval / 0.5))
                    # Poll process while watching for NATS VPN signal.
                    # Also poll VPN state directly every vpn_poll_interval seconds as a
                    # fallback — mosh never exits when UDP is blocked by VPN, so NATS alone
                    # is insufficient; the direct poll catches the case where the NATS
                    # connection drops when VPN changes routing.
                    while proc.poll() is None:
                        if vpn_changed.is_set():
                            proc.terminate()
                            try:
                                proc.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                proc.kill()  # Not covered: requires proc to ignore SIGTERM
                                proc.wait()
                            break
                        _vpn_poll_ticks += 1
                        if (
                            transport_type == "mosh"
                            and _vpn_poll_ticks % _vpn_poll_every == 0
                            and await asyncio.to_thread(_is_vpn_active, _vpn_poll_interval)
                        ):
                            _out.emit(
                                Tag.TRANSPORT, "reconnect", "\nVPN detected — switching from mosh to SSH...", err=True
                            )
                            proc.terminate()
                            try:
                                proc.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait()
                            vpn_changed.set()
                            break
                        await asyncio.sleep(0.5)
                    else:
                        proc.wait()

                elapsed = _monotonic() - start_time
                stderr_tail = "\n".join(tee.lines) if tee is not None else ""
                # A signal forwarded to the client ends it; unwind instead of switching transport.
                raise_if_terminated()
                transport_file.unlink(missing_ok=True)

                if on_exit_receipt is not None and await asyncio.to_thread(on_exit_receipt):
                    ssh_last_exit = 0
                    ssh_verdict = "clean_exit"
                    if on_clean_exit is not None:
                        on_clean_exit()
                    return 0
                if vpn_changed.is_set():
                    _out.emit(Tag.TRANSPORT, "reconnect", "\nVPN state changed — switching transport...", err=True)
                    continue

                if transport_type == "ssh":
                    ssh_ran = True
                    ssh_last_exit = proc.returncode if proc.returncode is not None else 1
                    if stderr_tail:
                        ssh_last_error = stderr_tail
                    if ssh_last_exit in _SSH_OPERATOR_EXIT_CODES:
                        exit_code = await finish_ssh_operator_exit(stderr_tail)
                        break
                    if ssh_last_exit in terminal_exits:
                        ssh_verdict = "refused"
                        ssh_cause = "remote_launch"
                        restore_terminal()
                        diagnostic = ""
                        remote_status: int | None = None
                        if ssh_diagnostic_args and remote_diagnostic_file:
                            remote_status, diagnostic = await asyncio.to_thread(
                                _report_remote_diagnostic, ssh_diagnostic_args, remote_diagnostic_file
                            )
                            if diagnostic:
                                ssh_last_error = diagnostic
                        exit_code = remote_status or ssh_last_exit
                        _emit_terminal_remote_exit(exit_code, diagnostic)
                        break
                    diagnostic = ""
                    if (
                        ssh_last_exit != 255
                        and elapsed < 3
                        and ssh_drops == 0
                        and ssh_diagnostic_args
                        and remote_diagnostic_file
                    ):
                        remote_status, diagnostic = await asyncio.to_thread(
                            _report_remote_diagnostic, ssh_diagnostic_args, remote_diagnostic_file
                        )
                        if remote_status or diagnostic:
                            ssh_verdict = "refused"
                            ssh_cause = "remote_launch"
                            if diagnostic:
                                ssh_last_error = diagnostic
                            final_status = remote_status or ssh_last_exit
                            restore_terminal()
                            if final_status in terminal_exits:
                                _emit_terminal_remote_exit(final_status, diagnostic)
                            elif failure := _remote_failure_line(diagnostic):
                                _out.error(
                                    Tag.TRANSPORT,
                                    "reconnect",
                                    f"\nRemote launch failed after {elapsed:.1f}s, giving up: {failure}",
                                )
                            else:
                                _out.error(
                                    Tag.TRANSPORT,
                                    "connect",
                                    f"\nThe remote launch exited {final_status} after {elapsed:.1f}s.",
                                )
                            exit_code = final_status
                            break
                    if elapsed < 3 and ssh_drops == 0:
                        if await asyncio.to_thread(_is_vpn_active, _vpn_poll_interval):
                            for retry_delay in (1, 2, 4):
                                _out.emit(
                                    Tag.TRANSPORT,
                                    "reconnect",
                                    f"\nSSH failed — retrying in {retry_delay}s...",
                                    err=True,
                                )
                                time.sleep(retry_delay)
                                with _logged_transport_stderr() as retry_tee:
                                    proc2 = subprocess.Popen(
                                        args, stderr=retry_tee.sink if retry_tee is not None else None
                                    )
                                    _write_transport_state(
                                        transport_file, session_name, os.getpid(), proc2.pid, transport_type
                                    )
                                    while proc2.poll() is None:
                                        if vpn_changed.is_set():
                                            proc2.terminate()
                                            proc2.wait()
                                            break
                                        await asyncio.sleep(0.5)
                                    else:
                                        proc2.wait()
                                retry_stderr = "\n".join(retry_tee.lines) if retry_tee is not None else ""
                                if retry_stderr:
                                    ssh_last_error = retry_stderr
                                transport_file.unlink(missing_ok=True)
                                raise_if_terminated()
                                if on_exit_receipt is not None and await asyncio.to_thread(on_exit_receipt):
                                    ssh_last_exit = 0
                                    ssh_verdict = "clean_exit"
                                    if on_clean_exit is not None:
                                        on_clean_exit()
                                    return 0
                                ssh_last_exit = proc2.returncode if proc2.returncode is not None else 1
                                if ssh_last_exit in _SSH_OPERATOR_EXIT_CODES:
                                    final_status = await finish_ssh_operator_exit(retry_stderr)
                                    if final_status == 0 and on_clean_exit is not None:
                                        on_clean_exit()
                                    return final_status
                                if ssh_last_exit in terminal_exits:
                                    ssh_verdict = "refused"
                                    ssh_cause = "remote_launch"
                                    restore_terminal()
                                    retry_diag = ""
                                    if ssh_diagnostic_args and remote_diagnostic_file:
                                        _, retry_diag = await asyncio.to_thread(
                                            _report_remote_diagnostic, ssh_diagnostic_args, remote_diagnostic_file
                                        )
                                        if retry_diag:
                                            ssh_last_error = retry_diag
                                    _emit_terminal_remote_exit(ssh_last_exit, retry_diag)
                                    return ssh_last_exit
                                if vpn_changed.is_set():
                                    _out.emit(
                                        Tag.TRANSPORT,
                                        "reconnect",
                                        "\nVPN state changed — switching transport...",
                                        err=True,
                                    )
                                    break
                            if vpn_changed.is_set():
                                continue
                            ssh_verdict = "gave_up"
                            ssh_cause = "transport"
                            _out.error(Tag.TRANSPORT, "reconnect", "\nSSH failed after retries — giving up.")
                            exit_code = 1
                            break
                        ssh_verdict = "gave_up"
                        ssh_cause = "transport"
                        _out.error(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nTransport exited too quickly ({elapsed:.1f}s) — giving up.",
                        )
                        exit_code = 1
                        break

                    restore_terminal()
                    installed_commit = _current_update_commit()
                    if loaded_commit and installed_commit not in ("", loaded_commit, stale_reported_for):
                        stale_reported_for = installed_commit
                        loop_handoff_payload: dict[str, Any] = {
                            "schema_version": RECONNECT_HANDOFF_SCHEMA_VERSION,
                            "mode": "loop",
                            "from_commit": loaded_commit,
                            "target_commit": installed_commit,
                            "launched_at": launched_at,
                            "ssh_args": list(ssh_args),
                            "mosh_args": list(mosh_args),
                            "cleanup_cmd": list(cleanup_cmd),
                            "session_name": session_name,
                            "config": config,
                            "tailscale_host": tailscale_host,
                            "diagnostic_ssh_args": list(diagnostic_ssh_args) if diagnostic_ssh_args else None,
                            "ssh_diagnostic_args": list(ssh_diagnostic_args) if ssh_diagnostic_args else None,
                            "remote_diagnostic_file": remote_diagnostic_file,
                            "terminal_exit_codes": sorted(terminal_exits),
                            "record_id": record_id,
                            "launch_log_path": os.environ.get("AI_CLI_LAUNCH_LOG", ""),
                            "ssh_ran": ssh_ran,
                            "attempt": ssh_attempt,
                            "drops": ssh_drops,
                            **_outage_wait_handoff(ssh_outage_waits),
                            "delay": ssh_delay,
                            "last_error": ssh_last_error,
                            "last_exit_code": ssh_last_exit,
                            "cause": ssh_cause,
                            "pending_drop": {
                                "returncode": ssh_last_exit,
                                "elapsed": elapsed,
                                "stderr_tail": stderr_tail,
                            },
                        }
                        if not _try_reexec_reconnect(
                            loop_handoff_payload,
                            loaded_commit=loaded_commit,
                            installed_commit=installed_commit,
                        ):
                            _out.warning(
                                Tag.TRANSPORT,
                                "reconnect",
                                f"this launcher is running ai-cli-utils {loaded_commit[:12]}, older than the installed "
                                f"{installed_commit[:12]}; fixes since then are not active in it. Reattach with the same "
                                "command to load them -- the remote session keeps running.",
                            )
                    ssh_drops += 1
                    connected = _format_uptime(elapsed)
                    if elapsed >= stable_seconds:
                        ssh_attempt = 0
                        ssh_delay = backoff_seconds
                        for outage in ssh_outage_waits:
                            outage.reset()
                    outage = _match_outage_wait(ssh_outage_waits, ssh_last_exit, stderr_tail)
                    if outage is not None:
                        ssh_cause = outage.cause
                        waited = outage.begin()
                        if waited >= outage.wait_seconds:
                            ssh_verdict = "gave_up"
                            _emit_outage_gave_up(outage, ssh_last_exit, waited)
                            exit_code = ssh_last_exit
                            break
                        record_ssh_outcome(outage.verdict)
                        wait_delay = _jittered_backoff(outage.delay)
                        _emit_outage_wait(outage, ssh_last_exit, connected, stderr_tail, wait_delay)
                        await asyncio.sleep(wait_delay)
                        outage.advance()
                        continue
                    ssh_cause = "transport"
                    ssh_attempt += 1
                    if ssh_attempt >= max_attempts:
                        if ssh_last_exit != 255 and ssh_diagnostic_args and remote_diagnostic_file:
                            _, give_up_diag = await asyncio.to_thread(
                                _report_remote_diagnostic, ssh_diagnostic_args, remote_diagnostic_file
                            )
                            if give_up_diag:
                                ssh_last_error = give_up_diag
                        ssh_verdict = "gave_up"
                        reason_line = _remote_failure_line(ssh_last_error)
                        reason_note = f" ({reason_line})" if reason_line else ""
                        _out.error(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nConnection lost (ssh exit {ssh_last_exit}) after {connected} connected{reason_note}, "
                            f"and {max_attempts} reconnect attempts did not restore it — giving up. The remote session "
                            "is most likely still running; reattach with the same command.",
                        )
                        exit_code = ssh_last_exit
                        break
                    record_ssh_outcome("reconnecting")
                    wait_delay = _jittered_backoff(ssh_delay)
                    _out.emit(
                        Tag.TRANSPORT,
                        "reconnect",
                        f"\nConnection lost (ssh exit {ssh_last_exit}) after {connected} connected — reattaching "
                        f"in {wait_delay:.0f}s (attempt {ssh_attempt}/{max_attempts})...",
                        err=True,
                    )
                    await asyncio.sleep(wait_delay)
                    ssh_delay = min(ssh_delay * 2, max_backoff_seconds)
                    continue

                # Read the command's result before classifying a fast mosh exit as a link failure
                # or detach. The read consumes the record, so all branches share this result.
                diagnostic = ""
                remote_interrupted = False
                diagnostic_args = diagnostic_ssh_args if transport_type == "mosh" else ssh_diagnostic_args
                if diagnostic_args and remote_diagnostic_file:
                    remote_status, diagnostic, remote_interrupted = await asyncio.to_thread(
                        _report_remote_diagnostic_detail, diagnostic_args, remote_diagnostic_file
                    )
                    if remote_status:
                        if remote_status in terminal_exits:
                            _emit_terminal_remote_exit(remote_status, diagnostic)
                        else:
                            step = _last_step_line(diagnostic, "\n".join(tee.lines) if tee is not None else "")
                            step_note = f" at {step!r}" if step else ""
                            _out.emit(
                                Tag.TRANSPORT,
                                "connect",
                                f"\nThe remote launch failed ({_transport_exit_label(remote_status)}) after {elapsed:.1f}s{step_note}.",
                                err=True,
                            )
                        exit_code = remote_status
                        break
                tee_text = "\n".join(tee.lines) if tee is not None else ""
                if remote_interrupted or (tee is not None and tee.ended_mid_line and proc.returncode in (0, None)):
                    step = _last_step_line(diagnostic, tee_text)
                    step_note = f" after {step!r}" if step else ""
                    _out.error(
                        Tag.TRANSPORT,
                        "connect",
                        f"Remote launch was interrupted before a session started{step_note} "
                        f"({_transport_exit_label(proc.returncode)}).",
                    )
                    exit_code = proc.returncode if proc.returncode not in (0, None) else 1
                    break

                if proc.returncode in terminal_exits:
                    _emit_terminal_remote_exit(proc.returncode, diagnostic)
                    exit_code = proc.returncode
                    break

                # Mosh failed before establishing a session — check for VPN or unreachable host.
                # Threshold of 60s covers both fast TCP failures (~10s with ConnectTimeout=10)
                # and SSH banner exchange timeouts (~30s when host is reachable but SSH hangs).
                if transport_type == "mosh" and proc.returncode not in (0, None) and elapsed < 60:
                    if failure := _remote_failure_line(diagnostic):
                        _out.emit(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nRemote launch failed after {elapsed:.1f}s, giving up: {failure}",
                            err=True,
                        )
                        exit_code = 1
                        break
                    if await asyncio.to_thread(_is_vpn_active, _vpn_poll_interval):
                        _out.emit(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nmosh failed ({elapsed:.1f}s), VPN detected — switching to SSH...",
                            err=True,
                        )
                        continue
                    # Mosh failed fast without VPN — try to bring Tailscale up first.
                    # Only fall back to SSH if Tailscale can't be recovered, and only
                    # retry once: a second fast failure right after "Tailscale up"
                    # means the SSH/TCP control path is fine but mosh's UDP data
                    # channel specifically is blocked, not that Tailscale was down.
                    if tailscale_host and tailscale_retries < 1 and await _ensure_tailscale_up(tailscale_host):
                        tailscale_retries += 1
                        _out.emit(Tag.TRANSPORT, "reconnect", "\nTailscale up — retrying mosh...", err=True)
                        continue  # retry mosh with Tailscale now reachable
                    if tailscale_retries >= 1:
                        _out.emit(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nmosh failed again quickly ({elapsed:.1f}s) even though the host is "
                            "reachable — this usually means mosh's UDP data channel (default ports "
                            "60000-61000) is blocked (e.g. by the remote host's firewall), not that "
                            "Tailscale is down. Falling back to SSH; to restore mosh, allow that UDP "
                            "range to the remote host (firewalld: `firewall-cmd --add-port="
                            "60000-61000/udp` or trust the tailscale0 interface).",
                            err=True,
                        )
                    else:
                        _out.emit(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nmosh failed ({elapsed:.1f}s), host unreachable — falling back to SSH...",
                            err=True,
                        )
                    force_ssh = True
                    continue

                if elapsed < 3:
                    if failure := _remote_failure_line(diagnostic):
                        # Last, so the cause is what the user reads, not a generic timing line.
                        _out.emit(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nRemote launch failed after {elapsed:.1f}s, giving up: {failure}",
                            err=True,
                        )
                    else:
                        _out.emit(
                            Tag.TRANSPORT,
                            "reconnect",
                            f"\nTransport exited too quickly ({elapsed:.1f}s) — giving up.",
                            err=True,
                        )
                    exit_code = 1
                    break

                # A mosh session that ends quickly with a "successful" exit code is
                # ambiguous: mosh propagates whatever the remote command exited with,
                # so a fast, clean exit can be a real user detach OR the remote-side
                # command (tmux/session setup) silently no-op'ing on a transient
                # condition (e.g. a stale session-name collision) and exiting 0 without
                # ever actually starting a session. The mosh-fail branch above only
                # catches a non-zero return code, so this case previously fell straight
                # through to a bare, silent exit — surface it instead.
                if transport_type == "mosh" and not diagnostic and elapsed < 15:
                    _out.emit(
                        Tag.TRANSPORT,
                        "reconnect",
                        f"\nmosh session ended after {elapsed:.1f}s (exit code "
                        f"{proc.returncode}) — if you didn't intentionally detach this "
                        "quickly, the remote session likely failed to start (e.g. a "
                        "transient session-name collision); try the command again.",
                        err=True,
                    )

                # A non-zero mosh exit outside the fast-failure windows is neither
                # a normal detach nor explained by one of the named diagnostics
                # above. Preserve its exact values so a transient recurrence is
                # actionable.
                elif transport_type == "mosh" and proc.returncode not in (0, None):
                    _out.emit(
                        Tag.TRANSPORT,
                        "reconnect",
                        "\nmosh exited without a recognized diagnostic branch "
                        f"({_transport_exit_label(proc.returncode)}, returncode={proc.returncode}, elapsed={elapsed:.1f}s) — this is an "
                        "unexplained transient failure; please retry and report if it recurs "
                        "with these exact numbers.",
                        err=True,
                    )
                    exit_code = proc.returncode
                elif proc.returncode not in (0, None):
                    step = _last_step_line(diagnostic, tee_text)
                    step_note = f" at {step!r}" if step else ""
                    _out.error(
                        Tag.TRANSPORT,
                        "connect",
                        f"Remote launch via {transport_type} ended with {_transport_exit_label(proc.returncode)} "
                        f"after {elapsed:.1f}s{step_note}.",
                    )
                    exit_code = proc.returncode

                break  # Normal exit (user detached or session ended)
            if exit_code == 0 and on_clean_exit is not None:
                on_clean_exit()
        except _Terminated:
            ssh_verdict = "terminated"
            raise
        finally:
            transport_file.unlink(missing_ok=True)
            # Before anything else in this block, and unconditionally rather than only on a
            # clean exit: every way out of the loop above -- normal detach, a killed child, a
            # give-up branch, an exception -- leaves the terminal in whatever modes the remote
            # set, and the paths that skipped a graceful shutdown are precisely the ones where
            # the remote never sent its own disable sequences. Restoring first also means the
            # messages below are printed to a sane terminal.
            restore_terminal()
            record_ssh_outcome(ssh_verdict)
            if listener is not None:
                listener.cancel()
                await asyncio.wait({listener})
                if not listener.cancelled():
                    listener.exception()
            if bus is not None:
                with contextlib.suppress(Exception):
                    await bus.close()
            subprocess.run(cleanup_cmd, capture_output=True, check=False)
    return exit_code
