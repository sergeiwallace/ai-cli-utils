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
from process_ownership import reap, reap_pid_tree, spawn_owned

from tests import conftest as suite_conftest

TESTS_DIR = Path(__file__).resolve().parent

_GUARDED_FIXTURE_EXPORTS = frozenset({"tmux_socket", "real_tmux_socket", "tmux_server", "stand_in_server"})
_WATCHER_SELF_TESTS = frozenset({"test_tmux_process_cleanup.py"})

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


def _has_string_constant(node: ast.AST, value: str) -> bool:
    return any(isinstance(child, ast.Constant) and child.value == value for child in ast.walk(node))


def _enters_watch_tmux_directory(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.With):
            for item in child.items:
                if isinstance(item.context_expr, ast.Call):
                    name = getattr(item.context_expr.func, "attr", None) or getattr(item.context_expr.func, "id", None)
                    if name == "watch_tmux_directory":
                        return True
    return False


def _is_fixture(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = getattr(target, "attr", None) or getattr(target, "id", None)
        if name == "fixture":
            return True
    return False


def _calls_any_name(node: ast.AST, names: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = getattr(child.func, "attr", None) or getattr(child.func, "id", None)
            if name in names:
                return True
    return False


def _unguarded_private_tmux_functions(directory: Path = TESTS_DIR) -> list[str]:
    """Return ``file:function`` entries that spawn ``tmux -S ... new-session`` without watcher ownership."""
    offenders: list[str] = []
    for path in sorted(directory.glob("test_*.py")):
        if path.name == Path(__file__).name or path.name in _WATCHER_SELF_TESTS:
            continue
        source = path.read_text(encoding="utf-8")
        if "real_tmux" not in source:
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError:
            continue
        guarded_helpers = {
            stmt.name
            for stmt in tree.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and _enters_watch_tmux_directory(stmt)
        }
        guarded_fixtures: set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if alias.name in _GUARDED_FIXTURE_EXPORTS:
                        guarded_fixtures.add(alias.asname or alias.name)
            elif (
                isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _is_fixture(stmt)
                and (_enters_watch_tmux_directory(stmt) or _calls_any_name(stmt, guarded_helpers))
            ):
                guarded_fixtures.add(stmt.name)
        for stmt in tree.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not (stmt.name.startswith("test_") or _is_fixture(stmt)):
                continue
            if not (_has_string_constant(stmt, "-S") and _has_string_constant(stmt, "new-session")):
                continue
            if _enters_watch_tmux_directory(stmt):
                continue
            params = {arg.arg for arg in stmt.args.args}
            if params & guarded_fixtures:
                continue
            offenders.append(f"{path.name}:{stmt.name}")
    return offenders


def test_given_real_tmux_private_socket_tests_when_scanned_then_every_function_owns_its_socket() -> None:
    """Every test/fixture launching a private ``tmux -S`` server must own its socket via watch_tmux_directory."""
    assert _unguarded_private_tmux_functions() == []


def test_given_mixed_guarded_and_unguarded_tmux_tests_when_scanned_then_flags_only_unguarded_function(
    tmp_path: Path,
) -> None:
    """Anti-vacuity: unused fixture imports and sibling guarded tests must not mask an unguarded launch."""
    planted = tmp_path / "test_planted_mixed.py"
    planted.write_text(
        "import pytest, subprocess\n"
        "from pathlib import Path\n"
        "from process_ownership import watch_tmux_directory\n"
        "from test_session_launch_integration import tmux_server\n"
        "@pytest.mark.real_tmux\n"
        "def test_guarded_direct(tmp_path):\n"
        "    with watch_tmux_directory(tmp_path):\n"
        "        subprocess.run(['tmux', '-S', str(tmp_path / 's'), 'new-session', '-d', '-s', 'ok'])\n"
        "@pytest.mark.real_tmux\n"
        "def test_guarded_fixture(tmux_server):\n"
        "    subprocess.run(['tmux', '-S', str(tmux_server), 'new-session', '-d', '-s', 'ok2'])\n"
        "@pytest.mark.real_tmux\n"
        "def test_unguarded_leak():\n"
        "    subprocess.run(['tmux', '-S', '/tmp/leak.sock', 'new-session', '-d', '-s', 'bad'])\n",
        encoding="utf-8",
    )
    assert _unguarded_private_tmux_functions(tmp_path) == ["test_planted_mixed.py:test_unguarded_leak"]


def test_given_mixed_process_table_when_scanning_for_leaked_pytest_processes_then_requires_run_id_and_roots(
    tmp_path: Path,
) -> None:
    """The sweep matches only run-owned non-runner processes under this session's roots."""
    session_root = tmp_path / "ai-state-this-run"
    basetemp = tmp_path / "pytest-42"
    other_run = tmp_path / "pytest-99"
    user_dir = tmp_path / "user-work"
    for directory in (session_root, basetemp, other_run, user_dir):
        directory.mkdir(parents=True)

    run_id = "aipt-test-run-abc123"
    owned_env = {suite_conftest._PYTEST_RUN_MARKER_ENV: run_id}
    other_env = {suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-other-run-999"}

    fake_processes = [
        {
            "pid": 1001,
            "cmdline": ["bash", str(basetemp / "popen-gw0" / "c-session-1.sh")],
            "cwd": str(user_dir),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 1002,
            "cmdline": [sys.executable, "-c", "import time; time.sleep(60)"],
            "cwd": str(basetemp / "popen-gw0" / "work"),
            "status": psutil.STATUS_SLEEPING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 1003,
            "cmdline": ["tmux", "-S", str(session_root / "tmux.sock"), "new-session", "-d"],
            "cwd": str(user_dir),
            "status": psutil.STATUS_SLEEPING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 2001,
            "cmdline": ["bash", str(basetemp / "unrelated-editor-or-shell.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": {},
        },
        {
            "pid": 2002,
            "cmdline": ["bash", str(basetemp / "sibling-run.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": other_env,
        },
        {
            "pid": 2003,
            "cmdline": [sys.executable, "-m", "pytest", f"--basetemp={basetemp}"],
            "cwd": str(user_dir),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 2004,
            "cmdline": ["circusd", "--daemon", str(session_root / "circus.ini")],
            "cwd": str(session_root),
            "status": psutil.STATUS_SLEEPING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 2005,
            "cmdline": ["bash", str(basetemp / "dead.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_ZOMBIE,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 2006,
            "cmdline": ["bash", str(basetemp / "preexisting.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_SLEEPING,
            "create_time": 900.0,
            "environ": owned_env,
        },
        {
            "pid": os.getpid(),
            "cmdline": ["bash", str(basetemp / "self.sh")],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
    ]

    found = suite_conftest.find_surviving_pytest_processes(
        (str(session_root), str(basetemp)),
        run_id=run_id,
        min_create_time=1000.0,
        processes=fake_processes,
    )

    assert [item.pid for item in found] == [1001, 1002, 1003]
    assert [(item.executable, item.reason) for item in found] == [
        ("bash", "cmdline"),
        (Path(sys.executable).name, "cwd"),
        ("tmux", "cmdline"),
    ]


def test_given_leaked_and_unrelated_processes_when_sessionfinish_runs_then_reaps_only_owned_tree_and_redacts_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest_sessionfinish reaps only processes carrying this run's marker and never logs raw argv secrets."""
    leak_dir = tmp_path / "leaked-work"
    leak_dir.mkdir()
    isolated_run_id = f"aipt-isolated-{os.getpid()}-{id(tmp_path)}"
    owned_env = dict(os.environ)
    owned_env[suite_conftest._PYTEST_RUN_MARKER_ENV] = isolated_run_id
    unrelated_env = {k: v for k, v in os.environ.items() if k != suite_conftest._PYTEST_RUN_MARKER_ENV}

    leaked = spawn_owned(
        [sys.executable, "-c", _PARENT_WITH_CHILD, "--secret-token=TOPSECRETVALUE"],
        cwd=str(leak_dir),
        env=owned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    unrelated = spawn_owned(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"],
        cwd=str(leak_dir),
        env=unrelated_env,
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
    monkeypatch.setattr(suite_conftest, "_SESSION_RUN_ID", isolated_run_id)
    monkeypatch.setattr(suite_conftest, "tmux_skip_regression_message", lambda _skips, _ok: None)
    monkeypatch.setattr(suite_conftest, "tmux_runnable", lambda: (True, ""))
    monkeypatch.setattr(suite_conftest, "find_surviving_pytest_circusd", lambda _roots: [])

    child_pid = 0
    try:
        assert leaked.stdout is not None
        child_pid = int(leaked.stdout.readline().strip())
        leaked.stdout.close()
        assert unrelated.stdout is not None
        assert unrelated.stdout.readline().strip() == "ready"
        unrelated.stdout.close()
        assert psutil.pid_exists(child_pid)

        suite_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)
        leaked.wait(timeout=10)
        assert _pid_is_gone(leaked.pid)
        assert _pid_is_gone(child_pid)
        assert unrelated.poll() is None, "an unrelated process without this run's marker must survive"
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
        reporter.write_sep.assert_called_once()
        reporter.write_line.assert_called_once()
        message = reporter.write_line.call_args.args[0]
        assert str(leaked.pid) in message
        assert "TOPSECRETVALUE" not in message
    finally:
        reap(leaked)
        reap(unrelated)


def test_given_replaced_pid_identity_when_reaping_leaked_processes_then_replacement_is_not_signalled() -> None:
    """Identity-pinned psutil.Process handles must refuse to signal a reused PID with a different create_time."""
    replacement = spawn_owned(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert replacement.stdout is not None
        assert replacement.stdout.readline().strip() == "up"
        replacement.stdout.close()
        stale_handle = psutil.Process(replacement.pid)
        stale_time = float(stale_handle.create_time()) - 120.0
        stale_handle._ident = (replacement.pid, stale_time)
        leak = suite_conftest.LeakedProcess(
            pid=replacement.pid,
            create_time=stale_time,
            executable=Path(sys.executable).name,
            reason="cwd",
            process=stale_handle,
        )

        suite_conftest.reap_surviving_pytest_processes([leak])

        assert replacement.poll() is None, "a PID whose create_time changed must not be signalled"
    finally:
        reap(replacement)


def test_given_access_denied_descendant_when_reap_pid_tree_runs_then_still_reaps_accessible_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One AccessDenied descendant in _still_alive must not abort cleanup of the rest of the tree."""
    proc = spawn_owned(
        [sys.executable, "-c", _PARENT_WITH_CHILD],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        child_pid = int(proc.stdout.readline().strip())
        proc.stdout.close()
        real_status = psutil.Process.status

        def flaky_status(self: psutil.Process) -> str:
            if self.pid == child_pid:
                raise psutil.AccessDenied(child_pid)
            return real_status(self)

        monkeypatch.setattr(psutil.Process, "status", flaky_status)

        assert reap_pid_tree(proc.pid) is True
        proc.wait(timeout=10)
        assert _pid_is_gone(proc.pid)
    finally:
        reap(proc)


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


def test_given_leaked_process_under_xdist_worker_state_root_when_controller_finishes_then_reaps_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workers hand their sibling ai-state root via workeroutput so controller pytest_sessionfinish sweeps it."""
    worker_state_root = tmp_path / "ai-state-gw0"
    worker_state_root.mkdir()
    isolated_run_id = f"aipt-xdist-worker-{os.getpid()}-{id(tmp_path)}"
    owned_env = dict(os.environ)
    owned_env[suite_conftest._PYTEST_RUN_MARKER_ENV] = isolated_run_id

    worker_output: dict[str, object] = {}
    worker_session = SimpleNamespace(
        config=SimpleNamespace(workerinput={"workerid": "gw0"}, workeroutput=worker_output),
        exitstatus=pytest.ExitCode.OK,
    )
    monkeypatch.setattr(suite_conftest, "_SESSION_STATE_ROOT", worker_state_root)
    monkeypatch.setattr(suite_conftest, "_worker_state_roots", [])
    suite_conftest.pytest_sessionfinish(worker_session, pytest.ExitCode.OK)
    assert worker_output.get("ai_cli_state_root") == str(worker_state_root)

    suite_conftest.pytest_testnodedown(SimpleNamespace(workeroutput=worker_output), None)

    controller_state_root = tmp_path / "ai-state-controller"
    controller_state_root.mkdir()
    monkeypatch.setattr(suite_conftest, "_SESSION_STATE_ROOT", controller_state_root)
    monkeypatch.setattr(suite_conftest, "_SESSION_RUN_ID", isolated_run_id)
    monkeypatch.setattr(suite_conftest, "tmux_skip_regression_message", lambda _skips, _ok: None)
    monkeypatch.setattr(suite_conftest, "tmux_runnable", lambda: (True, ""))
    monkeypatch.setattr(suite_conftest, "find_surviving_pytest_circusd", lambda _roots: [])

    leaked = spawn_owned(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"],
        cwd=str(worker_state_root),
        env=owned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    reporter = MagicMock()
    pluginmanager = MagicMock()
    pluginmanager.get_plugin.return_value = reporter
    controller_session = SimpleNamespace(
        config=SimpleNamespace(pluginmanager=pluginmanager),
        exitstatus=pytest.ExitCode.OK,
    )
    try:
        assert leaked.stdout is not None
        assert leaked.stdout.readline().strip() == "ready"
        leaked.stdout.close()

        suite_conftest.pytest_sessionfinish(controller_session, pytest.ExitCode.OK)
        leaked.wait(timeout=10)
        assert _pid_is_gone(leaked.pid)
        assert controller_session.exitstatus == pytest.ExitCode.TESTS_FAILED
        reporter.write_line.assert_called_once()
        assert str(leaked.pid) in reporter.write_line.call_args.args[0]
    finally:
        reap(leaked)
