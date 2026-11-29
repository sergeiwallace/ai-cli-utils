"""Regression coverage for session-finish process-tree leak sweeps and private tmux socket ownership."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import MagicMock

import psutil
import pytest
from process_ownership import reap, spawn_owned

from tests import conftest as suite_conftest

TESTS_DIR = Path(__file__).resolve().parent

_PARENT_WITH_CHILD = (
    "import subprocess, sys, time\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(kid.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def _pid_is_gone(pid: int, timeout: float = 10.0) -> bool:
    """Return True once *pid* is no longer running (or is already a zombie)."""
    deadline = monotonic() + timeout
    while True:
        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if monotonic() >= deadline:
            return False
        sleep(0.05)


def _unguarded_private_tmux_files(directory: Path = TESTS_DIR) -> list[str]:
    """Return test files that spawn a real private ``tmux -S`` server without ``watch_tmux_directory``."""
    offenders: list[str] = []
    for path in sorted(directory.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        source = path.read_text(encoding="utf-8")
        if "real_tmux" not in source or "new-session" not in source:
            continue
        if '"-S"' not in source and "'-S'" not in source:
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError:
            continue
        uses_watcher = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name == "watch_tmux_directory":
                    uses_watcher = True
                    break
            elif isinstance(node, ast.ImportFrom) and any(
                alias.name in {"tmux_socket", "real_tmux_socket", "tmux_server", "stand_in_server"}
                for alias in node.names
            ):
                uses_watcher = True
                break
        if not uses_watcher:
            offenders.append(path.name)
    return offenders


def test_given_real_tmux_private_socket_tests_when_scanned_then_every_file_uses_watch_tmux_directory() -> None:
    """Every test file launching a real private ``tmux -S`` server must own its socket via watch_tmux_directory."""
    assert _unguarded_private_tmux_files() == []


def test_given_unguarded_private_tmux_test_when_scanned_then_guard_reports_it(tmp_path: Path) -> None:
    """Anti-vacuity control: a planted unguarded private tmux test must be caught."""
    planted = tmp_path / "test_planted_leak.py"
    planted.write_text(
        "import pytest, subprocess\n"
        "@pytest.mark.real_tmux\n"
        "def test_leaks():\n"
        "    subprocess.run(['tmux', '-S', '/tmp/leak.sock', 'new-session', '-d', '-s', 's'])\n",
        encoding="utf-8",
    )
    assert _unguarded_private_tmux_files(tmp_path) == ["test_planted_leak.py"]


def test_given_mixed_process_table_when_scanning_for_leaked_pytest_processes_then_matches_only_session_roots(
    tmp_path: Path,
) -> None:
    """The sweep matches shells, python children, and tmux servers under this session's roots only."""
    session_root = tmp_path / "ai-state-this-run"
    basetemp = tmp_path / "pytest-42"
    other_run = tmp_path / "pytest-99"
    user_dir = tmp_path / "user-work"
    for directory in (session_root, basetemp, other_run, user_dir):
        directory.mkdir(parents=True)

    fake_processes = [
        {
            "pid": 1001,
            "cmdline": ["bash", str(basetemp / "popen-gw0" / "c-session-1.sh")],
            "cwd": str(user_dir),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
        },
        {
            "pid": 1002,
            "cmdline": [sys.executable, "-c", "import time; time.sleep(60)"],
            "cwd": str(basetemp / "popen-gw0" / "work"),
            "status": psutil.STATUS_SLEEPING,
            "create_time": 1005.0,
        },
        {
            "pid": 1003,
            "cmdline": ["tmux", "-S", str(session_root / "tmux.sock"), "new-session", "-d"],
            "cwd": str(user_dir),
            "status": psutil.STATUS_SLEEPING,
            "create_time": 1005.0,
        },
        {
            "pid": 2001,
            "cmdline": ["bash", str(other_run / "c-session-1.sh")],
            "cwd": str(other_run),
            "status": psutil.STATUS_RUNNING,
        },
        {
            "pid": 2002,
            "cmdline": ["tmux", "-S", str(user_dir / "live.sock")],
            "cwd": str(user_dir),
            "status": psutil.STATUS_SLEEPING,
        },
        {
            "pid": 2003,
            "cmdline": [sys.executable, "-m", "pytest", f"--basetemp={basetemp}"],
            "cwd": str(user_dir),
            "status": psutil.STATUS_RUNNING,
        },
        {
            "pid": 2004,
            "cmdline": [sys.executable, "-c", "import execnet.gateway_base"],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
        },
        {
            "pid": 2005,
            "cmdline": ["circusd", "--daemon", str(session_root / "circus.ini")],
            "cwd": str(session_root),
            "status": psutil.STATUS_SLEEPING,
        },
        {
            "pid": 2006,
            "cmdline": ["bash", str(basetemp / "dead.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_ZOMBIE,
            "create_time": 1005.0,
        },
        {
            "pid": 2007,
            "cmdline": ["bash", str(basetemp / "preexisting.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_SLEEPING,
            "create_time": 900.0,
        },
        {
            "pid": os.getpid(),
            "cmdline": ["bash", str(basetemp / "self.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
        },
    ]

    found = suite_conftest.find_surviving_pytest_processes(
        (str(session_root), str(basetemp)),
        min_create_time=1000.0,
        processes=fake_processes,
    )

    assert [pid for pid, _cmdline, _cwd in found] == [1001, 1002, 1003]


def test_given_leaked_pytest_tree_process_when_sessionfinish_runs_then_reaps_tree_and_fails_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest_sessionfinish must reap a leaked parent+child tree referencing session roots and fail the run."""
    leak_dir = tmp_path / "leaked-work"
    leak_dir.mkdir()
    leaked = spawn_owned(
        [sys.executable, "-c", _PARENT_WITH_CHILD],
        cwd=str(leak_dir),
        stdout=subprocess.PIPE,
        text=True,
    )
    reporter = MagicMock()
    pluginmanager = MagicMock()
    pluginmanager.get_plugin.return_value = reporter
    session = SimpleNamespace(
        config=SimpleNamespace(
            pluginmanager=pluginmanager,
            _tmp_path_factory=SimpleNamespace(_basetemp=leak_dir),
        ),
        exitstatus=pytest.ExitCode.OK,
    )
    monkeypatch.setattr(suite_conftest, "tmux_skip_regression_message", lambda _skips, _ok: None)
    monkeypatch.setattr(suite_conftest, "tmux_runnable", lambda: (True, ""))
    monkeypatch.setattr(suite_conftest, "find_surviving_pytest_circusd", lambda _roots: [])

    child_pid = 0
    try:
        assert leaked.stdout is not None
        child_pid = int(leaked.stdout.readline().strip())
        leaked.stdout.close()
        assert psutil.pid_exists(child_pid)

        suite_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)
        leaked.wait(timeout=10)
        assert _pid_is_gone(leaked.pid)
        assert _pid_is_gone(child_pid)
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
        reporter.write_sep.assert_called_once()
        reporter.write_line.assert_called_once()
        assert str(leaked.pid) in reporter.write_line.call_args.args[0]
    finally:
        reap(leaked)


def test_given_no_leaked_pytest_processes_when_sessionfinish_runs_then_leaves_exitstatus_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no pytest-tree process survives, pytest_sessionfinish leaves exitstatus intact."""
    reporter = MagicMock()
    pluginmanager = MagicMock()
    pluginmanager.get_plugin.return_value = reporter
    session = SimpleNamespace(
        config=SimpleNamespace(pluginmanager=pluginmanager),
        exitstatus=pytest.ExitCode.OK,
    )
    monkeypatch.setattr(suite_conftest, "tmux_skip_regression_message", lambda _skips, _ok: None)
    monkeypatch.setattr(suite_conftest, "tmux_runnable", lambda: (True, ""))
    monkeypatch.setattr(suite_conftest, "find_surviving_pytest_circusd", lambda _roots: [])
    monkeypatch.setattr(suite_conftest, "find_surviving_pytest_processes", lambda _roots: [])

    suite_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    reporter.write_sep.assert_not_called()
