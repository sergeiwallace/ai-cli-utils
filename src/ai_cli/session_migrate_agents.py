"""Carry a migrated session's agent worktrees and branches in every repo.

A session ``<old>`` that delegates work leaves, in any repository it touched, agent
worktrees under ``<repo>/.worktrees/<old>-agents/<leaf>`` and branches named
``wt/<old>/<leaf>``, checked out there or parked. Both keep naming the old session
after ``ai migrate-session`` renames its slot, so this module moves them too:

* every registered worktree under ``<old>-agents/`` moves to ``<new>-agents/<leaf>``
  with ``git worktree move`` (by hand plus ``git worktree repair`` for one holding
  submodules, :mod:`ai_cli.worktree_move`), and the emptied container is removed;
* every local ``wt/<old>/<leaf>`` branch becomes ``wt/<new>/<leaf>`` through
  :func:`ai_cli.branch_rename.rename_branch_anchored`, so its tip is anchored first;
* every ``branch.*.<prefix>-session-home`` marker naming the old slot or a moved
  worktree is rewritten to the new path, under the branch's new name;
* a moved worktree's ``.venv``, when it links into a shared store, has its
  ``.<prefix>-checkout`` record rewritten to the new path when it names the old one;
* every symlink inside a moved worktree that names an old-name path (the slot, or an agents
  container) is repointed at the new one (:mod:`ai_cli.session_migrate_links`); one that
  resolves through a link outside the session's worktrees naming such a path is reported;
* a worktree on a ``wt/<old>/`` (or already renamed ``wt/<new>/``) branch under a
  host-prefixed container ``<host>--<old>-agents/`` moves to ``<host>--<new>-agents/``;
* every Claude Code project directory whose slug embeds an old-name agents container,
  in either form, moves to the new slug with its transcripts' cwd repointed, its
  worktree reaped or not. One whose transcript records a cwd outside such a container
  is someone else's and stays; one whose new slug is taken is reported, never merged.

``<prefix>`` is ``[worktree] marker_prefix``, the namespace the environment's worktree
tooling writes its markers and its ``<prefix>-provenance.json`` record under. Unset,
there are no such markers or records to carry, and none are read.

Repositories are the git checkouts directly under ``[project] projects_dir`` plus the
slot's own repo. A worktree a live Claude Code process has its cwd in is left where it
is with its branch, so that process keeps a consistent view; that is not a refusal,
because the process is not the session being renamed. A destination that already
exists is reported and left alone. A git refusal on one entry is a warning and the
rest still move.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import config as _config
from . import session_migrate_links as _links
from .atomic_file import replace_file
from .branch_rename import anchor_ref, rename_branch_anchored
from .git_repair import _git_env
from .venv_relocate import needs_relocation, relocate_venv, repoint_checkout_record, stale_checkout_record
from .worktree_move import move_worktree


def session_home_pattern() -> str | None:
    """The ``git config --get-regexp`` pattern of session-home markers; None when unconfigured."""
    prefix = _config.get_worktree_marker_prefix()
    return rf"^branch\..+\.{re.escape(prefix)}-session-home$" if prefix else None


def _agent_worktree_key(branch: str) -> str | None:
    prefix = _config.get_worktree_marker_prefix()
    return f"branch.{branch}.{prefix}-agent-worktree" if prefix else None


def _provenance_file() -> str | None:
    prefix = _config.get_worktree_marker_prefix()
    return f"{prefix}-provenance.json" if prefix else None


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        check=False,
    )


def _local_branches(repo: Path) -> dict[str, str] | None:
    """Every local branch of ``repo`` and its tip, from one ``for-each-ref``; ``None`` if git cannot list them.

    Planning asks, for each agent worktree, whether its renamed branch already exists and where its
    branch points. One call per repo answers both for every worktree; two calls per worktree took
    most of an hour on a host with dozens of agent worktrees and a slow git.
    """
    listed = _git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/")
    if listed.returncode != 0:
        return None
    tips: dict[str, str] = {}
    for line in listed.stdout.splitlines():
        tip, _, ref = line.partition(" ")
        if ref.startswith("refs/heads/"):
            tips[ref[len("refs/heads/") :]] = tip
    return tips


def _agent_worktree_stamps(repo: Path) -> dict[str, str] | None:
    """Every ``branch.<name>.<prefix>-agent-worktree`` value in ``repo`` from one call.

    Keys come back as ``git config`` canonicalises them: the section and variable names
    lowercased, the branch name as written. ``None`` means the read failed, so the caller asks
    for each key on its own; an empty mapping means there are none.
    """
    prefix = _config.get_worktree_marker_prefix()
    if not prefix:
        return {}
    name = re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", f"{prefix}-agent-worktree".lower())
    read = _git(repo, "config", "-z", "--get-regexp", rf"^branch\..*\.{name}$")
    if read.returncode == 1:
        return {}
    if read.returncode != 0:
        return None
    stamps: dict[str, str] = {}
    for record in read.stdout.split("\0"):
        key, _, value = record.partition("\n")
        if key:
            stamps[key] = value
    return stamps


def _canonical_key(key: str) -> str:
    """``key`` as ``git config --get-regexp`` prints it: section and variable lowercased."""
    section, _, rest = key.partition(".")
    subsection, dot, variable = rest.rpartition(".")
    return f"{section.lower()}.{subsection}{dot}{variable.lower()}" if dot else f"{section.lower()}.{rest.lower()}"


def _git_dir(worktree: Path) -> Path | None:
    """The worktree's own git directory, read from its ``.git`` without running git."""
    dotgit = worktree / ".git"
    if dotgit.is_dir():
        return dotgit
    try:
        text = dotgit.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    path = Path(text[len("gitdir:") :].strip())
    path = path if path.is_absolute() else worktree / path
    return path if path.is_dir() else None


def _provenance_path(worktree: Path, provenance_file: str) -> Path | None:
    """Where ``git rev-parse --git-path <provenance_file>`` points, without a git call when it can.

    The provenance file is not one of git's shared paths, so it lives in the worktree's own git
    directory, which its ``.git`` names. Only when that cannot be read does this ask git.
    """
    git_dir = _git_dir(worktree)
    if git_dir is not None:
        return git_dir / provenance_file
    located = _git(worktree, "rev-parse", "--git-path", provenance_file)
    if located.returncode != 0 or not located.stdout.strip():
        return None
    path = Path(located.stdout.strip())
    return path if path.is_absolute() else worktree / path


def renamed_key(key: str, renames: dict[str, str]) -> str:
    """``key`` after ``git branch -m`` of each pair in ``renames``, which moves the branch's config section."""
    for old, new in renames.items():
        prefix = f"branch.{old}."
        if key.startswith(prefix):
            return f"branch.{new}.{key[len(prefix) :]}"
    return key


@dataclass
class AgentEntry:
    """One agent worktree, or one parked branch, of the old session in one repo."""

    repo: Path
    worktree: Path | None
    dest: Path | None
    branch: str | None
    new_branch: str | None
    held_by: int | None = None
    conflict: bool = False
    path_collision: bool = False
    registered_destination: bool = False
    keep_action: str = ""
    tip: str = ""
    ownership: WorktreeOwnership | None = None
    venv_old: Path | None = None
    #: The venv's back-pointer record, when it still names the worktree's path before the move.
    venv_record: Path | None = None
    venv_record_old: Path | None = None
    #: Links inside the worktree that name an old-name path, as they will be after the move.
    links: list[_links.StaleLink] = field(default_factory=list)

    @property
    def moves(self) -> bool:
        return self.held_by is None and not self.conflict


@dataclass
class AgentMarker:
    repo: Path
    key: str
    value: str


@dataclass
class WorktreeOwnership:
    """Ownership metadata that follows one moved worktree."""

    repo: Path
    worktree: Path
    dest: Path
    old_owner: str
    new_owner: str
    branch: str | None
    new_branch: str | None
    provenance_state: str
    stamp_value: str | None


@dataclass
class AgentProjectDir:
    """One Claude Code project directory whose slug embeds an old-name agents container."""

    source: Path
    dest: Path
    old_root: Path
    new_root: Path

    @property
    def conflict(self) -> bool:
        return os.path.lexists(self.dest)


@dataclass
class AgentPlan:
    entries: list[AgentEntry] = field(default_factory=list)
    markers: list[AgentMarker] = field(default_factory=list)
    containers: list[Path] = field(default_factory=list)
    #: ``<host>--<old>-agents`` containers a planned worktree moves out of, removed once empty.
    host_containers: list[Path] = field(default_factory=list)
    project_dirs: list[AgentProjectDir] = field(default_factory=list)
    #: Each renamed root, ``(old, new)``: the slot and every agents container.
    link_pairs: list[tuple[Path, Path]] = field(default_factory=list)

    def unmoved_trees(self) -> list[Path]:
        """Where each worktree this plan leaves in place (held, or its destination taken) is."""
        return [tree for e in self.entries if not e.moves and (tree := e.worktree or e.dest) is not None]

    def moved_trees(self) -> list[Path]:
        """Where each worktree this plan moves, or found already moved, is after the move."""
        return [e.dest for e in self.entries if e.moves and e.dest is not None]

    def renames(self, repo: Path) -> dict[str, str]:
        """The branch renames planned in ``repo``."""
        return {
            e.branch: e.new_branch for e in self.entries if e.repo == repo and e.moves and e.branch and e.new_branch
        }


def _worktrees(repo: Path) -> list[tuple[Path, str | None]]:
    """``(path, checked-out branch or None)`` for each worktree ``git worktree list`` reports."""
    res = _git(repo, "worktree", "list", "--porcelain")
    found: list[tuple[Path, str | None]] = []
    for line in (res.stdout or "").splitlines() if res.returncode == 0 else []:
        if line.startswith("worktree "):
            found.append((Path(line[len("worktree ") :]).resolve(), None))
        elif line.startswith("branch refs/heads/") and found:
            found[-1] = (found[-1][0], line[len("branch refs/heads/") :])
    return found


def _holder(path: Path, live_cwds: list[tuple[int, Path]]) -> int | None:
    for pid, cwd in live_cwds:
        if cwd == path or path in cwd.parents:
            return pid
    return None


def _provenance(worktree: Path) -> tuple[dict | None, str]:
    """Return a provenance object and ``present``, ``missing``, ``unreadable`` or ``unconfigured``."""
    provenance_file = _provenance_file()
    if provenance_file is None:
        return None, "unconfigured"
    path = _provenance_path(worktree, provenance_file)
    if path is None:
        return None, "unreadable"
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None, "missing"
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None, "unreadable"
    if not isinstance(value, dict) or not isinstance(value.get("owner_session"), str):
        return None, "unreadable"
    return value, "present"


def plan_worktree_ownership(
    repo: Path,
    worktree: Path,
    dest: Path,
    old_owner: str,
    new_owner: str,
    branch: str | None,
    new_branch: str | None,
    stamps: dict[str, str] | None = None,
) -> WorktreeOwnership:
    """Inspect the existing ownership records for one planned worktree move.

    ``stamps`` is :func:`_agent_worktree_stamps` for ``repo``, read once for every worktree a
    plan inspects there; without it the one key is asked for.
    """
    provenance, state = _provenance(worktree)
    if provenance is not None and provenance["owner_session"] != old_owner:
        state = "different-owner"
    stamp_value = None
    key = _agent_worktree_key(branch) if branch else None
    if key and stamps is not None:
        stamp_value = stamps.get(_canonical_key(key))
    elif key:
        stamp = _git(repo, "config", "--get", key)
        if stamp.returncode == 0:
            stamp_value = stamp.stdout.rstrip("\n")
    return WorktreeOwnership(
        repo,
        worktree,
        dest,
        old_owner,
        new_owner,
        branch,
        new_branch,
        state,
        stamp_value,
    )


def describe_worktree_ownership(plan: WorktreeOwnership) -> list[tuple[str, str, str, str]]:
    """Describe provenance and branch-stamp changes without writing either."""
    lines: list[tuple[str, str, str, str]] = []
    if plan.provenance_state == "present":
        lines.append(
            (
                "provenance owner",
                f"{plan.worktree} [{plan.old_owner}]",
                f"{plan.dest} [{plan.new_owner}]",
                "rewrite",
            )
        )
    elif plan.provenance_state in {"missing", "unreadable", "unconfigured"}:
        lines.append(("provenance record", str(plan.worktree), "", f"skipped: {plan.provenance_state}"))
    else:
        lines.append(("provenance record", str(plan.worktree), "", "left alone: owner does not match"))
    if plan.stamp_value is not None and plan.branch:
        target_branch = plan.new_branch or plan.branch
        lines.append(
            (
                "agent-worktree marker",
                f"{_agent_worktree_key(plan.branch)} = {plan.stamp_value}",
                f"{_agent_worktree_key(target_branch)} = {plan.dest}",
                "rewrite",
            )
        )
    return lines


def _replace_provenance_owner(worktree: Path, old_owner: str, new_owner: str) -> str | None:
    """Atomically replace only ``owner_session``; return a skip/failure reason."""
    record, state = _provenance(worktree)
    if record is None:
        return f"record is {state}"
    if record["owner_session"] != old_owner:
        return "owner no longer matches the old session"
    record["owner_session"] = new_owner
    provenance_file = _provenance_file()
    if provenance_file is None:
        return "no [worktree] marker_prefix is configured"
    path = _provenance_path(worktree, provenance_file)
    if path is None:
        return "record path is unreadable"
    payload = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(temporary, path)
        if path.read_bytes() != payload:
            return "record read-back did not match"
    except OSError as exc:
        return str(exc)
    finally:
        temporary.unlink(missing_ok=True)
    return None


def apply_worktree_ownership(plan: WorktreeOwnership, branch: str | None) -> list[str]:
    """Apply a planned ownership rebind after its worktree move succeeds."""
    warnings: list[str] = []
    if plan.provenance_state == "present":
        reason = _replace_provenance_owner(plan.dest, plan.old_owner, plan.new_owner)
        if reason:
            warnings.append(f"provenance owner for {plan.dest} was NOT rebound: {reason}")
    key = _agent_worktree_key(branch) if branch else None
    if plan.stamp_value is not None and plan.stamp_value != str(plan.dest) and key:
        written = _git(plan.repo, "config", key, str(plan.dest))
        if written.returncode != 0:
            warnings.append(f"agent-worktree marker {key} FAILED to rewrite: {(written.stderr or '').strip()}")
    return warnings


def _repos(projects_dir: Path, slot_repo: Path) -> list[Path]:
    """The slot's repo, then every directory under ``projects_dir`` that has a ``.worktrees/``."""
    found = [slot_repo]
    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir()):
            resolved = child.resolve()
            if resolved != slot_repo and (resolved / ".worktrees").is_dir():
                found.append(resolved)
    return found


def _host_containers(slots: Path, old: str, new: str) -> list[tuple[Path, Path]]:
    """``(<host>--<old>-agents, <new>-agents)`` for each host prefix either side has on disk."""
    pattern = re.compile(rf"(?P<host>.+)--(?:{re.escape(old)}|{re.escape(new)})-agents")
    hosts = sorted(
        {match["host"] for child in slots.iterdir() if child.is_dir() and (match := pattern.fullmatch(child.name))}
        if slots.is_dir()
        else set()
    )
    return [(slots / f"{host}--{old}-agents", slots / f"{new}-agents") for host in hosts]


#: Claude Code caps a project slug at this length and ends a longer one in a hash of the whole
#: path, so a capped slug cannot be renamed by swapping its container's part.
PROJECT_SLUG_CAP = 200


def _slug(path: Path | str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "-", str(path))


def _recorded_cwd(project: Path) -> Path | None:
    """The first top-level ``cwd`` any transcript in ``project`` records; None when none does."""
    for transcript in sorted(project.glob("*.jsonl")):
        with contextlib.suppress(OSError, UnicodeDecodeError), transcript.open(encoding="utf-8") as stream:
            for raw in stream:
                with contextlib.suppress(ValueError):
                    record = json.loads(raw)
                    if isinstance(record, dict) and isinstance(record.get("cwd"), str):
                        return Path(record["cwd"])
    return None


def _plan_project_dirs(slots: Path, old: str, new: str, claude_home: Path, keep: list[Path]) -> list[AgentProjectDir]:
    """Each Claude Code project directory whose slug embeds an old-name agents container in ``slots``.

    Its worktree may be gone: the directory is found by its name, and a transcript's recorded
    cwd, when one has one, must lie in the container the name points at. ``keep`` are the
    worktrees that stay where they are, whose directories stay with them.
    """
    projects = claude_home / "projects"
    if not projects.is_dir():
        return []
    root = _slug(slots) + "-"
    names = {f"{old}-agents": f"{new}-agents"}
    names |= {o.name: n.name for o, n in _host_containers(slots, old, new)}
    kept = {_slug(path) for path in keep}
    found: list[AgentProjectDir] = []
    for project in sorted(projects.iterdir()):
        name = project.name
        if not project.is_dir() or not name.startswith(root) or len(name) > PROJECT_SLUG_CAP:
            continue
        cwd = _recorded_cwd(project)
        if cwd is not None:
            parts = cwd.parts[len(slots.parts) :] if cwd.parts[: len(slots.parts)] == slots.parts else ()
            container = parts[0] if parts else ""
            if container != f"{old}-agents" and not container.endswith(f"--{old}-agents"):
                continue
            names.setdefault(container, f"{new}-agents")
            candidates = [container]
        else:
            candidates = list(names)
        for container in candidates:
            prefix = root + _slug(container)
            if name != prefix and not name.startswith(prefix + "-"):
                continue
            if any(name == k or name.startswith(k + "-") for k in kept):
                break
            dest = projects / (root + _slug(names[container]) + name[len(prefix) :])
            if len(dest.name) <= PROJECT_SLUG_CAP:
                found.append(AgentProjectDir(project, dest, slots / container, slots / names[container]))
            break
    return found


def plan_agents(
    old: str,
    new: str,
    *,
    projects_dir: Path,
    slot_repo: Path,
    old_wt: Path,
    new_wt: Path,
    live_cwds: list[tuple[int, Path]],
    claude_home: Path | None = None,
) -> AgentPlan:
    """Plan every agent worktree, branch, marker and agent project directory move; writes nothing."""
    plan = AgentPlan()
    home = claude_home if claude_home is not None else Path.home() / ".claude"
    prefix, new_prefix = f"wt/{old}/", f"wt/{new}/"
    plan.link_pairs = _links.pairs_for(_repos(projects_dir, slot_repo), slot_repo, old, new)
    for repo in _repos(projects_dir, slot_repo):
        listed = _git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{prefix}")
        if listed.returncode != 0:
            continue  # not a git repository
        branches = [b for b in listed.stdout.splitlines() if b.startswith(prefix)]
        container = (repo / ".worktrees" / f"{old}-agents").resolve()
        new_container = container.parent / f"{new}-agents"
        worktrees = _worktrees(repo)
        registered = {path for path, _branch in worktrees}
        holding = {branch: path for path, branch in worktrees if branch}
        local_branches = _local_branches(repo)
        stamps = _agent_worktree_stamps(repo)

        def _new_branch(branch: str | None) -> str | None:
            return new_prefix + branch[len(prefix) :] if branch and branch.startswith(prefix) else None

        def _branch_exists(
            branch: str | None, repo: Path = repo, known: dict[str, str] | None = local_branches
        ) -> bool:
            if not branch:
                return False
            if known is not None:
                return branch in known
            return _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0

        repo_entries: list[AgentEntry] = []
        recovered: dict[Path, Path] = {}
        planned: set[Path] = set()
        host_pairs = _host_containers(container.parent, old, new)
        for path, branch in worktrees:
            # A host-prefixed container is matched by name alone, so only a worktree on one of
            # this session's branches is taken from it.
            ours = bool(branch) and branch.startswith((prefix, new_prefix))
            source, target = next(
                ((o, n) for o, n in host_pairs if ours and (o in path.parents or n in path.parents)),
                (container, new_container),
            )
            flat = (
                path.parent == container.parent
                and path.name.startswith(f"{old}-")
                and branch
                and branch.startswith((prefix, new_prefix))
            )
            new_flat = (
                path.parent == container.parent
                and path.name.startswith(f"{new}-")
                and branch
                and branch.startswith((prefix, new_prefix))
            )
            if source in path.parents:
                dest = target / path.relative_to(source)
                if source != container and source not in plan.host_containers:
                    plan.host_containers.append(source)
            elif new_flat:
                dest = path
                recovered[path.with_name(old + path.name[len(new) :])] = path
            elif flat:
                dest = path.with_name(new + path.name[len(old) :])
            elif target in path.parents:
                dest = path
                recovered[source / path.relative_to(target)] = path
            else:
                continue
            entry = AgentEntry(repo, path, dest, branch, _new_branch(branch))
            if entry.new_branch is None:
                entry.branch = None
            entry.held_by = _holder(path, live_cwds)
            entry.path_collision = dest != path and (os.path.lexists(dest) or dest in planned)
            planned.add(dest)
            entry.registered_destination = dest in registered
            entry.conflict = entry.path_collision or _branch_exists(entry.new_branch)
            if entry.moves:
                entry.ownership = plan_worktree_ownership(
                    repo,
                    path,
                    dest,
                    old,
                    new,
                    branch,
                    entry.new_branch or branch,
                    stamps,
                )
                original = next((source for source, target in recovered.items() if target == path), path)
                if needs_relocation(path / ".venv", original):
                    entry.venv_old = original
                entry.venv_record = stale_checkout_record(path / ".venv", original)
                entry.venv_record_old = original if entry.venv_record else None
                entry.links = _links.scan([(path, dest)], plan.link_pairs)
            if dest == path:
                entry.worktree = None
                if (
                    entry.ownership
                    and entry.ownership.provenance_state != "present"
                    and entry.ownership.stamp_value in {None, str(dest)}
                ):
                    entry.ownership = None
                if (
                    entry.branch is None
                    and entry.ownership is None
                    and entry.venv_old is None
                    and entry.venv_record is None
                    and not entry.links
                ):
                    continue
            repo_entries.append(entry)
        attached = {e.branch for e in repo_entries}
        for branch in branches:
            if branch in attached:
                continue
            entry = AgentEntry(repo, None, None, branch, _new_branch(branch))
            elsewhere = holding.get(branch)
            entry.held_by = _holder(elsewhere, live_cwds) if elsewhere else None
            entry.conflict = _branch_exists(entry.new_branch)
            repo_entries.append(entry)
        for entry in repo_entries:
            if entry.branch and local_branches is not None:
                entry.tip = local_branches.get(entry.branch, "")
            elif entry.branch:
                tip = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{entry.branch}")
                entry.tip = tip.stdout.strip()
        plan.entries += repo_entries
        # An emptied container is planned too: its last worktree may have been reaped before
        # the migration, and nothing else removes a directory still named for the old session.
        if any(e.worktree for e in repo_entries) or container.is_dir():
            plan.containers.append(container)
        staying = [e.worktree for e in repo_entries if e.worktree and not e.moves] + [cwd for _pid, cwd in live_cwds]
        plan.project_dirs += _plan_project_dirs(container.parent, old, new, home, staying)

        moved = {e.worktree: e.dest for e in repo_entries if e.worktree and e.moves}
        pattern = session_home_pattern()
        markers = _git(repo, "config", "--get-regexp", pattern) if pattern else None
        for line in (markers.stdout or "").splitlines() if markers else []:
            key, _, value = line.partition(" ")
            if not value:
                continue
            target = Path(value).resolve(strict=False)
            if target in moved:
                plan.markers.append(AgentMarker(repo, key, str(moved[target])))
            elif target in recovered:
                plan.markers.append(AgentMarker(repo, key, str(recovered[target])))
            elif target == old_wt and repo != slot_repo:
                plan.markers.append(AgentMarker(repo, key, str(new_wt)))
    _keep_links_into_unmoved(plan)
    return plan


def _keep_links_into_unmoved(plan: AgentPlan) -> None:
    """Map each worktree this plan leaves in place onto itself, ahead of its container's pair.

    A held or conflicting worktree is not moved, so a link into it must keep its path, not
    follow its container to the new name, where nothing will exist. The pairs are known only
    once every worktree is planned, so the moving worktrees' links are scanned again here.
    """
    kept = [(tree, tree) for tree in plan.unmoved_trees()]
    if not kept:
        return
    plan.link_pairs = kept + plan.link_pairs
    for entry in plan.entries:
        if entry.moves and entry.dest is not None:
            entry.links = _links.scan([(entry.worktree or entry.dest, entry.dest)], plan.link_pairs)


def describe(plan: AgentPlan, renames: dict[Path, dict[str, str]] | None = None) -> list[tuple[str, str, str, str]]:
    """``(kind, source, dest, action)`` for each planned step, in the order they run."""
    lines: list[tuple[str, str, str, str]] = []
    for e in plan.entries:
        if e.keep_action and e.worktree:
            lines.append(("agent worktree", str(e.worktree), str(e.dest), e.keep_action))
            continue
        if e.held_by is not None:
            action, dest = f"left alone: held by pid {e.held_by}", ""
        else:
            action = "conflict" if e.conflict else "move"
        if e.worktree:
            dest = "" if e.held_by is not None else str(e.dest)
            lines.append(("agent worktree", str(e.worktree), dest, action))
        if e.ownership:
            lines += describe_worktree_ownership(e.ownership)
        if e.venv_old is not None:
            lines.append(("virtual environment", str(e.venv_old / ".venv"), str(e.dest), "rewrite"))
        if e.venv_record is not None:
            lines.append(("venv back-pointer", str(e.venv_record), str(e.dest), "rewrite"))
        lines += _links.describe(e.links)
        if e.branch:
            dest = "" if e.held_by is not None else str(e.new_branch)
            lines.append(("agent branch", f"{e.branch} ({e.repo})", dest, action))
            if e.moves:
                lines.append(("branch anchor", f"{anchor_ref(e.branch)} ({e.repo})", e.tip, "write"))
    for m in plan.markers:
        key = renamed_key(m.key, (renames or {}).get(m.repo, plan.renames(m.repo)))
        lines.append(("session-home marker", f"{m.key} ({m.repo})", f"{key} = {m.value}", "rewrite"))
    for p in plan.project_dirs:
        lines.append(("agent project dir", str(p.source), str(p.dest), "conflict" if p.conflict else "move"))
    accepted_containers = {e.worktree.parent for e in plan.entries if e.worktree and e.keep_action}
    for container in plan.containers + plan.host_containers:
        if container not in accepted_containers:
            lines.append(("agent container", str(container), "", "removed once empty"))
    return lines


def _remove_if_empty(container: Path, protected: set[Path] | None = None) -> None:
    """Remove ``container`` and its empty subdirectories; keep anything still holding a file."""
    if not container.is_dir():
        return
    visited: list[Path] = []
    for root, dirs, _files in os.walk(container):
        path = Path(root)
        if protected:
            dirs[:] = [name for name in dirs if path / name not in protected]
        visited.append(path)
    for path in reversed(visited):
        with contextlib.suppress(OSError):  # still holds a worktree that was left alone
            path.rmdir()


def apply_agents(plan: AgentPlan) -> tuple[dict[Path, dict[str, str]], list[str]]:
    """Perform ``plan``. Returns the renames that happened, per repo, and the warnings."""
    done: dict[Path, dict[str, str]] = {}
    warnings: list[str] = []
    moved: set[Path] = set()
    for e in [e for e in plan.entries if e.moves]:
        worktree_moved = False
        current_branch = e.branch
        if e.worktree and e.dest:
            e.dest.parent.mkdir(parents=True, exist_ok=True)
            ok, why = move_worktree(e.repo, e.worktree, e.dest)
            if not ok:
                warnings.append(f"agent worktree {e.worktree} FAILED to move: {why}; its branch keeps its name")
                continue
            moved.add(e.worktree)
            worktree_moved = True
        if e.venv_old is not None and e.dest is not None:
            try:
                relocate_venv(e.dest / ".venv", e.venv_old, e.dest)
            except OSError as exc:
                warnings.append(f"virtual environment {e.dest / '.venv'} FAILED to relocate: {exc}")
        if e.venv_record is not None and e.venv_record_old is not None and e.dest is not None:
            try:
                repoint_checkout_record(e.venv_record, e.venv_record_old, e.dest)
            except (OSError, UnicodeDecodeError) as exc:
                warnings.append(f"venv back-pointer {e.venv_record} FAILED to name {e.dest}: {exc}")
        warnings += _links.apply(e.links)
        if e.branch and e.new_branch:
            renamed = rename_branch_anchored(e.repo, e.branch, e.new_branch)
            if renamed.ok:
                done.setdefault(e.repo, {})[e.branch] = e.new_branch
                current_branch = e.new_branch
            else:
                warnings.append(f"agent branch {e.branch} in {e.repo} FAILED to rename: {renamed.error}")
        if e.ownership and (worktree_moved or e.worktree is None):
            warnings += apply_worktree_ownership(e.ownership, current_branch or e.ownership.new_branch)
    for m in plan.markers:
        key = renamed_key(m.key, done.get(m.repo, {}))
        res = _git(m.repo, "config", key, m.value)
        if res.returncode != 0:
            warnings.append(f"session-home marker {key} in {m.repo} FAILED to rewrite: {(res.stderr or '').strip()}")
    warnings += _apply_project_dirs(plan.project_dirs)
    protected = {e.worktree for e in plan.entries if e.worktree is not None and e.worktree not in moved}
    kept = {e.worktree.parent for e in plan.entries if e.worktree and e.keep_action}
    for container in plan.containers + plan.host_containers:
        if container not in kept:
            _remove_if_empty(container, protected)
    return done, warnings


def _apply_project_dirs(project_dirs: list[AgentProjectDir]) -> list[str]:
    """Rename each planned project directory whose target is still free and repoint its transcripts' cwd."""
    from .session_migrate import _rewrite_transcript_cwd

    warnings: list[str] = []
    for p in project_dirs:
        if p.conflict:
            continue
        try:
            p.source.rename(p.dest)
            for transcript in sorted(p.dest.glob("*.jsonl")):
                _rewrite_transcript_cwd(transcript, str(p.old_root), str(p.new_root))
        except OSError as exc:
            warnings.append(f"agent project dir {p.source} FAILED to move to {p.dest}: {exc}")
    return warnings
