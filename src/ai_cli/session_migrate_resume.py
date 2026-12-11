"""Recovery of a moved session home, using current artifacts rather than completion stamps."""

from __future__ import annotations

import contextlib
import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import session_migrate as m
from . import session_migrate_links as _links
from .branch_rename import recover_branch_anchored
from .session import _registered_worktree_at, registered_worktrees
from .session_adopt import _APPEND_ONLY_SERIES_SUFFIXES, _can_concat_series, _concat_series
from .venv_relocate import needs_relocation, repoint_checkout_record, stale_checkout_record
from .worktree_move import _locked

# Include absent optional parts so dry and real runs expose the same inventory.
PARTS = (
    "worktree",
    "name registry",
    "virtual environment",
    "venv back-pointer",
    "stale link",
    "branch",
    "canonical registry",
    "provenance owner",
    "agent-worktree marker",
    "session-home marker",
    "agent worktree",
    "agent branch",
    "agent project dir",
    "project dir",
    "transcript title",
    "sub-agent record",
    "job name",
    "job record",
    "held output",
    "memory file",
    "memory index",
    "task namespace",
    "resume",
    "session meta",
    "wrapper script",
    "session state",
    "session map",
    "iTerm2 restore record",
    "launch log",
    "chief registration",
    "watcher lock",
    "slot lock",
    "leftover slot",
    "agent container entry",
    "agent container file",
    "agent container",
    "beads issue",
    "beads store",
)


@dataclass
class HomePlan:
    projects: list[Path]
    moves: list[m.PlannedMove] = field(default_factory=list)
    #: ``(part, action)``: each write and the part it is reported under.
    actions: list[tuple[str, Callable[[], object]]] = field(default_factory=list)
    links: list[_links.StaleLink] = field(default_factory=list)


def _stale_transcript(path: Path, old_wt: Path, new_wt: Path, old: str) -> bool:
    # Match the existing line rewriters: malformed records remain verbatim.
    # Stream transcripts so an already-complete large conversation needs no full copy.
    with path.open(encoding="utf-8") as source:
        for raw in source:
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if (
                old in (row.get("customTitle"), row.get("agentName"))
                or m._rewrite_line(raw, str(old_wt), str(new_wt)) != raw
                or (row.get("type") == "worktree-state" and row.get("worktreeSession") is not None)
                or (row.get("type") == "relocated" and row.get("relocatedCwd") not in (None, str(new_wt)))
            ):
                return True
    return False


def _same_project_contents(left: Path, right: Path) -> bool:
    left_stat, right_stat = left.lstat(), right.lstat()
    if stat.S_ISDIR(left_stat.st_mode) and stat.S_ISDIR(right_stat.st_mode):
        children = {child.name for child in left.iterdir()}
        return children == {child.name for child in right.iterdir()} and all(
            _same_project_contents(left / name, right / name) for name in sorted(children)
        )
    if not (stat.S_ISREG(left_stat.st_mode) and stat.S_ISREG(right_stat.st_mode)):
        return False
    if left_stat.st_size != right_stat.st_size:
        return False
    with left.open("rb") as left_file, right.open("rb") as right_file:
        for block in iter(lambda: left_file.read(65536), b""):
            if block != right_file.read(len(block)):
                return False
        return not right_file.read(1)


def _redundant_project_dir(old: Path, new: Path) -> Path | None:
    if old.is_symlink() or new.is_symlink() or not (old.is_dir() and new.is_dir()):
        return None
    if next(old.iterdir(), None) is None:
        return old
    if next(new.iterdir(), None) is None:
        return new
    return old if _same_project_contents(old, new) else None


def _project_conflict(source: Path, dest: Path) -> m.MigrationError:
    return m.MigrationError(
        f"both project directories exist and cannot be merged at {source} and {dest}; "
        "reconcile these entries before finishing the migration"
    )


def _move_project_entry(source: Path, dest: Path) -> None:
    if os.path.lexists(dest):
        raise _project_conflict(source, dest)
    source.rename(dest)


def _plan_project_merge(source: Path, dest: Path, archive: Path, add: Callable) -> None:
    """Preflight every entry before scheduling a merge into a retained project directory."""
    if not all(path.is_dir() and not path.is_symlink() for path in (source, dest)):
        raise _project_conflict(source, dest)
    for entry in sorted(source.iterdir()):
        target = dest / entry.name
        if not os.path.lexists(target):
            add("project dir", entry, target, lambda p=entry, q=target: _move_project_entry(p, q), verb="move")
        elif _same_project_contents(entry, target):
            add(
                "project dir",
                entry,
                m._archive_target(archive, entry.name),
                lambda p=entry: m._archive_file(p, archive),
                verb="archive",
            )
        elif _can_concat_series(entry, target):
            add("project dir", entry, target, lambda p=entry, q=target: _concat_series(p, q), verb="concat")
        elif entry.name in _APPEND_ONLY_SERIES_SUFFIXES and entry.is_dir() and target.is_dir():
            _plan_project_merge(entry, target, archive / entry.name, add)
        else:
            raise _project_conflict(entry, target)
    add("project dir", source, "empty directory", source.rmdir, verb="remove")


def plan_home(
    repo: Path,
    old_wt: Path,
    new_wt: Path,
    old: str,
    new: str,
    home: Path,
    state: Path,
    *,
    link_pairs: list[tuple[Path, Path]],
) -> HomePlan:
    """Plan the steps a worktree move may have preceded, without changing any files.

    ``link_pairs`` are the roots the migration renames; each link in the slot naming one is planned.
    """
    old_pd, new_pd = m.cc_project_dir(old_wt, home), m.cc_project_dir(new_wt, home)
    plan = HomePlan(projects=[old_pd if old_pd.is_dir() else new_pd])

    def add(kind, source, dest, action, *, verb="rewrite"):
        plan.moves.append(m.PlannedMove(kind, str(source), str(dest), verb))
        plan.actions.append((kind, action))

    old_branch, new_branch = f"wt-{old}", f"wt-{new}"
    nested_wt = _registered_worktree_at(new_wt / old, registered_worktrees(repo))
    if nested_wt is not None:
        if _locked(repo, nested_wt):
            raise m.MigrationError(
                f"nested worktree {nested_wt} is locked; unlock and remove it manually before retrying"
            )
        nested_branch = m._git(nested_wt, "symbolic-ref", "--short", "HEAD").stdout.strip()
        if nested_branch != old_branch:
            current = nested_branch or "detached HEAD"
            raise m.MigrationError(
                f"nested worktree {nested_wt} is on {current}, not {old_branch}; inspect and move or remove it before retrying"
            )
        status = m._git(nested_wt, "status", "--porcelain")
        if status.returncode != 0 or status.stdout.strip():
            raise m.MigrationError(
                f"nested worktree {nested_wt} has uncommitted changes; inspect and move or remove it before retrying"
            )
    branch = recover_branch_anchored(
        repo,
        old_branch,
        new_branch,
        worktree=new_wt,
        releasing_worktree=nested_wt,
        dry_run=True,
    )
    if nested_wt is not None and not branch.tip:
        raise m.MigrationError(
            f"nested worktree {nested_wt} has no commit on {old_branch}; inspect and remove it before retrying"
        )
    if branch.tip:
        if not branch.ok:
            raise m.MigrationError(f"branch recovery refused: {branch.error}")
        if nested_wt is not None:

            def remove_nested(path=nested_wt):
                removed = m._git(repo, "worktree", "remove", str(path))
                if removed.returncode != 0:
                    raise m.MigrationError(
                        f"nested worktree removal failed for {path}: {(removed.stderr or '').strip()}"
                    )

            add("worktree", nested_wt, f"remove nested worktree inside {new_wt}", remove_nested)

        def rename():
            done = recover_branch_anchored(repo, old_branch, new_branch, worktree=new_wt)
            if not done.ok:
                raise m.MigrationError(f"branch recovery failed: {done.error}")

        add("branch", old_branch, new_branch, rename)
    if m.move_canonical_worktree(old_wt, new_wt, old, new, dry_run=True):
        add(
            "canonical registry",
            old_wt,
            new_wt,
            lambda: m.move_canonical_worktree(old_wt, new_wt, old, new, dry_run=False),
        )
    ownership = m._agents.plan_worktree_ownership(
        repo, new_wt, new_wt, old, new, old_branch if branch.tip else new_branch, new_branch
    )
    if ownership.provenance_state == "present" or (ownership.stamp_value and ownership.stamp_value != str(new_wt)):
        plan.moves += [m.PlannedMove(*line) for line in m._agents.describe_worktree_ownership(ownership)]
        plan.actions.append(("provenance owner", lambda: _ownership(ownership, new_branch)))
    venv = new_wt / ".venv"
    if needs_relocation(venv, old_wt):
        add("virtual environment", venv, new_wt, lambda: m.relocate_venv(venv, old_wt, new_wt))
    record = stale_checkout_record(venv, old_wt)
    if record is not None:
        add("venv back-pointer", record, new_wt, lambda: repoint_checkout_record(record, old_wt, new_wt))
    plan.links = _links.scan([(new_wt, new_wt)], link_pairs)
    plan.moves += [m.PlannedMove(*line) for line in _links.describe(plan.links)]
    if os.path.lexists(old_pd) and os.path.lexists(new_pd):
        redundant = _redundant_project_dir(old_pd, new_pd)
        if redundant is None:
            archive = m._entry_archive(old_pd.parent, state, old, new, part="project-dir")
            _plan_project_merge(old_pd, new_pd, archive / old_pd.name, add)
            plan.projects = [new_pd, old_pd]
        else:
            archive = m._entry_archive(redundant.parent, state, old, new, part="project-dir")
            target = m._archive_target(archive, redundant.name)

            def archive_project_dir():
                """Keep the retained history at OLD or NEW so an interrupted finish can resume."""
                archive.mkdir(mode=0o700, parents=True, exist_ok=True)
                redundant.rename(m._archive_target(archive, redundant.name))

            add("project dir", redundant, target, archive_project_dir, verb="archive")
            if redundant == old_pd:
                plan.projects = [new_pd]
    if plan.projects == [old_pd]:
        add("project dir", old_pd, new_pd, lambda: _move_project_entry(old_pd, new_pd))

    retained = {}
    for project in plan.projects:
        for path in sorted(project.glob("*.jsonl")):
            retained.setdefault(path.name, path)
    for path in retained.values():
        if _stale_transcript(path, old_wt, new_wt, old):
            dest = new_pd / path.name

            def rewrite(dest=dest):
                m._rewrite_transcript_cwd(dest, str(old_wt), str(new_wt))
                m.retitle_transcript(dest, old, new)
                m.neutralise_worktree_state(dest, new_wt)

            add("transcript title", path, dest, rewrite)
    job_moves = {move.source: move for project in plan.projects for move in m.plan_job_names(project, old, new, home)}
    for move in job_moves.values():
        plan.moves.append(move)
        plan.actions.append((move.kind, lambda record=Path(move.source): _job_name(record, old, new)))
    return plan


def _job_name(record: Path, old: str, new: str) -> None:
    warning = m.apply_job_name(record, old, new)
    if warning:
        raise m.MigrationError(warning)


def _ownership(plan, branch):
    warnings = m._agents.apply_worktree_ownership(plan, branch)
    if warnings:
        raise m.MigrationError("; ".join(warnings))


def apply_home(plan: HomePlan, result: m.MigrationResult, *, skip: frozenset[str] = frozenset()) -> None:
    """Run each planned write, except those of a part in ``skip``, then repoint stale links."""
    for kind, action in plan.actions:
        if kind not in skip:
            action()
    result.warnings += _links.apply(plan.links)


def proven_pair(repo: Path, old: str, new: str, state: Path) -> bool:
    """A recorded pair or OLD's branch checked out at NEW proves this is recovery, not a collision."""
    if any(
        row.get("old") == old and row.get("new") == new and row.get("repo") == str(repo)
        for row in m._ledger_rows(state)
    ):
        return True
    return m._git(repo / ".worktrees" / new, "symbolic-ref", "--short", "HEAD").stdout.strip() == f"wt-{old}"


def summarize(result: m.MigrationResult, *, resumed: bool) -> None:
    parts: dict[str, str] = dict.fromkeys(PARTS, "done earlier" if resumed else "skipped: no matching artifact")
    parts["name registry"] = "skipped: direct rename"
    deferred = f"deferred: {result.new} is running; stop it with `ai sessions stop {result.new}`"

    def assign(part: str, status: str):
        def rank(value):
            if value.startswith("failed:"):
                return 5
            if value.startswith("deferred:"):
                return 4
            if value.startswith("kept (accepted: "):
                return 1
            if value.startswith("skipped:") and not any(
                word in value for word in ("no matching", "informational", "missing", "unconfigured", "unreadable")
            ):
                return 4
            return {"would do": 3, "done now": 2, "done earlier": 1}.get(value, 0)

        if rank(status) >= rank(parts.get(part, "")):
            parts[part] = status

    for move in result.moves:
        if move.kind in {"migration record", "branch anchor"} or move.kind.endswith("warning"):
            continue
        if move.action == "report" and move.kind.startswith("hook "):
            continue  # Hook status is carried by its explicit planned/applying step.
        if move.action == "already done":
            status = "done earlier"
        elif move.accepted_hold:
            status = "would do" if move.action.startswith("kept (would accept: ") else move.action
        elif move.action == m.DEFERRED:
            status = deferred
        elif move.action.startswith(("skipped:", "left alone", "kept", "left in place")) or move.action == "conflict":
            status = f"{'' if move.action.startswith('skipped:') else 'skipped: '}{move.action} {move.dest}".strip()
        elif (move.action == "report" and not move.kind.startswith("hook ")) or (
            move.action.startswith("not read:") and "is not installed on this host" in move.action
        ):
            status = "skipped: informational"
        elif move.action == "publish needed":
            status = "skipped: publish needed, no publish command is configured"
        else:
            status = "would do" if result.dry_run else "done now"
        assign(move.kind, status)
    if result.task_moves:
        assign("task namespace", deferred if result.deferred else "would do" if result.dry_run else "done now")
    if result.resume_moves:
        assign("resume", "would do" if result.dry_run else "done now")
    for warning in result.warnings:
        if "FAILED" in warning or "NOT " in warning:
            matched = next((part for part in sorted(parts, key=len, reverse=True) if part in warning), "migration")
            parts[matched] = f"failed: {m._one_line(warning)}"
    for kept in result.kept:
        parts["leftover slot"] = f"failed: {kept}"
    result.parts = parts


def run(repo: Path, old: str, new: str, *, preview: m.MigrationResult | None = None, **kwargs) -> m.MigrationResult:
    """Plan, then write, the migration of ``old`` to ``new``: a fresh start, or the finish of one that moved.

    A writing run freezes a read-only plan before its first write. ``preview`` is a dry run of
    this pair its caller made just before, with nothing waiting between them, and serves as
    that frozen plan, so the pair is not planned twice in a row; without one, the run plans.
    """
    repo = repo.resolve()
    state = kwargs.get("state_dir") or m._config.get_xdg_state_home()
    old_wt, new_wt = repo / ".worktrees" / old, repo / ".worktrees" / new
    resumed = not old_wt.exists() and new_wt.exists()
    pair_recorded = kwargs.pop("pair_recorded", False)
    if resumed:
        if not pair_recorded and not proven_pair(repo, old, new, state):
            raise m.MigrationError(f"{new_wt} exists but no durable evidence binds {old} to {new}; refusing recovery")
        call = m.finish_session
        kwargs["record_finish"] = False
        kwargs = {key: value for key, value in kwargs.items() if key != "new_is_reserved"}
    else:
        call = m._start_session
    interrupted = False
    remaining = None
    if kwargs.get("dry_run"):
        result = call(repo, old, new, **kwargs)
    else:
        # Freeze the read-only plan before any writes, including hook preflights.
        if preview is None or not preview.dry_run or (preview.old, preview.new) != (old, new):
            preview = call(repo, old, new, **{**kwargs, "dry_run": True})
        if preview.live:
            raise m.LiveSessionError(preview.live)
        try:
            if resumed and not m.migration_recorded(old, new, state):
                m._record_migration(state, old, new, repo, new_wt)
            result = call(repo, old, new, **kwargs)
        except (Exception, KeyboardInterrupt) as exc:
            if not new_wt.exists():
                raise m.MigrationError(
                    f"migration stopped before the worktree move: {type(exc).__name__}: {exc}"
                ) from exc
            interrupted = True
            # Inspect what remains after the interrupted write. If that preflight itself
            # refuses, report uncertainty instead of claiming every planned write happened.
            with contextlib.suppress(Exception, KeyboardInterrupt):
                remaining = m.finish_session(
                    repo,
                    old,
                    new,
                    **{
                        key: value
                        for key, value in kwargs.items()
                        if key not in {"new_is_reserved", "record_finish", "dry_run"}
                    },
                    dry_run=True,
                    record_finish=False,
                )
            result = preview
            result.dry_run = False
            result.warnings.append(f"migration FAILED: {type(exc).__name__}: {exc}; re-run the same command to finish")
    summarize(result, resumed=resumed)
    if interrupted:
        if remaining is not None:
            summarize(remaining, resumed=True)
            for part, status in remaining.parts.items():
                if status == "would do":
                    result.parts[part] = "failed: pending after interruption; re-run the same command"
        else:
            for part, status in result.parts.items():
                if status == "done now":
                    result.parts[part] = "failed: completion could not be verified after interruption"
        result.parts["worktree"] = "done earlier" if resumed else "done now"
    return result
