#!/usr/bin/env python3
"""Plan which test files a change needs, and record why each one was chosen.

Usage::

    python3 scripts/select_tests.py plan                       plan HEAD against HEAD^1
    python3 scripts/select_tests.py plan -b origin/main -t HEAD
    python3 scripts/select_tests.py plan -e push               full mode, no diff read
    python3 scripts/select_tests.py plan -a                    every tracked path as changed
    python3 scripts/select_tests.py plan -j plan.json -m summary.md
    python3 scripts/select_tests.py miss-report -x junit  classify a red full run's failures
    python3 scripts/select_tests.py record-durations -o windows -x junit-*.xml  per-file and per-test seconds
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
``failed`` with a ``global-impact`` entry, and nothing accepts it: the change has to be split or
bounded. A change to a name the root conftest uses selects the tests that request the conftest
fixtures or call the conftest helpers reaching it (``conftest-reach``, D-12); it is global impact
only when a hook, an autouse fixture or the conftest's import-time code reaches it, or when it is
a module-level statement in a module the conftest loads. A statement counts as changed for
these conftest rules only when its syntax tree differs once docstrings are dropped, so a
docstring, comment or blank-line edit is never global. A hook or autouse fixture that a
``[[conftest_guards]]`` row declares is bounded instead: the change selects that row's tests
(``bounded-guard``, D-17), and every undeclared one still fails closed. An edit to root-conftest
helpers the import-time code calls is bounded the same way when every changed name that code
reaches is a unit of one row (D-20); a changed import-time statement stays global. A path no rule maps and no
``[[no_test]]`` row declares makes the plan ``failed`` too: unknown impact is never run as
everything and never skipped. Only a push, schedule or dispatch event plans ``full``.

A ``pull_request`` whose head branch (``-H/--head-ref``) starts with ``mergify/merge-queue/`` is a
merge-queue candidate (D-11): main, then the pull requests queued ahead, then the one under
test. Its verdict is the ordinary plan of its whole diff; nothing is dropped for the pull
requests ahead. When the plan fails, the author is exactly ``mergify[bot]`` (``-A/--author``)
and the head repository (``-P/--head-repo``) is ``-R``, ``plan`` adds diagnostics: it parses
only the fenced ``yaml`` block of the body's (``-F/--body-file``) "Metadata for CI tooling"
section, plans each listed pull request's own merge-base..head diff from its REST record, and
names the pull request that carries each refusal; one no listed pull request carries is checked
against a plan of the span the pull requests ahead add (``queue_base_sha`` to
``checking_base_sha``). Diagnostics run after the GitHub outputs are written and never change the
mode, the shards or the exit status; any read or parse problem, or a commit fetch over
``[merge_queue] fetch_timeout_seconds``, leaves them out or marks a carrier unavailable.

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
Before each pytest run the hook checks host load: on Linux it reads pressure stall information
under ``[local.load] pressure_dir`` against that table's ``<resource>_<some|full>_<avg10|avg60|avg300>``
limits, and ``[local.load] admit_command``, when set, is an extra check command: an exit listed in
``hold_exit_codes`` (``[2]`` by default) is a hold, any other failure or a run past
``admit_timeout_seconds`` is a warning that leaves the pressure check to decide.
``SELECT_TESTS_ADMIT`` overrides that command. A per-user file,
``<XDG_CONFIG_HOME or ~/.config, or %APPDATA% on Windows>/ai-cli-utils/test-selection.toml``, read on
every run, overrides the ``[local]`` and ``[local.load]`` keys it sets.
``[local.load] check = false`` turns the built-in check off. A hold is met by ``[local] on_hold``:
``serial`` runs that batch at ``-n 0``, ``defer`` runs nothing more and refuses the push.
The pushed commit defaults to pre-commit's ``PRE_COMMIT_TO_REF``, then ``HEAD``.

Exit status: 0 for a ``selected`` or ``full`` plan, 1 for a ``failed`` plan, 2 for a usage,
config or git error. The JSON plan goes to ``--json``, the Markdown summary to stdout and to
``--markdown``. Standard library only, so it runs on the Python 3.11 floor without a sync.
"""

from __future__ import annotations

import argparse
import ast
import copy
import difflib
import functools
import gc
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
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 1
DEFAULT_CONFIG = "config/test-selection.toml"
PATH_TOKEN = re.compile(r"[\w./\\-]+")
DOTTED = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
UNQUALIFIED = re.compile(r"(?<![\w.])[A-Za-z_]\w*")
WHITESPACE = re.compile(r"\s")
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
    platforms: tuple[str, ...] = ()

    def as_json(self) -> dict[str, object]:
        record: dict[str, object] = {"rule": self.rule, "changed_path": self.changed_path, "evidence": self.evidence}
        if self.detail:
            record["detail"] = self.detail
        if self.platforms:
            record["platforms"] = list(self.platforms)
        return record


@dataclass(frozen=True)
class Row:
    table: str
    name: str
    paths: tuple[str, ...]
    tests: tuple[str, ...]
    reason: str
    symbols: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()


@dataclass(frozen=True)
class LockRow:
    package: str
    tests: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class GuardRow:
    name: str
    units: tuple[str, ...]
    tests: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class TableRow:
    tables: tuple[str, ...]
    effect: str
    reason: str


@dataclass(frozen=True)
class ShardLayout:
    files_per_shard: int
    max_shards: int
    seconds_per_shard: float = 0.0
    durations_path: str = ""
    durations: dict[str, float] = field(default_factory=dict)
    test_durations_path: str = ""
    min_test_seconds: float = 0.0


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
    shards: dict[str, ShardLayout]
    conftest: str = ""
    caller_depth: int = 1
    session_end_hooks: tuple[str, ...] = ()
    reference_roots: tuple[str, ...] = ()
    local_budget: float = 600.0
    local_workers: int = 2
    local_batch: int = 10
    local_on_hold: str = "serial"
    load_check: bool = True
    admit_command: tuple[str, ...] = ()
    hold_exit_codes: tuple[int, ...] = (2,)
    admit_timeout: float = 30.0
    pressure_dir: str = "/proc/pressure"
    load_limits: tuple[tuple[str, str, str, float], ...] = (
        ("io", "full", "avg60", 10.0),
        ("memory", "full", "avg60", 5.0),
    )
    fetch_timeout: float = 120.0
    lock_path: str = ""
    runner: tuple[str, ...] = ()
    runner_tests: tuple[str, ...] = ()
    runner_reason: str = ""
    import_names: dict[str, tuple[str, ...]] = field(default_factory=dict)
    pyproject_path: str = ""
    pyproject_tables: tuple[TableRow, ...] = ()
    lock_packages: dict[str, LockRow] = field(default_factory=dict)
    conftest_guards: tuple[GuardRow, ...] = ()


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
        platforms = _strings(raw, "platforms", where)
        if "platforms" in raw and not platforms:
            raise PlanError(f"{where}: platforms must name at least one OS when set")
        rows.append(Row(table, name, paths, tests, reason, _strings(raw, "symbols", where), platforms))
    return tuple(rows)


def _import_names(data: dict) -> dict[str, tuple[str, ...]]:
    found = {}
    for i, raw in enumerate(data.get("import_names", [])):
        where = f"[[import_names]] row {i + 1}"
        package = raw.get("package") if isinstance(raw, dict) else None
        if not isinstance(package, str) or not package:
            raise PlanError(f"{where} needs a package")
        modules = _strings(raw, "modules", where)
        if not modules:
            raise PlanError(f"{where} ({package}) needs at least one module")
        found[package] = modules
    return found


def _lock_rows(data: dict) -> dict[str, LockRow]:
    found = {}
    for i, raw in enumerate(data.get("lock_packages", [])):
        where = f"[[lock_packages]] row {i + 1}"
        package = raw.get("package") if isinstance(raw, dict) else None
        reason = raw.get("reason") if isinstance(raw, dict) else None
        if not isinstance(package, str) or not package or not isinstance(reason, str) or not reason:
            raise PlanError(f"{where} needs a package and a reason")
        tests = _strings(raw, "tests", where)
        if not tests:
            raise PlanError(f"{where} ({package}) needs at least one tests glob")
        found[package] = LockRow(package, tests, reason)
    return found


def _guard_rows(data: dict) -> tuple[GuardRow, ...]:
    rows = []
    for i, raw in enumerate(data.get("conftest_guards", [])):
        where = f"[[conftest_guards]] row {i + 1}"
        if not isinstance(raw, dict):
            raise PlanError(f"{where} must be a table")
        name, reason = raw.get("name"), raw.get("reason")
        if isinstance(name, str) and name:
            where = f"{where} ({name})"
        if not isinstance(name, str) or not name or not isinstance(reason, str) or not reason:
            raise PlanError(f"{where} needs a name and a reason")
        units, tests = _strings(raw, "units", where), _strings(raw, "tests", where)
        if not units or not tests:
            raise PlanError(f"{where} needs at least one name in units and one glob in tests")
        rows.append(GuardRow(name, units, tests, reason))
    return tuple(rows)


def _table_rows(data: dict) -> tuple[TableRow, ...]:
    rows = []
    for i, raw in enumerate(data.get("pyproject_tables", [])):
        where = f"[[pyproject_tables]] row {i + 1}"
        if not isinstance(raw, dict):
            raise PlanError(f"{where} must be a table")
        effect, reason = raw.get("effect"), raw.get("reason")
        if effect not in ("readers", "markers", "global") or not isinstance(reason, str) or not reason:
            raise PlanError(f"{where} needs an effect of readers, markers or global, and a reason")
        rows.append(TableRow(_strings(raw, "tables", where), effect, reason))
    return tuple(rows)


def _shard_layout(os_name: str, raw: dict, repo: Path) -> ShardLayout:
    where = f"[shards.{os_name}]"
    per, cap = raw.get("files_per_shard"), raw.get("max_shards")
    if not isinstance(per, int) or not isinstance(cap, int) or per < 1 or cap < 1:
        raise PlanError(f"{where} needs positive integers files_per_shard and max_shards")
    table = raw.get("durations")
    if table is None:
        return ShardLayout(per, cap)
    seconds = raw.get("seconds_per_shard")
    if not isinstance(table, str) or not isinstance(seconds, int | float) or seconds <= 0:
        raise PlanError(f"{where} durations needs a path and a positive seconds_per_shard")
    try:
        durations = json.loads((repo / table).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PlanError(f"{where} cannot read its duration table {table}: {exc}") from exc
    if (
        not isinstance(durations, dict)
        or not durations
        or not all(isinstance(v, int | float) and v >= 0 for v in durations.values())
    ):
        raise PlanError(f"{where} duration table {table} must map test files to seconds, 0 or more")
    per_test, floor = raw.get("test_durations", ""), raw.get("min_test_seconds", 0.0)
    if not isinstance(per_test, str) or not isinstance(floor, int | float) or isinstance(floor, bool) or floor < 0:
        raise PlanError(f"{where} test_durations needs a path and min_test_seconds 0 or more")
    return ShardLayout(
        per, cap, float(seconds), table, {k: float(v) for k, v in durations.items()}, per_test, float(floor)
    )


PRESSURE_KINDS = frozenset({"some", "full"})
PRESSURE_WINDOWS = frozenset({"avg10", "avg60", "avg300"})


def _load_settings(table: dict) -> dict:
    """The ``[local.load]`` settings as Config fields; a table with no limit keys keeps the default limits."""
    settings: dict = {}
    if "check" in table:
        if not isinstance(table["check"], bool):
            raise PlanError("[local.load] check must be true or false")
        settings["load_check"] = table["check"]
    if "admit_command" in table:
        command = table["admit_command"]
        if not isinstance(command, list) or not all(isinstance(part, str) and part for part in command):
            raise PlanError("[local.load] admit_command must be a list of non-empty strings")
        settings["admit_command"] = tuple(command)
    if "hold_exit_codes" in table:
        codes = table["hold_exit_codes"]
        if not isinstance(codes, list) or not all(
            isinstance(c, int) and not isinstance(c, bool) and c != 0 for c in codes
        ):
            raise PlanError("[local.load] hold_exit_codes must be a list of non-zero integers")
        settings["hold_exit_codes"] = tuple(codes)
    if "admit_timeout_seconds" in table:
        timeout = table["admit_timeout_seconds"]
        if not isinstance(timeout, int | float) or isinstance(timeout, bool) or timeout <= 0:
            raise PlanError("[local.load] admit_timeout_seconds must be a positive number of seconds")
        settings["admit_timeout"] = float(timeout)
    if "pressure_dir" in table:
        if not isinstance(table["pressure_dir"], str) or not table["pressure_dir"]:
            raise PlanError("[local.load] pressure_dir must be a directory path")
        settings["pressure_dir"] = table["pressure_dir"]
    limits = []
    for key, value in table.items():
        if key in {"check", "pressure_dir", "admit_command", "hold_exit_codes", "admit_timeout_seconds"}:
            continue
        parts = key.rsplit("_", 2)
        if len(parts) != 3 or parts[1] not in PRESSURE_KINDS or parts[2] not in PRESSURE_WINDOWS:
            raise PlanError(f"[local.load] {key} is not <resource>_<some|full>_<avg10|avg60|avg300>")
        if not isinstance(value, int | float) or isinstance(value, bool) or value < 0:
            raise PlanError(f"[local.load] {key} must be a percentage, 0 or more")
        limits.append((parts[0], parts[1], parts[2], float(value)))
    if limits:
        settings["load_limits"] = tuple(limits)
    return settings


def user_config_path() -> Path:
    """The per-user override file for the ``[local]`` settings."""
    base = os.environ.get("XDG_CONFIG_HOME") or (os.environ.get("APPDATA") if os.name == "nt" else "")
    return Path(base or Path.home() / ".config") / "ai-cli-utils" / "test-selection.toml"


def _with_user_local(data: dict) -> dict:
    path = user_config_path()
    try:
        override = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return data
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PlanError(f"cannot read the user selection config {path}: {exc}") from exc
    local = {**data.get("local", {}), **{k: v for k, v in override.get("local", {}).items() if k != "load"}}
    local["load"] = {**data.get("local", {}).get("load", {}), **override.get("local", {}).get("load", {})}
    return {**data, "local": local}


def load_config(path: Path, display: str, repo: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PlanError(f"cannot read the selection config {display}: {exc}") from exc
    data = _with_user_local(data)
    tree = data.get("tree", {})
    modes = data.get("modes", {})
    lint_only = {}
    for i, raw in enumerate(data.get("lint_only_tables", [])):
        where = f"[[lint_only_tables]] row {i + 1}"
        file = raw.get("path")
        if not isinstance(file, str):
            raise PlanError(f"{where} needs a path")
        lint_only[file] = _strings(raw, "tables", where)
    shards = {os_name: _shard_layout(os_name, raw, repo) for os_name, raw in data.get("shards", {}).items()}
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
        session_end_hooks=_strings(data.get("hooks", {}), "session_end", "[hooks]"),
        reference_roots=_strings(data.get("symbols", {}), "reference_roots", "[symbols]"),
        local_budget=data.get("local", {}).get("budget_seconds", 600.0),
        local_workers=data.get("local", {}).get("workers", 2),
        local_batch=data.get("local", {}).get("batch_files", 10),
        local_on_hold=data.get("local", {}).get("on_hold", "serial"),
        **_load_settings(data.get("local", {}).get("load", {})),
        fetch_timeout=data.get("merge_queue", {}).get("fetch_timeout_seconds", 120.0),
        lock_path=data.get("lock", {}).get("path", ""),
        runner=_strings(data.get("lock", {}), "runner", "[lock]"),
        runner_tests=_strings(data.get("lock", {}), "runner_tests", "[lock]"),
        runner_reason=data.get("lock", {}).get("runner_reason", ""),
        import_names=_import_names(data),
        pyproject_path=data.get("pyproject", {}).get("path", ""),
        pyproject_tables=_table_rows(data),
        lock_packages=_lock_rows(data),
        conftest_guards=_guard_rows(data),
    )
    if config.runner_tests and (not isinstance(config.runner_reason, str) or not config.runner_reason):
        raise PlanError("[lock] runner_tests needs a runner_reason")
    if not isinstance(config.local_budget, int | float) or config.local_budget < 0:
        raise PlanError("[local] budget_seconds must be a number of seconds, 0 or more")
    if not isinstance(config.local_workers, int) or config.local_workers < 0:
        raise PlanError("[local] workers must be an integer, 0 or more")
    if not isinstance(config.local_batch, int) or config.local_batch < 1:
        raise PlanError("[local] batch_files must be a positive integer")
    if config.local_on_hold not in ON_HOLD_CHOICES:
        raise PlanError(f"[local] on_hold must be one of {', '.join(sorted(ON_HOLD_CHOICES))}")
    if not isinstance(config.fetch_timeout, int | float) or config.fetch_timeout <= 0:
        raise PlanError("[merge_queue] fetch_timeout_seconds must be a positive number of seconds")
    if not isinstance(config.caller_depth, int) or config.caller_depth < 1:
        raise PlanError("[symbols] caller_depth must be a positive integer")
    if not isinstance(config.conftest, str):
        raise PlanError("[tree] conftest must be a path")
    if not config.test_globs:
        raise PlanError("[tree] test_files must name at least one glob")
    if not config.shards:
        raise PlanError("the config needs at least one [shards.<os>] table")
    for row in config.no_test:
        if row.platforms:
            raise PlanError(f"[[no_test]] ({row.name}): platforms is not supported on [[no_test]] rows")
    for row in (*config.full_triggers, *config.scanners, *config.maps):
        unknown = [name for name in row.platforms if name not in config.shards]
        if unknown:
            known = ", ".join(sorted(config.shards))
            raise PlanError(f"[[{row.table}]] ({row.name}): unknown platforms {', '.join(unknown)}; expected {known}")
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
        self._modules: dict[str, ast.Module | None] = {}

    def module(self, path: str) -> ast.Module | None:
        """The parsed text of ``path``, parsed once; callers must not mutate it."""
        if path not in self._modules:
            self._modules[path] = parse(self.text(path) or "")
        return self._modules[path]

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


def walk(root: ast.AST) -> list[ast.AST]:
    """Every node under ``root``, in ``ast.walk`` order."""
    nodes = [root]
    for node in nodes:
        for name in node._fields:
            value = getattr(node, name, None)
            if type(value) is list:
                for item in value:
                    if isinstance(item, ast.AST):
                        nodes.append(item)
            elif isinstance(value, ast.AST):
                nodes.append(value)
    return nodes


STATEMENT_NODES = (ast.stmt, ast.excepthandler, ast.match_case)


def import_nodes(root: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    """The import statements under ``root``, in ``ast.walk`` order, without visiting any expression."""
    nodes = [root]
    for node in nodes:
        for name in node._fields:
            value = getattr(node, name, None)
            if isinstance(value, list):
                nodes += [item for item in value if isinstance(item, STATEMENT_NODES)]
    return [node for node in nodes if isinstance(node, ast.Import | ast.ImportFrom)]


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


def built_paths(
    nodes: list[ast.AST],
    *,
    joined: list[ast.expr] | None = None,
    assigns: list[ast.Assign | ast.AnnAssign] | None = None,
) -> list[ast.expr]:
    """The outermost joined-path expressions, skipping a variable's value when the variable only seeds longer paths."""
    if joined is None:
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
    assign_nodes = nodes if assigns is None else assigns
    for node in assign_nodes:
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


def is_main_guard(test: ast.expr) -> bool:
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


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
        elif isinstance(node, ast.If) and is_main_guard(node.test) and not node.orelse:
            found.append(Statement("main", (), start, end))
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            found.append(Statement("bind", bound_names(node), start, end))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            found.append(Statement("doc", (), start, end))
        else:
            found.append(Statement("other", (), start, end))
    return found


def docstring_free(node: ast.AST) -> str:
    """``node`` dumped without line numbers or any docstring it holds; comments are never in the tree."""
    node = copy.deepcopy(node)
    for inner in list(ast.walk(node)):
        if isinstance(inner, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and inner.body:
            first = inner.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                inner.body = inner.body[1:]
    return ast.dump(node)


def semantic_statements(base: ast.Module, head: ast.Module, changed: list[Touched]) -> list[Touched]:
    """The touched statements whose syntax tree, docstrings dropped, differs between the two sides.

    The two sides' top-level statements are aligned in order, so a statement that only moved still
    counts as changed.
    """
    sides = (base, head)
    dumps = [[docstring_free(node) for node in module.body] for module in sides]
    differ = [set(range(len(found))) for found in dumps]
    for block in difflib.SequenceMatcher(None, *dumps, autojunk=False).get_matching_blocks():
        differ[0] -= set(range(block.a, block.a + block.size))
        differ[1] -= set(range(block.b, block.b + block.size))
    kept = {statements(module)[index] for module, indexes in zip(sides, differ, strict=True) for index in indexes}
    return [item for item in changed if item[0] in kept]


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


def _index_tests_by_stem(test_files: list[str]) -> dict[str, list[str]]:
    by_stem: dict[str, list[str]] = {}
    for test in test_files:
        name = test.rsplit("/", 1)[-1]
        if not name.startswith("test_"):
            continue
        rest = name[5:]
        stems: set[str] = set()
        if rest.endswith(".py"):
            stems.add(rest[:-3])
        idx = rest.find("_")
        while idx != -1:
            stems.add(rest[:idx])
            idx = rest.find("_", idx + 1)
        for stem in stems:
            by_stem.setdefault(stem, []).append(test)
    return by_stem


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
    tests_by_stem: dict[str, list[str]] = field(default_factory=dict)
    _path_set: frozenset[str] = field(default_factory=frozenset)
    _test_set: frozenset[str] = field(default_factory=frozenset)
    _fixture_basenames: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def build(cls, tree: Tree, config: Config) -> Index:
        index = cls(tree, config)
        index._path_set = frozenset(tree.paths)
        index.test_files = [p for p in tree.paths if first_match(p, config.test_globs)]
        tests = frozenset(index.test_files)
        index._test_set = tests
        index.tests_by_stem = _index_tests_by_stem(index.test_files)
        fixture_prefixes = tuple(d.rstrip("/") + "/" for d in config.fixture_dirs)
        index._fixture_basenames = frozenset(p.rsplit("/", 1)[-1] for p in tree.paths if p.startswith(fixture_prefixes))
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
        module = self.tree.module(path)
        if module is None:
            return
        for node in import_nodes(module):
            for target in imported_modules(node, self.package_of(path), self.known):
                self.helper_edges.setdefault(target, []).append((path, (path, node.lineno)))

    def _scan_test(self, path: str) -> None:
        text = self.tree.text(path) or ""
        known_paths = self._path_set
        for number, line in enumerate(text.splitlines(), 1):
            seen_tokens: set[str] | None = None
            for token in PATH_TOKEN.findall(line):
                if token not in known_paths and not token.endswith(".") and not token.startswith("./"):
                    continue
                if seen_tokens is None:
                    seen_tokens = set()
                if token in seen_tokens:
                    continue
                seen_tokens.add(token)
                for variant in {token, token.rstrip("."), token.removeprefix("./")}:
                    if variant in known_paths:
                        self.path_tokens.setdefault(variant, []).append((path, number))
        module = self.tree.module(path)
        if module is None:
            return
        evaluator = PathEvaluator(path)
        nodes = walk(module)
        assigns: list[ast.Assign | ast.AnnAssign] = []
        imports: list[ast.Import | ast.ImportFrom] = []
        strings: list[tuple[str, int]] = []
        joined: list[ast.expr] = []
        constant_type = ast.Constant
        assign_type = ast.Assign
        ann_assign_type = ast.AnnAssign
        import_type = ast.Import
        import_from_type = ast.ImportFrom
        binop_type = ast.BinOp
        call_type = ast.Call
        div_type = ast.Div
        for node in nodes:
            node_type = type(node)
            if node_type is constant_type:
                if type(node.value) is str:
                    strings.append((node.value, node.lineno))
            elif node_type is assign_type or node_type is ann_assign_type:
                if node.value is not None:
                    assigns.append(node)
            elif node_type is import_type or node_type is import_from_type:
                imports.append(node)
            elif node_type is binop_type:
                if type(node.op) is div_type:
                    joined.append(node)
            elif node_type is call_type and is_joined(node):
                joined.append(node)
        assigns.sort(key=lambda n: (n.lineno, n.col_offset))
        for node in assigns:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name) and node.value is not None:
                value = evaluator.value(node.value)
                if value is not None:
                    evaluator.env[targets[0].id] = value
        package = self.package_of(path)
        for node in imports:
            for target in imported_modules(node, package, self.known):
                self.imports.setdefault(target, []).append((path, node.lineno))
        for text_value, lineno in strings:
            self._scan_string(path, text_value, lineno)
        for node in built_paths(nodes, joined=joined, assigns=assigns):
            value = evaluator.value(node)
            if value is not None and value[1]:
                self.joined.setdefault("/".join(value[1]), []).append((path, node.lineno))

    def _scan_string(self, path: str, value: str, line: int) -> None:
        if len(value) > 300 or WHITESPACE.search(value) is not None:
            return
        if DOTTED.match(value):
            target = resolve_dotted(value, self.known)
            if target is not None:
                self.string_refs.setdefault(target, []).append((path, line))
        self.strings.setdefault(value, []).append((path, line))
        if self._fixture_basenames:
            base = value.replace("\\", "/").rsplit("/", 1)[-1]
            if base in self._fixture_basenames:
                self.basenames.setdefault(base, []).append((path, line))

    def words(self) -> dict[str, dict[str, int]]:
        """Identifier -> test file -> the first line naming it."""
        if self._words is None:
            words: dict[str, dict[str, int]] = {}
            for test in self.test_files:
                seen: set[str] = set()
                for number, line in enumerate(self.tree.lines(test), 1):
                    for word in IDENTIFIER.findall(line):
                        if word not in seen:
                            seen.add(word)
                            entry = words.get(word)
                            if entry is None:
                                words[word] = {test: number}
                            else:
                                entry[test] = number
            self._words = words
        return self._words

    def is_test(self, path: str) -> bool:
        return path in self._test_set or first_match(path, self.config.test_globs) is not None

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
                module = self.tree.module(p)
                if module is None:
                    continue
                for node in import_nodes(module):
                    for target in imported_modules(node, self.package_of(p), self.known):
                        if self.known.get(target) != p:
                            graph.setdefault(target, []).append((p, node.lineno))
            self.source_importers = graph
        return self.source_importers


ATTRIBUTE_BUILTINS = {"setattr", "getattr", "delattr", "hasattr"}
ATTRIBUTE_METHODS = {"setattr", "delattr", "object"}
DYNAMIC_BUILTINS = {"exec", "eval", "compile", "__import__"}
REPLACE_CALLS = {"patch", "setattr", "delattr"}
READS_ORIGINAL = {"wraps", "autospec", "spec", "spec_set"}
UNIT_KINDS = {
    "hook": "a pytest hook",
    "session-end": "a session-end hook",
    "autouse": "an autouse fixture",
    "fixture": "a fixture",
    "helper": "a helper",
}


@dataclass
class Unit:
    """One top-level function or class of the root conftest, as the reach rule sees it."""

    name: str
    kind: str
    fixture: str = ""
    line: int = 0
    refs: dict[tuple[str, str], int] = field(default_factory=dict)
    replaces: dict[tuple[str, str], int] = field(default_factory=dict)
    words: dict[str, int] = field(default_factory=dict)

    def reference(self, target: tuple[str, str], removed: bool) -> int | None:
        """D-13: the line naming ``target``; a reference that only patches it out counts only when it is removed."""
        if target in self.refs:
            return self.refs[target]
        return self.replaces.get(target) if removed else None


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

    def reach(
        self,
        targets: set[tuple[str, str]],
        removed: frozenset[tuple[str, str]] = frozenset(),
        seeds: dict[str, str] | None = None,
    ) -> dict[str, tuple[int, str, str]]:
        """Each unit reaching a target, or ``module`` for import-time code: the line, the name it reaches and how.

        ``removed`` are the targets the change removes; only those reach a unit that patches them
        out. ``seeds`` are changed conftest names, each mapped to itself as its origin (D-13).
        """
        found: dict[str, tuple[int, str, str]] = {}
        parts = [*self.units.values(), self.module]
        for unit in parts:
            hits = [(unit.reference(t, t in removed), t) for t in sorted(targets)]
            hits = sorted((line, target) for line, target in hits if line is not None)
            if hits:
                found[unit.name] = (hits[0][0], hits[0][1][1], hits[0][1][1])
        words = {alias: (target[1], alias) for target in targets for alias in self.exported.get(target, ())}
        for word, origin in (seeds or {}).items():
            words.setdefault(word, (origin, word))
            if word in self.units:
                found.setdefault(word, (self.units[word].line, origin, word))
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

    def __init__(
        self, module: ast.Module, known: dict[str, str], package: str, session_end: tuple[str, ...] = ()
    ) -> None:
        self.known = known
        self.session_end = set(session_end)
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
            if kind == "hook" and node.name in self.session_end:
                kind = "session-end"
            unit = self.graph.units.setdefault(node.name, Unit(node.name, kind, fixture, node.lineno))
            self.scan(import_time_parts(node), self.graph.module)
            every = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            for arg in every:
                unit.words.setdefault(arg.arg, arg.lineno)
            self.scan(node.body, unit)
        elif isinstance(node, ast.ClassDef):
            unit = self.graph.units.setdefault(node.name, Unit(node.name, "helper", line=node.lineno))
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
        replaced: set[int] = set()
        for node in nodes:
            if isinstance(node, ast.Attribute):
                allowed.add(id(node.value))
            elif isinstance(node, ast.Call) and self.attribute_call(node) and node.args:
                allowed.add(id(node.args[0]))
            if isinstance(node, ast.Call) and node.args and self.replaces_only(node):
                replaced.add(id(node.args[0]))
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
                        sink = unit.replaces if id(node) in replaced else unit.refs
                        sink.setdefault((resolved[0], resolved[1]), line)

    @staticmethod
    def replaces_only(node: ast.Call) -> bool:
        """A ``patch``, ``setattr``, ``delattr`` or ``patch.object`` call that swaps its target out without reading it."""
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        swaps = name in REPLACE_CALLS or (name == "object" and isinstance(func, ast.Attribute))
        return swaps and not any(keyword.arg in READS_ORIGINAL for keyword in node.keywords)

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
                sink = unit.replaces if self.replaces_only(node) else unit.refs
                sink.setdefault((resolved[0], node.args[1].value), line)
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
        self._external_imports: dict[str, list[Site]] | None = None
        self._hub_references: dict[str, dict[str, Site]] = {}
        self._moved: dict[str, set[str]] = {}
        self._annotation_profiles: dict[str, tuple[set[str], set[str]]] = {}
        self._matching_tests_cache: dict[tuple[str, ...], tuple[str, ...]] = {}

    def _matching_tests(self, patterns: tuple[str, ...]) -> tuple[str, ...]:
        cached = self._matching_tests_cache.get(patterns)
        if cached is None:
            cached = tuple(test for test in self.head.test_files if first_match(test, patterns))
            self._matching_tests_cache[patterns] = cached
        return cached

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
        symbol in another module is not a reference to the hub's. In the hub itself only an
        unqualified word counts: ``other_module.name`` there names another module's symbol, which
        is how a hub calls a symbol it moved out of itself.
        """
        if hub not in self._hub_references:
            references: dict[str, Site] = {}
            hub_lines = self.head.tree.lines(hub)
            for number, line in enumerate(hub_lines, 1):
                for word in UNQUALIFIED.findall(line):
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
            tests = self._matching_tests(row.tests)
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
                    elif name not in bound:
                        found += self.deleted_reasons(hub, name, f"name {name} deleted ({where})", where)
                    elif stmt.kind == "import" and self.annotation_only(hub, name):
                        note = f"{detail}; used only in annotations, which the lint job's pyright checks"
                        found.append(Reason("annotation-only", hub, hub, note))
                    else:
                        reasons = self.bound_name_reasons(hub, name, detail, among)
                        found += reasons or self.undeclared(hub, name, detail, where)
            elif stmt.kind in ("other", "main"):
                found += self.every_importer(hub, among, f"module-level statement changed at line {stmt.start}")
        if imports_touched and not self.moved_bindings(hub):
            note = f"import statements changed ({', '.join(imports_touched)}); no name they bind changed"
            found.append(Reason("symbol", hub, hub, note))
        return found

    def hub_import_reasons(self, index: Index, path: str, hub: str, module_path: str, link: list[str]) -> list[Reason]:
        """The nearest-importer climb reaching a hub continues as the hub's names bound from the module."""
        hub_module = index.tree.module(hub)
        if hub_module is None:
            return []
        among = self.importer_tests(hub)
        names = set(self.own_names(index, module_path))
        chain = " <- ".join(link)
        found: list[Reason] = []
        for node in hub_module.body:
            for inner in import_nodes(node):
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

    def external_imports(self) -> dict[str, list[Site]]:
        """Each dotted module a repository Python file imports, at any scope, with the importing file and line."""
        if self._external_imports is None:
            found: dict[str, list[Site]] = {}
            paths = [p for p in self.head.tree.paths if module_names(p, self.config.import_roots)]
            self.head.tree.load(paths)
            for path in paths:
                module = parse(self.head.tree.text(path) or "")
                for node in ast.walk(module) if module is not None else []:
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            found.setdefault(alias.name, []).append((path, node.lineno))
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        found.setdefault(node.module, []).append((path, node.lineno))
                        for alias in node.names:
                            found.setdefault(f"{node.module}.{alias.name}", []).append((path, node.lineno))
            self._external_imports = found
        return self._external_imports

    def importers_of(self, modules: tuple[str, ...]) -> list[tuple[str, Site]]:
        """The files importing one of ``modules`` or a submodule of one, with the module each imports."""
        found = []
        for name, sites in sorted(self.external_imports().items()):
            module = next((m for m in modules if name == m or name.startswith(m + ".")), None)
            if module is not None:
                found += [(module, site) for site in sites]
        return found

    def external_hub_reasons(self, hub: str, modules: tuple[str, ...], detail: str) -> list[Reason]:
        """D-14: in a symbol hub, the names its imports of ``modules`` bind, or the definitions importing them."""
        hub_module = parse(self.head.tree.text(hub) or "")
        if hub_module is None:
            return self.every_importer(hub, self.importer_tests(hub), detail)
        among = self.importer_tests(hub)
        found: list[Reason] = []
        for node in hub_module.body:
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Import | ast.ImportFrom) or getattr(inner, "level", 0):
                    continue
                if isinstance(inner, ast.Import):
                    names = [a.name for a in inner.names]
                else:
                    names = [inner.module or "", *(f"{inner.module}.{a.name}" for a in inner.names)]
                if not any(n == m or n.startswith(m + ".") for n in names for m in modules):
                    continue
                note = f"{detail} (line {inner.lineno})"
                stmt = next(
                    (s for s in self.module_statements(self.head.tree, hub) or [] if s.start <= node.lineno <= s.end),
                    None,
                )
                if inner is node:
                    for name in bound_names(inner):
                        found += self.bound_name_reasons(hub, name, f"{note}, name {name}", among)
                elif stmt is not None and stmt.kind == "def":
                    found += self.definition_reasons(hub, stmt, f"{note}, inside {stmt.label}", among, True)
                else:
                    found += self.every_importer(hub, among, f"{note}, at module level")
        return found

    def lock_change(self, path: str) -> tuple[Reason | None, list[Reason]]:
        """D-14: the tests reaching each package a modified uv.lock changes, or why the change reaches every test.

        D-18: a package in the test runner's closure selects the declared ``[lock] runner_tests``, which stand
        in for the conftest, the root plugins and the test files and helpers importing it; a source module importing it
        is still walked to its tests.
        """
        sides = []
        for tree in (self.base_tree, self.head.tree):
            try:
                sides.append(tomllib.loads((tree.text(path) if tree is not None else None) or ""))
            except tomllib.TOMLDecodeError as exc:
                self.fail_unknown(path, f"{path}: unknown impact: it does not parse on one side ({exc}).")
                return None, []
        before, after = sides
        for key in sorted((before.keys() | after.keys()) - {"package", "revision"}):
            if before.get(key) != after.get(key):
                detail = f"{path} {key} changed, which changes how every package resolves"
                return Reason("global-impact", path, path, detail), []
        entries = [{p.get("name"): p for p in side.get("package", []) if isinstance(p, dict)} for side in sides]
        changed = sorted(n for n in entries[0].keys() | entries[1].keys() if entries[0].get(n) != entries[1].get(n))
        if not changed:
            return None, [Reason("lock-unchanged", path, path, "no [[package]] entry changed")]
        project = {
            name
            for side in entries
            for name, entry in side.items()
            if isinstance(entry.get("source"), dict) and ({"editable", "virtual"} & entry["source"].keys())
        }
        deps: dict[str, set[str]] = {}
        for side in entries:
            for name, entry in side.items():
                for dep in entry.get("dependencies", []):
                    if isinstance(dep, dict) and isinstance(dep.get("name"), str):
                        deps.setdefault(name, set()).add(dep["name"])
        runner = set(self.config.runner)
        frontier = sorted(runner)
        while frontier:
            for dep in deps.get(frontier.pop(), ()):
                if dep not in runner:
                    runner.add(dep)
                    frontier.append(dep)
        dependents: dict[str, set[str]] = {}
        for name, children in deps.items():
            for child in children:
                dependents.setdefault(child, set()).add(name)
        found: list[Reason] = []
        if project & set(changed):
            note = "the project's own entry; pyproject.toml's own rules plan its change"
            found.append(Reason("lock-project", path, path, note))
        plugins = {p for p in self.head.tree.paths if "/" not in p and glob_match(p, "pytest_*.py")}
        for name in [n for n in changed if n not in project]:
            versions = [entries[i].get(name, {}).get("version", "absent") for i in (0, 1)]
            change = f"{name} {versions[0]} -> {versions[1]}"
            in_runner = name in runner
            if in_runner:
                detail = f"{change}: in the test runner's closure ({', '.join(self.config.runner)})"
                if not self.config.runner_tests:
                    return Reason("global-impact", path, path, detail), []
                tests = self._matching_tests(self.config.runner_tests)
                if not tests:
                    self.fail_unknown(
                        path,
                        f"{path}: [lock] runner_tests in {self.config.path} ({', '.join(self.config.runner_tests)}) "
                        "match no test file. Fix runner_tests.",
                    )
                evidence = f"{self.config.path} [lock] runner_tests"
                found += [
                    Reason("lock-runner", path, evidence, f"{detail}; {self.config.runner_reason}", t) for t in tests
                ]
            chain = {name: name}
            frontier = [name]
            while frontier:
                current = frontier.pop()
                for parent in sorted(dependents.get(current, ())):
                    if parent not in chain and parent not in project:
                        chain[parent] = f"{chain[current]} <- {parent}"
                        frontier.append(parent)
            reached = in_runner
            for package, link in sorted(chain.items()):
                via = f"{change}" + (f" <- {link.split(' <- ', 1)[1]}" if " <- " in link else "")
                row = self.config.lock_packages.get(package)
                if row is not None:
                    reached = True
                    tests = self._matching_tests(row.tests)
                    if not tests:
                        self.fail_unknown(
                            path,
                            f"{path}: the [[lock_packages]] row for {package} in {self.config.path} names tests "
                            f"({', '.join(row.tests)}) that match no test file. Fix the row's tests.",
                        )
                    evidence = f"{self.config.path} [[lock_packages]] {package}"
                    found += [Reason("lock-package", path, evidence, f"{via}; {row.reason}", test) for test in tests]
                modules = self.config.import_names.get(package) or (package.lower().replace("-", "_"),)
                for module, (importer, line) in self.importers_of(modules):
                    reached = True
                    runs_tests = importer == self.config.conftest or importer in plugins
                    if in_runner and (runs_tests or self.head.is_test(importer) or self.head.is_helper(importer)):
                        continue
                    detail = f"{via}; {importer}:{line} imports {module}"
                    if runs_tests:
                        return Reason("global-impact", path, f"{importer}:{line}", detail), []
                    found += self.package_reasons(path, importer, line, modules, detail)
            if not reached:
                self.fail_unknown(
                    path,
                    f"{path}: unknown impact: {change}, and no file imports it or a package depending on it. "
                    f"Declare the modules it provides in {self.config.path} under [[import_names]], or the tests "
                    "that run it under [[lock_packages]].",
                )
        return None, found

    def package_reasons(
        self, lock: str, importer: str, line: int, modules: tuple[str, ...], detail: str
    ) -> list[Reason]:
        """What a change to ``importer`` selects, as ``locked-package`` reasons for the lock file."""
        if self.head.is_test(importer):
            return [Reason("locked-package", lock, f"{importer}:{line}", detail, importer)]
        if importer in self.config.symbol_hubs:
            found = self.external_hub_reasons(importer, modules, detail)
        else:
            found = self.reasons(importer, "M")
        return [Reason("locked-package", lock, r.evidence, f"{detail}; {r.rule}: {r.detail}", r.test) for r in found]

    def pyproject_change(self, path: str) -> tuple[Reason | None, list[Reason]]:
        """D-14: plan a modified pyproject.toml from the tables its diff changes."""
        sides = []
        for tree in (self.base_tree, self.head.tree):
            try:
                sides.append(tomllib.loads((tree.text(path) if tree is not None else None) or ""))
            except tomllib.TOMLDecodeError as exc:
                self.fail_unknown(path, f"{path}: unknown impact: it does not parse on one side ({exc}).")
                return None, []

        def leaves(table: dict, prefix: str = "") -> dict[str, object]:
            found: dict[str, object] = {}
            for key, value in table.items():
                if isinstance(value, dict):
                    found.update(leaves(value, f"{prefix}{key}."))
                else:
                    found[f"{prefix}{key}"] = value
            return found

        before, after = (leaves(side) for side in sides)
        rows = [(table, row.effect, row.reason) for row in self.config.pyproject_tables for table in row.tables]
        rows += [
            (table, "readers", "a lint table the lint job covers")
            for table in self.config.lint_only_tables.get(path, ())
        ]
        found: list[Reason] = []
        for key in sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k)):
            match = max(
                (row for row in rows if key == row[0] or key.startswith(row[0] + ".")),
                key=lambda row: len(row[0]),
                default=None,
            )
            if match is None:
                self.fail_unknown(
                    path,
                    f"{path}: unknown impact: {key} changed and no [[pyproject_tables]] row in {self.config.path} "
                    "covers it. Declare its table, with the effect a change to it has.",
                )
                return None, []
            table, effect, reason = match
            if effect == "global":
                return Reason("global-impact", path, path, f"{table} changed ({key}): {reason}"), []
            found.append(Reason("pyproject-table", path, path, f"{table} changed ({key}): {reason}"))
            if effect == "markers":
                names = set()
                for entry in set(map(str, before.get(key) or [])) ^ set(map(str, after.get(key) or [])):
                    names.add(entry.split(":", 1)[0].split("(", 1)[0].strip())
                for name in sorted(names):
                    for test, line in sorted(self.head.words().get(name, {}).items()):
                        detail = f"marker {name} changed in {table}"
                        found.append(Reason("pyproject-marker", path, f"{test}:{line}", detail, test))
        return None, found

    def conftest_graph(self) -> ConftestGraph | None:
        conftest = self.config.conftest
        if self._conftest_graph is None and conftest:
            module = parse(self.head.tree.text(conftest) or "")
            if module is not None:
                package = self.head.package_of(conftest)
                scanner = ConftestScanner(module, self.head.known, package, self.config.session_end_hooks)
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
        base, head = (parse(tree.text(path) or "") for tree in (self.base_tree, self.head.tree))
        if base is not None and head is not None:
            changed = semantic_statements(base, head, changed)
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
        bound = self.head_bound(path)
        targets = {(path, name) for name in names}
        found = graph.reach(targets, frozenset((p, n) for p, n in targets if n not in bound))
        guarded: dict[str, tuple[GuardRow, str]] = {}
        everyone = self.reaches_everyone(path, graph, found, names, guarded)
        if everyone is not None:
            return everyone, []
        unknown = graph.unknown.get(path) or graph.unknown.get("*")
        if unknown is not None and names:
            line, construct = unknown
            self.fail_unknown(
                path,
                f"{path}: unknown impact: {conftest}:{line} reaches this module through {construct}, which the "
                "planner cannot follow. Name the attribute in the conftest, or keep the change out of what it reaches.",
            )
            return None, []
        return None, self.guard_reasons(path, guarded) + self.reach_reasons(path, graph, found, names)

    def reaches_everyone(
        self,
        path: str,
        graph: ConftestGraph,
        found: dict[str, tuple[int, str, str]],
        names: dict[str, str],
        guarded: dict[str, tuple[GuardRow, str]],
    ) -> Reason | None:
        """A global-impact reason when an undeclared hook, autouse fixture or import-time code is in the reach.

        A hook or autouse fixture a ``[[conftest_guards]]`` row declares is bounded instead: its
        row is added to ``guarded`` with the unit it bounds (D-17). So is import-time code reaching
        only helpers of one row in an edit to the root conftest (D-20).
        """
        conftest = self.config.conftest
        for unit, (line, origin, _via) in sorted(found.items(), key=lambda item: item[1][0]):
            kind = graph.kind(unit)
            if kind in ("hook", "autouse", "module"):
                what = "import-time code" if kind == "module" else f"{unit}, {UNIT_KINDS[kind]},"
                detail = f"{conftest} {what} reaches {origin}, changed ({names[origin]})"
                if kind == "module":
                    row = self.import_time_guard(path, graph, origin, names)
                else:
                    row = self.declared_guard(unit)
                if row is not None:
                    guarded.setdefault(row.name, (row, detail))
                    continue
                return Reason("global-impact", path, f"{conftest}:{line}", detail)
        return None

    def declared_guard(self, unit: str) -> GuardRow | None:
        return next((row for row in self.config.conftest_guards if unit in row.units), None)

    def import_time_guard(self, path: str, graph: ConftestGraph, origin: str, names: dict[str, str]) -> GuardRow | None:
        """D-20: the row bounding an edit to root-conftest helpers its import-time code calls, or None.

        The edit is to the root conftest itself, the name import-time code reaches is a unit of the
        row, and no other changed name outside that row's units reaches import-time code.
        """
        if path != self.config.conftest:
            return None
        row = self.declared_guard(origin)
        if row is None:
            return None
        for name in names:
            if name not in row.units and graph.module.name in graph.reach(set(), seeds={name: name}):
                return None
        return row

    def guard_reasons(self, path: str, guarded: dict[str, tuple[GuardRow, str]]) -> list[Reason]:
        """D-17: the tests of each ``[[conftest_guards]]`` row bounding a hook or autouse fixture the change reaches."""
        conftest = self.config.conftest
        sides = [self.head.tree, *([self.base_tree] if self.base_tree is not None else [])]
        defined = {
            name for tree in sides for stmt in self.module_statements(tree, conftest) or [] for name in stmt.names
        }
        found: list[Reason] = []
        for name, (row, detail) in sorted(guarded.items()):
            where = f"{path}: [[conftest_guards]] row {name} in {self.config.path}"
            missing = [unit for unit in row.units if unit not in defined]
            if missing:
                self.fail_unknown(
                    path,
                    f"{where} names {', '.join(missing)}, which {conftest} defines on neither side of this change. "
                    "Drop the stale name from the row's units.",
                )
                continue
            evidence = f"{self.config.path} [[conftest_guards]] {name}"
            matched = [
                Reason("bounded-guard", path, evidence, f"{detail}; {row.reason}", test)
                for test in self._matching_tests(row.tests)
            ]
            if not matched:
                self.fail_unknown(
                    path, f"{where} names tests ({', '.join(row.tests)}) that match no test file. Fix the row's tests."
                )
            found += matched
        return found

    def conftest_edit(self, path: str) -> tuple[Reason | None, list[Reason]]:
        """D-13: plan a modified root conftest from the top-level statements its diff touches."""
        graph = self.conftest_graph()
        base = parse(self.base_tree.text(path) or "") if self.base_tree is not None else None
        changed = self.changed_statements(path)
        if graph is None or base is None or changed is None:
            self.fail_unknown(path, f"{path}: unknown impact: the root conftest does not parse on one side.")
            return None, []
        before = ConftestScanner(base, self.head.known, self.head.package_of(path), self.config.session_end_hooks).graph
        head = parse(self.head.tree.text(path) or "")
        sides = [module.body for module in (base, head) if module is not None]
        changed = semantic_statements(base, head, changed) if head is not None else changed
        names: dict[str, str] = {}
        guarded: dict[str, tuple[GuardRow, str]] = {}
        for stmt, low, high in changed:
            where = span(low, high)
            if stmt.kind == "doc":
                continue
            if stmt.kind == "bind" and not any(
                isinstance(inner, ast.Call | ast.Await | ast.Yield | ast.YieldFrom)
                for body in sides
                for node in body
                if node.lineno == stmt.start
                for inner in ast.walk(node)
            ):
                for name in stmt.names:
                    names.setdefault(name, where)
                continue
            if stmt.kind == "import" and (removed := self.removed_import(path, base, head, stmt, graph)):
                for name in removed:
                    names.setdefault(name, where)
                continue
            if stmt.kind != "def":
                what = "an import" if stmt.kind == "import" else "a statement that runs"
                detail = f"{path} import-time code changed ({where}): {what} when the conftest loads, for every test"
                return Reason("global-impact", path, f"{path}:{low}", detail), []
            name = stmt.names[0]
            for unit in (graph.units.get(name), before.units.get(name)):
                if unit is not None and unit.kind in ("hook", "autouse"):
                    detail = f"{path} {name}, {UNIT_KINDS[unit.kind]}, changed ({where})"
                    row = self.declared_guard(name)
                    if row is None:
                        return Reason("global-impact", path, f"{path}:{low}", detail), []
                    guarded.setdefault(row.name, (row, detail))
            names.setdefault(name, where)
            for unit in (graph.units.get(name), before.units.get(name)):
                if unit is not None and unit.fixture and unit.fixture != name:
                    names.setdefault(unit.fixture, where)
        if not names:
            return None, [Reason("conftest-edit", path, path, "only comments, blank lines or docstrings changed")]
        found = graph.reach(set(), seeds={name: name for name in names})
        everyone = self.reaches_everyone(path, graph, found, names, guarded)
        if everyone is not None:
            return everyone, []
        if "*" in graph.unknown:
            line, construct = graph.unknown["*"]
            self.fail_unknown(
                path,
                f"{path}: unknown impact: {path}:{line} uses {construct}, so what reaches this change cannot be "
                "followed.",
            )
            return None, []
        extra = {name: (name, name) for name in names}
        reasons = self.reach_reasons(path, graph, found, names, "conftest-edit", extra)
        return None, self.guard_reasons(path, guarded) + reasons

    def removed_import(
        self, path: str, base: ast.Module, head: ast.Module | None, stmt: Statement, graph: ConftestGraph
    ) -> tuple[str, ...]:
        """D-19: the names a top-level import the diff deletes stops binding, or nothing when it stays global.

        The import counts as removed only when it is on the base side alone, no head import binds any
        of its names, and every module it named resolves in the repository and is still in the head
        conftest's import-time closure, so loading the conftest still runs that module. An added or
        changed import, a typing-only one, and one naming a module outside the repository or one
        that drops out of the closure all return nothing, and the caller keeps them global.
        """
        if head is None or stmt.typing_only:
            return ()
        node = next(
            (
                n
                for n in base.body
                if isinstance(n, ast.Import | ast.ImportFrom)
                and n.lineno == stmt.start
                and bound_names(n) == stmt.names
            ),
            None,
        )
        if node is None or not stmt.names or set(stmt.names) & set(import_bindings(head)):
            return ()
        package = self.head.package_of(path)
        loaded = self.conftest_imports(graph)
        for alias in node.names:
            single = copy.copy(node)
            single.names = [alias]
            targets = imported_modules(single, package, self.head.known)
            if not targets or any(self.head.known[target] not in loaded for target in targets):
                return ()
        return stmt.names

    def conftest_file_reasons(self, path: str) -> list[Reason]:
        """The root conftest's own path-literal, scanner and map rows; the import rule does not apply (D-13)."""
        found = self.literal_reasons(self.head, path)
        found += self.table_reasons(path, self.config.scanners, "scanner", self.head)
        return found + self.table_reasons(path, self.config.maps, "map", self.head)

    def reach_reasons(
        self,
        path: str,
        graph: ConftestGraph,
        found: dict[str, tuple[int, str, str]],
        names: dict[str, str],
        rule: str = "conftest-reach",
        extra: dict[str, tuple[str, str]] | None = None,
    ) -> list[Reason]:
        """The test files naming a conftest fixture or helper that reaches the change, directly or through a test helper."""
        conftest = self.config.conftest
        words: dict[str, tuple[str, str]] = dict(extra or {})
        for name, (_line, origin, _via) in sorted(found.items()):
            unit = graph.units.get(name)
            if unit is None:
                continue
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
            reaches = f"{conftest} {unit} changed" if unit == origin else f"{conftest} {unit} reaches {origin}, changed"
            detail = f"{reaches} ({names[origin]}); the test names {word}"
            for test, line in sorted(index.get(word, {}).items()):
                found_reasons.append(Reason(rule, path, f"{test}:{line}", detail, test))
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
                    found_reasons.append(Reason(rule, path, evidence, detail, site[0]))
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
            for test in index.tests_by_stem.get(stem, ()):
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
            for test in self._matching_tests(row.tests):
                found.append(Reason(rule, path, evidence, row.reason, test, row.platforms))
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
            Reason("bounded-trigger", trigger.changed_path, trigger.evidence, row.reason, test, row.platforms)
            for test in self._matching_tests(row.tests)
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


def global_impact_message(path: str, detail: str) -> str:
    return (
        f"{path}: this change reaches every test ({detail}). A pull request or merge-queue candidate never "
        "runs the whole suite, and no run of it is accepted as proof, so this plan cannot pass. Split the "
        "change so this path goes in a pull request of its own, or bound it: move the change out of what "
        "reaches every test."
    )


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


MERGE_QUEUE_REF = "mergify/merge-queue/"
METADATA_SUMMARY = "<summary>Metadata for CI tooling, read by <code>mergify ci</code></summary>"
COMMIT_ID = re.compile(r"^[0-9a-f]{40}$")
YAML_KEY = re.compile(r"^([A-Za-z_][\w-]*):(?: (.*))?$")
YAML_PLAIN = re.compile(r"^[A-Za-z0-9_./+-][^#:]*$")


MERGIFY_LOGIN = "mergify[bot]"


class CandidateError(Exception):
    """The draft metadata or a queued pull request could not be read, so there are no diagnostics."""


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


def ensure_commits(repo: Path, shas: list[str], timeout: float) -> None:
    """Fetch the commits a candidate needs, and its full history when the checkout is shallow, within ``timeout`` seconds."""
    missing = [sha for sha in dict.fromkeys(shas) if not has_commit(repo, sha)]
    shallow = git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true"
    if missing or shallow:
        unshallow = ["--unshallow"] if shallow else []
        command = ["git", "-C", str(repo), "fetch", "--no-tags", "--quiet", *unshallow, "origin", *missing]
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        else:
            proc = subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
            )
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop_group(proc)
            raise CandidateError(
                f"fetching {', '.join(missing) or 'the full history'} took over {timeout:g} s"
            ) from None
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


def refusals(plan: dict) -> set[str]:
    return {item["changed_path"] for item in plan["global_impact"]} | {item["path"] for item in plan["unmapped"]}


def ahead_refusals(repo: Path, config: Config, meta: dict) -> set[str] | None:
    """The paths that refuse a plan of the span the pull requests queued ahead add, queue base to checking base."""
    try:
        ensure_commits(repo, [meta["queue_base_sha"], meta["checking_base_sha"]], config.fetch_timeout)
        return refusals(build_plan(repo, config, "pull_request", meta["checking_base_sha"], meta["queue_base_sha"]))
    except (CandidateError, PlanError):
        return None


def own_refusals(repo: Path, config: Config, api: str, token: str, github_repo: str, number: int) -> set[str]:
    """The paths that refuse a queued pull request's own merge-base..head plan."""
    record = pull_request(api, token, github_repo, number)
    shas = [side.get("sha") if isinstance(side, dict) else None for side in (record.get("base"), record.get("head"))]
    if not all(isinstance(sha, str) and COMMIT_ID.match(sha) for sha in shas):
        raise CandidateError(f"the record of pull request #{number} has no base or head commit id")
    ensure_commits(repo, [str(sha) for sha in shas], config.fetch_timeout)
    return refusals(build_plan(repo, config, "pull_request", str(shas[1]), str(shas[0])))


def queue_diagnostics(repo: Path, config: Config, args: argparse.Namespace, plan: dict) -> dict | None:
    """D-11: name the queued pull request that carries each refusal of a candidate; never the verdict."""
    trusted = args.author == MERGIFY_LOGIN and bool(args.github_repo) and args.head_repo == args.github_repo
    if not is_candidate(args.event, args.head_ref) or not trusted or plan["mode"] != "failed":
        return None
    record: dict = {"pull_requests": [], "refusals": [], "problem": ""}
    try:
        body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else ""
        meta = parse_metadata(body)
    except (OSError, UnicodeDecodeError, CandidateError) as exc:
        record["problem"] = f"no diagnostics: {exc}"
        return record
    record["pull_requests"] = meta["pull_requests"]
    api = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
    token = os.environ.get("GITHUB_TOKEN", "")
    own: dict[int, set[str] | None] = {}
    for number in meta["pull_requests"]:
        try:
            own[number] = own_refusals(repo, config, api, token, args.github_repo, number) if token else None
        except (CandidateError, PlanError):
            own[number] = None
    under_test = meta["pull_requests"][-1]
    paths = [item["changed_path"] for item in plan["global_impact"]] + [item["path"] for item in plan["unmapped"]]
    ahead: set[str] | None = None
    span = f"the pull requests queued ahead ({meta['queue_base_sha'][:12]}..{meta['checking_base_sha'][:12]})"
    for path in dict.fromkeys(paths):
        listed = [n for n in meta["pull_requests"] if own[n] is not None and path in own[n]]
        names = [f"#{n}, the pull request under test" if n == under_test else f"#{n}, queued ahead" for n in listed]
        if not listed:
            ahead = ahead_refusals(repo, config, meta) if ahead is None else ahead
            names = [span] if path in ahead else []
        record["refusals"].append(
            {
                "path": path,
                "carried_by": listed,
                "message": f"{path}: carried by {'; '.join(names)}" if names else f"{path}: carrier unavailable",
            }
        )
    return record


def _selected_platforms(reasons: list[Reason], all_platforms: tuple[str, ...]) -> tuple[str, ...]:
    if any(not reason.platforms for reason in reasons):
        return all_platforms
    return tuple(name for name in all_platforms if any(name in reason.platforms for reason in reasons))


def shard_plan(config: Config, files: list[str] | dict[str, list[str]], full: bool) -> dict[str, dict]:
    """Shards per OS: the cap in full mode; otherwise enough for the file count and, with a duration
    table, for the files' measured seconds, a file the table lacks weighing the table's mean."""
    result = {}
    for os_name, layout in sorted(config.shards.items()):
        os_files = files if isinstance(files, list) else files.get(os_name, [])
        entry: dict = {}
        if full:
            shards = layout.max_shards
        elif not os_files:
            shards = 0
        else:
            shards = math.ceil(len(os_files) / layout.files_per_shard)
            if layout.durations:
                mean = sum(layout.durations.values()) / len(layout.durations)
                seconds = sum(layout.durations.get(file, mean) for file in os_files)
                shards = max(shards, math.ceil(seconds / layout.seconds_per_shard))
                entry["estimated_seconds"] = round(seconds)
            shards = max(1, min(layout.max_shards, shards))
        result[os_name] = {"count": shards, "shards": [f"{i}/{shards}" for i in range(1, shards + 1)], **entry}
    return result


def changed_paths(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    out = git(repo, "diff", "--name-status", "--no-renames", "-z", base, head)
    fields = [f for f in out.decode("utf-8", "replace").split("\0") if f]
    return [(fields[i][0], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]


def _collector_paused(plan: Callable[..., dict]) -> Callable[..., dict]:
    """Run ``plan`` with the cyclic garbage collector paused, restoring the caller's setting after.

    A plan keeps every parsed tree alive and builds no reference cycle, so each collection only
    rescans those trees: a whole-tree plan ran 472 of them, for about 45 percent of its CPU time,
    and reference counting frees all it discards.
    """

    @functools.wraps(plan)
    def paused(*args, **kwargs) -> dict:
        enabled = gc.isenabled()
        gc.disable()
        try:
            return plan(*args, **kwargs)
        finally:
            if enabled:
                gc.enable()

    return paused


@_collector_paused
def build_plan(
    repo: Path,
    config: Config,
    event: str,
    to: str,
    base: str | None,
    all_tracked: bool = False,
    os_name: str | None = None,
) -> dict:
    """Compute the plan as a JSON-ready dict; the command line and the inventory tests both call this."""
    if event not in config.full_events + config.selected_events:
        raise PlanError(f"event {event!r} is in neither [modes] full nor [modes] selected of {config.path}")
    if os_name is not None and os_name not in config.shards:
        raise PlanError(f"no [shards.{os_name}] table in the config, so there is no shard count for {os_name}")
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
    if os_name is not None:
        plan["os"] = os_name
    head_tree = Tree(repo, head_sha)
    if event in config.full_events and not all_tracked:
        plan["mode"] = "full"
        plan["test_file_count"] = sum(1 for p in head_tree.paths if first_match(p, config.test_globs))
        plan["full_reasons"].append(
            {"rule": "event", "changed_path": "", "evidence": f"{config.path} [modes] full", "detail": event}
        )
        plan["shards"] = shard_plan(config, [], True)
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
    selected: dict[str, dict[Reason, None]] = {}
    for status, path in changes:
        planned = status == "M" and not all_tracked and bool(path)
        edited = planned and path == config.conftest
        locked = planned and path == config.lock_path
        project = planned and path == config.pyproject_path
        derived_file = edited or locked or project
        found = None if derived_file else planner.full_trigger(path, status, all_tracked)
        row, trigger = found if found is not None else (None, None)
        derived: list[Reason] = []
        if edited:
            trigger, derived = planner.conftest_edit(path)
        elif locked:
            trigger, derived = planner.lock_change(path)
        elif project:
            trigger, derived = planner.pyproject_change(path)
        elif trigger is None and not all_tracked:
            trigger, derived = planner.conftest_reach(path, status)
        if trigger is not None and (row is None or not row.tests):
            impact = trigger.as_json()
            impact["message"] = global_impact_message(path, trigger.detail)
            plan["global_impact"].append(impact)
            plan["changed"].append({"path": path, "status": status, "rules": ["global-impact"], "selects": 0})
            continue
        own = planner.conftest_file_reasons(path) if derived_file else planner.reasons(path, status, all_tracked)
        reasons = derived + own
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
        plan["changed"].append(entry)
        if not reasons and not planner.failures:
            plan["unmapped"].append({"path": path, "message": unmapped_message(path, config.path)})
        plan["unmapped"] += planner.failures
        planner.failures = []
        for reason in reasons:
            if reason.test in head_tests:
                bucket = selected.get(reason.test)
                if bucket is None:
                    selected[reason.test] = {reason: None}
                else:
                    bucket[reason] = None
    all_platforms = tuple(sorted(config.shards))
    os_files: dict[str, list[str]] = {name: [] for name in all_platforms}
    selected_entries = []
    other_os_selected = []
    for test, reason_map in sorted(selected.items()):
        reasons = list(reason_map)
        platforms = _selected_platforms(reasons, all_platforms)
        for name in platforms:
            os_files[name].append(test)
        entry: dict[str, object] = {"file": test, "reasons": [r.as_json() for r in reasons]}
        if platforms != all_platforms:
            entry["platforms"] = list(platforms)
        if os_name is None or os_name in platforms:
            selected_entries.append(entry)
        else:
            other_os_selected.append({"file": test, "platforms": list(platforms)})
    plan["selected"] = selected_entries
    if other_os_selected:
        plan["other_os_selected"] = other_os_selected
    if plan["unmapped"] or plan["global_impact"]:
        plan["mode"] = "failed"
    plan["shards"] = shard_plan(config, [] if plan["mode"] == "failed" else os_files, False)
    return plan


def describe(reason: dict) -> str:
    detail = f" ({reason['detail']})" if reason.get("detail") else ""
    return f"{reason['rule']}: {reason['changed_path']} at {reason['evidence']}{detail}"


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def markdown(plan: dict) -> str:
    total = plan["test_file_count"]
    lines = [f"## Test selection: {plan['mode']}", ""]
    if plan["mode"] == "failed":
        if plan["unmapped"]:
            lines += ["The plan failed: these changed paths have no mapping.", ""]
            lines += [f"- {cell(item['message'])}" for item in plan["unmapped"]]
        if plan.get("global_impact"):
            if plan["unmapped"]:
                lines.append("")
            lines += ["The plan failed closed: these changed paths reach every test.", ""]
            lines += [f"- {cell(item['message'])}" for item in plan["global_impact"]]
        queue = plan.get("merge_queue")
        if queue:
            lines += ["", "Merge-queue diagnostics, which never change this verdict:", ""]
            if queue["problem"]:
                lines.append(f"- {cell(queue['problem'])}")
            lines += [f"- {cell(item['message'])}" for item in queue["refusals"]]
    elif plan["mode"] == "full":
        lines.append(f"All {total} test files run.")
        lines.append("")
        lines += [f"- {cell(describe(r))}" for r in plan["full_reasons"]]
    else:
        target_os = plan.get("os")
        other_os = plan.get("other_os_selected") or []
        if not plan["selected"]:
            if other_os:
                scoped = ", ".join(f"{item['file']} [{', '.join(item['platforms'])}]" for item in other_os)
                where = f" for {target_os}" if target_os else ""
                lines.append(
                    f"0 of {total} test files selected{where} ({len(other_os)} scoped to other OSes: {scoped})."
                )
            else:
                declared = []
                for item in plan["changed"]:
                    note = f" ({item['note']})" if item.get("note") else ""
                    declared.append(f"{item['path']} is {', '.join(item['rules'])}{note}")
                lines.append(f"0 of {total} test files selected: {'; '.join(declared) or 'no paths changed'}.")
        else:
            where = f" for {target_os}" if target_os else ""
            lines.append(f"{len(plan['selected'])} of {total} test files selected{where}.")
            lines += ["", "| Test file | Reasons |", "|---|---|"]
            for item in plan["selected"]:
                reasons = "<br>".join(cell(describe(r)) for r in item["reasons"])
                lines.append(f"| {item['file']} | {reasons} |")
            if other_os:
                scoped = ", ".join(f"{item['file']} [{', '.join(item['platforms'])}]" for item in other_os)
                lines += ["", f"Scoped to other OSes (not run{where}): {scoped}."]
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
    return repo, load_config(config_path, display, repo)


def github_outputs(plan: dict, os_name: str) -> str:
    shards = plan["shards"].get(os_name)
    if shards is None:
        raise PlanError(f"no [shards.{os_name}] table in the config, so there is no shard count for {os_name}")
    return f"mode={plan['mode']}\nshard_count={shards['count']}\nshards={json.dumps(shards['shards'], separators=(',', ':'))}\n"


def run_plan(args: argparse.Namespace) -> int:
    repo, config = repo_and_config(args)
    if args.github_output and not args.os:
        raise PlanError("--github-output needs --os, the OS whose shard count to write")
    plan = build_plan(repo, config, args.event, args.to, args.base, args.all_tracked, os_name=args.os)
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as out:
            out.write(github_outputs(plan, args.os))
    if not args.all_tracked:
        diagnostics = queue_diagnostics(repo, config, args, plan)
        if diagnostics is not None:
            plan["merge_queue"] = diagnostics
    if args.json:
        Path(args.json).write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    summary = markdown(plan)
    if args.markdown:
        Path(args.markdown).write_text(summary, encoding="utf-8")
    print(summary)
    if plan["mode"] == "failed":
        for item in plan["unmapped"] + plan["global_impact"]:
            print(f"select_tests: {item['message']}", file=sys.stderr)
        return 1
    return 0


def junit_reports(junit: list[str]) -> list[str]:
    """The report paths, with each directory replaced by every ``junit.xml`` beneath it.

    One downloaded artifact lands straight in the directory and several land one per
    subdirectory, so CI passes the directory and both layouts read the same.
    """
    reports = []
    for path in junit:
        if not Path(path).is_dir():
            reports.append(path)
            continue
        found = sorted(str(report) for report in Path(path).rglob("junit.xml"))
        if not found:
            raise PlanError(f"no JUnit report under {path}")
        reports += found
    return reports


def junit_cases(junit: list[str]) -> list[ElementTree.Element]:
    cases = []
    for report in junit_reports(junit):
        try:
            root = ElementTree.parse(report).getroot()
        except (OSError, ElementTree.ParseError) as exc:
            raise PlanError(f"cannot read the JUnit report {report}: {exc}") from exc
        cases += root.iter("testcase")
    return cases


def case_resolver(test_files: list[str]):
    """A function from a JUnit case and its dotted name to the test file holding it, or None."""
    by_module = {}
    for test in test_files:
        for name in module_names(test, (".",)):
            by_module[name] = test
    known = set(test_files)

    def resolve(case: ElementTree.Element, dotted: str) -> str | None:
        file = case.get("file", "").replace("\\", "/")
        if file in known:
            return file
        parts = dotted.split(".")
        return next(
            (
                by_module[".".join(parts[:end])]
                for end in range(len(parts), 0, -1)
                if ".".join(parts[:end]) in by_module
            ),
            None,
        )

    return resolve


def failing_files(junit: list[str], test_files: list[str]) -> tuple[list[str], list[str]]:
    """The test files with a failed or errored case in the JUnit reports, and the class names no file matched."""
    resolve = case_resolver(test_files)
    files: set[str] = set()
    unresolved: set[str] = set()
    for case in junit_cases(junit):
        if case.find("failure") is None and case.find("error") is None:
            continue
        classname = case.get("classname", "")
        match = resolve(case, classname)
        if match is None:
            unresolved.add(classname or case.get("name", ""))
        else:
            files.add(match)
    return sorted(files), sorted(unresolved)


def case_nodeid(file: str, dotted: str, name: str) -> str:
    """A JUnit case's pytest node id: its file, the classes its dotted name holds past the module, then its name."""
    module = file.removesuffix(".py").replace("/", ".")
    classes = dotted[len(module) + 1 :].split(".") if dotted.startswith(module + ".") else []
    return "::".join([file, *classes, name])


def write_test_durations(path: Path, per_test: dict[str, float], floor: float) -> None:
    """The per-test table ``pytest_ci_shard`` balances by: tests at or over ``floor``, and the mean of the rest."""
    rest = [value for value in per_test.values() if value < floor]
    table = {
        "default_seconds": round(sum(rest) / len(rest), 3) if rest else 0.0,
        "tests": {nodeid: round(value, 1) for nodeid, value in sorted(per_test.items()) if value >= floor},
    }
    path.write_text(json.dumps(table, indent=1) + "\n", encoding="utf-8")


def run_record_durations(args: argparse.Namespace) -> int:
    repo, config = repo_and_config(args)
    layout = config.shards.get(args.os)
    if layout is None or not layout.durations_path:
        raise PlanError(f"[shards.{args.os}] in {config.path} names no durations table to record")
    tests = sorted(p for p in Tree(repo, rev_parse(repo, args.to)).paths if first_match(p, config.test_globs))
    resolve = case_resolver(tests)
    seconds: dict[str, float] = {}
    per_test: dict[str, float] = {}
    unresolved: set[str] = set()
    for case in junit_cases(args.junit):
        dotted = case.get("classname") or case.get("name", "")
        file = resolve(case, dotted)
        if file is None:
            unresolved.add(dotted)
            continue
        took = float(case.get("time") or 0)
        seconds[file] = seconds.get(file, 0.0) + took
        if case.get("classname"):
            nodeid = case_nodeid(file, dotted, case.get("name", ""))
            per_test[nodeid] = per_test.get(nodeid, 0.0) + took
    if not seconds:
        raise PlanError("the JUnit reports name no case of a tracked test file")
    table = {file: round(value, 1) for file, value in sorted(seconds.items())}
    (repo / layout.durations_path).write_text(json.dumps(table, indent=1) + "\n", encoding="utf-8")
    print(f"record-durations: {len(table)} test files, {round(sum(table.values()))} s, to {layout.durations_path}")
    if layout.test_durations_path:
        write_test_durations(repo / layout.test_durations_path, per_test, layout.min_test_seconds)
        print(f"record-durations: tests of {layout.min_test_seconds} s or more, to {layout.test_durations_path}")
    if unresolved:
        print(f"record-durations: cases no test file matched: {', '.join(sorted(unresolved))}", file=sys.stderr)
    return 0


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
                        f"the change touched {paths}, which reaches every test, so its pull request plan failed "
                        "closed and no selected run covered it"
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
ADMIT_ENV = "SELECT_TESTS_ADMIT"
ON_HOLD_CHOICES = frozenset({"serial", "defer"})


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


def _command_env(name: str) -> list[str]:
    parts = shlex.split(os.environ.get(name, ""), posix=os.name != "nt")
    return [part[1:-1] if len(part) > 1 and part[0] == part[-1] == '"' else part for part in parts]


def pressure_over_limit(repo: Path, config: Config) -> str:
    """The first pressure reading at or over its ``[local.load]`` limit, or "" when none is or none can be read."""
    for resource, kind, window, limit in config.load_limits:
        try:
            text = (repo / config.pressure_dir / resource).read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            fields = line.split()
            if not fields or fields[0] != kind:
                continue
            values = dict(field.split("=", 1) for field in fields[1:] if "=" in field)
            try:
                reading = float(values[window])
            except (KeyError, ValueError):
                continue
            if reading >= limit:
                return f"{resource} {kind} {window} {reading:g} is at or over its limit {limit:g}"
    return ""


def load_hold(repo: Path, config: Config) -> str:
    """Why host load holds the next pytest run, or "" when it is admitted."""
    if config.load_check:
        reason = pressure_over_limit(repo, config)
        if reason:
            return reason
    check = _command_env(ADMIT_ENV) or list(config.admit_command)
    if not check:
        return ""
    try:
        code = subprocess.run(
            check, cwd=repo, stdout=subprocess.DEVNULL, check=False, timeout=config.admit_timeout
        ).returncode
    except subprocess.TimeoutExpired:
        failure = f"ran past {config.admit_timeout:g} s"
    except OSError as exc:
        failure = f"could not run ({exc})"
    else:
        if code == 0:
            return ""
        if code in config.hold_exit_codes:
            return f"the admit command exited {code}"
        failure = f"exited {code}, which is not a hold exit code"
    print(f"selected-tests: warning: the admit command {failure}; the pressure check alone decides.", file=sys.stderr)
    return ""


def admitted_workers(repo: Path, workers: int, config: Config) -> int | None:
    """The workers host load admits for the next run; None when a hold defers it."""
    reason = load_hold(repo, config)
    if not reason:
        return workers
    if config.local_on_hold == "defer":
        print(f"selected-tests: host load holds the run ({reason}), so it is deferred.", file=sys.stderr)
        return None
    print(f"selected-tests: host load holds the run ({reason}), so this run uses -n 0.")
    return 0


def run_pytest(repo: Path, plan_path: Path, files: list[str], workers: int, timeout: float | None) -> int | None:
    """Run pytest over ``files`` with the plan plugin; None when the timeout stopped it."""
    wrapper = _command_env(WRAPPER_ENV)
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
    deferred = False
    with tempfile.TemporaryDirectory(prefix="select-tests-") as scratch:
        plan_path = Path(scratch) / "plan.json"
        local_plan = {**plan, "mode": "selected"} if plan["global_impact"] else plan
        plan_path.write_text(json.dumps(local_plan), encoding="utf-8")
        if tier_one:
            admitted = admitted_workers(repo, workers, config)
            if admitted is None:
                deferred = True
                left += tier_one
            else:
                failed = run_pytest(repo, plan_path, tier_one, admitted, None) != 0
                ran += tier_one
        started = time.monotonic()
        for start in range(0, len(tier_two), config.local_batch):
            batch = tier_two[start : start + config.local_batch]
            remaining = budget - (time.monotonic() - started)
            if failed or deferred or remaining <= 0:
                left += batch
                continue
            admitted = admitted_workers(repo, workers, config)
            if admitted is None:
                deferred = True
                left += batch
                continue
            code = run_pytest(repo, plan_path, batch, admitted, remaining)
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
            f"selected-tests: {paths} reaches every test, so the pull request's plan fails closed; split the "
            "change or bound it."
        )
    if failed:
        print("selected-tests: a selected test failed, so the push is refused.", file=sys.stderr)
        return 1
    if deferred:
        print(
            "selected-tests: host load held the run, so the push is refused; push again once it eases.",
            file=sys.stderr,
        )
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
    plan.add_argument("-A", "--author", default="", help="the pull request author's login, for a candidate")
    plan.add_argument("-P", "--head-repo", default="", help="the pull request head's owner/name, for a candidate")
    plan.add_argument("-F", "--body-file", help="a file holding the pull request body, for a candidate's diagnostics")
    plan.add_argument(
        "-R", "--github-repo", help="owner/name of the repository, read for a merge-queue candidate's draft"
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
    durations = commands.add_parser(
        "record-durations", help="write an OS's per-file and per-test seconds from a full run's JUnit reports"
    )
    durations.add_argument("-x", "--junit", nargs="+", required=True, help="the JUnit XML reports of every shard")
    durations.add_argument("-o", "--os", required=True, help="the OS whose [shards.<os>] durations table to write")
    durations.add_argument("-t", "--to", default="HEAD", help="the commit whose test files the cases map to")
    durations.add_argument("-r", "--repo", default=".", help="the repository root; default the current directory")
    durations.add_argument("-c", "--config", help=f"the selection config; default <repo>/{DEFAULT_CONFIG}")
    durations.set_defaults(handler=run_record_durations)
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
