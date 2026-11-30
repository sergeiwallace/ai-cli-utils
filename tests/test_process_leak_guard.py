"""Regression coverage for session-finish process-tree leak sweeps and private tmux socket ownership."""

from __future__ import annotations

import ast
import json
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


def _watched_dir_vars_from_with(stmt: ast.With) -> set[str]:
    watched: set[str] = set()
    for item in stmt.items:
        if isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) == "watch_tmux_directory":
            for arg in item.context_expr.args:
                watched |= _extract_names(arg)
            for kw in item.context_expr.keywords:
                watched |= _extract_names(kw.value)
    return watched


def _is_fixture(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = getattr(target, "attr", None) or getattr(target, "id", None)
        if name == "fixture":
            return True
    return False


def _is_subprocess_func_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "subprocess":
        return node.attr in {"run", "Popen", "check_call", "check_output", "call"}
    return False


def _is_subprocess_call(call: ast.Call, subprocess_aliases: set[str] = frozenset()) -> bool:  # type: ignore[assignment]
    if _is_subprocess_func_expr(call.func):
        return True
    return isinstance(call.func, ast.Name) and call.func.id in subprocess_aliases


def _extract_names(node: ast.AST) -> set[str]:
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}


def _collect_subprocess_aliases(fn: ast.AST) -> set[str]:
    aliases: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and _is_subprocess_func_expr(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)
    return aliases


def _collect_local_argv_bindings(fn: ast.AST) -> dict[str, list[ast.AST]]:
    """Map local variable names assigned list/tuple argv literals inside *fn*."""
    bindings: dict[str, list[ast.AST]] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, []).append(node.value)
    return bindings


def _resolve_argv_nodes(argv_node: ast.AST, argv_bindings: dict[str, list[ast.AST]]) -> list[ast.AST]:
    if isinstance(argv_node, ast.Name) and argv_node.id in argv_bindings:
        return argv_bindings[argv_node.id]
    return [argv_node]


def _extract_socket_names_from_argv(argv_node: ast.AST, argv_bindings: dict[str, list[ast.AST]]) -> set[str]:
    """Return variable names passed directly after ``'-S'`` (or via an unpacked prefix) in an argv expression."""
    names: set[str] = set()
    for resolved in _resolve_argv_nodes(argv_node, argv_bindings):
        if isinstance(resolved, (ast.List, ast.Tuple)):
            elts = resolved.elts
            for index, elt in enumerate(elts):
                if isinstance(elt, ast.Constant) and elt.value == "-S" and index + 1 < len(elts):
                    names |= _extract_names(elts[index + 1])
                elif isinstance(elt, ast.Starred):
                    names |= _extract_names(elt.value)
        else:
            names |= _extract_names(resolved)
    return names


def _argv_launches_private_tmux(argv_node: ast.AST, argv_bindings: dict[str, list[ast.AST]]) -> bool:
    for resolved in _resolve_argv_nodes(argv_node, argv_bindings):
        if _has_string_constant(resolved, "-S") and _has_string_constant(resolved, "new-session"):
            return True
        if isinstance(resolved, (ast.List, ast.Tuple)) and _has_string_constant(resolved, "new-session"):
            for elt in resolved.elts:
                if (
                    isinstance(elt, ast.Starred)
                    and isinstance(elt.value, ast.Name)
                    and any(_has_string_constant(b, "-S") for b in argv_bindings.get(elt.value.id, []))
                ):
                    return True
    return False


def _propagate_owned_vars(fn: ast.AST, seed_names: set[str]) -> set[str]:
    """Propagate owned socket/directory variable names through local assignments inside *fn*."""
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
    aliases = _collect_subprocess_aliases(fn)
    bindings = _collect_local_argv_bindings(fn)
    return any(
        isinstance(node, ast.Call)
        and _is_subprocess_call(node, aliases)
        and node.args
        and _argv_launches_private_tmux(node.args[0], bindings)
        for node in ast.walk(fn)
    )


def _local_private_tmux_wrappers(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    subprocess_aliases: set[str],
    argv_bindings: dict[str, list[ast.AST]],
) -> dict[str, set[str]]:
    """Map nested wrapper names inside *fn* to the socket variable names their ``-S`` uses."""
    wrappers: dict[str, set[str]] = {}
    for stmt in fn.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(stmt):
                if (
                    isinstance(node, ast.Call)
                    and _is_subprocess_call(node, subprocess_aliases)
                    and node.args
                    and _has_string_constant(node.args[0], "-S")
                ):
                    wrappers[stmt.name] = _extract_socket_names_from_argv(node.args[0], argv_bindings)
                    break
    return wrappers


def _find_unguarded_launches_in_block(
    stmts: list[ast.stmt],
    *,
    fn_root: ast.AST,
    owned_seed_vars: set[str],
    launcher_helpers: set[str],
    local_tmux_wrappers: dict[str, set[str]],
    subprocess_aliases: set[str],
    argv_bindings: dict[str, list[ast.AST]],
) -> bool:
    """Return True if any private tmux launch call in *stmts* does not use a socket bound to an active owner."""
    owned_vars = _propagate_owned_vars(fn_root, owned_seed_vars)
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.With):
            watched = _watched_dir_vars_from_with(stmt)
            if _find_unguarded_launches_in_block(
                stmt.body,
                fn_root=fn_root,
                owned_seed_vars=owned_seed_vars | watched,
                launcher_helpers=launcher_helpers,
                local_tmux_wrappers=local_tmux_wrappers,
                subprocess_aliases=subprocess_aliases,
                argv_bindings=argv_bindings,
            ):
                return True
            continue
        if isinstance(stmt, ast.Try):
            for branch in (stmt.body, stmt.orelse, stmt.finalbody):
                if _find_unguarded_launches_in_block(
                    branch,
                    fn_root=fn_root,
                    owned_seed_vars=owned_seed_vars,
                    launcher_helpers=launcher_helpers,
                    local_tmux_wrappers=local_tmux_wrappers,
                    subprocess_aliases=subprocess_aliases,
                    argv_bindings=argv_bindings,
                ):
                    return True
            for handler in stmt.handlers:
                if _find_unguarded_launches_in_block(
                    handler.body,
                    fn_root=fn_root,
                    owned_seed_vars=owned_seed_vars,
                    launcher_helpers=launcher_helpers,
                    local_tmux_wrappers=local_tmux_wrappers,
                    subprocess_aliases=subprocess_aliases,
                    argv_bindings=argv_bindings,
                ):
                    return True
            continue
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            for branch in (stmt.body, stmt.orelse):
                if _find_unguarded_launches_in_block(
                    branch,
                    fn_root=fn_root,
                    owned_seed_vars=owned_seed_vars,
                    launcher_helpers=launcher_helpers,
                    local_tmux_wrappers=local_tmux_wrappers,
                    subprocess_aliases=subprocess_aliases,
                    argv_bindings=argv_bindings,
                ):
                    return True
            continue
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            if (
                _is_subprocess_call(node, subprocess_aliases)
                and node.args
                and _argv_launches_private_tmux(node.args[0], argv_bindings)
            ):
                sock_names = _extract_socket_names_from_argv(node.args[0], argv_bindings)
                if sock_names & owned_vars:
                    continue
                return True
            name = _call_name(node)
            if name in local_tmux_wrappers and _has_string_constant(node, "new-session"):
                if local_tmux_wrappers[name] & owned_vars:
                    continue
                return True
            if name in launcher_helpers:
                call_arg_names: set[str] = set()
                for arg in node.args:
                    call_arg_names |= _extract_names(arg)
                for kw in node.keywords:
                    call_arg_names |= _extract_names(kw.value)
                if call_arg_names & owned_vars:
                    continue
                return True
    return False


def _enters_watch_directly(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True if *fn*'s own body (excluding nested defs) enters ``with watch_tmux_directory(...)``."""

    def _walk_stmts(stmts: list[ast.stmt]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(stmt, ast.With) and _watched_dir_vars_from_with(stmt):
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
    """Return ``file:function`` entries whose private ``tmux -S ... new-session`` launch lacks bound ownership."""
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
            subprocess_aliases = _collect_subprocess_aliases(fn)
            argv_bindings = _collect_local_argv_bindings(fn)
            wrappers = _local_private_tmux_wrappers(fn, subprocess_aliases, argv_bindings)
            if _find_unguarded_launches_in_block(
                fn.body,
                fn_root=fn,
                owned_seed_vars=seed_vars,
                launcher_helpers=launcher_helpers,
                local_tmux_wrappers=wrappers,
                subprocess_aliases=subprocess_aliases,
                argv_bindings=argv_bindings,
            ):
                offenders.append(f"{path.name}:{label}")
    return offenders


def test_given_real_tmux_private_socket_tests_when_scanned_then_every_function_owns_its_socket() -> None:
    """Every test/fixture launching a private ``tmux -S`` server must own its socket via watch_tmux_directory."""
    assert _unguarded_private_tmux_functions() == []


def test_given_mixed_and_evasive_tmux_tests_when_scanned_then_flags_every_unwatched_launch_and_ignores_parser_literals(
    tmp_path: Path,
) -> None:
    """AST guard binds socket args to active owners and catches aliases, separate argv lists, and wrong dirs."""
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

            def test_watcher_on_wrong_dir_flagged(tmp_path):
                dir_a = tmp_path / "a"
                dir_b = tmp_path / "b"
                with watch_tmux_directory(dir_a):
                    subprocess.run(["tmux", "-S", str(dir_b / "sock"), "new-session", "-d", "-s", "bad5"])

            def test_aliased_subprocess_run_flagged():
                run = subprocess.run
                run(["tmux", "-S", "/tmp/unowned6.sock", "new-session", "-d", "-s", "bad6"])

            def test_separate_argv_variable_flagged():
                argv = ["tmux", "-S", "/tmp/unowned7.sock", "new-session", "-d", "-s", "bad7"]
                subprocess.run(argv)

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
        "test_planted_cases.py:test_watcher_on_wrong_dir_flagged",
        "test_planted_cases.py:test_aliased_subprocess_run_flagged",
        "test_planted_cases.py:test_separate_argv_variable_flagged",
        "test_planted_cases.py:TestClassLaunches.test_unguarded_method_flagged",
    ]


def test_given_execnet_worker_and_fork_edge_cases_when_scanning_then_exempts_runners_and_rejects_foreign_markers(
    tmp_path: Path,
) -> None:
    """Execnet workers are exempt, and fork-only matching rejects grandchildren and conflicting markers."""
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-u", "-c", "import sys;exec(eval(sys.stdin.readline()))"]
    )
    session_root = tmp_path / "ai-state-this-run"
    basetemp = tmp_path / "pytest-42"
    session_root.mkdir()
    basetemp.mkdir()

    run_id = "aipt-test-run-abc123"
    owned_env = {suite_conftest._PYTEST_RUN_MARKER_ENV: run_id}
    other_env = {suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-other-run-999"}
    own_argv = [sys.executable, "-m", "pytest", "-q"]

    fake_processes = [
        {
            "pid": 1001,
            "cmdline": ["bash", str(basetemp / "popen-gw0" / "c-session-1.sh")],
            "cwd": str(tmp_path),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 1002,
            "cmdline": [sys.executable, "-u", "-c", "import sys;exec(eval(sys.stdin.readline()))"],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 2001,
            "cmdline": own_argv,
            "own_cmdline": own_argv,
            "cwd": str(basetemp),
            "ppid": 999999,
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": {},
        },
        {
            "pid": 2002,
            "cmdline": own_argv,
            "own_cmdline": own_argv,
            "cwd": str(basetemp),
            "ppid": os.getpid(),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": other_env,
        },
    ]

    found = suite_conftest.find_surviving_pytest_processes(
        (str(session_root), str(basetemp)),
        run_id=run_id,
        min_create_time=1000.0,
        processes=fake_processes,
    )
    assert [item.pid for item in found] == [1001]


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
        [(5151, ["circusd", "--token=SECRET_CIRCUSD", str(tmp_path / "circus.ini")])],
        outcome=ReapOutcome(survivors=[], unconfirmed=[SimpleNamespace(pid=5151)]),  # type: ignore[list-item]
    )
    assert circusd_msg is not None
    assert "SECRET_CIRCUSD" not in circusd_msg
    assert "AI-CLI-" not in circusd_msg
    assert "reap incomplete" in circusd_msg
    assert "unconfirmed (access denied during reap): 5151" in circusd_msg


def test_given_leaked_parent_supervising_nested_pytest_controller_and_worker_when_reaping_then_both_survive(
    tmp_path: Path,
) -> None:
    """reap_surviving_pytest_processes spares a nested pytest controller and execnet-shaped worker carrying the marker."""
    isolated_run_id = f"aipt-descendant-{os.getpid()}-{id(tmp_path)}"
    owned_env = dict(os.environ)
    owned_env[suite_conftest._PYTEST_RUN_MARKER_ENV] = isolated_run_id

    parent_script = textwrap.dedent("""\
        import os, subprocess, sys, time
        worker = subprocess.Popen(
            [sys.executable, "-u", "-c", "import sys;exec(eval(sys.stdin.readline()))"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert worker.stdin is not None
        worker.stdin.write(b"'import time; time.sleep(60)'\\n")
        worker.stdin.flush()
        nested = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            env={**os.environ, "AI_CLI_PYTEST_RUN_ID": "aipt-nested-other-run"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print(f"{worker.pid} {nested.pid}", flush=True)
        time.sleep(60)
    """)
    leaked = spawn_owned(
        [sys.executable, "-c", parent_script],
        cwd=str(tmp_path),
        env=owned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    worker_pid = 0
    nested_pid = 0
    try:
        assert leaked.stdout is not None
        worker_pid, nested_pid = map(int, leaked.stdout.readline().strip().split())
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
        assert psutil.pid_exists(worker_pid) and psutil.Process(worker_pid).is_running()
        assert psutil.pid_exists(nested_pid) and psutil.Process(nested_pid).is_running()
    finally:
        reap(leaked)
        for pid in (worker_pid, nested_pid):
            if pid:
                reap_pid_tree(pid)


def test_given_replaced_pid_identity_when_reaping_leaked_processes_or_circusd_then_replacement_is_not_signalled() -> (
    None
):
    """Identity-pinned Process handles in both sweeps refuse to signal a reused PID with a different create_time."""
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
        assert replacement.poll() is None, "process sweep must not signal a reused PID"

        circusd_leak = suite_conftest.CircusdLeak(
            replacement.pid,
            ["circusd", "--daemon"],
            create_time=stale_time,
            process=stale_handle,
        )
        suite_conftest.reap_surviving_pytest_circusd([circusd_leak])
        assert replacement.poll() is None, "circusd sweep must not signal a reused PID"
    finally:
        reap(replacement)


def test_given_crashed_worker_state_root_with_circusd_and_corrupt_root_file_when_sweeping_then_finds_circusd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Controller sweep tolerates corrupt .root files and covers worker state roots for circusd too."""
    roots_dir = tmp_path / "worker-roots"
    roots_dir.mkdir()
    worker_state = tmp_path / "ai-state-gw0"
    worker_state.mkdir()
    (roots_dir / "gw0.root").write_text(str(worker_state), encoding="utf-8")
    (roots_dir / "corrupt.root").write_bytes(b"\xff\xfe\x00invalid-utf8")

    monkeypatch.setattr(suite_conftest, "_WORKER_ROOTS_DIR", roots_dir)
    monkeypatch.setattr(suite_conftest, "_worker_state_roots", [])
    sweep_roots = suite_conftest._session_sweep_roots(SimpleNamespace())
    assert suite_conftest._normalize_guard_path(worker_state) in sweep_roots

    found = suite_conftest.find_surviving_pytest_circusd(
        sweep_roots,
        processes=[
            {
                "pid": 6161,
                "cmdline": ["circusd", "--daemon", str(worker_state / "circus.ini")],
                "create_time": 1005.0,
            }
        ],
    )
    assert [pid for pid, _cmdline in found] == [6161]


def test_given_unwritable_worker_roots_dir_when_configuring_worker_identity_then_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that cannot register its state root must raise before tests run."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.setattr(suite_conftest, "_SESSION_RUN_ID", suite_conftest._SESSION_RUN_ID)
    monkeypatch.setenv(suite_conftest._PYTEST_RUN_MARKER_ENV, os.environ.get(suite_conftest._PYTEST_RUN_MARKER_ENV, ""))
    worker_config = SimpleNamespace(
        workerinput={
            "workerid": "gw0",
            "ai_cli_run_id": "aipt-run-1",
            "ai_cli_worker_roots_dir": str(blocker),
        }
    )
    with pytest.raises(OSError):
        suite_conftest._configure_run_identity(worker_config)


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


@pytest.mark.skipif(not sys.platform.startswith("linux") or not hasattr(os, "fork"), reason="Linux fork-only test")
def test_given_linux_fork_only_child_without_exec_when_sweeping_then_detected_and_reaped(
    tmp_path: Path,
) -> None:
    """A Linux fork-without-exec direct child whose /proc environ lacks the marker is still detected and reaped."""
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
    ("fail_on", "failure"),
    [
        ("kill-server", subprocess.TimeoutExpired(["tmux"], 30)),
        ("kill-server", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")),
        ("display-message", subprocess.TimeoutExpired(["tmux"], 30)),
        ("display-message", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")),
        ("children-denied", None),
    ],
)
def test_given_tmux_teardown_failure_when_psmux_teardown_runs_then_still_reaps_server_and_stragglers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_on: str, failure: Exception | None
) -> None:
    """Timeout, decode, or child-enumeration failures in psmux teardown must never skip reaping."""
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

        if fail_on == "children-denied":
            real_children = psutil.Process.children

            def denying_children(self: psutil.Process, recursive: bool = False):
                if self.pid == server_proc.pid:
                    raise psutil.AccessDenied(server_proc.pid)
                return real_children(self, recursive=recursive)

            monkeypatch.setattr(psutil.Process, "children", denying_children)

        def fake_tmux(*args: str):
            verb = args[0] if args else ""
            if verb == fail_on and failure is not None:
                raise failure
            if verb == "display-message":
                return SimpleNamespace(returncode=0, stdout=f"{server_proc.pid}\n")
            return SimpleNamespace(returncode=0, stdout="")

        _teardown_psmux_session(fake_tmux, tmp_path)
        straggler.wait(timeout=10)
        assert _pid_is_gone(straggler.pid)
        if fail_on != "display-message":
            server_proc.wait(timeout=10)
            assert _pid_is_gone(server_proc.pid)
    finally:
        reap(server_proc)
        reap(straggler)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL worker-crash regression uses POSIX signals")
def test_given_crashed_xdist_worker_leaving_helper_in_state_root_when_controller_ends_then_reaps_and_fails(
    tmp_path: Path,
) -> None:
    """Real xdist worker crash: pre-registered state root still lets the controller reap and fail."""
    pid_file = tmp_path / "leaked.json"
    inner = tmp_path / "test_worker_crash.py"
    inner.write_text(
        textwrap.dedent(f"""\
            import json, os, signal, subprocess, sys
            from pathlib import Path
            import psutil
            from tests import conftest as suite_conftest

            def test_crash_after_spawning_helper():
                helper = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(120)"],
                    cwd=str(suite_conftest._SESSION_STATE_ROOT),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                create_time = float(psutil.Process(helper.pid).create_time())
                Path({str(pid_file)!r}).write_text(
                    json.dumps({{"pid": helper.pid, "create_time": create_time}}),
                    encoding="utf-8",
                )
                os.kill(os.getpid(), signal.SIGKILL)
        """),
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(TESTS_DIR), str(Path.cwd() / "src")))}
    try:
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
        record = json.loads(pid_file.read_text(encoding="utf-8"))
        leaked_pid = int(record["pid"])
        assert result.returncode != 0
        assert _pid_is_gone(leaked_pid, timeout=10.0), (
            f"controller did not reap crashed worker's leaked pid {leaked_pid}:\n{result.stdout}\n{result.stderr}"
        )
        assert "leaked pytest-tree processes" in result.stdout
    finally:
        if pid_file.exists():
            record = json.loads(pid_file.read_text(encoding="utf-8"))
            pid, ctime = int(record["pid"]), float(record["create_time"])
            try:
                handle = psutil.Process(pid)
                reap_verified_processes([handle], expected_create_times={pid: ctime})
            except (psutil.Error, OSError):
                pass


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
