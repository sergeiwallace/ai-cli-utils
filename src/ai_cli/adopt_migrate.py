"""Plan and adopt an unmanaged conversation into a named session slot."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import portalocker

from . import (
    config,
    name_registry,
    session,
    session_migrate,
    session_migrate_status,
    session_naming,
    session_title,
)
from .agy_adopt import AgyAdapter
from .canonical_worktrees import register_canonical_worktree
from .cc_adopt import ClaudeAdapter
from .codex_adopt import CodexAdapter
from .name_sqlite import SqliteRegistry
from .pi_adopt import PiAdoption
from .session_adopt import AdoptionError


@dataclass(frozen=True)
class Destination:
    title: str
    worktree: Path


@dataclass(frozen=True)
class Transfer:
    """A client's plan for its conversation record, memory, and task namespace."""

    identity: str
    workspace: Path
    moves: tuple[str, ...]
    apply: Callable[[], None]
    assignee: str | None = None


class Adapter(Protocol):
    """Expose the name registry client identifier and the short launcher engine."""

    client: str
    engine: str

    def plan(self, selector: str, source: Path | None, destination: Destination) -> Transfer:
        """Resolve exactly one conversation and preflight its transfer without writing.

        Raise AdoptionError naming any missing record, liveness proof or conflicting
        destination binding. Apply must recheck mutable client state and be safe to
        retry after interruption, including when the conversation already moved.
        Supply an assignee only when the exact old Beads identity is known.
        """
        ...


ADAPTERS: dict[str, Adapter] = {
    "claude": ClaudeAdapter(),
    "cx": CodexAdapter(),
    "agy": AgyAdapter(),
    "pi": PiAdoption(),
}


@dataclass
class Plan:
    repo: Path
    first_name: str
    registry: name_registry.Registry
    slot: name_registry.Slot
    destination: Destination
    transfer: Transfer
    receipt: Path
    receipt_bytes: bytes | None
    ownership: dict[str, str]
    reserved: bool
    create: bool
    words: frozenset[str]
    reserved_names: frozenset[str]
    beads: list[session_migrate._Store]
    result: session_migrate.MigrationResult


def _destination(repo: Path, first_name: str, adapter: Adapter) -> tuple[name_registry.Slot, Destination]:
    if repo != session._session_repo_root(repo):
        raise AdoptionError(f"--repo {repo} is not the root of a Git repository")
    policy_slot = name_registry.Slot(
        repo=repo.name,
        repo_alias=session_naming.registered_repo_alias(repo),
        host_alias=session_naming.resolve_host_alias(),
        label=None,
        machine=session_naming.host_id(),
        client=adapter.client,
    )
    title = policy_slot.title_for(first_name)
    worktree, _ = session.session_worktree_slot(repo, title)
    session_naming.validate_artifact_name(title, repo, reserved_name=True)
    return policy_slot, Destination(title, worktree)


def _plan(repo: Path, first_name: str, adapter: Adapter, selector: str, source: Path | None) -> Plan:
    slot, destination = _destination(repo, first_name, adapter)
    registry = name_registry.discover().registry
    if registry is None:
        raise AdoptionError("no first-name registry is configured")
    if isinstance(registry, SqliteRegistry):
        snapshot, _ = name_registry.dry_run_snapshot(registry, registry.inspect())
    else:
        snapshot = registry.snapshot(fetch=False)
    transfer = adapter.plan(selector, source, destination)
    state = config.get_xdg_state_home()
    receipt = state / "session-adoptions" / f"{destination.title}.json"
    receipt_bytes = receipt.read_bytes() if receipt.exists() else None
    try:
        recorded = json.loads(receipt_bytes) if receipt_bytes is not None else None
    except ValueError as exc:
        raise AdoptionError(f"cannot read adoption ownership receipt {receipt}: {exc}") from exc
    row = snapshot.rows.get(first_name) or {}
    ownership = {"repo": str(repo), "client": adapter.client, "identity": transfer.identity}
    reserved = (
        row.get("title") == destination.title
        and row.get("client") == adapter.client
        and session_naming.machine_identity(slot.machine).holds(row)
        and recorded == {**ownership, "activated_at": row.get("activated_at")}
    )
    words = name_registry.common_words(snapshot.policy, read_only=True)
    reserved_names = session_title.resolve_reserved_names()
    if not reserved:
        if first_name in reserved_names:
            raise AdoptionError(f"{first_name} is a reserved name")
        verdict, reason = name_registry.check_hand_chosen(snapshot, first_name, slot, words)
        if verdict == "unknown":
            reason = name_registry.limits_reason(first_name, snapshot.policy)
        if verdict not in {"ok", "spare"} and reason:
            raise AdoptionError(f"cannot reserve first name {first_name}: {reason}")

    worktree, branch = session.session_worktree_slot(repo, destination.title)
    registered = session._registered_worktree_at(worktree, session.registered_worktrees(repo))
    if registered is not None:
        if not reserved or session._current_branch(registered) != branch:
            raise AdoptionError(f"worktree slot already exists at {worktree}")
    elif worktree.exists() or worktree.is_symlink() or session._local_branch_exists(repo, branch):
        raise AdoptionError(f"worktree slot {worktree} or branch {branch} already exists")
    else:
        session._resolve_worktree_target(repo)

    assignee = transfer.assignee
    old = assignee if assignee and assignee != destination.title else transfer.identity
    result = session_migrate.MigrationResult(old, destination.title, transfer.workspace, worktree)
    beads = []
    if assignee and assignee != destination.title:
        projects = config._get_projects_dir().resolve()
        stores = session_migrate._stores(projects, repo)
        beads = session_migrate._plan_beads(assignee, destination.title, stores, state, projects_dir=projects)
        session_migrate._describe_beads(assignee, destination.title, beads, result)
        if result.failed:
            raise AdoptionError("\n".join(result.warnings))
    return Plan(
        repo,
        first_name,
        registry,
        slot,
        destination,
        transfer,
        receipt,
        receipt_bytes,
        ownership,
        reserved,
        registered is None,
        words,
        reserved_names,
        beads,
        result,
    )


def _apply(plan: Plan, adapter: Adapter) -> None:
    """Record ownership before slot creation and use the Beads journal for re-key retries.

    An interruption between reservation and receipt publication requires name
    registry recovery. A retry refuses a reservation without proof of ownership.
    """
    title, worktree = plan.destination.title, plan.destination.worktree
    state = config.get_xdg_state_home()
    if not plan.reserved:
        reservation = name_registry.reserve_hand_chosen(
            plan.registry,
            plan.first_name,
            plan.slot,
            add=True,
            via="adopt",
            added_by=f"adopt@{plan.slot.machine}",
            words=plan.words,
            reserved_names=plan.reserved_names,
        )
        data = {**plan.ownership, "activated_at": reservation.row["activated_at"]}
        session_migrate._write_migration_file(
            plan.receipt,
            name_registry.encode_json(data),
            expected=plan.receipt_bytes,
        )
    if plan.create:
        session.create_worktree(title, repo_root=plan.repo, fresh=True)
    register_canonical_worktree(worktree, engine=adapter.engine, session_name=f"{adapter.engine}-{title}")
    old = plan.result.old
    if not session_migrate._migration_evidence(old, title, state):
        transcripts = [plan.transfer.identity] if adapter.client == "claude-code" else []
        session_migrate._record_migration(state, old, title, plan.repo, worktree, transcripts=transcripts)
    plan.transfer.apply()
    if plan.beads:
        session_migrate._apply_beads(old, title, plan.beads, plan.result)
    if not plan.result.failed:
        session_migrate_status.verify(plan.result, plan.repo, state)


def adopt(
    repo: Path,
    first_name: str,
    adapter: Adapter,
    selector: str,
    source: Path | None,
    *,
    dry_run: bool,
    confirm: Callable[[Plan], bool] | None,
) -> Plan:
    repo = repo.expanduser().resolve()
    source = source.expanduser().resolve() if source is not None else None
    with config.inspection_only():
        plan = _plan(repo, first_name, adapter, selector, source)
    if dry_run:
        return plan
    if confirm is not None and not confirm(plan):
        raise AdoptionError("Adoption canceled")
    plan.receipt.parent.mkdir(parents=True, exist_ok=True)
    with portalocker.Lock(str(plan.receipt.with_suffix(".lock")), mode="a", timeout=20):
        with config.inspection_only():
            plan = _plan(repo, first_name, adapter, selector, source)
        try:
            _apply(plan, adapter)
        except (AdoptionError, OSError, RuntimeError) as exc:
            raise AdoptionError(f"{exc}. Repeat the same command to retry this adoption.") from exc
    return plan
