"""Regression coverage for session-finish process-tree leak sweeps and private tmux socket ownership."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import MagicMock

import psutil
import pytest
from process_ownership import ReapOutcome, reap, reap_pid_tree, reap_verified_processes, spawn_owned
from test_windows_psmux_interrupt import _teardown_psmux_session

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


def _call_name(call: ast.Call) -> str | None:
    return getattr(call.func, "attr", None) or getattr(call.func, "id", None)


def _is_watch_with(stmt: ast.With) -> bool:
    return any(
        isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) == "watch_tmux_directory"
        for item in stmt.items
    )


def _is_fixture(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = getattr(target, "attr", None) or getattr(target, "id", None)
        if name == "fixture":
            return True
    return False


def _is_subprocess_call(call: ast.Call) -> bool:
    name = _call_name(call)
    if name not in {"run", "Popen", "check_call", "check_output", "call"}:
        return False
    if isinstance(call.func, ast.Attribute):
        return isinstance(call.func.value, ast.Name) and call.func.value.id == "subprocess"
    return False


def _extract_names(node: ast.AST) -> set[str]:
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}


def _extract_socket_names_from_argv(argv_node: ast.AST) -> set[str]:
    """Return variable names passed directly after ``'-S'`` (or via an unpacked prefix) in an argv expression."""
    names: set[str] = set()
    if isinstance(argv_node, (ast.List, ast.Tuple)):
        elts = argv_node.elts
        for index, elt in enumerate(elts):
            if isinstance(elt, ast.Constant) and elt.value == "-S" and index + 1 < len(elts):
                names |= _extract_names(elts[index + 1])
            elif isinstance(elt, ast.Starred):
                names |= _extract_names(elt.value)
    else:
        names |= _extract_names(argv_node)
    return names


def _collect_socket_aliases(fn: ast.AST, seed_names: set[str]) -> set[str]:
    """Propagate guarded fixture variable names through simple local assignments inside *fn*."""
    aliases = set(seed_names)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                rhs_names = _extract_names(node.value)
                if rhs_names & aliases:
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in aliases:
                            aliases.add(target.id)
                            changed = True
    return aliases


def _function_directly_launches_private_tmux(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        isinstance(node, ast.Call)
        and _is_subprocess_call(node)
        and _has_string_constant(node, "-S")
        and _has_string_constant(node, "new-session")
        for node in ast.walk(fn)
    )


def _find_unguarded_launches_in_block(
    stmts: list[ast.stmt],
    *,
    inside_watch: bool,
    guarded_socket_vars: set[str],
    launcher_helpers: set[str],
    local_tmux_wrappers: set[str],
) -> bool:
    """Return True if any private tmux launch call in *stmts* lacks an enclosing watch or guarded socket arg."""
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.With):
            child_inside = inside_watch or _is_watch_with(stmt)
            if _find_unguarded_launches_in_block(
                stmt.body,
                inside_watch=child_inside,
                guarded_socket_vars=guarded_socket_vars,
                launcher_helpers=launcher_helpers,
                local_tmux_wrappers=local_tmux_wrappers,
            ):
                return True
            continue
        if isinstance(stmt, ast.Try):
            for branch in (stmt.body, stmt.orelse, stmt.finalbody):
                if _find_unguarded_launches_in_block(
                    branch,
                    inside_watch=inside_watch,
                    guarded_socket_vars=guarded_socket_vars,
                    launcher_helpers=launcher_helpers,
                    local_tmux_wrappers=local_tmux_wrappers,
                ):
                    return True
            for handler in stmt.handlers:
                if _find_unguarded_launches_in_block(
                    handler.body,
                    inside_watch=inside_watch,
                    guarded_socket_vars=guarded_socket_vars,
                    launcher_helpers=launcher_helpers,
                    local_tmux_wrappers=local_tmux_wrappers,
                ):
                    return True
            continue
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            for branch in (stmt.body, stmt.orelse):
                if _find_unguarded_launches_in_block(
                    branch,
                    inside_watch=inside_watch,
                    guarded_socket_vars=guarded_socket_vars,
                    launcher_helpers=launcher_helpers,
                    local_tmux_wrappers=local_tmux_wrappers,
                ):
                    return True
            continue
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            if (
                _is_subprocess_call(node)
                and _has_string_constant(node, "-S")
                and _has_string_constant(node, "new-session")
            ):
                if inside_watch:
                    continue
                sock_names = _extract_socket_names_from_argv(node.args[0]) if node.args else set()
                if sock_names & guarded_socket_vars:
                    continue
                return True
            name = _call_name(node)
            if name in local_tmux_wrappers and _has_string_constant(node, "new-session"):
                if inside_watch:
                    continue
                return True
            if name in launcher_helpers:
                if inside_watch:
                    continue
                call_arg_names = set()
                for arg in node.args:
                    call_arg_names |= _extract_names(arg)
                for kw in node.keywords:
                    call_arg_names |= _extract_names(kw.value)
                if call_arg_names & guarded_socket_vars:
                    continue
                return True
    return False


def _local_private_tmux_wrappers(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Return nested helper names inside *fn* that invoke ``subprocess.run(['tmux', '-S', ...])``."""
    wrappers: set[str] = set()
    for stmt in fn.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call) and _is_subprocess_call(node) and _has_string_constant(node, "-S"):
                    wrappers.add(stmt.name)
                    break
    return wrappers


def _enters_watch_directly(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True if *fn*'s own body (excluding nested defs) enters ``with watch_tmux_directory(...)``."""

    def _walk_stmts(stmts: list[ast.stmt]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(stmt, ast.With) and _is_watch_with(stmt):
                return True
            for child_list in (
                getattr(stmt, "body", []),
                getattr(stmt, "orelse", []),
                getattr(stmt, "finalbody", []),
            ):
                if isinstance(child_list, list) and _walk_stmts(child_list):
                    return True
        return False

    return _walk_stmts(fn.body)


def _calls_any_direct_name(fn: ast.FunctionDef | ast.AsyncFunctionDef, names: set[str]) -> bool:
    return any(isinstance(node, ast.Call) and _call_name(node) in names for node in ast.walk(fn))


def _unguarded_private_tmux_functions(directory: Path = TESTS_DIR) -> list[str]:
    """Return ``file:function`` entries whose private ``tmux -S ... new-session`` launch lacks watcher ownership."""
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

        top_fns = [stmt for stmt in tree.body if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))]
        guarded_helpers = {fn.name for fn in top_fns if _enters_watch_directly(fn)}
        launcher_helpers = {
            fn.name
            for fn in top_fns
            if not fn.name.startswith("test_") and not _is_fixture(fn) and _function_directly_launches_private_tmux(fn)
        }
        guarded_fixtures: set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if alias.name in _GUARDED_FIXTURE_EXPORTS:
                        guarded_fixtures.add(alias.asname or alias.name)
        for fn in top_fns:
            if _is_fixture(fn) and (_enters_watch_directly(fn) or _calls_any_direct_name(fn, guarded_helpers)):
                guarded_fixtures.add(fn.name)

        targets: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name.startswith("test_") or _is_fixture(stmt):
                    targets.append((stmt.name, stmt))
            elif isinstance(stmt, ast.ClassDef):
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                        targets.append((f"{stmt.name}.{item.name}", item))

        for label, fn in targets:
            params = {arg.arg for arg in fn.args.args}
            seed_vars = params & guarded_fixtures
            guarded_vars = _collect_socket_aliases(fn, seed_vars)
            wrappers = _local_private_tmux_wrappers(fn)
            if _find_unguarded_launches_in_block(
                fn.body,
                inside_watch=False,
                guarded_socket_vars=guarded_vars,
                launcher_helpers=launcher_helpers,
                local_tmux_wrappers=wrappers,
            ):
                offenders.append(f"{path.name}:{label}")
    return offenders


def test_given_real_tmux_private_socket_tests_when_scanned_then_every_function_owns_its_socket() -> None:
    """Every test/fixture launching a private ``tmux -S`` server must own its socket via watch_tmux_directory."""
    assert _unguarded_private_tmux_functions() == []


def test_given_mixed_and_evasive_tmux_tests_when_scanned_then_flags_every_unwatched_launch_and_ignores_parser_literals(
    tmp_path: Path,
) -> None:
    """AST guard catches unused fixture params, dead nested watchers, class methods, and helper launches."""
    planted = tmp_path / "test_planted_cases.py"
    planted.write_text(
        textwrap.dedent("""\
            import pytest, subprocess
            from process_ownership import watch_tmux_directory
            from test_session_launch_integration import tmux_server

            pytestmark = pytest.mark.real_tmux

            def _launch_helper(sock):
                subprocess.run(["tmux", "-S", sock, "new-session", "-d", "-s", "h"])

            def test_guarded_direct(tmp_path):
                with watch_tmux_directory(tmp_path):
                    subprocess.run(["tmux", "-S", str(tmp_path / "s"), "new-session", "-d", "-s", "ok"])

            def test_guarded_fixture(tmux_server):
                subprocess.run(["tmux", "-S", str(tmux_server), "new-session", "-d", "-s", "ok2"])

            def test_parser_literals_not_flagged():
                tokens = ["tmux", "-S", "/tmp/fake.sock", "new-session"]
                assert tokens[1] == "-S"

            def test_unused_guarded_fixture_still_flagged(tmux_server):
                subprocess.run(["tmux", "-S", "/tmp/unowned.sock", "new-session", "-d", "-s", "bad1"])

            def test_dead_nested_watcher_still_flagged(tmp_path):
                def _unused_watcher():
                    with watch_tmux_directory(tmp_path):
                        pass
                subprocess.run(["tmux", "-S", "/tmp/unowned2.sock", "new-session", "-d", "-s", "bad2"])

            def test_unguarded_helper_launch_flagged():
                _launch_helper("/tmp/unowned3.sock")

            class TestClassLaunches:
                def test_unguarded_method_flagged(self):
                    subprocess.run(["tmux", "-S", "/tmp/unowned4.sock", "new-session", "-d", "-s", "bad4"])
        """),
        encoding="utf-8",
    )
    assert _unguarded_private_tmux_functions(tmp_path) == [
        "test_planted_cases.py:test_unused_guarded_fixture_still_flagged",
        "test_planted_cases.py:test_dead_nested_watcher_still_flagged",
        "test_planted_cases.py:test_unguarded_helper_launch_flagged",
        "test_planted_cases.py:TestClassLaunches.test_unguarded_method_flagged",
    ]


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
    assert [(item.category, item.reason) for item in found] == [
        ("shell", "cmdline"),
        ("python", "cwd"),
        ("tmux", "cmdline"),
    ]


def test_given_leaked_and_unrelated_processes_when_sessionfinish_runs_then_reaps_only_owned_tree_and_redacts_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest_sessionfinish reaps only run-owned processes and redacts both argv[0] and later arguments."""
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
        assert str(sys.executable) not in message
    finally:
        reap(leaked)
        reap(unrelated)


def test_given_secret_in_argv0_and_unconfirmed_target_when_formatting_failure_message_then_redacts_and_reports_incomplete(
    tmp_path: Path,
) -> None:
    """Failure messages never echo argv[0] text and mark access-denied targets as unconfirmed/incomplete."""
    secret_argv0 = str(tmp_path / "SECRET_ARGV0_TOKEN")
    found = suite_conftest.find_surviving_pytest_processes(
        (str(tmp_path),),
        run_id="aipt-redact-1",
        processes=[
            {
                "pid": 4242,
                "cmdline": [secret_argv0, "--api-key=SECRET_ARG1"],
                "cwd": str(tmp_path),
                "status": psutil.STATUS_RUNNING,
                "create_time": 1005.0,
                "environ": {suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-redact-1"},
            }
        ],
    )
    assert len(found) == 1
    assert found[0].category == "process"
    unconfirmed_handle = SimpleNamespace(pid=4242)
    msg = suite_conftest.process_leak_failure_message(
        found,
        outcome=ReapOutcome(survivors=[], unconfirmed=[unconfirmed_handle]),  # type: ignore[list-item]
    )
    assert msg is not None
    assert "SECRET_ARGV0_TOKEN" not in msg
    assert "SECRET_ARG1" not in msg
    assert "reap incomplete" in msg
    assert "unconfirmed (access denied during reap): 4242" in msg

    circusd_msg = suite_conftest.circusd_leak_failure_message(
        [(5151, ["circusd", "--token=SECRET_CIRCUSD", str(tmp_path / "circus.ini")])]
    )
    assert circusd_msg is not None
    assert "SECRET_CIRCUSD" not in circusd_msg
    assert "AI-CLI-" not in circusd_msg


def test_given_leaked_parent_supervising_nested_pytest_when_reaping_then_nested_runner_is_not_signalled(
    tmp_path: Path,
) -> None:
    """reap_surviving_pytest_processes must apply the ownership filter to descendants and spare nested pytest."""
    isolated_run_id = f"aipt-descendant-{os.getpid()}-{id(tmp_path)}"
    owned_env = dict(os.environ)
    owned_env[suite_conftest._PYTEST_RUN_MARKER_ENV] = isolated_run_id
    nested_env = dict(os.environ)
    nested_env[suite_conftest._PYTEST_RUN_MARKER_ENV] = "aipt-nested-independent-run"

    parent_script = (
        "import os, subprocess, sys, time\n"
        f"env = {{**os.environ, {suite_conftest._PYTEST_RUN_MARKER_ENV!r}: 'aipt-nested-independent-run'}}\n"
        "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env=env)\n"
        "print(kid.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    leaked = spawn_owned(
        [sys.executable, "-c", parent_script],
        cwd=str(tmp_path),
        env=owned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    nested_pid = 0
    try:
        assert leaked.stdout is not None
        nested_pid = int(leaked.stdout.readline().strip())
        leaked.stdout.close()
        handle = psutil.Process(leaked.pid)
        leak = suite_conftest.LeakedProcess(
            pid=leaked.pid,
            create_time=float(handle.create_time()),
            category="python",
            reason="cwd",
            process=handle,
        )

        suite_conftest.reap_surviving_pytest_processes([leak], run_id=isolated_run_id)
        leaked.wait(timeout=10)
        assert _pid_is_gone(leaked.pid)
        assert psutil.pid_exists(nested_pid) and psutil.Process(nested_pid).is_running()
    finally:
        reap(leaked)
        if nested_pid:
            reap_pid_tree(nested_pid)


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
            category="python",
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


def test_given_access_denied_target_when_reap_verified_processes_runs_then_reports_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target that raises AccessDenied during reaping must be reported as unconfirmed, not dropped."""
    proc = spawn_owned(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "up"
        proc.stdout.close()
        handle = psutil.Process(proc.pid)
        monkeypatch.setattr(handle, "terminate", lambda: (_ for _ in ()).throw(psutil.AccessDenied(proc.pid)))
        monkeypatch.setattr(handle, "kill", lambda: (_ for _ in ()).throw(psutil.AccessDenied(proc.pid)))

        outcome = reap_verified_processes([handle], timeout=0.05)

        assert any(item.pid == proc.pid for item in outcome.unconfirmed)
    finally:
        reap(proc)


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "fork"), reason="POSIX fork-only test")
def test_given_linux_fork_only_child_without_exec_when_sweeping_then_detected_and_reaped(
    tmp_path: Path,
) -> None:
    """A fork-without-exec child whose initial /proc environ lacks the marker is still detected via ancestry+cwd."""
    fork_dir = tmp_path / "fork-leak"
    fork_dir.mkdir()
    script = textwrap.dedent(f"""\
        import os, sys, time
        sys.path.insert(0, {str(TESTS_DIR)!r})
        sys.path.insert(0, {str(Path.cwd() / "src")!r})
        import conftest as suite_conftest
        fork_dir = {str(fork_dir)!r}
        r_fd, w_fd = os.pipe()
        child_pid = os.fork()
        if child_pid == 0:
            os.close(r_fd)
            os.chdir(fork_dir)
            os.write(w_fd, b"ready\\n")
            os.close(w_fd)
            time.sleep(60)
            os._exit(0)
        os.close(w_fd)
        assert os.read(r_fd, 64) == b"ready\\n"
        os.close(r_fd)
        found = suite_conftest.find_surviving_pytest_processes((fork_dir,))
        assert [item.pid for item in found] == [child_pid], found
        suite_conftest.reap_surviving_pytest_processes(found)
        os.waitpid(child_pid, 0)
    """)
    clean_env = {k: v for k, v in os.environ.items() if k != suite_conftest._PYTEST_RUN_MARKER_ENV}
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(["tmux"], 30),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
    ],
)
def test_given_tmux_teardown_failure_when_psmux_teardown_runs_then_still_reaps_server_and_stragglers(
    tmp_path: Path, failure: Exception
) -> None:
    """Timeout or decode errors in tmux display-message/kill-server must never skip reaping."""
    server_proc = spawn_owned(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE,
        text=True,
    )
    straggler = spawn_owned(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"],
        cwd=str(tmp_path),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert server_proc.stdout is not None and server_proc.stdout.readline().strip() == "up"
        server_proc.stdout.close()
        assert straggler.stdout is not None and straggler.stdout.readline().strip() == "up"
        straggler.stdout.close()

        def fake_tmux(*args: str):
            if args and args[0] == "display-message":
                return SimpleNamespace(returncode=0, stdout=f"{server_proc.pid}\n")
            raise failure

        _teardown_psmux_session(fake_tmux, tmp_path)
        server_proc.wait(timeout=10)
        straggler.wait(timeout=10)
        assert _pid_is_gone(server_proc.pid)
        assert _pid_is_gone(straggler.pid)
    finally:
        reap(server_proc)
        reap(straggler)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL worker-crash regression uses POSIX signals")
def test_given_crashed_xdist_worker_leaving_helper_in_state_root_when_controller_ends_then_reaps_and_fails(
    tmp_path: Path,
) -> None:
    """Real xdist worker crash: pre-registered state root still lets the controller reap and fail."""
    pid_file = tmp_path / "leaked.pid"
    inner = tmp_path / "test_worker_crash.py"
    inner.write_text(
        textwrap.dedent(f"""\
            import os, signal, subprocess, sys
            from pathlib import Path
            from tests import conftest as suite_conftest

            def test_crash_after_spawning_helper():
                helper = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(120)"],
                    cwd=str(suite_conftest._SESSION_STATE_ROOT),
                    start_new_session=True,
                )
                Path({str(pid_file)!r}).write_text(str(helper.pid), encoding="utf-8")
                os.kill(os.getpid(), signal.SIGKILL)
        """),
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(TESTS_DIR), str(Path.cwd() / "src")))}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "conftest",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-n",
            "1",
            "--max-worker-restart=0",
            "--rootdir",
            str(tmp_path),
            "-q",
            str(inner),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert pid_file.exists(), result.stdout + result.stderr
    leaked_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        assert result.returncode != 0
        assert _pid_is_gone(leaked_pid, timeout=10.0), (
            f"controller did not reap crashed worker's leaked pid {leaked_pid}:\n{result.stdout}\n{result.stderr}"
        )
        assert "leaked pytest-tree processes" in result.stdout
    finally:
        reap_pid_tree(leaked_pid)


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
