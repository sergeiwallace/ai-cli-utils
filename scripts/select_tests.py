#!/usr/bin/env python3
"""Plan which test files a change needs, and record why each one was chosen.

Usage::

    python3 scripts/select_tests.py plan                       plan HEAD against HEAD^1
    python3 scripts/select_tests.py plan -b origin/main -t HEAD
    python3 scripts/select_tests.py plan -e push               full mode, no diff read
    python3 scripts/select_tests.py plan -a                    every tracked path as changed
    python3 scripts/select_tests.py plan -j plan.json -m summary.md
    python3 scripts/select_tests.py miss-report -x junit-*.xml  classify a red full run's failures
    python3 scripts/select_tests.py run -b origin/main           the pre-push hook: plan, then pytest
    python3 scripts/select_tests.py verdict -p success -m selected -n 0 -s skipped -o linux

The changed set is ``git diff --name-status --no-renames BASE...TO``: the change's effect
on the merge base, so a pull request's merge commit (``HEAD^1`` as base) gives exactly the
pull request's paths. A deleted path is resolved against the base side.

Each changed path is mapped to test files by static, one-hop evidence rules, each recording
the rule, the changed path and the evidence (a file and line in a test, or a row of
``config/test-selection.toml``). A pull request plan never runs the whole suite. A path in a
``[[full_triggers]]`` row that names ``tests`` selects those tests (``bounded-trigger``) as well
as its own evidence. A path in a row without ``tests`` reaches every test, so the plan is
``failed`` with a ``global-impact`` entry: the pull request waits until green
``workflow_dispatch`` full runs of every workflow in ``[dispatch_evidence]`` exist on a commit
with the same tree as the commit under test. Given ``-R/--github-repo``, ``plan`` reads those
runs from the GitHub Actions REST API (``GITHUB_API_URL``, ``GITHUB_TOKEN``) and, when global
impact is the only blocker and every workflow has such a run, accepts the plan and records the
run ids under ``dispatch_evidence``. Any API error, missing, red or other-tree run leaves it
``failed``. Dispatching is never automatic. A path no rule maps and no ``[[no_test]]`` row declares makes the plan
``failed`` too: unknown impact is never run as everything and never skipped. Only a push,
schedule or dispatch event plans ``full``.

A ``pull_request`` whose head branch (``-H/--head-ref``) starts with ``mergify/merge-queue/`` is a
merge-queue candidate (D-11): main, then the pull requests queued ahead, then the batch under
test. ``plan`` reads the draft (``-N/--pull-request``) from the REST API. Unless its author is
exactly ``mergify[bot]`` and its head repository is ``-R``, it is planned as an ordinary pull
request. Otherwise ``plan`` parses only the
fenced ``yaml`` block of its "Metadata for CI tooling" section for ``pull_requests``,
``queue_base_sha`` and ``checking_base_sha``, then each batch pull request's record for its own
base and head. The candidate's diff from ``queue_base_sha`` selects tests, but a path in no batch
pull request's own diff is ahead-only: a global or unknown impact on it neither fails the plan
nor selects anything. A batch pull request's global impact is accepted only on dispatched full
runs of its head merged onto ``queue_base_sha`` (``git merge-tree --write-tree``). Any read,
parse, fetch or merge problem fails the plan closed and names the problem.

``miss-report`` reads the JUnit XML of a failed full run on the default branch, re-plans the
pushed commit's own diff (``TO^1..TO``, the squash-merged pull request) and classifies each
failing test file: ``selected on the PR`` (the pull request ran it, so the failure is a flake
or an environment difference), ``not selected`` (a selection miss: the report names the
changed paths and the ``[[map]]`` row that would have selected it) or, for a scheduled run
given ``--last-green`` with no change since then, ``environment drift``.

With ``-o/--os`` and ``-g/--github-output``, ``plan`` also appends that OS's ``mode``,
``shard_count`` and ``shards`` (a JSON list of ``INDEX/COUNT``) to a GitHub Actions output
file, before it exits, a failed plan included. ``verdict`` is the required check's
judgement: it passes only when the plan job succeeded and either every shard succeeded or the
plan selected nothing for that OS.

``run`` is the local pre-push gate. It plans the pushed commit against the base, and fails on
an unmapped path. It runs test bodies only when the pushed commit is ``HEAD`` and the tracked
tree is clean; otherwise it runs nothing and says why, since CI tests the pushed commit. Tier 1,
the changed test files and the tests of changed helpers, always runs. Tier 2, the rest of the
selection, runs in batches while the ``[local]`` wall-clock budget lasts, and the report names
what ran and what was left to CI. A failing test refuses the push. ``SELECT_TESTS_WRAPPER``,
when set, is a command prefix pytest starts under, for a machine that serialises test runs.
The pushed commit defaults to pre-commit's ``PRE_COMMIT_TO_REF``, then ``HEAD``.

Exit status: 0 for a ``selected`` or ``full`` plan, 1 for a ``failed`` plan, 2 for a usage,
config or git error. The JSON plan goes to ``--json``, the Markdown summary to stdout and to
``--markdown``. Standard library only, so it runs on the Python 3.11 floor without a sync.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 1
DEFAULT_CONFIG = "config/test-selection.toml"
PATH_TOKEN = re.compile(r"[\w./\\-]+")
DOTTED = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
COMMAND_DECORATORS = {"command", "group"}
CLICK_SUFFIXES = ("-command", "-cmd", "-group", "-grp")
PATH_CALLS = {"Path", "PurePath", "PosixPath", "PurePosixPath", "WindowsPath", "PureWindowsPath"}


class PlanError(Exception):
    """A usage, config or git problem: the plan cannot be computed at all."""


@dataclass(frozen=True)
class Reason:
    rule: str
    changed_path: str
    evidence: str
    detail: str = ""
    test: str | None = None

    def as_json(self) -> dict[str, str]:
        record = {"rule": self.rule, "changed_path": self.changed_path, "evidence": self.evidence}
        if self.detail:
            record["detail"] = self.detail
        return record


@dataclass(frozen=True)
class Row:
    table: str
    name: str
    paths: tuple[str, ...]
    tests: tuple[str, ...]
    reason: str
    symbols: tuple[str, ...] = ()


@dataclass
class Config:
    path: str
    test_globs: tuple[str, ...]
    helper_globs: tuple[str, ...]
    import_roots: tuple[str, ...]
    fixture_dirs: tuple[str, ...]
    full_events: tuple[str, ...]
    selected_events: tuple[str, ...]
    full_triggers: tuple[Row, ...]
    lint_only_tables: dict[str, tuple[str, ...]]
    no_test: tuple[Row, ...]
    scanners: tuple[Row, ...]
    maps: tuple[Row, ...]
    symbol_hubs: tuple[str, ...]
    shards: dict[str, tuple[int, int]]
    conftest: str = ""
    caller_depth: int = 1
    reference_roots: tuple[str, ...] = ()
    local_budget: float = 600.0
    local_workers: int = 2
    local_batch: int = 10
    dispatch_workflows: tuple[str, ...] = ()


def glob_regex(pattern: str) -> re.Pattern[str]:
    """``**`` spans directories, ``*`` and ``?`` stay inside one path segment."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


_GLOBS: dict[str, re.Pattern[str]] = {}


def glob_match(path: str, pattern: str) -> bool:
    if pattern not in _GLOBS:
        _GLOBS[pattern] = glob_regex(pattern)
    return _GLOBS[pattern].match(path) is not None


def first_match(path: str, patterns: tuple[str, ...]) -> str | None:
    return next((p for p in patterns if glob_match(path, p)), None)


def _strings(table: dict, key: str, where: str) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PlanError(f"{where}: {key} must be a list of strings")
    return tuple(value)


def _rows(data: dict, table: str) -> tuple[Row, ...]:
    rows = []
    for i, raw in enumerate(data.get(table, [])):
        where = f"[[{table}]] row {i + 1}"
        if not isinstance(raw, dict):
            raise PlanError(f"{where} must be a table")
        name = raw.get("name", "")
        if isinstance(name, str) and name:
            where = f"{where} ({name})"
        reason = raw.get("reason", "")
        if not isinstance(name, str) or not name or not isinstance(reason, str) or not reason:
            raise PlanError(f"{where} needs a name and a reason")
        paths, tests = _strings(raw, "paths", where), _strings(raw, "tests", where)
        rows.append(Row(table, name, paths, tests, reason, _strings(raw, "symbols", where)))
    return tuple(rows)


def load_config(path: Path, display: str) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PlanError(f"cannot read the selection config {display}: {exc}") from exc
    tree = data.get("tree", {})
    modes = data.get("modes", {})
    lint_only = {}
    for i, raw in enumerate(data.get("lint_only_tables", [])):
        where = f"[[lint_only_tables]] row {i + 1}"
        file = raw.get("path")
        if not isinstance(file, str):
            raise PlanError(f"{where} needs a path")
        lint_only[file] = _strings(raw, "tables", where)
    shards = {}
    for os_name, raw in data.get("shards", {}).items():
        per, cap = raw.get("files_per_shard"), raw.get("max_shards")
        if not isinstance(per, int) or not isinstance(cap, int) or per < 1 or cap < 1:
            raise PlanError(f"[shards.{os_name}] needs positive integers files_per_shard and max_shards")
        shards[os_name] = (per, cap)
    hubs = data.get("symbol_hubs", [])
    if not isinstance(hubs, list) or not all(isinstance(h, str) for h in hubs):
        raise PlanError("symbol_hubs must be a list of paths")
    config = Config(
        path=display,
        test_globs=_strings(tree, "test_files", "[tree]"),
        helper_globs=_strings(tree, "helpers", "[tree]"),
        import_roots=_strings(tree, "import_roots", "[tree]"),
        fixture_dirs=_strings(tree, "fixture_dirs", "[tree]"),
        full_events=_strings(modes, "full", "[modes]"),
        selected_events=_strings(modes, "selected", "[modes]"),
        full_triggers=_rows(data, "full_triggers"),
        lint_only_tables=lint_only,
        no_test=_rows(data, "no_test"),
        scanners=_rows(data, "scanners"),
        maps=_rows(data, "map"),
        symbol_hubs=tuple(hubs),
        shards=shards,
        conftest=tree.get("conftest", ""),
        caller_depth=data.get("symbols", {}).get("caller_depth", 1),
        reference_roots=_strings(data.get("symbols", {}), "reference_roots", "[symbols]"),
        local_budget=data.get("local", {}).get("budget_seconds", 600.0),
        local_workers=data.get("local", {}).get("workers", 2),
        local_batch=data.get("local", {}).get("batch_files", 10),
        dispatch_workflows=_strings(data.get("dispatch_evidence", {}), "workflows", "[dispatch_evidence]"),
    )
    if not isinstance(config.local_budget, int | float) or config.local_budget < 0:
        raise PlanError("[local] budget_seconds must be a number of seconds, 0 or more")
    if not isinstance(config.local_workers, int) or config.local_workers < 0:
        raise PlanError("[local] workers must be an integer, 0 or more")
    if not isinstance(config.local_batch, int) or config.local_batch < 1:
        raise PlanError("[local] batch_files must be a positive integer")
    if not isinstance(config.caller_depth, int) or config.caller_depth < 1:
        raise PlanError("[symbols] caller_depth must be a positive integer")
    if not isinstance(config.conftest, str):
        raise PlanError("[tree] conftest must be a path")
    if not config.test_globs:
        raise PlanError("[tree] test_files must name at least one glob")
    if not config.shards:
        raise PlanError("the config needs at least one [shards.<os>] table")
    return config


def git(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, check=False)
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise PlanError(f"git {' '.join(args)} failed: {message}")
    return result.stdout


def rev_parse(repo: Path, rev: str) -> str:
    return git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").decode().strip()


class Tree:
    """The tracked files of one commit, with their contents read lazily in batches."""

    def __init__(self, repo: Path, rev: str) -> None:
        self.repo = repo
        self.rev = rev
        listing = git(repo, "ls-tree", "-r", "-z", "--name-only", rev)
        self.paths = sorted(p for p in listing.decode("utf-8", "replace").split("\0") if p)
        self.path_set = set(self.paths)
        self._text: dict[str, str] = {}
        self._lines: dict[str, list[str]] = {}

    def load(self, paths: list[str]) -> None:
        wanted = [p for p in paths if p not in self._text and p in self.path_set and "\n" not in p]
        if not wanted:
            return
        request = "".join(f"{self.rev}:{p}\n" for p in wanted).encode()
        out = git(self.repo, "cat-file", "--batch", stdin=request)
        pos = 0
        for p in wanted:
            end = out.index(b"\n", pos)
            header = out[pos:end].split()
            pos = end + 1
            if len(header) < 3 or header[1] != b"blob":
                self._text[p] = ""
                continue
            size = int(header[2])
            self._text[p] = out[pos : pos + size].decode("utf-8", "replace")
            pos += size + 1

    def lines(self, path: str) -> list[str]:
        if path not in self._lines:
            self._lines[path] = (self.text(path) or "").splitlines()
        return self._lines[path]

    def text(self, path: str) -> str | None:
        if path not in self.path_set:
            return None
        self.load([path])
        return self._text[path]


def module_names(path: str, roots: tuple[str, ...]) -> list[str]:
    if not path.endswith(".py"):
        return []
    names = []
    for root in roots:
        prefix = "" if root in ("", ".") else root.rstrip("/") + "/"
        if not path.startswith(prefix):
            continue
        parts = list(PurePosixPath(path[len(prefix) :]).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts.pop()
        if parts and all(part.isidentifier() for part in parts):
            names.append(".".join(parts))
    return names


def parse(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def line_text(lines: list[str], line: int) -> str:
    return lines[line - 1].strip() if 0 < line <= len(lines) else ""


def imported_modules(node: ast.Import | ast.ImportFrom, package: str, known: dict[str, str]) -> list[str]:
    found = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name in known:
                found.append(alias.name)
        return found
    base = node.module or ""
    if node.level:
        parts = package.split(".") if package else []
        keep = len(parts) - (node.level - 1)
        if keep < 0:
            return found
        base = ".".join([*parts[:keep], *([base] if base else [])])
    for alias in node.names:
        sub = f"{base}.{alias.name}" if base else alias.name
        if sub in known:
            found.append(sub)
        elif base in known and base not in found:
            found.append(base)
    return found


def resolve_dotted(value: str, known: dict[str, str]) -> str | None:
    parts = value.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in known:
            return candidate
    return None


def _normal(parts: tuple[str, ...]) -> tuple[str, ...] | None:
    out: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not out:
                return None
            out.pop()
        else:
            out.append(part)
    return tuple(out)


PathValue = tuple[bool, tuple[str, ...]]


class PathEvaluator:
    """Evaluates path expressions built from string constants, ``__file__`` and ``/``.

    A value is ``(anchored, parts)``: anchored parts are repository-relative because they
    were derived from the test file's own location; unanchored parts are assumed relative to
    the repository root, which is where the suite runs.
    """

    def __init__(self, file: str) -> None:
        self.file_parts = tuple(PurePosixPath(file).parts)
        self.env: dict[str, PathValue] = {}

    def value(self, node: ast.AST) -> PathValue | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if not node.value or any(c.isspace() for c in node.value):
                return None
            return (False, tuple(node.value.replace("\\", "/").split("/")))
        if isinstance(node, ast.Name):
            return self.env.get(node.id)
        if isinstance(node, ast.Attribute):
            if node.attr == "parent":
                return self._up(self.value(node.value), 1)
            return None
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
                return self._up(self.value(node.value.value), node.slice.value + 1)
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self._join(self.value(node.left), [node.right])
        if isinstance(node, ast.Call):
            return self._call(node)
        return None

    def _up(self, base: PathValue | None, count: int) -> PathValue | None:
        if base is None or not base[0] or len(base[1]) < count:
            return None
        return (True, base[1][:-count])

    def _join(self, base: PathValue | None, args: list[ast.expr]) -> PathValue | None:
        if base is None:
            return None
        parts = base[1]
        for arg in args:
            value = self.value(arg)
            if value is None or value[0]:
                return None
            parts = parts + value[1]
        normal = _normal(parts)
        return None if normal is None else (base[0], normal)

    def _call(self, node: ast.Call) -> PathValue | None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name in PATH_CALLS:
            if not node.args:
                return (False, ())
            first = node.args[0]
            if isinstance(first, ast.Name) and first.id == "__file__":
                return self._join((True, self.file_parts), node.args[1:])
            return self._join(self.value(first), node.args[1:])
        if isinstance(func, ast.Attribute):
            if name in ("resolve", "absolute") and not node.args:
                return self.value(func.value)
            if name == "joinpath":
                return self._join(self.value(func.value), list(node.args))
            if name == "join" and isinstance(func.value, ast.Attribute) and func.value.attr == "path" and node.args:
                return self._join(self.value(node.args[0]), list(node.args[1:]))
            if name == "dirname" and node.args:
                return self._up(self.value(node.args[0]), 1)
        return None


def is_joined(node: ast.AST) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "joinpath":
            return True
        return (
            node.func.attr == "join" and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "path"
        )
    return False


def joined_base(node: ast.AST) -> ast.AST | None:
    """The operand a joined path extends: the left of ``/``, or the receiver or first argument of a join call."""
    if isinstance(node, ast.BinOp):
        return node.left
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "joinpath":
            return node.func.value
        return node.args[0] if node.args else None
    return None


def built_paths(nodes: list[ast.AST]) -> list[ast.expr]:
    """The outermost joined-path expressions, skipping a variable's value when the variable only seeds longer paths."""
    joined = [n for n in nodes if isinstance(n, ast.expr) and is_joined(n)]
    inner = set()
    seeds = set()
    for node in joined:
        base = joined_base(node)
        if base is not None and is_joined(base):
            inner.add(id(base))
        while base is not None and is_joined(base):
            base = joined_base(base)
        if isinstance(base, ast.Name):
            seeds.add(base.id)
    seeded_values = set()
    for node in nodes:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id in seeds:
            seeded_values.add(id(node.value))
    return [n for n in joined if id(n) not in inner and id(n) not in seeded_values]


Site = tuple[str, int]


@dataclass(frozen=True)
class Statement:
    """One top-level statement of a module, as the symbol rules see it."""

    kind: str
    names: tuple[str, ...]
    start: int
    end: int
    commands: tuple[str, ...] = ()
    uses: frozenset[str] = frozenset()
    typing_only: bool = False

    @property
    def label(self) -> str:
        return ", ".join(self.names)


def command_names(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> tuple[str, ...]:
    """The command names a click ``command`` or ``group`` decorator gives a function."""
    for decorator in node.decorator_list:
        call = decorator if isinstance(decorator, ast.Call) else None
        func = call.func if call is not None else decorator
        if not isinstance(func, ast.Attribute) or func.attr not in COMMAND_DECORATORS:
            continue
        if call is not None:
            if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                return (call.args[0].value,)
            for keyword in call.keywords:
                if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                    return (str(keyword.value.value),)
        default = node.name.lower().replace("_", "-")
        stripped = [default[: -len(suffix)] for suffix in CLICK_SUFFIXES if default.endswith(suffix)]
        return (default, *stripped)
    return ()


def bound_names(node: ast.stmt) -> tuple[str, ...]:
    if isinstance(node, ast.Import):
        return tuple(alias.asname or alias.name.split(".")[0] for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        return tuple(alias.asname or alias.name for alias in node.names if alias.name != "*")
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign | ast.AugAssign):
        targets = [node.target]
    return tuple(n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name))


def import_bindings(module: ast.Module) -> dict[str, tuple]:
    """Each name a module's top-level imports bind, with what it binds to and whether only under ``TYPE_CHECKING``.

    The typing-only flag is part of the binding: a name moved into or out of a ``TYPE_CHECKING``
    block stops or starts existing at runtime, so that move is a change.
    """
    found: dict[str, tuple] = {}
    nodes: list[tuple[ast.stmt, bool]] = []
    for node in module.body:
        if isinstance(node, ast.If) and is_type_checking(node.test):
            nodes += [(inner, True) for inner in node.body]
        else:
            nodes.append((node, False))
    for node, typing_only in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name if alias.asname else ""
                found[alias.asname or alias.name.split(".")[0]] = ("import", target, typing_only)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    found[alias.asname or alias.name] = ("from", node.level, node.module or "", alias.name, typing_only)
    return found


def is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def annotation_profile(module: ast.Module) -> tuple[set[str], set[str]]:
    """Names used at runtime, and names used in annotations or a ``TYPE_CHECKING`` block, string annotations included."""
    roots: list[ast.AST] = []
    for node in ast.walk(module):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            arguments = node.args
            every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
            every += [arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None]
            roots += [arg.annotation for arg in every if arg.annotation is not None]
            if node.returns is not None:
                roots.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
        elif isinstance(node, ast.If) and is_type_checking(node.test):
            roots += node.body
    inside: set[int] = set()
    annotation: set[str] = set()
    for root in roots:
        for inner in ast.walk(root):
            inside.add(id(inner))
            if isinstance(inner, ast.Name):
                annotation.add(inner.id)
            elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                annotation.update(IDENTIFIER.findall(inner.value))
    runtime = {n.id for n in ast.walk(module) if isinstance(n, ast.Name) and id(n) not in inside}
    return runtime, annotation


def statements(module: ast.Module) -> list[Statement]:
    found = []
    for node in module.body:
        start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
        end = node.end_lineno or node.lineno
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            uses = frozenset(n.id for n in ast.walk(node) if isinstance(n, ast.Name)) - {node.name}
            found.append(Statement("def", (node.name,), start, end, command_names(node), uses))
        elif isinstance(node, ast.Import | ast.ImportFrom):
            found.append(Statement("import", bound_names(node), start, end))
        elif isinstance(node, ast.If) and is_type_checking(node.test) and not node.orelse:
            imports = [inner for inner in node.body if isinstance(inner, ast.Import | ast.ImportFrom)]
            if len(imports) == len(node.body):
                names = tuple(name for inner in imports for name in bound_names(inner))
                found.append(Statement("import", names, start, end, typing_only=True))
            else:
                found.append(Statement("other", (), start, end))
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            found.append(Statement("bind", bound_names(node), start, end))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            found.append(Statement("doc", (), start, end))
        else:
            found.append(Statement("other", (), start, end))
    return found


def changed_lines(repo: Path, base: str, head: str, path: str) -> tuple[set[int], set[int]]:
    """The line numbers a diff removes from the base side and adds on the head side."""
    out = git(repo, "diff", "-U0", "--no-renames", "--no-color", base, head, "--", path).decode("utf-8", "replace")
    old: set[int] = set()
    new: set[int] = set()
    for match in HUNK.finditer(out):
        old_start, old_count = int(match[1]), int(match[2] or 1)
        new_start, new_count = int(match[3]), int(match[4] or 1)
        old.update(range(old_start, old_start + old_count))
        new.update(range(new_start, new_start + new_count))
    return old, new


Touched = tuple[Statement, int, int]


def touched(stmts: list[Statement], lines: list[str], changed: set[int]) -> list[Touched]:
    """The statements holding a changed line that is neither blank nor a comment, with the changed range."""
    significant = sorted(
        n for n in changed if 0 < n <= len(lines) and lines[n - 1].strip() and not lines[n - 1].lstrip().startswith("#")
    )
    found = []
    for stmt in stmts:
        hit = [n for n in significant if stmt.start <= n <= stmt.end]
        if hit:
            found.append((stmt, hit[0], hit[-1]))
    return found


def span(low: int, high: int) -> str:
    return f"line {low}" if low == high else f"lines {low}-{high}"


@dataclass
class Index:
    """What every test file and helper in one tree references, keyed for lookup by changed path."""

    tree: Tree
    config: Config
    test_files: list[str] = field(default_factory=list)
    helpers: list[str] = field(default_factory=list)
    known: dict[str, str] = field(default_factory=dict)
    imports: dict[str, list[Site]] = field(default_factory=dict)
    helper_edges: dict[str, list[tuple[str, Site]]] = field(default_factory=dict)
    string_refs: dict[str, list[Site]] = field(default_factory=dict)
    path_tokens: dict[str, list[Site]] = field(default_factory=dict)
    joined: dict[str, list[Site]] = field(default_factory=dict)
    basenames: dict[str, list[Site]] = field(default_factory=dict)
    strings: dict[str, list[Site]] = field(default_factory=dict)
    _words: dict[str, dict[str, int]] | None = None
    helper_set: set[str] = field(default_factory=set)
    source_importers: dict[str, list[tuple[str, int]]] | None = None

    @classmethod
    def build(cls, tree: Tree, config: Config) -> Index:
        index = cls(tree, config)
        index.test_files = [p for p in tree.paths if first_match(p, config.test_globs)]
        tests = set(index.test_files)
        index.helpers = [
            p
            for p in tree.paths
            if p.endswith(".py")
            and p not in tests
            and PurePosixPath(p).name != "conftest.py"
            and first_match(p, config.helper_globs)
        ]
        index.helper_set = set(index.helpers)
        for p in tree.paths:
            for name in module_names(p, config.import_roots):
                index.known.setdefault(name, p)
        tree.load(index.test_files + index.helpers)
        for p in index.helpers:
            index._scan_helper(p)
        for p in index.test_files:
            index._scan_test(p)
        return index

    def package_of(self, path: str) -> str:
        names = module_names(path, (".",))
        return names[0].rpartition(".")[0] if names else ""

    def _scan_helper(self, path: str) -> None:
        module = parse(self.tree.text(path) or "")
        if module is None:
            return
        for node in ast.walk(module):
            if isinstance(node, ast.Import | ast.ImportFrom):
                for target in imported_modules(node, self.package_of(path), self.known):
                    self.helper_edges.setdefault(target, []).append((path, (path, node.lineno)))

    def _scan_test(self, path: str) -> None:
        text = self.tree.text(path) or ""
        for number, line in enumerate(text.splitlines(), 1):
            for token in set(PATH_TOKEN.findall(line)):
                for variant in {token, token.rstrip("."), token.removeprefix("./")}:
                    if variant:
                        self.path_tokens.setdefault(variant, []).append((path, number))
        module = parse(text)
        if module is None:
            return
        evaluator = PathEvaluator(path)
        nodes = list(ast.walk(module))
        assigns = sorted(
            (n for n in nodes if isinstance(n, ast.Assign | ast.AnnAssign) and n.value is not None),
            key=lambda n: (n.lineno, n.col_offset),
        )
        for node in assigns:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name) and node.value is not None:
                value = evaluator.value(node.value)
                if value is not None:
                    evaluator.env[targets[0].id] = value
        package = self.package_of(path)
        for node in nodes:
            if isinstance(node, ast.Import | ast.ImportFrom):
                for target in imported_modules(node, package, self.known):
                    self.imports.setdefault(target, []).append((path, node.lineno))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self._scan_string(path, node.value, node.lineno)
        for node in built_paths(nodes):
            value = evaluator.value(node)
            if value is not None and value[1]:
                self.joined.setdefault("/".join(value[1]), []).append((path, node.lineno))

    def _scan_string(self, path: str, value: str, line: int) -> None:
        if len(value) > 300 or any(c.isspace() for c in value):
            return
        if DOTTED.match(value):
            target = resolve_dotted(value, self.known)
            if target is not None:
                self.string_refs.setdefault(target, []).append((path, line))
        self.strings.setdefault(value, []).append((path, line))
        base = value.replace("\\", "/").rsplit("/", 1)[-1]
        if base:
            self.basenames.setdefault(base, []).append((path, line))

    def words(self) -> dict[str, dict[str, int]]:
        """Identifier -> test file -> the first line naming it."""
        if self._words is None:
            words: dict[str, dict[str, int]] = {}
            for test in self.test_files:
                for number, line in enumerate(self.tree.lines(test), 1):
                    for word in IDENTIFIER.findall(line):
                        words.setdefault(word, {}).setdefault(test, number)
            self._words = words
        return self._words

    def is_test(self, path: str) -> bool:
        return first_match(path, self.config.test_globs) is not None

    def is_helper(self, path: str) -> bool:
        return path in self.helper_set

    def importers(self) -> dict[str, list[tuple[str, int]]]:
        """Source module name -> the non-test files importing it, with the line."""
        if self.source_importers is None:
            graph: dict[str, list[tuple[str, int]]] = {}
            tests = set(self.test_files) | set(self.helpers)
            sources = [
                p
                for p in self.tree.paths
                if module_names(p, self.config.import_roots) and p not in tests and not p.endswith("conftest.py")
            ]
            self.tree.load(sources)
            for p in sources:
                module = parse(self.tree.text(p) or "")
                if module is None:
                    continue
                for node in ast.walk(module):
                    if isinstance(node, ast.Import | ast.ImportFrom):
                        for target in imported_modules(node, self.package_of(p), self.known):
                            if self.known.get(target) != p:
                                graph.setdefault(target, []).append((p, node.lineno))
            self.source_importers = graph
        return self.source_importers


ATTRIBUTE_BUILTINS = {"setattr", "getattr", "delattr", "hasattr"}
ATTRIBUTE_METHODS = {"setattr", "delattr", "object"}
DYNAMIC_BUILTINS = {"exec", "eval", "compile", "__import__"}
UNIT_KINDS = {"hook": "a pytest hook", "autouse": "an autouse fixture", "fixture": "a fixture", "helper": "a helper"}


@dataclass
class Unit:
    """One top-level function or class of the root conftest, as the reach rule sees it."""

    name: str
    kind: str
    fixture: str = ""
    refs: dict[tuple[str, str], int] = field(default_factory=dict)
    words: dict[str, int] = field(default_factory=dict)


@dataclass
class ConftestGraph:
    """D-12: what each part of the root conftest names, and what the conftest imports when it loads.

    ``module`` is the conftest's import-time code: every top-level statement but a function or
    class body, with the decorators, defaults and annotations of those. ``unknown`` maps a module
    path, or ``*`` for any module, to the first construct the analysis cannot follow.
    """

    units: dict[str, Unit] = field(default_factory=dict)
    module: Unit = field(default_factory=lambda: Unit("import-time code", "module"))
    unknown: dict[str, tuple[int, str]] = field(default_factory=dict)
    exported: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    seeds: set[str] = field(default_factory=set)
    used: set[str] = field(default_factory=set)

    def reach(self, targets: set[tuple[str, str]]) -> dict[str, tuple[int, str, str]]:
        """Each unit reaching a target, or ``module`` for import-time code: the line, the name it reaches and how."""
        found: dict[str, tuple[int, str, str]] = {}
        parts = [*self.units.values(), self.module]
        for unit in parts:
            for target in sorted(targets & unit.refs.keys(), key=lambda t: unit.refs[t]):
                found.setdefault(unit.name, (unit.refs[target], target[1], target[1]))
        words = {alias: (target[1], alias) for target in targets for alias in self.exported.get(target, ())}
        grew = True
        while grew:
            grew = False
            for name, (_line, origin, _via) in list(found.items()):
                unit = self.units.get(name)
                if unit is not None:
                    words.setdefault(unit.name, (origin, unit.name))
                    if unit.fixture:
                        words.setdefault(unit.fixture, (origin, unit.name))
            for unit in parts:
                if unit.name in found:
                    continue
                hits = sorted((unit.words[word], word) for word in unit.words.keys() & words.keys())
                if hits:
                    line, word = hits[0]
                    found[unit.name] = (line, words[word][0], words[word][1])
                    grew = True
        return found

    def kind(self, name: str) -> str:
        return self.units[name].kind if name in self.units else "module"

    def names_in(self, path: str) -> set[str]:
        return {name for unit in [*self.units.values(), self.module] for p, name in unit.refs if p == path}


def dotted_name(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


def fixture_kind(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, str]:
    """``(kind, fixture name)`` of a conftest function: a hook, an autouse fixture, a fixture or a helper."""
    if node.name.startswith("pytest_"):
        return "hook", ""
    for decorator in node.decorator_list:
        call = decorator if isinstance(decorator, ast.Call) else None
        name = dotted_name(call.func if call is not None else decorator) or ""
        if name.endswith("hookimpl"):
            return "hook", ""
        if name.split(".")[-1] != "fixture":
            continue
        fixture, autouse = node.name, False
        for keyword in call.keywords if call is not None else []:
            if keyword.arg == "autouse":
                autouse = not (isinstance(keyword.value, ast.Constant) and keyword.value.value is False)
            elif keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                fixture = str(keyword.value.value)
        return ("autouse" if autouse else "fixture"), fixture
    return "helper", ""


def import_time_parts(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    arguments = node.args
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    every += [arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None]
    parts: list[ast.AST] = [*node.decorator_list, *arguments.defaults]
    parts += [value for value in arguments.kw_defaults if value is not None]
    parts += [arg.annotation for arg in every if arg.annotation is not None]
    return parts + ([node.returns] if node.returns is not None else [])


def top_level_imports(body: list[ast.stmt]) -> list[ast.Import | ast.ImportFrom]:
    """The imports a module runs when it loads: outside any function or class, and not under ``TYPE_CHECKING``."""
    found: list[ast.Import | ast.ImportFrom] = []
    for node in body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            found.append(node)
        elif isinstance(node, ast.If):
            found += top_level_imports(node.orelse if is_type_checking(node.test) else node.body + node.orelse)
        elif isinstance(node, ast.Try | ast.TryStar):
            for block in (node.body, node.orelse, node.finalbody, *(h.body for h in node.handlers)):
                found += top_level_imports(block)
        elif isinstance(node, ast.With | ast.AsyncWith):
            found += top_level_imports(node.body)
    return found


class ConftestScanner:
    """Builds a :class:`ConftestGraph` from the root conftest's syntax tree."""

    def __init__(self, module: ast.Module, known: dict[str, str], package: str) -> None:
        self.known = known
        self.package = package
        self.graph = ConftestGraph()
        self.aliases: dict[str, str] = {}
        self.roots: set[str] = set()
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.aliases[alias.asname] = alias.name
                    else:
                        self.roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                base = self.import_base(node)
                for alias in node.names:
                    if alias.name == "*":
                        if base in known:
                            self.unknown(known[base], node.lineno, "a star import")
                    else:
                        self.aliases[alias.asname or alias.name] = f"{base}.{alias.name}" if base else alias.name
        for node in top_level_imports(module.body):
            for target in imported_modules(node, package, known):
                self.graph.seeds.add(known[target])
            if isinstance(node, ast.ImportFrom):
                base = self.import_base(node)
                for alias in node.names:
                    resolved = self.resolve(f"{base}.{alias.name}") if base and alias.name != "*" else None
                    if resolved is not None and resolved[1] is not None:
                        self.graph.exported.setdefault(resolved, set()).add(alias.asname or alias.name)
        for node in module.body:
            self.statement(node)

    def import_base(self, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        parts = self.package.split(".") if self.package else []
        keep = len(parts) - (node.level - 1)
        return ".".join([*parts[: max(keep, 0)], *([node.module] if node.module else [])])

    def unknown(self, path: str, line: int, construct: str) -> None:
        self.graph.unknown.setdefault(path, (line, construct))

    def resolve(self, dotted: str, absolute: bool = False) -> tuple[str, str | None] | None:
        """The module path and the name in it that a reference reaches; the name is None for the module itself.

        ``absolute`` is for a dotted string such as a ``patch`` target, which names a module path
        and never a local alias.
        """
        parts = dotted.split(".")
        if not absolute and parts[0] in self.aliases:
            parts = [*self.aliases[parts[0]].split("."), *parts[1:]]
        elif not absolute and parts[0] not in self.roots:
            return None
        module = resolve_dotted(".".join(parts), self.known)
        if module is None:
            return None
        depth = len(module.split("."))
        path = self.known[module]
        self.graph.used.add(path)
        return path, parts[depth] if len(parts) > depth else None

    def statement(self, node: ast.stmt) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            kind, fixture = fixture_kind(node)
            unit = self.graph.units.setdefault(node.name, Unit(node.name, kind, fixture))
            self.scan(import_time_parts(node), self.graph.module)
            every = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            for arg in every:
                unit.words.setdefault(arg.arg, arg.lineno)
            self.scan(node.body, unit)
        elif isinstance(node, ast.ClassDef):
            unit = self.graph.units.setdefault(node.name, Unit(node.name, "helper"))
            self.scan([*node.decorator_list, *node.bases, *node.keywords], self.graph.module)
            for inner in node.body:
                if isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef):
                    self.scan(import_time_parts(inner), self.graph.module)
                    self.scan(inner.body, unit)
                else:
                    self.scan([inner], self.graph.module)
        elif not isinstance(node, ast.Import | ast.ImportFrom):
            self.scan([node], self.graph.module)

    def scan(self, roots: list[ast.AST], unit: Unit) -> None:
        nodes = [inner for root in roots for inner in ast.walk(root)]
        allowed: set[int] = set()
        for node in nodes:
            if isinstance(node, ast.Attribute):
                allowed.add(id(node.value))
            elif isinstance(node, ast.Call) and self.attribute_call(node) and node.args:
                allowed.add(id(node.args[0]))
        for node in nodes:
            line = getattr(node, "lineno", 0)
            if isinstance(node, ast.Call):
                self.call(node, line, unit)
            elif isinstance(node, ast.Attribute | ast.Name) and isinstance(node.ctx, ast.Load):
                if isinstance(node, ast.Name):
                    unit.words.setdefault(node.id, line)
                dotted = dotted_name(node)
                resolved = self.resolve(dotted) if dotted is not None else None
                if resolved is None:
                    continue
                path, name = resolved
                if name == "__dict__":
                    self.unknown(path, line, "the module object passed on whole")
                elif name is not None:
                    unit.refs.setdefault((path, name), line)
                elif id(node) not in allowed:
                    self.unknown(path, line, "the module object passed on whole")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.isidentifier():
                    unit.words.setdefault(node.value, line)
                elif DOTTED.match(node.value):
                    resolved = self.resolve(node.value, absolute=True)
                    if resolved is not None and resolved[1] is not None:
                        unit.refs.setdefault((resolved[0], resolved[1]), line)

    @staticmethod
    def attribute_call(node: ast.Call) -> bool:
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in ATTRIBUTE_BUILTINS
        return isinstance(func, ast.Attribute) and func.attr in ATTRIBUTE_METHODS

    def call(self, node: ast.Call, line: int, unit: Unit) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        constant = bool(node.args) and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
        if isinstance(func, ast.Name) and name in DYNAMIC_BUILTINS:
            self.unknown("*", line, f"{name}()")
        elif name == "import_module":
            module = resolve_dotted(str(node.args[0].value), self.known) if constant else None
            self.unknown(self.known[module] if module else "*", line, "a dynamic import")
        elif name == "getfixturevalue" and not constant:
            self.unknown("*", line, "a computed fixture name")
        elif self.attribute_call(node) and node.args:
            dotted = dotted_name(node.args[0])
            resolved = self.resolve(dotted) if dotted is not None else None
            if resolved is None or resolved[1] is not None:
                return
            if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                unit.refs.setdefault((resolved[0], node.args[1].value), line)
            else:
                self.unknown(resolved[0], line, "a computed attribute name")


class Planner:
    def __init__(self, repo: Path, config: Config, head: Tree, base: Tree | None) -> None:
        self.repo = repo
        self.config = config
        self.head = Index.build(head, config)
        self.base_tree = base
        self._base_index: Index | None = None
        self.failures: list[dict[str, str]] = []
        self._statements: dict[tuple[str, str], list[Statement] | None] = {}
        self._conftest_graph: ConftestGraph | None = None
        self._conftest_imports: set[str] | None = None
        self._hub_references: dict[str, dict[str, Site]] = {}
        self._moved: dict[str, set[str]] = {}
        self._annotation_profiles: dict[str, tuple[set[str], set[str]]] = {}

    def base_index(self) -> Index:
        if self._base_index is None:
            if self.base_tree is None:
                raise PlanError("a deleted path needs a base commit")
            self._base_index = Index.build(self.base_tree, self.config)
        return self._base_index

    def site(self, index: Index, site: Site) -> tuple[str, str]:
        file, line = site
        return f"{file}:{line}", line_text(index.tree.lines(file), line)

    def reasons(self, path: str, status: str, as_if_changed: bool = False) -> list[Reason]:
        index = self.base_index() if status == "D" else self.head
        found: list[Reason] = []
        if index.is_test(path):
            if status == "D":
                found.append(Reason("deleted-test", path, path, "the test file was deleted; nothing is left to run"))
            else:
                found.append(Reason("changed-test", path, path, test=path))
        hub = path in self.config.symbol_hubs and status == "M"
        found += self.hub_reasons(path, as_if_changed) if hub else self.module_reasons(index, path)
        found += self.literal_reasons(index, path, convention=not hub)
        found += self.table_reasons(path, self.config.scanners, "scanner", index)
        found += self.table_reasons(path, self.config.maps, "map", index)
        return found

    def own_names(self, index: Index, path: str) -> list[str]:
        return [n for n in module_names(path, self.config.import_roots) if index.known.get(n) == path]

    def direct_reasons(self, index: Index, path: str, rule: str) -> list[Reason]:
        """Tests importing ``path``, naming it in a dotted string, or importing a helper that imports it."""
        found: list[Reason] = []
        for name in self.own_names(index, path):
            for site in index.imports.get(name, []):
                evidence, detail = self.site(index, site)
                found.append(Reason(rule, path, evidence, detail, site[0]))
            for site in index.string_refs.get(name, []):
                evidence, detail = self.site(index, site)
                found.append(Reason("patch-target", path, evidence, detail, site[0]))
            for helper, site in index.helper_edges.get(name, []):
                evidence, detail = self.site(index, site)
                for helper_name in self.own_names(index, helper):
                    for test_site in index.imports.get(helper_name, []):
                        test_evidence, _ = self.site(index, test_site)
                        note = f"{detail} (helper imported at {test_evidence})"
                        found.append(Reason(rule, path, evidence, note, test_site[0]))
        return found

    def module_reasons(self, index: Index, path: str) -> list[Reason]:
        rule = "test-helper" if index.is_helper(path) else "import"
        found = self.direct_reasons(index, path, rule)
        if self.own_names(index, path) and not found and not index.is_test(path) and not index.is_helper(path):
            found = self.nearest_importer(index, path)
        return found

    def nearest_importer(self, index: Index, path: str) -> list[Reason]:
        """Climb the source import graph from ``path`` until an importer has tests of its own."""
        graph = index.importers()
        found: list[Reason] = []
        seen = {path}
        frontier = [(path, [self.own_names(index, path)[0]])]
        while frontier:
            following = []
            for current, chain in frontier:
                for name in self.own_names(index, current):
                    for importer, _line in graph.get(name, []):
                        if importer in seen:
                            continue
                        seen.add(importer)
                        link = [*chain, next(iter(self.own_names(index, importer)), importer)]
                        if importer in self.config.symbol_hubs:
                            found += self.hub_import_reasons(index, path, importer, current, link)
                            continue
                        hits = self.direct_reasons(index, importer, "import")
                        for hit in hits:
                            found.append(Reason("nearest-importer", path, hit.evidence, " <- ".join(link), hit.test))
                        if not hits:
                            following.append((importer, link))
            frontier = following
        return found

    def module_statements(self, tree: Tree, path: str) -> list[Statement] | None:
        key = (tree.rev, path)
        if key not in self._statements:
            module = parse(tree.text(path) or "")
            self._statements[key] = None if module is None else statements(module)
        return self._statements[key]

    def changed_statements(self, path: str) -> list[Touched] | None:
        """The top-level statements a modified module's diff touches, on either side; None if a side does not parse."""
        if self.base_tree is None:
            return None
        sides = (self.base_tree, self.head.tree)
        found: list[Touched] = []
        before = self.module_statements(self.base_tree, path)
        after = self.module_statements(self.head.tree, path)
        if before is None or after is None:
            return None
        lines = changed_lines(self.repo, self.base_tree.rev, self.head.tree.rev, path)
        for tree, stmts, changed in zip(sides, (before, after), lines, strict=True):
            found += touched(stmts, tree.lines(path), changed)
        merged: dict[tuple, Touched] = {}
        for item in found:
            stmt = item[0]
            merged[(stmt.kind, stmt.names) if stmt.names else (stmt.kind, stmt.start)] = item
        return list(merged.values())

    def importer_tests(self, path: str) -> dict[str, Reason]:
        """Each test file importing the module at ``path``, with the first piece of evidence."""
        tests: dict[str, Reason] = {}
        for reason in self.direct_reasons(self.head, path, "import"):
            if reason.test is not None:
                tests.setdefault(reason.test, reason)
        return tests

    def naming(self, hub: str, name: str, among: dict[str, Reason], detail: str) -> list[Reason]:
        found = []
        for test, line in sorted(self.head.words().get(name, {}).items()):
            if test in among:
                found.append(Reason("symbol", hub, f"{test}:{line}", detail, test))
        return found

    def command_reasons(self, hub: str, stmt: Statement, detail: str) -> list[Reason]:
        found = []
        for command in stmt.commands:
            for test, line in self.head.strings.get(command, []):
                found.append(
                    Reason("command-name", hub, f"{test}:{line}", f"command {command} changed; {detail}", test)
                )
        return found

    def definition_reasons(
        self, hub: str, stmt: Statement, detail: str, among: dict[str, Reason], callers: bool
    ) -> list[Reason]:
        """Tests naming a definition or passing its command name; failing that, its first tested callers."""
        name = stmt.names[0]
        found = self.naming(hub, name, among, detail) + self.command_reasons(hub, stmt, detail)
        if found or not callers:
            return found
        return self.caller_walk(hub, stmt, detail, among)

    def callers_of(self, hub: str, name: str) -> list[Statement]:
        callers = {}
        for tree in (self.head.tree, self.base_tree):
            if tree is None:
                continue
            for caller in self.module_statements(tree, hub) or []:
                if caller.kind == "def" and name in caller.uses and caller.names[0] != name:
                    callers.setdefault(caller.names[0], caller)
        return list(callers.values())

    def caller_walk(self, hub: str, stmt: Statement, detail: str, among: dict[str, Reason]) -> list[Reason]:
        """Breadth-first up the callers inside the hub, each branch stopping at its first tested definition."""
        found: list[Reason] = []
        seen = {stmt.names[0]}
        frontier = [(stmt, [stmt.names[0]])]
        for _depth in range(self.config.caller_depth):
            following = []
            for current, chain in frontier:
                for caller in self.callers_of(hub, current.names[0]):
                    if caller.names[0] in seen:
                        continue
                    seen.add(caller.names[0])
                    path = [*chain, caller.names[0]]
                    note = f"{detail}; caller chain {' <- '.join(path)} named"
                    hits = self.naming(hub, caller.names[0], among, note) + self.command_reasons(hub, caller, note)
                    found += hits
                    if not hits:
                        following.append((caller, path))
            frontier = following
        return found

    def head_definitions(self, hub: str) -> set[str]:
        stmts = self.module_statements(self.head.tree, hub) or []
        return {stmt.names[0] for stmt in stmts if stmt.kind == "def"}

    def moved_bindings(self, hub: str) -> set[str]:
        """Names whose import binding differs between base and head: added, removed or rebound."""
        if self.base_tree is None:
            return set()
        if hub not in self._moved:
            sides = []
            for tree in (self.base_tree, self.head.tree):
                module = parse(tree.text(hub) or "")
                sides.append(import_bindings(module) if module is not None else {})
            before, after = sides
            self._moved[hub] = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
        return self._moved[hub]

    def head_bound(self, hub: str) -> set[str]:
        stmts = self.module_statements(self.head.tree, hub) or []
        return {name for stmt in stmts if stmt.kind in ("import", "bind", "def") for name in stmt.names}

    def hub_reference(self, hub: str, name: str, outside_only: bool = False) -> Site | None:
        """Where the head still names ``name`` through the hub: in the hub itself, or as the hub's attribute or import.

        A file under the reference roots counts when it writes ``<hub>.name`` (``main.name``,
        ``ai_cli.main.name``, a patch target) or imports ``name`` from the hub. A same-named
        symbol in another module is not a reference to the hub's.
        """
        if hub not in self._hub_references:
            references: dict[str, Site] = {}
            hub_lines = self.head.tree.lines(hub)
            for number, line in enumerate(hub_lines, 1):
                for word in IDENTIFIER.findall(line):
                    references.setdefault(f"self:{word}", (hub, number))
            modules = set(self.own_names(self.head, hub))
            last = {module.rsplit(".", 1)[-1] for module in modules}
            attribute = (
                re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(last))) + r")\.([A-Za-z_]\w*)") if last else None
            )
            roots = tuple(r.rstrip("/") + "/" for r in self.config.reference_roots)
            paths = [p for p in self.head.tree.paths if p.startswith(roots) and p != hub]
            self.head.tree.load(paths)
            for path in paths:
                text = self.head.tree.text(path) or ""
                if attribute is None or not any(word in text for word in last):
                    continue
                for number, line in enumerate(self.head.tree.lines(path), 1):
                    for match in attribute.finditer(line):
                        references.setdefault(match.group(1), (path, number))
                module = parse(text) if path.endswith(".py") else None
                for node in ast.walk(module) if module is not None else []:
                    if isinstance(node, ast.ImportFrom):
                        base = imported_modules(node, self.head.package_of(path), self.head.known)
                        if modules & set(base) or (node.module or "") in modules:
                            for alias in node.names:
                                references.setdefault(alias.name, (path, node.lineno))
            self._hub_references[hub] = references
        references = self._hub_references[hub]
        return references.get(name) if outside_only else references.get(f"self:{name}") or references.get(name)

    def annotation_only(self, hub: str, name: str) -> bool:
        """An import binding whose every use in the hub's head is inside an annotation, and that nothing imports via the hub."""
        if hub not in self._annotation_profiles:
            module = parse(self.head.tree.text(hub) or "")
            self._annotation_profiles[hub] = annotation_profile(module) if module is not None else (set(), set())
        runtime, annotation = self._annotation_profiles[hub]
        return name in annotation and name not in runtime and self.hub_reference(hub, name, outside_only=True) is None

    def declared_symbol(self, hub: str, name: str, detail: str) -> list[Reason] | None:
        """The [[map]] rows listing ``name`` under ``symbols`` for this hub, as reasons; None when no row does."""
        rows = [row for row in self.config.maps if name in row.symbols and first_match(hub, row.paths)]
        if not rows:
            return None
        found = []
        for row in rows:
            evidence = f"{self.config.path} [[map]] {row.name}: {name}"
            tests = [test for test in self.head.test_files if first_match(test, row.tests)]
            found += [Reason("map", hub, evidence, f"{detail}; {row.reason}", test) for test in tests]
            if not tests:
                found.append(Reason("map", hub, evidence, f"{detail}; {row.reason}"))
        return found

    def users_of(self, hub: str, name: str) -> list[Statement]:
        users = {}
        for tree in (self.head.tree, self.base_tree):
            if tree is None:
                continue
            for stmt in self.module_statements(tree, hub) or []:
                if stmt.kind == "def" and name in stmt.uses:
                    users.setdefault(stmt.names[0], stmt)
        return list(users.values())

    def bound_name_reasons(self, hub: str, name: str, detail: str, among: dict[str, Reason]) -> list[Reason]:
        found = self.naming(hub, name, among, detail)
        for user in self.users_of(hub, name):
            found += self.definition_reasons(hub, user, f"{detail}; used by {user.names[0]}", among, callers=False)
        return found

    def fail_symbol(self, hub: str, symbol: str, where: str) -> None:
        self.failures.append(
            {
                "path": hub,
                "symbol": symbol,
                "message": (
                    f"{hub}: symbol {symbol} changed ({where}) and no test names it, its command name or a "
                    f"caller within {self.config.caller_depth} calls of it. Add a test that reaches it, or "
                    f"declare it in {self.config.path}: list it under symbols in a [[map]] row for {hub}, "
                    "with the tests that cover it and a reason."
                ),
            }
        )

    def fail_deleted(self, hub: str, symbol: str, where: str, reference: str) -> None:
        self.failures.append(
            {
                "path": hub,
                "symbol": symbol,
                "message": f"{hub}: symbol {symbol} was deleted ({where}) but {reference} still names it.",
            }
        )

    def deleted_reasons(self, hub: str, name: str, detail: str, where: str) -> list[Reason]:
        reference = self.hub_reference(hub, name)
        if reference is None:
            return [Reason("deleted-unreferenced", hub, hub, f"{detail}; nothing names it through the hub")]
        self.fail_deleted(hub, name, where, f"{reference[0]}:{reference[1]}")
        return []

    def undeclared(self, hub: str, name: str, detail: str, where: str) -> list[Reason]:
        """A symbol no rule reached: mapped by a [[map]] row listing it, or a plan failure naming it."""
        declared = self.declared_symbol(hub, name, detail)
        if declared is None:
            self.fail_symbol(hub, name, where)
            return []
        return declared

    def every_importer(self, hub: str, among: dict[str, Reason], detail: str) -> list[Reason]:
        return [Reason("symbol", hub, reason.evidence, detail, test) for test, reason in sorted(among.items())]

    def hub_reasons(self, hub: str, as_if_changed: bool) -> list[Reason]:
        """D-4: select by the top-level statements of a symbol hub that the diff touches."""
        among = self.importer_tests(hub)
        if as_if_changed:
            return self.every_importer(hub, among, "every top-level statement treated as changed")
        changed = self.changed_statements(hub)
        if changed is None:
            return self.every_importer(hub, among, "the module does not parse on one side")
        if not [item for item in changed if item[0].kind != "doc"]:
            return [Reason("symbol", hub, hub, "only comments, blank lines or the module docstring changed")]
        found: list[Reason] = []
        imports_touched: list[str] = []
        for stmt, low, high in changed:
            where = span(low, high)
            if stmt.kind == "def" and stmt.names[0] not in self.head_definitions(hub):
                found += self.deleted_reasons(hub, stmt.label, f"symbol {stmt.label} deleted ({where})", where)
            elif stmt.kind == "def":
                reasons = self.definition_reasons(hub, stmt, f"symbol {stmt.label} changed ({where})", among, True)
                found += reasons or self.undeclared(hub, stmt.label, f"symbol {stmt.label} changed ({where})", where)
            elif stmt.kind in ("bind", "import"):
                bound = self.head_bound(hub)
                names = list(stmt.names)
                if stmt.kind == "import":
                    imports_touched.append(where)
                    names = [name for name in names if name in self.moved_bindings(hub)]
                for name in names:
                    detail = f"name {name} changed ({where})"
                    if stmt.kind == "import" and name not in bound:
                        found += self.deleted_reasons(hub, name, f"import of {name} removed ({where})", where)
                    elif stmt.kind == "import" and self.annotation_only(hub, name):
                        note = f"{detail}; used only in annotations, which the lint job's pyright checks"
                        found.append(Reason("annotation-only", hub, hub, note))
                    else:
                        reasons = self.bound_name_reasons(hub, name, detail, among)
                        found += reasons or self.undeclared(hub, name, detail, where)
            elif stmt.kind == "other":
                found += self.every_importer(hub, among, f"module-level statement changed at line {stmt.start}")
        if imports_touched and not self.moved_bindings(hub):
            note = f"import statements changed ({', '.join(imports_touched)}); no name they bind changed"
            found.append(Reason("symbol", hub, hub, note))
        return found

    def hub_import_reasons(self, index: Index, path: str, hub: str, module_path: str, link: list[str]) -> list[Reason]:
        """The nearest-importer climb reaching a hub continues as the hub's names bound from the module."""
        hub_module = parse(index.tree.text(hub) or "")
        if hub_module is None:
            return []
        among = self.importer_tests(hub)
        names = set(self.own_names(index, module_path))
        chain = " <- ".join(link)
        found: list[Reason] = []
        for node in hub_module.body:
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Import | ast.ImportFrom):
                    continue
                if not names & set(imported_modules(inner, index.package_of(hub), index.known)):
                    continue
                detail = f"{chain} (line {inner.lineno})"
                if inner is node:
                    for name in bound_names(inner):
                        found += self.bound_name_reasons(hub, name, f"{detail}, name {name}", among)
                else:
                    stmt = next(
                        (s for s in self.module_statements(index.tree, hub) or [] if s.start <= node.lineno <= s.end),
                        None,
                    )
                    if stmt is not None and stmt.kind == "def":
                        found += self.definition_reasons(hub, stmt, f"{detail}, inside {stmt.label}", among, True)
        return [Reason("nearest-importer", path, r.evidence, r.detail, r.test) for r in found]

    def conftest_graph(self) -> ConftestGraph | None:
        conftest = self.config.conftest
        if self._conftest_graph is None and conftest:
            module = parse(self.head.tree.text(conftest) or "")
            if module is not None:
                scanner = ConftestScanner(module, self.head.known, self.head.package_of(conftest))
                self._conftest_graph = scanner.graph
        return self._conftest_graph

    def conftest_imports(self, graph: ConftestGraph) -> set[str]:
        """Every module loading the root conftest imports: its own top-level imports, theirs, and their packages."""
        if self._conftest_imports is None:
            seen: set[str] = set()
            frontier = sorted(graph.seeds)
            while frontier:
                path = frontier.pop()
                if path in seen:
                    continue
                seen.add(path)
                for name in self.own_names(self.head, path):
                    parts = name.split(".")
                    frontier += [
                        self.head.known[p]
                        for p in (".".join(parts[:end]) for end in range(1, len(parts)))
                        if p in self.head.known
                    ]
                module = parse(self.head.tree.text(path) or "")
                for node in top_level_imports(module.body) if module is not None else []:
                    for target in imported_modules(node, self.head.package_of(path), self.head.known):
                        frontier.append(self.head.known[target])
            self._conftest_imports = seen
        return self._conftest_imports

    def fail_unknown(self, path: str, message: str) -> None:
        self.failures.append({"path": path, "message": message})

    def conftest_reach(self, path: str, status: str) -> tuple[Reason | None, list[Reason]]:
        """D-12: the tests reaching a change through the root conftest, or a global-impact reason when every test does."""
        graph = self.conftest_graph() if status == "M" else None
        if graph is None:
            return None, []
        loaded = path in self.conftest_imports(graph)
        if not loaded and path not in graph.used:
            return None, []
        conftest = self.config.conftest
        changed = self.changed_statements(path)
        if changed is None:
            self.fail_unknown(path, f"{path}: unknown impact: it does not parse on one side, and {conftest} uses it.")
            return None, []
        names: dict[str, str] = {}
        for stmt, low, high in changed:
            if stmt.kind == "other" and loaded:
                detail = f"module-level statement changed at line {stmt.start}, which runs when {conftest} loads"
                return Reason("global-impact", path, f"{path}:{stmt.start}", detail), []
            bound = list(stmt.names)
            if stmt.kind == "import":
                bound = [name for name in bound if name in self.moved_bindings(path)]
            elif stmt.kind == "other":
                bound = sorted(graph.names_in(path))
            for name in bound:
                names.setdefault(name, span(low, high))
        found = graph.reach({(path, name) for name in names})
        for unit, (line, origin, _via) in sorted(found.items(), key=lambda item: item[1][0]):
            kind = graph.kind(unit)
            if kind in ("hook", "autouse", "module"):
                what = "import-time code" if kind == "module" else f"{unit}, {UNIT_KINDS[kind]},"
                detail = f"{conftest} {what} reaches {origin}, changed ({names[origin]})"
                return Reason("global-impact", path, f"{conftest}:{line}", detail), []
        unknown = graph.unknown.get(path) or graph.unknown.get("*")
        if unknown is not None and names:
            line, construct = unknown
            self.fail_unknown(
                path,
                f"{path}: unknown impact: {conftest}:{line} reaches this module through {construct}, which the "
                "planner cannot follow. Name the attribute in the conftest, or keep the change out of what it reaches.",
            )
            return None, []
        return None, self.reach_reasons(path, graph, found, names)

    def reach_reasons(
        self, path: str, graph: ConftestGraph, found: dict[str, tuple[int, str, str]], names: dict[str, str]
    ) -> list[Reason]:
        """The test files naming a conftest fixture or helper that reaches the change, directly or through a test helper."""
        conftest = self.config.conftest
        words: dict[str, tuple[str, str]] = {}
        for name, (_line, origin, _via) in sorted(found.items()):
            unit = graph.units[name]
            for word in sorted({unit.name, unit.fixture} - {""}):
                words.setdefault(word, (unit.name, origin))
        for (target, name), aliases in sorted(graph.exported.items()):
            if target == path and name in names:
                for alias in sorted(aliases):
                    words.setdefault(alias, (alias, name))
        if not words:
            return []
        for other in self.head.tree.paths:
            if PurePosixPath(other).name == "conftest.py" and other != conftest:
                hits = sorted(set(IDENTIFIER.findall(self.head.tree.text(other) or "")) & words.keys())
                if hits:
                    self.fail_unknown(
                        path,
                        f"{path}: unknown impact: {other} names {hits[0]}, which reaches this change through "
                        f"{conftest}, and the planner follows only the root conftest.",
                    )
                    return []
        found_reasons: list[Reason] = []
        index = self.head.words()
        for word, (unit, origin) in sorted(words.items()):
            detail = f"{conftest} {unit} reaches {origin}, changed ({names[origin]}); the test names {word}"
            for test, line in sorted(index.get(word, {}).items()):
                found_reasons.append(Reason("conftest-reach", path, f"{test}:{line}", detail, test))
        helpers = {
            helper
            for helper in self.head.helpers
            if set(IDENTIFIER.findall(self.head.tree.text(helper) or "")) & words.keys()
        }
        frontier = sorted(helpers)
        while frontier:
            helper = frontier.pop()
            for name in self.own_names(self.head, helper):
                for importer, _site in self.head.helper_edges.get(name, []):
                    if importer not in helpers:
                        helpers.add(importer)
                        frontier.append(importer)
        origins = ", ".join(sorted({origin for _unit, origin in words.values()}))
        for helper in sorted(helpers):
            detail = f"{conftest} reaches {origins}, changed; through the test helper {helper}"
            for name in self.own_names(self.head, helper):
                for site in self.head.imports.get(name, []):
                    evidence, _ = self.site(self.head, site)
                    found_reasons.append(Reason("conftest-reach", path, evidence, detail, site[0]))
        return found_reasons

    def literal_reasons(self, index: Index, path: str, convention: bool = True) -> list[Reason]:
        found = []
        for site in index.path_tokens.get(path, []):
            if site[0] == path:
                continue
            evidence, detail = self.site(index, site)
            found.append(Reason("path-literal", path, evidence, detail, site[0]))
        parts = PurePosixPath(path).parts
        for end in range(len(parts), 0, -1):
            joined = "/".join(parts[:end])
            for site in index.joined.get(joined, []):
                evidence, _ = self.site(index, site)
                found.append(Reason("joined-path", path, evidence, joined, site[0]))
        if convention and not index.is_test(path):
            stem = PurePosixPath(path).stem
            for test in index.test_files:
                name = PurePosixPath(test).name
                if name == f"test_{stem}.py" or name.startswith(f"test_{stem}_"):
                    found.append(Reason("name-convention", path, test, f"stem {stem}", test))
        if any(path.startswith(d.rstrip("/") + "/") for d in self.config.fixture_dirs):
            for site in index.basenames.get(PurePosixPath(path).name, []):
                if site[0] == path:
                    continue
                evidence, detail = self.site(index, site)
                found.append(Reason("fixture-name", path, evidence, detail, site[0]))
        return found

    def table_reasons(self, path: str, rows: tuple[Row, ...], rule: str, index: Index) -> list[Reason]:
        found = []
        table = "map" if rule == "map" else "scanners"
        for row in rows:
            pattern = first_match(path, row.paths)
            if pattern is None or row.symbols:
                continue
            evidence = f"{self.config.path} [[{table}]] {row.name}: {pattern}"
            for test in self.head.test_files:
                if first_match(test, row.tests):
                    found.append(Reason(rule, path, evidence, row.reason, test))
        return found

    def full_trigger(self, path: str, status: str, as_if_changed: bool) -> tuple[Row | None, Reason] | None:
        for row in self.config.full_triggers:
            pattern = first_match(path, row.paths)
            if pattern is None:
                continue
            evidence = f"{self.config.path} [[full_triggers]] {row.name}: {pattern}"
            tables = self.config.lint_only_tables.get(path)
            if tables and status == "M" and self.only_tables_changed(path, tables, as_if_changed):
                return None
            return row, Reason("global-impact", path, evidence, row.reason)
        return None

    def bounded_reasons(self, row: Row, trigger: Reason) -> list[Reason]:
        found = [
            Reason("bounded-trigger", trigger.changed_path, trigger.evidence, row.reason, test)
            for test in self.head.test_files
            if first_match(test, row.tests)
        ]
        if not found:
            self.failures.append(
                {
                    "path": trigger.changed_path,
                    "message": (
                        f"{trigger.changed_path}: [[full_triggers]] row {row.name} in {self.config.path} names "
                        f"tests ({', '.join(row.tests)}) that match no test file. Fix the row's tests."
                    ),
                }
            )
        return found

    def only_tables_changed(self, path: str, tables: tuple[str, ...], as_if_changed: bool) -> bool:
        if as_if_changed or self.base_tree is None:
            return False
        sides = []
        for tree in (self.base_tree, self.head.tree):
            try:
                data = tomllib.loads(tree.text(path) or "")
            except tomllib.TOMLDecodeError:
                return False
            for dotted in tables:
                *parents, last = dotted.split(".")
                node = data
                for key in parents:
                    node = node.get(key, {}) if isinstance(node, dict) else {}
                if isinstance(node, dict):
                    node.pop(last, None)
            sides.append(data)
        return sides[0] == sides[1]

    def lint_only(self, path: str, status: str) -> Reason | None:
        tables = self.config.lint_only_tables.get(path)
        if not tables or status != "M":
            return None
        return Reason(
            "lint-only",
            path,
            f"{self.config.path} [[lint_only_tables]] {path}",
            f"only {', '.join(tables)} changed; the lint job covers them",
        )

    def no_test(self, path: str) -> Reason | None:
        for row in self.config.no_test:
            pattern = first_match(path, row.paths)
            if pattern is not None:
                return Reason("no_test", path, f"{self.config.path} [[no_test]] {row.name}: {pattern}", row.reason)
        return None


def unmapped_message(path: str, config: str) -> str:
    return (
        f"{path}: no rule maps this path to a test file. Add a test that reads it, or declare it in "
        f"{config} under [[no_test]] or a [[map]] row, with a reason."
    )


def global_impact_message(path: str, detail: str, workflows: tuple[str, ...]) -> str:
    names = ", ".join(workflows) or "the CI workflows (none is listed under [dispatch_evidence])"
    return (
        f"{path}: this change reaches every test ({detail}), and a pull request never runs the whole "
        f"suite automatically. It waits until green workflow_dispatch full runs of {names} exist on a "
        "commit with the same tree as the commit under test. Bring the branch up to date with main, "
        "dispatch each workflow on it (gh workflow run <workflow> -r <branch>), then re-run this check; "
        "if main moves first, update the branch and dispatch again."
    )


class EvidenceError(Exception):
    """The dispatched runs could not be read or did not prove the tree."""


class ApiError(Exception):
    """A GitHub REST API read failed; ``code`` is the HTTP status, or None when no answer came."""

    def __init__(self, code: int | None, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def api_json(api: str, token: str, path: str) -> object:
    request = urllib.request.Request(
        f"{api.rstrip('/')}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise ApiError(exc.code, str(exc.code)) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ApiError(None, type(exc).__name__) from None


def dispatched_runs(api: str, github_repo: str, token: str, workflow: str) -> list[dict]:
    path = f"/repos/{github_repo}/actions/workflows/{workflow}/runs?event=workflow_dispatch&status=success&per_page=100"
    try:
        data = api_json(api, token, path)
    except ApiError as exc:
        if exc.code is not None:
            raise EvidenceError(f"the Actions API answered {exc.code} for the runs of {workflow}") from None
        raise EvidenceError(f"the runs of {workflow} could not be read: {exc}") from None
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        raise EvidenceError(f"the Actions API returned no workflow_runs list for {workflow}")
    return runs


def proving_run(runs: list[dict], workflow: str, tree: str) -> dict | None:
    for item in runs:
        if not isinstance(item, dict):
            continue
        head = item.get("head_commit") if isinstance(item.get("head_commit"), dict) else {}
        if (
            item.get("event") == "workflow_dispatch"
            and item.get("status") == "completed"
            and item.get("conclusion") == "success"
            and item.get("path") == f".github/workflows/{workflow}"
            and head.get("tree_id") == tree
        ):
            return item
    return None


def dispatch_evidence(config: Config, github_repo: str | None, tree: str) -> dict:
    record: dict = {"accepted": False, "tree": tree, "runs": [], "problem": ""}
    token = os.environ.get("GITHUB_TOKEN", "")
    if not config.dispatch_workflows:
        record["problem"] = f"{config.path} lists no [dispatch_evidence] workflows"
    elif not github_repo or not token:
        record["problem"] = "no repository (-R) or GITHUB_TOKEN was given, so no dispatched run was read"
    if record["problem"]:
        return record
    api = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
    try:
        for workflow in config.dispatch_workflows:
            found = proving_run(dispatched_runs(api, github_repo, token, workflow), workflow, tree)
            if found is None:
                raise EvidenceError(f"{workflow} has no green workflow_dispatch run on a commit with tree {tree}")
            record["runs"].append(
                {
                    "workflow": workflow,
                    "id": found.get("id"),
                    "head_sha": found.get("head_sha"),
                    "url": found.get("html_url", ""),
                }
            )
    except EvidenceError as exc:
        record["runs"] = []
        record["problem"] = str(exc)
        return record
    record["accepted"] = True
    return record


MERGE_QUEUE_REF = "mergify/merge-queue/"
METADATA_SUMMARY = "<summary>Metadata for CI tooling, read by <code>mergify ci</code></summary>"
COMMIT_ID = re.compile(r"^[0-9a-f]{40}$")
YAML_KEY = re.compile(r"^([A-Za-z_][\w-]*):(?: (.*))?$")
YAML_PLAIN = re.compile(r"^[A-Za-z0-9_./+-][^#:]*$")


MERGIFY_LOGIN = "mergify[bot]"


class CandidateError(Exception):
    """The merge-queue draft or a batch pull request could not be read, so the plan fails closed."""


class NotCandidate(Exception):
    """The queue branch's pull request was not opened by Mergify on this repository: plan it as an ordinary one."""


def yaml_scalar(text: str, number: int) -> object:
    text = text.strip()
    if text == "[]":
        return []
    if text == "{}":
        return {}
    if text in {"true", "false"}:
        return text == "true"
    if text in {"null", "~"}:
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"" and "\\" not in text and text[0] not in text[1:-1]:
        return text[1:-1]
    if YAML_PLAIN.match(text) and not text.endswith(" "):
        return text
    raise CandidateError(f"the yaml metadata block does not parse: line {number}: {text!r} is not a plain value")


def yaml_block(lines: list[tuple[int, int, str]], i: int, indent: int) -> tuple[object, int]:
    """Parse the block mappings, block sequences and plain values Mergify's metadata block uses, nothing more."""
    if lines[i][2].startswith("-"):
        items: list[object] = []
        while i < len(lines) and lines[i][1] == indent and lines[i][2].startswith("-"):
            number, _, text = lines[i]
            rest = text[1:]
            if rest and not rest.startswith(" "):
                raise CandidateError(f"the yaml metadata block does not parse: line {number}: {text!r}")
            content = rest.lstrip()
            if not content:
                raise CandidateError(f"the yaml metadata block does not parse: line {number}: an empty item")
            if YAML_KEY.match(content):
                lines[i] = (number, indent + len(text) - len(content), content)
                value, i = yaml_block(lines, i, lines[i][1])
            else:
                value, i = yaml_scalar(content, number), i + 1
            items.append(value)
        return items, i
    mapping: dict[str, object] = {}
    while i < len(lines) and lines[i][1] == indent and not lines[i][2].startswith("-"):
        number, _, text = lines[i]
        match = YAML_KEY.match(text)
        if match is None or match.group(1) in mapping:
            raise CandidateError(f"the yaml metadata block does not parse: line {number}: {text!r}")
        i += 1
        if match.group(2) is not None and match.group(2).strip():
            value: object = yaml_scalar(match.group(2), number)
        elif i < len(lines) and (lines[i][1] > indent or (lines[i][1] == indent and lines[i][2].startswith("-"))):
            value, i = yaml_block(lines, i, lines[i][1])
        else:
            value = None
        mapping[match.group(1)] = value
    return mapping, i


def parse_metadata(body: object) -> dict:
    """Read the fenced yaml block of the draft's "Metadata for CI tooling" section; no prose is read."""
    if not isinstance(body, str) or not body:
        raise CandidateError("the draft pull request has no body")
    body = body.replace("\r\n", "\n")
    start = body.find(METADATA_SUMMARY)
    end = body.find("</details>", start)
    if start < 0 or end < 0:
        raise CandidateError("the draft body has no <details> section 'Metadata for CI tooling, read by mergify ci'")
    fence = re.search(r"^```yaml\n(.*?)^```$", body[start:end], re.DOTALL | re.MULTILINE)
    if fence is None:
        raise CandidateError("the draft body's metadata section has no fenced yaml block")
    lines = []
    for number, raw in enumerate(fence.group(1).split("\n"), 1):
        text = raw.rstrip()
        if not text.strip() or (raw == text and text in {"---", "..."}):
            continue
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise CandidateError(f"the yaml metadata block does not parse: line {number}: a tab indent")
        lines.append((number, len(text) - len(text.lstrip(" ")), text.lstrip(" ")))
    if not lines or lines[0][1] != 0:
        raise CandidateError("the yaml metadata block does not parse: it is empty or indented")
    data, i = yaml_block(lines, 0, 0)
    if i != len(lines):
        raise CandidateError(f"the yaml metadata block does not parse: line {lines[i][0]}: {lines[i][2]!r}")
    if not isinstance(data, dict):
        raise CandidateError("the yaml metadata block is not a mapping")
    batch = data.get("pull_requests")
    if not isinstance(batch, list) or not batch:
        raise CandidateError("the yaml metadata block's pull_requests is missing or empty")
    numbers = []
    for item in batch:
        value = item.get("number") if isinstance(item, dict) else None
        if type(value) is not int or value <= 0:
            raise CandidateError(f"a pull_requests entry of the yaml metadata block has no integer number: {item!r}")
        numbers.append(value)
    for key in ("queue_base_sha", "checking_base_sha"):
        if not isinstance(data.get(key), str) or not COMMIT_ID.match(data[key]):
            raise CandidateError(f"the yaml metadata block's {key} is not a 40-character commit id")
    return {
        "pull_requests": numbers,
        "queue_base_sha": data["queue_base_sha"],
        "checking_base_sha": data["checking_base_sha"],
    }


def is_candidate(event: str, head_ref: str) -> bool:
    return event == "pull_request" and head_ref.startswith(MERGE_QUEUE_REF)


def has_commit(repo: Path, sha: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True, check=False
    )
    return result.returncode == 0


def ensure_commits(repo: Path, shas: list[str]) -> None:
    """Fetch the commits a candidate needs, and its full history when the checkout is shallow."""
    missing = [sha for sha in dict.fromkeys(shas) if not has_commit(repo, sha)]
    shallow = git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true"
    if missing or shallow:
        unshallow = ["--unshallow"] if shallow else []
        subprocess.run(
            ["git", "-C", str(repo), "fetch", "--no-tags", "--quiet", *unshallow, "origin", *missing],
            capture_output=True,
            check=False,
        )
    absent = [sha for sha in missing if not has_commit(repo, sha)]
    if absent:
        raise CandidateError(f"commit {', '.join(absent)} is not in the repository and could not be fetched")


def pull_request(api: str, token: str, github_repo: str, number: int) -> dict:
    try:
        data = api_json(api, token, f"/repos/{github_repo}/pulls/{number}")
    except ApiError as exc:
        if exc.code is not None:
            raise CandidateError(f"the GitHub API answered {exc.code} for pull request #{number}") from None
        raise CandidateError(f"pull request #{number} could not be read: {exc}") from None
    if not isinstance(data, dict):
        raise CandidateError(f"the GitHub API returned no record for pull request #{number}")
    return data


def read_candidate(repo: Path, github_repo: str | None, draft: str) -> dict:
    """D-11: the batch under test, from the draft's yaml metadata, and each batch pull request's own paths."""
    token = os.environ.get("GITHUB_TOKEN", "")
    if not github_repo or not token:
        raise CandidateError("no repository (-R) or GITHUB_TOKEN was given, so the merge-queue draft was not read")
    if not draft.isdigit() or int(draft) <= 0:
        raise CandidateError("no draft pull request number (-N) was given, so the merge-queue draft was not read")
    api = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
    record = pull_request(api, token, github_repo, int(draft))
    user, head = record.get("user"), record.get("head")
    author = user.get("login") if isinstance(user, dict) else None
    source = head.get("repo") if isinstance(head, dict) else None
    head_repo = source.get("full_name") if isinstance(source, dict) else None
    if author != MERGIFY_LOGIN or head_repo != github_repo:
        raise NotCandidate(
            f"pull request #{draft} is by {author!r} from {head_repo!r}, not by {MERGIFY_LOGIN} from {github_repo}"
        )
    meta = parse_metadata(record.get("body"))
    batch = []
    for number in meta["pull_requests"]:
        record = pull_request(api, token, github_repo, number)
        shas = [
            side.get("sha") if isinstance(side, dict) else None for side in (record.get("base"), record.get("head"))
        ]
        if not all(isinstance(sha, str) and COMMIT_ID.match(sha) for sha in shas):
            raise CandidateError(f"the record of pull request #{number} has no base or head commit id")
        batch.append({"number": number, "base": shas[0], "head": shas[1]})
    try:
        ensure_commits(
            repo,
            [meta["queue_base_sha"], meta["checking_base_sha"]]
            + [pr[side] for pr in batch for side in ("base", "head")],
        )
        for pr in batch:
            own_base = git(repo, "merge-base", pr["base"], pr["head"]).decode().strip()
            pr["paths"] = {path for _, path in changed_paths(repo, own_base, pr["head"])}
    except PlanError as exc:
        raise CandidateError(str(exc)) from None
    return {"draft": int(draft), **meta, "batch": batch}


def merged_tree(repo: Path, base: str, head: str) -> tuple[str, str]:
    """The tree of ``head`` merged onto ``base``, or an empty tree and the reason there is none."""
    result = subprocess.run(
        ["git", "-C", str(repo), "merge-tree", "--write-tree", base, head], capture_output=True, check=False
    )
    tree = result.stdout.decode("utf-8", "replace").split("\n")[0].strip()
    if result.returncode == 0 and COMMIT_ID.match(tree):
        return tree, ""
    if result.returncode == 1:
        return "", f"{head} has a merge conflict with main ({base}) in git merge-tree"
    return "", f"git merge-tree {base} {head} failed: {result.stderr.decode('utf-8', 'replace').strip()}"


def candidate_evidence(repo: Path, config: Config, plan: dict, github_repo: str | None, candidate: dict) -> dict:
    """D-11(b): a batch pull request with a global path needs dispatched runs of its head merged onto main."""
    paths = {item["changed_path"] for item in plan["global_impact"]}
    records = []
    for pr in candidate["batch"]:
        if not paths & pr["paths"]:
            continue
        tree, problem = merged_tree(repo, candidate["queue_base_sha"], pr["head"])
        if problem:
            return {
                "accepted": False,
                "tree": "",
                "runs": [],
                "problem": f"pull request #{pr['number']}: {problem}, so no tree can be proved",
            }
        record = {**dispatch_evidence(config, github_repo, tree), "pull_request": pr["number"]}
        if not record["accepted"]:
            return record
        records.append(record)
    if len(records) == 1:
        return records[0]
    return {
        "accepted": True,
        "tree": ", ".join(r["tree"] for r in records),
        "runs": [run for r in records for run in r["runs"]],
        "problem": "",
        "pull_requests": [r["pull_request"] for r in records],
    }


def accept_dispatched(
    repo: Path, config: Config, plan: dict, github_repo: str | None, candidate: dict | None = None
) -> None:
    """D-10: a plan whose only blocker is global impact passes on green dispatched full runs of its tree."""
    if plan["event"] not in config.selected_events or not plan["global_impact"] or plan["unmapped"]:
        return
    if candidate is not None:
        evidence = candidate_evidence(repo, config, plan, github_repo, candidate)
    else:
        evidence = dispatch_evidence(
            config, github_repo, git(repo, "rev-parse", "--verify", f"{plan['head']}^{{tree}}").decode().strip()
        )
    plan["dispatch_evidence"] = evidence
    if evidence["accepted"]:
        plan["mode"] = "selected"
        plan["shards"] = shard_plan(config, len(plan["selected"]), False)


def shard_plan(config: Config, count: int, full: bool) -> dict[str, dict]:
    result = {}
    for os_name, (per, cap) in sorted(config.shards.items()):
        shards = cap if full else 0 if count == 0 else max(1, min(cap, math.ceil(count / per)))
        result[os_name] = {"count": shards, "shards": [f"{i}/{shards}" for i in range(1, shards + 1)]}
    return result


def changed_paths(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    out = git(repo, "diff", "--name-status", "--no-renames", "-z", base, head)
    fields = [f for f in out.decode("utf-8", "replace").split("\0") if f]
    return [(fields[i][0], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]


def build_plan(
    repo: Path,
    config: Config,
    event: str,
    to: str,
    base: str | None,
    all_tracked: bool = False,
    own: set[str] | None = None,
) -> dict:
    """Compute the plan as a JSON-ready dict; the command line and the inventory tests both call this.

    ``own``, for a merge-queue candidate, is the set of paths its batch pull requests change
    themselves. Any other changed path is ahead-only (D-11): it selects by its bounded rows, and a
    global or unknown impact on it neither fails the plan nor selects anything.
    """
    if event not in config.full_events + config.selected_events:
        raise PlanError(f"event {event!r} is in neither [modes] full nor [modes] selected of {config.path}")
    head_sha = rev_parse(repo, to)
    plan: dict = {
        "schema_version": SCHEMA_VERSION,
        "event": event,
        "mode": "selected",
        "base": None,
        "head": head_sha,
        "test_file_count": 0,
        "full_reasons": [],
        "global_impact": [],
        "changed": [],
        "selected": [],
        "unmapped": [],
    }
    head_tree = Tree(repo, head_sha)
    if event in config.full_events and not all_tracked:
        plan["mode"] = "full"
        plan["test_file_count"] = sum(1 for p in head_tree.paths if first_match(p, config.test_globs))
        plan["full_reasons"].append(
            {"rule": "event", "changed_path": "", "evidence": f"{config.path} [modes] full", "detail": event}
        )
        plan["shards"] = shard_plan(config, plan["test_file_count"], True)
        return plan
    if all_tracked:
        base_sha = head_sha
        changes = [("M", p) for p in head_tree.paths]
    else:
        base_ref = base if base is not None else f"{head_sha}^1"
        merge_base = git(repo, "merge-base", rev_parse(repo, base_ref), head_sha).decode().strip()
        base_sha = merge_base
        changes = changed_paths(repo, base_sha, head_sha)
    plan["base"] = base_sha
    base_tree = head_tree if base_sha == head_sha else Tree(repo, base_sha)
    planner = Planner(repo, config, head_tree, base_tree)
    plan["test_file_count"] = len(planner.head.test_files)
    head_tests = set(planner.head.test_files)
    selected: dict[str, list[Reason]] = {}
    for status, path in changes:
        ahead = own is not None and path not in own
        found = planner.full_trigger(path, status, all_tracked)
        row, trigger = found if found is not None else (None, None)
        derived: list[Reason] = []
        if trigger is None and not all_tracked:
            trigger, derived = planner.conftest_reach(path, status)
        if trigger is not None and (row is None or not row.tests) and ahead:
            plan["changed"].append(
                {
                    "path": path,
                    "status": status,
                    "rules": ["ahead-only"],
                    "selects": 0,
                    "ahead_only": True,
                    "note": f"global impact ({trigger.detail}) carried by a pull request ahead",
                }
            )
            continue
        if trigger is not None and (row is None or not row.tests):
            impact = trigger.as_json()
            impact["message"] = global_impact_message(path, trigger.detail, config.dispatch_workflows)
            plan["global_impact"].append(impact)
            plan["changed"].append({"path": path, "status": status, "rules": ["global-impact"], "selects": 0})
            if own is not None:
                plan["changed"][-1]["ahead_only"] = False
            continue
        reasons = derived + planner.reasons(path, status, all_tracked)
        if row is not None and trigger is not None:
            reasons = planner.bounded_reasons(row, trigger) + reasons
        fallback = planner.lint_only(path, status) if not reasons else None
        if not reasons and fallback is None:
            fallback = planner.no_test(path)
        if fallback is not None:
            reasons = [fallback]
        chosen = {r.test for r in reasons if r.test in head_tests}
        entry = {"path": path, "status": status, "rules": sorted({r.rule for r in reasons}), "selects": len(chosen)}
        if fallback is not None:
            entry["note"] = fallback.detail
        if own is not None:
            entry["ahead_only"] = ahead
        if ahead and (not reasons or planner.failures):
            entry["rules"] = sorted({*entry["rules"], "ahead-only"})
            entry.setdefault("note", "unknown impact carried by a pull request ahead")
        elif not reasons and not planner.failures:
            plan["unmapped"].append({"path": path, "message": unmapped_message(path, config.path)})
        plan["changed"].append(entry)
        if not ahead:
            plan["unmapped"] += planner.failures
        planner.failures = []
        for reason in reasons:
            if reason.test in head_tests:
                selected.setdefault(reason.test, [])
                if reason not in selected[reason.test]:
                    selected[reason.test].append(reason)
    plan["selected"] = [
        {"file": test, "reasons": [r.as_json() for r in reasons]} for test, reasons in sorted(selected.items())
    ]
    if plan["unmapped"] or plan["global_impact"]:
        plan["mode"] = "failed"
    plan["shards"] = shard_plan(config, 0 if plan["mode"] == "failed" else len(plan["selected"]), False)
    return plan


def describe(reason: dict) -> str:
    detail = f" ({reason['detail']})" if reason.get("detail") else ""
    return f"{reason['rule']}: {reason['changed_path']} at {reason['evidence']}{detail}"


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def markdown(plan: dict) -> str:
    total = plan["test_file_count"]
    lines = [f"## Test selection: {plan['mode']}", ""]
    queue = plan.get("merge_queue")
    if queue and queue["problem"]:
        lines += ["The plan failed closed on the merge-queue candidate.", "", f"- {cell(queue['problem'])}", ""]
    elif queue:
        ahead = sum(1 for item in plan["changed"] if item.get("ahead_only"))
        numbers = ", ".join(f"#{n}" for n in queue["pull_requests"])
        lines += [
            f"Merge-queue draft #{queue['draft']} tests {numbers} on main {queue['queue_base_sha']}. Global and "
            f"unknown impact are judged on that batch's own diff; {ahead} changed paths come only from the pull "
            "requests ahead.",
            "",
        ]
    if plan["mode"] == "failed":
        if plan["unmapped"]:
            lines += ["The plan failed: these changed paths have no mapping.", ""]
            lines += [f"- {cell(item['message'])}" for item in plan["unmapped"]]
        if plan.get("global_impact"):
            if plan["unmapped"]:
                lines.append("")
            lines += ["The plan failed closed: these changed paths reach every test.", ""]
            lines += [f"- {cell(item['message'])}" for item in plan["global_impact"]]
            if plan.get("dispatch_evidence"):
                lines += ["", f"Dispatched full runs: {cell(plan['dispatch_evidence']['problem'])}."]
    elif plan["mode"] == "full":
        lines.append(f"All {total} test files run.")
        lines.append("")
        lines += [f"- {cell(describe(r))}" for r in plan["full_reasons"]]
    else:
        if plan.get("dispatch_evidence", {}).get("accepted"):
            paths = ", ".join(item["changed_path"] for item in plan["global_impact"])
            runs = ", ".join(f"{r['workflow']} run {r['id']} ({r['url']})" for r in plan["dispatch_evidence"]["runs"])
            lines += [f"Global impact ({paths}) accepted on green dispatched full runs of this tree: {runs}.", ""]
        if not plan["selected"]:
            declared = []
            for item in plan["changed"]:
                note = f" ({item['note']})" if item.get("note") else ""
                declared.append(f"{item['path']} is {', '.join(item['rules'])}{note}")
            lines.append(f"0 of {total} test files selected: {'; '.join(declared) or 'no paths changed'}.")
        else:
            lines.append(f"{len(plan['selected'])} of {total} test files selected.")
            lines += ["", "| Test file | Reasons |", "|---|---|"]
            for item in plan["selected"]:
                reasons = "<br>".join(cell(describe(r)) for r in item["reasons"])
                lines.append(f"| {item['file']} | {reasons} |")
    if plan["changed"]:
        lines += ["", "| Changed path | Status | Rules | Selects |", "|---|---|---|---|"]
        for item in plan["changed"]:
            rules = ", ".join(item["rules"]) or "unmapped"
            lines.append(f"| {cell(item['path'])} | {item['status']} | {rules} | {item['selects']} |")
    shards = ", ".join(f"{os_name} {info['count']}" for os_name, info in plan["shards"].items())
    lines += ["", f"Shards: {shards}.", ""]
    return "\n".join(lines)


def repo_and_config(args: argparse.Namespace) -> tuple[Path, Config]:
    repo = Path(args.repo).resolve()
    config_path = Path(args.config) if args.config else repo / DEFAULT_CONFIG
    try:
        display = config_path.resolve().relative_to(repo).as_posix()
    except ValueError:
        display = str(config_path)
    return repo, load_config(config_path, display)


def github_outputs(plan: dict, os_name: str) -> str:
    shards = plan["shards"].get(os_name)
    if shards is None:
        raise PlanError(f"no [shards.{os_name}] table in the config, so there is no shard count for {os_name}")
    return f"mode={plan['mode']}\nshard_count={shards['count']}\nshards={json.dumps(shards['shards'], separators=(',', ':'))}\n"


def run_plan(args: argparse.Namespace) -> int:
    repo, config = repo_and_config(args)
    if args.github_output and not args.os:
        raise PlanError("--github-output needs --os, the OS whose shard count to write")
    candidate, problem = None, ""
    queued = not args.all_tracked and is_candidate(args.event, args.head_ref)
    if queued:
        try:
            candidate = read_candidate(repo, args.github_repo, args.pull_request)
        except CandidateError as exc:
            problem = str(exc)
        except NotCandidate as exc:
            queued = False
            print(f"select_tests: {exc}, so it is planned as an ordinary pull request", file=sys.stderr)
    base = args.base if args.base is not None or candidate is None else candidate["queue_base_sha"]
    own = set().union(*(pr["paths"] for pr in candidate["batch"])) if candidate else None
    plan = build_plan(repo, config, args.event, args.to, base, args.all_tracked, own)
    if queued:
        plan["merge_queue"] = {
            "draft": int(args.pull_request) if args.pull_request.isdigit() else None,
            "pull_requests": candidate["pull_requests"] if candidate else [],
            "queue_base_sha": candidate["queue_base_sha"] if candidate else "",
            "checking_base_sha": candidate["checking_base_sha"] if candidate else "",
            "problem": problem,
        }
    if problem:
        plan["mode"] = "failed"
        plan["shards"] = shard_plan(config, 0, False)
    elif not args.all_tracked:
        accept_dispatched(repo, config, plan, args.github_repo, candidate)
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as out:
            out.write(github_outputs(plan, args.os))
    if args.json:
        Path(args.json).write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    summary = markdown(plan)
    if args.markdown:
        Path(args.markdown).write_text(summary, encoding="utf-8")
    print(summary)
    if plan["mode"] == "failed":
        if problem:
            print(f"select_tests: merge-queue draft: {problem}", file=sys.stderr)
        for item in plan["unmapped"] + plan["global_impact"]:
            print(f"select_tests: {item['message']}", file=sys.stderr)
        if plan.get("dispatch_evidence"):
            print(f"select_tests: dispatched full runs: {plan['dispatch_evidence']['problem']}", file=sys.stderr)
        return 1
    return 0


def failing_files(junit: list[str], test_files: list[str]) -> tuple[list[str], list[str]]:
    """The test files with a failed or errored case in the JUnit reports, and the class names no file matched."""
    by_module = {}
    for test in test_files:
        for name in module_names(test, (".",)):
            by_module[name] = test
    files: set[str] = set()
    unresolved: set[str] = set()
    for report in junit:
        try:
            root = ElementTree.parse(report).getroot()
        except (OSError, ElementTree.ParseError) as exc:
            raise PlanError(f"cannot read the JUnit report {report}: {exc}") from exc
        for case in root.iter("testcase"):
            if case.find("failure") is None and case.find("error") is None:
                continue
            file = case.get("file", "").replace("\\", "/")
            if file in test_files:
                files.add(file)
                continue
            classname = case.get("classname", "")
            parts = classname.split(".")
            match = next(
                (
                    by_module[".".join(parts[:end])]
                    for end in range(len(parts), 0, -1)
                    if ".".join(parts[:end]) in by_module
                ),
                None,
            )
            if match is None:
                unresolved.add(classname or case.get("name", ""))
            else:
                files.add(match)
    return sorted(files), sorted(unresolved)


def classify(plan: dict, failing: list[str]) -> list[dict]:
    selected = {item["file"]: item["reasons"] for item in plan["selected"]}
    changed = [item["path"] for item in plan["changed"]]
    found = []
    for file in failing:
        if plan["mode"] == "full":
            reasons = "; ".join(describe(r) for r in plan["full_reasons"])
            found.append(
                {"file": file, "class": "selected on the PR", "detail": f"the plan ran the full suite: {reasons}"}
            )
        elif plan.get("global_impact"):
            paths = ", ".join(item["changed_path"] for item in plan["global_impact"])
            found.append(
                {
                    "file": file,
                    "class": "global impact",
                    "detail": (
                        f"the pull request changed {paths}, which reaches every test, so its plan selected "
                        "only the other paths and relied on dispatched full runs of its tree"
                    ),
                }
            )
        elif plan["mode"] == "failed":
            found.append(
                {"file": file, "class": "plan failed", "detail": "the pull request's plan failed, so it ran nothing"}
            )
        elif file in selected:
            reasons = "; ".join(describe(r) for r in selected[file])
            found.append({"file": file, "class": "selected on the PR", "detail": reasons})
        else:
            paths = ", ".join(f'"{p}"' for p in changed)
            found.append(
                {
                    "file": file,
                    "class": "not selected",
                    "changed_paths": changed,
                    "detail": (
                        f"no rule linked the changed paths ({', '.join(changed) or 'none'}) to it; "
                        f'a [[map]] row with paths = [{paths}] and tests = ["{file}"] would have selected it'
                    ),
                }
            )
    return found


def miss_markdown(report: dict) -> str:
    lines = [f"## Selection miss report: {report['event']} run at {report['head'][:12]}", ""]
    if not report["files"] and not report["unresolved"]:
        lines.append("No failing test file was found in the JUnit reports.")
    if report["files"]:
        lines += ["| Failing test file | Classification | Detail |", "|---|---|---|"]
        for item in report["files"]:
            lines.append(f"| {item['file']} | {item['class']} | {cell(item['detail'])} |")
    if report["unresolved"]:
        lines += ["", "Failing cases no test file matched: " + ", ".join(report["unresolved"])]
    lines.append("")
    return "\n".join(lines)


def run_miss_report(args: argparse.Namespace) -> int:
    repo, config = repo_and_config(args)
    head_sha = rev_parse(repo, args.to)
    tests = sorted(p for p in Tree(repo, head_sha).paths if first_match(p, config.test_globs))
    failing, unresolved = failing_files(args.junit, tests)
    report: dict = {"schema_version": SCHEMA_VERSION, "event": args.event, "head": head_sha, "base": None}
    green = rev_parse(repo, args.last_green) if args.last_green else None
    if green is not None and not changed_paths(repo, green, head_sha):
        report["base"] = green
        report["files"] = [
            {
                "file": file,
                "class": "environment drift",
                "detail": f"nothing changed since the last green run at {green}",
            }
            for file in failing
        ]
    else:
        base = green if green is not None else args.base
        plan = build_plan(repo, config, config.selected_events[0], head_sha, base)
        report["base"] = plan["base"]
        report["files"] = classify(plan, failing)
    report["unresolved"] = unresolved
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = miss_markdown(report)
    if args.markdown:
        Path(args.markdown).write_text(summary, encoding="utf-8")
    print(summary)
    return 0


def judge(plan_result: str, mode: str, shard_count: str, shards_result: str) -> tuple[bool, str]:
    """D-7: pass only on a successful plan with every shard passed, or with nothing selected for this OS."""
    if plan_result != "success":
        return False, f"the plan job did not succeed (result: {plan_result or 'none'}), so nothing was judged"
    if mode == "failed":
        return False, "the plan failed, so no test ran"
    if mode not in ("selected", "full"):
        return False, f"the plan reported no mode it knows ({mode or 'none'})"
    try:
        count = int(shard_count)
    except ValueError:
        return False, f"the plan reported no shard count ({shard_count or 'none'})"
    if count == 0:
        if shards_result in ("skipped", ""):
            return True, "the plan selected no test files for this OS, so no shard ran"
        return False, f"the plan selected nothing for this OS, yet its shards reported {shards_result}"
    if shards_result == "success":
        return True, f"all {count} shard(s) passed"
    if shards_result == "skipped":
        return False, f"the plan selected tests for {count} shard(s), but the shards were skipped"
    return False, f"a shard did not pass (result: {shards_result or 'none'})"


def run_verdict(args: argparse.Namespace) -> int:
    passed, reason = judge(args.plan_result, args.mode, args.shard_count, args.shards_result)
    lines = [f"## {args.os} tests: {'passed' if passed else 'failed'}", "", reason, ""]
    if args.plan and Path(args.plan).is_file():
        try:
            lines.append(markdown(json.loads(Path(args.plan).read_text(encoding="utf-8"))))
        except (ValueError, KeyError) as exc:
            lines.append(f"The plan file {args.plan} could not be read: {exc}")
    elif args.plan:
        lines.append(f"No plan file at {args.plan}; the plan job wrote none.")
    report = "\n".join(lines) + "\n"
    if args.summary:
        with Path(args.summary).open("a", encoding="utf-8") as out:
            out.write(report)
    print(report)
    return 0 if passed else 1


TIER_ONE_RULES = {"changed-test", "test-helper"}
WRAPPER_ENV = "SELECT_TESTS_WRAPPER"


def stop_group(proc: subprocess.Popen) -> None:
    """End a pytest run and everything it started: its process group on POSIX, its tree on Windows."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def run_pytest(repo: Path, plan_path: Path, files: list[str], workers: int, timeout: float | None) -> int | None:
    """Run pytest over ``files`` with the plan plugin; None when the timeout stopped it."""
    wrapper = shlex.split(os.environ.get(WRAPPER_ENV, ""), posix=os.name != "nt")
    wrapper = [part[1:-1] if len(part) > 1 and part[0] == part[-1] == '"' else part for part in wrapper]
    command = [
        *wrapper,
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "pytest_select_plan",
        f"--select-plan={plan_path}",
        "-n",
        str(workers),
        *files,
    ]
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(command, cwd=repo, creationflags=flags)
    else:
        proc = subprocess.Popen(command, cwd=repo, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    finally:
        stop_group(proc)


def tracked_tree_is_clean(repo: Path) -> bool:
    return not git(repo, "status", "--porcelain", "--untracked-files=no").strip()


def run_local(args: argparse.Namespace) -> int:
    repo, config = repo_and_config(args)
    to = args.to or os.environ.get("PRE_COMMIT_TO_REF") or "HEAD"
    head_sha = rev_parse(repo, to)
    plan = build_plan(repo, config, config.selected_events[0], head_sha, args.base)
    print(markdown(plan))
    if plan["unmapped"]:
        for item in plan["unmapped"]:
            print(f"selected-tests: {item['message']}", file=sys.stderr)
        print("selected-tests: the push is refused until every changed path maps.", file=sys.stderr)
        return 1
    if head_sha != rev_parse(repo, "HEAD"):
        print(f"selected-tests: ran nothing: the pushed commit {head_sha[:12]} is not HEAD; CI tests it.")
        return 0
    if not tracked_tree_is_clean(repo):
        print(
            "selected-tests: ran nothing: the working tree has uncommitted changes to tracked files; CI tests the pushed commit."
        )
        return 0
    tier_one = [i["file"] for i in plan["selected"] if TIER_ONE_RULES & {r["rule"] for r in i["reasons"]}]
    tier_two = [i["file"] for i in plan["selected"] if i["file"] not in tier_one]
    budget = config.local_budget if args.budget is None else args.budget
    workers = config.local_workers if args.workers is None else args.workers
    ran: list[str] = []
    left: list[str] = []
    failed = False
    with tempfile.TemporaryDirectory(prefix="select-tests-") as scratch:
        plan_path = Path(scratch) / "plan.json"
        local_plan = {**plan, "mode": "selected"} if plan["global_impact"] else plan
        plan_path.write_text(json.dumps(local_plan), encoding="utf-8")
        if tier_one:
            failed = run_pytest(repo, plan_path, tier_one, workers, None) != 0
            ran += tier_one
        started = time.monotonic()
        for start in range(0, len(tier_two), config.local_batch):
            batch = tier_two[start : start + config.local_batch]
            remaining = budget - (time.monotonic() - started)
            if failed or remaining <= 0:
                left += batch
                continue
            code = run_pytest(repo, plan_path, batch, workers, remaining)
            if code is None:
                left += batch
                continue
            failed = failed or code != 0
            ran += batch
    print(f"selected-tests: tier 1 ran {len(tier_one)} file(s): {', '.join(tier_one) or 'none'}")
    print(f"selected-tests: tier 2 ran {len(ran) - len(tier_one)} of {len(tier_two)} file(s) within {budget:g} s")
    if left:
        print(f"selected-tests: partial: left to CI: {', '.join(left)}")
    if plan["global_impact"]:
        paths = ", ".join(item["changed_path"] for item in plan["global_impact"])
        print(
            f"selected-tests: {paths} reaches every test, so the pull request's plan fails closed and "
            "waits for green workflow_dispatch full runs of the same tree."
        )
    if failed:
        print("selected-tests: a selected test failed, so the push is refused.", file=sys.stderr)
        return 1
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="select_tests.py", description=(__doc__ or "").split("\n\n")[0])
    commands = root.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="plan the test files a change needs")
    plan.add_argument("-b", "--base", help="the base revision; default the head's first parent")
    plan.add_argument("-t", "--to", default="HEAD", help="the head revision; default HEAD")
    plan.add_argument("-e", "--event", default="pull_request", help="the CI event; default pull_request")
    plan.add_argument("-r", "--repo", default=".", help="the repository root; default the current directory")
    plan.add_argument("-c", "--config", help=f"the selection config; default <repo>/{DEFAULT_CONFIG}")
    plan.add_argument("-j", "--json", help="write the JSON plan to this file")
    plan.add_argument("-m", "--markdown", help="also write the Markdown summary to this file")
    plan.add_argument(
        "-a", "--all-tracked", action="store_true", help="plan every tracked path at the head as if it changed"
    )
    plan.add_argument("-o", "--os", help="the OS whose outputs --github-output writes, such as linux")
    plan.add_argument("-g", "--github-output", help="append mode, shard_count and shards to this output file")
    plan.add_argument(
        "-H",
        "--head-ref",
        default="",
        help=f"the pull request's head branch; {MERGE_QUEUE_REF}* on a pull_request event is a merge-queue candidate",
    )
    plan.add_argument(
        "-N", "--pull-request", default="", help="the number of the pull request under test, read for a candidate"
    )
    plan.add_argument(
        "-R", "--github-repo", help="owner/name whose dispatched full runs may accept a global-impact plan"
    )
    plan.set_defaults(handler=run_plan)
    verdict = commands.add_parser("verdict", help="judge a required check from the plan and its shards")
    verdict.add_argument("-p", "--plan-result", required=True, help="the plan job's result, such as success")
    verdict.add_argument("-m", "--mode", default="", help="the plan's mode output")
    verdict.add_argument("-n", "--shard-count", default="", help="the plan's shard_count output for this OS")
    verdict.add_argument("-s", "--shards-result", default="", help="the shard jobs' combined result")
    verdict.add_argument("-o", "--os", default="this OS", help="the OS the check covers, for the report")
    verdict.add_argument("-j", "--plan", help="the plan JSON, whose table the report includes")
    verdict.add_argument("-S", "--summary", help="also append the report to this file, the job summary")
    verdict.set_defaults(handler=run_verdict)
    miss = commands.add_parser("miss-report", help="classify the failing test files of a red full run")
    miss.add_argument("-x", "--junit", nargs="+", required=True, help="the JUnit XML reports of the run")
    miss.add_argument("-t", "--to", default="HEAD", help="the commit the run tested; default HEAD")
    miss.add_argument("-b", "--base", help="the base of the change to re-plan; default the commit's first parent")
    miss.add_argument("-e", "--event", default="push", help="the event of the red run; default push")
    miss.add_argument("-g", "--last-green", help="the commit of the last green run, for a scheduled run")
    miss.add_argument("-r", "--repo", default=".", help="the repository root; default the current directory")
    miss.add_argument("-c", "--config", help=f"the selection config; default <repo>/{DEFAULT_CONFIG}")
    miss.add_argument("-j", "--json", help="write the JSON report to this file")
    miss.add_argument("-m", "--markdown", help="also write the Markdown report to this file")
    miss.set_defaults(handler=run_miss_report)
    run = commands.add_parser("run", help="the pre-push gate: plan the pushed commit, then run its selection")
    run.add_argument("-b", "--base", help="the base revision; default the pushed commit's first parent")
    run.add_argument("-t", "--to", help="the pushed commit; default PRE_COMMIT_TO_REF, then HEAD")
    run.add_argument("-B", "--budget", type=float, help="seconds for tier 2; default [local] budget_seconds")
    run.add_argument("-n", "--workers", type=int, help="pytest-xdist workers; default [local] workers")
    run.add_argument("-r", "--repo", default=".", help="the repository root; default the current directory")
    run.add_argument("-c", "--config", help=f"the selection config; default <repo>/{DEFAULT_CONFIG}")
    run.set_defaults(handler=run_local)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.handler(args)
    except PlanError as exc:
        print(f"select_tests: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
