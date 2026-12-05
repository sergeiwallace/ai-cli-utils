"""Run only the test files a selection plan chose: ``pytest -p pytest_select_plan --select-plan=plan.json``.

The plan is the JSON that ``scripts/select_tests.py plan`` writes. In ``selected`` mode every
test module the plan did not choose is left out of collection, so its imports never run. A
``full`` plan collects everything. A ``failed`` plan, a plan of another schema version, or a
plan that cannot be read stops the run before collection with a usage error, so a broken plan
can never pass as an empty selection.

A file the plan chose that collects no items fails the run, naming the file: a renamed or
emptied test module would otherwise run nothing and pass. A file whose collection itself
errored is already a failure and is not reported twice, and a file that skips itself at module
level (a POSIX-only module on Windows, say) is reported as skipped, not as empty. Files outside
the paths given on the command line are not checked, so a run over one directory is not failed
for the rest.

Under pytest-xdist each worker collects, so the check runs in the workers. A worker that raises
it ends before running anything, and xdist would report only that the worker finished while
holding a test. The worker therefore hands the message to the controller, which stops the run
with it as a usage error.

Paths in the plan are relative to pytest's rootdir. Pass the option as one token,
``--select-plan=PATH``: pytest takes every existing path among its arguments into the
rootdir's common ancestor, so a separate ``PATH`` outside the repository would move the
rootdir up to that path's directory, and no planned file would match. The plugin composes with
``pytest_ci_shard``: the plan decides which modules are collected, and the shard then splits
their items.
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Any

import pytest

SCHEMA_VERSION = 1
MODES = ("selected", "full")
_WORKER_ERROR_KEY = "select_plan_error"


def pytest_addoption(parser: Any) -> None:
    parser.addoption(
        "--select-plan",
        action="store",
        default=None,
        metavar="PATH",
        help="Collect only the test files the selection plan at PATH chose.",
    )


def _load(path: str) -> dict:
    try:
        plan = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise pytest.UsageError(f"--select-plan cannot read {path}: {exc}") from exc
    if not isinstance(plan, dict):
        raise pytest.UsageError(f"--select-plan {path} is not a JSON object")
    version = plan.get("schema_version")
    if version != SCHEMA_VERSION:
        raise pytest.UsageError(
            f"--select-plan {path} has schema version {version!r}; this plugin reads version {SCHEMA_VERSION}"
        )
    mode = plan.get("mode")
    if mode == "failed":
        reasons = "; ".join(item.get("message", item.get("path", "")) for item in plan.get("unmapped", []))
        raise pytest.UsageError(f"--select-plan {path} is a failed plan, so no tests run: {reasons}")
    if mode not in MODES:
        raise pytest.UsageError(f"--select-plan {path} has mode {mode!r}; expected one of {', '.join(MODES)}")
    return plan


def pytest_configure(config: Any) -> None:
    path = config.getoption("--select-plan")
    if path is not None:
        config.pluginmanager.register(SelectPlan(config, _load(path)), "select-plan")


def _relative(root: Path, path: Path) -> str | None:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return None


class SelectPlan:
    """The loaded plan, and the collection hooks that apply it."""

    def __init__(self, config: Any, plan: dict) -> None:
        self.config = config
        self.root = config.rootpath.resolve()
        self.mode = plan["mode"]
        self.files = {item["file"] for item in plan.get("selected", [])}
        self.reported: set[str] = set()

    def pytest_ignore_collect(self, collection_path: Path) -> bool | None:
        if self.mode != "selected" or not collection_path.is_file():
            return None
        patterns = self.config.getini("python_files")
        if not any(fnmatch.fnmatch(collection_path.name, pattern) for pattern in patterns):
            return None
        relative = _relative(self.root, collection_path)
        if relative is None or relative in self.files:
            return None
        return True

    def pytest_collectreport(self, report: Any) -> None:
        if (report.failed or report.skipped) and report.nodeid:
            self.reported.add(report.nodeid.split("::", 1)[0])

    def in_scope(self, path: Path) -> bool:
        base = Path(self.config.invocation_params.dir)
        for arg in self.config.args:
            root = (base / arg.split("::", 1)[0]).resolve()
            if root == path or root in path.parents:
                return True
        return False

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, items: list[Any]) -> None:
        if self.mode != "selected":
            return
        collected = {_relative(self.root, Path(item.path)) for item in items}
        missing = [
            file
            for file in sorted(self.files)
            if file not in collected and file not in self.reported and self.in_scope(self.root / file)
        ]
        if missing:
            message = (
                f"--select-plan chose {', '.join(missing)}, which collected no tests; "
                "a selected file that runs nothing would pass without testing anything"
            )
            workeroutput = getattr(self.config, "workeroutput", None)
            if workeroutput is not None:
                workeroutput[_WORKER_ERROR_KEY] = message
            raise pytest.UsageError(message)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: object) -> None:
        message = getattr(node, "workeroutput", {}).get(_WORKER_ERROR_KEY)
        if message:
            raise pytest.UsageError(message)
