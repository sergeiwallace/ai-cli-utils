#!/usr/bin/env python3
"""Plan which test files a change needs, and record why each one was chosen.

Usage::

    python3 scripts/select_tests.py plan                       plan HEAD against HEAD^1
    python3 scripts/select_tests.py plan -b origin/main -t HEAD
    python3 scripts/select_tests.py plan -e push               full mode, no diff read
    python3 scripts/select_tests.py plan -a                    every tracked path as changed
    python3 scripts/select_tests.py plan -j plan.json -m summary.md

The changed set is ``git diff --name-status --no-renames BASE...TO``: the change's effect
on the merge base, so a pull request's merge commit (``HEAD^1`` as base) gives exactly the
pull request's paths. A deleted path is resolved against the base side.

Each changed path is mapped to test files by static, one-hop evidence rules, each recording
the rule, the changed path and the evidence (a file and line in a test, or a row of
``config/test-selection.toml``). A path in ``[[full_triggers]]`` makes the plan ``full``. A
path no rule maps and no ``[[no_test]]`` row declares makes the plan ``failed``: unknown
impact is never run as everything and never skipped.

Exit status: 0 for a ``selected`` or ``full`` plan, 1 for a ``failed`` plan, 2 for a usage,
config or git error. The JSON plan goes to ``--json``, the Markdown summary to stdout and to
``--markdown``. Standard library only, so it runs on the Python 3.11 floor without a sync.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 1
DEFAULT_CONFIG = "config/test-selection.toml"
PATH_TOKEN = re.compile(r"[\w./\\-]+")
DOTTED = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$")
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
        reason = raw.get("reason", "")
        if not isinstance(name, str) or not name or not isinstance(reason, str) or not reason:
            raise PlanError(f"{where} needs a name and a reason")
        rows.append(Row(table, name, _strings(raw, "paths", where), _strings(raw, "tests", where), reason))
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
    )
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
        base = value.replace("\\", "/").rsplit("/", 1)[-1]
        if base:
            self.basenames.setdefault(base, []).append((path, line))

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


class Planner:
    def __init__(self, repo: Path, config: Config, head: Tree, base: Tree | None) -> None:
        self.repo = repo
        self.config = config
        self.head = Index.build(head, config)
        self.base_tree = base
        self._base_index: Index | None = None

    def base_index(self) -> Index:
        if self._base_index is None:
            if self.base_tree is None:
                raise PlanError("a deleted path needs a base commit")
            self._base_index = Index.build(self.base_tree, self.config)
        return self._base_index

    def site(self, index: Index, site: Site) -> tuple[str, str]:
        file, line = site
        return f"{file}:{line}", line_text(index.tree.lines(file), line)

    def reasons(self, path: str, status: str) -> list[Reason]:
        index = self.base_index() if status == "D" else self.head
        found: list[Reason] = []
        if index.is_test(path):
            if status == "D":
                found.append(Reason("deleted-test", path, path, "the test file was deleted; nothing is left to run"))
            else:
                found.append(Reason("changed-test", path, path, test=path))
        found += self.module_reasons(index, path)
        found += self.literal_reasons(index, path)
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
                        hits = self.direct_reasons(index, importer, "import")
                        for hit in hits:
                            found.append(Reason("nearest-importer", path, hit.evidence, " <- ".join(link), hit.test))
                        if not hits:
                            following.append((importer, link))
            frontier = following
        return found

    def literal_reasons(self, index: Index, path: str) -> list[Reason]:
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
        if not index.is_test(path):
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
            if pattern is None:
                continue
            evidence = f"{self.config.path} [[{table}]] {row.name}: {pattern}"
            for test in self.head.test_files:
                if first_match(test, row.tests):
                    found.append(Reason(rule, path, evidence, row.reason, test))
        return found

    def full_trigger(self, path: str, status: str, as_if_changed: bool) -> Reason | None:
        for row in self.config.full_triggers:
            pattern = first_match(path, row.paths)
            if pattern is None:
                continue
            evidence = f"{self.config.path} [[full_triggers]] {row.name}: {pattern}"
            tables = self.config.lint_only_tables.get(path)
            if tables and status == "M" and self.only_tables_changed(path, tables, as_if_changed):
                return None
            return Reason("full-trigger", path, evidence, row.reason)
        return None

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
) -> dict:
    """Compute the plan as a JSON-ready dict; the command line and the inventory tests both call this."""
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
        trigger = planner.full_trigger(path, status, all_tracked)
        if trigger is not None:
            plan["full_reasons"].append(trigger.as_json())
            plan["changed"].append({"path": path, "status": status, "rules": ["full-trigger"], "selects": 0})
            continue
        reasons = planner.reasons(path, status)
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
        if not reasons:
            plan["unmapped"].append({"path": path, "message": unmapped_message(path, config.path)})
        for reason in reasons:
            if reason.test in head_tests:
                selected.setdefault(reason.test, [])
                if reason not in selected[reason.test]:
                    selected[reason.test].append(reason)
    plan["selected"] = [
        {"file": test, "reasons": [r.as_json() for r in reasons]} for test, reasons in sorted(selected.items())
    ]
    if plan["unmapped"]:
        plan["mode"] = "failed"
    elif plan["full_reasons"]:
        plan["mode"] = "full"
    full = plan["mode"] == "full"
    count = plan["test_file_count"] if full else len(plan["selected"])
    plan["shards"] = shard_plan(config, 0 if plan["mode"] == "failed" else count, full)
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
        lines.append("The plan failed: these changed paths have no mapping.")
        lines.append("")
        lines += [f"- {cell(item['message'])}" for item in plan["unmapped"]]
    elif plan["mode"] == "full":
        lines.append(f"All {total} test files run.")
        lines.append("")
        lines += [f"- {cell(describe(r))}" for r in plan["full_reasons"]]
    elif not plan["selected"]:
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


def run_plan(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    config_path = Path(args.config) if args.config else repo / DEFAULT_CONFIG
    try:
        display = config_path.resolve().relative_to(repo).as_posix()
    except ValueError:
        display = str(config_path)
    config = load_config(config_path, display)
    plan = build_plan(repo, config, args.event, args.to, args.base, args.all_tracked)
    if args.json:
        Path(args.json).write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    summary = markdown(plan)
    if args.markdown:
        Path(args.markdown).write_text(summary, encoding="utf-8")
    print(summary)
    if plan["mode"] == "failed":
        for item in plan["unmapped"]:
            print(f"select_tests: {item['message']}", file=sys.stderr)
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
    plan.set_defaults(handler=run_plan)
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
