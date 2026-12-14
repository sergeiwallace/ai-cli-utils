"""The helpers behind ``ai migrate-session`` and ``ai adopt-session``: planning, printing and finishing migrations and adoptions."""

from __future__ import annotations

import functools
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import click
import portalocker

from . import config as _config
from . import launch_permissions as _launch_permissions
from . import output as _out
from . import self_update as _self_update
from . import session as _session
from . import session_naming as _session_naming
from .output import Tag
from .session_launch import engine_command as _engine_command
from .session_launch import launch as _session_launch
from .session_launch import remote as _remote_launch


def _print_adoption(result, out=None) -> None:
    """Report one adoption outcome (or its dry-run plan) to stdout."""
    stream = out
    if result.already_adopted:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"{result.ai_name}: already adopted — {result.resolved} resolves in {result.dest_root}",
            file=stream,
        )
        return
    verb = "Would adopt" if result.dry_run else "Adopted"
    _out.emit(Tag.ADOPT, "adopt", f"{verb} {result.ai_name} -> {result.dest_root}", file=stream)
    if result.retitled_from:
        _out.emit(Tag.ADOPT, "adopt", f"  retitled {result.retitled_from!r} -> {result.dest_root.name!r}", file=stream)
    if result.worktree_created:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  worktree {'to create' if result.dry_run else 'created'}: {result.dest_root}",
            file=stream,
        )
    if result.migration is not None:
        _out.emit(Tag.ADOPT, "adopt", f"  transcript: {result.migration.source_jsonl}", file=stream)
        _out.emit(Tag.ADOPT, "adopt", f"           -> {result.migration.dest_jsonl}", file=stream)
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  {result.migration.lines} lines, {result.migration.rewritten} cwd rewrites",
            file=stream,
        )
    elif result.source_jsonl is not None:
        _out.emit(Tag.ADOPT, "adopt", f"  transcript: {result.source_jsonl} ({result.source_lines} lines)", file=stream)
    if result.worktree_records_cleared:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  worktree binding: {result.worktree_records_cleared} stale record(s) cleared "
            f"(Claude Code would otherwise move the transcript back out)",
            file=stream,
        )
    renumbered = [m for m in result.tasks_moved if m.renumbered_from]
    _out.emit(
        Tag.ADOPT, "adopt", f"  tasks: {len(result.tasks_moved)} moved, {len(renumbered)} renumbered", file=stream
    )
    for move in renumbered:
        _out.emit(
            Tag.ADOPT, "adopt", f"    task {move.renumbered_from} -> {move.dest.stem} ({move.dest.parent})", file=stream
        )
    _out.emit(
        Tag.ADOPT,
        "adopt",
        f"  memory: {len(result.memory_copied)} copied, {len(result.memory_conflicts)} left alone",
        file=stream,
    )
    for conflict in result.memory_conflicts:
        _out.emit(Tag.ADOPT, "adopt", f"    kept existing {conflict}", file=stream)
    if result.resume_moves:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  resume: {len(result.resume_moves)} artifact(s)",
            file=stream,
        )
        for move in result.resume_moves:
            _out.emit(Tag.ADOPT, "adopt", f"    {move.describe()}", file=stream)
    for line in result.rename_lines:
        _out.emit(Tag.ADOPT, "adopt", f"  {line}", file=stream)
    for line in result.hook_lines:
        _out.emit(Tag.ADOPT, "adopt", f"  {line}", file=stream)
    if result.resolved is not None:
        _out.emit(Tag.ADOPT, "adopt", f"  resolve probe: `ai c` finds {result.resolved}", file=stream)


def _print_collision(exc, out=None) -> None:
    """Print both collision candidates and the retitle remedy, for a human."""
    stream = out
    _out.error(Tag.ADOPT, "adopt", f"{exc}", file=stream)
    _out.emit(Tag.ADOPT, "adopt", "Candidates:", err=True, file=stream)
    for candidate in exc.candidates:
        _out.emit(Tag.ADOPT, "adopt", f"  {candidate.describe()}", err=True, file=stream)
    if exc.prefix and exc.free_index:
        proposed = f"{exc.prefix}-{exc.free_index}"
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"Proposed remedy — retitle the session you are adopting to {proposed!r} "
            f"(lowest index claimed by neither a worktree nor a transcript title) and adopt it there:",
            err=True,
            file=stream,
        )
        _out.emit(Tag.ADOPT, "adopt", f"  ai adopt-session {exc.title} -c retitle -T {proposed}", err=True, file=stream)
        _out.emit(
            Tag.ADOPT, "adopt", f"  ai adopt-session {exc.title} -c retitle -I {exc.free_index}", err=True, file=stream
        )
    _out.emit(
        Tag.ADOPT,
        "adopt",
        "This gate is unconditional: -y/--yes does not cover it, and there is no automatic mode. "
        "Confirm the new index yourself before anything is written.",
        err=True,
        file=stream,
    )


def _adoption_title(repo_root: Path, name: str, human: str):
    """The human-named title an adoption retitles to, and a callable that reserves it.

    The callable runs only once the adoption's own preflight has passed, and returns
    another that releases the reservation if the adoption then fails.
    """
    from . import name_registry as _names
    from .session_adopt import split_ai_name

    stem = _migration_stem(repo_root)
    split = split_ai_name(name)
    prefix = split[0] if split else name
    label = (prefix[len(stem) + 1 :] or None) if prefix.startswith(f"{stem}-") else None
    slot = _names.Slot(
        repo=repo_root.name,
        repo_alias=stem.rsplit("-", 1)[0],
        host_alias=stem.rsplit("-", 1)[-1],
        label=label,
        machine=_session_naming.host_id(),
        client="claude-code",
    )
    title = slot.title_for(human)

    def reserve():
        registry = _names_registry_or_exit()
        try:
            words = _names.common_words(registry.snapshot().policy)
            _names.reserve_hand_chosen(
                registry, human, slot, add=False, via="adopt", added_by=f"adopt@{slot.machine}", words=words
            )
        except _names.RegistryError as exc:
            _out.error(Tag.ADOPT, "adopt", f"{human} could not be reserved, so nothing was adopted: {exc}")
            sys.exit(2 if isinstance(exc, _names.WriteRefusedError) else 1)

        def release():
            def build(snapshot):
                row = snapshot.rows.get(human)
                if (
                    row is None
                    or row.get("title") != title
                    or not _session_naming.machine_identity(slot.machine).holds(row)
                ):
                    return None
                return _names.Change(
                    {_names.row_path(human): None}, f"session-names: release {human} (adoption failed)"
                )

            registry.transact(build)

        return release

    return title, reserve


def _adopt_agy(name, repo, source, conversation, pid, tmux_session, paired_host, stopped, dry_run, yes):
    from . import agy_adopt
    from .session_adopt import AdoptionError

    if not name or sum(value is not None for value in (conversation, pid, tmux_session)) != 1:
        raise click.UsageError("Antigravity adoption requires NAME and one of --conversation, --pid or --tmux-session")
    try:
        with _config.inspection_only():
            repo_root = repo or _session.detect_repo_root()
            if repo_root is None:
                raise AdoptionError("specify the owning Git repository with --repo")
            adoption = agy_adopt.plan(
                Path(repo_root).resolve(),
                name,
                conversation=conversation,
                source=source,
                pid=pid,
                tmux=tmux_session,
                paired_host=paired_host,
                stopped=stopped,
            )
            agy_adopt.register_name(adoption, dry_run=True)
            agy_cfg = _config.load_config(read_only=True)
            command = agy_cfg.get("agy", {}).get("command") or "agy"
            agy_perms = _launch_permissions.resolve_launch_permissions("g", agy_cfg)
        if dry_run or not yes:
            action = "create" if adoption.create_worktree else "reuse"
            _out.emit(Tag.ADOPT, "adopt", f"{adoption.conversation} in {adoption.workspace}")
            _out.emit(Tag.ADOPT, "adopt", f"  {action} worktree {adoption.worktree} and register {adoption.title}")
            _out.emit(Tag.ADOPT, "adopt", f"  bind {adoption.target} in {adoption.record}")
        if not dry_run:
            if not yes and not adoption.already_adopted and not _out.confirm(Tag.ADOPT, "adopt", f"Adopt {name}?"):
                raise click.ClickException("Adoption canceled.")
            agy_adopt.apply(adoption, stopped=stopped, command=command)
            status = "Already adopted" if adoption.already_adopted else "Adopted"
            _out.emit(Tag.ADOPT, "adopt", f"{status} {name} ({adoption.conversation})")
        _session_launch._print_agy_tmux_launch(
            adoption.record,
            adoption.worktree,
            adoption.target,
            adoption.title,
            command,
            sandbox=agy_perms.agy_sandbox,
            extra_args=agy_perms.agy_extra_args(),
        )
    except (AdoptionError, OSError, ValueError, RuntimeError, portalocker.exceptions.LockException) as exc:
        raise click.ClickException(str(exc)) from exc


def _adopt_unmanaged(tag, engine, selector, repo, first_name, source, dry_run, yes):
    from . import adopt_migrate
    from .session_adopt import AdoptionError

    if not repo or not selector or not first_name:
        raise click.UsageError("Unmanaged adoption requires a session selector, --repo and an explicit first name")
    adapter = adopt_migrate.ADAPTERS.get(engine)
    if adapter is None:
        raise click.UsageError(f"no unmanaged-session adapter is available for --engine {engine}")

    def show(plan, preview):
        action = "Would adopt" if preview else "Adopted"
        _out.emit(tag, "adopt", f"{action} {selector} from {plan.transfer.workspace} into {plan.destination.worktree}")
        if preview:
            name_action = "Keep" if plan.reserved else "Reserve"
            slot_action = "Create" if plan.create else "Reuse"
            _out.emit(tag, "adopt", f"  {name_action} first name {plan.first_name}")
            _out.emit(tag, "adopt", f"  {slot_action} slot {plan.destination.title}")
        for line in (*plan.transfer.moves, *(move.describe() for move in plan.result.moves)):
            _out.emit(tag, "adopt", f"  {line}")
        for warning in plan.result.warnings:
            _out.emit(tag, "adopt", f"  {warning}", err=True)

    def confirm(plan):
        show(plan, True)
        return _out.confirm(tag, "adopt", f"Adopt {selector} into {plan.destination.title}?")

    try:
        plan = adopt_migrate.adopt(
            repo,
            first_name.lower(),
            adapter,
            selector,
            source,
            dry_run=dry_run,
            confirm=None if yes else confirm,
        )
    except (AdoptionError, OSError, RuntimeError, ValueError, portalocker.exceptions.LockException) as exc:
        raise click.ClickException(str(exc)) from exc
    show(plan, dry_run)
    if plan.result.failed:
        raise click.ClickException("Adoption is partial. Repeat the same command to retry the Beads re-key.")


def _print_migration(result) -> None:
    """Every planned (or performed) move of a ``migrate-session`` run, then its warnings."""
    if result.no_op:
        _out.emit(Tag.MIGRATE, "migrate", f"{result.old} -> {result.new}: {result.no_op}")
        return
    if not result.parts:
        from .session_migrate_resume import summarize

        summarize(result, resumed=not result.old_worktree.exists())
    verb = "would migrate" if result.dry_run else "migrated"
    _out.emit(Tag.MIGRATE, "migrate", f"{result.old} -> {result.new}: {verb}")
    for move in result.moves:
        _out.emit(Tag.MIGRATE, "migrate", f"  {move.describe()}")
    for task in result.task_moves:
        renumbered = f" (renumbered from {task.renumbered_from})" if task.renumbered_from else ""
        _out.emit(Tag.MIGRATE, "migrate", f"  task: {task.source} -> {task.dest}{renumbered}")
    for move in result.resume_moves:
        _out.emit(Tag.MIGRATE, "migrate", f"  resume: {move.describe()}")
    if result.resolved is not None:
        _out.emit(Tag.MIGRATE, "migrate", f"  resolve probe: `ai c` finds {result.resolved}")
    for warning in result.warnings:
        _out.emit(Tag.MIGRATE, "migrate", f"  warning: {warning}", err=True)

    if result.parts:
        _out.emit(Tag.MIGRATE, "migrate", "part | status")
        for part, status in result.parts.items():
            _out.emit(Tag.MIGRATE, "migrate", f"{part} | {status}")
    _print_references(result)


def _print_references(result) -> None:
    """The references step of a completed migration, then whether it finished clean or with leftovers."""
    if not result.references_checked:
        return
    from .session_migrate_status import finish_command

    for note in result.reference_notes:
        _out.emit(Tag.MIGRATE, "migrate", f"  {note}")
    for left in result.references_left:
        _out.emit(Tag.MIGRATE, "migrate", f"  reference left: {left}", err=True)
    pair = f"{result.old} -> {result.new}"
    if not result.references_left:
        _out.emit(Tag.MIGRATE, "migrate", f"{pair}: finished")
        return
    repo = result.new_worktree.parent.parent
    _out.emit(
        Tag.MIGRATE,
        "migrate",
        f"{pair}: finished with leftovers ({len(result.references_left)} left); rewrite each, then re-check "
        f"with `{finish_command(result.old, result.new, repo)}`",
        err=True,
    )


def _print_migration_refusal(reason: str, *, partial: bool = False) -> None:
    from .session_migrate_resume import PARTS

    _out.emit(Tag.MIGRATE, "migrate", "part | status")
    status = "completion unverified after partial failure" if partial else "preflight refused"
    for part in PARTS:
        _out.emit(Tag.MIGRATE, "migrate", f"{part} | skipped: {status}")
    _out.emit(Tag.MIGRATE, "migrate", f"migration | failed: {reason}")


def _migration_stem(repo_root: Path) -> str:
    """``{repo-alias}-{host-alias}`` for the repo a migration renames sessions in."""
    return _session_naming.naming_prefix(
        _config.resolve_project_prefix(repo_root), _session_naming.resolve_host_alias()
    )


def _own_name_relabel(repo_root: Path, old: str, new: str) -> tuple[str, str] | None:
    """``(first name, new label)`` when NEW only relabels OLD and keeps its first name; else None.

    Such a rename goes through the name registry like ``--to-name``, so the row OLD holds
    is retitled rather than refused as a hand-typed first name.
    """
    from . import migrate_names

    try:
        stem = _migration_stem(repo_root)
    except (_session_naming.HostAliasError, _config.ProjectPrefixError):
        return None
    before, after = migrate_names.split_title(old, stem), migrate_names.split_title(new, stem)
    if before is None or after is None or after.stem != stem or not after.label:
        return None
    if before.tail != after.tail or not after.tail.isalpha() or before.label == after.label:
        return None
    return after.tail, after.label


def _migrate_progress(line: str) -> None:
    """One progress line of a slow ``ai migrate-session`` step, on stderr at default verbosity."""
    _out.emit(Tag.MIGRATE, "migrate", line, err=True)


def _migrate_session_for_names(repo_root: Path, old: str, new: str, **kwargs):
    from .session_migrate import migrate_session

    if kwargs.get("regenerate_script") is None:
        kwargs["regenerate_script"] = _engine_command._engine_script_from_meta
    kwargs.setdefault("progress", _migrate_progress)
    return migrate_session(repo_root, old, new, **kwargs)


def _complete_migration_for_names(registry, old: str, machine: str) -> bool:
    from . import name_registry as _names

    return _names.complete_migration(registry, old, machine)


def _names_registry_or_exit(*, read_only: bool = False):
    from . import name_commands

    return name_commands.open_registry(read_only=read_only)


def _migrate_one_to_name(
    repo_root: Path,
    old: str,
    name: str | None,
    *,
    max_length: int | None,
    dry_run: bool,
    yes: bool = False,
    label: str | None = None,
) -> int:
    """``ai migrate-session OLD --to-name [NAME]``: reserve, rename, complete; 0 on success.

    ``label`` replaces OLD's label in the new title, for a session keeping its first name.
    """
    from . import migrate_names, session_clients
    from . import name_registry as _names
    from . import session_title as _session_title
    from .session_adopt import AdoptionError
    from .session_migrate import PartialMigrationError

    try:
        registry = _names_registry_or_exit(read_only=True)
    except SystemExit:
        _print_migration_refusal("name registry unavailable; see error above")
        return 2
    try:
        stem = _migration_stem(repo_root)
        host = _session_naming.host_id()
        parts = migrate_names.split_title(old, stem)
        slot = _names.Slot(
            repo=repo_root.name,
            repo_alias=stem.rsplit("-", 1)[0],
            host_alias=stem.rsplit("-", 1)[-1],
            label=parts.label if parts else None,
            machine=host,
            client="claude-code",
        )
        # Preview the current holds too: a cached list can omit a confusable name
        # that the writing run would fetch and refuse before reserving anything.
        snapshot = registry.snapshot()
        notes: list[str] = []
        if dry_run:
            snapshot, notes = _names.dry_run_snapshot(registry, snapshot)
        own = snapshot.rows.get(old.rsplit("-", 1)[-1])
        if own and own.get("title") == old and _session_naming.machine_identity(host).holds(own):
            slot = replace(slot, label=own.get("label"))
        if label is not None:
            slot = replace(slot, label=label)
        migrate_names.bounded_max_length(max_length, snapshot.policy)
    except (_session_naming.HostAliasError, _config.ProjectPrefixError, _names.RegistryError) as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        _print_migration_refusal(str(exc))
        return 2
    except ValueError as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        _print_migration_refusal(str(exc))
        return 2
    adapters = session_clients.all_adapters()
    name = name.lower() if name else None
    try:
        pending = snapshot.migrations.get(old)
        if pending and _session_naming.machine_identity(host).holds(pending):
            new = str(pending["new_title"])
            if name and new != slot.title_for(name):
                raise AdoptionError(f"{old} already has a migration to {new}; refusing a different target")
            run = functools.partial(_migrate_session_for_names, repo_root, old, new, new_is_reserved=True)
            result = run(dry_run=True, pair_recorded=True)
            if not dry_run:
                if not yes and not _out.confirm(Tag.MIGRATE, "migrate", f"Finish migrating {old} to {new}?"):
                    return 2
                result = run(dry_run=False, pair_recorded=True, preview=result if yes else None)
            if result.failed:
                if not dry_run:
                    try:
                        _names.mark_migration_incomplete(
                            registry, old, host, migrate_names.artifacts_under(new, repo_root, adapters)
                        )
                    except _names.RegistryError as exc:
                        result.warnings.append(f"name registry FAILED to record incomplete migration: {exc}")
                result.parts["name registry"] = "failed: migration remains incomplete"
                _print_migration(result)
                return 1
            if not dry_run:
                try:
                    _complete_migration_for_names(registry, old, host)
                except _names.RegistryError as exc:
                    result.warnings.append(f"name registry completion FAILED: {exc}; repeat the same command")
                    result.parts["name registry"] = "failed: completion was not published"
                    _print_migration(result)
                    return 1
            result.parts["name registry"] = (
                "done earlier" if pending.get("status") == "complete" else "would do" if dry_run else "done now"
            )
            _print_migration(result)
            return 1 if result.references_left else 0
        reserved_names = _session_title.resolve_reserved_names()
        words = _names.common_words(snapshot.policy) if name or snapshot.manual else frozenset()
        if name:
            verdict, reason = _names.check_hand_chosen(snapshot, name, slot, words, session=old)
            if verdict not in ("ok", "spare"):
                if verdict == "unknown":
                    reason += f"; add it with `ai add-name {name}` first"
                raise AdoptionError(reason)
            planned = name
        else:
            request, _warnings = _names.pick_request(
                registry,
                snapshot,
                slot,
                max_length=max_length,
                words=words,
                session=old,
                reserved_names=reserved_names,
            )
            planned = _session_naming.pick_name(request).name
        preview = _migrate_session_for_names(
            repo_root, old, slot.title_for(planned), dry_run=True, new_is_reserved=True
        )
        if dry_run:
            for note in notes:
                _out.emit(Tag.MIGRATE, "migrate", f"dry run: {note}")
            _out.emit(
                Tag.MIGRATE, "migrate", f"dry run: {old} would become {slot.title_for(planned)}; nothing was reserved"
            )
            preview.parts["name registry"] = "would do"
            _print_migration(preview)
            return 1 if preview.failed else 0
        if not yes:
            _print_migration(preview)
            if not _out.confirm(Tag.MIGRATE, "migrate", f"Migrate {old} to {slot.title_for(planned)}?"):
                return 2
        done = migrate_names.migrate_to_name(
            registry,
            repo_root,
            old,
            slot,
            name=name,
            max_length=max_length,
            words=words,
            adapters=adapters,
            migrate=_migrate_session_for_names,
            complete=_complete_migration_for_names,
            reserved_names=reserved_names,
        )
    except PartialMigrationError as exc:
        _out.error(Tag.MIGRATE, "migrate", str(exc))
        _print_migration_refusal(str(exc), partial=True)
        return 1
    except (AdoptionError, RuntimeError, _session_naming.NamePoolExhaustedError, _session_title.TitleError) as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        _print_migration_refusal(str(exc))
        return 2
    if done.result is not None:
        done.result.parts["name registry"] = (
            "failed: migration remains incomplete" if done.result.failed else "done now"
        )
        _print_migration(done.result)
    _out.emit(Tag.MIGRATE, "migrate", f"migrated {old} to {done.new}")
    return 1 if done.result is not None and (done.result.failed or done.result.references_left) else 0


def _migrate_all_to_names(
    repo_root: Path, *, write: bool, dry_run: bool, max_length: int | None, over_limit: bool
) -> int:
    """``ai migrate-session --all --to-names [-y]``: list, then migrate every stopped session to a name."""
    from . import migrate_names, session_clients
    from . import name_list as _name_list
    from . import name_registry as _names
    from . import session_title as _session_title
    from .session_adopt import AdoptionError

    registry = _names_registry_or_exit()
    adapters = session_clients.all_adapters()
    try:
        stem = _migration_stem(repo_root)
        host = _session_naming.host_id()
        snapshot = registry.snapshot()
        notes: list[str] = []
        if dry_run:
            snapshot, notes = _names.dry_run_snapshot(registry, snapshot)
        high = migrate_names.bounded_max_length(max_length, snapshot.policy)
    except (_session_naming.HostAliasError, _config.ProjectPrefixError, _names.RegistryError) as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        return 1
    except ValueError as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        return 2
    if over_limit:
        limit = _name_list.limits(snapshot.policy)[1]
        here = _session_naming.machine_identity(host)
        over = {
            row["title"]
            for row in snapshot.rows.values()
            if row["kind"] == "session"
            and here.holds(row)
            and len(row["token"]) > limit
            and row.get("repo") == repo_root.name
        }
        found = migrate_names.inventory(repo_root, stem, adapters=adapters, select=lambda title: title in over)
        for title in sorted(over - {entry.title for entry in found.items}):
            found.items.append(
                migrate_names.InventoryItem(title=title, kinds=["registry row"], running=False, worktree=None)
            )
    else:
        found = migrate_names.inventory(repo_root, stem, adapters=adapters)
    for problem in found.blocking:
        _out.error(Tag.MIGRATE, "migrate", f"cannot inventory: {problem}")
    if found.blocking:
        return 1
    lines = []
    for entry in found.items:
        state = "running" if entry.running else ("stopped" if entry.worktree else "transcript only")
        lines.append(f"  {entry.title}  [{state}; {', '.join(entry.kinds)}]")
    _out.emit(
        Tag.MIGRATE,
        "migrate",
        "\n".join([f"{len(found.items)} session(s) to name in {repo_root}:", *lines])
        if lines
        else f"no index-named session in {repo_root}",
    )
    for note in notes:
        _out.emit(Tag.MIGRATE, "migrate", f"dry run: {note}")
    if not write:
        _out.emit(Tag.MIGRATE, "migrate", "nothing was written; run again with -y to migrate the stopped ones")
        return 0
    try:
        reserved_names = _session_title.resolve_reserved_names()
    except _session_title.TitleError as exc:
        _out.error(Tag.MIGRATE, "migrate", str(exc))
        return 2
    refused = 0
    for entry in found.items:
        if entry.running:
            refused += 1
            _out.error(Tag.MIGRATE, "migrate", f"{entry.title} is running; exit it and run again")
            continue
        parts = migrate_names.split_title(entry.title, stem)
        client = entry.records[0].client if entry.records else "claude-code"
        slot = _names.Slot(
            repo=repo_root.name,
            repo_alias=stem.rsplit("-", 1)[0],
            host_alias=stem.rsplit("-", 1)[-1],
            label=parts.label if parts else None,
            machine=host,
            client=client,
            worktree=entry.worktree is not None,
        )
        try:
            if entry.worktree is not None:
                done = migrate_names.migrate_to_name(
                    registry,
                    repo_root,
                    entry.title,
                    slot,
                    name=None,
                    max_length=high,
                    words=frozenset(),
                    adapters=adapters,
                    migrate=_migrate_session_for_names,
                    complete=_complete_migration_for_names,
                    reserved_names=reserved_names,
                )
            else:
                done = migrate_names.migrate_transcript_only(
                    registry, entry, slot, max_length=high, words=frozenset(), reserved_names=reserved_names
                )
        except (
            AdoptionError,
            RuntimeError,
            _session_naming.NamePoolExhaustedError,
            _session_title.TitleError,
        ) as exc:
            refused += 1
            _out.error(Tag.MIGRATE, "migrate", f"{entry.title}: {exc}")
            continue
        if done.result is not None:
            _print_migration(done.result)
            if done.result.failed or done.result.references_left:
                refused += 1
        _out.emit(Tag.MIGRATE, "migrate", f"migrated {entry.title} to {done.new}")
    return 1 if refused else 0


#: Seconds the installed ``ai`` may take to answer the migration-format probe or to update itself.
_INSTALLED_PROBE_TIMEOUT_SECONDS = 60
_INSTALLED_UPDATE_TIMEOUT_SECONDS = 15 * 60
_INSTALLED_UPDATE_COMMAND = "ai update --force"


def _installed_migration_format() -> tuple[str | None, int | None]:
    """The ``ai`` on ``PATH``, which a session wrapper runs, and the migration format it reads.

    A build from before ``ai internal get-migration-format`` answers "unknown action", which
    reads as format 0. The format is ``None`` when the probe cannot tell: no ``ai`` on
    ``PATH``, a timeout, or any other failure.
    """
    ai_bin = shutil.which("ai")
    if ai_bin is None:
        return None, None
    try:
        done = subprocess.run(
            [ai_bin, "internal", "get-migration-format"],
            capture_output=True,
            text=True,
            timeout=_INSTALLED_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ai_bin, None
    answer = done.stdout.strip()
    if done.returncode == 0 and answer.isdigit():
        return ai_bin, int(answer)
    if "unknown action: get-migration-format" in done.stderr:
        return ai_bin, 0
    return ai_bin, None


def _require_current_installed_build(*, dry_run: bool, accepting_hold: bool = False) -> None:
    """Update an installed ``ai`` that cannot read the required format, or exit 2 before writing.

    The migrated session relaunches under the installed build, so one that predates a step
    this migration writes reads stale state. A dry run only names the skew.
    """
    from .session_migrate import BASE_MIGRATION_FORMAT, MIGRATION_FORMAT

    required = MIGRATION_FORMAT if accepting_hold else BASE_MIGRATION_FORMAT
    ai_bin, found = _installed_migration_format()
    if found is not None and found >= required:
        return
    if found is None:
        what = f"could not read the migration format of the installed `ai` ({ai_bin or 'none on PATH'})"
    else:
        what = (
            f"the installed `ai` ({ai_bin}) reads migration format {found}, "
            f"older than format {required} this migration writes"
        )
    if dry_run:
        _out.emit(
            Tag.MIGRATE, "migrate", f"dry run: {what}; a real run updates it first (`{_INSTALLED_UPDATE_COMMAND}`)"
        )
        return
    if ai_bin is not None and found is not None:
        _out.emit(Tag.MIGRATE, "migrate", f"{what}; updating it with `{_INSTALLED_UPDATE_COMMAND}`")
        project_path = _self_update._find_aicli_project_path(_config.load_config())
        try:
            updated = subprocess.run(
                [ai_bin, "update", "--force", "--quiet"],
                cwd=project_path,
                capture_output=True,
                text=True,
                timeout=_INSTALLED_UPDATE_TIMEOUT_SECONDS,
                check=False,
                env=_out.record_relay_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            what = f"{what}; the update did not run: {exc}"
        else:
            ai_bin, found = _installed_migration_format()
            if updated.returncode == 0 and found is not None and found >= required:
                _out.emit(Tag.MIGRATE, "migrate", f"updated the installed `ai` to migration format {found}")
                return
            said = (updated.stderr or updated.stdout).strip().splitlines()[-1:]
            what = (
                f"{what}; the update exited {updated.returncode}"
                + (f" ({said[0]})" if said else "")
                + f" and the installed build reads format {found}"
            )
    reason = (
        f"{what}. The migrated session relaunches under that build; run `{_INSTALLED_UPDATE_COMMAND}` "
        "and repeat this command"
    )
    _out.error(Tag.MIGRATE, "migrate", reason)
    _print_migration_refusal(reason)
    sys.exit(2)


def _first_name(title: str, repo_root: Path) -> str | None:
    """The first name ending ``title`` (``ivy`` in ``myrepo-box-ivy``), read under the repo's stem."""
    from . import migrate_names

    try:
        parts = migrate_names.split_title(title, _migration_stem(repo_root))
    except (_session_naming.HostAliasError, _config.ProjectPrefixError):
        return None
    return parts.tail if parts else None


def _names_pair(name: str, pair: tuple[str, str, Path]) -> bool:
    """Whether ``name`` is the recorded pair's OLD, its NEW or the first name of its NEW."""
    return name in pair[:2] or name == _first_name(pair[1], pair[2])


def _resolve_finish(old: str, new: str, to_name: str | None, repo: Path | None) -> tuple[str, str, Path | None]:
    """The recorded ``(old, new, repo)`` a ``--finish`` given one name, or both, refers to.

    One name matches a pair this host's ledger records when it is the pair's OLD, its NEW
    or the first name of its NEW; ``-t NAME`` and a positional name must both match. When
    several recorded pairs match, already-verified pairs are skipped if exactly one
    unfinished pair remains. Both names given positionally keep the cwd's repo when the
    ledger does not record them, so a migration from before the ledger still finishes.
    ``-r`` always wins over the record's repo. Zero or several unresolved matches exit 2
    with what was searched.
    """
    from .session_migrate import MIGRATION_LEDGER, recorded_migrations
    from .session_migrate_status import finish_state

    state = _config.get_xdg_state_home()
    pairs = recorded_migrations(state)
    if old and new:
        hits = [pair for pair in pairs if pair[:2] == (old, new)]
        return old, new, repo or (hits[-1][2] if hits else None)
    names = [name for name in (old, to_name) if name]
    hits = [pair for pair in pairs if all(_names_pair(name, pair) for name in names)]
    if len(hits) == 1:
        return hits[0][0], hits[0][1], repo or hits[0][2]
    searched = " and ".join(names)
    ledger = state / MIGRATION_LEDGER
    if not hits:
        reason = f"no migration this host records matches {searched} (OLD, NEW or NEW's first name in {ledger})"
        _out.error(Tag.MIGRATE, "migrate", reason)
        _print_migration_refusal(reason)
        sys.exit(2)
    unfinished = [pair for pair in hits if finish_state(pair[0], pair[1], state) != "verified"]
    if len(unfinished) == 1:
        skipped = len(hits) - 1
        picked = unfinished[0]
        noun = "match" if skipped == 1 else "matches"
        _out.emit(
            Tag.MIGRATE,
            "migrate",
            f"{searched} matches {len(hits)} recorded migrations; skipping {skipped} finished {noun} and "
            f"finishing {picked[0]} -> {picked[1]}",
        )
        return picked[0], picked[1], repo or picked[2]
    ambiguous = unfinished if len(unfinished) > 1 else hits
    lines = [f"{searched} matches {len(ambiguous)} recorded migrations in {ledger}; run the one you mean:"]
    lines += [f"  ai migrate-session {o} {n} --finish -r {r}" for o, n, r in ambiguous]
    _out.error(Tag.MIGRATE, "migrate", "\n".join(lines))
    _print_migration_refusal(f"{searched} names more than one recorded migration")
    sys.exit(2)


_STATUS_HEADER = "old | new | repo | state | parts left | finish with"


def _recorded_pairs(names: list[str]) -> list[tuple[str, str, Path]] | None:
    """Each pair this host records, narrowed to those every one of ``names`` matches; ``None`` after an error."""
    from .session_migrate import MIGRATION_LEDGER, recorded_migrations

    pairs = recorded_migrations()
    if names:
        pairs = [pair for pair in pairs if all(_names_pair(name, pair) for name in names)]
        if not pairs:
            searched = " and ".join(names)
            _out.error(
                Tag.MIGRATE,
                "migrate",
                f"no migration this host records matches {searched} (OLD, NEW or NEW's first name in "
                f"{_config.get_xdg_state_home() / MIGRATION_LEDGER})",
            )
            return None
    return pairs


def _replan_recorded(old: str, new: str, repo: Path) -> tuple[dict[str, str], str, bool]:
    """``(parts left, live refusal or "", whether the plan ran)`` for one recorded pair, read-only."""
    from .session_migrate_status import judge_pair

    return judge_pair(repo, old, new, progress=_migrate_progress)


def _migration_row(old: str, new: str, repo: Path, state: str, left: dict[str, str]) -> str:
    from .session_migrate import MIGRATION_LEDGER
    from .session_migrate_status import finish_command, moved_on

    if not left and state == "complete":
        onward = moved_on(new, repo, _config.get_xdg_state_home())
        note = (
            f"- (slot moved on to {onward[0]} ({onward[1]}), per {_config.get_xdg_state_home() / MIGRATION_LEDGER})"
            if onward
            else "-"
        )
        return f"{old} | {new} | {repo} | complete | {note} | -"
    parts = "; ".join(f"{part} ({status})" for part, status in left.items()) or "-"
    return f"{old} | {new} | {repo} | {state} | {parts} | {finish_command(old, new, repo)}"


def _migration_status(names: list[str], *, every: bool) -> int:
    """``ai migrate-session -s/--status [NAME]``: each recorded pair, re-planned read-only; 1 if any is partial.

    Without ``every`` a verified pair is listed only if it recorded a kept-hold acceptance.
    """
    from .session_migrate import MIGRATION_LEDGER, kept_hold_acceptances
    from .session_migrate_status import finish_state

    state = _config.get_xdg_state_home()
    pairs = _recorded_pairs(names)
    if pairs is None:
        return 2
    listed = [
        (old, new, repo)
        for old, new, repo in pairs
        if every or finish_state(old, new, state) != "verified" or kept_hold_acceptances(state, old, new, repo)
    ]
    if not listed:
        _out.emit(
            Tag.MIGRATE,
            "migrate",
            f"{len(pairs)} recorded migration(s), each verified finished; -a/--all re-plans them too"
            if pairs
            else f"no migration recorded in {state / MIGRATION_LEDGER}",
        )
        return 0
    partial = 0
    _out.emit(Tag.MIGRATE, "migrate", _STATUS_HEADER)
    for old, new, repo in listed:
        left, _live, _planned = _replan_recorded(old, new, repo)
        partial += bool(left)
        _out.emit(Tag.MIGRATE, "migrate", _migration_row(old, new, repo, "partial" if left else "complete", left))
    return 1 if partial else 0


def _finish_all_recorded(*, dry_run: bool, yes: bool) -> int:
    """``ai migrate-session --finish -a/--all``: finish every stopped partial migration this host records.

    Every recorded pair is re-planned read-only, a verified ``finished`` row or not. A partial
    pair whose sessions are stopped is finished through :func:`finish_session`'s writing run,
    then re-planned again for its row. A live pair, or one that cannot be planned, is skipped
    and named. One summary row per pair; 1 if any pair is left partial or skipped.
    """
    from .session_adopt import AdoptionError, LiveSessionError
    from .session_migrate import MIGRATION_LEDGER, _one_line, finish_session

    pairs = _recorded_pairs([]) or []
    if not pairs:
        _out.emit(Tag.MIGRATE, "migrate", f"no migration recorded in {_config.get_xdg_state_home() / MIGRATION_LEDGER}")
        return 0
    rows: dict[tuple[str, str, Path], tuple[str, dict[str, str]]] = {}
    for old, new, repo in pairs:
        left, live, planned = _replan_recorded(old, new, repo)
        if not left:
            rows[(old, new, repo)] = ("complete", left)
        elif not planned:
            rows[(old, new, repo)] = ("skipped: could not plan", left)
        elif live:
            rows[(old, new, repo)] = (f"skipped: live ({_one_line(live)})", left)
        else:
            rows[(old, new, repo)] = ("would finish", left)
    todo = [pair for pair, (state, _left) in rows.items() if state == "would finish"]

    def _summary() -> int:
        _out.emit(Tag.MIGRATE, "migrate", _STATUS_HEADER)
        for (old, new, repo), (state, left) in rows.items():
            _out.emit(Tag.MIGRATE, "migrate", _migration_row(old, new, repo, state, left))
        return 1 if any(state != "complete" for state, _left in rows.values()) else 0

    if not todo or dry_run:
        if todo:
            _require_current_installed_build(dry_run=True)
            _out.emit(Tag.MIGRATE, "migrate", f"dry run: {len(todo)} migration(s) would be finished; nothing written")
        return _summary()
    _require_current_installed_build(dry_run=False)
    if not yes:
        _summary()
        if not _out.confirm(Tag.MIGRATE, "migrate", f"Finish {len(todo)} migration(s)?"):
            _out.emit(Tag.MIGRATE, "migrate", "Aborted.", err=True)
            return 1
    for old, new, repo in todo:
        try:
            result = finish_session(
                repo, old, new, regenerate_script=_engine_command._engine_script_from_meta, progress=_migrate_progress
            )
        except LiveSessionError as exc:
            left, _live, _planned = _replan_recorded(old, new, repo)
            rows[(old, new, repo)] = (f"skipped: live ({_one_line(str(exc))})", left)
            continue
        except (AdoptionError, RuntimeError) as exc:
            _out.error(Tag.MIGRATE, "migrate", f"{old} -> {new}: {exc}")
            rows[(old, new, repo)] = ("partial", {"migration": f"failed: {_one_line(str(exc))}"})
            continue
        _print_migration(result)
        left, _live, _planned = _replan_recorded(old, new, repo)
        state = "partial" if left else "finished with leftovers" if result.references_left else "complete"
        rows[(old, new, repo)] = (state, left)
    return _summary()


def _remote_ai_command(remote: dict, argv: list[str]) -> list[str]:
    """The ssh command that runs ``argv`` non-interactively under the ``remote`` machine's login shell."""
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", str(remote.get("port", 22))]
    if remote.get("identity_file"):
        ssh += ["-i", str(Path(remote["identity_file"]).expanduser())]
    ssh += [f"{remote.get('user', 'user')}@{remote['host']}"]
    shell = _remote_launch._resolve_remote_shell(ssh)
    return [*ssh, f"{shell} -l -c {shlex.quote(shlex.join(argv))}"]


def _remote_migration_status(names: list[str], *, every: bool) -> int:
    """``ai migrate-session -s -R``: the same status on the default remote machine, its output relayed."""
    try:
        remote = _config.get_remote_machine(_config.load_config())
    except _config.RemoteMachineError as exc:
        _out.error(Tag.MIGRATE, "migrate", str(exc))
        return 2
    if not remote.get("host"):
        _out.error(Tag.MIGRATE, "migrate", "-R/--remote needs a remote machine; none is configured")
        return 2
    argv = ["ai", "migrate-session", "--status", *names, *(["--all"] if every else [])]
    try:
        done = subprocess.run(_remote_ai_command(remote, argv), capture_output=True, text=True, check=False)
    except OSError as exc:
        _out.error(Tag.MIGRATE, "migrate", f"could not start ssh to {remote['host']}: {exc}")
        return 2
    _out.relay(Tag.MIGRATE, "migrate", done.stdout, err=False)
    _out.relay(Tag.MIGRATE, "migrate", done.stderr, err=True)
    if done.returncode in (0, 1, 2):
        return done.returncode
    _out.error(
        Tag.MIGRATE, "migrate", f"`{shlex.join(argv)}` on {remote['host']} exited {done.returncode}; no status read"
    )
    return 2
