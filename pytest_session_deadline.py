"""End a stuck CI test session in time and name what it was doing: ``pytest -p pytest_session_deadline --session-deadlines=TABLE``.

TABLE is a TOML file with a ``grace_seconds`` number and a ``[deadline_seconds]`` table keyed by
lane (``linux``, ``macos``, ``windows``). The lane is this platform's. Each CI job's pytest step
loads the plugin with the repository's table, ``config/ci-session-deadlines.toml``, and each lane's
deadline sits below its job's ``timeout-minutes``, so a run that cannot finish fails with evidence
instead of being cancelled without any.

When the deadline passes, every xdist worker writes what it is running (or the last test it ran)
and every thread's stack to stderr, each half a second apart so their stacks do not interleave, then the controller writes its own stacks and interrupts
pytest, as a Ctrl-C would. The run then ends the usual way: xdist stops its workers, pytest prints
its summary, and the JUnit report is written. If the run has still not ended ``grace_seconds``
later, the controller writes its stacks again and exits with pytest's interrupted status.

A worker that dies is named as soon as xdist reports it: ``[gw2] crashed while running
<test id>``. Before this, the crashed test appeared only in the final summary, which a cancelled
job never prints. A thread-method pytest-timeout kill inside a worker is one such death. Its
report and thread stacks would go to the worker's discarded stdout, so a worker's thread timer is
set here instead, and on expiry it writes pytest-timeout's own report to the worker's stderr.

A deadline in place of pytest-timeout's ``--session-timeout``: that option is checked between
tests, so it cannot end a session stuck after its last test, in a session-finish hook or with the
xdist controller waiting on a worker.
"""

from __future__ import annotations

import faulthandler
import os
import signal
import sys
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_WORKER_INPUT_KEY = "session_deadline"
_WATCHDOG_ATTRIBUTE = "_session_deadline_watchdog"
_WORKER_LEAD_SECONDS = 2.0
_WORKER_STAGGER_SECONDS = 0.5


def pytest_addoption(parser: Any) -> None:
    parser.addoption(
        "--session-deadlines",
        action="store",
        default=None,
        metavar="TABLE",
        help="End the session after this platform's deadline in this TOML table, writing every thread's stack.",
    )


def _lane() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def _positive_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value > 0


def _read_table(path: str) -> tuple[float, float]:
    try:
        table = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise pytest.UsageError(f"--session-deadlines cannot read {path}: {exc}") from exc
    lane = _lane()
    deadlines = table.get("deadline_seconds")
    deadline = deadlines.get(lane) if isinstance(deadlines, dict) else None
    grace = table.get("grace_seconds")
    if not _positive_number(deadline) or not _positive_number(grace):
        raise pytest.UsageError(
            f"--session-deadlines {path} needs a positive grace_seconds and a positive [deadline_seconds] {lane}",
        )
    return float(deadline), float(grace)


def _seconds(value: float) -> str:
    return f"{value:g} s"


def _stderr_fileno() -> int:
    """The descriptor behind ``sys.stderr``: on Windows an xdist worker's fd 2 is ``NUL`` and its stderr is a copy."""
    try:
        return sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return 2


@dataclass
class _Watchdog:
    """One process's deadline: report at ``fire_at``; the controller also interrupts, then exits after ``grace``."""

    fire_at: float
    deadline: float
    label: str
    grace: float | None
    current: str | None = None
    last: str | None = None

    def __post_init__(self) -> None:
        self._stderr = os.dup(_stderr_fileno())
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="session-deadline", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        os.close(self._stderr)

    def _where(self) -> str:
        if self.current is not None:
            return f"while running {self.current}"
        if self.last is not None:
            return f"outside any test, after {self.last}"
        return "outside any test"

    def _write(self, text: str) -> None:
        os.write(self._stderr, f"\n{self.label}{text}\n".encode("utf-8", "replace"))

    def _dump(self) -> None:
        faulthandler.dump_traceback(file=self._stderr, all_threads=True)

    def _run(self) -> None:
        if self._stop.wait(max(0.0, self.fire_at - time.time())):
            return
        reached = f"session deadline of {_seconds(self.deadline)} reached {self._where()}"
        if self.grace is None:
            self._write(f"{reached}; its threads:")
            self._dump()
            return
        self._write(f"{reached}; this process's threads, then pytest is interrupted:")
        self._dump()
        _interrupt_main_thread()
        if self._stop.wait(self.grace):
            return
        self._write(f"the session did not end within {_seconds(self.grace)} of its deadline; its threads, then exit:")
        self._dump()
        os._exit(pytest.ExitCode.INTERRUPTED)


def _interrupt_main_thread() -> None:
    pthread_kill = getattr(signal, "pthread_kill", None)
    main_ident = threading.main_thread().ident
    if pthread_kill is not None and main_ident is not None:
        pthread_kill(main_ident, signal.SIGINT)
    else:
        signal.raise_signal(signal.SIGINT)


def pytest_configure(config: Any) -> None:
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        shared = workerinput.get(_WORKER_INPUT_KEY)
        if shared is None:
            return
        worker = workerinput["workerid"]
        index = int(worker[2:]) if worker[2:].isdigit() else 0
        watchdog = _Watchdog(
            fire_at=shared["at"] - _WORKER_LEAD_SECONDS - _WORKER_STAGGER_SECONDS * index,
            deadline=shared["seconds"],
            label=f"[{worker}] ",
            grace=None,
        )
    else:
        path = config.getoption("session_deadlines")
        if path is None:
            raise pytest.UsageError("pytest_session_deadline needs --session-deadlines=TABLE")
        deadline, grace = _read_table(path)
        watchdog = _Watchdog(fire_at=time.time() + deadline, deadline=deadline, label="", grace=grace)
    setattr(config, _WATCHDOG_ATTRIBUTE, watchdog)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    watchdog = getattr(node.config, _WATCHDOG_ATTRIBUTE, None)
    if watchdog is not None:
        node.workerinput[_WORKER_INPUT_KEY] = {"at": watchdog.fire_at, "seconds": watchdog.deadline}


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item):
    watchdog = getattr(item.config, _WATCHDOG_ATTRIBUTE, None)
    if watchdog is None:
        return (yield)
    watchdog.current = item.nodeid
    try:
        return (yield)
    finally:
        watchdog.current = None
        watchdog.last = item.nodeid


def _timeout_to_stderr(item: pytest.Item, settings: Any) -> None:
    import pytest_timeout

    capture = item.config.pluginmanager.getplugin("capturemanager")
    if capture is not None:
        capture.suspend_global_capture(item)
    stream = os.fdopen(os.dup(_stderr_fileno()), "w", encoding="utf-8", errors="replace")
    writer = type(item.config.get_terminal_writer())(stream)
    item.config.get_terminal_writer = lambda: writer
    pytest_timeout.timeout_timer(item, settings)


@pytest.hookimpl(optionalhook=True, tryfirst=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: Any) -> bool | None:
    if getattr(item.config, "workerinput", None) is None or settings.method != "thread":
        return None
    timer = threading.Timer(settings.timeout, _timeout_to_stderr, (item, settings))
    timer.name = f"pytest_timeout {item.nodeid}"

    def cancel() -> None:
        timer.cancel()
        timer.join()

    item.cancel_timeout = cancel
    timer.start()
    return True


@pytest.hookimpl(optionalhook=True)
def pytest_handlecrashitem(crashitem: str, report: Any) -> None:
    node = report.node
    reporter = node.config.pluginmanager.get_plugin("terminalreporter")
    line = f"[{node.gateway.id}] crashed while running {crashitem}"
    if reporter is not None:
        reporter.write_line(line)
    else:
        os.write(2, f"\n{line}\n".encode("utf-8", "replace"))


def pytest_unconfigure(config: Any) -> None:
    watchdog = getattr(config, _WATCHDOG_ATTRIBUTE, None)
    if watchdog is not None:
        setattr(config, _WATCHDOG_ATTRIBUTE, None)
        watchdog.stop()
