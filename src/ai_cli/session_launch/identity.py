"""Resolve a launch's session name, resume target and reserved title."""

import contextlib
import json
import os
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NoReturn, TypeVar

import click
import portalocker

from .. import config as _config
from .. import firstmate as _firstmate
from .. import output as _out
from .. import session as _session
from .. import session_naming as _session_naming
from .. import session_registry as _session_registry
from ..launch_reporter import LaunchReporter
from ..output import Tag
from . import agy_once as _agy_once
from . import alias_guard as _alias_guard
from . import claude_resume as _claude_resume

#: The launch override for a partial migration. Per invocation only: never read from
#: config or the environment, and never written into a boot recipe.
ALLOW_PARTIAL_MIGRATION_OPTS = ("-P", "--allow-partial-migration")


PROBE_OPTS = ("-t", "--probe")


SPLIT_OPTS = ("-A", "--split")


TAKE_OVER_OPTS = ("-T", "--take-over")


@dataclass(frozen=True)
class _NamingRequest:
    """The launch flags that decide how a new session is named.

    ``session_names`` is True for ``-S/--session-names`` and False only for a probe,
    the one launch that still takes an index title.
    """

    custom: str | None = None
    with_name: bool = False
    no_name: bool = False
    session_names: bool | None = None
    allow_name: bool = False

    @property
    def label_flag(self) -> str | None:
        if self.with_name and self.no_name:
            raise click.UsageError("-w/--with-name and -u/--no-name cannot both be given")
        return "with" if self.with_name else "no" if self.no_name else None

    @classmethod
    def from_options(cls, options: dict) -> "_NamingRequest":
        return cls(
            custom=(options.pop("human_name", None) or None),
            with_name=options.pop("with_name", False),
            no_name=options.pop("no_name", False),
            session_names=True if options.pop("session_names", False) else None,
            allow_name=options.pop("allow_name", False),
        )


def _naming_cli_args(naming: _NamingRequest) -> list[str]:
    """The naming flags of ``naming`` as the remote allocator reads them."""
    args: list[str] = []
    if naming.custom:
        args += ["--name", naming.custom]
    if naming.with_name:
        args.append("--with-name")
    if naming.no_name:
        args.append("--no-name")
    if naming.allow_name:
        args.append("--allow-name")
    if naming.session_names is True:
        args.append("--session-names")
    return args


def _remote_launch_naming_args(naming: _NamingRequest) -> list[str]:
    """The naming flags of the launch the -R path runs on the remote host once it has allocated.

    The allocator has already reserved the title, so ``--name`` and the label flags are
    spent and are not repeated. ``--session-names`` is: without it a host with names off
    would refuse the reserved title as a new session. A ``--name`` launch is a named
    launch, so it carries ``--session-names`` there.
    """
    if naming.session_names is True or naming.custom:
        return ["--session-names"]
    return []


def _session_id(engine: str, title: str, is_remote: bool) -> str:
    return f"{engine}{'-r' if is_remote else ''}-{title}"


def _naming_exit(reporter: LaunchReporter, message: str, code: int) -> NoReturn:
    reporter.error("session", message)
    sys.exit(code)


def _resolve_session_identity(
    engine: str,
    naming_prefix: str,
    name: str,
    config: dict,
    *,
    is_remote: bool,
    use_tmux: bool,
    legacy_prefix: str | None,
    naming: _NamingRequest,
    repo: str,
    repo_alias: str,
    host_alias: str,
    worktree: bool,
    dry_run: bool,
    reporter: LaunchReporter,
    raise_prompt_exit: bool = False,
    firstmate: bool = False,
) -> tuple[str, str]:
    """``(tmux session, ai_name)`` for this launch.

    A new session never takes an index title: with human names resolved off (and no
    ``--name``), only an index slot that already exists is resolved, and a launch that
    would create one refuses, naming the setting that turned names off. An existing
    index slot uses the index resolver and honors migration records for that repository. Otherwise the
    title is composed by AC-DT-1 and its token is reserved in the name registry before
    anything else exists; a dry run plans the same title and reserves nothing.
    """
    from .. import name_commands, name_prompt, session_title
    from .. import name_registry as _names

    def index_names() -> tuple[str, str]:
        from ..session_migrate import recorded_migrations
        from ..session_migrate_status import moved_on, recorded_pairs

        clean = _session._slot_name(name, naming_prefix)
        explicit = _session._is_explicit_slot(clean)
        allocated = is_remote and name.startswith(f"{engine}-")
        repo_root = _config._find_project_dir(repo).resolve()
        if not is_remote and not repo_root.is_dir():
            with contextlib.suppress(RuntimeError):
                if root := _session.detect_repo_root():
                    repo_root = Path(root).resolve()
        state = _config.get_xdg_state_home()
        retired_names = {old for old, _, recorded_repo in recorded_migrations(state) if recorded_repo == repo_root}
        target = _session.build_session_name(
            engine,
            naming_prefix,
            name,
            config,
            is_remote=is_remote,
            use_tmux=use_tmux,
            legacy_prefix=legacy_prefix,
            retired_names=retired_names,
        )
        if explicit:
            typed_title = _session._session_slot_name(engine, name) if name.startswith(f"{engine}-") else name
            old = typed_title if typed_title in retired_names else target[1]
            onward = moved_on(old, repo_root, state) if old in retired_names else None
            if onward is not None:
                title = onward[0]
                _check_launch_title(engine, title, naming_prefix, reporter)
                reporter.phase("session").outcome(f"{old} migrated to {title}")
                prefix, _, slot = title.rpartition("-")
                existing = _session._resolve_explicit_tmux_slot(engine, prefix, slot) if use_tmux else None
                return existing or (_session_id(engine, title, is_remote), title)
            if old in retired_names and not (repo_root / ".worktrees" / old).is_dir():
                prefix, _, slot = old.rpartition("-")
                existing = _session._resolve_explicit_tmux_slot(engine, prefix, slot) if use_tmux else None
                if existing:
                    return existing
                _naming_exit(
                    reporter,
                    f"{old} has a migration record but no existing destination slot. "
                    f"Check it with `ai migrate-session -s -a {old}` before launching.",
                    1,
                )
        elif allocated:
            # The remote allocator can return the migrated title even in index naming mode.
            title = _session._session_slot_name(engine, name)
            if (repo_root / ".worktrees" / title).is_dir() and any(
                recorded_repo == repo_root for _, recorded_repo in recorded_pairs(title, state)
            ):
                _check_launch_title(engine, title, naming_prefix, reporter)
                return name, title
        _check_launch_title(engine, target[1], naming_prefix, reporter)
        return target

    def slot_held(slot: str) -> bool:
        """Whether a live session, a worktree, a session-registry record or a migration record holds this index slot."""
        from ..session_migrate import recorded_migrations

        prefixes = [naming_prefix]
        if legacy_prefix and legacy_prefix.casefold() != naming_prefix.casefold():
            prefixes.append(legacy_prefix)
        repo_root = _config._find_project_dir(repo).resolve()
        if not repo_root.is_dir():
            with contextlib.suppress(RuntimeError):
                if root := _session.detect_repo_root():
                    repo_root = Path(root).resolve()
        retired = {
            old
            for old, _, recorded_repo in recorded_migrations(_config.get_xdg_state_home())
            if recorded_repo == repo_root
        }
        recorded: set[str] = set()
        with contextlib.suppress(_session_registry.RegistryError, OSError):
            recorded = {
                str(record.get("name"))
                for record in _session_registry.load_registry()["sessions"]
                if isinstance(record, dict) and record.get("kind") == "local"
            }
        for prefix in prefixes:
            prefix_slot = _session._slot_name(name, prefix)
            title = f"{prefix.lower()}-{prefix_slot}"
            if title in retired or f"{engine}-{title}" in recorded or (repo_root / ".worktrees" / title).is_dir():
                return True
            try:
                if use_tmux and _session._resolve_explicit_tmux_slot(engine, prefix, prefix_slot):
                    return True
                if not use_tmux and _session._resolve_explicit_bare_slot(engine, prefix, prefix_slot):
                    return True
            except _session.SessionSlotAmbiguityError:
                return True
        return False

    _refuse_alias_names(
        engine, naming, _session._slot_name(name, naming_prefix), False, reporter, repo_alias, host_alias
    )
    try:
        flag = naming.label_flag
    except click.UsageError as exc:
        _naming_exit(reporter, str(exc), 2)
    if naming.session_names is False and not naming.custom:
        return index_names()
    try:
        discovery = _names.discover()
    except _names.RegistryError as exc:
        _naming_exit(reporter, str(exc), 1)
    registry = discovery.registry
    host = _session_naming.host_id()
    policy_config = (
        _names.read_policy_file(registry.policy_file) if isinstance(registry, _names.FleetRegistry) else None
    )
    try:
        settings = session_title.resolve_settings(
            enabled_flag=naming.session_names,
            with_label_flag=None,
            policy_config=policy_config,
            host=host,
            policy_source=_names.policy_source(registry) if registry else "config/session-names.toml",
        )
        reserved_names = session_title.resolve_reserved_names()
    except session_title.TitleError as exc:
        _naming_exit(reporter, str(exc), 2)
    clean = _session._slot_name(name, naming_prefix)
    if not settings["enabled"].value and not naming.custom:
        existing = (is_remote and name.startswith(f"{engine}-")) or (
            _session._is_explicit_slot(clean) and (is_remote or slot_held(clean))
        )
        if not existing:
            _naming_exit(
                reporter,
                f"{settings['enabled'].layer} turns human session names off, and a new session takes a "
                f"first name, never an index. Turn them on there (enabled = true), or name this session "
                f"with `ai {engine} --name NAME`. An existing index session still reattaches by its title.",
                2,
            )
        return index_names()
    if registry is None:
        if naming.custom:
            _naming_exit(reporter, f"--name cannot be honoured: {discovery.reason}", 1)
        _naming_exit(
            reporter,
            f"{discovery.reason}. A new session takes a first name, never an index, and there is no name list "
            "to pick from: update that repository's checkout, then retry.",
            1,
        )
    snapshot = None
    if clean and not _session._is_explicit_slot(clean) and not naming.custom:
        snapshot = _read_launch_registry(registry, reporter)
    with reporter.phase("session", "reading the name registry") as read_phase:
        name_set = _names.known_names(registry)
        read_phase.outcome(f"name registry read, {len(name_set)} names")
    if snapshot is not None:
        name_set |= snapshot.available
        name_set |= {
            token for token, row in snapshot.rows.items() if isinstance(row, dict) and row.get("kind") != "label"
        }
    positional = session_title.classify_positional(clean, name_set)
    if snapshot is not None and positional.kind == "label":
        token = clean.rsplit("-", 1)[-1]
        row = snapshot.rows.get(token)
        title = _session_naming.launch_title(name)
        stored_title = row.get("title") if isinstance(row, dict) else None
        if stored_title == title or (not snapshot.fetched and title.startswith(f"{naming_prefix}-")):
            positional = session_title.Positional("title", clean, token)
    if positional.kind == "title" and not naming.custom:
        return _reattach_title(
            engine,
            naming_prefix,
            positional,
            snapshot,
            registry,
            host,
            repo_alias=repo_alias,
            is_remote=is_remote,
            use_tmux=use_tmux,
            reporter=reporter,
            firstmate=firstmate,
            dry_run=dry_run,
        )
    if is_remote and name.startswith(f"{engine}-") and snapshot is not None:
        title = _session._session_slot_name(engine, name)
        _check_reserved_client(snapshot, clean.rsplit("-", 1)[-1], engine, repo_alias.lower(), host, reporter)
        return name, title

    if positional.kind == "slot" and not naming.custom:
        if not is_remote and not slot_held(clean):
            _naming_exit(
                reporter,
                f"no session holds index {clean}, and a new session takes a first name, never an index. "
                f"Run `ai {engine}` for a picked first name or `ai {engine} --name NAME` for one you choose.",
                2,
            )
        return index_names()
    label = positional.value or None
    policy = "drop" if flag == "no" else "keep" if flag == "with" else str(settings["name_with_label"].value)
    try:
        if label:
            session_title.check_label(label, name_set)
        kind = session_title.compose_kind(label=label, custom=naming.custom, flag=flag, policy=policy)
    except session_title.TitleError as exc:
        _naming_exit(reporter, str(exc), 2)
    slot = _names.Slot(
        repo=repo,
        repo_alias=repo_alias.lower(),
        host_alias=host_alias,
        label=label,
        machine=host,
        client=session_title.CLIENTS.get(engine, engine),
        worktree=worktree,
    )
    try:
        limits = session_title.resolve_limits(registry)
        if limits.warning:
            reporter.warning("session", limits.warning)
        if kind == session_title.LABEL:
            return _reserve_label_title(
                engine,
                slot,
                label or "",
                registry,
                is_remote=is_remote,
                use_tmux=use_tmux,
                dry_run=dry_run,
                reporter=reporter,
                snapshot=snapshot,
            )
        if kind == session_title.CUSTOM:
            return _reserve_custom_title(
                engine,
                slot,
                naming.custom or "",
                registry,
                is_remote=is_remote,
                dry_run=dry_run,
                reporter=reporter,
                reserved_names=reserved_names,
                allow_name=naming.allow_name,
            )
        if not dry_run:
            name_commands.publish_pending(registry)
        return _reserve_picked_title(
            engine,
            slot,
            registry,
            is_remote=is_remote,
            dry_run=dry_run,
            reporter=reporter,
            reserved_names=reserved_names,
        )
    except name_prompt.PromptExit as exc:
        if raise_prompt_exit:
            raise
        _naming_exit(reporter, exc.message, exc.code)
    except (_names.NoNameListError, _names.PolicyUnknownError, _names.NameStatusError) as exc:
        _naming_exit(reporter, str(exc), 1)
    except _session_naming.NamePoolExhaustedError as exc:
        _naming_exit(reporter, str(exc), 1)
    except _names.SparesExhaustedError as exc:
        _naming_exit(reporter, str(exc), name_prompt.EXIT_UNREACHABLE)
    except _names.HandChosenRefusedError as exc:
        _naming_exit(reporter, str(exc), 2)
    except _names.RegistryError as exc:
        _naming_exit(reporter, str(exc), name_prompt.EXIT_UNREACHABLE)


def _title_held_here(
    snapshot, naming_prefix: str, positional, host: str, *, chief_slots: tuple[str, ...] = ()
) -> str | None:
    """The title this machine holds for a positional name in this repository, or None.

    A labelled title is ``{stem}-{label}-{name}``, so typing just the name composes
    ``{stem}-{name}`` and misses it. The name's row settles which title it is: one this
    machine holds under this repository's stem is the session the name refers to.
    """
    row = snapshot.rows.get(positional.name) or {}
    here = _session_naming.machine_identity(host)
    candidates = (
        (
            candidate
            for candidate in snapshot.rows.values()
            if isinstance(candidate, dict) and candidate.get("name") == positional.name
        )
        if chief_slots
        else (row,)
    )
    titles_here = {candidate.get("title") for candidate in candidates if here.holds(candidate)}
    for slot in chief_slots or (positional.value,):
        title = _session_naming.compose_session_name(naming_prefix, slot)
        if title in titles_here:
            return title
    held = row.get("title") or ""
    if (
        positional.value == positional.name
        and here.holds(row)
        and _session_naming.row_stem_is_this_repo(row, naming_prefix)
        and held.endswith(f"-{positional.name}")
    ):
        return held
    return None


def _held_title(engine: str, naming_prefix: str, clean: str, reporter: LaunchReporter, *, firstmate: bool):
    """``(title this machine holds for clean, positional)``; the title is None when no row here holds it.

    Raises :class:`ai_cli.name_registry.RegistryError` when the registry cannot be read:
    a resume must refuse on that, never read it as "nothing is held".
    """
    from .. import name_registry as _names
    from .. import session_title

    if _session._is_explicit_slot(clean):
        return None, None
    _alias_guard.refuse_alias_name(engine, clean, reporter)
    discovery = _names.discover()
    registry = discovery.registry
    if registry is None:
        _naming_exit(reporter, f"cannot establish ownership of {clean}: {discovery.reason}", 2)
    host = _session_naming.host_id()
    snapshot = _read_launch_registry(registry, reporter)
    positional = session_title.classify_positional(clean, _names.known_names(registry))
    token = clean.rsplit("-", 1)[-1]
    if snapshot.fetched and token not in snapshot.rows and positional.kind != "title":
        return None, positional
    row = _check_reserved_client(snapshot, token, engine, "", host, reporter)
    if row and row.get("kind") == "label":
        title = _session_naming.compose_session_name(naming_prefix, clean)
        if row["title"] == title and _session_naming.machine_identity(host).holds(row):
            return title, positional
    positional = session_title.Positional("title", clean, token)
    if row is not None:
        snapshot = replace(snapshot, rows={**snapshot.rows, token: row})
    chief_slots = _firstmate.named_slot_spellings(positional.value, token) if firstmate else ()
    return _title_held_here(snapshot, naming_prefix, positional, host, chief_slots=chief_slots), positional


@dataclass(frozen=True)
class _ResumeTarget:
    """What ``-r NAME`` reaches: a running tmux session to attach, or a stopped title to relaunch."""

    session: str = ""
    title: str = ""


def _session_evidence(engine: str, repo_root: "Path | None", title: str) -> str | None:
    """``title`` as its worktree is named on disk, or as its saved Claude Code transcript is titled.

    A registry row alone is not evidence: the allocator writes one seconds before the
    session exists, and a resume that trusted it relaunched a name minted for a typo.
    """
    if not title or repo_root is None:
        return None
    matches = _session._matching_worktrees(Path(repo_root) / _session.WORKTREE_DIR, title)
    if len(matches) > 1:
        joined = ", ".join(str(path) for path in matches)
        raise _session.SessionSlotAmbiguityError(f"ambiguous existing worktrees for {title}: {joined}")
    if matches:
        return matches[0].name
    if engine == "c" and _claude_resume._find_cc_session_candidates_by_title(Path(repo_root), title):
        return title
    if engine == "g":
        sessions_dir = _config.get_xdg_state_home() / "sessions"
        resolved_root = Path(repo_root).resolve()
        for prefix in ("g-", "g-r-"):
            record_path = sessions_dir / f"{prefix}{title}.agy.json"
            if not record_path.is_file():
                continue
            try:
                doc = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("cwd"), str):
                continue
            try:
                record_cwd = Path(doc["cwd"]).resolve()
            except (OSError, ValueError):
                continue
            if record_cwd == resolved_root or resolved_root in record_cwd.parents:
                return title
    return None


def _saved_agy_no_worktree_cwd(session_id: str, repo_root: "Path | None") -> "Path | None":
    """Return the saved non-worktree cwd for a stopped ``ai g`` slot launched with ``-W``."""
    if repo_root is None:
        return None
    record_path = _config.get_xdg_state_home() / "sessions" / f"{session_id}.agy.json"
    if not record_path.is_file():
        return None
    try:
        doc = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("slot") != session_id:
        return None
    raw_cwd = doc.get("cwd")
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return None
    saved_path = Path(raw_cwd)
    if not saved_path.is_absolute():
        return None
    try:
        saved_cwd = saved_path.resolve()
        resolved_root = Path(repo_root).resolve()
    except (OSError, ValueError):
        return None
    if not saved_cwd.is_dir():
        return None
    if saved_cwd == resolved_root:
        return saved_cwd
    if resolved_root in saved_cwd.parents and _session.WORKTREE_DIR not in saved_cwd.relative_to(resolved_root).parts:
        return saved_cwd
    return None


def _resumable_titles(engine: str, prefixes: "tuple[str, ...]", repo_root: "Path | None") -> list[str]:
    """Every title a resume could reach here: live tmux sessions and session worktrees of this repository."""
    titles = set()
    for session_name in _session._tmux_session_names():
        title = _session._session_slot_name(engine, session_name)
        if any(title.casefold().startswith(f"{prefix.casefold()}-") for prefix in prefixes):
            titles.add(title)
    if repo_root is not None:
        with contextlib.suppress(OSError):
            titles.update(path.name for path in (Path(repo_root) / _session.WORKTREE_DIR).iterdir() if path.is_dir())
    return sorted(titles)


def _resolve_resume_target(
    engine: str,
    naming_prefix: str,
    legacy_prefix: str | None,
    name: str,
    *,
    is_remote: bool,
    bare: bool,
    repo_root: "Path | None",
    reporter: LaunchReporter,
    firstmate: bool = False,
) -> _ResumeTarget:
    """The existing session ``-r NAME`` names, or a refusal that has reserved and created nothing.

    In order: a running tmux session (any suffix style, local or ``-r`` form, the full
    title or just its slot); then a stopped session, proved by its worktree or transcript,
    under the title this machine holds for NAME in the registry, the title NAME composes,
    or NAME's legacy form from before the host alias joined the name. Nothing here writes.
    """
    import difflib

    from .. import name_registry as _names

    remote_seg = "-r" if is_remote else ""
    engine_prefix = f"{engine}{remote_seg}-"
    prefix = f"{engine_prefix}{naming_prefix}-"
    clean = _session._slot_name(name, naming_prefix) if name else ""
    # A full tmux name (what the remote allocator hands back) is matched as given; a
    # title typed in full is reduced to its slot so the prefix is not applied twice.
    query = name if name and _session.session_name_for(prefix, name) == name else clean
    has_legacy = bool(legacy_prefix and legacy_prefix.casefold() != naming_prefix.casefold())
    if not bare:
        try:
            if engine == "g" and has_legacy:
                assert legacy_prefix is not None
                legacy_tmux_prefix = f"{engine_prefix}{legacy_prefix}-"
                legacy_clean = _session._slot_name(name, legacy_prefix) if name else ""
                legacy_query = (
                    name if name and _session.session_name_for(legacy_tmux_prefix, name) == name else legacy_clean
                )
                exact_targets = {name.casefold(), f"{engine_prefix}{name}".casefold()} if name else set()
                current_err: _session.SessionSlotAmbiguityError | None = None
                legacy_err: _session.SessionSlotAmbiguityError | None = None
                try:
                    session = _session.resolve_session(prefix, query)
                except _session.SessionSlotAmbiguityError as exc:
                    session = ""
                    current_err = exc
                try:
                    legacy_session = _session.resolve_session(legacy_tmux_prefix, legacy_query)
                except _session.SessionSlotAmbiguityError as exc:
                    legacy_session = ""
                    legacy_err = exc
                # An exact full-title or full-session match wins before ambiguity refusal
                # (e.g. `ai g myproject-1 -r` with both `g-myproject-1` and `g-myproject-box-myproject-1` live).
                if session and session.casefold() in exact_targets:
                    pass
                elif legacy_session and legacy_session.casefold() in exact_targets:
                    session = legacy_session
                elif current_err is not None:
                    raise current_err
                elif legacy_err is not None:
                    raise legacy_err
                elif session and legacy_session and session.casefold() != legacy_session.casefold():
                    matches = sorted((session, legacy_session))
                    if name:
                        raise _session.SessionSlotAmbiguityError(
                            f"ambiguous Antigravity resume for {name!r}: {len(matches)} live slots match "
                            f"({', '.join(matches)}); specify an exact session name"
                        )
                    raise _session.SessionSlotAmbiguityError(
                        f"ambiguous Antigravity resume: {len(matches)} live slots match "
                        f"({', '.join(matches)}); specify a session name explicitly"
                    )
                else:
                    session = session or legacy_session
            else:
                session = _session.resolve_session(prefix, query)
                if not session and has_legacy:
                    assert legacy_prefix is not None
                    # Migration window: a session named before the host alias joined the name.
                    legacy_tmux_prefix = f"{engine_prefix}{legacy_prefix}-"
                    legacy_clean = _session._slot_name(name, legacy_prefix) if name else ""
                    legacy_query = (
                        name if name and _session.session_name_for(legacy_tmux_prefix, name) == name else legacy_clean
                    )
                    session = _session.resolve_session(legacy_tmux_prefix, legacy_query)
        except _session.SessionSlotAmbiguityError as exc:
            _naming_exit(reporter, str(exc), 1)
        if session:
            if engine == "g":
                refusal = _agy_once._verify_live_agy_tmux_session(session)
                if refusal:
                    _naming_exit(reporter, refusal, 1)
            _check_launch_title(engine, session, naming_prefix, reporter)
            return _ResumeTarget(session=session)
    wanted = _session_naming.compose_session_name(naming_prefix, clean) if clean else f"{prefix}*"
    positional = None
    if clean:
        try:
            held, positional = _held_title(engine, naming_prefix, clean, reporter, firstmate=firstmate)
        except _names.RegistryError as exc:
            _naming_exit(
                reporter,
                f"cannot resume {name}: the session-name registry cannot be read ({exc}). "
                "Nothing was reserved or created, and no new name is allocated in its place.",
                1,
            )
        if not bare and held:
            held_slot = _session._slot_name(held, naming_prefix)
            if held_slot.casefold() != query.casefold():
                try:
                    existing_held = _session.resolve_session(prefix, held_slot)
                except _session.SessionSlotAmbiguityError as exc:
                    _naming_exit(reporter, str(exc), 1)
                if existing_held:
                    if engine == "g":
                        refusal = _agy_once._verify_live_agy_tmux_session(existing_held)
                        if refusal:
                            _naming_exit(reporter, refusal, 1)
                    return _ResumeTarget(session=existing_held)
        candidates = [held, wanted]
        if has_legacy:
            assert legacy_prefix is not None
            candidates.append(
                _session_naming.compose_session_name(legacy_prefix, _session._slot_name(name, legacy_prefix))
            )
        for candidate in candidates:
            found = _session_evidence(engine, repo_root, candidate or "")
            if found:
                if not held or found != held:
                    _check_launch_title(engine, found, naming_prefix, reporter)
                return _ResumeTarget(title=found)
    host = _session_naming.host_id()
    pool = _resumable_titles(engine, (naming_prefix, legacy_prefix) if legacy_prefix else (naming_prefix,), repo_root)
    close = difflib.get_close_matches(wanted, pool, n=5, cutoff=0.6) or pool[:5]
    holds = "tmux session or worktree" if engine != "c" else "tmux session, worktree or transcript"
    if positional is not None and positional.kind == "title":
        new_command = f"ai {engine} --name {positional.name}"
    else:
        new_command = f"ai {engine} {name}".rstrip()
    lines = [
        f"no session named {wanted} exists on {host}: no {holds} holds it. Nothing was reserved or created.",
        f"  closest existing sessions here: {', '.join(close)}"
        if close
        else f"  no session of this repository exists on {host}",
        f"  to start a NEW session instead, run `{new_command}` without -r"
        + (" (with -R, from the machine that launches it)" if is_remote else ""),
    ]
    if not is_remote:
        lines.append(f"  a session on the remote host is resumed with -R: `ai {engine} TITLE -R -r`")
    _naming_exit(reporter, "\n".join(lines), 1)


def _new_session_note(engine: str, name: str, naming_prefix: str, title: str) -> str | None:
    """The line saying a positional word started a NEW session, when the title is not what was typed.

    ``ai c cos`` meant as a resume and ``ai c cos`` meant as a label look the same; the
    reserved title (``...-cos-rae``) is the only difference, so it is said before anything
    is created rather than discovered afterwards.
    """
    typed = _session._slot_name(name, naming_prefix) if name else ""
    if not typed or title.casefold().endswith(typed.casefold()):
        return None
    return (
        f"new session {title}: '{name}' is not the title of an existing session, so it labels a new one; "
        f"to resume an existing session instead, run `ai {engine} TITLE -r`"
    )


_T = TypeVar("_T")


def _registry_step(reporter: LaunchReporter | None, start: str, done: str, call: Callable[[], _T]) -> _T:
    """``call()``, a name-registry fetch or push, as a timed ``session`` phase.

    On a loaded host a registry fetch has been measured at 16 to 27 s and a push at 30 s,
    so each prints a start line, a heartbeat and a timed end line. A registry error ends
    the phase with that outcome and is re-raised for the caller, whose fallback or
    refusal decides what the launch does next. A caller with no reporter (``None``)
    gets the plain call, with nothing printed.
    """
    from .. import name_registry as _names

    if reporter is None:
        return call()
    with reporter.phase("session", start) as phase:
        try:
            result = call()
        except _names.RegistryError as exc:
            phase.outcome(f"did not complete: {exc}")
            failure = exc
        else:
            phase.outcome(done)
            return result
    raise failure


def _fetch_name_registry(registry, reporter: LaunchReporter | None):
    """``registry.snapshot()`` as a timed phase."""
    return _registry_step(reporter, "fetching the name registry", "name registry fetched", registry.snapshot)


def _read_launch_registry(registry, reporter: LaunchReporter):
    from .. import name_registry as _names

    try:
        try:
            return _fetch_name_registry(registry, reporter)
        except _names.RegistryUnreachableError:
            return registry.snapshot(fetch=False)
    except (_names.RegistryError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, _names.RegistryError) else "invalid registry data"
        _naming_exit(reporter, f"cannot establish session name ownership: {reason}", 2)


def _check_reserved_client(
    snapshot, name: str, engine: str, repo_alias: str, host: str, reporter: LaunchReporter, *, claim: bool = False
):
    from .. import name_registry as _names
    from .. import session_title

    try:
        return _names.check_reserved_client(
            snapshot, name, session_title.CLIENTS[engine], host, repo_alias, claim=claim
        )
    except _names.HandChosenRefusedError as exc:
        _naming_exit(reporter, str(exc), 2)


def _check_launch_title(
    engine: str, title: str, naming_prefix: str, reporter: LaunchReporter, *, legacy_attach: bool = False
) -> None:
    """Verify a resolved existing title before attaching or launching it."""
    clean = _session._slot_name(title, naming_prefix)
    if clean and not _session._is_explicit_slot(clean):
        _check_launch_name(engine, clean.rsplit("-", 1)[-1], reporter, legacy_attach=legacy_attach)


def _check_launch_name(
    engine: str, name: str, reporter: LaunchReporter, *, claim: bool = False, legacy_attach: bool = False
) -> None:
    from .. import name_registry as _names

    try:
        discovery = _names.discover()
    except _names.RegistryError as exc:
        _naming_exit(reporter, f"cannot establish ownership of {name}: {exc}", 2)
    if discovery.registry is None:
        _naming_exit(reporter, f"cannot establish ownership of {name}: {discovery.reason}", 2)
    snapshot = _read_launch_registry(discovery.registry, reporter)
    _check_reserved_client(
        snapshot, name, engine, "", _session_naming.host_id(), reporter, claim=claim or legacy_attach
    )


def _refuse_alias_names(
    engine: str, naming, name: str, probe: bool, reporter: LaunchReporter, repo_alias: str, host_alias: str
) -> None:
    """Refuse a ``--name`` or a positional NAME that carries a repo alias."""
    for value in ((naming.custom if naming else "") or "", name.partition("-")[2] if probe else name):
        _alias_guard.refuse_alias_name(engine, value, reporter, repo_alias, host_alias=host_alias)


def _chief_name(forwarded: list[str]) -> str:
    """The ``--name`` a forwarded chief launch carries, after the client-ownership check."""
    from .. import launch_reporter
    from ..session_title import CLIENTS

    custom = forwarded[forwarded.index("--name") + 1] if "--name" in forwarded[:-1] else ""
    if forwarded and forwarded[0] in CLIENTS and custom:
        with contextlib.suppress(_session_naming.NamingConventionError):
            _alias_guard.refuse_alias_name(
                forwarded[0], custom, launch_reporter.active(), _session_naming.registered_repo_alias(Path.cwd())
            )
        _check_launch_name(forwarded[0], custom.lower(), launch_reporter.active(), claim=True)
    return custom


def _reattach_title(
    engine: str,
    naming_prefix: str,
    positional,
    snapshot,
    registry,
    host: str,
    *,
    repo_alias: str = "",
    is_remote: bool,
    use_tmux: bool,
    reporter: LaunchReporter,
    firstmate: bool = False,
    dry_run: bool = False,
) -> tuple[str, str]:
    """Reattach to a human-named title this repository holds on this machine, or refuse.

    A name is chosen with ``--name``, never by typing it positionally, so a positional
    name reaches only a session that already exists: a live tmux session, or a row this
    machine holds for this title, whose worktree and conversation a relaunch resumes.
    """

    from .. import name_commands
    from .. import name_registry as _names

    here = _session_naming.machine_identity(host)
    row = None
    if positional.name in snapshot.rows or not snapshot.fetched:
        row = _check_reserved_client(snapshot, positional.name, engine, repo_alias.lower(), host, reporter)
        if not dry_run and snapshot.fetched and _names.read_spool():
            name_commands.publish_pending(registry)
        snapshot = replace(snapshot, rows={**snapshot.rows, positional.name: row})

    def existing_slot(slot: str) -> tuple[str, str] | None:
        if use_tmux:
            return _session._resolve_explicit_tmux_slot(engine, naming_prefix, slot)
        return _session._resolve_explicit_bare_slot(engine, naming_prefix, slot, is_remote=is_remote)

    chief_slots = _firstmate.named_slot_spellings(positional.value, positional.name) if firstmate else ()
    slots = chief_slots or (positional.value,)
    if row is not None:
        for slot in slots:
            if existing := existing_slot(slot):
                return existing
    held_title = _title_held_here(snapshot, naming_prefix, positional, host, chief_slots=chief_slots)
    if held_title:
        if use_tmux:
            held_slot = _session._slot_name(held_title, naming_prefix)
            existing_held = _session._resolve_explicit_tmux_slot(engine, naming_prefix, held_slot)
            if existing_held:
                return existing_held
        return _session_id(engine, held_title, is_remote), held_title
    holder = snapshot.holder(positional.name)
    title = _session_naming.compose_session_name(naming_prefix, positional.value)
    held = f"{positional.name} is held by {holder}" if holder else f"no session on {host} is named {title}"
    if chief_slots and row and not here.holds(row) and _session_naming.row_stem_is_this_repo(row, naming_prefix):
        row_prefix = _session_naming.compose_session_name(row.get("repo_alias"), row.get("host_alias"))
        for slot in chief_slots:
            if row["title"] == _session_naming.compose_session_name(row_prefix, slot):
                command = f"ai {engine} {shlex.quote(slot)} -F"
                _naming_exit(reporter, f"{held}.\n  To reattach, on {row['machine']}, run `{command}`.", 2)
    held_here = [
        str(row.get("title") or "")
        for row in snapshot.rows.values()
        if isinstance(row, dict) and here.holds(row) and _session_naming.row_stem_is_this_repo(row, naming_prefix)
    ]
    pool = sorted(set(_resumable_titles(engine, (naming_prefix,), None)) | set(held_here))
    close = _closest_titles(positional.value, pool, naming_prefix)
    lines = [f"{held}."]
    if close:
        reattach = f"ai {engine} {close[0][len(naming_prefix) + 1 :]}" + (" -R" if is_remote else "")
        lines.append(f"  closest existing sessions here: {', '.join(close)}")
        lines.append(f"  to reattach to {close[0]}, run `{reattach}`" + (" with your other flags" if is_remote else ""))
    lines.append(
        "  A first name is chosen with --name, never positionally: to launch a NEW session under it, "
        f"run with `--name {positional.name}`."
    )
    _naming_exit(reporter, "\n".join(lines), 2)


def _closest_titles(word: str, titles: "list[str]", naming_prefix: str, limit: int = 5) -> list[str]:
    """Titles under ``naming_prefix`` whose slot, or a trailing part of it, is close to ``word``.

    A title can carry a role before its name (``{prefix}-lead-ana``), so a typed ``ana``
    or a near miss such as ``ena`` is compared with every trailing part of the slot
    (``lead-ana``, ``ana``), not only with the whole slot.
    """
    import difflib

    stem = f"{naming_prefix}-".casefold()
    wanted = word.casefold()
    scored = []
    for title in titles:
        if not title.casefold().startswith(stem):
            continue
        parts = title[len(stem) :].casefold().split("-")
        score = max(difflib.SequenceMatcher(None, wanted, "-".join(parts[i:])).ratio() for i in range(len(parts)))
        if score >= 0.6:
            scored.append((-score, title))
    return [title for _, title in sorted(scored)[:limit]]


def _reserve_label_title(
    engine: str, slot, label: str, registry, *, is_remote: bool, use_tmux: bool, dry_run: bool, reporter, snapshot
) -> tuple[str, str]:
    """A drop-policy title ``{stem}-{label}``: reattach where this machine holds it, else reserve its label token."""
    from .. import name_registry as _names

    title = f"{slot.stem}-{label}"
    token = label.rsplit("-", 1)[-1]
    if snapshot is None:
        snapshot = _read_launch_registry(registry, reporter)
    row = _names.check_reserved_client(snapshot, token, slot.client, slot.machine, slot.repo_alias, claim=True)
    if row is not None:
        if (
            row.get("kind") == "label"
            and row.get("title") == title
            and _session_naming.machine_identity(slot.machine).holds(row)
        ):
            existing = (
                _session._resolve_explicit_tmux_slot(engine, slot.stem, label)
                if use_tmux
                else _session._resolve_explicit_bare_slot(engine, slot.stem, label, is_remote=is_remote)
            )
            return existing or (_session_id(engine, title, is_remote), title)
        _naming_exit(reporter, f"the label's last token {token} is held by {snapshot.holder(token)}", 2)
    if dry_run:
        reporter.phase("session").outcome(f"planned {title} (label token {token}; reserves nothing)")
        return _session_id(engine, title, is_remote), title
    reservation = _registry_step(
        reporter,
        "reserving the label in the name registry",
        "label reserved",
        lambda: _names.reserve_label(registry, slot, label),
    )
    reporter.detail("session", f"reserved the label token {token} for {reservation.title}")
    return _session_id(engine, reservation.title, is_remote), reservation.title


def _prompt_line(prompt: str) -> str | None:
    """One line typed at a naming prompt; None at end of input."""
    line = _out.ask(Tag.NAMES, "session", prompt, err=True)
    return None if line == "" else line.rstrip("\r\n")


def _reserve_custom_title(
    engine: str,
    slot,
    value: str,
    registry,
    *,
    is_remote: bool,
    dry_run: bool,
    reporter,
    reserved_names: frozenset[str] | None = None,
    allow_name: bool = False,
):
    """The ``--name`` flow: the checks, the prompts and the reservation of AC-SM-1."""
    from .. import name_prompt
    from .. import name_registry as _names

    try:
        snapshot = _fetch_name_registry(registry, reporter)
    except _names.RegistryUnreachableError as exc:
        try:
            spare = _names.check_reserved_client(
                registry.snapshot(fetch=False), value.lower(), slot.client, slot.machine, slot.repo_alias, claim=True
            )
        except _names.HandChosenRefusedError as refusal:
            if refusal.verdict != "unreachable":
                raise
            spare = None
        if spare is None or spare["kind"] != "spare":
            raise name_prompt.PromptExit(
                name_prompt.EXIT_UNREACHABLE,
                f"{value.lower()} cannot be proved free because the registry is unreachable ({exc}); "
                "nothing was created and no spare was taken",
            ) from exc
        title = (
            slot.title_for(value.lower())
            if dry_run
            else _names.take_spare(
                registry, slot, cause=str(exc), reserved_names=reserved_names, name=value.lower()
            ).title
        )
        return _session_id(engine, title, is_remote), title
    except ValueError:
        _naming_exit(reporter, f"cannot establish ownership of {value.lower()}: invalid registry data", 2)
    words = _names.common_words(snapshot.policy)
    if dry_run:
        verdict, reason = _names.check_hand_chosen(snapshot, value.lower(), slot, words)
        title = slot.title_for(value.lower())
        if verdict in ("held", "rejected", "confusable", "alias", "limits", "ownership", "unreachable"):
            _naming_exit(reporter, f"dry run: {reason}", 2)
        notes = {
            "unknown": "would add it to the name database"
            if allow_name
            else "would ask to add it to the name database",
            "word": "would keep the word as a name" if allow_name else "would ask to use the word as a name",
            "spare": "this machine's spare",
        }
        note = notes.get(verdict, "free")
        reporter.phase("session").outcome(f"planned {title} ({note}; reserves nothing)")
        return _session_id(engine, title, is_remote), title
    io = name_prompt.PromptIO(
        terminal=_config._can_prompt(),
        ask=_prompt_line,
        say=lambda message: reporter.warning("session", message),
    )
    reservation = name_prompt.choose_by_hand(
        registry,
        slot,
        value,
        io=io,
        words=words,
        added_by=f"{os.environ.get('AI_TMUX_SESSION') or 'cli'}@{slot.machine}",
        reserved_names=reserved_names,
        allow_name=allow_name,
    )
    added = " and added it to the name database" if reservation.added_to_database else ""
    if reservation.kept_word:
        added += " and to keep_names in the published naming policy"
    reporter.detail("session", f"reserved {reservation.name}{added}")
    return _session_id(engine, reservation.title, is_remote), reservation.title


def _reserve_picked_title(
    engine: str,
    slot,
    registry,
    *,
    is_remote: bool,
    dry_run: bool,
    reporter,
    reserved_names: frozenset[str] | None = None,
):
    """Pick a name, reserve it (or take a spare when the registry is unreachable), and report the pick."""
    from .. import name_registry as _names

    spool = _names.read_spool()
    fetch_failure: Exception | None = None
    try:
        snapshot = _fetch_name_registry(registry, reporter)
    except _names.RegistryUnreachableError as exc:
        snapshot = None
        fetch_failure = exc
    words = None
    if snapshot is not None and snapshot.manual:
        with contextlib.suppress(_names.RegistryError):
            words = _names.common_words(snapshot.policy)
    if dry_run:
        snapshot = snapshot or registry.snapshot(fetch=False)
        request, warnings = _names.pick_request(
            registry, snapshot, slot, spool=spool, words=words, reserved_names=reserved_names
        )
        for warning in warnings:
            reporter.warning("session", warning)
        pick = _session_naming.pick_name(request)
        title = slot.title_for(pick.name)
        reporter.phase("session").outcome(
            f"planned {title}: a {len(pick.name)}-letter name, tier {pick.tier}, picked from {pick.run_size} "
            f"candidates in the run ({pick.free_total} free); reserves nothing"
        )
        return _session_id(engine, title, is_remote), title
    try:
        if snapshot is None:
            raise fetch_failure or _names.RegistryUnreachableError("the registry fetch did not complete")
        reservation = _registry_step(
            reporter,
            "reserving a name in the name registry",
            "name reserved",
            lambda: _names.reserve_picked(registry, slot, spool=spool, words=words, reserved_names=reserved_names),
        )
    except (_names.RegistryUnreachableError, _names.RegistryContendedError) as failure:
        reservation = _names.take_spare(registry, slot, cause=str(failure), reserved_names=reserved_names)
        reporter.warning("session", f"offline: using reserved spare {reservation.name} ({failure})")
        return _session_id(engine, reservation.title, is_remote), reservation.title
    for warning in reservation.warnings:
        reporter.warning("session", warning)
    low_water = int(snapshot.policy.get("low_water", 25))
    if reservation.pick is not None:
        warning = _session_naming.low_water_warning(reservation.pick, low_water)  # type: ignore[arg-type]
        if warning:
            reporter.warning("session", warning)
    reporter.detail("session", f"reserved {reservation.name} ({getattr(reservation.pick, 'tier', '')})")
    return _session_id(engine, reservation.title, is_remote), reservation.title


def _guard_stopped_local_home(
    engine: str, session_id: str, ai_name: str, *, take_over: bool, dry_run: bool, reporter: LaunchReporter
) -> None:
    """Refuse a launch from another machine into the home of this host's own session that is not running.

    That session is registered, so this host's boot relaunch may start it again in the same
    worktree as the new ``session_id``. ``take_over`` launches anyway and records the
    takeover, which the boot relaunch honours by skipping that session.
    """
    from .. import session_run_state as _run_state

    try:
        stopped = _run_state.stopped_local_homes(ai_name)
    except (_session_registry.RegistryError, OSError, portalocker.exceptions.LockException) as exc:
        reporter.error("session", f"cannot check whether {ai_name} is this host's own session home: {exc}")
        sys.exit(1)
    if not stopped:
        return
    names = ", ".join(stopped)
    if not take_over:
        reporter.error(
            "session",
            f"{ai_name} is the home of {names}, registered on this host but not running; a session launched "
            f"from another machine would share its worktree once this host relaunches it. Wait for this host "
            f"to resume it (or start it there with `ai {engine} {ai_name} -r`), or launch with "
            f"{'/'.join(TAKE_OVER_OPTS)} to take the home over and keep this host's boot relaunch from "
            "starting it",
        )
        sys.exit(1)
    if not dry_run:
        _run_state.record_remote_takeover(stopped, session_id)
    reporter.warning("session", f"took over the home of {names}; this host's boot relaunch now skips it")
