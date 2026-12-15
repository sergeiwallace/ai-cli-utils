"""ai copier-update — propagate project-template changes to downstream projects.

Two modes:

* **isolated** (default) — for each target repo, create a temporary git
  worktree off fresh ``origin/main``, run ``copier update`` there, and commit.
  After a successful push to ``main``, sync the main tree and remove the worktree. All churn is isolated
  from the repo's main working tree, so this is safe to run while other CC sessions
  are actively working in a repo. Before committing, the worktree gets the repo's
  dependency environment so its own commit and push hooks run as they would in the
  main tree: submodules are initialized recursively. If the root contains both
  ``pyproject.toml`` and ``uv.lock``, only the root Python project is synced with
  ``uv sync --frozen --all-extras --dev``. Otherwise, first-level Python projects
  with both files are synced, and a single nested project uses the root environment.
  JS projects receive the frozen install their lockfile names. After dependency
  installs, the same package manager runs each declared ``e2e:install`` script
  in the root package or a workspace named by a literal path or ``dir/*``.
  A missing installer, a failed install or script, or an environment directory
  that is not git-ignored fails the project before any commit. Conflicts and
  semantic failures are saved under verified ``refs/backup/`` anchors and filed
  as issues before cleanup. When the template has a Beads store beside the repository, the issue is a
  child of one epic per template commit in that store, assigned to the session
  ``fleet-liveness route --repo`` names for the repository (the filer when it names none).
  A fleet gate on main or a worktree push refusal routes the update through a pull request.
  Other rejected pushes and failed PR attempts are anchored, filed as recovery issues,
  and cleaned up. A later run protects any leftover whose state cannot be proved disposable.

* **direct** (``--no-isolate``) — legacy behaviour: run ``copier update`` straight in
  each repo's main working tree and leave the changes uncommitted for a manual
  commit+push. Fast, but races any active session in that repo. Use only when you
  know no session is working in the target(s).

Both modes read the canonical-readme-sync mapping at call time. Copier excludes
the mapped mirrors only when updating their source repository. If the mapping
cannot be read, the update warns once and continues without mirror exclusions.

For an isolated, no-push update, Python callers can pass ``inspect=True`` to
``run_copier_update()``. It returns a ``CopierUpdateInspection`` containing each
temporary commit hash and a copy of its changed files' final bytes. The temporary
worktree and branch are still removed before the function returns, so inspection
does not require a caller-managed cleanup step or leave resources behind.
"""

from __future__ import annotations

import base64
import fnmatch
import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath

import jinja2
import yaml
from jinja2.sandbox import SandboxedEnvironment

from . import output as _out
from .config import get_canonical_source_repo, get_fleet_registry_path
from .copier_mirror_lock import CopierMirrorLockError, copier_mirror_lock
from .copier_pr import (
    EnvironmentSyncError,
    PendingUpdatePR,
    _github_repo_is_archived,
    _open_update_pr,
    push_env,
    sync_locked_environment,
)
from .copier_recovery import (
    UnfiledRecoveryIssue,
    _anchor_failed_update,
    _check_recovery_target,
    _clean_anchored_pushfail,
    _file_recovery_issue,
    _push_backup_anchor,
)
from .git_repair import _creator_env, _git_env, repair_bare_worktree_config
from .git_transport import remote_refuses_writes
from .output import Tag

EX_CONFIG = 78
EX_TEMPFAIL = 75
EX_PARTIAL_MUTATION = 3


@dataclass(frozen=True)
class DeliveredUpdate:
    """A committed isolated update preserved as in-memory inspection data.

    ``changed_files`` maps repository-relative paths to their final bytes. A value
    of ``None`` records a file removed by the update.
    """

    project_dir: Path
    commit_hash: str
    changed_files: dict[str, bytes | None]


@dataclass(frozen=True)
class CopierUpdateInspection:
    """Inspectable outcome returned by ``run_copier_update(inspect=True)``.

    The worktree and temporary branch are already cleaned up when this result is
    returned. ``exit_code`` has the same meaning as the legacy integer return.
    """

    exit_code: int
    delivered_updates: tuple[DeliveredUpdate, ...]


@dataclass(frozen=True)
class TemplateChanges:
    """Rendered template changes and update policies relevant to parity."""

    paths: set[str]
    hunks: set[tuple[str, tuple[str, ...], tuple[str, ...]]]
    skip_if_exists: set[str]
    deleted_paths: set[str]
    excluded_on_update: set[str] = field(default_factory=set)
    previous_paths: set[str] = field(default_factory=set)
    # Questions the current template declares; None when its configuration could not be read.
    declared_questions: set[str] | None = None
    verified_render_paths: set[str] = field(default_factory=set)
    new_file_contents: dict[str, bytes] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedCopierSource:
    """Run-scoped source used instead of a mutable local template checkout."""

    source: str
    commit: str | None = None
    failure: str | None = None


@dataclass(frozen=True)
class RecoveredPushFailure:
    """A rejected main push preserved under a verified backup ref."""

    anchor_ref: str
    push_error: str


@dataclass(frozen=True)
class RecoveredCommitFailure:
    """A rejected update commit preserved under a verified backup ref."""

    anchor_ref: str
    commit_error: str


def write_copier_update_inspection(inspection: CopierUpdateInspection, output_path: Path) -> None:
    """Write an inspection result as JSON for a subprocess caller.

    File contents that are valid UTF-8 are emitted as strings with
    ``encoding: "utf-8"``. All other bytes use base64 with ``encoding:
    "base64"``. A null file value records a deletion.
    """

    def encode_content(content: bytes | None) -> dict[str, str] | None:
        if content is None:
            return None
        try:
            return {"encoding": "utf-8", "content": content.decode("utf-8")}
        except UnicodeDecodeError:
            return {"encoding": "base64", "content": base64.b64encode(content).decode("ascii")}

    payload = {
        "exit_code": inspection.exit_code,
        "delivered_updates": [
            {
                "project_name": update.project_dir.name,
                "project_path": str(update.project_dir),
                "commit_hash": update.commit_hash,
                "changed_files": {path: encode_content(content) for path, content in update.changed_files.items()},
            }
            for update in inspection.delivered_updates
        ],
    }
    output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _find_copier_projects(projects_dir: Path) -> list[Path]:
    """Return project dirs under projects_dir that use project-template via copier."""
    result = []
    for answers_file in sorted(projects_dir.glob("*/.copier-answers.yml")):
        try:
            with answers_file.open() as f:
                data = yaml.safe_load(f) or {}
        except Exception:
            continue
        if "project-template" in str(data.get("_src_path", "")):
            result.append(answers_file.parent)
    return result


_EXCLUDE_DIRS = (".venv", "node_modules", "target", ".worktrees", ".git", "__pycache__")


def _changed_paths(porcelain: str, base: Path) -> list[str]:
    """Absolute paths of files reported changed by `git status --porcelain`.

    Handles rename entries (`R  old -> new` keeps the new path) and quoted paths.
    """
    paths = []
    for line in porcelain.splitlines():
        if not line.strip():
            continue
        rest = line[3:]  # strip the 2-char status field + separating space
        if " -> " in rest:
            rest = rest.split(" -> ", 1)[1]
        rest = rest.strip().strip('"')
        if rest:
            paths.append(str(base / rest))
    return paths


_CONFLICT_MARKER = r"^<<<<<<<( |$)"


def _conflict_files(project_dir: Path, paths: list[str] | None = None) -> list[str]:
    """Return files containing git conflict markers.

    When `paths` is given, only those files are scanned — this is the correct scope
    after a copier run, because a *real* conflict marker only ever appears in a file
    copier itself modified. Scanning the whole tree (paths=None) also matches files
    that start a line with `<<<<<<<` as content (test fixtures, conflict-handling code,
    docs about merges) and reports them as false-positive conflicts. Only a line that
    *starts* with the marker counts, the shape Git and Copier both write, so a comment that
    merely mentions it mid-line is not a conflict.
    """
    if paths is not None:
        existing = [p for p in paths if Path(p).exists()]
        if not existing:
            return []
        cmd = ["grep", "-lE", "--binary-files=without-match", _CONFLICT_MARKER, *existing]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().splitlines()
        return []

    cmd = [
        "grep",
        "-rlE",
        "--binary-files=without-match",
        _CONFLICT_MARKER,
        str(project_dir),
    ]
    for d in _EXCLUDE_DIRS:
        cmd += ["--exclude-dir", d]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip().splitlines()
    return []


def _load_answers(answers_file: Path) -> dict[str, object] | None:
    """Load Copier answers, returning None for missing or malformed files."""
    try:
        with answers_file.open() as file:
            data = yaml.safe_load(file)
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


_SSH_GITHUB_SOURCE = re.compile(r"^(?:git@github\.com:|ssh://git@github\.com/)(?P<path>[^/]+/[^/]+?)(?:\.git)?/?$")


@functools.cache
def _reachable_source(source: str) -> str:
    """A GitHub SSH template source this host cannot reach is read over HTTPS instead.

    A project stores whichever spelling the machine that generated it used. A host with SSH keys
    keeps the stored SSH URL; a host that authenticates over HTTPS cannot clone
    it, so every update of such a project failed before Copier ran. The stored answer is untouched:
    only this run's source changes, and the answers file is restored afterwards.
    """
    match = _SSH_GITHUB_SOURCE.match(source)
    if match is None:
        return source
    env = {**_git_env(), "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=10", "GIT_TERMINAL_PROMPT": "0"}
    try:
        probe = subprocess.run(
            ["git", "ls-remote", "--exit-code", source, "HEAD"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return f"https://github.com/{match['path']}.git"
    return source if probe.returncode == 0 else f"https://github.com/{match['path']}.git"


def _resolve_copier_source(project_dir: Path, answers: dict[str, object]) -> str | None:
    """Resolve a local Copier source before changing the working directory."""
    source = answers.get("_src_path")
    if not isinstance(source, str) or not source:
        return None
    if source.startswith(("git@", "http://", "https://", "ssh://", "file://")):
        return _reachable_source(source)
    source_path = Path(source)
    if not source_path.is_absolute():
        # A bare name such as ``project-template`` names a sibling checkout in the fleet layout.
        candidates = [project_dir / source_path, project_dir.parent / source_path]
        source_path = next((path for path in candidates if path.exists()), candidates[0])
    return str(source_path.resolve())


_DEFAULT_BRANCH = re.compile(r"^ref:\s+(?P<ref>refs/heads/.+)\s+HEAD$")


def _prepare_local_source(checkout: Path, temporary_root: Path, index: int) -> PreparedCopierSource:
    """Fetch and snapshot a local checkout's origin default branch without changing its worktree."""
    fetch = subprocess.run(
        ["git", "-C", str(checkout), "fetch", "--quiet", "origin"],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if fetch.returncode != 0:
        return PreparedCopierSource(str(checkout), failure="local template fetch origin failed")

    remote_head = subprocess.run(
        ["git", "-C", str(checkout), "ls-remote", "--symref", "origin", "HEAD"],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    if remote_head.returncode != 0:
        return PreparedCopierSource(str(checkout), failure="local template origin default branch could not be resolved")
    default_ref = next(
        (match["ref"] for line in remote_head.stdout.splitlines() if (match := _DEFAULT_BRANCH.match(line))),
        None,
    )
    if default_ref is None:
        return PreparedCopierSource(str(checkout), failure="local template origin has no resolvable default branch")

    remote_ref = f"refs/remotes/origin/{default_ref.removeprefix('refs/heads/')}"
    resolved = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--verify", f"{remote_ref}^{{commit}}"],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    commit = resolved.stdout.strip()
    if resolved.returncode != 0 or not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit):
        return PreparedCopierSource(
            str(checkout), failure="local template origin default branch commit was unavailable after fetch"
        )

    snapshot = temporary_root / f"source-{index}"
    clone = subprocess.run(
        ["git", "clone", "--quiet", "--shared", "--no-checkout", str(checkout), str(snapshot)],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if clone.returncode != 0:
        return PreparedCopierSource(str(checkout), failure="local template snapshot clone failed")
    detach = subprocess.run(
        ["git", "-C", str(snapshot), "checkout", "--quiet", "--detach", commit],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if detach.returncode != 0:
        return PreparedCopierSource(str(checkout), failure="local template snapshot checkout failed")
    return PreparedCopierSource(str(snapshot), commit=commit)


@contextmanager
def _prepared_copier_sources(projects: list[Path]) -> Iterator[dict[Path, PreparedCopierSource]]:
    """Prepare each distinct local checkout once and clean all snapshots after the run."""
    with tempfile.TemporaryDirectory(prefix="ai-copier-sources-") as temporary_dir:
        temporary_root = Path(temporary_dir)
        prepared_by_checkout: dict[Path, PreparedCopierSource] = {}
        prepared_by_project: dict[Path, PreparedCopierSource] = {}
        for project_dir in projects:
            answers = _load_answers(project_dir / ".copier-answers.yml")
            if answers is None:
                continue
            source = _resolve_copier_source(project_dir, answers)
            if source is None:
                continue
            raw_source = answers.get("_src_path")
            if not isinstance(raw_source, str) or raw_source.startswith(
                ("git@", "http://", "https://", "ssh://", "file://")
            ):
                prepared_by_project[project_dir] = PreparedCopierSource(source)
                continue
            checkout = Path(source)
            # Preserve the existing downstream error for a missing/non-directory path. A real
            # local checkout is the only source whose origin can be prepared here.
            if not checkout.is_dir():
                prepared_by_project[project_dir] = PreparedCopierSource(source)
                continue
            checkout = checkout.resolve()
            prepared = prepared_by_checkout.get(checkout)
            if prepared is None:
                prepared = _prepare_local_source(checkout, temporary_root, len(prepared_by_checkout))
                prepared_by_checkout[checkout] = prepared
            prepared_by_project[project_dir] = prepared
        yield prepared_by_project


def _template_commit_note(prepared: PreparedCopierSource | None) -> str:
    """Human-readable commit suffix for a project result."""
    return f" (template {prepared.commit[:12]})" if prepared is not None and prepared.commit is not None else ""


def _restore_answer_source(
    answers_file: Path, source: object, original_answers: dict[str, object], original_text: str
) -> bool:
    """Keep the stored source spelling stable after using an absolute local source."""
    answers = _load_answers(answers_file)
    if answers is None:
        return False
    answers["_src_path"] = source
    if answers == original_answers:
        answers_file.write_text(original_text)
    else:
        answers_file.write_text(yaml.safe_dump(answers, sort_keys=False, allow_unicode=True))
    return True


_ANSWERS_NOT_PRESERVED = "stored Copier answers were not preserved"
_MISSING = object()


def _unpreserved_answers(
    before: dict[str, object], after: dict[str, object], declared_questions: set[str] | None
) -> list[str]:
    """Stored answers to questions the template still declares that the update dropped or changed.

    Copier records answers only for declared questions, so an answer to a question the template
    removed drops by design. When the template's questions are unknown, every stored answer counts.
    """
    return [
        key
        for key, value in before.items()
        if not key.startswith("_")
        and (declared_questions is None or key in declared_questions)
        and after.get(key, _MISSING) != value
    ]


def _unpreserved_answers_error(keys: list[str], after: dict[str, object]) -> str:
    """Name the lost answers; a dropped declared answer is how Copier treats a ``when: false`` question."""
    dropped = [key for key in keys if key not in after]
    changed = [key for key in keys if key in after]
    parts = []
    if dropped:
        parts.append(
            f"dropped {', '.join(dropped)} (Copier discards the stored answer to a question whose"
            " `when` renders false, as with `when: false`; `ask: false` keeps the question unprompted and its answer recorded)"
        )
    if changed:
        parts.append(f"changed {', '.join(changed)}")
    return f"{_ANSWERS_NOT_PRESERVED}: {'; '.join(parts)}"


def _is_semantic_update_failure(error: str) -> bool:
    """Whether an error means Copier changed files but the result is unsafe to commit."""
    return error.startswith(_ANSWERS_NOT_PRESERVED)


def _path_candidates(path: str) -> set[str]:
    """Return Copier template and rendered destination spellings for a path."""
    candidates = {path}
    if path.endswith(".jinja"):
        candidates.add(path.removesuffix(".jinja"))
    return candidates


def _parse_diff_hunks(diff: str) -> tuple[set[str], set[tuple[str, tuple[str, ...], tuple[str, ...]]]]:
    """Extract changed paths and zero-context hunks from a Git diff."""
    paths: set[str] = set()
    hunks: set[tuple[str, tuple[str, ...], tuple[str, ...]]] = set()
    path: str | None = None
    removed: list[str] = []
    added: list[str] = []

    def finish_hunk() -> None:
        if path is not None and (removed or added):
            hunks.add((path, tuple(removed), tuple(added)))

    for line in diff.splitlines():
        if line.startswith("diff --git "):
            finish_hunk()
            removed = []
            added = []
            parts = line.split(" ", 3)
            path = parts[3].removeprefix("b/") if len(parts) == 4 else None
            if path:
                paths.add(path)
        elif line.startswith("@@ "):
            finish_hunk()
            removed = []
            added = []
        elif line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])
        elif line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    finish_hunk()
    return paths, hunks


def _template_config(template_dir: Path, revision: str = "HEAD") -> dict[str, object]:
    """Read Copier configuration, retaining the empty mapping fallback for callers."""
    return _read_template_config(template_dir, revision) or {}


def _read_template_config(template_dir: Path, revision: str = "HEAD") -> dict[str, object] | None:
    """Read the Copier configuration at a revision. An absent config uses defaults."""
    for config_name in ("copier.yml", "copier.yaml"):
        result = subprocess.run(
            ["git", "-C", str(template_dir), "show", f"{revision}:{config_name}"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        if result.returncode != 0:
            continue
        if not isinstance(result.stdout, str):
            return None
        try:
            config = yaml.safe_load(result.stdout) or {}
        except yaml.YAMLError:
            return None
        if not isinstance(config, dict):
            return None
        return config
    return {}


def _template_subdirectory(config: dict[str, object]) -> str:
    """Return the current Copier render subdirectory, if one is configured."""
    subdirectory = config.get("_subdirectory")
    return subdirectory.strip("/") if isinstance(subdirectory, str) else ""


def _rendered_template_path(path: str, subdirectory: str) -> str | None:
    """Convert a source-template path to its static Copier destination path."""
    if subdirectory:
        prefix = f"{subdirectory}/"
        if not path.startswith(prefix):
            return None
        path = path.removeprefix(prefix)
    if any("{{" in segment or "{%" in segment for segment in path.split("/")):
        return None
    return path.removesuffix(".jinja")


def _load_mirror_excludes(projects_dir: Path) -> dict[str, tuple[str, ...]]:
    """Map the canonical source repository to the paths Copier would render back to it."""
    source_repo = get_canonical_source_repo()
    config_path = projects_dir / source_repo / "config" / "canonical-readme-sync.toml"
    try:
        with config_path.open("rb") as file:
            rows = tomllib.load(file).get("readme", [])
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        _out.warning(Tag.COPIER, "update", f"Could not read {config_path}. Continuing without mirror exclusions.")
        return {}

    paths = set()
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or row.get("consumer_repo") != "project-template":
                continue
            consumer_path = row.get("consumer_path")
            if isinstance(consumer_path, str) and (path := _rendered_template_path(consumer_path, "template")):
                paths.add(path)
    return {source_repo: tuple(sorted(paths))}


def _load_archived_repos(projects_dir: Path, *, include_retired_stores: bool = False) -> frozenset[str]:
    """Names of repositories the fleet manifest marks archived.

    A stale copy of one can linger in the projects directory with no remote and no issue store,
    so an update could neither be pushed nor reported. A missing manifest skips nothing quietly,
    as a projects directory need not hold the canonical source repository.
    """
    path = projects_dir / get_canonical_source_repo() / "config" / "bd_fleet_prefixes.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeError, yaml.YAMLError):
        _out.warning(Tag.COPIER, "update", f"Could not read {path}. Continuing without archived-repo exclusions.")
        return frozenset()
    if not isinstance(data, dict):
        return frozenset()
    sections = ("archived_repos", "retired_stores") if include_retired_stores else ("archived_repos",)
    return frozenset(
        row["repo"]
        for section in sections
        if isinstance(rows := data.get(section), list)
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("repo"), str)
    )


def _mirror_skip_note(paths: tuple[str, ...]) -> str:
    if not paths:
        return ""
    return f" (skipped canonical-readme-sync mirrors from this repository: {', '.join(paths)})"


def _load_gated_main_projects() -> set[str]:
    """Read the existing direct-push gate from the fleet project registry."""
    path = get_fleet_registry_path()
    if path is None:
        return set()
    with path.open("rb") as file:
        projects = tomllib.load(file).get("projects", [])
    if not isinstance(projects, list):
        raise ValueError("expected a list of fleet projects")
    return {
        project["name"].casefold()
        for project in projects
        if isinstance(project, dict)
        and isinstance(project.get("name"), str)
        and isinstance(project.get("gated_branches"), list)
        and "main" in project["gated_branches"]
    }


def _has_merge_queue(checkout: Path) -> bool:
    """Whether the checkout's own Mergify config defines a merge queue.

    A direct push to main skips such a queue's merge conditions and, with
    ``reset_on_external_merge: always``, restarts every queued candidate.
    """
    try:
        config = yaml.safe_load((checkout / ".mergify.yml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    return isinstance(config, dict) and bool(config.get("merge_queue") or config.get("queue_rules"))


def _question_defaults(config: dict[str, object]) -> dict[str, object]:
    """Literal defaults of the template's questions, so an answer the project never stored still renders."""
    defaults: dict[str, object] = {}
    for name, spec in config.items():
        if name.startswith("_") or not isinstance(spec, dict) or "default" not in spec:
            continue
        default = spec["default"]
        if isinstance(default, str) and ("{{" in default or "{%" in default):
            continue
        defaults[name] = default
    return defaults


def _excluded_on_update(config: dict[str, object], answers: dict[str, object] | None = None) -> set[str]:
    """Return the paths Copier excludes on an update, rendered with the project's answers.

    An exclusion such as ``{% if 'python' not in tech_stack %}pytest_memory_guard.py{% endif %}`` drops
    the file for a TypeScript project, so a template change to it can never land there. An entry that
    cannot be rendered (an answer is unknown, or it needs a filter only Copier ships) or is a glob is left
    out, so parity stays strict for it. Rendering follows Copier: a sandboxed environment with the
    template's ``_envops``, and each line of a rendered entry is its own pattern.
    """
    exclusions = config.get("_exclude", [])
    if not isinstance(exclusions, list):
        return set()
    template_envops = config.get("_envops", {})
    envops = {"keep_trailing_newline": True, **(template_envops if isinstance(template_envops, dict) else {})}
    try:
        environment = SandboxedEnvironment(**{**envops, "undefined": jinja2.StrictUndefined})
    except (TypeError, ValueError):
        return set()
    context = {**_question_defaults(config), **(answers or {}), "_copier_operation": "update"}
    result = set()
    for exclusion in exclusions:
        if not isinstance(exclusion, str):
            continue
        try:
            rendered = environment.from_string(exclusion).render(**context)
        except jinja2.TemplateError:
            continue
        for line in re.split(r"\r\n|\r|\n", rendered):
            path = line.strip()
            if path and not any(char in path for char in "*?[!"):
                result.add(path.removesuffix(".jinja"))
    return result


# Jinja whitespace control: ``{%-``, ``-%}``, ``{{-``, ``-}}`` and their ``+`` forms.
_JINJA_WHITESPACE_CONTROL = re.compile(r"(\{[{%#])[-+]|[-+]([}%#]\})")


def _comparable_template_text(text: str) -> str:
    """Template text with whitespace and Jinja whitespace control normalised away."""
    plain = _JINJA_WHITESPACE_CONTROL.sub(lambda match: (match.group(1) or "") + (match.group(2) or ""), text)
    return " ".join(plain.split())


def _render_template_text(
    source: str, config: dict[str, object] | None, answers: dict[str, object] | None
) -> str | None:
    """Render self-contained Jinja with known answers, or keep the source expectations."""
    if config is None or config.get("_jinja_extensions") or config.get("_templates_suffix", ".jinja") != ".jinja":
        return None
    envops = config.get("_envops", {})
    if not isinstance(envops, dict) or {"loader", "extensions"} & envops.keys():
        return None
    context = _question_defaults(config)
    context.update({name: value for name, value in (answers or {}).items() if not name.startswith("_")})
    try:
        environment = SandboxedEnvironment(
            **{"keep_trailing_newline": True, **envops, "undefined": jinja2.StrictUndefined}
        )
        return environment.from_string(source).render(context)
    except Exception:
        # Jinja can propagate Python errors from filters and expressions as well as TemplateError.
        return None


def _template_diff(
    source: str, previous_commit: str, answers: dict[str, object] | None = None
) -> TemplateChanges | None:
    """Return the template changes Copier should apply from previous_commit to HEAD."""
    source_path = Path(source)
    with tempfile.TemporaryDirectory(prefix="ai-copier-template-") as temporary_dir:
        if source_path.is_dir():
            template_dir = source_path
        else:
            template_dir = Path(temporary_dir) / "template"
            clone = subprocess.run(
                ["git", "clone", "--quiet", source, str(template_dir)],
                capture_output=True,
                text=True,
                env=_git_env(),
                check=False,
            )
            if clone.returncode != 0:
                return None
        result = subprocess.run(
            ["git", "-C", str(template_dir), "diff", "--no-ext-diff", "--unified=0", previous_commit, "HEAD", "--"],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            env=_git_env(),
            check=False,
        )
        if result.returncode != 0:
            return None
        current_config = _read_template_config(template_dir)
        config = current_config or {}
        subdirectory = _template_subdirectory(config)
        paths, source_hunks = _parse_diff_hunks(result.stdout)
        previous_config = _read_template_config(template_dir, previous_commit)
        same_subdirectory = _template_subdirectory(previous_config or {}) == subdirectory
        ignored_source_paths = set()
        rendered_source_paths = set()
        new_file_contents = {}
        hunks = set()
        for path in paths:
            rendered_path = _rendered_template_path(path, subdirectory)
            if rendered_path is None:
                continue
            try:
                previous = _git_read(["-C", str(template_dir), "show", f"{previous_commit}:{path}"])
                current = _git_read(["-C", str(template_dir), "show", f"HEAD:{path}"])
            except UnicodeDecodeError:
                continue
            if current is not None:
                if path.endswith(".jinja"):
                    rendered = _render_template_text(current, current_config, answers)
                    if rendered is not None:
                        new_file_contents[rendered_path] = rendered.encode("utf-8")
                else:
                    content = subprocess.run(
                        ["git", "-C", str(template_dir), "show", f"HEAD:{path}"],
                        capture_output=True,
                        env=_git_env(),
                        check=False,
                    )
                    if content.returncode == 0 and isinstance(content.stdout, bytes):
                        new_file_contents[rendered_path] = content.stdout
            if previous is None or current is None:
                continue
            if same_subdirectory and path.endswith(".jinja"):
                old_render = _render_template_text(previous, previous_config, answers)
                new_render = _render_template_text(current, current_config, answers)
                if old_render is not None and new_render is not None:
                    previous, current = old_render, new_render
                    rendered_source_paths.add(path)
            if _comparable_template_text(previous) == _comparable_template_text(current):
                ignored_source_paths.add(path)
            elif path in rendered_source_paths:
                old_lines, new_lines = previous.splitlines(), current.splitlines()
                hunks.update(
                    (path, tuple(old_lines[i:j]), tuple(new_lines[k:l]))
                    for tag, i, j, k, l in SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()
                    if tag != "equal"
                )
        paths -= ignored_source_paths
        hunks.update(
            hunk
            for hunk in source_hunks
            if hunk[0] not in ignored_source_paths and hunk[0] not in rendered_source_paths
        )
        head_files = subprocess.run(
            ["git", "-C", str(template_dir), "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        previous_files = subprocess.run(
            ["git", "-C", str(template_dir), "ls-tree", "-r", "--name-only", previous_commit],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
    if head_files.returncode != 0 or previous_files.returncode != 0:
        return None
    rendered_paths = {
        rendered_path for path in paths if (rendered_path := _rendered_template_path(path, subdirectory)) is not None
    }
    rendered_hunks = {
        (rendered_path, removed, added)
        for path, removed, added in hunks
        if (rendered_path := _rendered_template_path(path, subdirectory)) is not None
    }
    current_paths = set(head_files.stdout.splitlines())
    deleted_paths = {
        rendered_path
        for path in paths
        if path not in current_paths and (rendered_path := _rendered_template_path(path, subdirectory)) is not None
    }
    skip_if_exists_raw = config.get("_skip_if_exists", [])
    skip_if_exists = {
        path.removesuffix(".jinja")
        for path in (skip_if_exists_raw if isinstance(skip_if_exists_raw, list) else [])
        if isinstance(path, str) and "{{" not in path and "{%" not in path
    }
    previous_paths = {
        rendered_path
        for path in previous_files.stdout.splitlines()
        if (rendered_path := _rendered_template_path(path, subdirectory)) is not None
    }
    return TemplateChanges(
        rendered_paths,
        rendered_hunks,
        skip_if_exists,
        deleted_paths,
        _excluded_on_update(config, answers),
        previous_paths,
        {name for name in config if not name.startswith("_")} if config else None,
        {
            rendered_path
            for path in paths & rendered_source_paths
            if (rendered_path := _rendered_template_path(path, subdirectory)) is not None
        },
        new_file_contents,
    )


def _matches_skip_pattern(path: str, patterns: set[str]) -> bool:
    """Whether a template path is covered by a ``_skip_if_exists`` entry, the way Copier reads it.

    Entries are gitignore-style: one without a slash matches a name at any depth (``README.md``
    covers ``docs/audits/README.md``), one with a slash matches the whole path.
    """
    parts = PurePosixPath(path).parts
    for pattern in patterns:
        anchored = pattern.strip("/")
        if "/" in anchored:
            if fnmatch.fnmatchcase(path, anchored):
                return True
        elif any(fnmatch.fnmatchcase(part, anchored) for part in parts):
            return True
    return False


def _verify_update_parity(
    project_dir: Path,
    porcelain: str,
    template_paths: set[str],
    template_hunks: set[tuple[str, tuple[str, ...], tuple[str, ...]]],
    skip_if_exists: set[str] | None = None,
    deleted_template_paths: set[str] | None = None,
    excluded_on_update: set[str] | None = None,
    previous_template_paths: set[str] | None = None,
    *,
    verified_render_paths: set[str] | None = None,
    new_file_contents: dict[str, bytes] | None = None,
) -> str | None:
    """Return a parity error when Copier omitted a template file or static hunk."""
    changed_paths = {
        Path(path).relative_to(project_dir).as_posix()
        for path in _changed_paths(porcelain, project_dir)
        if Path(path).is_relative_to(project_dir)
    }
    skip_if_exists = skip_if_exists or set()
    deleted_template_paths = deleted_template_paths or set()
    excluded_on_update = excluded_on_update or set()
    verified_render_paths = verified_render_paths or set()
    ignored_paths = {
        path
        for path in {*skip_if_exists, *template_paths}
        if _matches_skip_pattern(path, skip_if_exists)
        and any((project_dir / candidate).exists() for candidate in _path_candidates(path))
    }
    ignored_paths.update(
        path
        for path in deleted_template_paths
        if not any((project_dir / candidate).exists() for candidate in _path_candidates(path))
    )
    ignored_paths.update(excluded_on_update)
    for path, expected in (new_file_contents or {}).items():
        for candidate in _path_candidates(path):
            try:
                if (project_dir / candidate).read_bytes() == expected:
                    ignored_paths.add(path)
                    break
            except OSError:
                pass
            committed = subprocess.run(
                ["git", "-C", str(project_dir), "show", f"HEAD:{candidate}"],
                capture_output=True,
                env=_git_env(),
                check=False,
            )
            if committed.returncode == 0 and committed.stdout == expected:
                ignored_paths.add(path)
                break
    # A file the old template shipped and the project no longer has was removed on purpose, and
    # Copier keeps a removed file removed, so a later template change to it is not a missing file.
    ignored_paths.update(
        path
        for path in previous_template_paths or set()
        if not any((project_dir / candidate).exists() for candidate in _path_candidates(path))
    )
    expected_paths = {
        path for path in template_paths if path not in {"copier.yml", "copier.yaml"} and not path.startswith(".copier-")
    }
    expected_paths -= ignored_paths

    def carries_template_change(path: str) -> bool:
        """Whether the project's own copy of a modified file already holds every line each static hunk sets."""
        if not _path_candidates(path) & (previous_template_paths or set()):
            return False
        hunks = [hunk for hunk in template_hunks if _path_candidates(hunk[0]) & _path_candidates(path)]
        if not hunks or any(
            path not in verified_render_paths and marker in line
            for _, removed, added in hunks
            for line in (*removed, *added)
            for marker in ("{{", "{%")
        ):
            return False
        for candidate in _path_candidates(path):
            try:
                lines = Counter(
                    (project_dir / candidate).read_text(encoding="utf-8", errors="surrogateescape").splitlines()
                )
            except OSError:
                continue
            if all(
                Counter(added) <= lines and not any(line in lines for line in removed if line not in added)
                for _, removed, added in hunks
            ):
                return True
        return False

    missing_paths = sorted(
        path
        for path in expected_paths
        if not (_path_candidates(path) & changed_paths) and not carries_template_change(path)
    )
    if missing_paths:
        return f"template parity failed: missing changed file(s): {', '.join(missing_paths)}"

    untracked_paths = {line[3:].strip().strip('"') for line in porcelain.splitlines() if line.startswith("?? ")}
    expected_static_hunks = {
        hunk
        for hunk in template_hunks
        if hunk[0] not in ignored_paths
        and (
            hunk[0] in verified_render_paths
            or all(marker not in line for line in (*hunk[1], *hunk[2]) for marker in ("{{", "{%"))
        )
    }
    # Compare tracked changes to HEAD even if Copier staged part of the update.
    base = ["HEAD"] if any(_path_candidates(path) - untracked_paths for path, _, _ in expected_static_hunks) else []
    actual = subprocess.run(
        ["git", "-C", str(project_dir), "diff", "--no-ext-diff", "--unified=0", *base, "--"],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    if actual.returncode != 0:
        return "template parity failed: could not inspect applied changes"
    _, actual_hunks = _parse_diff_hunks(actual.stdout)
    removed_by_path: dict[str, Counter[str]] = defaultdict(Counter)
    for path, removed, _ in actual_hunks:
        removed_by_path[path].update(removed)

    @functools.cache
    def working_lines(path: str) -> Counter[str]:
        return Counter((project_dir / path).read_text(encoding="utf-8", errors="surrogateescape").splitlines())

    @functools.cache
    def head_lines(path: str) -> set[str] | None:
        result = subprocess.run(
            ["git", "-C", str(project_dir), "show", f"HEAD:{path}"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        return set(result.stdout.splitlines()) if result.returncode == 0 else None

    for path, removed, added in expected_static_hunks:
        for candidate in _path_candidates(path):
            if not (project_dir / candidate).is_file():
                continue
            contents = working_lines(candidate)
            if candidate in untracked_paths:
                if all(line in contents for line in added):
                    break
                continue
            if Counter(added) <= contents:
                still_present = Counter(line for line in removed if line not in added and line in contents)
                if still_present <= removed_by_path[candidate]:
                    break
            elif path not in verified_render_paths and removed and contents.keys().isdisjoint(added):
                before = head_lines(candidate)
                if before is not None and before.isdisjoint(removed):
                    break
        else:
            return "template parity failed: one or more static template hunks were not applied"
    return None


def _hide_answers_change(project_dir: Path, answers_file: Path, hide: bool = True) -> bool:
    """Set or clear skip-worktree on the answers file; return whether the flag change took."""
    flag = "--skip-worktree" if hide else "--no-skip-worktree"
    result = subprocess.run(
        ["git", "-C", str(project_dir), "update-index", flag, "--", str(answers_file)],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    return result.returncode == 0


def _run_copier_update(
    project_dir: Path,
    copier_bin: str,
    resolved_source: str | None = None,
    *,
    mirror_excludes: tuple[str, ...] = (),
) -> tuple[str | None, dict[str, object] | None, TemplateChanges | None]:
    """Run Copier with stored answers and return any safety failure."""
    answers_file = project_dir / ".copier-answers.yml"
    answers_before = _load_answers(answers_file)
    if answers_before is None:
        return "could not read .copier-answers.yml", None, None
    original_answers = answers_before.copy()
    original_text = answers_file.read_text()
    source = resolved_source or _resolve_copier_source(project_dir, answers_before)
    previous_commit = answers_before.get("_commit")
    if source is None or not isinstance(previous_commit, str) or not previous_commit:
        return "could not resolve Copier source and previous template commit", None, None
    template_changes = _template_diff(source, previous_commit, answers_before)
    if template_changes is None:
        return "could not inspect template diff for parity verification", None, None
    if mirror_excludes:
        template_changes = replace(
            template_changes, excluded_on_update=template_changes.excluded_on_update.union(mirror_excludes)
        )

    exclude_args = []
    for path in mirror_excludes:
        # Copier uses gitignore patterns. Anchor them to the destination root and match literal paths.
        pattern = re.sub(r"([\\*?\[\] ])", r"\\\1", path)
        exclude_args.extend(("--exclude", f"/{pattern}"))

    original_source = original_answers["_src_path"]
    update_answers = original_answers.copy()
    update_answers["_src_path"] = source
    source_rewritten = update_answers != original_answers
    if source_rewritten:
        answers_file.write_text(yaml.safe_dump(update_answers, sort_keys=False, allow_unicode=True))
    else:
        answers_file.write_text(original_text)
    failure: str | None = None
    # Copier refuses to update a dirty destination, and the source rewrite above is a change in
    # the checkout, so hide it from ``git status`` for the length of the run.
    hidden = source_rewritten and _hide_answers_change(project_dir, answers_file)
    try:
        with copier_mirror_lock(cwd=project_dir):
            result = subprocess.run(
                [
                    copier_bin,
                    "update",
                    "--defaults",
                    "--data-file",
                    str(answers_file),
                    "--trust",
                    "--vcs-ref",
                    "HEAD",
                    *exclude_args,
                ],
                cwd=project_dir,
                capture_output=True,
                text=True,
                check=False,
            )
        if result.returncode != 0:
            failure = result.stderr.strip() or "copier update failed"
        else:
            answers_after = _load_answers(answers_file)
            if answers_after is None:
                failure = _ANSWERS_NOT_PRESERVED
            elif lost := _unpreserved_answers(original_answers, answers_after, template_changes.declared_questions):
                failure = _unpreserved_answers_error(lost, answers_after)
    except CopierMirrorLockError as exc:
        failure = str(exc)
    finally:
        if hidden:
            _hide_answers_change(project_dir, answers_file, hide=False)
        if not _restore_answer_source(answers_file, original_source, original_answers, original_text):
            failure = "could not restore stored Copier source"
    if failure is not None:
        return failure, None, None
    return None, original_answers, template_changes


# ---------------------------------------------------------------------------
# Isolated worktree flow
# ---------------------------------------------------------------------------

# Temp worktree lives under the repo's own (globally-gitignored) .worktrees/ dir so
# it can never collide with a session worktree (`session-N`) or leak into git status.
_WT_NAME = "copier-update"
_WT_BRANCH = "copier-update-tmp"
_COMMIT_MSG = "chore: copier update from project-template"
# A repository that enforces delegation provenance requires this terminal block.
_COMMIT_TRAILER = "Delegated-to: none"


def _repo_root(path: Path) -> Path | None:
    """Return the git top-level dir for path, or None if path is not in a git repo."""
    r = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return Path(r.stdout.strip())


def _cleanup_worktree(root: Path, wt_dir: Path, branch: str) -> None:
    """Remove the temp worktree and its branch (best-effort, idempotent).

    Targets only this worktree: a repo-wide ``git worktree prune`` here would drop
    every other registration whose directory is missing, with its index and HEAD.
    """
    # Repair backstop before AND after the worktree teardown — root
    # is the repo's normal main working tree and must never end up bare / with
    # a stale core.worktree, regardless of what a leaked GIT_* env would do.
    repair_bare_worktree_config(root)
    subprocess.run(
        ["git", "-C", str(root), "worktree", "remove", "--force", str(wt_dir)],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    subprocess.run(["git", "-C", str(root), "branch", "-D", branch], capture_output=True, env=_git_env(), check=False)
    repair_bare_worktree_config(root)


_GIT_READ_TIMEOUT = 30
_IN_PROGRESS_MARKERS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "BISECT_LOG")


def _git_read(args: list[str]) -> str | None:
    """Run a read-only git command; None when it errors or times out."""
    try:
        r = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
            timeout=_GIT_READ_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _worktree_removed(root: Path, wt_dir: Path, branch: str) -> bool:
    remaining = _git_read(["-C", str(root), "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}"])
    listing = _git_read(["-C", str(root), "worktree", "list", "--porcelain"])
    return (
        not os.path.lexists(wt_dir)
        and remaining is not None
        and not remaining.strip()
        and listing is not None
        and not any(
            Path(line[len("worktree ") :]).resolve() == wt_dir.resolve()
            for line in listing.splitlines()
            if line.startswith("worktree ")
        )
    )


def _leftover_hold_reason(root: Path, wt_dir: Path, branch: str) -> str | None:
    """Why a prior run's temp worktree/branch must be kept, or None when it is disposable.

    A conflict or pushfail deliberately leaves the worktree for a human, so the
    pre-clean removes only what it can prove holds nothing: no worktree and no
    branch, or a clean checkout and branch at the base commit. Any state it cannot
    read is kept.
    """
    listing = _git_read(["-C", str(root), "worktree", "list", "--porcelain"])
    if listing is None:
        return "could not read the worktree list"
    target = wt_dir.resolve()
    registered = any(
        Path(line[len("worktree ") :].strip()).resolve() == target
        for line in listing.splitlines()
        if line.startswith("worktree ")
    )
    exists = os.path.lexists(wt_dir)
    branch_tip = _git_read(["-C", str(root), "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}"])
    if branch_tip is None:
        return f"could not read branch {branch}"
    has_branch = bool(branch_tip.strip())

    if not registered and not exists and not has_branch:
        return None
    if exists and not registered:
        return "directory exists but is not a registered worktree, so its state cannot be read"
    if registered and not exists:
        return "registered but its directory is missing, so its state cannot be read"

    base_name = (
        "origin/main" if _git_read(["-C", str(root), "rev-parse", "--verify", "--quiet", "origin/main"]) else "HEAD"
    )
    base = _git_read(["-C", str(root), "rev-parse", "--verify", base_name])
    if base is None:
        return f"could not read base {base_name}"
    base = base.strip()

    def commits_ahead(rev_args: list[str], tip: str) -> int | None:
        out = _git_read([*rev_args, "rev-list", "--count", f"{base}..{tip}"])
        return int(out.strip()) if out is not None and out.strip().isdigit() else None

    if registered:
        git_dir = _git_read(["-C", str(wt_dir), "rev-parse", "--absolute-git-dir"])
        if git_dir is None:
            return "could not read its git directory"
        in_progress = [m for m in _IN_PROGRESS_MARKERS if os.path.lexists(Path(git_dir.strip()) / m)]
        if in_progress:
            return f"operation in progress ({', '.join(in_progress)})"
        status = _git_read(["-C", str(wt_dir), "status", "--porcelain"])
        if status is None:
            return "could not read its status"
        if status.strip():
            return "uncommitted or staged changes"
        ahead = commits_ahead(["-C", str(wt_dir)], "HEAD")
        if ahead is None:
            return "could not count its commits"
        if ahead:
            return f"{ahead} commit(s) not on {base_name}"

    if has_branch:
        ahead = commits_ahead(["-C", str(root)], f"refs/heads/{branch}")
        if ahead is None:
            return f"could not count commits on {branch}"
        if ahead:
            return f"branch {branch} has {ahead} commit(s) not on {base_name}"
    return None


def _snapshot_staged_files(worktree_dir: Path) -> dict[str, bytes | None] | None:
    """Copy final bytes for every path staged for an isolated update commit."""
    staged = subprocess.run(
        ["git", "-C", str(worktree_dir), "diff", "--cached", "--name-only", "-z"],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if staged.returncode != 0:
        return None

    changed_files: dict[str, bytes | None] = {}
    for raw_path in staged.stdout.split(b"\0"):
        if not raw_path:
            continue
        relative_path = raw_path.decode(errors="surrogateescape")
        path = worktree_dir / relative_path
        if path.is_file():
            changed_files[relative_path] = path.read_bytes()
        elif path.is_symlink():
            changed_files[relative_path] = str(path.readlink()).encode()
        else:
            changed_files[relative_path] = None
    return changed_files


def _hooks_rewrote_files(wt_dir: Path) -> bool:
    """Whether tracked files differ from the index, which is what a failed formatter hook leaves."""
    return (
        subprocess.run(
            ["git", "-C", str(wt_dir), "diff", "--quiet"], capture_output=True, env=_git_env(), check=False
        ).returncode
        == 1
    )


def _render_template_version(
    copier_bin: str, source: str, ref: str, answers: dict[str, object], destination: Path
) -> bool:
    """Render ``source`` at ``ref`` with the project's recorded answers; False when Copier fails."""
    data = {key: value for key, value in answers.items() if not key.startswith("_")}
    with tempfile.TemporaryDirectory(prefix="ai-copier-answers-") as scratch:
        data_file = Path(scratch) / "answers.yml"
        data_file.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        with copier_mirror_lock():
            result = subprocess.run(
                [
                    copier_bin,
                    "copy",
                    "--defaults",
                    "--trust",
                    "--skip-tasks",
                    "--vcs-ref",
                    ref,
                    "--data-file",
                    str(data_file),
                    source,
                    str(destination),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
    return result.returncode == 0


def _resolve_unchanged_conflicts(
    wt_dir: Path,
    root: Path,
    conflicts: list[Path],
    copier_bin: str,
    source: str,
    answers: dict[str, object],
) -> list[Path]:
    """Take the new template version of a conflicted file the project never edited; return the rest.

    Copier renders the old copy of the template with the *new* template's ``_exclude`` rules, so a
    file that rule excludes behind a question the old template never declared is missing from the old
    copy. Copier then reads the update as "file added" and conflicts with the identical file already
    in the project. A file whose committed bytes equal the previous template version, rendered with the
    project's recorded answers, was never edited, so the new version loses nothing. Anything that
    differs by a single byte stays a conflict. The backup anchor is taken before any file is written.
    """
    previous_commit = answers.get("_commit")
    if not conflicts or not isinstance(previous_commit, str) or not previous_commit:
        return conflicts
    with tempfile.TemporaryDirectory(prefix="ai-copier-render-") as scratch:
        old_dir, new_dir = Path(scratch) / "old", Path(scratch) / "new"
        if not (
            _render_template_version(copier_bin, source, previous_commit, answers, old_dir)
            and _render_template_version(copier_bin, source, "HEAD", answers, new_dir)
        ):
            return conflicts
        unchanged: list[tuple[Path, Path, Path]] = []
        for conflict in conflicts:
            relative = conflict.relative_to(wt_dir)
            previous, current = old_dir / relative, new_dir / relative
            if not (previous.is_file() and current.is_file()):
                continue
            # Compare as Git stores the content, so a platform's line-ending conversion of the
            # rendered copy (Copier writes CRLF on Windows, Git stores LF) is not a difference.
            committed = _git_read(["-C", str(wt_dir), "rev-parse", f"HEAD:{relative.as_posix()}"])
            rendered = _git_read(
                ["-C", str(wt_dir), "hash-object", f"--path={relative.as_posix()}", "--", str(previous)]
            )
            if committed is not None and committed.strip() and committed.strip() == (rendered or "").strip():
                unchanged.append((conflict, relative, current))
        if not unchanged:
            return conflicts
        try:
            ref, _ = _anchor_failed_update(wt_dir, root.name, source)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            # Nothing is written unless the conflicted state is saved first.
            return conflicts
        _out.emit(Tag.COPIER, "update", f"    backup anchor: {ref}")
        resolved: set[Path] = set()
        for conflict, relative, current in unchanged:
            shutil.copyfile(current, conflict)
            shutil.copymode(current, conflict)
            # Clear the unmerged stages back to HEAD so the new version reads as an ordinary
            # unstaged change, the same as a file Copier updated without a conflict.
            cleared = subprocess.run(
                ["git", "-C", str(wt_dir), "reset", "-q", "HEAD", "--", relative.as_posix()],
                capture_output=True,
                env=_git_env(),
                check=False,
            )
            if cleared.returncode != 0:
                continue
            resolved.add(conflict)
            _out.emit(
                Tag.COPIER,
                "update",
                f"    auto-resolved (unchanged since the previous template): {relative.as_posix()}",
            )
    return [conflict for conflict in conflicts if conflict not in resolved]


# Lockfile -> frozen install. A fresh worktree has no node_modules, so a consumer's npm-backed
# commit hooks cannot find their dev tools until the lockfile's dependencies are installed.
_JS_INSTALLERS = (
    ("package-lock.json", "npm", ("ci",)),
    ("pnpm-lock.yaml", "pnpm", ("install", "--frozen-lockfile")),
    ("yarn.lock", "yarn", ("install", "--frozen-lockfile")),
)


def _read_package_manifest(package_dir: Path) -> dict[str, object]:
    try:
        manifest = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _js_e2e_packages(wt_dir: Path) -> Iterator[Path]:
    root = wt_dir.resolve()
    manifest = _read_package_manifest(root)
    scripts = manifest.get("scripts")
    if isinstance(scripts, dict) and "e2e:install" in scripts:
        yield root

    workspaces = manifest.get("workspaces")
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    if not isinstance(workspaces, list):
        return
    for workspace in workspaces:
        if not isinstance(workspace, str):
            continue
        pattern = Path(workspace)
        if pattern.anchor:
            continue
        try:
            if workspace.endswith("/*"):
                parent = (root / pattern.parent).resolve()
                candidates = sorted(parent.glob("*")) if parent.is_relative_to(root) else []
            else:
                candidates = [root / pattern]
        except (OSError, RuntimeError, ValueError):
            continue
        for candidate in candidates:
            try:
                package_dir = candidate.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if package_dir == root or not package_dir.is_relative_to(root):
                continue
            scripts = _read_package_manifest(package_dir).get("scripts")
            if isinstance(scripts, dict) and "e2e:install" in scripts:
                yield package_dir


def _run_js_e2e_installs(installs: dict[Path, tuple[str, str]]) -> str | None:
    for package_dir, (tool, tool_bin) in installs.items():
        result = subprocess.run(
            [tool_bin, "run", "e2e:install"], cwd=package_dir, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            output = (result.stderr.strip() or result.stdout.strip())[-2000:]
            return (
                f"dependency install in {package_dir}: `{tool} run e2e:install` "
                f"failed with exit status {result.returncode}: {output}"
            )
    return None


def _install_js_dependencies(wt_dir: Path, e2e_installs: dict[Path, tuple[str, str]] | None = None) -> str | None:
    """Install the consumer's JS dependencies in wt_dir; return an error message or None."""
    if not (wt_dir / "package.json").is_file():
        return None
    for lockfile, tool, args in _JS_INSTALLERS:
        if not (wt_dir / lockfile).is_file():
            continue
        display = " ".join((tool, *args))
        # shutil.which resolves npm.cmd/pnpm.cmd/yarn.cmd on Windows.
        tool_bin = shutil.which(tool)
        if tool_bin is None:
            return f"dependency install: {tool} not found in PATH (needed for {lockfile}); `{display}` not run"
        result = subprocess.run([tool_bin, *args], cwd=wt_dir, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            output = (result.stderr.strip() or result.stdout.strip())[-2000:]
            return f"dependency install `{display}` failed with exit status {result.returncode}: {output}"
        ignored = subprocess.run(
            ["git", "-C", str(wt_dir), "check-ignore", "-q", "node_modules"],
            env=_git_env(),
            capture_output=True,
            check=False,
        )
        if ignored.returncode != 0:
            return "dependency install: node_modules is not git-ignored, so the commit would stage it"
        if e2e_installs is None:
            return _run_js_e2e_installs(dict.fromkeys(_js_e2e_packages(wt_dir), (tool, tool_bin)))
        for package_dir in _js_e2e_packages(wt_dir):
            e2e_installs.setdefault(package_dir, (tool, tool_bin))
        return None
    return None


def _sync_python_dependencies(wt_dir: Path, environment_root: Path | None = None) -> str | None:
    """Sync the consumer's locked uv environment in wt_dir; return an error message or None.

    A fresh worktree has no .venv, so a hook run through `uv run --no-sync` gets an empty environment.
    `--frozen` uses uv.lock; all extras and the dev group provide hook dependencies.
    """
    if not ((wt_dir / "pyproject.toml").is_file() and (wt_dir / "uv.lock").is_file()):
        return None
    display = "uv sync --frozen --all-extras --dev"
    # shutil.which resolves uv.exe on Windows.
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return f"dependency install: uv not found in PATH (needed for uv.lock); `{display}` not run"
    env = (
        None if environment_root is None else {**os.environ, "UV_PROJECT_ENVIRONMENT": str(environment_root / ".venv")}
    )
    result = subprocess.run(
        [uv_bin, "sync", "--frozen", "--all-extras", "--dev"],
        cwd=wt_dir,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if result.returncode != 0:
        output = (result.stderr.strip() or result.stdout.strip())[-2000:]
        return f"dependency install `{display}` failed with exit status {result.returncode}: {output}"
    staged = subprocess.run(
        ["git", "-C", str(environment_root or wt_dir), "status", "--porcelain", "--untracked-files=all", "--", ".venv"],
        env=_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if staged.returncode != 0 or staged.stdout.strip():
        return "dependency install: .venv is not git-ignored, so the commit would stage it"
    return None


def _prepare_dependencies(wt_dir: Path) -> str | None:
    """Prepare locked environments and submodules before attempting a commit."""
    if (wt_dir / ".gitmodules").is_file():
        result = subprocess.run(
            ["git", "-C", str(wt_dir), "submodule", "update", "--init", "--recursive"],
            env=_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            output = (result.stderr.strip() or result.stdout.strip())[-2000:]
            return f"dependency install: submodule initialization failed with exit status {result.returncode}: {output}"

    children = sorted(p for p in wt_dir.iterdir() if not p.name.startswith(".") and p.is_dir() and not p.is_symlink())
    python_dirs = [p for p in children if (p / "pyproject.toml").is_file() and (p / "uv.lock").is_file()]
    root_python = (wt_dir / "pyproject.toml").is_file() and (wt_dir / "uv.lock").is_file()
    # Finish frozen installs before scripts put browser binaries into node_modules.
    e2e_installs: dict[Path, tuple[str, str]] = {}
    error = _sync_python_dependencies(wt_dir) or _install_js_dependencies(wt_dir, e2e_installs)
    if error:
        return error
    for child in children:
        python_error = None
        if not root_python:
            environment_root = wt_dir if len(python_dirs) == 1 and child in python_dirs else None
            python_error = _sync_python_dependencies(child, environment_root)
        error = python_error or _install_js_dependencies(child, e2e_installs)
        if error:
            return f"{child.name}: {error}"
    return _run_js_e2e_installs(e2e_installs)


def fast_forward_main_tree(root: Path) -> bool:
    """Fast-forward the shared main working tree to its upstream, never rewriting its commits."""
    fetched = subprocess.run(
        ["git", "-C", str(root), "fetch", "origin"], capture_output=True, env=_git_env(), check=False
    )
    if fetched.returncode != 0:
        return False
    merged = subprocess.run(
        ["git", "-C", str(root), "merge", "--ff-only", "@{upstream}"], capture_output=True, env=_git_env(), check=False
    )
    return merged.returncode == 0


def _do_update_in_worktree(
    wt_dir: Path,
    root: Path,
    copier_bin: str,
    push: bool,
    resolved_source: str | None = None,
    inspect: bool = False,
    *,
    mirror_excludes: tuple[str, ...] = (),
    pr_only: bool = False,
) -> tuple[str, str | list[str] | DeliveredUpdate | PendingUpdatePR]:
    """Run copier + commit/push inside an already-created worktree.

    Returns (status, detail) where status is one of:
      ok        — updated, committed, (pushed) — detail unused unless inspect=True,
                  when it is a DeliveredUpdate
      nochange  — copier produced no changes — detail unused
      conflict  — merge conflicts — detail = list[str] of relative paths
      parityfail — a template file or hunk did not land — detail = str (message)
      prpending: update has an open pull request, detail = PendingUpdatePR
      commitfail — commit hook rejected the update — detail = str (diagnostics)
      pushfail  — committed but push or PR failed — detail = str (diagnostics)
      failed    — copier or prerequisite step failed — detail = str (message)
    """
    update_error, original_answers, template_changes = _run_copier_update(
        wt_dir, copier_bin, resolved_source, mirror_excludes=mirror_excludes
    )
    if update_error is not None:
        if _is_semantic_update_failure(update_error):
            return "parityfail", update_error
        # A copier invocation failure is retried as transient; the isolated target is discarded.
        return "failed", update_error

    # --untracked-files=all: a wholly new directory otherwise collapses to one `?? dir/` entry and the
    # parity check reports every file Copier added inside it as missing.
    status = subprocess.run(
        ["git", "-C", str(wt_dir), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    if not status.stdout.strip():
        return "nochange", ""

    # Only files copier actually touched can hold a real conflict marker — scoping the
    # scan to them avoids false positives from files that merely reference `<<<<<<<`.
    conflicts = _conflict_files(wt_dir, _changed_paths(status.stdout, wt_dir))
    if conflicts and original_answers is not None:
        source = resolved_source or _resolve_copier_source(wt_dir, original_answers)
        if source is not None:
            try:
                conflicts = _resolve_unchanged_conflicts(
                    wt_dir, root, [Path(c) for c in conflicts], copier_bin, source, original_answers
                )
            except CopierMirrorLockError as exc:
                _out.emit(Tag.COPIER, "update", f"    {exc}", err=True)
    if conflicts:
        rels = [str(Path(c).relative_to(wt_dir)) for c in conflicts]
        return "conflict", rels

    assert template_changes is not None
    parity_error = _verify_update_parity(
        wt_dir,
        status.stdout,
        template_changes.paths,
        template_changes.hunks,
        template_changes.skip_if_exists,
        template_changes.deleted_paths,
        template_changes.excluded_on_update,
        template_changes.previous_paths,
        verified_render_paths=template_changes.verified_render_paths,
        new_file_contents=template_changes.new_file_contents,
    )
    if parity_error is not None:
        return "parityfail", parity_error

    # Installed after Copier so the dependencies match the updated manifests and lockfiles.
    install_error = _prepare_dependencies(wt_dir)
    if install_error is not None:
        return "failed", install_error

    # A pre-commit hook that rewrites files (a formatter) aborts the commit but leaves the fixes in the
    # tree. That is not a failed update: stage the fixes and commit once more, still through the hooks.
    for attempt in range(2):
        subprocess.run(["git", "-C", str(wt_dir), "add", "-A"], capture_output=True, env=_git_env(), check=False)
        changed_files = _snapshot_staged_files(wt_dir) if inspect else None
        if inspect and changed_files is None:
            return "failed", "could not capture delivered content"
        commit = subprocess.run(
            ["git", "-C", str(wt_dir), "commit", "-m", _COMMIT_MSG, "-m", _COMMIT_TRAILER],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        if commit.returncode == 0 or attempt == 1 or not _hooks_rewrote_files(wt_dir):
            break
    if commit.returncode != 0:
        # Preserve hook-rejected updates under a backup anchor instead of discarding them.
        commit_report = "\n".join(part for part in (commit.stdout.strip(), commit.stderr.strip()) if part)
        return "commitfail", (commit_report or "commit failed")

    if inspect:
        commit_hash = subprocess.run(
            ["git", "-C", str(wt_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        if commit_hash.returncode != 0 or not commit_hash.stdout.strip():
            return "failed", "could not determine temporary commit hash"
        assert changed_files is not None  # guaranteed by check at line 650
        delivered_update = DeliveredUpdate(wt_dir, commit_hash.stdout.strip(), changed_files)

    if not push:
        return "ok", delivered_update if inspect else ""

    try:
        sync_locked_environment(wt_dir)
    except EnvironmentSyncError as exc:
        return "failed", str(exc)

    head_subject = _git_read(["-C", str(wt_dir), "log", "-1", "--format=%s", "HEAD"])
    if head_subject is not None and head_subject.strip() == "Backup failed template update":
        return "pushfail", "Refusing to push a backup anchor commit to main; re-commit with a conventional message."

    report = "Direct push to main is gated by the fleet project registry."
    if not pr_only and _has_merge_queue(wt_dir):
        pr_only = True
        report = "Direct push to main would bypass the repository's Mergify merge queue."
    if not pr_only:
        pushed = subprocess.run(
            ["git", "-C", str(wt_dir), "push", "origin", "HEAD:main"],
            capture_output=True,
            text=True,
            env=push_env(),
            check=False,
        )
        if pushed.returncode == 0:
            fast_forward_main_tree(root)
            repair_bare_worktree_config(root)
            return "ok", delivered_update if inspect else ""
        # Hooks may report on stdout while Git's closing failure line is on stderr.
        report = "\n".join(part for part in (pushed.stdout.strip(), pushed.stderr.strip()) if part)
        if "worktree push refused" not in report:
            return "pushfail", (report or "push failed")

    if resolved_source is None:
        return "pushfail", f"{report}\nCould not resolve the template version for the PR."
    try:
        return "prpending", _open_update_pr(wt_dir, root.name, resolved_source)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return "pushfail", f"{report}\n{exc}"


def _report_unfiled_recovery_issue(filed: str | UnfiledRecoveryIssue) -> None:
    if isinstance(filed, UnfiledRecoveryIssue):
        _out.emit(Tag.COPIER, "update", "    no Beads store in this repository, so the recovery issue was not filed.")
        _out.emit(Tag.COPIER, "update", "    File it in the store that tracks this repository's work (STORE_REPO):")
        _out.emit(Tag.COPIER, "update", f"    {filed.command}")


def _update_one_isolated(
    project_dir: Path,
    copier_bin: str,
    push: bool = True,
    inspect: bool = False,
    resolved_source: str | None = None,
    *,
    mirror_excludes: tuple[str, ...] = (),
    pr_only: bool = False,
) -> tuple[str, str | list[str] | DeliveredUpdate | RecoveredPushFailure | RecoveredCommitFailure | PendingUpdatePR]:
    """Update one repo in an isolated temp worktree. Returns (status, detail).

    On ok/nochange/failed/prpending the temp worktree is removed, and a removal that
    leaves the worktree or its branch behind returns ``recoveryfail``. Conflicts, semantic
    failures, commit hook rejections, and rejected pushes are anchored and removed.
    Recovery failures keep the checkout and return ``recoveryfail``. A
    leftover from a prior run that is not provably disposable returns ``kept`` with
    its path and reason, and nothing is removed. When inspect=True, an ok result
    contains copied content before that cleanup.
    A confirmed read-only remote returns ``archived`` after a clean checkout is removed.
    """
    root = _repo_root(project_dir)
    if root is None:
        # This is a deterministic prerequisite failure: the project is not a Git repository.
        return "failed", "not a git repository"

    project_answers = _load_answers(project_dir / ".copier-answers.yml")
    if project_answers is None:
        return "failed", "could not read .copier-answers.yml"
    resolved_source = resolved_source or _resolve_copier_source(project_dir, project_answers)
    if resolved_source is None:
        return "failed", "could not resolve Copier source before creating worktree"

    wt_dir = root / ".worktrees" / _WT_NAME
    branch = _WT_BRANCH

    # Base the worktree on fresh origin/main so we propagate onto the shipped tip,
    # not whatever the local main tree happens to be at. Fall back to HEAD offline.
    # Fetched before the leftover check so a commit a human has since pushed by hand
    # counts as on the base.
    subprocess.run(
        ["git", "-C", str(root), "fetch", "origin", "main"], capture_output=True, env=_git_env(), check=False
    )

    # Clear a leftover temp worktree/branch from a prior interrupted run, but keep
    # one a conflicted or rejected run left for a human to resolve.
    hold = _leftover_hold_reason(root, wt_dir, branch)
    if hold is not None:
        return "kept", f"{wt_dir}: {hold}"
    _cleanup_worktree(root, wt_dir, branch)

    probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", "origin/main"],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    base = "origin/main" if probe.returncode == 0 else "HEAD"

    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    repair_bare_worktree_config(root)
    # This temp worktree is flat under `<repo>/.worktrees/`, which the environment's
    # post-checkout backstop undoes for anything but a trusted creator, so the add
    # identifies itself. No canonical leaf: `copier-update` is not a session slot, and the
    # backstop matches a declared leaf only for the `ai-c` creator.
    add = subprocess.run(
        ["git", "-C", str(root), "worktree", "add", str(wt_dir), "-b", branch, base],
        capture_output=True,
        text=True,
        env=_creator_env("ai-copier-update"),
        check=False,
    )
    repair_bare_worktree_config(root)
    if add.returncode != 0:
        _cleanup_worktree(root, wt_dir, branch)
        # The required isolated worktree cannot be created, so retrying without repair will not help.
        return "failed", f"worktree add failed: {add.stderr.strip()}"

    status, detail = _do_update_in_worktree(
        wt_dir,
        root,
        copier_bin,
        push,
        resolved_source,
        inspect=inspect,
        mirror_excludes=mirror_excludes,
        pr_only=pr_only,
    )

    if inspect and status == "ok":
        assert isinstance(detail, DeliveredUpdate)
        detail = DeliveredUpdate(project_dir, detail.commit_hash, detail.changed_files)

    if status in ("conflict", "parityfail", "pushfail", "commitfail"):
        dirty = _git_read(["-C", str(wt_dir), "status", "--porcelain"])
        if dirty is None:
            return "recoveryfail", f"{wt_dir}: backup anchor: could not inspect failed update; nothing removed"
        if (
            status == "pushfail"
            and not dirty.strip()
            and isinstance(detail, str)
            and remote_refuses_writes(detail, include_forbidden=False)
        ):
            _cleanup_worktree(root, wt_dir, branch)
            if not _worktree_removed(root, wt_dir, branch):
                return "recoveryfail", f"{wt_dir}: archived repository worktree or branch cleanup failed"
            return "archived", ""
        # A rejected push may retain only an actual committed update ahead of the
        # original base. Resolve HEAD in root, not in the linked checkout.
        keep_commit = False
        if status == "pushfail":
            base_tip = _git_read(["-C", str(root), "rev-parse", base])
            ahead = (
                _git_read(["-C", str(wt_dir), "rev-list", "--count", f"{base_tip.strip()}..HEAD"]) if base_tip else None
            )
            if ahead is None or not ahead.strip().isdigit():
                return "recoveryfail", f"{wt_dir}: could not verify unpushed commit; nothing removed"
            keep_commit = int(ahead.strip()) > 0
        try:
            ref, template_commit = _anchor_failed_update(wt_dir, root.name, resolved_source)
            _out.emit(Tag.COPIER, "update", f"    backup anchor: {ref}")
            filing_error = None
            if status in ("conflict", "parityfail"):
                conflicts = detail if isinstance(detail, list) else []
                try:
                    filed = _file_recovery_issue(
                        root, ref, conflicts, f"{project_answers.get('_commit')}..{template_commit}"
                    )
                    _report_unfiled_recovery_issue(filed)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    filing_error = str(exc)
            elif status == "pushfail":
                assert isinstance(detail, str)
                location = _push_backup_anchor(root, ref)
                _out.emit(Tag.COPIER, "update", f"    {location}")
                try:
                    filed = _file_recovery_issue(
                        root,
                        ref,
                        [],
                        f"{project_answers.get('_commit')}..{template_commit}",
                        f"{location}\n{detail}",
                    )
                    _report_unfiled_recovery_issue(filed)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    filing_error = str(exc)
            elif status == "commitfail":
                assert isinstance(detail, str)
                try:
                    filed = _file_recovery_issue(
                        root,
                        ref,
                        [],
                        f"{project_answers.get('_commit')}..{template_commit}",
                        detail,
                        failure_label="Commit failure output:",
                    )
                    _report_unfiled_recovery_issue(filed)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    filing_error = str(exc)
            if keep_commit:
                _clean_anchored_pushfail(root, wt_dir, branch, ref)
            else:
                _check_recovery_target(root, wt_dir, branch, ref)
            _cleanup_worktree(root, wt_dir, branch)
            if not _worktree_removed(root, wt_dir, branch):
                raise RuntimeError(f"backup anchor {ref}: worktree or branch cleanup failed")
            if filing_error:
                return "recoveryfail", f"backup anchor {ref}: issue filing failed: {filing_error}"
            if status == "pushfail" and not keep_commit:
                return "recoveryfail", f"backup anchor {ref}: push failed without an unpushed commit; checkout removed"
            if status == "pushfail":
                assert isinstance(detail, str)
                detail = RecoveredPushFailure(ref, detail)
            elif status == "commitfail":
                assert isinstance(detail, str)
                detail = RecoveredCommitFailure(ref, detail)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            return "recoveryfail", f"{wt_dir}: recovery failed: {exc}"

    # Clean updates and transient failures retain their existing cleanup policy.
    if status in ("ok", "nochange", "failed", "prpending"):
        _cleanup_worktree(root, wt_dir, branch)
        if not _worktree_removed(root, wt_dir, branch):
            if status == "prpending":
                assert isinstance(detail, PendingUpdatePR)
                return "recoveryfail", f"{detail.url}: worktree or branch cleanup failed"
            after = f"a failed update: {detail}" if status == "failed" else f"an {status} update"
            return "recoveryfail", f"{wt_dir}: worktree or branch cleanup failed after {after}"

    return status, detail


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_copier_update(
    projects_dir: Path | None = None,
    project_filter: str | None = None,
    dry_run: bool = False,
    isolate: bool = True,
    push: bool = True,
    inspect: bool = False,
) -> int | CopierUpdateInspection:
    """Run copier update across all matching projects.

    isolate=True (default) runs each repo in a throwaway worktree and delivers the update;
    isolate=False runs copier directly in each repo's main tree (legacy, unsafe while
    sessions are active).

    ``inspect=True`` requires ``isolate=True`` and ``push=False``. It returns a
    ``CopierUpdateInspection`` instead of an integer, with committed file content
    copied before the isolated worktree and branch are cleaned up.
    """
    if inspect and (not isolate or push):
        raise ValueError("inspect=True requires isolate=True and push=False")

    if projects_dir is None:
        # The configured root, not a literal ~/projects: a machine whose projects live
        # elsewhere reported "projects directory not found" and updated nothing.
        from .config import _get_projects_dir

        projects_dir = _get_projects_dir()

    if not projects_dir.exists():
        _out.error(Tag.COPIER, "update", f"projects directory not found: {projects_dir}")
        return EX_CONFIG

    copier_bin = shutil.which("copier")
    if copier_bin is None:
        _out.error(Tag.COPIER, "update", "copier not found in PATH. Install with: uv tool install copier")
        return EX_CONFIG

    projects = _find_copier_projects(projects_dir)
    archived = _load_archived_repos(projects_dir)
    skipped = [p.name for p in projects if p.name in archived]
    if skipped:
        projects = [p for p in projects if p.name not in archived]
        _out.emit(Tag.COPIER, "update", f"Skipping archived repo(s) the fleet manifest lists: {', '.join(skipped)}")
    if not projects:
        _out.emit(Tag.COPIER, "update", "No project-template-based projects found.")
        return 0

    if project_filter:
        projects = [p for p in projects if p.name == project_filter]
        if not projects:
            _out.error(Tag.COPIER, "update", f"project '{project_filter}' not found or not copier-managed.")
            return EX_CONFIG

    mirror_excludes = _load_mirror_excludes(projects_dir)
    if dry_run:
        mode = "isolated worktree → main" if isolate else "direct (main tree)"
        _out.emit(Tag.COPIER, "update", f"Would update {len(projects)} project(s) [{mode}]:")
        for p in projects:
            _out.emit(Tag.COPIER, "update", f"  {p.name}{_mirror_skip_note(mirror_excludes.get(p.name, ()))}")
        _out.emit(Tag.COPIER, "update", "\n(dry-run: no changes made)")
        return 0

    if isolate:
        return _run_isolated(projects, copier_bin, push, inspect, mirror_excludes=mirror_excludes)
    return _run_direct(projects, copier_bin, mirror_excludes)


def _run_isolated(
    projects: list[Path],
    copier_bin: str,
    push: bool,
    inspect: bool = False,
    *,
    mirror_excludes: dict[str, tuple[str, ...]] | None = None,
) -> int | CopierUpdateInspection:
    """Isolated-worktree flow. Returns exit code."""
    gated_projects = set()
    skipped = 0
    if push:
        try:
            gated_projects = _load_gated_main_projects()
        except (OSError, ValueError):
            _out.error(Tag.COPIER, "update", "Could not read the fleet project registry for main push gates.")
            return EX_CONFIG
        active_projects = []
        for project in projects:
            if _github_repo_is_archived(project):
                _out.emit(Tag.COPIER, "update", f"  {project.name}... skipped: archived")
                skipped += 1
            else:
                active_projects.append(project)
        projects = active_projects
    with _prepared_copier_sources(projects) as prepared_sources:
        return _run_isolated_prepared(
            projects, copier_bin, push, inspect, prepared_sources, mirror_excludes or {}, gated_projects, skipped
        )


def _run_isolated_prepared(
    projects: list[Path],
    copier_bin: str,
    push: bool,
    inspect: bool,
    prepared_sources: dict[Path, PreparedCopierSource],
    mirror_excludes: dict[str, tuple[str, ...]],
    gated_projects: set[str],
    skipped: int,
) -> int | CopierUpdateInspection:
    """Run isolated updates while their run-scoped template snapshots exist."""
    _out.emit(Tag.COPIER, "update", f"Updating {len(projects)} project(s) [isolated worktree → main]:\n")
    failed = 0
    changed = 0
    pending = 0
    has_partial_mutation = False
    has_config_failure = False
    has_transient_failure = False
    delivered_updates: list[DeliveredUpdate] = []
    for project_dir in projects:
        excludes = mirror_excludes.get(project_dir.name, ())
        _out.emit(Tag.COPIER, "update", f"  {project_dir.name}...{_mirror_skip_note(excludes)} ", nl=False)
        prepared = prepared_sources.get(project_dir)
        note = _template_commit_note(prepared)
        if prepared is not None and prepared.failure is not None:
            status, detail = "failed", prepared.failure
        else:
            status, detail = _update_one_isolated(
                project_dir,
                copier_bin,
                push=push,
                inspect=inspect,
                resolved_source=prepared.source if prepared is not None else None,
                mirror_excludes=excludes,
                pr_only=project_dir.name.casefold() in gated_projects,
            )
        if status == "ok":
            result = "✓ updated + pushed" if push else "✓ updated (committed, not pushed)"
            _out.cont(Tag.COPIER, "update", result + note)
            changed += 1
            if inspect:
                assert isinstance(detail, DeliveredUpdate)
                delivered_updates.append(detail)
        elif status == "prpending":
            assert isinstance(detail, PendingUpdatePR)
            _out.cont(Tag.COPIER, "update", f"✓ updated, PR pending #{detail.number} {detail.url}" + note)
            pending += 1
        elif status == "nochange":
            _out.cont(Tag.COPIER, "update", "· no changes" + note)
        elif status == "archived":
            _out.cont(Tag.COPIER, "update", "skipped: archived")
            skipped += 1
        elif status == "conflict":
            assert isinstance(detail, list)  # conflict status returns list[str] of paths
            _out.cont(
                Tag.COPIER,
                "update",
                f"✗ CONFLICTS ({len(detail)} file(s)) — saved in backup anchor; see recovery issue{note}:",
            )
            for rel in detail:
                _out.emit(Tag.COPIER, "update", f"    conflict: {rel}")
            failed += 1
            has_partial_mutation = True
        elif status == "parityfail":
            _out.cont(
                Tag.COPIER,
                "update",
                "✗ TEMPLATE PARITY FAILED — saved in backup anchor; see recovery issue" + note,
            )
            _out.emit(Tag.COPIER, "update", f"    {detail}")
            failed += 1
            has_partial_mutation = True
        elif status == "commitfail":
            assert isinstance(detail, RecoveredCommitFailure)
            _out.cont(
                Tag.COPIER,
                "update",
                f"✗ COMMIT FAILED — saved in backup anchor {detail.anchor_ref}; see recovery issue" + note,
            )
            for line in detail.commit_error.splitlines():
                _out.emit(Tag.COPIER, "update", f"    {line}")
            failed += 1
            has_partial_mutation = True
        elif status == "pushfail":
            assert isinstance(detail, RecoveredPushFailure)
            _out.cont(
                Tag.COPIER,
                "update",
                f"✗ PUSH FAILED — saved in backup anchor {detail.anchor_ref}; see recovery issue" + note,
            )
            for line in detail.push_error.splitlines():
                _out.emit(Tag.COPIER, "update", f"    {line}")
            failed += 1
            has_partial_mutation = True
        elif status == "kept":
            _out.cont(
                Tag.COPIER,
                "update",
                "✗ LEFTOVER KEPT — a prior run's temp worktree holds state; resolve or remove it, then re-run:" + note,
            )
            _out.emit(Tag.COPIER, "update", f"    {detail}")
            failed += 1
            has_partial_mutation = True
        elif status == "recoveryfail":
            _out.cont(
                Tag.COPIER, "update", "✗ RECOVERY FAILED — inspect the reported anchor or retained worktree" + note
            )
            _out.emit(Tag.COPIER, "update", f"    {detail}")
            failed += 1
            has_partial_mutation = True
        else:  # failed
            _out.cont(Tag.COPIER, "update", "✗ FAILED" + note)
            _out.emit(Tag.COPIER, "update", f"    {detail}")
            failed += 1
            if detail == "not a git repository" or (
                isinstance(detail, str) and detail.startswith("worktree add failed:")
            ):
                has_config_failure = True
            else:
                has_transient_failure = True

    skip_note = f", {skipped} skipped" if skipped else ""
    if failed:
        _out.emit(
            Tag.COPIER,
            "update",
            f"{failed} project(s) had errors or conflicts{skip_note} — resolve before continuing.",
        )
    elif pending:
        _out.emit(Tag.COPIER, "update", f"All updates succeeded ({changed} updated, {pending} PR pending{skip_note}).")
    else:
        _out.emit(Tag.COPIER, "update", f"All projects up to date ({changed} updated{skip_note}).")
    if has_partial_mutation:
        exit_code = EX_PARTIAL_MUTATION
    elif has_config_failure:
        exit_code = EX_CONFIG
    elif has_transient_failure:
        exit_code = EX_TEMPFAIL
    else:
        exit_code = 0
    if inspect:
        return CopierUpdateInspection(exit_code, tuple(delivered_updates))
    return exit_code


def _run_direct(projects: list[Path], copier_bin: str, mirror_excludes: dict[str, tuple[str, ...]]) -> int:
    """Legacy direct-to-main-tree flow (--no-isolate). Returns exit code."""
    with _prepared_copier_sources(projects) as prepared_sources:
        return _run_direct_prepared(projects, copier_bin, prepared_sources, mirror_excludes)


def _run_direct_prepared(
    projects: list[Path],
    copier_bin: str,
    prepared_sources: dict[Path, PreparedCopierSource],
    mirror_excludes: dict[str, tuple[str, ...]],
) -> int:
    """Run direct updates while their run-scoped template snapshots exist."""
    _out.emit(Tag.COPIER, "update", f"Updating {len(projects)} project(s) [direct — main tree]:\n")
    failed = 0
    has_partial_mutation = False
    has_transient_failure = False
    for project_dir in projects:
        excludes = mirror_excludes.get(project_dir.name, ())
        _out.emit(Tag.COPIER, "update", f"  {project_dir.name}...{_mirror_skip_note(excludes)} ", nl=False)
        prepared = prepared_sources.get(project_dir)
        note = _template_commit_note(prepared)
        if prepared is not None and prepared.failure is not None:
            update_error, template_changes = prepared.failure, None
        else:
            update_error, _, template_changes = _run_copier_update(
                project_dir, copier_bin, prepared.source if prepared is not None else None, mirror_excludes=excludes
            )
        if update_error is not None:
            semantic_failure = _is_semantic_update_failure(update_error)
            if semantic_failure:
                _out.cont(Tag.COPIER, "update", "✗ TEMPLATE PARITY FAILED" + note)
                has_partial_mutation = True
            else:
                _out.cont(Tag.COPIER, "update", "✗ FAILED" + note)
            if update_error:
                for line in update_error.splitlines():
                    _out.emit(Tag.COPIER, "update", f"    {line}", err=True)
            failed += 1
            if not semantic_failure:
                has_transient_failure = True
            continue

        porcelain = subprocess.run(
            ["git", "-C", str(project_dir), "status", "--porcelain", "--untracked-files=all"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        conflicts = _conflict_files(project_dir, _changed_paths(porcelain.stdout, project_dir))
        if conflicts:
            # In --no-isolate mode, unresolved markers mutate the live main tree, not a temp worktree.
            _out.cont(Tag.COPIER, "update", f"✗ CONFLICTS ({len(conflicts)} file(s))" + note)
            for c in conflicts:
                _out.emit(Tag.COPIER, "update", f"    conflict: {c}")
            failed += 1
            has_partial_mutation = True
        else:
            assert template_changes is not None
            parity_error = _verify_update_parity(
                project_dir,
                porcelain.stdout,
                template_changes.paths,
                template_changes.hunks,
                template_changes.skip_if_exists,
                template_changes.deleted_paths,
                template_changes.excluded_on_update,
                template_changes.previous_paths,
                verified_render_paths=template_changes.verified_render_paths,
                new_file_contents=template_changes.new_file_contents,
            )
            if parity_error is not None:
                _out.cont(Tag.COPIER, "update", "✗ TEMPLATE PARITY FAILED" + note)
                _out.emit(Tag.COPIER, "update", f"    {parity_error}")
                failed += 1
                has_partial_mutation = True
            else:
                _out.cont(Tag.COPIER, "update", "✓" + note)

    if failed:
        _out.emit(Tag.COPIER, "update", f"{failed} project(s) had errors or conflicts — resolve before continuing.")
    else:
        _out.emit(Tag.COPIER, "update", "All projects updated successfully.")
    if has_partial_mutation:
        return EX_PARTIAL_MUTATION
    if has_transient_failure:
        return EX_TEMPFAIL
    return 0
