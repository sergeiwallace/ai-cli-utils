"""Keep one runaway pytest process from exhausting its host's memory."""

from __future__ import annotations

import ctypes
import gc
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_DEFAULT_MEMORY_LIMIT_MB = 2048
_MINIMUM_MEMORY_LIMIT_MB = 64
_MEMORY_LIMIT_ENV = "PYTEST_WORKER_MEMORY_LIMIT_MB"
_SOFT_MEMORY_LIMIT_ENV = "PYTEST_WORKER_SOFT_MEMORY_LIMIT_MB"
_SOFT_LIMIT_NUMERATOR = 3
_SOFT_LIMIT_DENOMINATOR = 4
_NOTICE_FILE_ENV = "PYTEST_MEMORY_GUARD_NOTICE_FILE"
_MALLOC_LARGE_CACHE_ENV = "MallocLargeCache"
_UNCONSTRAINED_MEMORY_MARKER = "unconstrained_memory"
_CONTROLLER_LIMIT_ATTRIBUTE = "_pytest_memory_guard_controller_limit"
_CONTROLLER_SOFT_LIMIT_ATTRIBUTE = "_pytest_memory_guard_controller_soft_limit"
_SOFT_CEILING_ATTRIBUTE = "_pytest_memory_guard_soft_ceiling"
_NOTICE_DIRECTORY_ATTRIBUTE = "_pytest_memory_guard_notice_directory"
_PREVIOUS_NOTICE_FILE_ATTRIBUTE = "_pytest_memory_guard_previous_notice_file"
_PREVIOUS_MALLOC_CACHE_ATTRIBUTE = "_pytest_memory_guard_previous_malloc_cache"
_WATCHDOG_ATTRIBUTE = "_pytest_memory_guard_watchdog"
_WATCHDOG_LIMIT_ATTRIBUTE = "_pytest_memory_guard_watchdog_limit"
_WATCHDOG_READY = b"r"
_WATCHDOG_READY_TIMEOUT_S = 30.0
_RSS_SETTLE_TIMEOUT_S = 10.0
_Probe = tuple[Callable[[], int | None], Callable[[], None]]


def _memory_limit_bytes() -> int:
    raw_limit = os.environ.get(_MEMORY_LIMIT_ENV, str(_DEFAULT_MEMORY_LIMIT_MB))
    try:
        limit_mb = int(raw_limit)
    except ValueError as exc:
        raise pytest.UsageError(
            f"{_MEMORY_LIMIT_ENV} must be an integer number of MiB",
        ) from exc
    if limit_mb < _MINIMUM_MEMORY_LIMIT_MB:
        raise pytest.UsageError(
            f"{_MEMORY_LIMIT_ENV} must be at least {_MINIMUM_MEMORY_LIMIT_MB} MiB",
        )
    return limit_mb * 1024 * 1024


def _soft_limit_bytes(hard_limit_bytes: int) -> int:
    """The RSS line where a process reclaims memory; by default 3/4 of the hard ceiling."""
    raw_limit = os.environ.get(_SOFT_MEMORY_LIMIT_ENV)
    if raw_limit is None:
        return hard_limit_bytes * _SOFT_LIMIT_NUMERATOR // _SOFT_LIMIT_DENOMINATOR
    try:
        limit_mb = int(raw_limit)
    except ValueError as exc:
        raise pytest.UsageError(
            f"{_SOFT_MEMORY_LIMIT_ENV} must be an integer number of MiB",
        ) from exc
    hard_limit_mb = hard_limit_bytes // 1024 // 1024
    if limit_mb < _MINIMUM_MEMORY_LIMIT_MB or limit_mb >= hard_limit_mb:
        minimum = f"at least {_MINIMUM_MEMORY_LIMIT_MB} MiB"
        bound = f"must be {minimum} and below the {hard_limit_mb} MiB hard limit"
        raise pytest.UsageError(f"{_SOFT_MEMORY_LIMIT_ENV} {bound}")
    return limit_mb * 1024 * 1024


def _is_test_process(config: Any) -> bool:
    """Exclude only an xdist controller; guard serial pytest and every worker."""
    if hasattr(config, "workerinput"):
        return True
    return not getattr(config.option, "numprocesses", None)


def _configure_controller(config: Any, limit_bytes: int) -> None:
    notice_directory = Path(tempfile.mkdtemp(prefix="pytest-memory-guard-"))
    previous_notice_file = (
        _NOTICE_FILE_ENV in os.environ,
        os.environ.get(_NOTICE_FILE_ENV),
    )
    previous_malloc_cache = (
        _MALLOC_LARGE_CACHE_ENV in os.environ,
        os.environ.get(_MALLOC_LARGE_CACHE_ENV),
    )
    setattr(config, _CONTROLLER_LIMIT_ATTRIBUTE, limit_bytes)
    setattr(config, _NOTICE_DIRECTORY_ATTRIBUTE, notice_directory)
    setattr(config, _PREVIOUS_NOTICE_FILE_ATTRIBUTE, previous_notice_file)
    setattr(config, _PREVIOUS_MALLOC_CACHE_ATTRIBUTE, previous_malloc_cache)
    add_cleanup = getattr(config, "add_cleanup", None)
    if callable(add_cleanup):
        add_cleanup(lambda: _cleanup_controller_notice_file(config))
    try:
        notice_file = notice_directory / "notices"
        notice_file.touch(mode=0o600)
        os.environ[_NOTICE_FILE_ENV] = str(notice_file)
        if sys.platform == "darwin" and _MALLOC_LARGE_CACHE_ENV not in os.environ:
            os.environ[_MALLOC_LARGE_CACHE_ENV] = "0"
    except BaseException:
        _cleanup_controller_notice_file(config)
        raise


def _cleanup_controller_notice_file(config: Any) -> None:
    notice_directory = getattr(config, _NOTICE_DIRECTORY_ATTRIBUTE, None)
    if notice_directory is None:
        return

    notice_file = notice_directory / "notices"
    if notice_file.exists():
        notice_file.unlink()
    notice_directory.rmdir()
    setattr(config, _NOTICE_DIRECTORY_ATTRIBUTE, None)

    had_previous_value, previous_value = getattr(
        config,
        _PREVIOUS_NOTICE_FILE_ATTRIBUTE,
    )
    if had_previous_value:
        os.environ[_NOTICE_FILE_ENV] = previous_value
    else:
        os.environ.pop(_NOTICE_FILE_ENV, None)

    had_previous_cache, previous_cache = getattr(
        config,
        _PREVIOUS_MALLOC_CACHE_ATTRIBUTE,
        (False, None),
    )
    if had_previous_cache and previous_cache is not None:
        os.environ[_MALLOC_LARGE_CACHE_ENV] = previous_cache
    else:
        os.environ.pop(_MALLOC_LARGE_CACHE_ENV, None)


def _start_rss_watchdog(limit_bytes: int) -> subprocess.Popen[bytes]:
    """Start a separate process that kills this one past its RSS ceiling."""
    probe = "proc" if sys.platform.startswith("linux") else "psutil"
    watchdog = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--watch-parent",
            str(os.getpid()),
            str(limit_bytes),
            probe,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        close_fds=True,
    )
    _wait_for_first_sample(watchdog)
    return watchdog


def _wait_for_first_sample(watchdog: subprocess.Popen[bytes]) -> None:
    stdout = watchdog.stdout
    if stdout is None:
        return
    received: list[bytes] = []

    def read_marker() -> None:
        received.append(stdout.read(1))

    reader = threading.Thread(target=read_marker, daemon=True)
    reader.start()
    reader.join(_WATCHDOG_READY_TIMEOUT_S)
    if received and received[0] == _WATCHDOG_READY:
        stdout.close()
        return
    if received:
        reason = f"exited before its first sample (exit code {watchdog.poll()})"
    else:
        reason = f"took no sample within {_WATCHDOG_READY_TIMEOUT_S:g} s"
    os.write(
        2,
        f"pytest memory guard: the RSS watchdog {reason}; not guarded until it does\n".encode(),
    )


def pytest_configure(config: Any) -> None:
    config.addinivalue_line(
        "markers",
        f"{_UNCONSTRAINED_MEMORY_MARKER}: run this test without the memory guard",
    )
    limit_bytes = _memory_limit_bytes()
    soft_limit_bytes = _soft_limit_bytes(limit_bytes)
    if not hasattr(config, "workerinput"):
        _configure_controller(config, limit_bytes)
        setattr(config, _CONTROLLER_SOFT_LIMIT_ATTRIBUTE, soft_limit_bytes)
    if not _is_test_process(config):
        return

    if _MEMORY_LIMIT_ENV in os.environ:
        limit_mb = limit_bytes // 1024 // 1024
        os.write(
            2,
            f"pytest memory guard: limiting this process to {limit_mb} MiB\n".encode(),
        )

    setattr(config, _WATCHDOG_LIMIT_ATTRIBUTE, limit_bytes)
    setattr(config, _WATCHDOG_ATTRIBUTE, _start_rss_watchdog(limit_bytes))
    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    setattr(config, _SOFT_CEILING_ATTRIBUTE, _SoftCeiling(soft_limit_bytes, worker))


def pytest_sessionstart(session: pytest.Session) -> None:
    limit_bytes = getattr(session.config, _CONTROLLER_LIMIT_ATTRIBUTE, None)
    if limit_bytes is None:
        return
    terminal_reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if terminal_reporter is not None:
        limit_mb = limit_bytes // 1024 // 1024
        soft_bytes = getattr(session.config, _CONTROLLER_SOFT_LIMIT_ATTRIBUTE)
        soft_mb = soft_bytes // 1024 // 1024
        limiting = f"limiting each test process to {limit_mb} MiB"
        terminal_reporter.write_line(
            f"pytest memory guard: {limiting} (reclaiming memory above {soft_mb} MiB)",
        )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item):
    """Lift this process's memory limit only while a marked test executes."""
    if item.get_closest_marker(_UNCONSTRAINED_MEMORY_MARKER) is None:
        yield
        return

    watchdog_limit = getattr(item.config, _WATCHDOG_LIMIT_ATTRIBUTE, None)
    if watchdog_limit is None:
        yield
        return

    _stop_rss_watchdog(item.config)
    try:
        yield
    finally:
        _wait_for_rss_below(watchdog_limit)
        setattr(
            item.config,
            _WATCHDOG_ATTRIBUTE,
            _start_rss_watchdog(watchdog_limit),
        )


@dataclass
class _SoftCeiling:
    limit_bytes: int
    worker: str
    tests_run: int = 0
    armed: bool = True


def _malloc_trim() -> Callable[[int], int] | None:
    """glibc's malloc_trim, or None where libc does not export it."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None)
    except OSError:
        return None
    return getattr(libc, "malloc_trim", None)


def _reclaim_memory() -> str:
    """Give back what this process can without ending it; say which reclaim ran."""
    gc.collect()
    trim = _malloc_trim()
    if trim is None:
        return "gc.collect"
    trim(0)
    return "gc.collect and malloc_trim"


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    ceiling = getattr(item.config, _SOFT_CEILING_ATTRIBUTE, None)
    if ceiling is None:
        return
    ceiling.tests_run += 1
    before_bytes = _own_resident_bytes()
    if before_bytes is None:
        return
    if before_bytes < ceiling.limit_bytes:
        ceiling.armed = True
        return
    if not ceiling.armed:
        return
    ceiling.armed = False
    method = _reclaim_memory()
    after_bytes = _own_resident_bytes()
    after = "an unreadable size"
    if after_bytes is not None:
        after = f"{after_bytes // 1024 // 1024} MiB"
    limit_mb = ceiling.limit_bytes // 1024 // 1024
    notice = (
        f"pytest memory guard: {ceiling.worker} crossed its {limit_mb} MiB soft RSS line"
        f" after [{item.nodeid}] ({before_bytes // 1024 // 1024} MiB,"
        f" {ceiling.tests_run} tests run); {method} left it at {after}\n"
    )
    if not _append_notice(notice.encode()):
        os.write(2, notice.encode())


def _own_resident_bytes() -> int | None:
    if sys.platform.startswith("linux"):
        try:
            with Path("/proc/self/statm").open("rb") as statm:
                return int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except OSError:
            return None
    try:
        import psutil
    except ImportError:
        return None
    return psutil.Process().memory_info().rss


def _wait_for_rss_below(limit_bytes: int) -> None:
    deadline = time.monotonic() + _RSS_SETTLE_TIMEOUT_S
    while time.monotonic() < deadline:
        resident_bytes = _own_resident_bytes()
        if resident_bytes is None or resident_bytes < limit_bytes:
            return
        time.sleep(0.05)


def _stop_rss_watchdog(config: Any) -> None:
    watchdog = getattr(config, _WATCHDOG_ATTRIBUTE, None)
    setattr(config, _WATCHDOG_ATTRIBUTE, None)
    if watchdog is None or watchdog.poll() is not None:
        return
    watchdog.terminate()
    try:
        watchdog.wait(timeout=2)
    except subprocess.TimeoutExpired:
        watchdog.kill()
        watchdog.wait(timeout=2)


def pytest_unconfigure(config: Any) -> None:
    _stop_rss_watchdog(config)
    _cleanup_controller_notice_file(config)


def pytest_terminal_summary(terminalreporter: Any) -> None:
    notice_directory = getattr(
        terminalreporter.config,
        _NOTICE_DIRECTORY_ATTRIBUTE,
        None,
    )
    if notice_directory is None:
        return

    notice_file = notice_directory / "notices"
    for notice in notice_file.read_text(encoding="utf-8").splitlines():
        terminalreporter.write_line(notice)
    _cleanup_controller_notice_file(terminalreporter.config)


def _write_termination_notice(notice: bytes) -> None:
    os.write(2, notice)
    _append_notice(notice)


def _append_notice(notice: bytes) -> bool:
    notice_file = os.environ.get(_NOTICE_FILE_ENV)
    if notice_file is None:
        return False

    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(notice_file, flags, 0o600)
        try:
            os.write(descriptor, notice)
        finally:
            os.close(descriptor)
    except OSError:
        return False
    return True


def _proc_resident_bytes(parent_pid: int) -> int | None:
    if os.getppid() != parent_pid:
        return None
    try:
        with Path(f"/proc/{parent_pid}/statm").open("rb") as statm:
            resident_pages = int(statm.read().split()[1])
    except OSError as exc:
        if os.getppid() == parent_pid:
            reason = f"cannot read {exc.filename}: {exc.strerror}"
            os.write(2, f"pytest memory guard: {reason}; not guarding\n".encode())
        return None
    return resident_pages * os.sysconf("SC_PAGE_SIZE")


def _proc_probe(parent_pid: int) -> _Probe:
    try:
        parent_fd = os.pidfd_open(parent_pid)
    except OSError:
        parent_fd = None

    def resident_bytes() -> int | None:
        return _proc_resident_bytes(parent_pid)

    def kill_parent() -> None:
        if parent_fd is None:
            os.kill(parent_pid, signal.SIGKILL)
        else:
            signal.pidfd_send_signal(parent_fd, signal.SIGKILL)

    return resident_bytes, kill_parent


def _psutil_probe(parent_pid: int) -> _Probe:
    import psutil

    parent = psutil.Process(parent_pid)

    def resident_bytes() -> int | None:
        try:
            return parent.memory_info().rss
        except psutil.Error:
            return None

    return resident_bytes, parent.kill


def _report_first_sample() -> None:
    try:
        os.write(1, _WATCHDOG_READY)
        os.close(1)
    except OSError:
        return


_VICTIM_TITLE_LIMIT = 400


def _victim_title(parent_pid: int) -> str:
    """Name what the process was running: an xdist worker's title carries its test."""
    try:
        raw = Path(f"/proc/{parent_pid}/cmdline").read_bytes()
        title = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        try:
            import psutil
        except ImportError:
            return ""
        try:
            title = " ".join(psutil.Process(parent_pid).cmdline())
        except psutil.Error:
            return ""
    return title[:_VICTIM_TITLE_LIMIT]


def _watch_parent(
    parent_pid: int,
    limit_bytes: int,
    probe: str,
    on_first_sample: Callable[[], None] | None = None,
) -> int:
    make_probe = _proc_probe if probe == "proc" else _psutil_probe
    resident_bytes, kill_parent = make_probe(parent_pid)
    while True:
        rss_bytes = resident_bytes()
        if rss_bytes is None:
            return 0
        if rss_bytes >= limit_bytes:
            limit_mb = limit_bytes // 1024 // 1024
            rss_mb = rss_bytes // 1024 // 1024
            ceiling = f"process exceeded its {limit_mb} MiB RSS ceiling"
            victim = _victim_title(parent_pid)
            running = f" while running [{victim}]" if victim else ""
            notice = f"pytest memory guard: {ceiling} ({rss_mb} MiB){running}; terminating it\n"
            _write_termination_notice(notice.encode())
            kill_parent()
            return 0
        if on_first_sample is not None:
            on_first_sample()
            on_first_sample = None
        time.sleep(0.05)


def _main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[0] != "--watch-parent":
        return 2
    return _watch_parent(int(argv[1]), int(argv[2]), argv[3], _report_first_sample)


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
