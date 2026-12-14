"""Regression coverage for session-finish process-tree leak sweeps and private tmux socket ownership."""

from __future__ import annotations

import ast
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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

PathExpr = tuple[str, tuple[str, ...]]

_PARENT_WITH_CHILD = (
    "import subprocess, sys, time\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(kid.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def _pid_is_gone(pid: int, timeout: float = 10.0, *, create_time: float | None = None) -> bool:
    """Return True once *pid* is no longer running, is a zombie, or now names a process other than *create_time*'s."""
    deadline = monotonic() + timeout
    while True:
        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return True
            if create_time is not None and float(proc.create_time()) != create_time:
                return True
        except psutil.NoSuchProcess:
            return True
        if monotonic() >= deadline:
            return False
        sleep(0.05)


def _read_published_json(path: Path, deadline: float) -> dict:
    """Parse the JSON a child published at *path*, retrying while Windows briefly denies the fresh file."""
    while True:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:
            if monotonic() >= deadline:
                raise
            sleep(0.05)


def _has_string_constant(node: ast.AST, value: str) -> bool:
    return any(isinstance(child, ast.Constant) and child.value == value for child in ast.walk(node))


def _call_name(call: ast.Call) -> str | None:
    return getattr(call.func, "attr", None) or getattr(call.func, "id", None)


def _append_path_segment(base: PathExpr, seg_node: ast.AST) -> PathExpr | None:
    """Append one AST path segment to *base*, normalizing ``..`` and rejecting absolute operands."""
    parts = list(base[1])
    if isinstance(seg_node, ast.Constant) and isinstance(seg_node.value, str):
        raw = seg_node.value
        is_windows = os.name == "nt"
        if raw.startswith("/") or (is_windows and (raw.startswith("\\") or (len(raw) >= 2 and raw[1] == ":"))):
            return None
        pieces = re.split(r"[/\\]", raw) if is_windows else raw.split("/")
        for piece in pieces:
            if not piece or piece == ".":
                continue
            if piece == "..":
                if not parts:
                    return None
                parts.pop()
            else:
                parts.append(piece)
        return (base[0], tuple(parts))
    if isinstance(seg_node, ast.Name):
        return (base[0], (*parts, f"${seg_node.id}"))
    return (base[0], (*parts, "*"))


def _resolve_path_expr(node: ast.AST, path_env: dict[str, PathExpr]) -> PathExpr | None:
    """Resolve an AST path expression to ``(root_var, (segments...))`` when rooted in a variable."""
    if isinstance(node, ast.Name):
        return path_env.get(node.id, (node.id, ()))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _resolve_path_expr(node.left, path_env)
        if left is None:
            return None
        return _append_path_segment(left, node.right)
    if isinstance(node, ast.Attribute):
        base = _resolve_path_expr(node.value, path_env)
        if base is None:
            return None
        if node.attr == "parent":
            return (base[0], base[1][:-1]) if base[1] else None
        return (base[0], (*base[1], f".{node.attr}"))
    if isinstance(node, ast.Subscript):
        base = _resolve_path_expr(node.value, path_env)
        return (base[0], (*base[1], "[]")) if base is not None else None
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name in {"str", "Path", "fspath"} and node.args:
            return _resolve_path_expr(node.args[0], path_env)
        if name == "with_name" and isinstance(node.func, ast.Attribute) and node.args:
            base = _resolve_path_expr(node.func.value, path_env)
            if base is None:
                return None
            parent: PathExpr = (base[0], base[1][:-1] if base[1] else ())
            return _append_path_segment(parent, node.args[0])
        if name == "joinpath" and isinstance(node.func, ast.Attribute):
            current = _resolve_path_expr(node.func.value, path_env)
            for arg in node.args:
                if current is None:
                    return None
                current = _append_path_segment(current, arg)
            return current
        if name == "join" and node.args:
            current = _resolve_path_expr(node.args[0], path_env)
            for arg in node.args[1:]:
                if current is None:
                    return None
                current = _append_path_segment(current, arg)
            return current
    return None


def _expr_covered_by(candidate: PathExpr | None, watched: set[PathExpr]) -> bool:
    """Return True if *candidate* equals or sits beneath any watched directory expression."""
    if candidate is None:
        return False
    c_base, c_parts = candidate
    for w_base, w_parts in watched:
        if c_base == w_base and len(c_parts) >= len(w_parts) and c_parts[: len(w_parts)] == w_parts:
            return True
    return False


def _collect_path_env(fn: ast.AST) -> dict[str, PathExpr]:
    """Resolve local variable assignments into canonical path expressions inside *fn*."""
    path_env: dict[str, PathExpr] = {}
    for _ in range(6):
        changed = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                resolved = _resolve_path_expr(node.value, path_env)
                if resolved is None:
                    continue
                for target in node.targets:
                    if isinstance(target, ast.Name) and path_env.get(target.id) != resolved:
                        if target.id == resolved[0] and resolved[1]:
                            continue
                        path_env[target.id] = resolved
                        changed = True
            elif isinstance(node, ast.With):
                for item in node.items:
                    if (
                        isinstance(item.context_expr, ast.Call)
                        and _call_name(item.context_expr) == "watch_tmux_directory"
                        and isinstance(item.optional_vars, ast.Name)
                        and item.context_expr.args
                    ):
                        resolved = _resolve_path_expr(item.context_expr.args[0], path_env)
                        if resolved is not None and path_env.get(item.optional_vars.id) != resolved:
                            path_env[item.optional_vars.id] = resolved
                            changed = True
        if not changed:
            break
    return path_env


def _watched_dir_exprs_from_with(stmt: ast.With, path_env: dict[str, PathExpr]) -> set[PathExpr]:
    watched: set[PathExpr] = set()
    for item in stmt.items:
        if isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) == "watch_tmux_directory":
            for arg in item.context_expr.args:
                resolved = _resolve_path_expr(arg, path_env)
                if resolved is not None:
                    watched.add(resolved)
            for kw in item.context_expr.keywords:
                resolved = _resolve_path_expr(kw.value, path_env)
                if resolved is not None:
                    watched.add(resolved)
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


def _extract_socket_exprs_from_argv(
    argv_node: ast.AST,
    argv_bindings: dict[str, list[ast.AST]],
    path_env: dict[str, PathExpr],
) -> list[PathExpr]:
    """Return resolved socket path expressions passed after ``'-S'`` (or via an unpacked prefix)."""
    exprs: list[PathExpr] = []
    for resolved in _resolve_argv_nodes(argv_node, argv_bindings):
        if isinstance(resolved, (ast.List, ast.Tuple)):
            elts = resolved.elts
            for index, elt in enumerate(elts):
                if isinstance(elt, ast.Constant) and elt.value == "-S" and index + 1 < len(elts):
                    expr = _resolve_path_expr(elts[index + 1], path_env)
                    if expr is not None:
                        exprs.append(expr)
                elif isinstance(elt, ast.Starred) and isinstance(elt.value, ast.Name):
                    if elt.value.id in argv_bindings:
                        exprs.extend(_extract_socket_exprs_from_argv(elt.value, argv_bindings, path_env))
                    else:
                        expr = _resolve_path_expr(elt.value, path_env)
                        if expr is not None:
                            exprs.append(expr)
        else:
            expr = _resolve_path_expr(resolved, path_env)
            if expr is not None:
                exprs.append(expr)
    return exprs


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
    path_env: dict[str, PathExpr],
) -> dict[str, list[PathExpr]]:
    """Map nested wrapper names inside *fn* to the socket expressions their ``-S`` uses."""
    wrappers: dict[str, list[PathExpr]] = {}
    for stmt in fn.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(stmt):
                if (
                    isinstance(node, ast.Call)
                    and _is_subprocess_call(node, subprocess_aliases)
                    and node.args
                    and _has_string_constant(node.args[0], "-S")
                ):
                    wrappers[stmt.name] = _extract_socket_exprs_from_argv(node.args[0], argv_bindings, path_env)
                    break
    return wrappers


def _find_unguarded_launches_in_block(
    stmts: list[ast.stmt],
    *,
    watched_exprs: set[PathExpr],
    path_env: dict[str, PathExpr],
    launcher_helpers: set[str],
    local_tmux_wrappers: dict[str, list[PathExpr]],
    subprocess_aliases: set[str],
    argv_bindings: dict[str, list[ast.AST]],
) -> bool:
    """Return True if any private tmux launch call in *stmts* does not use a socket bound to an active owner."""
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.With):
            watched = _watched_dir_exprs_from_with(stmt, path_env)
            if _find_unguarded_launches_in_block(
                stmt.body,
                watched_exprs=watched_exprs | watched,
                path_env=path_env,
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
                    watched_exprs=watched_exprs,
                    path_env=path_env,
                    launcher_helpers=launcher_helpers,
                    local_tmux_wrappers=local_tmux_wrappers,
                    subprocess_aliases=subprocess_aliases,
                    argv_bindings=argv_bindings,
                ):
                    return True
            for handler in stmt.handlers:
                if _find_unguarded_launches_in_block(
                    handler.body,
                    watched_exprs=watched_exprs,
                    path_env=path_env,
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
                    watched_exprs=watched_exprs,
                    path_env=path_env,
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
                sock_exprs = _extract_socket_exprs_from_argv(node.args[0], argv_bindings, path_env)
                if any(_expr_covered_by(expr, watched_exprs) for expr in sock_exprs):
                    continue
                return True
            name = _call_name(node)
            if name in local_tmux_wrappers and _has_string_constant(node, "new-session"):
                if any(_expr_covered_by(expr, watched_exprs) for expr in local_tmux_wrappers[name]):
                    continue
                return True
            if name in launcher_helpers:
                arg_exprs = [_resolve_path_expr(arg, path_env) for arg in node.args] + [
                    _resolve_path_expr(kw.value, path_env) for kw in node.keywords
                ]
                if any(_expr_covered_by(expr, watched_exprs) for expr in arg_exprs):
                    continue
                return True
    return False


def _enters_watch_directly(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True if *fn*'s own body (excluding nested defs) enters ``with watch_tmux_directory(...)``."""
    path_env = _collect_path_env(fn)

    def _walk_stmts(stmts: list[ast.stmt]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(stmt, ast.With) and _watched_dir_exprs_from_with(stmt, path_env):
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
            seed_exprs: set[PathExpr] = {(name, ()) for name in (params & guarded_fixtures)}
            path_env = _collect_path_env(fn)
            subprocess_aliases = _collect_subprocess_aliases(fn)
            argv_bindings = _collect_local_argv_bindings(fn)
            wrappers = _local_private_tmux_wrappers(fn, subprocess_aliases, argv_bindings, path_env)
            if _find_unguarded_launches_in_block(
                fn.body,
                watched_exprs=seed_exprs,
                path_env=path_env,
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
    """AST guard binds directory expressions to active owners and catches sibling subdirs, aliases, and argv vars."""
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

            def test_guarded_subdir_direct(tmp_path):
                with watch_tmux_directory(tmp_path / "watched"):
                    subprocess.run(["tmux", "-S", str(tmp_path / "watched" / "sock"), "new-session", "-d", "-s", "ok3"])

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

            def test_watcher_on_sibling_subdir_flagged(tmp_path):
                with watch_tmux_directory(tmp_path / "watched"):
                    subprocess.run(["tmux", "-S", str(tmp_path / "unwatched" / "sock"), "new-session", "-d", "-s", "bad8"])

            def test_watcher_parent_traversal_escape_flagged(tmp_path):
                with watch_tmux_directory(tmp_path / "watched"):
                    subprocess.run(["tmux", "-S", str(tmp_path / "watched" / ".." / "sock"), "new-session", "-d", "-s", "bad9"])

            def test_watcher_absolute_operand_escape_flagged(tmp_path):
                with watch_tmux_directory(tmp_path / "watched"):
                    subprocess.run(["tmux", "-S", str(tmp_path / "watched" / "/tmp/evil.sock"), "new-session", "-d", "-s", "bad10"])

            def test_watcher_parent_attribute_escape_flagged(tmp_path):
                with watch_tmux_directory(tmp_path):
                    subprocess.run(["tmux", "-S", str(tmp_path.parent / "outside.sock"), "new-session", "-d", "-s", "bad11"])

            def test_watcher_posix_backslash_filename_flagged(tmp_path):
                with watch_tmux_directory(tmp_path / "watched"):
                    subprocess.run(["tmux", "-S", str(tmp_path / "watched\\\\sock"), "new-session", "-d", "-s", "bad12"])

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
    expected = [
        "test_planted_cases.py:test_unused_guarded_fixture_still_flagged",
        "test_planted_cases.py:test_dead_nested_watcher_still_flagged",
        "test_planted_cases.py:test_unguarded_helper_launch_flagged",
        "test_planted_cases.py:test_watcher_on_wrong_dir_flagged",
        "test_planted_cases.py:test_watcher_on_sibling_subdir_flagged",
        "test_planted_cases.py:test_watcher_parent_traversal_escape_flagged",
        "test_planted_cases.py:test_watcher_absolute_operand_escape_flagged",
        "test_planted_cases.py:test_watcher_parent_attribute_escape_flagged",
    ]
    if os.name != "nt":
        expected.append("test_planted_cases.py:test_watcher_posix_backslash_filename_flagged")
    expected.extend(
        [
            "test_planted_cases.py:test_aliased_subprocess_run_flagged",
            "test_planted_cases.py:test_separate_argv_variable_flagged",
            "test_planted_cases.py:TestClassLaunches.test_unguarded_method_flagged",
        ]
    )
    assert _unguarded_private_tmux_functions(tmp_path) == expected


def test_given_execnet_worker_and_fork_edge_cases_when_scanning_then_exempts_runners_and_rejects_foreign_markers(
    tmp_path: Path,
) -> None:
    """Runner classifier parses interpreter options, matches exact execnet bootstrap, and rejects clean re-execs."""
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-u", "-c", "import sys;exec(eval(sys.stdin.readline()))"]
    )
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-u", "-B", "-c", "import sys;exec(eval(sys.stdin.readline()))"]
    )
    assert suite_conftest._cmdline_is_pytest_runner([sys.executable, "-X", "dev", "-m", "pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner([sys.executable, "-m", "pytest.__main__", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner([sys.executable, "--", "/venv/bin/pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner([sys.executable, "-c", "import pytest; pytest.main(['-q'])"])
    assert suite_conftest._cmdline_is_pytest_runner(["uv", "run", "pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner(["uv", "run", "--no-sync", sys.executable, "-m", "pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner(["uvx", "pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner([sys.executable, "-m", "coverage", "run", "-m", "pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner([sys.executable, "/venv/bin/coverage", "run", "-m", "pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-X", "/venv/bin/coverage", "/venv/bin/coverage", "run", "-m", "pytest", "-q"]
    )
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-X", "-mcoverage", "-m", "coverage", "run", "-m", "pytest", "-q"]
    )
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-W", "coverage", "-m", "coverage", "run", "-m", "pytest", "-q"]
    )
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "--", "/venv/bin/coverage", "run", "-m", "pytest", "-q"]
    )
    assert not suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-X", "/venv/bin/coverage", "/venv/bin/coverage", "run", "script.py"]
    )
    assert suite_conftest._cmdline_is_pytest_runner(["coverage", "run", "--branch", "-m", "pytest", "-q"])
    assert suite_conftest._cmdline_is_pytest_runner(["coverage", "run", "-m", "--rcfile", "cover.ini", "pytest", "-q"])
    assert not suite_conftest._cmdline_is_pytest_runner([sys.executable, "-m", "coverage", "run", "script.py"])
    assert not suite_conftest._cmdline_is_pytest_runner(["coverage", "run", "./uv", "run", "pytest"])
    assert not suite_conftest._cmdline_is_pytest_runner(
        ["uv", "run", sys.executable, "-c", "import time; time.sleep(60)"]
    )
    assert not suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-c", "import time; s = 'pytest.main()'; time.sleep(60)"]
    )
    assert suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-c", "x = 1\n" * 1000 + "import pytest; pytest.main(['-q'])"]
    )
    assert not suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-c", "x = 1\n" * 60000 + "import pytest; pytest.main(['-q'])"]
    )
    assert not suite_conftest._cmdline_is_pytest_runner([sys.executable, "-c", "import pytest\x00; pytest.main()"])
    assert not suite_conftest._cmdline_is_pytest_runner([sys.executable, "-c", "(" * 1000 + ")" * 1000])
    assert not suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-c", "import time; x = 'execnet'; time.sleep(60)"]
    )
    assert not suite_conftest._cmdline_is_pytest_runner(
        [sys.executable, "-c", "import time; # import sys;exec(eval(sys.stdin.readline()))\ntime.sleep(60)"]
    )
    session_root = tmp_path / "ai-state-this-run"
    basetemp = tmp_path / "pytest-42"
    session_root.mkdir()
    basetemp.mkdir()

    run_id = "aipt-test-run-abc123"
    owned_env = {suite_conftest._PYTEST_RUN_MARKER_ENV: run_id}
    other_env = {suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-other-run-999"}
    own_argv = [sys.executable, "-m", "pytest", "-q"]
    own_env = {"PATH": "/usr/bin", "HOME": str(session_root)}

    fake_processes = [
        {
            "pid": 9001001,
            "cmdline": ["bash", str(basetemp / "popen-gw0" / "c-session-1.sh")],
            "cwd": str(tmp_path),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 9001002,
            "cmdline": [sys.executable, "-u", "-c", "import sys;exec(eval(sys.stdin.readline()))"],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 9001003,
            "cmdline": [sys.executable, "-X", "dev", "-m", "pytest", "-q"],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 9001004,
            "cmdline": [sys.executable, "-c", "import time; x = 'execnet'; time.sleep(60)"],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
        },
        {
            "pid": 9002001,
            "cmdline": own_argv,
            "own_cmdline": own_argv,
            "own_environ": own_env,
            "cwd": str(basetemp),
            "ppid": 9999999,
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": own_env,
        },
        {
            "pid": 9002002,
            "cmdline": own_argv,
            "own_cmdline": own_argv,
            "own_environ": own_env,
            "cwd": str(basetemp),
            "ppid": os.getpid(),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": other_env,
        },
        {
            "pid": 9002003,
            "cmdline": own_argv,
            "own_cmdline": own_argv,
            "own_environ": own_env,
            "cwd": str(basetemp),
            "ppid": os.getpid(),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": {},
        },
        {
            "pid": 9002004,
            "cmdline": own_argv,
            "own_cmdline": own_argv,
            "own_environ": own_env,
            "fork_sentinel": False,
            "cwd": str(basetemp),
            "ppid": os.getpid(),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": own_env,
        },
        {
            "pid": 9002005,
            "cmdline": [sys.executable, "-c", "import time; time.sleep(60)"],
            "cwd": str(basetemp),
            "status": psutil.STATUS_RUNNING,
            "create_time": 1005.0,
            "environ": owned_env,
            "ancestor_cmdlines": [[sys.executable, "-m", "pytest.__main__", "-q"]],
        },
    ]

    found = suite_conftest.find_surviving_pytest_processes(
        (str(session_root), str(basetemp)),
        run_id=run_id,
        min_create_time=1000.0,
        processes=fake_processes,
    )
    assert [item.pid for item in found] == [9001001, 9001004]

    worker_found = suite_conftest.find_surviving_pytest_processes(
        (str(session_root), str(basetemp)),
        run_id=run_id,
        min_create_time=1000.0,
        only_descendants_of_self=True,
        processes=[
            {
                "pid": 9003001,
                "cmdline": ["bash", str(basetemp / "sibling.sh")],
                "cwd": str(basetemp),
                "ppid": 9999999,
                "ancestor_pids": [9999999],
                "status": psutil.STATUS_RUNNING,
                "create_time": 1005.0,
                "environ": owned_env,
            },
            {
                "pid": 9003002,
                "cmdline": ["bash", str(basetemp / "mine.sh")],
                "cwd": str(basetemp),
                "ppid": os.getpid(),
                "ancestor_pids": [os.getpid()],
                "status": psutil.STATUS_RUNNING,
                "create_time": 1005.0,
                "environ": owned_env,
            },
        ],
    )
    assert [item.pid for item in worker_found] == [9003002]

    circusd_found = suite_conftest.find_surviving_pytest_circusd(
        (str(session_root), str(basetemp)),
        run_id=run_id,
        processes=[
            {
                "pid": 9004001,
                "cmdline": ["circusd", str(session_root / "circus.ini")],
                "environ": owned_env,
                "ancestor_cmdlines": [["uv", "run", "pytest", "-q"]],
            },
            {
                "pid": 9004002,
                "cmdline": ["circusd", str(session_root / "circus.ini")],
                "environ": owned_env,
                "ancestor_cmdlines": [],
            },
        ],
    )
    assert [pid for pid, _cmdline in circusd_found] == [9004002]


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
        child_ct = float(psutil.Process(child_pid).create_time())

        suite_conftest._run_sessionfinish_guards(session)
        leaked.wait(timeout=10)
        assert _pid_is_gone(leaked.pid)
        assert _pid_is_gone(child_pid, create_time=child_ct)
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


def test_given_spawned_parent_whose_environ_read_fails_when_sessionfinish_runs_then_reports_and_reaps_it_with_its_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spawned parent the scan cannot read is still named and reaped when its child matched."""
    leak_dir = tmp_path / "leaked-work"
    leak_dir.mkdir()
    isolated_run_id = f"aipt-isolated-{os.getpid()}-{id(tmp_path)}"
    owned_env = dict(os.environ)
    owned_env[suite_conftest._PYTEST_RUN_MARKER_ENV] = isolated_run_id
    leaked = spawn_owned(
        [sys.executable, "-c", _PARENT_WITH_CHILD],
        cwd=str(leak_dir),
        env=owned_env,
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
    real_environ = psutil.Process.environ

    def environ_denied_for_spawned_parent(self: psutil.Process) -> dict[str, str]:
        if self.pid == leaked.pid:
            raise psutil.AccessDenied(self.pid)
        return real_environ(self)

    child_pid = 0
    try:
        assert leaked.stdout is not None
        child_pid = int(leaked.stdout.readline().strip())
        leaked.stdout.close()
        child_ct = float(psutil.Process(child_pid).create_time())
        monkeypatch.setattr(psutil.Process, "environ", environ_denied_for_spawned_parent)

        suite_conftest._run_sessionfinish_guards(session)
        monkeypatch.setattr(psutil.Process, "environ", real_environ)

        assert _pid_is_gone(leaked.pid)
        assert _pid_is_gone(child_pid, create_time=child_ct)
        leaked.wait(timeout=10)
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
        message = reporter.write_line.call_args.args[0]
        assert f"pid {leaked.pid}: python (matched via parent of a leaked process)" in message
        assert f"pid {child_pid}: python (matched via cwd)" in message
    finally:
        reap(leaked)


def test_given_excluded_spawned_parent_whose_environ_read_fails_when_scanning_then_reports_only_its_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent the caller excluded is never added back as the parent of a leaked process."""
    leak_dir = tmp_path / "leaked-work"
    leak_dir.mkdir()
    isolated_run_id = f"aipt-isolated-{os.getpid()}-{id(tmp_path)}"
    owned_env = dict(os.environ)
    owned_env[suite_conftest._PYTEST_RUN_MARKER_ENV] = isolated_run_id
    leaked = spawn_owned(
        [sys.executable, "-c", _PARENT_WITH_CHILD],
        cwd=str(leak_dir),
        env=owned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    real_environ = psutil.Process.environ

    def environ_denied_for_spawned_parent(self: psutil.Process) -> dict[str, str]:
        if self.pid == leaked.pid:
            raise psutil.AccessDenied(self.pid)
        return real_environ(self)

    try:
        assert leaked.stdout is not None
        child_pid = int(leaked.stdout.readline().strip())
        leaked.stdout.close()
        monkeypatch.setattr(psutil.Process, "environ", environ_denied_for_spawned_parent)

        found = suite_conftest.find_surviving_pytest_processes(
            (str(leak_dir),), run_id=isolated_run_id, exclude_pids={leaked.pid}
        )
        monkeypatch.setattr(psutil.Process, "environ", real_environ)

        found_pids = {leak.pid for leak in found}
        assert child_pid in found_pids
        assert leaked.pid not in found_pids
    finally:
        reap(leaked)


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
                "pid": 9004242,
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
    unconfirmed_handle = SimpleNamespace(pid=9004242)
    msg = suite_conftest.process_leak_failure_message(
        found,
        outcome=ReapOutcome(survivors=[], unconfirmed=[unconfirmed_handle]),  # type: ignore[list-item]
    )
    assert msg is not None
    assert "SECRET_ARGV0_TOKEN" not in msg
    assert "SECRET_ARG1" not in msg
    assert "reap incomplete" in msg
    assert "unconfirmed (access denied during reap): 9004242" in msg

    circusd_msg = suite_conftest.circusd_leak_failure_message(
        [(5151, ["circusd", "--token=SECRET_CIRCUSD", str(tmp_path / "circus.ini")])],
        outcome=ReapOutcome(survivors=[], unconfirmed=[SimpleNamespace(pid=5151)]),  # type: ignore[list-item]
    )
    assert circusd_msg is not None
    assert "SECRET_CIRCUSD" not in circusd_msg
    assert re.search(r"\b[A-Z]{2,}-[A-Z0-9-]+\b", circusd_msg) is None
    assert "reap incomplete" in circusd_msg
    assert "unconfirmed (access denied during reap): 5151" in circusd_msg


def test_given_leaked_parent_supervising_nested_pytest_controller_and_worker_when_reaping_then_both_survive(
    tmp_path: Path,
) -> None:
    """Real discovery + reap finds the leaked parent while sparing nested controller, xdist worker, and its helper."""
    isolated_run_id = f"aipt-descendant-{os.getpid()}-{id(tmp_path)}"
    owned_env = {**os.environ, suite_conftest._PYTEST_RUN_MARKER_ENV: isolated_run_id}
    worker_ready = tmp_path / "worker_ready.json"
    nested_test = tmp_path / "test_nested_sleeper.py"
    nested_test.write_text(
        textwrap.dedent(f"""\
            import json, os, subprocess, sys, time
            from pathlib import Path
            import psutil

            def test_hold_worker_open():
                pid = os.getpid()
                helper = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    cwd={str(tmp_path)!r},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                ready = Path({str(worker_ready)!r})
                partial = ready.with_name(ready.name + ".partial")
                partial.write_text(
                    json.dumps(
                        {{
                            "pid": pid,
                            "create_time": float(psutil.Process(pid).create_time()),
                            "helper_pid": helper.pid,
                            "helper_ct": float(psutil.Process(helper.pid).create_time()),
                        }}
                    ),
                    encoding="utf-8",
                )
                os.replace(partial, ready)
                time.sleep(60)
        """),
        encoding="utf-8",
    )
    parent_script = tmp_path / "leaked_parent.py"
    parent_script.write_text(
        textwrap.dedent(f"""\
            import json, os, subprocess, sys, time
            from pathlib import Path
            import psutil

            ctrl = subprocess.Popen(
                [
                    sys.executable,
                    "-X",
                    "dev",
                    "-m",
                    "pytest",
                    "--noconftest",
                    "-p",
                    "no:cacheprovider",
                    "-o",
                    "addopts=",
                    "-n",
                    "1",
                    "-q",
                    {str(nested_test)!r},
                ],
                cwd={str(tmp_path)!r},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            ctrl_ct = float(psutil.Process(ctrl.pid).create_time())
            ready = Path({str(worker_ready)!r})
            deadline = time.monotonic() + 30.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.exists(), "nested xdist worker did not start"
            while True:
                try:
                    worker = json.loads(ready.read_text(encoding="utf-8"))
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            print(
                json.dumps(
                    {{
                        "actual_pid": os.getpid(),
                        "actual_ct": float(psutil.Process(os.getpid()).create_time()),
                        "ctrl_pid": ctrl.pid,
                        "ctrl_ct": ctrl_ct,
                        "worker_pid": int(worker["pid"]),
                        "worker_ct": float(worker["create_time"]),
                        "helper_pid": int(worker["helper_pid"]),
                        "helper_ct": float(worker["helper_ct"]),
                    }}
                ),
                flush=True,
            )
            time.sleep(60)
        """),
        encoding="utf-8",
    )
    leaked = spawn_owned(
        [sys.executable, str(parent_script)],
        cwd=str(tmp_path),
        env=owned_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    pinned_handles: list[psutil.Process] = []
    pinned_times: dict[int, float] = {}
    actual_parent_handle: psutil.Process | None = None
    actual_parent_ct = 0.0
    try:
        assert leaked.stdout is not None
        line = leaked.stdout.readline().strip()
        leaked.stdout.close()
        assert line, leaked.stderr.read() if leaked.stderr else "no output from parent"
        info = json.loads(line)
        actual_parent_pid, actual_parent_ct = int(info["actual_pid"]), float(info["actual_ct"])
        actual_parent_handle = psutil.Process(actual_parent_pid)
        ctrl_pid, ctrl_ct = int(info["ctrl_pid"]), float(info["ctrl_ct"])
        worker_pid, worker_ct = int(info["worker_pid"]), float(info["worker_ct"])
        helper_pid, helper_ct = int(info["helper_pid"]), float(info["helper_ct"])
        ctrl_handle = psutil.Process(ctrl_pid)
        worker_handle = psutil.Process(worker_pid)
        helper_handle = psutil.Process(helper_pid)
        pinned_handles = [ctrl_handle, worker_handle, helper_handle]
        pinned_times = {ctrl_pid: ctrl_ct, worker_pid: worker_ct, helper_pid: helper_ct}

        found = suite_conftest.find_surviving_pytest_processes((str(tmp_path),), run_id=isolated_run_id)
        expected_parent_pids = {leaked.pid, actual_parent_pid}
        assert {item.pid for item in found} == expected_parent_pids

        suite_conftest.reap_surviving_pytest_processes(found, run_id=isolated_run_id)
        leaked.wait(timeout=10)
        assert _pid_is_gone(leaked.pid)
        assert _pid_is_gone(actual_parent_pid, create_time=actual_parent_ct)
        assert ctrl_handle.is_running() and ctrl_handle.status() != psutil.STATUS_ZOMBIE
        assert worker_handle.is_running() and worker_handle.status() != psutil.STATUS_ZOMBIE
        assert helper_handle.is_running() and helper_handle.status() != psutil.STATUS_ZOMBIE
    finally:
        reap(leaked)
        if actual_parent_handle is not None and actual_parent_ct > 0.0:
            reap_verified_processes(
                [actual_parent_handle], expected_create_times={actual_parent_handle.pid: actual_parent_ct}
            )
        if pinned_handles:
            reap_verified_processes(pinned_handles, expected_create_times=pinned_times)


def test_given_replaced_pid_identity_when_reaping_leaked_processes_or_circusd_then_replacement_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        monkeypatch.setattr(stale_handle, "_ident", (replacement.pid, stale_time))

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
    """Controller sweep rejects corrupt, NUL-byte, relative, truncated, and non-state .root files while loading valid ones."""
    roots_dir = tmp_path / "worker-roots"
    roots_dir.mkdir()
    worker_state = tmp_path / "ai-state-gw0"
    worker_state.mkdir()
    (roots_dir / "gw0.root").write_text(json.dumps({"root": str(worker_state)}) + "\n", encoding="utf-8")
    (roots_dir / "corrupt-utf8.root").write_bytes(b"\xff\xfeinvalid-utf8\n")
    (roots_dir / "nul-byte.root").write_bytes(b'{"root": "/tmp/ai-state-bad\x00x"}\n')
    (roots_dir / "relative.root").write_text(json.dumps({"root": "ai-state-relative"}) + "\n", encoding="utf-8")
    (roots_dir / "truncated.root").write_text(json.dumps({"root": str(tmp_path / "ai-state-trunc")}), encoding="utf-8")
    (roots_dir / "wrong-prefix.root").write_text(
        json.dumps({"root": str(tmp_path / "not-state")}) + "\n", encoding="utf-8"
    )

    monkeypatch.setattr(suite_conftest, "_WORKER_ROOTS_DIR", roots_dir)
    monkeypatch.setattr(suite_conftest, "_worker_state_roots", [])
    sweep_roots = suite_conftest._session_sweep_roots(SimpleNamespace())
    assert suite_conftest._normalize_guard_path(worker_state) in sweep_roots
    assert suite_conftest._normalize_guard_path(tmp_path / "not-state") not in sweep_roots
    assert suite_conftest._normalize_guard_path(tmp_path / "ai-state-trunc") not in sweep_roots

    found = suite_conftest.find_surviving_pytest_circusd(
        sweep_roots,
        run_id="aipt-crashed-1",
        processes=[
            {
                "pid": 6161,
                "cmdline": ["circusd", "--daemon", str(worker_state / "circus.ini")],
                "create_time": 1005.0,
                "environ": {suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-crashed-1"},
            },
            {
                "pid": 6162,
                "cmdline": ["circusd", "--daemon", str(worker_state / "circus.ini")],
                "create_time": 1005.0,
                "environ": {suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-other-run"},
            },
        ],
    )
    assert [pid for pid, _cmdline in found] == [6161]


def test_given_unwritable_or_missing_worker_roots_metadata_when_configuring_worker_identity_then_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker missing registration metadata or unable to write its root record must raise before tests run."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.setattr(suite_conftest, "_SESSION_RUN_ID", suite_conftest._SESSION_RUN_ID)
    monkeypatch.setenv(suite_conftest._PYTEST_RUN_MARKER_ENV, os.environ.get(suite_conftest._PYTEST_RUN_MARKER_ENV, ""))
    with pytest.raises(RuntimeError, match="registration metadata"):
        suite_conftest._configure_run_identity(SimpleNamespace(workerinput={"workerid": "gw0"}))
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
def test_given_linux_fork_only_child_and_equal_env_reexec_when_sweeping_then_catches_fork_and_rejects_reexec(
    tmp_path: Path,
) -> None:
    """A Linux fork-without-exec direct child is reaped while a same-argv equal-env direct re-exec is rejected."""
    fork_dir = tmp_path / "fork-leak"
    fork_dir.mkdir()
    reexec_record = tmp_path / "reexec_child.json"
    fork_record = tmp_path / "fork_child.json"
    reexec_flag = tmp_path / "reexec.flag"
    script = textwrap.dedent(f"""\
        import json, os, subprocess, sys, time
        from pathlib import Path
        import psutil
        sys.path.insert(0, {str(TESTS_DIR)!r})
        sys.path.insert(0, {str(Path.cwd() / "src")!r})
        import conftest as suite_conftest
        from process_ownership import reap_verified_processes
        fork_dir = {str(fork_dir)!r}
        reexec_flag = Path({str(reexec_flag)!r})
        if reexec_flag.exists():
            time.sleep(60)
            sys.exit(0)
        reexec_flag.write_text("1", encoding="utf-8")
        own_initial_env = dict(psutil.Process(os.getpid()).environ())
        equal_env_reexec = subprocess.Popen(
            list(psutil.Process(os.getpid()).cmdline()),
            cwd=fork_dir,
            env=own_initial_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        reexec_handle = psutil.Process(equal_env_reexec.pid)
        reexec_ct = float(reexec_handle.create_time())
        Path({str(reexec_record)!r}).write_text(
            json.dumps({{"pid": equal_env_reexec.pid, "create_time": reexec_ct}}),
            encoding="utf-8",
        )
        child_pid = 0
        child_ct = 0.0
        child_handle = None
        reaped = False
        try:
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
            child_handle = psutil.Process(child_pid)
            child_ct = float(child_handle.create_time())
            Path({str(fork_record)!r}).write_text(
                json.dumps({{"pid": child_pid, "create_time": child_ct}}),
                encoding="utf-8",
            )
            assert os.read(r_fd, 64) == b"ready\\n"
            os.close(r_fd)
            found = suite_conftest.find_surviving_pytest_processes((fork_dir,))
            assert [item.pid for item in found] == [child_pid], found
            suite_conftest.reap_surviving_pytest_processes(found)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                waited_pid, _ = os.waitpid(child_pid, os.WNOHANG)
                if waited_pid == child_pid:
                    reaped = True
                    break
                time.sleep(0.05)
            assert reaped, "fork-only child did not exit within bounded wait"
            assert equal_env_reexec.poll() is None, "same-argv equal-env re-exec must not be selected"
        finally:
            if not reaped and child_handle is not None and child_ct > 0.0:
                reap_verified_processes([child_handle], expected_create_times={{child_pid: child_ct}})
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        waited_pid, _ = os.waitpid(child_pid, os.WNOHANG)
                    except ChildProcessError:
                        break
                    if waited_pid == child_pid:
                        break
                    time.sleep(0.05)
            reap_verified_processes([reexec_handle], expected_create_times={{equal_env_reexec.pid: reexec_ct}})
            if equal_env_reexec.poll() is None:
                equal_env_reexec.wait(timeout=5)
    """)
    clean_env = {k: v for k, v in os.environ.items() if k != suite_conftest._PYTEST_RUN_MARKER_ENV}
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        for record_path in (fork_record, reexec_record):
            if record_path.exists():
                entry = json.loads(record_path.read_text(encoding="utf-8"))
                pid, ctime = int(entry["pid"]), float(entry["create_time"])
                try:
                    handle = psutil.Process(pid)
                    reap_verified_processes([handle], expected_create_times={pid: ctime})
                except (psutil.Error, OSError):
                    pass


def test_given_wrapper_running_inner_pytest_when_sweeping_then_inner_pytest_is_exempt(tmp_path: Path) -> None:
    """A real wrapper process spawning an inner ``python -m pytest`` in a temp dir must not have the runner selected."""
    run_id = f"aipt-wrapper-{os.getpid()}-{id(tmp_path)}"
    owned_env = {**os.environ, suite_conftest._PYTEST_RUN_MARKER_ENV: run_id}
    inner_ready = tmp_path / "inner_ready.json"
    inner_test = tmp_path / "test_inner_pause.py"
    inner_test.write_text(
        textwrap.dedent(f"""\
            import json, os, time
            from pathlib import Path
            import psutil

            def test_pause():
                pid = os.getpid()
                ready = Path({str(inner_ready)!r})
                partial = ready.with_name(ready.name + ".partial")
                partial.write_text(
                    json.dumps({{"pid": pid, "create_time": float(psutil.Process(pid).create_time())}}),
                    encoding="utf-8",
                )
                os.replace(partial, ready)
                time.sleep(60)
        """),
        encoding="utf-8",
    )
    wrapper_script = tmp_path / "wrapper.py"
    wrapper_script.write_text(
        textwrap.dedent(f"""\
            import json, os, subprocess, sys, time
            from pathlib import Path
            import psutil

            inner = subprocess.Popen(
                [sys.executable, "-m", "pytest", "--noconftest", "-p", "no:cacheprovider", "-o", "addopts=", "-q", {str(inner_test)!r}],
                cwd={str(tmp_path)!r},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            ready = Path({str(inner_ready)!r})
            deadline = time.monotonic() + 30.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.exists()
            while True:
                try:
                    inner_info = json.loads(ready.read_text(encoding="utf-8"))
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            print(
                json.dumps(
                    {{
                        "actual_pid": os.getpid(),
                        "actual_ct": float(psutil.Process(os.getpid()).create_time()),
                        "inner_pid": inner.pid,
                        "inner_ct": float(psutil.Process(inner.pid).create_time()),
                        "inner_actual_pid": int(inner_info["pid"]),
                        "inner_actual_ct": float(inner_info["create_time"]),
                    }}
                ),
                flush=True,
            )
            time.sleep(60)
        """),
        encoding="utf-8",
    )
    wrapper = spawn_owned(
        [sys.executable, str(wrapper_script)],
        cwd=str(tmp_path),
        env=owned_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    cleanup_handles: list[psutil.Process] = []
    cleanup_times: dict[int, float] = {}
    try:
        assert wrapper.stdout is not None
        line = wrapper.stdout.readline().strip()
        wrapper.stdout.close()
        assert line, wrapper.stderr.read() if wrapper.stderr else "wrapper produced no output"
        data = json.loads(line)
        actual_wrapper_pid = int(data["actual_pid"])
        for pid_key, ct_key in (
            ("actual_pid", "actual_ct"),
            ("inner_pid", "inner_ct"),
            ("inner_actual_pid", "inner_actual_ct"),
        ):
            pid, ct = int(data[pid_key]), float(data[ct_key])
            if pid not in cleanup_times:
                cleanup_handles.append(psutil.Process(pid))
                cleanup_times[pid] = ct
        found = suite_conftest.find_surviving_pytest_processes((str(tmp_path),), run_id=run_id)
        assert {item.pid for item in found} == {wrapper.pid, actual_wrapper_pid}
    finally:
        reap(wrapper)
        if cleanup_handles:
            reap_verified_processes(cleanup_handles, expected_create_times=cleanup_times)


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
    """Timeout, decode, or child-enumeration failures in psmux teardown must still reap server, child, and stragglers."""
    server_name = f"ai-cli-test-psmux-{os.getpid()}-{id(tmp_path)}"
    shell_state = tmp_path / "shell-state"
    shell_state.mkdir()
    owned_env = {**os.environ, "XDG_STATE_HOME": str(shell_state)}
    server_script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    server_proc = spawn_owned(
        [sys.executable, "-c", server_script, "-L", server_name],
        env=owned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    straggler = spawn_owned(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"],
        cwd=str(tmp_path),
        env=owned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    server_child_handle: psutil.Process | None = None
    server_child_ct = 0.0
    try:
        assert server_proc.stdout is not None
        server_child_pid = int(server_proc.stdout.readline().strip())
        server_proc.stdout.close()
        server_child_handle = psutil.Process(server_child_pid)
        server_child_ct = float(server_child_handle.create_time())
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

        if fail_on == "children-denied":
            with pytest.raises(AssertionError, match="unconfirmed"):
                _teardown_psmux_session(fake_tmux, tmp_path, server_name=server_name)
        else:
            _teardown_psmux_session(fake_tmux, tmp_path, server_name=server_name)
        server_proc.wait(timeout=10)
        straggler.wait(timeout=10)
        assert _pid_is_gone(server_proc.pid)
        assert _pid_is_gone(server_child_pid, create_time=server_child_ct)
        assert _pid_is_gone(straggler.pid)
    finally:
        reap(server_proc)
        reap(straggler)
        if server_child_handle is not None and server_child_ct > 0.0:
            reap_verified_processes(
                [server_child_handle], expected_create_times={server_child_handle.pid: server_child_ct}
            )


def test_given_a_reaped_pid_reused_by_another_process_when_checked_by_identity_then_it_reads_as_gone() -> None:
    """A reaped child's pid taken by a later process is gone; the pinned process itself, still running, is not.

    Windows hands a freed pid to the next process quickly, and nothing holds a handle on a
    grandchild a test only knows by number, so a bare-pid liveness check can see the new owner.
    """
    newcomer = spawn_owned([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        newcomer_ct = float(psutil.Process(newcomer.pid).create_time())
        assert _pid_is_gone(newcomer.pid, timeout=0.5, create_time=newcomer_ct - 1.0)
        assert not _pid_is_gone(newcomer.pid, timeout=0.5, create_time=newcomer_ct)
    finally:
        reap(newcomer)


def test_given_reused_unowned_server_pid_when_psmux_teardown_runs_then_does_not_signal_unrelated_process(
    tmp_path: Path,
) -> None:
    """If the psmux server exits before probing and its PID is reused by an unrelated process, teardown spares it."""
    unowned_env = {k: v for k, v in os.environ.items() if k != suite_conftest._PYTEST_RUN_MARKER_ENV}
    unrelated = spawn_owned(
        [sys.executable, "-c", _PARENT_WITH_CHILD],
        env=unowned_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    child_handle: psutil.Process | None = None
    child_ct = 0.0
    try:
        assert unrelated.stdout is not None
        child_pid = int(unrelated.stdout.readline().strip())
        unrelated.stdout.close()
        child_handle = psutil.Process(child_pid)
        child_ct = float(child_handle.create_time())

        def fake_tmux(*args: str):
            if args and args[0] == "display-message":
                return SimpleNamespace(returncode=0, stdout=f"{unrelated.pid}\n")
            return SimpleNamespace(returncode=0, stdout="")

        _teardown_psmux_session(fake_tmux, tmp_path, server_name="ai-cli-test-unrelated-srv")
        assert unrelated.poll() is None, "teardown must not signal an unowned reused PID"
        assert child_handle.is_running() and child_handle.status() != psutil.STATUS_ZOMBIE
    finally:
        reap(unrelated)
        if child_handle is not None and child_ct > 0.0:
            reap_verified_processes([child_handle], expected_create_times={child_handle.pid: child_ct})


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL worker-crash regression uses POSIX signals")
def test_given_crashed_xdist_worker_leaving_helper_and_circusd_when_controller_ends_then_reaps_both_and_fails(
    tmp_path: Path,
) -> None:
    """Real xdist worker crash: controller discovers, checks ownership, and reaps both helper and isolated real circusd."""
    circusd_bin = shutil.which("circusd")
    if circusd_bin is None:
        pytest.skip("circusd binary not installed in this environment")
    helper_file = tmp_path / "helper.json"
    circusd_meta = tmp_path / "circusd_meta.json"
    circusd_file = tmp_path / "circusd.json"
    circusd_log = tmp_path / "circusd.log"
    sock_parent = "/tmp" if Path("/tmp").is_dir() else None
    with tempfile.TemporaryDirectory(prefix="aic-", dir=sock_parent) as short_sock_dir:
        endpoint_sock = Path(short_sock_dir) / "e"
        (Path(short_sock_dir) / "sitecustomize.py").write_text(
            'import socket\nsocket.getfqdn = lambda name="": "localhost"\n',
            encoding="utf-8",
        )
        inner = tmp_path / "test_worker_crash.py"
        inner.write_text(
            textwrap.dedent(f"""\
                import json, os, signal, subprocess, sys, time
                from pathlib import Path
                import psutil
                import pytest
                from tests import conftest as suite_conftest

                @pytest.mark.real_circusd
                def test_crash_after_spawning_helper_and_circusd():
                    state_root = suite_conftest._SESSION_STATE_ROOT
                    helper = subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(120)"],
                        cwd=str(state_root),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    Path({str(helper_file)!r}).write_text(
                        json.dumps({{"pid": helper.pid, "create_time": float(psutil.Process(helper.pid).create_time())}}),
                        encoding="utf-8",
                    )
                    circusd_pidfile = state_root / "circusd.pid"
                    circus_ini = state_root / "circus.ini"
                    circus_ini.write_text(
                        f"[circus]\\n"
                        f"endpoint = ipc://{endpoint_sock}\\n"
                        f"pubsub_endpoint = ipc://{short_sock_dir}/p\\n"
                        f"pidfile = {{circusd_pidfile}}\\n",
                        encoding="utf-8",
                    )
                    Path({str(circusd_meta)!r}).write_text(
                        json.dumps(
                            {{
                                "state_root": str(state_root),
                                "run_id": os.environ.get(suite_conftest._PYTEST_RUN_MARKER_ENV, ""),
                            }}
                        ),
                        encoding="utf-8",
                    )
                    log_path = Path({str(circusd_log)!r})
                    daemon_env = dict(os.environ)
                    existing_pp = daemon_env.get("PYTHONPATH", "")
                    daemon_env["PYTHONPATH"] = (
                        f"{short_sock_dir}{{os.pathsep}}{{existing_pp}}" if existing_pp else {short_sock_dir!r}
                    )
                    with log_path.open("w", encoding="utf-8") as log_handle:
                        daemon = subprocess.Popen(
                            [{circusd_bin!r}, "--pidfile", str(circusd_pidfile), str(circus_ini)],
                            env=daemon_env,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=log_handle,
                            start_new_session=True,
                        )
                    Path({str(circusd_file)!r}).write_text(
                        json.dumps({{"pid": daemon.pid, "create_time": float(psutil.Process(daemon.pid).create_time())}}),
                        encoding="utf-8",
                    )
                    sock = Path({str(endpoint_sock)!r})
                    deadline = time.monotonic() + 30.0
                    while time.monotonic() < deadline:
                        if daemon.poll() is not None:
                            err_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
                            raise AssertionError(f"circusd exited early ({{daemon.returncode}}): {{err_text}}")
                        if circusd_pidfile.exists() and sock.exists():
                            break
                        time.sleep(0.05)
                    assert circusd_pidfile.exists() and sock.exists(), (
                        log_path.read_text(encoding="utf-8") if log_path.exists() else "circusd did not become ready"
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
                    "-o",
                    "markers=real_circusd",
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
                timeout=90,
                check=False,
            )
            assert helper_file.exists() and circusd_file.exists(), result.stdout + result.stderr
            helper_rec = json.loads(helper_file.read_text(encoding="utf-8"))
            circusd_rec = json.loads(circusd_file.read_text(encoding="utf-8"))
            helper_pid = int(helper_rec["pid"])
            circusd_pid = int(circusd_rec["pid"])
            assert result.returncode != 0
            assert _pid_is_gone(helper_pid, timeout=10.0), (
                f"controller did not reap crashed worker's helper {helper_pid}:\n{result.stdout}\n{result.stderr}"
            )
            assert _pid_is_gone(circusd_pid, timeout=10.0), (
                f"controller did not reap crashed worker's circusd {circusd_pid}:\n{result.stdout}\n{result.stderr}"
            )
            assert "leaked pytest circusd daemon" in result.stdout
            assert "leaked pytest-tree processes" in result.stdout
        finally:
            for record_path in (helper_file, circusd_file):
                if record_path.exists():
                    item = json.loads(record_path.read_text(encoding="utf-8"))
                    pid, ctime = int(item["pid"]), float(item["create_time"])
                    try:
                        handle = psutil.Process(pid)
                        reap_verified_processes([handle], expected_create_times={pid: ctime})
                    except (psutil.Error, OSError):
                        pass
            if circusd_meta.exists():
                meta = json.loads(circusd_meta.read_text(encoding="utf-8"))
                state_root = str(meta.get("state_root") or "")
                inner_run_id = str(meta.get("run_id") or "")
                if state_root and inner_run_id:
                    stray = suite_conftest.find_surviving_pytest_circusd((state_root,), run_id=inner_run_id)
                    if stray:
                        suite_conftest.reap_surviving_pytest_circusd(stray, run_id=inner_run_id)


@pytest.mark.skipif(not sys.platform.startswith("linux") or not hasattr(os, "fork"), reason="Linux fork-only test")
def test_given_pending_session_finalizer_raising_in_sessionfinish_when_fork_child_leaks_then_wrapper_still_reaps_it(
    tmp_path: Path,
) -> None:
    """When a genuinely pending session finalizer runs and raises in pytest_sessionfinish, our wrapper still reaps."""
    trace_file = tmp_path / "trace.log"
    fork_file = tmp_path / "pending_fork.json"
    local_conftest = tmp_path / "conftest.py"
    local_conftest.write_text(
        textwrap.dedent(f"""\
            import subprocess, sys
            from pathlib import Path
            import pytest

            TRACE = Path({str(trace_file)!r})

            def _append(line: str) -> None:
                with TRACE.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\\n")

            @pytest.hookimpl(trylast=True)
            def pytest_runtest_teardown(item, nextitem):
                proc = getattr(item.session, "_pending_helper", None)
                if proc is not None:
                    def _pending_finalizer():
                        alive = proc.poll() is None
                        _append("finalizer_ran:" + ("alive" if alive else "dead"))
                        if alive:
                            proc.terminate()
                            proc.wait(timeout=5)
                        raise RuntimeError("boom in pending session finalizer")

                    item.session._setupstate.stack[item.session] = ([_pending_finalizer], None)
                _append("runtest_teardown_done")

            @pytest.hookimpl(tryfirst=True)
            def pytest_sessionfinish(session, exitstatus):
                if hasattr(session.config, "workerinput"):
                    _append("sessionfinish_entered")
        """),
        encoding="utf-8",
    )
    inner = tmp_path / "test_pending_finalizer.py"
    inner.write_text(
        textwrap.dedent(f"""\
            import json, os, subprocess, sys, time
            from pathlib import Path
            import psutil

            def test_leaks_fork_and_defers_finalizer_to_sessionfinish(request, tmp_path):
                request.session._pending_helper = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    cwd=str(tmp_path),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                r_fd, w_fd = os.pipe()
                child_pid = os.fork()
                if child_pid == 0:
                    os.close(r_fd)
                    os.write(w_fd, b"up\\n")
                    os.close(w_fd)
                    time.sleep(120)
                    os._exit(0)
                os.close(w_fd)
                assert os.read(r_fd, 64) == b"up\\n"
                os.close(r_fd)
                Path({str(fork_file)!r}).write_text(
                    json.dumps({{"pid": child_pid, "create_time": float(psutil.Process(child_pid).create_time())}}),
                    encoding="utf-8",
                )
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
        assert trace_file.exists(), result.stdout + result.stderr
        trace_lines = trace_file.read_text(encoding="utf-8").splitlines()
        assert trace_lines == ["runtest_teardown_done", "sessionfinish_entered", "finalizer_ran:alive"], (
            f"unexpected phase order: {trace_lines}\n{result.stdout}\n{result.stderr}"
        )
        assert fork_file.exists(), result.stdout + result.stderr
        record = json.loads(fork_file.read_text(encoding="utf-8"))
        child_pid = int(record["pid"])
        assert result.returncode != 0
        assert _pid_is_gone(child_pid, timeout=10.0), (
            f"wrapper did not reap fork child {child_pid} after raising finalizer:\n{result.stdout}\n{result.stderr}"
        )
    finally:
        if fork_file.exists():
            record = json.loads(fork_file.read_text(encoding="utf-8"))
            pid, ctime = int(record["pid"]), float(record["create_time"])
            try:
                handle = psutil.Process(pid)
                reap_verified_processes([handle], expected_create_times={pid: ctime})
            except (psutil.Error, OSError):
                pass


def test_given_propagating_finalizer_and_guard_error_when_sessionfinish_wrapper_runs_then_preserves_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When both a pending finalizer and the leak guard raise, BaseExceptionGroup preserves both exceptions."""
    monkeypatch.setattr(
        suite_conftest,
        "_run_sessionfinish_guards",
        lambda _session: (_ for _ in ()).throw(ValueError("guard boom")),
    )
    gen = suite_conftest.pytest_sessionfinish(SimpleNamespace(), pytest.ExitCode.OK)
    next(gen)
    with pytest.raises(BaseExceptionGroup) as exc_info:
        gen.throw(RuntimeError("finalizer boom"))
    sub_types = [type(sub) for sub in exc_info.value.exceptions]
    assert sub_types == [RuntimeError, ValueError]


@pytest.mark.skipif(sys.platform == "win32", reason="circusd IPC endpoint test uses POSIX AF_UNIX sockets")
def test_given_live_inline_pytest_main_with_foreground_circusd_when_outer_sweeps_then_both_survive(
    tmp_path: Path,
) -> None:
    """A real ``python -c '...pytest.main()'`` inner run and its ready foreground circusd survive outer sweeps."""
    circusd_bin = shutil.which("circusd")
    if circusd_bin is None:
        pytest.skip("circusd binary not installed in this environment")
    isolated_run_id = f"aipt-inline-nested-{os.getpid()}-{id(tmp_path)}"
    owned_env = {**os.environ, suite_conftest._PYTEST_RUN_MARKER_ENV: isolated_run_id}
    ready_file = tmp_path / "inline_ready.json"
    daemon_record_file = tmp_path / "inline_daemon.json"
    runner_log = tmp_path / "runner.log"
    daemon_log = tmp_path / "circusd.log"
    sock_parent = "/tmp" if Path("/tmp").is_dir() else None
    with tempfile.TemporaryDirectory(prefix="aic-", dir=sock_parent) as short_sock_dir:
        endpoint_sock = Path(short_sock_dir) / "e"
        (Path(short_sock_dir) / "sitecustomize.py").write_text(
            'import socket\nsocket.getfqdn = lambda name="": "localhost"\n',
            encoding="utf-8",
        )
        circus_ini = tmp_path / "circus.ini"
        circus_ini.write_text(
            f"[circus]\nendpoint = ipc://{endpoint_sock}\npubsub_endpoint = ipc://{short_sock_dir}/p\n",
            encoding="utf-8",
        )
        inner_test = tmp_path / "test_inline_inner.py"
        inner_test.write_text(
            textwrap.dedent(f"""\
                import json, os, subprocess, time
                from pathlib import Path
                import psutil

                def test_hold_foreground_circusd():
                    dlog = Path({str(daemon_log)!r})
                    daemon_env = dict(os.environ)
                    existing_pp = daemon_env.get("PYTHONPATH", "")
                    daemon_env["PYTHONPATH"] = (
                        f"{short_sock_dir}{{os.pathsep}}{{existing_pp}}" if existing_pp else {short_sock_dir!r}
                    )
                    with dlog.open("w", encoding="utf-8") as dhandle:
                        daemon = subprocess.Popen(
                            [{circusd_bin!r}, {str(circus_ini)!r}],
                            cwd={str(tmp_path)!r},
                            env=daemon_env,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=dhandle,
                        )
                    daemon_ct = float(psutil.Process(daemon.pid).create_time())
                    drec = Path({str(daemon_record_file)!r})
                    tmp_drec = drec.with_suffix(".tmp")
                    tmp_drec.write_text(
                        json.dumps({{"pid": daemon.pid, "create_time": daemon_ct}}),
                        encoding="utf-8",
                    )
                    tmp_drec.replace(drec)
                    try:
                        sock = Path({str(endpoint_sock)!r})
                        deadline = time.monotonic() + 30.0
                        while time.monotonic() < deadline:
                            if daemon.poll() is not None:
                                err_text = dlog.read_text(encoding="utf-8") if dlog.exists() else ""
                                raise AssertionError(f"circusd exited early ({{daemon.returncode}}): {{err_text}}")
                            if sock.exists():
                                break
                            time.sleep(0.05)
                        assert sock.exists() and daemon.poll() is None, (
                            dlog.read_text(encoding="utf-8") if dlog.exists() else "circusd did not bind its IPC socket"
                        )
                        ready = Path({str(ready_file)!r})
                        tmp_ready = ready.with_suffix(".tmp")
                        tmp_ready.write_text(
                            json.dumps(
                                {{
                                    "runner_pid": os.getpid(),
                                    "runner_ct": float(psutil.Process(os.getpid()).create_time()),
                                    "circusd_pid": daemon.pid,
                                    "circusd_ct": daemon_ct,
                                }}
                            ),
                            encoding="utf-8",
                        )
                        tmp_ready.replace(ready)
                        time.sleep(60)
                    finally:
                        if daemon.poll() is None:
                            daemon.terminate()
                            try:
                                daemon.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                daemon.kill()
                                daemon.wait(timeout=5)
            """),
            encoding="utf-8",
        )
        inline_code = (
            "import pytest; "
            f"pytest.main(['--noconftest', '-p', 'no:cacheprovider', '-o', 'addopts=', '-q', {str(inner_test)!r}])"
        )
        with runner_log.open("w", encoding="utf-8") as rhandle:
            runner = subprocess.Popen(
                [sys.executable, "-c", inline_code],
                cwd=str(tmp_path),
                env=owned_env,
                stdin=subprocess.DEVNULL,
                stdout=rhandle,
                stderr=subprocess.STDOUT,
            )
        runner_proc = psutil.Process(runner.pid)
        runner_proc_ct = float(runner_proc.create_time())
        pinned_handles: list[psutil.Process] = [runner_proc]
        pinned_times: dict[int, float] = {runner.pid: runner_proc_ct}
        try:
            deadline = monotonic() + 45.0
            while not ready_file.exists() and runner.poll() is None and monotonic() < deadline:
                sleep(0.05)
            if not ready_file.exists():
                r_out = runner_log.read_text(encoding="utf-8") if runner_log.exists() else ""
                d_out = daemon_log.read_text(encoding="utf-8") if daemon_log.exists() else ""
                pytest.fail(
                    f"inline pytest.main() inner run did not reach ready foreground circusd "
                    f"(rc={runner.poll()}):\nrunner:\n{r_out}\ncircusd:\n{d_out}"
                )
            info = json.loads(ready_file.read_text(encoding="utf-8"))
            runner_handle = psutil.Process(int(info["runner_pid"]))
            circusd_handle = psutil.Process(int(info["circusd_pid"]))
            pinned_handles = [runner_handle, circusd_handle]
            pinned_times = {
                int(info["runner_pid"]): float(info["runner_ct"]),
                int(info["circusd_pid"]): float(info["circusd_ct"]),
            }
            assert suite_conftest.find_surviving_pytest_processes((str(tmp_path),), run_id=isolated_run_id) == []
            assert suite_conftest.find_surviving_pytest_circusd((str(tmp_path),), run_id=isolated_run_id) == []
            assert runner_handle.is_running() and runner_handle.status() != psutil.STATUS_ZOMBIE
            assert circusd_handle.is_running() and circusd_handle.status() != psutil.STATUS_ZOMBIE
        finally:
            if daemon_record_file.exists():
                drec_info = json.loads(daemon_record_file.read_text(encoding="utf-8"))
                dpid, dct = int(drec_info["pid"]), float(drec_info["create_time"])
                if dpid not in pinned_times:
                    try:
                        pinned_handles.append(psutil.Process(dpid))
                        pinned_times[dpid] = dct
                    except (psutil.Error, OSError):
                        pass
            reap_verified_processes(pinned_handles, expected_create_times=pinned_times)
            if runner.poll() is None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    runner.wait(timeout=5)


def test_given_xdist_maxfail_with_session_fixture_helper_when_stopping_early_then_finalizer_sees_live_helper(
    tmp_path: Path,
) -> None:
    """Under xdist --maxfail=1, worker sessionfinish runs after pending session fixture finalizers complete."""
    verdict_file = tmp_path / "fixture_teardown_verdict.txt"
    inner = tmp_path / "test_maxfail_fixture_teardown.py"
    inner.write_text(
        textwrap.dedent(f"""\
            import subprocess, sys
            from pathlib import Path
            import pytest

            @pytest.fixture(scope="session")
            def live_helper(tmp_path_factory):
                work = tmp_path_factory.mktemp("helper")
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    cwd=str(work),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    yield proc
                finally:
                    alive_at_teardown = proc.poll() is None
                    Path({str(verdict_file)!r}).write_text(
                        "alive" if alive_at_teardown else "already-killed",
                        encoding="utf-8",
                    )
                    if alive_at_teardown:
                        proc.terminate()
                        proc.wait(timeout=5)

            def test_first_fails(live_helper):
                assert live_helper.poll() is None
                assert False

            def test_second_never_runs(live_helper):
                assert live_helper.poll() is None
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
            "--maxfail=1",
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
    assert verdict_file.exists(), result.stdout + result.stderr
    assert verdict_file.read_text(encoding="utf-8") == "alive", result.stdout + result.stderr
    assert "leaked pytest-tree processes" not in result.stdout


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not hasattr(os, "fork"), reason="Linux xdist fork-only test"
)
def test_given_linux_xdist_worker_leaving_fork_only_child_when_run_finishes_then_worker_reaps_and_controller_fails(
    tmp_path: Path,
) -> None:
    """A Linux fork-only child inside a real xdist worker is caught and reaped before the worker exits."""
    pid_file = tmp_path / "fork_worker_child.json"
    inner = tmp_path / "test_worker_fork_leak.py"
    inner.write_text(
        textwrap.dedent(f"""\
            import json, os, time
            from pathlib import Path
            import psutil

            def test_leak_fork_child():
                r_fd, w_fd = os.pipe()
                child_pid = os.fork()
                if child_pid == 0:
                    os.close(r_fd)
                    os.write(w_fd, b"up\\n")
                    os.close(w_fd)
                    time.sleep(120)
                    os._exit(0)
                os.close(w_fd)
                assert os.read(r_fd, 64) == b"up\\n"
                os.close(r_fd)
                Path({str(pid_file)!r}).write_text(
                    json.dumps({{"pid": child_pid, "create_time": float(psutil.Process(child_pid).create_time())}}),
                    encoding="utf-8",
                )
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
        child_pid = int(record["pid"])
        assert result.returncode != 0
        assert _pid_is_gone(child_pid, timeout=10.0), (
            f"xdist worker did not reap its fork-only child {child_pid}:\n{result.stdout}\n{result.stderr}"
        )
        assert "leaked pytest-tree processes (worker)" in result.stdout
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

    suite_conftest._run_sessionfinish_guards(session)

    assert session.exitstatus == pytest.ExitCode.OK
    reporter.write_sep.assert_not_called()


def test_given_a_published_ready_file_briefly_denied_when_read_then_the_read_retries_until_it_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh file Windows briefly denies (a scanner holding it) is read once it opens; a lasting denial still raises."""
    ready_file = tmp_path / "ready.json"
    ready_file.write_text(json.dumps({"pid": 1}), encoding="utf-8")
    real_read_text = Path.read_text
    denials = {"left": 2}

    def briefly_denied(self: Path, *args, **kwargs) -> str:
        if self == ready_file and denials["left"] > 0:
            denials["left"] -= 1
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", briefly_denied)
    assert _read_published_json(ready_file, monotonic() + 5.0) == {"pid": 1}

    denials["left"] = 10**6
    with pytest.raises(PermissionError):
        _read_published_json(ready_file, monotonic() + 0.2)


def test_given_late_forked_descendant_after_initial_snapshot_when_reaping_then_reaps_owned_and_spares_unowned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late descendant absent from the first snapshot is reaped on the follow-up pass only if owned."""
    ready_file = tmp_path / "late_snapshot_ready.json"
    parent_script = textwrap.dedent(f"""\
        import json, os, subprocess, sys, time
        from pathlib import Path
        import psutil

        owned = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "--late-owned-child"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        unowned = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "--late-unowned-child"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        payload = {{
            "parent_pid": os.getpid(),
            "parent_ct": float(psutil.Process(os.getpid()).create_time()),
            "owned_pid": owned.pid,
            "owned_ct": float(psutil.Process(owned.pid).create_time()),
            "unowned_pid": unowned.pid,
            "unowned_ct": float(psutil.Process(unowned.pid).create_time()),
        }}
        target = Path({str(ready_file)!r})
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(target)
        time.sleep(60)
    """)
    proc = spawn_owned(
        [sys.executable, "-c", parent_script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pinned: list[tuple[int, float]] = []
    try:
        deadline = monotonic() + 30.0
        while not ready_file.exists() and proc.poll() is None and monotonic() < deadline:
            sleep(0.05)
        assert ready_file.exists(), "parent helper did not report its children"
        info = _read_published_json(ready_file, deadline)
        parent_pid, parent_ct = int(info["parent_pid"]), float(info["parent_ct"])
        owned_pid, owned_ct = int(info["owned_pid"]), float(info["owned_ct"])
        unowned_pid, unowned_ct = int(info["unowned_pid"]), float(info["unowned_ct"])
        pinned = [(parent_pid, parent_ct), (owned_pid, owned_ct), (unowned_pid, unowned_ct)]

        parent_handle = psutil.Process(parent_pid)
        unowned_handle = psutil.Process(unowned_pid)

        real_process_iter = psutil.process_iter
        hidden_pids = {owned_pid, unowned_pid}
        snapshot_calls = 0

        def _lagged_process_iter(*args, **kwargs):
            nonlocal snapshot_calls
            snapshot_calls += 1
            for item in real_process_iter(*args, **kwargs):
                if snapshot_calls == 1 and item.pid in hidden_pids:
                    continue
                yield item

        def _is_owned_late_child(candidate: psutil.Process) -> bool:
            try:
                return "--late-owned-child" in candidate.cmdline()
            except (psutil.Error, OSError):
                return False

        with monkeypatch.context() as mp:
            mp.setattr(parent_handle, "terminate", lambda: None)
            mp.setattr(psutil, "process_iter", _lagged_process_iter)
            outcome = reap_verified_processes(
                [parent_handle],
                expected_create_times={parent_pid: parent_ct},
                predicate=_is_owned_late_child,
                timeout=0.1,
            )

        assert snapshot_calls >= 2
        assert outcome.survivors == []
        assert outcome.unconfirmed == []
        assert _pid_is_gone(parent_pid, timeout=10.0, create_time=parent_ct)
        assert _pid_is_gone(owned_pid, timeout=10.0, create_time=owned_ct)
        assert unowned_handle.is_running() and unowned_handle.status() != psutil.STATUS_ZOMBIE
    finally:
        cleanup_handles: list[psutil.Process] = []
        cleanup_times: dict[int, float] = {}
        for pid, ctime in pinned:
            try:
                cleanup_handles.append(psutil.Process(pid))
                cleanup_times[pid] = ctime
            except (psutil.Error, OSError):
                pass
        if cleanup_handles:
            reap_verified_processes(cleanup_handles, expected_create_times=cleanup_times)
        reap(proc)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM handler test")
def test_given_posix_sigterm_handler_spawning_late_child_when_reaping_then_reaps_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parent that ignores SIGTERM and spawns a child inside its handler has both reaped."""
    ready_file = tmp_path / "sigterm_ready.json"
    late_file = tmp_path / "sigterm_late_child.json"
    parent_script = textwrap.dedent(f"""\
        import json, os, signal, subprocess, sys, time
        from pathlib import Path
        import psutil

        spawned = []

        def _on_term(_signum, _frame):
            if spawned:
                return
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            spawned.append(child)
            target = Path({str(late_file)!r})
            tmp = target.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({{"pid": child.pid, "create_time": float(psutil.Process(child.pid).create_time())}}),
                encoding="utf-8",
            )
            tmp.replace(target)

        signal.signal(signal.SIGTERM, _on_term)
        ready = Path({str(ready_file)!r})
        tmp_ready = ready.with_suffix(".tmp")
        tmp_ready.write_text(
            json.dumps({{"pid": os.getpid(), "create_time": float(psutil.Process(os.getpid()).create_time())}}),
            encoding="utf-8",
        )
        tmp_ready.replace(ready)
        stop_at = time.monotonic() + 60.0
        while time.monotonic() < stop_at:
            time.sleep(0.2)
    """)
    proc = spawn_owned(
        [sys.executable, "-c", parent_script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pinned: dict[int, float] = {}
    try:
        deadline = monotonic() + 30.0
        while not ready_file.exists() and proc.poll() is None and monotonic() < deadline:
            sleep(0.05)
        assert ready_file.exists(), "SIGTERM-trapping parent did not become ready"
        ready_info = json.loads(ready_file.read_text(encoding="utf-8"))
        parent_pid, parent_ct = int(ready_info["pid"]), float(ready_info["create_time"])
        pinned[parent_pid] = parent_ct

        real_process_iter = psutil.process_iter
        snapshot_calls = 0

        def _wait_for_late_child_before_followup(*args, **kwargs):
            nonlocal snapshot_calls
            snapshot_calls += 1
            if snapshot_calls == 2:
                wait_until = monotonic() + 5.0
                while not late_file.exists() and monotonic() < wait_until:
                    sleep(0.02)
            return real_process_iter(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(psutil, "process_iter", _wait_for_late_child_before_followup)
            outcome = reap_verified_processes(
                [psutil.Process(parent_pid)],
                expected_create_times={parent_pid: parent_ct},
                timeout=1.0,
            )

        assert late_file.exists(), "parent SIGTERM handler did not spawn its late child"
        late_info = json.loads(late_file.read_text(encoding="utf-8"))
        late_pid, late_ct = int(late_info["pid"]), float(late_info["create_time"])
        pinned[late_pid] = late_ct
        assert outcome.survivors == []
        assert outcome.unconfirmed == []
        assert _pid_is_gone(parent_pid, timeout=10.0)
        assert _pid_is_gone(late_pid, timeout=10.0)
    finally:
        if late_file.exists():
            late_info = json.loads(late_file.read_text(encoding="utf-8"))
            pinned.setdefault(int(late_info["pid"]), float(late_info["create_time"]))
        cleanup_handles: list[psutil.Process] = []
        for pid in pinned:
            try:
                cleanup_handles.append(psutil.Process(pid))
            except (psutil.Error, OSError):
                pass
        if cleanup_handles:
            reap_verified_processes(cleanup_handles, expected_create_times=pinned)
        reap(proc)


def test_given_older_orphan_matching_recycled_parent_pid_when_reaping_then_skips_older_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older process whose ppid matches a newer recycled parent PID is never signalled."""

    class _FakeProcess:
        def __init__(self, pid: int, ppid: int, create_time: float) -> None:
            self.pid = pid
            self._create_time = create_time
            self.info = {"pid": pid, "ppid": ppid, "create_time": create_time}
            self.alive = True
            self.terminated = False
            self.killed = False

        def is_running(self) -> bool:
            return self.alive

        def status(self) -> str:
            return psutil.STATUS_RUNNING

        def create_time(self) -> float:
            return self._create_time

        def terminate(self) -> None:
            self.terminated = True
            self.alive = False

        def kill(self) -> None:
            self.killed = True
            self.alive = False

    parent = _FakeProcess(9004001, 1, 2000.0)
    older_orphan = _FakeProcess(9004002, 9004001, 1000.0)
    newer_child = _FakeProcess(9004003, 9004001, 2001.0)

    with monkeypatch.context() as mp:
        mp.setattr(psutil, "process_iter", lambda *_a, **_kw: iter([parent, older_orphan, newer_child]))
        outcome = reap_verified_processes([parent], predicate=None, timeout=0.05)

    assert outcome.survivors == []
    assert outcome.unconfirmed == []
    assert parent.terminated is True
    assert newer_child.terminated is True
    assert older_orphan.terminated is False
    assert older_orphan.killed is False
    assert older_orphan.alive is True


def test_given_leaked_process_with_pytest_current_test_when_formatted_then_owner_test_and_tool_category_are_named(
    tmp_path: Path,
) -> None:
    """The leak gate names the owning test from PYTEST_CURRENT_TEST and classifies safe known tools."""
    owner_node = "tests/test_example.py::test_given_foo_when_bar_then_baz[case-1] (call)"
    found = suite_conftest.find_surviving_pytest_processes(
        (str(tmp_path),),
        run_id="aipt-owner-1",
        processes=[
            {
                "pid": 9005101,
                "cmdline": ["/bin/sleep", "30"],
                "cwd": str(tmp_path),
                "status": psutil.STATUS_RUNNING,
                "create_time": 1005.0,
                "environ": {
                    suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-owner-1",
                    "PYTEST_CURRENT_TEST": owner_node,
                },
            },
            {
                "pid": 9005102,
                "cmdline": ["git", "gc", "--auto"],
                "cwd": str(tmp_path),
                "status": psutil.STATUS_RUNNING,
                "create_time": 1005.0,
                "environ": {
                    suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-owner-1",
                    "PYTEST_CURRENT_TEST": owner_node,
                },
            },
        ],
    )
    assert [(item.pid, item.category, item.owner_test) for item in found] == [
        (9005101, "sleep", owner_node),
        (9005102, "git", owner_node),
    ]
    msg = suite_conftest.process_leak_failure_message(found)
    assert msg is not None
    assert f"pid 9005101: sleep (matched via cwd) [owner: {owner_node}]" in msg
    assert f"pid 9005102: git (matched via cwd) [owner: {owner_node}]" in msg


def test_given_leaked_process_without_pytest_current_test_when_cwd_is_under_test_dir_then_tmp_dir_owner_is_inferred(
    tmp_path: Path,
) -> None:
    """Without a valid PYTEST_CURRENT_TEST, the gate infers the test tmp_dir and rejects unsafe env values."""
    test_subdir = tmp_path / "popen-gw1" / "test_given_sample_case0" / "repo"
    test_subdir.mkdir(parents=True)
    found = suite_conftest.find_surviving_pytest_processes(
        (str(tmp_path),),
        run_id="aipt-owner-2",
        processes=[
            {
                "pid": 9005201,
                "cmdline": ["sleep", "5"],
                "cwd": str(test_subdir),
                "status": psutil.STATUS_RUNNING,
                "create_time": 1005.0,
                "environ": {
                    suite_conftest._PYTEST_RUN_MARKER_ENV: "aipt-owner-2",
                    "PYTEST_CURRENT_TEST": "tests/t.py::test_x[--api-key=SECRET_VAL] (call)",
                },
            }
        ],
    )
    assert len(found) == 1
    assert found[0].owner_test == "tmp_dir:test_given_sample_case0"
    msg = suite_conftest.process_leak_failure_message(found)
    assert msg is not None
    assert "SECRET_VAL" not in msg
    assert "pid 9005201: sleep (matched via cwd) [owner: tmp_dir:test_given_sample_case0]" in msg
