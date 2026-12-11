"""The name-keyed steps of ``ai migrate-session`` that a retitling ``ai adopt-session`` runs too.

An adoption under a new title renames the session, so what migrate-session re-keys by the
session's name has to follow it, through migrate-session's own planners and executors:

* the Beads issues assigned to exactly the old title, in the repo's store and every store
  under ``projects_dir``, re-keyed by ``bd update --if-assignee`` and then published by the
  configured publish command, when there is one;
* the old title's agent worktrees (``<repo>/.worktrees/<old>-agents/``), their ``wt/<old>/*``
  branches and their Claude Code project directories, in every repo under ``projects_dir``;
* the held-output replay files (``memory/.held-output-<old>-NN-<slug>.md``) in the main tree's
  and the slot's project directories. The ``migrate-session.d/`` hooks, which carry a held
  store and any other tool's name-keyed state, are run by :func:`ai_cli.session_adopt.adopt_session`.

Everything is planned before the adoption's first write and applied after its core moves. Each
step the adoption leaves undone is a warning naming the exact command that finishes it.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import config as _config
from . import session_migrate_hooks as _hooks
from .cc_migrate import cc_project_dir

if TYPE_CHECKING:
    from .session_migrate import MigrationResult, PlannedMove, _Store
    from .session_migrate_agents import AgentEntry, AgentPlan


@dataclass
class RenamePlan:
    """One retitling adoption's planned renames, and the report its plan or run produced."""

    repo_root: Path
    old: str
    new: str
    main_project_dir: Path
    beads: list[_Store]
    agents: AgentPlan
    report: MigrationResult
    held_output: list[PlannedMove] = field(default_factory=list)
    unread_stores: list[Path] = field(default_factory=list)

    @property
    def lines(self) -> list[str]:
        return [move.describe() for move in self.report.moves]

    @property
    def warnings(self) -> list[str]:
        return list(self.report.warnings)


def _command_line(args: list[str]) -> str:
    from .session_migrate_status import command_line

    return command_line(args)


def plan_renames(
    repo_root: Path,
    old: str,
    new: str,
    *,
    dest_root: Path,
    source_project_dir: Path,
    claude_home: Path,
    live_cwds: list[tuple[int, Path]],
    dry_run: bool,
    projects_dir: Path | None = None,
    state_dir: Path | None = None,
) -> RenamePlan:
    """Plan every rename and, for a dry run, describe it; writes nothing.

    A dry run plans the source's held-output files at the slot's name, since the adoption
    copies the source's memory into the slot before renaming them.

    An unreadable Beads store is a warning, not a refusal: the rest of the adoption still runs.
    """
    from . import session_migrate as _m
    from . import session_migrate_agents as _agents

    projects = (projects_dir if projects_dir is not None else _config._get_projects_dir()).resolve()
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    report = _m.MigrationResult(
        old=old, new=new, old_worktree=repo_root / ".worktrees" / old, new_worktree=dest_root, dry_run=dry_run
    )
    stores = _m._stores(projects, repo_root)
    no_bd = bool(stores) and shutil.which(_m.BD_COMMAND[0]) is None
    beads = [] if no_bd else _m._plan_beads(old, new, stores, state, projects_dir=projects)
    agents = _agents.plan_agents(
        old,
        new,
        projects_dir=projects,
        slot_repo=repo_root,
        old_wt=(repo_root / ".worktrees" / old).resolve(strict=False),
        new_wt=dest_root,
        live_cwds=live_cwds,
        claude_home=claude_home,
    )
    main_pd = cc_project_dir(repo_root, claude_home)
    plan = RenamePlan(repo_root, old, new, main_pd, beads, agents, report, unread_stores=stores if no_bd else [])
    if dry_run:
        dirs: list[tuple[Path, Path | None]] = [(main_pd, None)]
        if source_project_dir != main_pd:
            dirs.append((source_project_dir, cc_project_dir(dest_root, claude_home)))
        plan.held_output = _m._plan_held_output(old, new, dirs)
        _describe_beads(plan)
        report.moves += [_m.PlannedMove(*line) for line in _agents.describe(agents)]
        report.moves += plan.held_output
        _remedies(plan)
    return plan


def apply_renames(plan: RenamePlan, dest_project_dir: Path) -> None:
    """Perform the plan once the adoption's core moves are done; each step left undone is a warning."""
    from . import session_migrate as _m
    from . import session_migrate_agents as _agents

    report = plan.report
    report.moves += [_m.PlannedMove(*line) for line in _agents.describe(plan.agents)]
    _renames, agent_warnings = _agents.apply_agents(plan.agents)
    report.warnings += agent_warnings

    dirs = list(dict.fromkeys([plan.main_project_dir, dest_project_dir]))
    plan.held_output = _m._plan_held_output(plan.old, plan.new, [(path, None) for path in dirs])
    for move in plan.held_output:
        report.moves.append(move)
        if move.action != "move":
            continue
        source = Path(move.source)
        try:
            source.rename(source.with_name(Path(move.dest).name))
        except OSError as exc:
            report.warnings.append(f"held output {source} FAILED to rename: {exc}")

    _describe_beads(plan)
    _m._apply_beads(plan.old, plan.new, plan.beads, report)
    _remedies(plan)


def _agent_commands(plan: RenamePlan) -> list[tuple[AgentEntry, list[list[str]]]]:
    """Each agent entry still under the old name, with the git commands that finish its move.

    A dry run takes the plan's word; after a run, each worktree and branch is checked on disk,
    and the destination's container is created, since ``git worktree move`` will not create it.
    """
    from . import session_migrate_agents as _agents

    found = []
    for entry in plan.agents.entries:
        if plan.report.dry_run and entry.moves:
            continue
        commands = []
        worktree_left = (
            entry.worktree is not None
            and entry.dest is not None
            and entry.dest != entry.worktree
            and (plan.report.dry_run or entry.worktree.exists())
        )
        if worktree_left and entry.worktree is not None and entry.dest is not None:
            if not plan.report.dry_run:
                entry.dest.parent.mkdir(parents=True, exist_ok=True)
            commands.append(["git", "-C", str(entry.repo), "worktree", "move", str(entry.worktree), str(entry.dest)])
        branch_left = bool(entry.branch and entry.new_branch) and (
            plan.report.dry_run
            or _agents._git(entry.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{entry.branch}").returncode
            == 0
        )
        if branch_left:
            commands.append(["git", "-C", str(entry.repo), "branch", "-m", entry.branch, entry.new_branch])
        if commands:
            found.append((entry, commands))
    return found


def _describe_beads(plan: RenamePlan) -> None:
    """Name each issue the run re-keys, or, on a host without ``bd``, each store it could not read.

    No ``bd`` on this host means no Beads step here, an info line rather than a failure: each
    store's line names the commands that finish it from a host that has ``bd``.
    """
    from . import session_migrate as _m

    _m._describe_beads(plan.old, plan.new, plan.beads, plan.report)
    for store in plan.unread_stores:
        listing = _command_line(["bd", "list", "--assignee", plan.old, "--all"])
        plan.report.moves.append(
            _m.PlannedMove(
                "beads store",
                str(store),
                f"`{listing}`, then `{_bd_update('ID', plan.old, plan.new)}` with each issue it lists as ID",
                f"not read: {_m.BD_COMMAND[0]} is not installed on this host; to finish, run there",
            )
        )


def _bd_update(issue: str, old: str, new: str) -> str:
    return _command_line(["bd", "update", issue, "--assignee", new, "--if-assignee", old])


def _remedies(plan: RenamePlan) -> None:
    """Name the exact command that finishes each step this adoption leaves (or would leave) undone.

    After a run, each store is re-read: an issue still on the old title is undone, whatever the run reported.
    """
    from . import session_migrate as _m

    report, old, new = plan.report, plan.old, plan.new
    for store in plan.beads:
        if store.error is not None:
            report.warnings.append(
                f"beads issues on {old} in {store.path} were NOT re-keyed to {new}; finish in {store.path} with "
                f"`{_command_line(['bd', 'list', '--assignee', old, '--all'])}`, then "
                f"`{_bd_update('ID', old, new)}` with each issue it lists as ID"
            )
        elif store.issues and not report.dry_run:
            left, error = _m._held_by(store.path, old)
            for issue in [issue for issue in store.issues if issue in left] if error is None else []:
                report.warnings.append(
                    f"beads issue {issue} in {store.path} is NOT re-keyed to {new}; finish in {store.path} with "
                    f"`{_bd_update(issue, old, new)}`"
                )
    for entry, commands in _agent_commands(plan):
        why = f"pid {entry.held_by} works in it" if entry.held_by is not None else "its move failed"
        if entry.conflict:
            why = f"{entry.dest if entry.path_collision else entry.new_branch} already exists; clear it first"
        what = entry.worktree or f"{entry.branch} ({entry.repo})"
        finish = " then ".join(f"`{_command_line(command)}`" for command in commands)
        report.warnings.append(f"agent worktree {what} of {old} NOT moved to {new} ({why}); finish with {finish}")
    for project in plan.agents.project_dirs:
        if project.conflict:
            report.warnings.append(
                f"agent project dir {project.source} NOT moved: {project.dest} already exists; merge it by hand"
            )
    for move in plan.held_output:
        if move.action == "conflict":
            report.warnings.append(f"held output {move.source} NOT renamed: {move.dest} already exists")


def hook_failure_warning(run: _hooks.HookRun, old: str, new: str) -> str:
    """The ``FAILED`` line for a hook that failed live, naming the command that finishes its step."""
    command = _command_line(_hooks._command(run.hook, old, new, dry_run=False))
    return (
        f"hook {run.hook.name} ({run.hook.path}) FAILED (exit {run.returncode}): {run.stderr or '(no stderr)'} "
        f"-- finish it with `{command}`"
    )
