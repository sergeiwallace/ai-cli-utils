"""Migrate legacy session names and finish recorded migrations at launch."""

import contextlib
import functools
import os
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

from .. import config as _config
from .. import session as _session
from .. import session_naming as _session_naming
from ..launch_reporter import LaunchReporter
from . import engine_command as _engine_command
from . import identity as _session_identity


class PartialMigrationRefusal(SystemExit):
    """A launch refused before it started anything, because a recorded migration to its name is partial."""

    def __init__(self, reason: str) -> None:
        super().__init__(1)
        self.reason = reason


def _partial_migration_way_back(
    engine: str, ai_name: str, *, replay_session: str | None = None, is_remote: bool = False
) -> str:
    """The command that starts ``ai_name`` past a partial migration, which every refusal names first.

    A migration left partial most often belongs to a session that already moved and only
    carries a leftover; the session is still usable, often to fix that leftover itself. A
    recipe replay names its detached relaunch and the interactive launch; the remote side of
    ``-R`` names the ``-R`` launch, since a local ``-P`` launch would start a session on the
    launching machine instead.
    """
    flag = _session_identity.ALLOW_PARTIAL_MIGRATION_OPTS[0]
    if replay_session:
        return f"`ai sessions relaunch {replay_session} {flag}` (detached) or `ai {engine} {ai_name} {flag}`"
    if is_remote:
        return (
            f"`ai {engine} {ai_name} -R {flag}` from the machine you launched from "
            "(add -m ALIAS when this host is not its default remote machine)"
        )
    return f"`ai {engine} {ai_name} {flag}`"


def _finish_recorded_migrations(
    ai_name: str,
    reporter: LaunchReporter,
    *,
    engine: str,
    allow_partial: bool = False,
    replay_session: str | None = None,
    is_remote: bool = False,
    attaching_live: Callable[[], bool] = lambda: False,
) -> None:
    """Refuse the launch of ``ai_name`` while any migration to it this host recorded is partial.

    Each recorded pair whose NEW is ``ai_name`` is judged once, by its latest ledger row. A
    pair whose row is a verified ``finished`` is trusted unless it depends on an accepted
    kept hold, which is re-checked read-only before launch. A pair
    with no ``finished`` row is finished here, since the launch is the one moment the new
    session may have stopped, and that finish's own re-plan is the verdict. An unverified
    ``finished`` pair is also finished if its slot exists and the launch is starting NEW.
    Otherwise that pair is checked read-only. A finish that
    refuses, raises or leaves any part refuses the launch with the parts left. The refusal
    names first the launch that starts the session anyway with ``-P/--allow-partial-migration``
    (:func:`_partial_migration_way_back`: ``replay_session`` names a recipe replay's relaunch,
    ``is_remote`` the ``-R`` launch), then the ``--finish`` command. With ``allow_partial`` the
    session starts and the parts left go into the launch log.

    A pending pair's finish still runs when ``ai_name`` is already live: it does every step
    except the ones that write the running session's own files, which it defers. A pair whose
    only parts left are those deferred ones never refuses the launch; it warns the first time
    and prints a progress line after that (:func:`_report_deferral`). When ``attaching_live()``
    says the launch attaches to an ``ai_name`` already running (asked once, and only for a pair
    not verified), any other part left is one warning naming the ``--finish`` command to run
    once the session exits, never a refusal. A pair whose only parts left are the Beads re-key
    (an unreadable store, a failed publish) never refuses either: it warns with the
    ``--beads-only`` command, which runs while the session is live. A ledger row in a format newer
    than this build reads refuses the launch, override or not. Every refusal raises
    :class:`PartialMigrationRefusal`. Each pair, and each slow step of its finish or
    re-plan, prints a line as it starts and ends.
    """
    from ..session_migrate import (
        MIGRATION_FORMAT,
        finish_session,
        kept_hold_acceptances,
        noted_deferral,
        pending_finishes,
    )
    from ..session_migrate_status import (
        deferred_only,
        finish_command,
        finish_state,
        judge_pair,
        left_after,
        newest_format,
        recorded_pairs,
        rekey_command,
        rekey_only,
    )

    def progress(line: str) -> None:
        reporter.phase("migrate").outcome(line)

    state = _config.get_xdg_state_home()
    newest = newest_format(ai_name, state)
    if newest > MIGRATION_FORMAT:
        reason = (
            f"the migration ledger records {ai_name} in format {newest}, newer than format "
            f"{MIGRATION_FORMAT} this ai reads; run `ai update --force`, then launch again"
        )
        reporter.error("migrate", f"refusing to launch {ai_name}: {reason}")
        raise PartialMigrationRefusal(reason)
    pending = dict(pending_finishes(ai_name, state))
    partial: list[tuple[str, Path, dict[str, str]]] = []
    live: bool | None = None
    for old, repo in recorded_pairs(ai_name, state):
        pair = f"migration {old} -> {ai_name}"
        verified = finish_state(old, ai_name, state) == "verified"
        if verified and not kept_hold_acceptances(state, old, ai_name, repo):
            progress(f"{pair}: verified finished earlier, not re-planned (re-check: `ai migrate-session -s -a`)")
            continue
        if live is None:
            live = attaching_live()
        if verified or (old not in pending and (live or not (repo / ".worktrees" / ai_name).is_dir())):
            reason = "checking accepted kept holds" if verified else "not verified"
            progress(f"{pair}: re-planning read-only ({reason})")
            left, _live, _planned = judge_pair(
                repo, old, ai_name, regenerate_script=_engine_command._engine_script_from_meta, progress=progress
            )
        else:
            progress(f"{pair}: finishing")
            noted = noted_deferral(old, ai_name, state)
            try:
                result = finish_session(
                    repo, old, ai_name, regenerate_script=_engine_command._engine_script_from_meta, progress=progress
                )
            except Exception as exc:  # a finish that raises is a part left, never a launch
                left = {"migration": f"failed: {' '.join(str(exc).split()) or type(exc).__name__}"}
            else:
                for move in result.moves:
                    reporter.detail("migrate", move.describe())
                left = left_after(result)
                if not left:
                    reporter.phase("migrate").outcome(f"finished the migration {old} -> {ai_name}")
                elif deferred_only(left):
                    # Only the parts writing the running NEW's own files are left: they wait for it to stop.
                    _report_deferral(reporter, old, ai_name, repo, sorted(left), noted)
                    left = {}
                for straggler in result.references_left:
                    reporter.warning("migrate", f"migration {old} -> {ai_name}: reference left: {straggler}")
        if rekey_only(left):
            named = "; ".join(f"{part} ({status})" for part, status in left.items())
            reporter.warning(
                "migrate",
                f"migration {old} -> {ai_name}: only the Beads re-key is left ({named}); launching anyway, "
                f"since it runs while {ai_name} is live: `{rekey_command(old, ai_name, repo)}`",
            )
            left = {}
        if left:
            partial.append((old, repo, left))
    way_back = _partial_migration_way_back(engine, ai_name, replay_session=replay_session, is_remote=is_remote)
    where = " on this host" if is_remote and not replay_session else ""
    for old, repo, left in partial:
        named = "; ".join(f"{part} ({status})" for part, status in left.items())
        if allow_partial:
            reporter.warning(
                "migrate",
                f"launching {ai_name} with the migration {old} -> {ai_name} partial "
                f"({_session_identity.ALLOW_PARTIAL_MIGRATION_OPTS[1]}); parts left: {named}",
            )
            continue
        if live:
            reporter.warning(
                "migrate",
                f"attaching to the running {ai_name} with the migration {old} -> {ai_name} partial; "
                f"parts left: {named}; once {ai_name} exits, finish it with `{finish_command(old, ai_name, repo)}`",
            )
            continue
        reporter.error(
            "migrate",
            f"refusing to launch {ai_name}: the migration {old} -> {ai_name} is partial; parts left: {named}; "
            f"to use {ai_name} now, start it with {way_back} "
            f"({'/'.join(_session_identity.ALLOW_PARTIAL_MIGRATION_OPTS)}), "
            f"which records the parts left in its launch log; or finish the migration{where} with "
            f"`{finish_command(old, ai_name, repo)}`, then launch again",
        )
    if partial and not (allow_partial or live):
        raise PartialMigrationRefusal(
            f"to use {ai_name} now, start it with {way_back}; or finish{where}: "
            + "; ".join(
                f"migration {old} -> {ai_name} partial, run `{finish_command(old, ai_name, repo)}`"
                for old, repo, _left in partial
            )
        )


def _report_deferral(
    reporter: LaunchReporter, old: str, ai_name: str, repo: Path, parts: list[str], noted: list[str] | None
) -> None:
    """Warn once that a finish deferred ``parts`` while ``ai_name`` runs; later, only a progress line."""
    from ..session_migrate_status import deferral_report

    first, line = deferral_report(old, ai_name, repo, parts, noted)
    if first:
        reporter.warning("migrate", line)
    else:
        reporter.phase("migrate").outcome(line)


def _legacy_launch_name(repo_alias: str, name: str) -> str | None:
    """The explicit old-form slot named by ``name``, if it has a numeric index."""
    clean = _session._slot_name(name, repo_alias)
    if not clean.isdigit():
        return None
    return _session_naming.compose_session_name(repo_alias, clean)


def _migration_target_is_occupied(repo_root: Path, name: str) -> bool:
    """Whether ``name`` already belongs to an on-disk or live session."""
    from ..cc_migrate import cc_project_dir

    worktree = repo_root / ".worktrees" / name
    if os.path.lexists(worktree) or cc_project_dir(worktree, Path.home() / ".claude").exists():
        return True
    try:
        sessions = _session._tmux_session_names()
    except OSError:
        sessions = []
    return any(session in _session_migrate_variants(name) for session in sessions)


def _session_migrate_variants(name: str) -> set[str]:
    return {f"{engine}{remote}-{name}" for engine in ("c", "g", "p", "cx") for remote in ("", "-r")}


def _manual_migration(old: str, new: str, repo_root: Path) -> str:
    # POSIX quoting wraps a backslash path in single quotes, which a Windows shell does not unwrap.
    root = subprocess.list2cmdline([str(repo_root)]) if os.name == "nt" else shlex.quote(str(repo_root))
    return f"ai migrate-session {old} {new} -r {root}"


def _auto_migrate_legacy_launch(
    *,
    engine: str,
    name: str,
    session_id: str,
    ai_name: str,
    repo_alias: str,
    launch_naming: _session_naming.LaunchNaming,
    config: dict,
    interactive: bool,
    replay: bool,
    is_remote: bool,
    reporter: LaunchReporter,
) -> tuple[str, str]:
    """Migrate one stopped old-form slot reached by a fresh interactive launch."""
    if engine != "c" or replay or not interactive:
        return session_id, ai_name
    old = _legacy_launch_name(repo_alias, name)
    if old is None:
        return session_id, ai_name
    settings = _config.read_naming_config(config)
    try:
        detected_repo = _session.detect_repo_root()
    except RuntimeError:
        return session_id, ai_name
    repo_root = Path(detected_repo or Path.cwd()).resolve()
    old_path = repo_root / ".worktrees" / old
    if not os.path.lexists(old_path):
        return session_id, ai_name
    host_alias = launch_naming.host_alias
    if not host_alias:
        with contextlib.suppress(_session_naming.HostAliasError):
            host_alias = _session_naming.resolve_host_alias()
    if not host_alias:
        reporter.warning(
            "migrate",
            f"kept legacy session {old}: no host alias resolves, so the alias-form target and manual "
            "`ai migrate-session OLD NEW` command are not yet known",
        )
        return session_id, ai_name
    suffix = old.removeprefix(f"{repo_alias.lower()}-")
    target_prefix = _session_naming.naming_prefix(repo_alias, host_alias)
    same_index = int(suffix.rsplit("-", 1)[-1])
    target = _session_naming.compose_session_name(target_prefix, same_index)
    from ..session_migrate import migrate_session, migration_recorded

    if migration_recorded(old, target):
        manual = _manual_migration(old, target, repo_root)
        reporter.warning(
            "migrate",
            f"kept legacy session {old}: {old} -> {target} is already recorded; finish with `{manual} --finish -y`",
        )
        if os.path.lexists(repo_root / ".worktrees" / target):
            return _session_identity._session_id(engine, target, is_remote), target
        return session_id, ai_name
    for candidate_index in range(same_index, same_index + 10_000):
        candidate = _session_naming.compose_session_name(target_prefix, candidate_index)
        if not _migration_target_is_occupied(repo_root, candidate):
            target = candidate
            break
    else:
        reporter.warning("migrate", f"kept legacy session {old}: no free alias slot was found")
        return session_id, ai_name
    manual = _manual_migration(old, target, repo_root)
    if not settings["alias_convention"]:
        reporter.warning(
            "migrate", f"kept legacy session {old}: naming.alias_convention = false; migrate manually with `{manual}`"
        )
        return session_id, ai_name
    if settings["legacy_convention"] == "off":
        reporter.warning(
            "migrate", f'kept legacy session {old}: naming.legacy_convention = "off"; migrate manually with `{manual}`'
        )
        return session_id, ai_name
    if not settings["auto_migrate"]:
        reporter.warning(
            "migrate", f"kept legacy session {old}: naming.auto_migrate = false; migrate manually with `{manual}`"
        )
        return session_id, ai_name
    if migration_recorded(old, target):
        reporter.warning(
            "migrate",
            f"kept legacy session {old}: {old} -> {target} is already recorded; finish with `{manual} --finish -y`",
        )
        return session_id, ai_name

    def progress(line: str) -> None:
        reporter.phase("migrate").outcome(line)

    run = functools.partial(
        migrate_session, repo_root, old, target, regenerate_script=_engine_command._engine_script_from_meta
    )
    try:
        plan = run(dry_run=True, progress=progress)
    except Exception as exc:
        reason = " ".join(str(exc).split()) or type(exc).__name__
        reporter.warning("migrate", f"kept legacy session {old}: {reason}; migrate manually with `{manual}`")
        return session_id, ai_name
    if plan.failed:
        reason = " ".join("; ".join([*plan.kept, *plan.warnings]).split())
        reporter.warning(
            "migrate", f"kept legacy session {old}: plan refused: {reason}; migrate manually with `{manual}`"
        )
        return session_id, ai_name
    try:
        result = run(preview=plan, progress=progress)
    except Exception as exc:
        reason = " ".join(str(exc).split()) or type(exc).__name__
        reporter.warning("migrate", f"automatic migration {old} -> {target} failed: {reason}; retry with `{manual}`")
        if os.path.lexists(repo_root / ".worktrees" / target):
            return _session_identity._session_id(engine, target, is_remote), target
        return session_id, ai_name
    if result.failed:
        reason = " ".join("; ".join([*result.kept, *result.warnings]).split())
        reporter.warning(
            "migrate",
            f"automatic migration {old} -> {target} was incomplete: {reason}; retry with `{manual} --finish -y`",
        )
    else:
        moved = (
            " (the same index was occupied)"
            if target != _session_naming.compose_session_name(target_prefix, same_index)
            else ""
        )
        reporter.phase("migrate").outcome(f"auto-migrated {old} -> {target}{moved}")
    return _session_identity._session_id(engine, target, is_remote), target


def _queue_migration_context(ai_name: str, session_id: str, reporter: LaunchReporter) -> None:
    """Queue any unannounced rename context without making launch depend on it."""
    from ..session_migrate import queue_migration_context

    try:
        queued, warnings = queue_migration_context(ai_name, session_id)
    except Exception as exc:
        reporter.warning("migrate", f"migration context for {ai_name} was not queued: {exc}")
        return
    if queued:
        reporter.detail("migrate", f"queued migration context for {ai_name}")
    for warning in warnings:
        reporter.warning("migrate", warning)
