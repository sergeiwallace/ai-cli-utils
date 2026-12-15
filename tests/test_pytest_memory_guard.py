from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

_FORCE_WATCHDOG_PLUGIN = "force_pytest_memory_guard_watchdog"
_RUNAWAY_COMPLETED = "the runaway xdist worker completed past its memory ceiling"
_BASELINE_PREFIX = "pytest memory guard baseline:"
_MIB = 1024 * 1024
_MALLOC_LARGE_CACHE_ENV = "MallocLargeCache"
_BASELINE_MARGIN_MB = 64
_SOFT_LINE_ABOVE_BASELINE_MB = 32
_HELD_MB = 96
_ALLOCATION_MB = _BASELINE_MARGIN_MB * 2
_ALLOCATION_CHUNKS = _ALLOCATION_MB // 8
_DEFAULT_LIMIT_MB = 2048
_RESERVATION_MARGIN_MB = 1024
_CHILD_RESERVATION_BYTES = (_DEFAULT_LIMIT_MB + _RESERVATION_MARGIN_MB) * _MIB
_CHILD_PYTEST_HANG_SECONDS = 900
_RUNAWAY_HOLD_SECONDS = 60
_HAS_PSUTIL = importlib.util.find_spec("psutil") is not None
_HAS_RANDOMLY = importlib.util.find_spec("pytest_randomly") is not None
_KEEP_TEST_ORDER = ["--randomly-dont-reorganize"] if _HAS_RANDOMLY else []
_NO_PSUTIL = "psutil is not installed, so the portable watchdog cannot run here"
_HAS_MALLOC_TRIM = sys.platform.startswith("linux") and hasattr(
    ctypes.CDLL(None),
    "malloc_trim",
)
_requires_xdist = pytest.mark.skipif(
    importlib.util.find_spec("xdist") is None,
    reason="pytest-xdist is not installed, so there are no xdist workers to guard",
)


@pytest.fixture(
    params=("native", "watchdog") if sys.platform.startswith("linux") else ("native",),
)
def memory_guard_mode(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    """Exercise Linux's procfs watchdog plus the psutil watchdog on Linux."""
    if request.param == "watchdog" and not _HAS_PSUTIL:
        pytest.skip(_NO_PSUTIL)
    if sys.platform.startswith("linux"):
        monkeypatch.setenv("MALLOC_MMAP_MAX_", "0")
        monkeypatch.setenv("MALLOC_TRIM_THRESHOLD_", "-1")
    return str(request.param)


def _nested_pytest_env(tmp_path: Path) -> dict[str, str]:
    """The caller's environment, with a scratch root, temp dir and pytest temp root of the nested run's own.

    A nested pytest controller that inherits the host's scratch root first sweeps every
    abandoned fleet-testkit run root on the host (walk, process scan, delete), so its
    start-up time depends on what other suites left behind, not on the guard. Unbuffered
    output lets a timeout's captured pipes show how far the run got. The bound on each
    nested run only catches a hang, and no assertion depends on how long a run takes: alone
    it takes 4 to 5 s, a 30 s bound killed one mid-run on a loaded shared host, and a bound
    scaled by a load sample taken before the run starts cannot cover a stall that begins
    after it (one child ran 270 s at a sampled scale of 2.25). A fixed cap well past any
    stall still fails a hung child in bounded time. The nested run loads none of the suite's
    conftest, so its pytest base dirs go under its own temp dir rather than the caller's shared
    ``PYTEST_DEBUG_TEMPROOT``, where two runs ending together race on its ``pytest-current`` link.
    """
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    scratch_root = tmp_path / "nested-scratch"
    temp_dir = tmp_path / "nested-tmp"
    scratch_root.mkdir(exist_ok=True)
    temp_dir.mkdir(exist_ok=True)
    env["FLEET_TESTKIT_SCRATCH_ROOT"] = str(scratch_root)
    env["TMPDIR"] = str(temp_dir)
    env["PYTEST_DEBUG_TEMPROOT"] = str(temp_dir)
    return env


def _memory_guard_invocation(
    tmp_path: Path,
    memory_guard_mode: str,
) -> tuple[dict[str, str], list[str], int]:
    env = _nested_pytest_env(tmp_path)
    guard_args = _memory_guard_args(tmp_path, memory_guard_mode, env)
    baseline_bytes = _measure_worker_memory_baseline(tmp_path, env, guard_args)
    limit_mb = (baseline_bytes + _BASELINE_MARGIN_MB * _MIB + _MIB - 1) // _MIB
    env["PYTEST_WORKER_MEMORY_LIMIT_MB"] = str(limit_mb)
    return env, guard_args, limit_mb


def _memory_guard_args(
    tmp_path: Path,
    memory_guard_mode: str,
    env: dict[str, str],
) -> list[str]:
    if memory_guard_mode != "watchdog":
        return []

    force_watchdog_plugin = tmp_path / f"{_FORCE_WATCHDOG_PLUGIN}.py"
    force_watchdog_plugin.write_text(
        """
import sys
from types import SimpleNamespace


def pytest_load_initial_conftests():
    import pytest_memory_guard

    pytest_memory_guard.sys = SimpleNamespace(
        argv=sys.argv,
        executable=sys.executable,
        platform="darwin",
    )
""",
        encoding="utf-8",
    )
    existing_pythonpath = env.get("PYTHONPATH")
    pythonpath_parts = [str(tmp_path)]
    if existing_pythonpath:
        pythonpath_parts.append(existing_pythonpath)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
    return ["-p", _FORCE_WATCHDOG_PLUGIN]


def _measure_worker_memory_baseline(
    tmp_path: Path,
    env: dict[str, str],
    guard_args: list[str],
) -> int:
    baseline_test = tmp_path / "test_synthetic_memory_baseline.py"
    baseline_test.write_text(
        f"""
import os
import sys


def test_report_memory_baseline():
    if sys.platform.startswith("linux"):
        statm = open("/proc/self/statm", encoding="utf-8").read().split()
        baseline_bytes = int(statm[1]) * os.sysconf("SC_PAGE_SIZE")
    else:
        import psutil

        baseline_bytes = psutil.Process().memory_info().rss
    print("{_BASELINE_PREFIX}", baseline_bytes, "bytes")
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    measurement_env = env.copy()
    measurement_env.pop("PYTEST_WORKER_MEMORY_LIMIT_MB", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(baseline_test),
        ],
        cwd=repository_root,
        env=measurement_env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    match = re.search(rf"{_BASELINE_PREFIX} (\d+) bytes", output)
    assert match is not None, output
    return int(match.group(1))


def _pytest_config_args(repository_root: Path) -> list[str]:
    """``-c <path>`` for whichever config this repo actually uses, or none.

    project-template's own layout uses ``pytest.ini``/``pytest.ini.jinja``; a
    downstream consumer repo (this file is copier-propagated) more commonly
    configures pytest via ``[tool.pytest.ini_options]`` in ``pyproject.toml``.
    Passing no ``-c`` at all lets pytest fall back to its own auto-discovery
    from ``cwd``, which is always correct but only used as the last resort so
    an explicit config file is still preferred when one exists.

    Every caller blocks the main plugin with ``-p no:fleet_testkit``, so the
    config's ``required_plugins`` is cleared too: fleet-testkit refuses a run
    that blocks its main plugin while still requiring the distribution, and
    ``-o required_plugins=`` is its deliberate-block spelling.
    """
    overrides = ["-o", "required_plugins="]
    for name in ("pytest.ini", "pytest.ini.jinja", "pyproject.toml"):
        candidate = repository_root / name
        if candidate.exists():
            return ["-c", str(candidate), *overrides]
    return overrides


def test_given_a_nested_pytest_run_when_it_makes_tmp_path_then_its_base_dir_is_under_the_callers_tmp_path(
    tmp_path: Path,
):
    child_test = tmp_path / "test_synthetic_child_tmp_path.py"
    child_test.write_text(
        """
def test_reports_tmp_path(tmp_path):
    print("CHILD_TMP_PATH=" + str(tmp_path))
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *_pytest_config_args(repository_root),
            "-o",
            "addopts=",
            "-rP",
            str(child_test),
        ],
        cwd=repository_root,
        env=_nested_pytest_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    match = re.search(r"CHILD_TMP_PATH=(\S+)", output)
    assert match is not None, output
    assert Path(match.group(1)).resolve().is_relative_to(tmp_path.resolve()), output


def test_plugin_import_does_not_require_portable_watchdog_dependency():
    """Linux can load the procfs guard even when psutil is not installed."""
    repository_root = Path(__file__).resolve().parents[1]
    script = """
import builtins

real_import = builtins.__import__


def import_without_psutil(name, *args, **kwargs):
    if name == "psutil":
        raise ModuleNotFoundError("blocked psutil for Linux guard import test")
    return real_import(name, *args, **kwargs)


builtins.__import__ = import_without_psutil
import pytest_memory_guard
"""

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repository_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@_requires_xdist
def test_given_runaway_xdist_worker_when_memory_limit_is_reached_then_worker_is_stopped(
    tmp_path: Path,
    memory_guard_mode: str,
):
    runaway_test = tmp_path / "test_synthetic_runaway.py"
    runaway_test.write_text(
        f"""
import time


def test_synthetic_runaway_allocation():
    chunks = [bytearray(8 * 1024 * 1024) for _ in range({_ALLOCATION_CHUNKS})]
    deadline = time.monotonic() + {_RUNAWAY_HOLD_SECONDS}
    while time.monotonic() < deadline:
        time.sleep(0.05)
    print(f"allocation completed: {{len(chunks)}} chunks")
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, _ = _memory_guard_invocation(tmp_path, memory_guard_mode)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            str(runaway_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0, _RUNAWAY_COMPLETED
    assert "allocation completed" not in output
    assert "pytest memory guard" in output


@_requires_xdist
def test_given_unconstrained_memory_marker_when_limit_is_reached_then_allocation_completes(
    tmp_path: Path,
    memory_guard_mode: str,
):
    unconstrained_test = tmp_path / "test_synthetic_unconstrained_memory.py"
    unconstrained_test.write_text(
        f"""
import mmap
import time

import pytest


@pytest.mark.unconstrained_memory
def test_synthetic_unconstrained_allocation():
    # Closing a mapping releases its RSS; freeing heap objects need not.
    with mmap.mmap(-1, {_ALLOCATION_MB} * 1024 * 1024) as allocation:
        for offset in range(0, len(allocation), mmap.PAGESIZE):
            allocation[offset] = 1
        chunk_count = len(allocation) // (8 * 1024 * 1024)
        print(f"allocation completed: {{chunk_count}} chunks")
        time.sleep(1)
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, _ = _memory_guard_invocation(tmp_path, memory_guard_mode)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(unconstrained_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert f"allocation completed: {_ALLOCATION_CHUNKS} chunks" in output
    assert "pytest memory guard" in output


@_requires_xdist
def test_given_unconstrained_memory_marker_when_next_test_runs_then_guard_is_restored(
    tmp_path: Path,
    memory_guard_mode: str,
):
    mixed_test = tmp_path / "test_synthetic_memory_scoping.py"
    mixed_test.write_text(
        f"""
import mmap
import time

import pytest


@pytest.mark.unconstrained_memory
def test_unconstrained_allocation():
    with mmap.mmap(-1, {_ALLOCATION_MB} * 1024 * 1024) as allocation:
        for offset in range(0, len(allocation), mmap.PAGESIZE):
            allocation[offset] = 1
        chunk_count = len(allocation) // (8 * 1024 * 1024)
        print(f"unconstrained allocation completed: {{chunk_count}} chunks")


def test_guarded_allocation():
    chunks = [bytearray(8 * 1024 * 1024) for _ in range({_ALLOCATION_CHUNKS})]
    deadline = time.monotonic() + {_RUNAWAY_HOLD_SECONDS}
    while time.monotonic() < deadline:
        time.sleep(0.05)
    print(f"guarded allocation completed: {{len(chunks)}} chunks")
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, _ = _memory_guard_invocation(tmp_path, memory_guard_mode)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *_KEEP_TEST_ORDER,
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(mixed_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert f"unconstrained allocation completed: {_ALLOCATION_CHUNKS} chunks" in output
    assert "guarded allocation completed" not in output
    assert "pytest memory guard" in output


@_requires_xdist
def test_given_slow_watchdog_start_when_guard_is_restored_then_next_test_is_still_guarded(
    tmp_path: Path,
    memory_guard_mode: str,
):
    mixed_test = tmp_path / "test_synthetic_slow_watchdog.py"
    mixed_test.write_text(
        f"""
import mmap
import time

import pytest


@pytest.mark.unconstrained_memory
def test_unconstrained_allocation():
    with mmap.mmap(-1, {_ALLOCATION_MB} * 1024 * 1024) as allocation:
        for offset in range(0, len(allocation), mmap.PAGESIZE):
            allocation[offset] = 1
        chunk_count = len(allocation) // (8 * 1024 * 1024)
        print(f"unconstrained allocation completed: {{chunk_count}} chunks")


def test_guarded_allocation():
    chunks = [bytearray(8 * 1024 * 1024) for _ in range({_ALLOCATION_CHUNKS})]
    deadline = time.monotonic() + {_RUNAWAY_HOLD_SECONDS}
    while time.monotonic() < deadline:
        time.sleep(0.05)
    print(f"guarded allocation completed: {{len(chunks)}} chunks")
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, _ = _memory_guard_invocation(tmp_path, memory_guard_mode)
    slow_start = tmp_path / "slow_watchdog_start"
    slow_start.mkdir()
    (slow_start / "sitecustomize.py").write_text(
        """
import sys
import time

if "--watch-parent" in sys.argv:
    time.sleep(1.5)
""",
        encoding="utf-8",
    )
    pythonpath_parts = [str(slow_start)]
    if env.get("PYTHONPATH"):
        pythonpath_parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *_KEEP_TEST_ORDER,
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(mixed_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert f"unconstrained allocation completed: {_ALLOCATION_CHUNKS} chunks" in output
    assert "guarded allocation completed" not in output
    assert "pytest memory guard" in output


def _address_space_readings() -> str:
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    readings = [f"RLIMIT_AS soft={soft} hard={hard}"]
    overcommit = Path("/proc/sys/vm/overcommit_memory")
    if overcommit.exists():
        readings.append(f"overcommit_memory={overcommit.read_text().strip()}")
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        lines = meminfo.read_text(encoding="utf-8").splitlines()
        limits = [line for line in lines if "CommitLimit" in line]
        readings.extend(" ".join(line.split()) for line in limits)
    return ", ".join(readings)


def _skip_when_the_host_refuses_the_reservation() -> None:
    """A plain child that cannot reserve the address space without the guard
    proves the host refuses it, so the guard is not what failed. Skip then, and
    name what the host reports."""
    reserve = f"import mmap; mmap.mmap(-1, {_CHILD_RESERVATION_BYTES}, prot=0)"
    control = subprocess.run(
        [sys.executable, "-c", reserve],
        capture_output=True,
        text=True,
        check=False,
    )
    if control.returncode != 0:
        reserved_mb = _CHILD_RESERVATION_BYTES // _MIB
        refusal = control.stderr.strip().splitlines()[-1:]
        readings = _address_space_readings()
        reason = f"host refuses {reserved_mb} MiB unguarded ({readings}): {refusal}"
        pytest.skip(reason)


@_requires_xdist
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows mmap commits what it maps, so it cannot only reserve address space",
)
def test_given_child_reserving_address_space_past_the_limit_when_guarded_then_child_completes(
    tmp_path: Path,
    memory_guard_mode: str,
):
    """Go's wazero allocator (gitleaks) and Chromium reserve gigabytes of address
    space at start-up while staying small in resident memory. A guarded test's
    child doing that must start, under the default limit."""
    _skip_when_the_host_refuses_the_reservation()
    reservation_test = tmp_path / "test_synthetic_child_reservation.py"
    reservation_test.write_text(
        f"""
import subprocess
import sys


def test_child_reserves_address_space():
    reserve = "import mmap; mmap.mmap(-1, {_CHILD_RESERVATION_BYTES}, prot=0)"
    result = subprocess.run(
        [sys.executable, "-c", reserve + "; print('reservation completed')"],
        capture_output=True,
        text=True,
        check=False,
    )
    print(result.stdout, result.stderr)
    assert result.returncode == 0
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env = _nested_pytest_env(tmp_path)
    env.pop("PYTEST_WORKER_MEMORY_LIMIT_MB", None)
    guard_args = _memory_guard_args(tmp_path, memory_guard_mode, env)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(reservation_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "reservation completed" in output
    assert "limiting each test process to 2048 MiB" in output


@_requires_xdist
def test_given_worker_stderr_is_not_forwarded_then_controller_reports_guard_notices(
    tmp_path: Path,
):
    if not _HAS_PSUTIL:
        pytest.skip(_NO_PSUTIL)
    runaway_test = tmp_path / "test_synthetic_runaway.py"
    runaway_test.write_text(
        f"""
import time


def test_synthetic_runaway_allocation():
    chunks = [bytearray(8 * 1024 * 1024) for _ in range({_ALLOCATION_CHUNKS})]
    deadline = time.monotonic() + {_RUNAWAY_HOLD_SECONDS}
    while time.monotonic() < deadline:
        time.sleep(0.05)
    print(f"allocation completed: {{len(chunks)}} chunks")
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, limit_mb = _memory_guard_invocation(tmp_path, "watchdog")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            str(runaway_test),
        ],
        cwd=repository_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    assert result.returncode != 0, _RUNAWAY_COMPLETED
    limit_notice = f"limiting each test process to {limit_mb} MiB"
    assert limit_notice in result.stdout
    kill_notice = f"process exceeded its {limit_mb} MiB RSS ceiling"
    assert kill_notice in result.stdout


def test_given_darwin_controller_when_configured_then_sets_and_restores_malloc_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace

    pytest_memory_guard = pytest.importorskip("pytest_memory_guard")

    monkeypatch.delenv("MallocLargeCache", raising=False)
    monkeypatch.setattr(
        pytest_memory_guard,
        "sys",
        SimpleNamespace(
            argv=sys.argv,
            executable=sys.executable,
            platform="darwin",
        ),
    )

    config = SimpleNamespace()
    pytest_memory_guard._configure_controller(config, 128 * _MIB)
    try:
        value = os.environ.get(_MALLOC_LARGE_CACHE_ENV)
        assert value == "0"
    finally:
        pytest_memory_guard._cleanup_controller_notice_file(config)
    restored = os.environ.get(_MALLOC_LARGE_CACHE_ENV)
    assert restored is None

    monkeypatch.setenv("MallocLargeCache", "1")
    override_config = SimpleNamespace()
    pytest_memory_guard._configure_controller(override_config, 128 * _MIB)
    try:
        override_value = os.environ.get(_MALLOC_LARGE_CACHE_ENV)
        assert override_value == "1"
    finally:
        pytest_memory_guard._cleanup_controller_notice_file(override_config)
    kept = os.environ.get(_MALLOC_LARGE_CACHE_ENV)
    assert kept == "1"


def test_given_linux_controller_when_configured_then_malloc_large_cache_is_untouched(
    monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace

    pytest_memory_guard = pytest.importorskip("pytest_memory_guard")

    monkeypatch.delenv("MallocLargeCache", raising=False)
    monkeypatch.setattr(
        pytest_memory_guard,
        "sys",
        SimpleNamespace(
            argv=sys.argv,
            executable=sys.executable,
            platform="linux",
        ),
    )

    config = SimpleNamespace()
    pytest_memory_guard._configure_controller(config, 128 * _MIB)
    try:
        linux_value = os.environ.get(_MALLOC_LARGE_CACHE_ENV)
        assert linux_value is None
    finally:
        pytest_memory_guard._cleanup_controller_notice_file(config)
    after_cleanup = os.environ.get(_MALLOC_LARGE_CACHE_ENV)
    assert after_cleanup is None


@_requires_xdist
def test_given_darwin_controller_when_spawning_worker_then_malloc_large_cache_is_zero(
    tmp_path: Path,
):
    if sys.platform.startswith("linux") and not _HAS_PSUTIL:
        pytest.skip(_NO_PSUTIL)
    if not sys.platform.startswith("linux") and sys.platform != "darwin":
        pytest.skip("darwin controller environment check")
    probe_test = tmp_path / "test_synthetic_malloc_cache_env.py"
    probe_test.write_text(
        """
import os


def test_report_malloc_large_cache():
    print("MALLOC_LARGE_CACHE=" + repr(os.environ.get("MallocLargeCache")))
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    mode = "watchdog" if sys.platform.startswith("linux") else "native"

    default_env = _nested_pytest_env(tmp_path)
    default_env.pop("MallocLargeCache", None)
    default_env.pop("PYTEST_WORKER_MEMORY_LIMIT_MB", None)
    guard_args = _memory_guard_args(tmp_path, mode, default_env)
    default_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(probe_test),
        ],
        cwd=repository_root,
        env=default_env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )
    default_output = default_result.stdout + default_result.stderr
    assert default_result.returncode == 0, default_output
    assert "MALLOC_LARGE_CACHE='0'" in default_output

    override_env = default_env.copy()
    override_env["MallocLargeCache"] = "1"
    override_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(probe_test),
        ],
        cwd=repository_root,
        env=override_env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )
    override_output = override_result.stdout + override_result.stderr
    assert override_result.returncode == 0, override_output
    assert "MALLOC_LARGE_CACHE='1'" in override_output


@_requires_xdist
@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="reproduces macOS libmalloc large-allocation cache retention",
)
def test_given_darwin_unconstrained_bytearray_when_next_test_runs_then_worker_survives(
    tmp_path: Path,
):
    bytearray_test = tmp_path / "test_synthetic_darwin_bytearray_release.py"
    bytearray_test.write_text(
        f"""
import pytest


@pytest.mark.unconstrained_memory
def test_unconstrained_bytearray_allocation():
    chunks = [bytearray(8 * 1024 * 1024) for _ in range({_ALLOCATION_CHUNKS})]
    count = len(chunks)
    chunks.clear()
    print(f"bytearray allocation completed: {{count}} chunks")


def test_following_guarded_test():
    print("following guarded test passed")
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, _ = _memory_guard_invocation(tmp_path, "native")
    env.pop("MallocLargeCache", None)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *_KEEP_TEST_ORDER,
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            "-rP",
            str(bytearray_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert f"bytearray allocation completed: {_ALLOCATION_CHUNKS} chunks" in output
    assert "following guarded test passed" in output


@_requires_xdist
def test_given_a_worker_is_killed_at_the_ceiling_then_the_notice_names_the_test_it_was_running(
    tmp_path: Path,
):
    if not _HAS_PSUTIL:
        pytest.skip(_NO_PSUTIL)
    pytest.importorskip("setproctitle")
    runaway_test = tmp_path / "test_synthetic_named_runaway.py"
    runaway_test.write_text(
        f"""
import time


def test_the_ballooning_test():
    chunks = [bytearray(8 * 1024 * 1024) for _ in range({_ALLOCATION_CHUNKS})]
    deadline = time.monotonic() + {_RUNAWAY_HOLD_SECONDS}
    while time.monotonic() < deadline:
        time.sleep(0.05)
    print(f"allocation completed: {{len(chunks)}} chunks")
""",
        encoding="utf-8",
    )
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, limit_mb = _memory_guard_invocation(tmp_path, "watchdog")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            "--max-worker-restart=0",
            str(runaway_test),
        ],
        cwd=repository_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    assert result.returncode != 0, _RUNAWAY_COMPLETED
    kill_notice = f"process exceeded its {limit_mb} MiB RSS ceiling"
    notices = [line for line in result.stdout.splitlines() if kill_notice in line]
    notice = notices[0]
    assert "while running [" in notice
    assert "::test_the_ballooning_test" in notice


def _run_soft_ceiling_pytest(
    tmp_path: Path,
    memory_guard_mode: str,
    test_source: str,
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    soft_test = tmp_path / "test_synthetic_soft_ceiling.py"
    soft_test.write_text(test_source, encoding="utf-8")
    repository_root = Path(__file__).resolve().parents[1]
    env, guard_args, limit_mb = _memory_guard_invocation(tmp_path, memory_guard_mode)
    baseline_mb = limit_mb - _BASELINE_MARGIN_MB
    env["PYTEST_WORKER_MEMORY_LIMIT_MB"] = str(baseline_mb + 1024)
    env["PYTEST_WORKER_SOFT_MEMORY_LIMIT_MB"] = str(
        baseline_mb + _SOFT_LINE_ABOVE_BASELINE_MB,
    )
    env.update(environment or {})
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            *_KEEP_TEST_ORDER,
            "-n",
            "1",
            "--max-worker-restart=0",
            "-q",
            str(soft_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )


@_requires_xdist
def test_given_a_worker_holds_memory_past_the_soft_line_then_it_is_reported_once_and_nothing_fails(
    tmp_path: Path,
    memory_guard_mode: str,
):
    result = _run_soft_ceiling_pytest(
        tmp_path,
        memory_guard_mode,
        f"""
held = []


def test_holds_memory():
    held.append(b"x" * ({_HELD_MB} * 1024 * 1024))


def test_runs_afterwards():
    assert held


def test_runs_last():
    assert held
""",
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "3 passed" in output
    notices = [line for line in output.splitlines() if "soft RSS line" in line]
    assert len(notices) == 1, output
    assert "after [" in notices[0]
    assert "::test_holds_memory]" in notices[0]
    assert "gc.collect" in notices[0]


@_requires_xdist
def test_given_a_worker_with_unreachable_garbage_past_the_soft_line_then_reclaim_returns_it(
    tmp_path: Path,
    memory_guard_mode: str,
):
    if memory_guard_mode == "native" and not _HAS_MALLOC_TRIM:
        pytest.skip("malloc_trim is exported by glibc only")
    result = _run_soft_ceiling_pytest(
        tmp_path,
        memory_guard_mode,
        f"""
import gc


def test_leaves_a_garbage_cycle():
    gc.disable()
    cycle = []
    cycle.append(cycle)
    cycle.append(b"x" * ({_HELD_MB} * 1024 * 1024))
""",
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    if memory_guard_mode == "watchdog":
        assert "tests run); gc.collect left it at" in output, output
        return
    match = re.search(
        r"\((\d+) MiB, \d+ tests run\); gc.collect and malloc_trim left it at (\d+) MiB",
        output,
    )
    assert match is not None, output
    before_mb, after_mb = int(match.group(1)), int(match.group(2))
    assert before_mb - after_mb >= _HELD_MB // 2, output


@_requires_xdist
def test_given_a_soft_line_not_below_the_hard_ceiling_then_the_guard_refuses_to_start(
    tmp_path: Path,
    memory_guard_mode: str,
):
    result = _run_soft_ceiling_pytest(
        tmp_path,
        memory_guard_mode,
        "def test_never_runs():\n    pass\n",
        {
            "PYTEST_WORKER_MEMORY_LIMIT_MB": "512",
            "PYTEST_WORKER_SOFT_MEMORY_LIMIT_MB": "512",
        },
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "PYTEST_WORKER_SOFT_MEMORY_LIMIT_MB must be" in output
    assert "below the 512 MiB hard limit" in output
    assert "passed" not in output


@_requires_xdist
def test_given_no_limits_are_configured_then_the_soft_line_is_three_quarters_of_the_ceiling(
    tmp_path: Path,
    memory_guard_mode: str,
):
    default_test = tmp_path / "test_synthetic_default_limits.py"
    default_test.write_text("def test_passes():\n    pass\n", encoding="utf-8")
    repository_root = Path(__file__).resolve().parents[1]
    env = _nested_pytest_env(tmp_path)
    guard_args = _memory_guard_args(tmp_path, memory_guard_mode, env)
    env.pop("PYTEST_WORKER_MEMORY_LIMIT_MB", None)
    env.pop("PYTEST_WORKER_SOFT_MEMORY_LIMIT_MB", None)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:fleet_testkit",
            *guard_args,
            "-p",
            "pytest_memory_guard",
            *_pytest_config_args(repository_root),
            "-n",
            "1",
            str(default_test),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_PYTEST_HANG_SECONDS,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "limiting each test process to 2048 MiB" in output
    assert "reclaiming memory above 1536 MiB" in output


@pytest.mark.parametrize(
    "libc",
    ["has_no_malloc_trim", "cannot_be_opened", "is_not_a_linux_platform"],
)
def test_given_a_libc_without_malloc_trim_when_memory_is_reclaimed_then_only_gc_runs(
    libc: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """A platform contract the glibc test host cannot reach through a nested run:
    reclaiming must never crash and must say which reclaim ran."""
    pytest_memory_guard = pytest.importorskip("pytest_memory_guard")

    def cannot_open(name):
        raise OSError(name)

    if libc == "has_no_malloc_trim":
        monkeypatch.setattr(pytest_memory_guard.ctypes, "CDLL", lambda _name: object())
    elif libc == "cannot_be_opened":
        monkeypatch.setattr(pytest_memory_guard.ctypes, "CDLL", cannot_open)
    else:
        monkeypatch.setattr(sys, "platform", "darwin")

    assert pytest_memory_guard._reclaim_memory() == "gc.collect"


def _seed_abandoned_run_roots(scratch_root: Path) -> list[Path]:
    """Lay out more abandoned fleet-testkit run roots than one sweep retains."""
    temproot = pytest.importorskip("fleet_testkit.temproot")
    record = temproot._owner_record("example-repo")
    record["start_token"] = "0"
    family = scratch_root / temproot.MANAGED_FAMILY
    roots = []
    for age in range(temproot.DEFAULT_RETAINED_DEAD_ROOTS + 1):
        root = family / f"run-abandoned{age}"
        (root / "pytest").mkdir(parents=True)
        (root / "owner.json").write_text(json.dumps(record), encoding="utf-8")
        stamp = time.time() - (age + 1) * 3600
        os.utime(root, (stamp, stamp))
        roots.append(root)
    return roots


@_requires_xdist
def test_given_abandoned_run_roots_when_guard_runs_nested_pytest_then_they_are_not_swept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Every nested pytest controller sweeps the host's abandoned run roots before
    it starts, and that work grows with whatever other suites left behind. A guard
    test that inherits the host's scratch root pays for it inside its own timeout."""
    host_scratch = tmp_path / "host-scratch"
    monkeypatch.setenv("FLEET_TESTKIT_SCRATCH_ROOT", str(host_scratch))
    abandoned = _seed_abandoned_run_roots(host_scratch)

    _memory_guard_invocation(tmp_path, "native")

    assert [root for root in abandoned if not root.exists()] == []


def test_given_notice_creation_failure_when_configuring_controller_then_notice_dir_is_cleaned_up(
    tmp_path: Path,
):
    project = tmp_path / "project"
    project.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (project / "test_probe.py").write_text("def test_probe(): pass\n", encoding="utf-8")
    (tmp_path / "fail_notice_setup.py").write_text(
        "from pathlib import Path\n"
        "def pytest_load_initial_conftests():\n"
        "    original = Path.touch\n"
        "    def touch(path, *args, **kwargs):\n"
        "        if path.name == 'notices':\n"
        "            raise OSError('injected notice failure')\n"
        "        return original(path, *args, **kwargs)\n"
        "    Path.touch = touch\n",
        encoding="utf-8",
    )
    guard_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(guard_root)])
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(scratch)
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "pytest_memory_guard",
        "-p",
        "fail_notice_setup",
    ]
    result = subprocess.run(
        command,
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode != 0
    assert "injected notice failure" in result.stdout + result.stderr
    assert list(scratch.iterdir()) == []
