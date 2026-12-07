"""Persistent, bounded log files for session-launch diagnostics.

Every record a launch produces reaches its log through the output module's file
sink, rendered from the record itself, so a line's level is the
record's own. The stderr mirror here only adds what is not a record: a traceback,
or a line some library printed. A log that cannot be created or written is
skipped: it never changes what the terminal shows.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import re
import signal
import subprocess
import sys
import threading
import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from . import config
from . import output as _out
from .output import inert

_LOG_DIRECTORY = "launch-logs"
# The generated session script passes its launch's log path to `ai internal emit` and
# `ai internal progress` in this variable, so their warnings and errors are stored there.
LAUNCH_LOG_ENV = "AI_CLI_LAUNCH_LOG"
SESSION_LAUNCH_LOG_ENV = "AI_CLI_SESSION_LAUNCH_LOG"
_IDENTITY_PREFIX = "launch log for session "
_LOG_NAME = re.compile(r"^(?P<stem>.+)-(?P<stamp>\d{8}T\d{6}\.\d{6}Z)-\d+(?:-\d+)?\.log$")
_IDENTITY_SCAN_BYTES = 65536
#: Set by the mosh wrapper of ``ai c -R``: a file on this host that receives a copy of this
#: launch's log lines, so the launching machine can read why a refused launch failed after mosh
#: has cleared the screen. Read once and removed from the environment, so nothing the launch
#: starts (tmux, the session script) inherits it.
REMOTE_DIAGNOSTIC_ENV = "AI_CLI_REMOTE_DIAGNOSTIC_FILE"
AGENT_DIAGNOSTIC_ENV = "AI_CLI_AGENT_DIAGNOSTIC_FILE"
_STARTUP_DIAGNOSTIC_SECONDS = 15
_PANE_TAIL_LINES = 12
AGENT_TAIL_LIMIT = 8192
_MAX_LOGS_PER_SESSION = 20

# Breaks a launch-log path tie when the clock cannot. See create_launch_log.
_PATH_UNIQUIFIER = itertools.count()


def _safe_session_name(session_name: str) -> str:
    """Return a filename-safe session identifier without exposing a path."""
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "-", session_name).strip(".-")
    return normalized[:64] or "launch"


class _LoggingStderr(_out.MirroredStream):
    """Mirror the text written to launch stderr that is not a record into the launch log."""

    def __init__(self, stream: TextIO, log: LaunchLog):
        self._stream = stream
        self._log_file = log
        self._partial = ""

    @property
    def unmirrored(self) -> TextIO:
        return self._stream

    def write(self, message: str) -> int:
        written = self._stream.write(message)
        self._partial += message
        while "\n" in self._partial:
            line, self._partial = self._partial.split("\n", 1)
            self._log(line)
        return written

    def _log(self, line: str) -> None:
        line = inert(line)
        if line.strip():
            self._log_file.write_line(_out.file_text_line(line))

    def flush(self) -> None:
        if self._partial:
            self._log(self._partial)
            self._partial = ""
        self._stream.flush()

    # typing.TextIO defines these as stubs returning None, so __getattr__ never
    # sees them: without explicit delegation a terminal reads as "not a TTY".
    def isatty(self) -> bool:
        return self._stream.isatty()

    def fileno(self) -> int:
        return self._stream.fileno()

    @property
    def encoding(self) -> str:
        return self._stream.encoding

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


@dataclass
class LaunchLog:
    """A launch log and its stderr mirror, kept alive until process handoff.

    ``path`` is None when the log could not be created; every write is then a no-op.
    """

    path: Path | None
    stderr: TextIO = field(init=False)
    _file: TextIO | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _mirror: TextIO | None = field(default=None, repr=False)
    #: The :data:`REMOTE_DIAGNOSTIC_ENV` file this log copies its lines into, or "".
    mirror_path: str = field(default="", init=False)

    def __post_init__(self) -> None:
        self.stderr = _LoggingStderr(sys.stderr, self)
        mirror = os.environ.pop(REMOTE_DIAGNOSTIC_ENV, "")
        self.mirror_path = mirror
        if mirror:
            with contextlib.suppress(OSError):
                Path(mirror).parent.mkdir(parents=True, exist_ok=True)
                # Held open for the launch's life and closed by close(), like the log itself.
                self._mirror = Path(mirror).open("a", encoding="utf-8")  # noqa: SIM115

    def write_line(self, line: str) -> None:
        """Append one line; a log that stops accepting writes is closed and the line dropped."""
        with self._lock:
            if self._mirror is not None:
                try:
                    self._mirror.write(f"{line}\n")
                    self._mirror.flush()
                except (OSError, ValueError):
                    with contextlib.suppress(OSError, ValueError):
                        self._mirror.close()
                    self._mirror = None
            if self._file is None:
                return
            try:
                self._file.write(f"{line}\n")
                self._file.flush()
            except (OSError, ValueError):
                with contextlib.suppress(OSError, ValueError):
                    self._file.close()
                self._file = None

    def install_stderr(self) -> None:
        """Capture subsequent launch diagnostics while preserving live stderr."""
        sys.stderr = self.stderr  # type: ignore[assignment]

    def close(self) -> None:
        with self._lock:
            if self._mirror is not None:
                with contextlib.suppress(OSError, ValueError):
                    self._mirror.close()
                self._mirror = None
            if self._file is not None:
                with contextlib.suppress(OSError, ValueError):
                    self._file.close()
                self._file = None

    @property
    def live_stderr(self) -> TextIO:
        """Return the original stderr stream without re-recording a line."""
        return self.stderr._stream  # type: ignore[attr-defined]

    def record_exception(self, exc: BaseException) -> None:
        """Write ``exc``'s traceback into the log, one line per traceback line.

        A launch that raises unwinds through the code that closes its log, so the traceback
        Python prints afterwards reaches the terminal only.
        """
        lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        for line in "".join(lines).splitlines():
            if line.strip():
                self.write_line(_out.file_text_line(f"[launch] crash: {inert(line)}"))


def create_launch_log(session_name: str) -> LaunchLog:
    """Create a timestamped launch log and retain only recent logs per session.

    If the log directory or file cannot be created, the launch gets a log that
    records nothing rather than an error: diagnostics are never why a launch fails.
    """
    safe_name = _safe_session_name(session_name)
    log_dir = log_directory()
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return LaunchLog(path=None)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    path = log_dir / f"{safe_name}-{timestamp}-{os.getpid()}.log"
    while path.exists():
        # The timestamp is only as unique as the platform clock is fine-grained. This
        # format asks for microseconds, but `time()` granularity is about 15.6 ms on
        # Windows, so two launches inside one tick resolve to the same path and the
        # second silently reopens the first's file. One process writes one launch log,
        # so production never reached this; the retention count did, reporting fewer
        # files than the limit because several of them were the same file.
        path = log_dir / f"{safe_name}-{timestamp}-{os.getpid()}-{next(_PATH_UNIQUIFIER)}.log"

    for stale in sorted(log_dir.glob(f"{safe_name}-*.log"), key=lambda item: item.stat().st_mtime, reverse=True)[
        _MAX_LOGS_PER_SESSION - 1 :
    ]:
        # A log that cannot be removed is one another process still holds open, which
        # means it is still being written -- so keeping it is the correct outcome, not
        # a concession to one platform. POSIX unlinks an open file happily (the inode
        # outlives the directory entry), which is exactly why this was invisible there.
        # Windows raises `PermissionError: [WinError 32]`, which `missing_ok` does not
        # suppress, so `ai c` died inside log setup before launching anything as soon
        # as a prune candidate belonged to a live session.
        with contextlib.suppress(OSError):
            stale.unlink(missing_ok=True)

    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL, 0o600)
        log_file = os.fdopen(fd, "a", encoding="utf-8")
    except OSError:
        return LaunchLog(path=None)
    launch_log = LaunchLog(path=path, _file=log_file)
    launch_log.write_line(_out.file_text_line(f"launch log started for session {safe_name}"))
    return launch_log


def open_launch_log(path: str) -> LaunchLog:
    """Reopen the existing launch log at ``path`` for appending; never create one.

    The session script outlives its launch, so its records join that launch's log.
    A log that is gone (pruned, or never created) or cannot be opened records nothing.
    """
    log_path = Path(path)
    if not log_path.is_file():
        return LaunchLog(path=None)
    try:
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND)
        log_file = os.fdopen(fd, "a", encoding="utf-8")
    except OSError:
        return LaunchLog(path=None)
    return LaunchLog(path=log_path, _file=log_file)


def log_directory() -> Path:
    """The directory holding every launch log on this host."""
    return config.get_xdg_state_home() / _LOG_DIRECTORY


def record_identity(path: str | None, ai_name: str, tmux_session: str) -> None:
    """Name the session a launch resolved to in its log.

    A log file is named after what the launch was given (``ai c 3`` writes ``3-...log``),
    which is not yet the session's name; this line is how :func:`session_launch_logs`
    finds the log by the session's name or its tmux session.
    """
    if not path:
        return
    log = open_launch_log(path)
    try:
        log.write_line(_out.file_text_line(f"{_IDENTITY_PREFIX}{ai_name} (tmux session {tmux_session})"))
    finally:
        log.close()


def _names_session(path: Path, session: str) -> bool:
    """Whether the top of ``path`` names ``session``: its identity line, or (in a log from
    before identity lines) the launcher's ``session: resolved NAME`` or handoff line."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            head = handle.read(_IDENTITY_SCAN_BYTES)
    except OSError:
        return False
    if f"{_IDENTITY_PREFIX}{session} (" in head or f"(tmux session {session})" in head:
        return True
    name = re.escape(session)
    return re.search(rf"\] session: resolved {name}(?=[\s(]|$)|\] handoff: .*\({name}\)$", head, re.M) is not None


def session_launch_logs(session: str) -> list[Path]:
    """Every launch log of ``session`` on this host, newest first.

    ``session`` is the name the launch was given, the session's name or its tmux session.
    A log matches when its file is named after ``session`` or its identity line
    (:func:`record_identity`) names it.
    """
    directory = log_directory()
    safe = _safe_session_name(session)
    try:
        candidates = list(directory.glob("*.log"))
    except OSError:
        return []
    found = []
    for path in candidates:
        match = _LOG_NAME.match(path.name)
        if match and (match["stem"] == safe or _names_session(path, session)):
            found.append((match["stamp"], path.name, path))
    return [path for _stamp, _name, path in sorted(found, reverse=True)]


def _pane_tail() -> str:
    """Read this pane while it still exists, leaving all the agent's descriptors intact."""
    from . import tmux_binary

    pane = os.environ.get("TMUX_PANE", "")
    if not re.fullmatch(r"%[0-9]+", pane):
        return ""
    try:
        result = subprocess.run(
            tmux_binary.argv("capture-pane", "-p", "-t", pane, "-S", f"-{_PANE_TAIL_LINES}"),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode:
        return ""
    return result.stdout


def agent_program(command: list[str]) -> str:
    """Return the program name past an optional direnv prefix."""
    from .direnv_exec import program_index

    return Path(command[program_index(command)]).name


MIN_AGENT_COLUMNS = 20
MIN_AGENT_ROWS = 5

AGENT_EXIT = "agent exit"
RENDERER_LOSS = "renderer loss"
TERMINAL_LOST = "terminal lost"


def terminal_size() -> tuple[int, int] | None:
    """This process's terminal as ``(columns, rows)``, or None with no terminal or no reported size."""
    for fd in (0, 1, 2):
        try:
            size = os.get_terminal_size(fd)
        except (OSError, ValueError):
            continue
        if size.columns > 0 and size.lines > 0:
            return size.columns, size.lines
    return None


def exit_cause(status: int, size: tuple[int, int] | None, *, shell_status: bool = False) -> tuple[str, str]:
    """Classify an agent's exit as terminal loss, renderer loss or the agent's own exit, with why.

    A hangup is the terminal going away under the agent: a closed pane, a lost client pty. A
    failure while the terminal is smaller than an agent can draw in is the renderer failing,
    not the agent. Anything else, a clean exit at any size included, is the agent's own exit.

    ``MIN_AGENT_COLUMNS`` by ``MIN_AGENT_ROWS`` is the smallest terminal an agent is started in:
    below it a renderer cannot draw its prompt and exits as soon as it starts or redraws, so the
    session script holds a start until the terminal is at least that big.
    """
    hangup = getattr(signal, "SIGHUP", None)
    if hangup is not None and (status == -hangup or (shell_status and status == 128 + hangup)):
        return TERMINAL_LOST, "the agent's terminal hung up"
    if status != 0 and size is not None and (size[0] < MIN_AGENT_COLUMNS or size[1] < MIN_AGENT_ROWS):
        columns, rows = size
        return (
            RENDERER_LOSS,
            f"the terminal was {columns} columns by {rows} rows, smaller than the "
            f"{MIN_AGENT_COLUMNS} by {MIN_AGENT_ROWS} an agent draws in",
        )
    return AGENT_EXIT, ""


def record_agent_exit(
    path: str,
    name: str,
    program: str,
    status: int,
    elapsed: float,
    failure: OSError | None = None,
    *,
    diagnostic_path: str = "",
    terminal_output: str | None = None,
    shell_status: bool = False,
    force_diagnostic: bool = False,
    record_clean_exit: bool = False,
) -> None:
    """Log failures and startup exits, with an option to log later clean exits."""
    early = elapsed < _STARTUP_DIAGNOSTIC_SECONDS or force_diagnostic
    if status == 0 and failure is None and not (early or record_clean_exit):
        return
    save_diagnostic = early and status not in (130, -signal.SIGINT)
    tail = []
    if save_diagnostic:
        observed = _pane_tail() if terminal_output is None else terminal_output
        lines = [inert(line).rstrip() for line in observed[-AGENT_TAIL_LIMIT:].split("\n")]
        tail = [line for line in lines if line][-_PANE_TAIL_LINES:]
    if failure is not None:
        description = f"{program} could not be started: {failure}"
    elif status < 0:
        try:
            signame = signal.Signals(-status).name
        except ValueError:
            signame = f"signal {-status}"
        description = f"{program} was ended by {signame}"
    else:
        description = f"{program} exited with status {status}"
        if shell_status and status > 128:
            # The shell also returns this value when the child explicitly exits with it.
            with contextlib.suppress(ValueError):
                description += f" (possible {signal.Signals(status - 128).name})"
    if failure is None:
        cause, why = exit_cause(status, terminal_size(), shell_status=shell_status)
        description += f" after {elapsed:.1f}s; cause: {cause}" + (f" ({why})" if why else "")
    else:
        description += f" after {elapsed:.1f}s"
    log = open_launch_log(path) if path else LaunchLog(None)
    remote = open_launch_log(diagnostic_path) if save_diagnostic and diagnostic_path else None
    message = f"{name}: {description}"
    previous = _out.attach_file_sink(log.write_line)
    try:
        level = _out.Level.INFO if status == 0 else _out.Level.WARNING
        _out.emit(_out.Tag.SESSION, "exit", message, err=True, level=level)
        for line in tail:
            # Terminal text is local diagnostics, outside the telemetry sink.
            log.write_line(_out.file_text_line(f"[session] exit: Recent output: {line}"))
        if remote is not None:
            remote.write_line("\n".join([message, *tail]))
    finally:
        _out.flush_sinks()
        _out.attach_file_sink(previous)
        log.close()
        if remote is not None:
            remote.close()


def record_shell_agent_exit(path: str, name: str, engine: str, status: str, elapsed: str) -> None:
    """Adapt Bash and zsh wait statuses to the shared agent exit logger."""
    record_agent_exit(
        path,
        name,
        "agent",
        int(status),
        float(elapsed),
        diagnostic_path=os.environ.get(AGENT_DIAGNOSTIC_ENV, ""),
        shell_status=True,
        force_diagnostic=engine == "cx" and status == "76",
    )
