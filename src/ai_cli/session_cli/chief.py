"""The firstmate (chief) launch: one chief per machine, its home, registration and resume."""

import os
import re
import sys
from dataclasses import replace
from pathlib import Path

import click

from .. import config as _config
from .. import firstmate as _firstmate
from .. import launch_reporter as _launch_reporter
from .. import output as _out
from .. import session as _session
from .. import session_naming as _session_naming
from .. import tmux_setup as _tmux_setup
from ..output import Tag
from ..session_launch import claude_resume as _claude_resume
from ..session_launch import identity as _session_identity
from ..session_launch import launch as _session_launch
from . import attach as _attach


def _names_chief_project(project: str, chief_project: str) -> bool:
    """True when ``-p PROJECT`` names the chief's project: its directory, an alias, or its task prefix."""
    if _config.resolve_project_alias(project) == chief_project:
        return True
    try:
        return _config.resolve_project_prefix_by_name(project) == _config.resolve_project_prefix_by_name(chief_project)
    except _config.ProjectPrefixError:
        return False


def _chief_project_alias(chief_project: str) -> str:
    """The shortest name ``-p`` accepts for the chief's project: an alias, else its task prefix."""
    aliases = sorted(
        (alias for alias, target in _config.get_project_aliases().items() if target == chief_project),
        key=len,
    )
    if aliases:
        return aliases[0]
    try:
        return _config.resolve_project_prefix_by_name(chief_project)
    except _config.ProjectPrefixError:
        return chief_project


def _chief_has_saved_session(engine: str, ai_name: str, chief_project: str) -> bool:
    """Whether a chief that is not running left a session its relaunch would resume.

    Claude Code resumes by the transcript titled with the session name in the chief's
    worktree; the other engines resume from the worktree itself.
    """
    worktree = _config._find_project_dir(chief_project) / _session.WORKTREE_DIR / ai_name
    if engine == "c":
        return bool(_claude_resume._find_cc_session_candidates_by_title(worktree, ai_name))
    return worktree.is_dir()


def _running_chief(registration: dict | None, naming_prefix: str, session_name: str) -> "tuple[str, str, bool] | None":
    """``(agent, tmux target, registered)`` for the chief running on this machine, or None.

    The registration is the record, but a chief can be running under a registration that
    names another (a later launch that overwrote it and then died), so with no live
    registration the tmux sessions named ``<engine>[-r]-<naming prefix>-<session name>...`` are
    the evidence. Two such sessions with no registration to choose between them is a
    refusal, not a guess.
    """
    if registration is not None and _firstmate.registration_is_live(registration):
        target = str(registration.get("tmux_target") or "")
        return str(registration.get("native_agent_name") or _firstmate.chief_slot(target)), target, True
    segments = _firstmate.segment_pattern() or re.escape(session_name)
    pattern = re.compile(rf"^[a-z]+(?:-r)?-({re.escape(naming_prefix.casefold())}-{segments}(?:-[a-z0-9_-]+)?)$")
    try:
        names = _session._tmux_session_names()
    except OSError:
        names = []
    found = [(match.group(1), name) for name in names if (match := pattern.match(name.casefold()))]
    if len(found) > 1:
        _out.error(
            Tag.FIRSTMATE,
            "start",
            "several firstmate tmux sessions are running and none is registered "
            f"({', '.join(name for _agent, name in found)}); there is one chief per machine. "
            "Attach to the one to keep with `ai attach <session>` and end the others.",
        )
        sys.exit(1)
    return (*found[0], False) if found else None


def _requested_chief_slot(session_name: str, naming: "_session_identity._NamingRequest") -> str:
    """The chief slot a launch asks for; ``-N NAME`` makes it ``<session name>-NAME``, as its title is."""
    return _firstmate.chief_slot(f"{session_name}-{naming.custom}" if naming.custom else session_name)


def _running_chief_session(machine_key: str, fm_home: str, custom: str = "") -> str:
    """The tmux session of the chief running on this machine, or ``""``; nothing is written.

    A dispatching machine asks for this when it launches an unnumbered or ``-N``-named
    chief here, so its terminal title, colour lease and cleanup command name the session
    that exists (``ai internal resolve-chief-session``). With ``custom`` only the chief of
    that name answers: the launch refuses any other. A live registration answers on its
    own; only the fallback search of tmux session names needs this host's naming prefix,
    and with none it finds nothing.
    """
    try:
        chief_project = _firstmate.required_setting("project")
        chief_name = _firstmate.required_setting("session_name").casefold()
        home = _firstmate.resolve_chief_home(fm_home or None, machine_key or None)
        existing = _firstmate.read_registration(home)
    except _firstmate.FirstmateError:
        return ""
    naming_prefix = ""
    try:
        prefix = _config.resolve_project_prefix_by_name(chief_project)
        naming_prefix = _session_naming.resolve_launch_naming(prefix, _config.load_config(), dry_run=True).prefix
    except (_config.ProjectPrefixError, _session_naming.HostAliasError, _session_naming.NamingConventionError):
        pass
    running = _running_chief(existing, naming_prefix, chief_name)
    if running is None:
        return ""
    if custom and _firstmate.chief_slot(running[0]) != _requested_chief_slot(
        chief_name, _session_identity._NamingRequest(custom=custom)
    ):
        return ""
    return running[1]


def _prepare_chief_launch(
    engine: str, machine_key: str, fm_home: str, options: dict, naming: "_session_identity._NamingRequest | None" = None
) -> list[str]:
    """Turn ``options`` into a firstmate launch plan, or refuse before anything exists.

    Shared by ``--firstmate`` on every engine command and by ``ai c -F`` (the Claude
    shorthand), so there is one place that resolves the home, enforces one chief per
    machine, records the registration other sessions read, and exports FM_HOME and the
    role. Refuses rather than guesses: an unset ``[firstmate]`` setting it needs, no
    home, a home without its transport policy, or a
    request for a different chief while one is running all exit 1 before anything is
    created.

    The same command attaches, resumes or creates: a running chief the
    request names (or any running chief, for an unnumbered request) is attached to with
    nothing created; a registered chief that is no longer running is relaunched under its
    own session name, which resumes its worktree and its conversation; otherwise a new
    chief is created and registered.

    The positional NAME becomes the optional suffix in ``<session name>[-<suffix>]``; the index
    and the sanitization come from the ordinary session-naming path, so the chief's tmux
    session and worktree are named like every other session.

    Worktree isolation stays ON (the caller's ``-W`` still wins). The fleet's worktree model
    makes every main tree read-only, so a session running in the repo root is the anomaly --
    and the chief is asked to carry its own worktree naming convention.

    A chief need not run on the machine it coordinates: cross-machine messaging (Agent
    Mail, Buzz, git-inbox, native SendMessage) reaches it wherever it runs. With
    ``-R/--remote`` this machine only dispatches: everything above belongs to the REMOTE
    machine (its chief home, its one-chief check, its registration, its host alias in the
    session name, FM_HOME and the role in its pane), so nothing is resolved or written
    here and the returned arguments carry the chief launch to the remote ``ai``, which runs
    this same function as the remote side of the dispatch.

    Returns the arguments a remote dispatch must forward; empty for a local launch.
    """
    try:
        chief_project = _firstmate.required_setting("project")
        chief_name = _firstmate.required_setting("session_name").casefold()
        session_name = _firstmate.chief_session_name(str(options.get("name") or ""))
    except _firstmate.FirstmateError as exc:
        _out.error(Tag.FIRSTMATE, "start", f"{exc}")
        sys.exit(1)
    # The chief always launches into its configured project, whatever repository the
    # command ran from: `-p` may name it (by directory or alias) but never another project.
    requested = str(options.get("project") or "")
    if requested and not _names_chief_project(requested, chief_project):
        alias = _chief_project_alias(chief_project)
        raise click.UsageError(
            f"-p/--project {requested} names another project, and a firstmate always launches into "
            f"{chief_project}: pass `-p {alias}` (or drop -p)"
        )
    options["project"] = chief_project
    naming = naming or _session_identity._NamingRequest()
    if options.get("remote"):
        options["name"] = session_name
        # -N/--name picks the chief, so the remote host must see it to check its running chief.
        return [
            "--firstmate",
            *(["--machine-key", machine_key] if machine_key else []),
            *(["--fm-home", fm_home] if fm_home else []),
            *(["--name", naming.custom] if naming.custom else []),
            *(["--allow-name"] if naming.allow_name else []),
        ]
    try:
        instance_key_prefix = _firstmate.required_setting("instance_key_prefix")
        home = _firstmate.resolve_chief_home(fm_home or None, machine_key or None)
        _firstmate.validate_chief_home(home)
        existing = _firstmate.read_registration(home)
    except _firstmate.FirstmateError as exc:
        _out.error(Tag.FIRSTMATE, "start", f"{exc}")
        sys.exit(1)
    config = _config.load_config()
    try:
        prefix = options.get("project_prefix") or _config.resolve_project_prefix_by_name(chief_project)
    except _config.ProjectPrefixError as exc:
        _out.error(Tag.FIRSTMATE, "start", f"{exc}")
        sys.exit(1)
    is_remote = _session._resolve_is_remote(options.get("is_remote", False))
    bare = bool(options.get("bare")) or _tmux_setup.config_opts_out(config)
    dry_run = bool(options.get("dry_run"))
    try:
        launch_naming = _session_naming.resolve_launch_naming(prefix, config, dry_run=dry_run)
        naming_prefix = launch_naming.prefix
    except _session_naming.HostAliasError as exc:
        _out.error(Tag.FIRSTMATE, "start", f"{exc}")
        sys.exit(1)

    def register(ai_name: str, tmux_target: str) -> None:
        # The key that named the home, or the home's own directory name when -H named it.
        machine_key_used = machine_key or (
            home.name if not fm_home else os.environ.get(_firstmate.MACHINE_KEY_ENV, home.name)
        )
        _firstmate.write_registration(
            home,
            native_agent_name=ai_name,
            tmux_target=tmux_target,
            machine_key=machine_key_used,
            machine_name=_config.detect_machine_profile()["host_id"],
            launch_cwd=str(Path.cwd()),
            instance_key_prefix=instance_key_prefix,
        )
        _out.emit(Tag.FIRSTMATE, "register", f"firstmate registered: agent {ai_name} (FM_HOME={home})", err=True)

    requested_slot = _requested_chief_slot(session_name, naming)
    named = bool(naming.custom)

    def asked_for(slot: str) -> bool:
        # A -N/--name request is for that chief only; an unnumbered one means any of its name.
        return slot == requested_slot if named else _firstmate.same_chief(requested_slot, slot)

    running = _running_chief(existing, naming_prefix, chief_name)
    resuming = False
    # The session name the chief being resumed was recorded under.
    resumed_name = ""
    if running is not None:
        agent, target, registered = running
        running_slot = _firstmate.chief_slot(agent)
        if not asked_for(running_slot):
            _out.error(
                Tag.FIRSTMATE,
                "start",
                f"a firstmate is already running on this machine (agent {agent!r}, tmux session {target!r}) "
                f"and {requested_slot} is not it; there is one chief per machine. Attach to it with "
                f"`ai c {running_slot}` (from another machine: `ai c {running_slot} -R -p {_chief_project_alias(chief_project)}`) "
                f"or `ai attach {target}`.",
            )
            sys.exit(1)
        if not _firstmate.tmux_panes_all_dead(target):
            if named or not registered:
                _session_identity._check_launch_title(
                    engine,
                    agent,
                    naming_prefix,
                    _launch_reporter.active(),
                    legacy_attach=registered and target.startswith(f"{engine}-"),
                )
            if dry_run:
                _out.emit(
                    Tag.PLAN,
                    "plan",
                    "\n".join(
                        [
                            "dry run -- nothing was created, started, or reaped.",
                            f"  role       firstmate {agent} is running here (one chief per machine)",
                            f"  action     attach to tmux session {target}"
                            + ("" if registered else " and register it (its registration names another chief)"),
                            "  created    nothing: no session, worktree or registration",
                        ]
                    ),
                )
                sys.exit(0)
            if not registered:
                register(agent, target)
            if options.get("split"):
                _session_launch._split_attach(target, _launch_reporter.active())
                sys.exit(0)
            _out.emit(
                Tag.FIRSTMATE, "attach", f"attaching to the running firstmate {agent} (tmux session {target})", err=True
            )
            _attach._do_attach(target)
        _out.emit(
            Tag.FIRSTMATE,
            "attach",
            f"firstmate {agent} is in tmux session {target} but its process has exited; "
            f"resuming it as {running_slot} (its worktree and conversation)",
            err=True,
        )
        session_name = running_slot
        resuming = True
        resumed_name = agent
        # -r would reattach to the frozen pane; the relaunch reaps it and resumes instead.
        options["resume"] = False
    elif existing is not None and existing.get("native_agent_name"):
        registered_slot = _firstmate.chief_slot(str(existing.get("native_agent_name")))
        if asked_for(registered_slot):
            _out.emit(
                Tag.FIRSTMATE,
                "start",
                f"firstmate {existing.get('native_agent_name')} is registered but not running; "
                f"resuming it as {registered_slot} (its worktree and conversation)",
                err=True,
            )
            session_name = registered_slot
            resuming = True
            resumed_name = str(existing.get("native_agent_name"))
            if not bare:
                # In tmux mode -r means "attach to the running session", and there is none:
                # the relaunch under the same name is what resumes the conversation.
                options["resume"] = False
    if resuming and named:
        # The chief already holds its name: reattach to that title rather than reserve it again.
        naming = replace(naming, custom=None, session_names=True)
    retired = _firstmate.retired_segment(resumed_name) if resuming else ""
    if retired and (named or not _firstmate.is_chief_positional(requested_slot, first_name=True)):
        renamed = re.sub(rf"(^|-){re.escape(retired)}(-|$)", rf"\g<1>{chief_name}\g<2>", resumed_name, count=1)
        end_first = f"end its tmux session (`tmux kill-session -t ={running[1]}`), then " if running else ""
        _out.error(
            Tag.FIRSTMATE,
            "start",
            f"firstmate {resumed_name} is named with the retired segment {retired!r}; relaunching it as "
            f"{renamed} would start a new conversation and leave its worktree behind. "
            f"On {_config.detect_machine_profile()['host_id']}, {end_first}move it with "
            f"`ai migrate-session {resumed_name} {renamed} -r {_config._find_project_dir(chief_project)}` "
            "and re-run this command.",
        )
        sys.exit(1)

    try:
        tmux_target, ai_name = _session_identity._resolve_session_identity(
            engine,
            naming_prefix,
            session_name,
            config,
            is_remote=is_remote,
            use_tmux=not bare,
            legacy_prefix=launch_naming.legacy_prefix,
            naming=naming,
            repo=chief_project,
            repo_alias=prefix,
            host_alias=launch_naming.host_alias,
            worktree=not options.get("no_worktree"),
            dry_run=dry_run,
            reporter=_launch_reporter.active(),
            firstmate=True,
        )
    except _session.SessionSlotAmbiguityError as exc:
        _out.error(Tag.FIRSTMATE, "start", f"{exc}")
        sys.exit(1)
    # A human name is reserved here, once. The ordinary launch that follows is handed the
    # full title, which it reattaches to rather than picking a second name.
    human_named = not ai_name.rsplit("-", 1)[-1].isdigit()

    if resuming and resumed_name != ai_name:
        # The host now names its chiefs differently (a new host alias): relaunching under the
        # new name would open a fresh worktree and conversation and strand the recorded ones.
        project_dir = _config._find_project_dir(chief_project)
        worktrees = project_dir / _session.WORKTREE_DIR
        if (worktrees / resumed_name).is_dir() and not (worktrees / ai_name).exists():
            end_first = f"end its tmux session (`tmux kill-session -t ={running[1]}`), then " if running else ""
            _out.error(
                Tag.FIRSTMATE,
                "start",
                f"firstmate {resumed_name} is recorded under a name this host no longer gives it "
                f"({ai_name}); relaunching would start a new conversation and leave its worktree behind. "
                f"On {_config.detect_machine_profile()['host_id']}, {end_first}move it with "
                f"`ai migrate-session {resumed_name} {ai_name} -r {project_dir}` and re-run this command.",
            )
            sys.exit(1)

    if options.get("resume") and not resuming and not bare:
        # Nothing running and nothing registered under this name: -r can still resume a
        # conversation the chief saved before its registration was lost. Checked before
        # anything is written: a -r that found nothing used to register the chief it was
        # about to fail to attach to, then failed on a session name prefixed twice.
        if _chief_has_saved_session(engine, ai_name, chief_project):
            _out.emit(
                Tag.FIRSTMATE,
                "resume",
                f"firstmate {ai_name} is not running; resuming its saved session as {requested_slot}",
                err=True,
            )
            options["resume"] = False
        else:
            _out.error(
                Tag.FIRSTMATE,
                "resume",
                f"no resumable chief session for {ai_name} on {_config.detect_machine_profile()['host_id']}: "
                "nothing running, and no saved session to resume; start one with "
                f"`ai c {chief_name}` (from another machine: "
                f"`ai c {chief_name} -R -p {_chief_project_alias(chief_project)}`).",
            )
            sys.exit(1)

    if not dry_run:
        register(ai_name, "" if bare else tmux_target)
    os.environ[_firstmate.FM_HOME_ENV] = str(home)
    os.environ[_firstmate.ROLE_ENV] = _firstmate.ROLE
    options["name"] = ai_name if human_named and not dry_run else session_name
    return []
