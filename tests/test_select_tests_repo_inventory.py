"""Tree-wide invariants of the test-selection config, checked over this repository's own tree.

The planner runs in process, through its command-line entry point, with every tracked path at
``HEAD`` planned as if it had changed. No subprocess runs beyond the planner's own git reads.
"""

from __future__ import annotations

import ast
import gc
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import select_tests

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / select_tests.DEFAULT_CONFIG
PLAN_JOB_BOUND_SECONDS = 10.0
OTHER_RUNNER_BOUND_SECONDS = 20.0
RUNNER_BOUND_SECONDS = PLAN_JOB_BOUND_SECONDS if sys.platform.startswith("linux") else OTHER_RUNNER_BOUND_SECONDS
PARSE_MULTIPLE = 8.0
ENUMERATING_METHODS = {"rglob", "glob", "iglob", "walk", "iterdir"}


@pytest.fixture(scope="module")
def whole_tree_plan(tmp_path_factory: pytest.TempPathFactory) -> tuple[int, dict, float, float | None, int]:
    out = tmp_path_factory.mktemp("select-plan") / "plan.json"
    on_runner = os.environ.get("GITHUB_ACTIONS") == "true"
    before = None if on_runner else _parse_seconds()
    planning = []
    collections = []
    build_plan = select_tests.build_plan

    def watched(*args, **kwargs) -> dict:
        planning.append(True)
        try:
            return build_plan(*args, **kwargs)
        finally:
            planning.pop()

    def record(phase: str, info: dict) -> None:
        if phase == "start" and planning:
            collections.append(info)

    select_tests.build_plan = watched
    gc.callbacks.append(record)
    try:
        started = _cpu_seconds()
        code = select_tests.main(["plan", "-a", "-r", str(REPO), "-j", str(out)])
        elapsed = _cpu_seconds() - started
    finally:
        gc.callbacks.remove(record)
        select_tests.build_plan = build_plan
    parse_seconds = None if before is None else (before + _parse_seconds()) / 2
    return code, json.loads(out.read_text(encoding="utf-8")), elapsed, parse_seconds, len(collections)


def _parse_seconds() -> float:
    """CPU time this host takes to parse every tracked Python file once, the floor of a whole-tree plan."""
    tree = select_tests.Tree(REPO, "HEAD")
    paths = [p for p in tree.paths if p.endswith(".py")]
    tree.load(paths)
    started = _cpu_seconds()
    for path in paths:
        select_tests.parse(tree.text(path) or "")
    return _cpu_seconds() - started


def _time_bound(parse_seconds: float | None) -> float:
    """The runner's fixed bound on a CI runner; elsewhere, no tighter than a multiple of this host's parse floor.

    A plan job runs on the CI runner, so the fixed bound is the contract there. A slower host
    plans the same tree in proportionally more CPU time, and its parse floor scales with it. The
    floor is the mean of a parse before and after the plan, so load that changes during the plan
    moves both readings. A healthy plan measured 4.6 to 6.2 times its floor before each row's tests
    were matched once, 3.5 to 3.6 times after that, and 1.8 to 2.0 times once the cyclic collector
    was also paused during it. The multiple stays at 8 so a loaded host does not fail a healthy
    plan; the fixed bound, not the multiple, is what a CI runner enforces.
    """
    if parse_seconds is None:
        return RUNNER_BOUND_SECONDS
    return max(RUNNER_BOUND_SECONDS, PARSE_MULTIPLE * parse_seconds)


def _cpu_seconds() -> float:
    """CPU time of this process and of the git children it has waited for.

    Wall time on a loaded host measures the host, not the planner, so the bound reads CPU time.
    The planner is single-threaded and waits for each git read, so on a quiet runner the two
    agree. Windows reports no child CPU time, so there the bound covers the planner alone.
    """
    times = os.times()
    return times.user + times.system + times.children_user + times.children_system


def _mentions_repository(node: ast.AST, anchors: set[str]) -> bool:
    for inner in ast.walk(node):
        if isinstance(inner, ast.Name) and (inner.id in anchors or inner.id == "__file__"):
            return True
        if isinstance(inner, ast.Attribute) and inner.attr == "__file__":
            return True
    return False


def _repository_anchors(tree: ast.Module) -> set[str]:
    """Names bound, directly or through other such names, to a path derived from ``__file__``.

    Assignments, loop and ``with`` targets, parameter defaults, arguments passed to the
    module's own functions, and functions whose body uses such a path all count.
    """
    binds: list[tuple[list[ast.expr], ast.AST]] = []
    functions: dict[str, list[ast.arg]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            binds.append((node.targets, node.value))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            binds.append(([node.target], node.value))
        elif isinstance(node, ast.For | ast.comprehension):
            binds.append(([node.target], node.iter))
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            binds.append(([node.optional_vars], node.context_expr))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            binds.append(([ast.Name(node.name)], node))
            positional = node.args.posonlyargs + node.args.args
            defaulted = positional[len(positional) - len(node.args.defaults) :]
            for arg, default in zip(defaulted, node.args.defaults, strict=True):
                binds.append(([ast.Name(arg.arg)], default))
            functions[node.name] = positional
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions:
            for arg, value in zip(functions[node.func.id], node.args, strict=False):
                binds.append(([ast.Name(arg.arg)], value))
    anchors: set[str] = set()
    grew = True
    while grew:
        grew = False
        for targets, value in binds:
            if not _mentions_repository(value, anchors):
                continue
            for target in targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name) and name.id not in anchors:
                        anchors.add(name.id)
                        grew = True
    return anchors


def _enumerates_the_repository(tree: ast.Module) -> list[int]:
    """Lines where the module lists a directory rooted at its own location, or runs ``git ls-files`` there."""
    anchors = _repository_anchors(tree)
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr in ENUMERATING_METHODS:
            receiver: ast.AST = node.func.value
            if isinstance(receiver, ast.Name) and receiver.id == "os" and node.args:
                receiver = node.args[0]
            if _mentions_repository(receiver, anchors):
                lines.append(node.lineno)
        constants = {c.value for c in ast.walk(node) if isinstance(c, ast.Constant)}
        if "ls-files" in constants and _mentions_repository(node, anchors):
            lines.append(node.lineno)
    return sorted(set(lines))


def _tracked_test_files() -> list[str]:
    listing = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "tests"], capture_output=True, check=True
    ).stdout.decode()
    config = select_tests.load_config(CONFIG, select_tests.DEFAULT_CONFIG, REPO)
    return [path for path in listing.split("\0") if path and select_tests.first_match(path, config.test_globs)]


def test_given_every_tracked_path_when_planned_as_changed_then_none_is_unmapped(whole_tree_plan):
    code, plan, *_ = whole_tree_plan

    unmapped = [item["message"] for item in plan["unmapped"]]
    assert unmapped == [], "\n".join(unmapped)
    assert plan["global_impact"], "the whole tree includes the global-impact paths"
    assert (code, plan["mode"]) == (1, "failed")
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, check=True).stdout
    assert len(plan["changed"]) == len([p for p in tracked.decode().split("\0") if p])


def test_given_each_full_trigger_row_when_the_whole_tree_is_planned_for_a_pull_request_then_none_runs_the_full_suite(
    whole_tree_plan,
):
    _, plan, *_ = whole_tree_plan
    config = select_tests.load_config(CONFIG, select_tests.DEFAULT_CONFIG, REPO)
    rules = {item["path"]: item["rules"] for item in plan["changed"]}
    chosen = {
        (reason["changed_path"], item["file"])
        for item in plan["selected"]
        for reason in item["reasons"]
        if reason["rule"] == "bounded-trigger"
    }

    assert plan["mode"] != "full"
    assert plan["full_reasons"] == []
    assert {row.name for row in config.full_triggers if not row.tests} == {
        "root-conftest",
        "pytest-plugins",
        "dependencies",
        "project",
    }
    first_row = {}
    for path in rules:
        row = next((row for row in config.full_triggers if select_tests.first_match(path, row.paths)), None)
        if row is not None:
            first_row[path] = row
    for row in config.full_triggers:
        paths = [path for path, first in first_row.items() if first is row]
        assert paths, f"[[full_triggers]] {row.name} matches no tracked path"
        for path in paths:
            if row.tests:
                assert "bounded-trigger" in rules[path], path
                assert "global-impact" not in rules[path], path
            else:
                assert rules[path] == ["global-impact"], path
    assert ("config/test-selection.toml", "tests/test_select_tests_repo_inventory.py") in chosen
    assert ("pytest_select_plan.py", "tests/test_pytest_select_plan.py") in chosen
    assert ("scripts/select_tests.py", "tests/test_select_tests_plan.py") in chosen
    assert (".github/workflows/ci.yml", "tests/test_ci_selection_workflows.py") in chosen


def test_given_every_test_that_walks_a_directory_when_inventoried_then_each_has_a_scanner_row():
    config = select_tests.load_config(CONFIG, select_tests.DEFAULT_CONFIG, REPO)
    rows = [row.tests for row in config.scanners]
    enumerating = {}
    for path in _tracked_test_files():
        lines = _enumerates_the_repository(ast.parse((REPO / path).read_text(encoding="utf-8")))
        if lines:
            enumerating[path] = lines

    missing = [
        f"{path} (lines {', '.join(map(str, lines))}) has no [[scanners]] row in {select_tests.DEFAULT_CONFIG}"
        for path, lines in sorted(enumerating.items())
        if not any(select_tests.first_match(path, tests) for tests in rows)
    ]
    assert len(enumerating) >= 10, f"the inventory found only {sorted(enumerating)}"
    assert missing == [], "\n".join(missing)


def test_given_the_whole_tree_when_planned_then_it_finishes_within_the_time_bound(whole_tree_plan):
    _, plan, elapsed, parse_seconds, _ = whole_tree_plan
    bound = _time_bound(parse_seconds)

    assert plan["changed"]
    assert elapsed < bound, (
        f"planning all {len(plan['changed'])} tracked paths took {elapsed:.2f} s of CPU time, "
        f"over the {bound:.2f} s bound"
        + (
            ""
            if parse_seconds is None
            else f" (parsing them took {parse_seconds:.2f} s, {elapsed / parse_seconds:.1f} times that)"
        )
    )


def test_given_the_whole_tree_when_planned_then_the_cyclic_collector_never_runs_during_the_plan(whole_tree_plan):
    """The plan keeps every parsed tree alive and builds no reference cycle, so a collection only rescans them.

    Before the plan paused the collector, a whole-tree plan ran 472 collections, and they took about
    45 percent of its CPU time.
    """
    *_, collections = whole_tree_plan

    assert collections == 0
    assert gc.isenabled()


def test_given_a_plan_that_fails_when_planned_then_the_collector_is_enabled_again(tmp_path: Path):
    code = select_tests.main(["plan", "-r", str(REPO), "-e", "no-such-event", "-j", str(tmp_path / "plan.json")])

    assert code == 2
    assert gc.isenabled()


def test_given_a_caller_that_paused_the_collector_when_planned_then_it_stays_paused(tmp_path: Path):
    gc.disable()
    try:
        code = select_tests.main(["plan", "-r", str(REPO), "-e", "no-such-event", "-j", str(tmp_path / "plan.json")])
        paused = not gc.isenabled()
    finally:
        gc.enable()

    assert code == 2
    assert paused
