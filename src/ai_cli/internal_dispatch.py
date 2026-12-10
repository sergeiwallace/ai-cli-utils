"""The ``ai internal`` fast path: machine-to-machine commands the session scripts and hooks run.

``ai internal`` is parsed by hand, outside Click, so a session script that calls it many
times per launch starts in milliseconds. :func:`handle_internal` is its entry point; every
action ends in ``sys.exit``.
"""

import contextlib
import functools
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NoReturn

from . import background_attach as _background_attach
from . import codex_session as _codex_session
from . import config as _config
from . import direnv_setup as _direnv_setup
from . import firstmate as _firstmate
from . import iterm2 as _iterm2
from . import launch_reporter as _launch_reporter
from . import main as _main
from . import output as _out
from . import session as _session
from . import session_launch_state as _session_launch_state
from . import session_naming as _session_naming
from . import session_registry as _session_registry
from . import tmux_binary
from . import tmux_ownership as _tmux_ownership
from . import tmux_setup as _tmux_setup
from . import transcript_restore as _transcript_restore
from . import transport as _transport
from .internal_actions import INTERNAL_ACTIONS, UNKNOWN_ACTION_USAGE, internal_usage
from .launch_reporter import LaunchReporter
from .output import Tag, Untagged
from .session_launch import claude_resume as _claude_resume
from .session_launch import engine_command as _engine_command
from .session_launch import identity as _session_identity
from .session_launch import launch as _session_launch
from .session_launch import remote as _remote_launch
from .session_launch import terminal as _terminal

_EMIT_TARGETS = {"terminal", "plain"}

#: ``ai internal resolve-continue-target`` and ``restore-transcript`` exit status when the
#: ``[resume_restore]`` command failed; the session script stops instead of resuming.
_RESTORE_FAILED_STATUS = 74


def _internal_emit(args: list[str]) -> int:
    """``ai internal emit <tag> <level> <op> <terminal|plain> <text...>``: reply with one rendered record.

    The generated session script prints the reply itself, so it can fall back to
    the same grammar in plain text whenever this exits non-zero or replies empty.
    ``terminal`` styles the reply unless ``NO_COLOR`` or ``TERM=dumb`` says not to.
    ``op`` must be in the configured operation vocabulary. The record is also sent
    to the launch log and to telemetry, under their ``[output.sinks.*]`` settings.
    """
    usage = internal_usage("emit")
    if len(args) < 5 or args[1] not in _terminal._EMIT_LEVELS or args[3] not in _EMIT_TARGETS:
        _out.emit(Tag.INTERNAL, "usage", usage, err=True)
        return 1
    try:
        tag = Tag(args[0])
    except ValueError:
        _out.emit(Tag.INTERNAL, "usage", f"ai internal emit: unknown tag {args[0]!r}", err=True)
        return 1
    if args[2] not in _out.vocabulary():
        _out.emit(Tag.INTERNAL, "usage", f"ai internal emit: {args[2]!r} is not in the operation vocabulary", err=True)
        return 1
    color = args[3] == "terminal" and _out.color_allowed()
    record = _out.make_record(tag, " ".join(args[4:]), op=args[2], level=_terminal._EMIT_LEVELS[args[1]])
    _out.raw(Untagged.INTERNAL_REPLY, _out.render_record(record, color=color))
    _store_session_records([record])
    return 0


def _store_session_records(records: list[_out.Record]) -> None:
    """Send a session-script reply's records to its launch log and to telemetry.

    ``[output.sinks.*]`` decides what each sink keeps. The launch log is the one
    :func:`handle_internal` attached from ``AI_CLI_LAUNCH_LOG``; without one the
    records still reach telemetry.
    """
    _out.store(records)
    _out.flush_sinks()


_RELOAD_REASONS = {
    "script-updated": "session script updated, reloading",
    "ai-cli-updated": "ai-cli updated, reloading the session template",
}


def _internal_progress(args: list[str]) -> int:
    """``ai internal progress <tag> <op> <terminal|plain> <attempt> <started> <reason>``: the reload row.

    The session supervisor runs this once per consecutive reload.
    ``started`` is the epoch second of the first reload in the run. The row turns
    into a warning at ``[output.progress.reload] warn_after`` and an error at
    ``error_after``, where the reply also leads with one persistent error line
    naming the stall and how to stop it, so a loop gets louder instead of looking
    healthy. ``terminal`` replies with an in-place row (no terminator) the next
    row replaces; ``plain`` with ordinary lines. Only an escalated row, and the
    persistent error, is stored in the launch log and in telemetry.
    """
    usage = internal_usage("progress")
    if (
        len(args) != 6
        or args[2] not in _EMIT_TARGETS
        or not args[3].isdigit()
        or not args[4].isdigit()
        or args[5] not in _RELOAD_REASONS
    ):
        _out.emit(Tag.INTERNAL, "usage", usage, err=True)
        return 1
    try:
        tag = Tag(args[0])
    except ValueError:
        _out.emit(Tag.INTERNAL, "usage", f"ai internal progress: unknown tag {args[0]!r}", err=True)
        return 1
    op = args[1]
    if op not in _out.vocabulary():
        _out.emit(Tag.INTERNAL, "usage", f"ai internal progress: {op!r} is not in the operation vocabulary", err=True)
        return 1
    attempt = int(args[3])
    elapsed = f"{max(0, int(time.time()) - int(args[4]))}s"
    thresholds = _out.settings().progress.reload
    level = _out.Level.INFO
    if attempt >= thresholds.error_after:
        level = _out.Level.ERROR
    elif attempt >= thresholds.warn_after:
        level = _out.Level.WARNING
    terminal = args[2] == "terminal"
    color = terminal and _out.color_allowed()
    row = _out.make_record(tag, f"{_RELOAD_REASONS[args[5]]} (attempt {attempt}, {elapsed})", op=op, level=level)
    reply = _out.render_progress(row, color=color, in_place=terminal)
    records = [row]
    if attempt == thresholds.error_after:
        stall = _out.make_record(
            tag,
            f"reloaded {attempt} times in a row in {elapsed} without reaching the agent; "
            "press Ctrl+C twice within 3 seconds to stop the session",
            op=op,
            level=_out.Level.ERROR,
        )
        persistent = _out.render_progress(stall, color=color, in_place=terminal)
        reply = persistent + ("\r\n" if terminal else "\n") + reply
        records.insert(0, stall)
    _out.raw(Untagged.INTERNAL_REPLY, reply)
    if level is not _out.Level.INFO:
        # A row that has not escalated is transient: the next row replaces it.
        _store_session_records(records)
    return 0


def _name_codex_session_command(args: list[str]) -> NoReturn:
    """``ai internal name-codex-session``: name a new Codex session, reporting into the launch log."""
    usage = internal_usage("name-codex-session")
    fifo_arg: str | None = None
    prompt_arg: str | None = None
    positional: list[str] = []
    rest = iter(args)
    for arg in rest:
        if arg in ("-f", "--fifo"):
            fifo_arg = next(rest, None)
        elif arg in ("-p", "--prompt-file"):
            prompt_arg = next(rest, None)
        else:
            positional.append(arg)
    if len(positional) != (1 if fifo_arg else 2):
        _out.emit(Tag.INTERNAL, "usage", usage, err=True)
        sys.exit(1)
    from .launch_logging import LAUNCH_LOG_ENV, open_launch_log

    log_path = os.environ.get(LAUNCH_LOG_ENV, "")
    launch_log = open_launch_log(log_path) if log_path else None
    previous_sink = _out.attach_file_sink(launch_log.write_line if launch_log is not None else None)
    codex_name = positional[-1]
    try:
        failure = _codex_session.name_session(
            codex_name,
            tmux_target=None if fifo_arg else positional[0],
            fifo=Path(fifo_arg) if fifo_arg else None,
            prompt_file=Path(prompt_arg) if prompt_arg else None,
        )
        if failure:
            _out.emit(
                Tag.INTERNAL,
                "session",
                f"{codex_name}: Codex session not named: {failure}; type /rename {codex_name} once in Codex",
                err=True,
            )
    finally:
        _out.flush_sinks()
        _out.attach_file_sink(previous_sink)
        if launch_log is not None:
            launch_log.close()
    sys.exit(1 if failure else 0)


def handle_internal(argv: list[str]) -> None:
    """Handle `ai internal <action> [args...]` — invoked from bash hooks.

    Kept out of Click so sub-millisecond startup is preserved for hot paths.
    Always calls ``sys.exit`` — never returns.

    Every record any action emits also goes to the launch log the session script
    names in ``AI_CLI_LAUNCH_LOG``, stamped as it is emitted. The script exports that
    for its child body, whose stderr is the pane, so a relaunch's direnv, resume and
    restart lines reach the log exactly as the launcher's own do. Attaching it here,
    once, rather than per action is what stops an action from being added that
    reports only to the pane.
    """
    from .launch_logging import LAUNCH_LOG_ENV, open_launch_log

    _out.utf8_stdout_on_windows()
    log_path = os.environ.get(LAUNCH_LOG_ENV, "")
    if not log_path:
        _dispatch_internal(argv)
        return
    launch_log = open_launch_log(log_path)
    previous_sink = _out.attach_file_sink(launch_log.write_line)
    try:
        _dispatch_internal(argv)
    finally:
        _out.flush_sinks()
        _out.attach_file_sink(previous_sink)
        launch_log.close()


def _dispatch_internal(argv: list[str]) -> None:
    """The actions of :func:`handle_internal`; every one ends in ``sys.exit``."""
    if not argv:
        _out.emit(Tag.INTERNAL, "usage", UNKNOWN_ACTION_USAGE, err=True)
        sys.exit(1)
    action = argv[0]
    if action not in INTERNAL_ACTIONS:
        _out.emit(Tag.INTERNAL, "usage", f"{UNKNOWN_ACTION_USAGE} (unknown action: {action})", err=True)
        sys.exit(1)
    if action == "codex-session-confirm":
        from .codex_session import confirm_from_environment

        sys.exit(confirm_from_environment(argv[1:]))
    if action == "agy-session-confirm":
        from .agy_session import confirm_from_environment

        sys.exit(confirm_from_environment(argv[1:]))
    if action == "codex-hook-contract" and len(argv) == 1:
        from .codex_session import hook_contract

        _out.raw(Untagged.INTERNAL_REPLY, json.dumps(hook_contract(), sort_keys=True))
        sys.exit(0)
    if action in ("restart-pin", "restart-detached", "restart-auto", "restart-remedy", "restart-exec"):
        from . import session_restart

        if action == "restart-exec" and len(argv) >= 3:
            sys.exit(session_restart.exec_replacement(argv[1], argv[2:]))
        if action == "restart-remedy" and len(argv) == 2:
            _out.raw(Untagged.INTERNAL_REPLY, session_restart.fenced_remedy(argv[1]))
            sys.exit(0)
        if action == "restart-pin" and argv[1:] == ["--probe"]:
            _out.raw(Untagged.INTERNAL_REPLY, session_restart.RESTART_PIN_PROTOCOL)
            sys.exit(0)
        if action == "restart-pin" and len(argv) == 3:
            status, transcript = session_restart.child_pin(argv[1], argv[2])
            if transcript:
                _out.raw(Untagged.INTERNAL_REPLY, transcript)
            sys.exit(status)
        if action == "restart-detached" and len(argv) == 2:
            report = session_restart.restart(argv[1], detached=True)
            sys.exit(0 if report["reason"] == "restarted" else 1)
        if action == "restart-auto" and len(argv) == 2:
            report = session_restart.restart_auto(argv[1])
            sys.exit(0 if report["reason"] in ("restarted", "no-trigger", "disabled") else 1)
        sys.exit(1)
    if action == "emit":
        # Before the config load: the session script runs this once per message.
        sys.exit(_internal_emit(argv[1:]))
    if action == "progress":
        sys.exit(_internal_progress(argv[1:]))
    config = _config.load_config()

    if action == "prepare-project-env":
        if len(argv) not in (2, 3):
            _out.emit(Tag.INTERNAL, "usage", internal_usage("prepare-project-env"), err=True)
            sys.exit(1)
        if len(argv) == 3 and _session_launch_state.launched_with(argv[2], "no_direnv"):
            _out.emit(Tag.SESSION, "direnv", "approval skipped (-D/--no-direnv)", err=True, level=_out.Level.DETAIL)
            sys.exit(0)
        prepared = _session.prepare_project_environment(_session.native_path(argv[1]), config=config)
        _out.emit(
            Tag.SESSION,
            "direnv",
            prepared.message,
            err=True,
            level=prepared.level,
            terminal=prepared.level is not _out.Level.DETAIL,
        )
        sys.exit(0 if prepared.ready else _direnv_setup.PROJECT_ENV_REFUSED_EXIT)
    if action == "finish-migrations":
        if len(argv) != 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("finish-migrations"), err=True)
            sys.exit(1)
        _main._finish_migrations_on_restart(argv[1], argv[2], LaunchReporter())
        sys.exit(0)
    elif action == "resolve-host-env":
        from .host_env import resolve_host_env

        source, host = resolve_host_env(config)
        _out.raw(Untagged.INTERNAL_REPLY, f"{source} {host}")
        sys.exit(0)
    elif action == "resolve-codex-display":
        from .codex_display import resolve_codex_display

        resolution = resolve_codex_display(os.environ)
        if resolution.reason:
            LaunchReporter().detail("display", resolution.reason)
        for variable, value in resolution.values.items():
            _out.raw(Untagged.INTERNAL_REPLY, f"{variable}={value}")
        sys.exit(0)
    elif action == "resolve-codex-session":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("resolve-codex-session"), err=True)
            sys.exit(1)
        thread = _codex_session.find_thread(argv[1])
        if thread:
            _out.raw(Untagged.INTERNAL_REPLY, thread)
        sys.exit(0)
    elif action == "bind-codex-pane":
        if len(argv) != 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("bind-codex-pane"), err=True)
            sys.exit(1)
        failure = _codex_session.bind_pane(argv[2], argv[1])
        if failure:
            _out.emit(Tag.INTERNAL, "session", f"{argv[2]}: Codex pane not recorded: {failure}", err=True)
        sys.exit(1 if failure else 0)
    elif action == "name-codex-session":
        _name_codex_session_command(argv[1:])
    elif action == "codex-publisher":
        from . import codex_publisher as _codex_publisher

        sys.exit(_codex_publisher.main(argv[1:]))
    elif action == "record-agent-identity":
        if len(argv) not in (3, 4) or not argv[2].isdigit():
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("record-agent-identity"),
                err=True,
            )
            sys.exit(1)
        from . import session_run_state as _run_state

        try:
            refusal = _run_state.record_agent(argv[1], int(argv[2]), argv[3] if len(argv) == 4 and argv[3] else None)
        except Exception as exc:
            refusal = type(exc).__name__
        if refusal:
            _out.emit(Tag.INTERNAL, "session", f"{argv[1]}: agent identity not recorded: {refusal}", err=True)
        sys.exit(1 if refusal else 0)
    elif action == "resolve-background-target":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("resolve-background-target"),
                err=True,
            )
            sys.exit(1)
        flags = {arg for arg in argv[3:] if arg.startswith("--") and "=" not in arg}
        positional = [arg for arg in argv[3:] if not arg.startswith("--")]
        held_seconds = 0.0
        hold_attempt = 0
        relaunch_started_at = 0.0
        for arg in argv[3:]:
            if arg.startswith("--held-seconds="):
                with contextlib.suppress(ValueError):
                    held_seconds = float(arg.partition("=")[2])
            elif arg.startswith("--hold-attempt="):
                with contextlib.suppress(ValueError):
                    hold_attempt = int(arg.partition("=")[2])
            elif arg.startswith("--relaunch-started-at="):
                with contextlib.suppress(ValueError):
                    relaunch_started_at = float(arg.partition("=")[2])
        resolution = _background_attach.resolve_background_target(
            config,
            Path(argv[1]),
            argv[2],
            positional[0] if positional else "",
            resume_follows="--resume-follows" in flags,
            prompted="--prompted" in flags,
            held_seconds=held_seconds,
            hold_attempt=hold_attempt,
            relaunch_started_at=relaunch_started_at,
            session_id=next((arg.partition("=")[2] for arg in argv[3:] if arg.startswith("--session-id=")), ""),
        )
        defer_hold_warning = "--defer-hold-warning" in flags
        if resolution.warning and (not defer_hold_warning or not resolution.hold or resolution.timed_out):
            _out.warning(Tag.INTERNAL, "resume", resolution.warning)
        if resolution.background_id:
            _out.raw(Untagged.INTERNAL_REPLY, resolution.background_id)
        if resolution.timed_out:
            _background_attach.record_hold_timeout(config, argv[2], resolution.warning or "", held_seconds)
            sys.exit(_background_attach.HOLD_TIMEOUT_EXIT_STATUS)
        if resolution.stopped:
            sys.exit(_background_attach.STOPPED_FOREIGN_EXIT_STATUS)
        # 75 (EX_TEMPFAIL) tells the supervisor script to hold: no attach, no resume.
        sys.exit(_background_attach.HOLD_EXIT_STATUS if resolution.hold else 0)
    elif action == "background-hold-attempt-limit":
        _out.raw(Untagged.INTERNAL_REPLY, str(_background_attach.hold_max_attempts(config)))
        sys.exit(0)
    elif action == "deliver-resume-prompt":
        if len(argv) < 4:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("deliver-resume-prompt"),
                err=True,
            )
            sys.exit(1)
        failure = _background_attach.deliver_resume_prompt(argv[1], argv[2], Path(argv[3]))
        if failure:
            _out.emit(Tag.INTERNAL, "resume", f"resume prompt not delivered: {failure}", err=True)
        sys.exit(1 if failure else 0)
    elif action == "resolve-continue-target":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("resolve-continue-target"),
                err=True,
            )
            sys.exit(1)
        cwd, title = Path(argv[1]), argv[2]
        restarting = "--restart" in argv[3:]

        def pick() -> "Path | None":
            found = (
                _main._pick_cc_restart_transcript(cwd, title)
                if restarting
                else _claude_resume._pick_cc_resume_transcript(cwd, title, Tag.INTERNAL)
            )
            if found is None:
                lone = _claude_resume._find_lone_mismatched_cc_session(cwd, title)
                if lone is not None and _claude_resume._confirm_mismatched_title_resume(title, lone):
                    found = lone
            return found

        try:
            matched, _restored = _claude_resume._pick_with_archive_restore(_claude_resume._cc_project_dir(cwd), pick)
        except _transcript_restore.TranscriptRestoreError as exc:
            _out.error(Tag.INTERNAL, "resume", str(exc))
            sys.exit(_RESTORE_FAILED_STATUS)
        except _claude_resume._ClaudeRestartTranscriptError as exc:
            _out.error(Tag.INTERNAL, "resume", str(exc))
            sys.exit(1)
        if matched is not None:
            _claude_resume._cc_session_id(matched)
            is_live, pid = _claude_resume._cc_session_is_live(matched)
            if is_live:
                if restarting:
                    _out.raw(Untagged.INTERNAL_REPLY, str(matched))
                    _out.emit(Tag.INTERNAL, "resume", f"Transcript {matched.stem} is still running.", err=True)
                else:
                    _out.emit(Tag.INTERNAL, "resume", _cc_live_session_warning(title, pid), err=True)
                sys.exit(2)
            _out.raw(Untagged.INTERNAL_REPLY, str(matched))
        sys.exit(0)
    elif action == "restore-transcript":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("restore-transcript"), err=True)
            sys.exit(1)
        try:
            _transcript_restore.restore_session(argv[1])
        except _transcript_restore.TranscriptRestoreError as exc:
            _out.error(Tag.INTERNAL, "resume", str(exc))
            sys.exit(_RESTORE_FAILED_STATUS)
        sys.exit(0)
    elif action == "release-color-slot":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("release-color-slot"), err=True)
            sys.exit(1)
        _iterm2._release_iterm2_color_slot(argv[1])
        sys.exit(0)
    elif action == "cleanup-session-files":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("cleanup-session-files"), err=True)
            sys.exit(1)
        from . import icon_generator as _ig_cs

        _ig_cs.cleanup_session_files(argv[1])
        sys.exit(0)
    elif action == "allocate-session-name":
        if len(argv) < 4:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("allocate-session-name"),
                err=True,
            )
            sys.exit(1)
        engine, project_prefix, name = argv[1], argv[2], argv[3]
        naming, project = _main._naming_from_internal_args(argv[4:])
        try:
            if project:
                _config.validate_remote_project(project, project_prefix)
        except _config.ProjectPrefixError as exc:
            _out.emit(Tag.INTERNAL, "allocate", str(exc), err=True)
            sys.exit(1)
        use_tmux = not _tmux_setup.config_opts_out(config)
        firstmate = "--firstmate" in argv[4:]
        try:
            _session_naming.validate_session_text(name, partial=True)
            if firstmate:
                name = _firstmate.chief_session_name(name)
            owner = (
                _config._find_project_dir(
                    _config.resolve_project_alias(
                        project, _config.get_project_aliases(project=project, prefix=project_prefix)
                    )
                )
                if project
                else _session.detect_repo_root()
            )
            if owner is None:
                raise _session_naming.naming_refusal(
                    "repo registration", project, "select a registered owning repository"
                )
            registered_alias = _session_naming.registered_repo_alias(Path(owner))
            if project_prefix.lower() != registered_alias:
                raise _session_naming.naming_refusal("repo alias", project_prefix, f"use {registered_alias!r}")
            launch_naming = _session_naming.resolve_launch_naming(project_prefix, config, prompt=True)
            _session_naming.validate_launch_input(
                name,
                repo_alias=registered_alias,
                host_alias=launch_naming.host_alias,
                legacy_repo=Path(owner) if launch_naming.legacy_prefix else None,
            )
            if naming.custom:
                _session_naming.validate_session_text(naming.custom)
        except _session_naming.HostAliasError as exc:
            _out.emit(Tag.INTERNAL, "allocate", str(exc), err=True)
            sys.exit(1)
        naming_prefix = launch_naming.prefix
        if "--resume" in argv[4:]:
            # A resume names an existing session on this host, or nothing: it never
            # reserves a name, so a NAME no session holds is refused here rather than
            # minted and then "resumed" by the launch that follows.
            project_dir = _config._find_project_dir(project) if project else None
            try:
                repo_root = project_dir if project_dir and project_dir.is_dir() else _session.detect_repo_root()
                target = _session_identity._resolve_resume_target(
                    engine,
                    naming_prefix,
                    launch_naming.legacy_prefix,
                    name,
                    is_remote=True,
                    bare=not use_tmux,
                    repo_root=Path(repo_root) if repo_root else None,
                    reporter=_launch_reporter.active(),
                    firstmate=firstmate,
                )
            except (RuntimeError, _session.SessionSlotAmbiguityError) as exc:
                _out.emit(Tag.INTERNAL, "allocate", str(exc), err=True)
                sys.exit(1)
            if target.session:
                session_id, ai_name = target.session, _session._session_slot_name(engine, target.session)
            else:
                session_id, ai_name = _session_identity._session_id(engine, target.title, True), target.title
            _out.raw(Untagged.INTERNAL_REPLY, json.dumps({"session_id": session_id, "ai_name": ai_name}))
            sys.exit(0)
        # The remote host names and reserves the session, so the row's machine is the
        # host that can see the worktree and release the name.
        from . import name_prompt as _name_prompt

        try:
            session_id, ai_name = _session_identity._resolve_session_identity(
                engine,
                naming_prefix,
                name,
                config,
                is_remote=True,
                use_tmux=use_tmux,
                legacy_prefix=launch_naming.legacy_prefix,
                naming=naming,
                repo=project or _config.get_current_project_name(),
                repo_alias=project_prefix,
                host_alias=launch_naming.host_alias,
                worktree=bool(config.get("worktree", {}).get("enabled", True)),
                dry_run=False,
                reporter=_launch_reporter.active(),
                raise_prompt_exit=True,
                firstmate=firstmate,
            )
        except _name_prompt.PromptExit as exc:
            if exc.code == _name_prompt.EXIT_REFUSED and exc.verdict is not None:
                _out.raw(
                    Untagged.INTERNAL_REPLY,
                    json.dumps(
                        {
                            "refused": True,
                            "verdict": exc.verdict,
                            "candidate": exc.candidate,
                            "reason": exc.message,
                        }
                    ),
                )
            _session_identity._naming_exit(_launch_reporter.active(), exc.message, exc.code)
        _out.raw(Untagged.INTERNAL_REPLY, json.dumps({"session_id": session_id, "ai_name": ai_name}))
        sys.exit(0)
    elif action == "resolve-chief-session":
        # Read-only: nothing is registered, named or reserved. Exit 1 with no reply when no
        # chief is running here, so the dispatching machine keeps its own placeholder.
        forwarded = argv[1:]

        def forwarded_value(flag: str) -> str:
            return forwarded[forwarded.index(flag) + 1] if flag in forwarded[:-1] else ""

        session_id = _main._running_chief_session(
            forwarded_value("--machine-key"), forwarded_value("--fm-home"), forwarded_value("--name")
        )
        if not session_id:
            sys.exit(1)
        _out.raw(Untagged.INTERNAL_REPLY, json.dumps({"session_id": session_id}))
        sys.exit(0)
    elif action == "get-version":
        _out.raw(Untagged.INTERNAL_REPLY, _main._pkg_version_string())
        sys.exit(0)
    elif action == "get-migration-format":
        from .session_migrate import MIGRATION_FORMAT

        _out.raw(Untagged.INTERNAL_REPLY, str(MIGRATION_FORMAT))
        sys.exit(0)
    elif action == "refresh-template":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("refresh-template"), err=True)
            sys.exit(1)
        from .session_enrol import heal_live_sessions

        heal_live_sessions()
        tmux_session = argv[1]
        state_dir = _config.get_xdg_state_home()
        meta_path = state_dir / f"session-meta-{tmux_session}.json"
        if not meta_path.exists():
            _out.emit(Tag.INTERNAL, "refresh", f"No session metadata for {tmux_session}", err=True)
            sys.exit(1)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            script = _engine_command._engine_script_from_meta(meta, expected_session=tmux_session)
        except Exception as exc:
            _out.emit(Tag.INTERNAL, "refresh", f"Failed to read session metadata: {exc}", err=True)
            sys.exit(1)
        stable_path = state_dir / "sessions" / f"{tmux_session}.sh"
        _engine_command._write_launch_script_if_changed(stable_path, script)
        _out.raw(Untagged.INTERNAL_REPLY, str(stable_path))
        sys.exit(0)
    elif action == "write-stable-script":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("write-stable-script"), err=True)
            sys.exit(1)
        if _main._write_stable_session_script(argv[1]):
            sys.exit(0)
        meta_path = _config.get_xdg_state_home() / f"session-meta-{argv[1]}.json"
        if meta_path.exists():
            reason = f"could not regenerate {argv[1]} from {meta_path}"
        else:
            reason = (
                f"no session metadata for {argv[1]} at {meta_path}: the session's supervisor writes it at "
                "start and removes it when it exits, so relaunch the session to rewrite its script"
            )
        _out.emit(Tag.INTERNAL, "refresh", reason, err=True)
        sys.exit(1)
    elif action == "notify":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("notify"), err=True)
            sys.exit(1)
        from .notifications import NotificationManager

        NotificationManager(argv[1]).notify(argv[2])
        sys.exit(0)
    elif action == "publish-event":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("publish-event"), err=True)
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(open_bus(config).publish_event(argv[1], argv[2]))
        sys.exit(0)
    elif action == "acquire-generation-lease":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("acquire-generation-lease"), err=True)
            sys.exit(1)
        try:
            import portalocker

            descriptor = int(argv[1])
            if descriptor < 0:
                raise ValueError("file descriptor must be non-negative")
            # The shell opened this descriptor and keeps its copy open after this
            # short helper exits. `flock` locks belong to that shared open file
            # description, so the shell remains the sole lifetime lease holder.
            with os.fdopen(os.dup(descriptor), "a+") as lease_file:
                portalocker.lock(lease_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except Exception as exc:
            _out.emit(Tag.INTERNAL, "lease", f"generation lease unavailable: {exc}", err=True)
            sys.exit(1)
        sys.exit(0)
    elif action == "publish-heartbeat":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("publish-heartbeat"),
                err=True,
            )
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        try:
            data = json.loads(argv[2])
        except json.JSONDecodeError as e:
            _out.emit(Tag.INTERNAL, "heartbeat", f"Invalid JSON: {e}", err=True)
            sys.exit(1)
        from .session_enrol import heal_live_sessions

        # Existing supervisors call this installed helper even while their agent
        # never exits. Package upgrades can therefore refresh their stable script
        # and register them without restarting a running session.
        heal_live_sessions(names=[argv[1]])
        # The wrapper supplies its generation token only after it has acquired its
        # lifetime lease.  Local persistence is deliberately independent from the
        # best-effort message publication below: a ledger failure must not suppress
        # an existing heartbeat delivery attempt, and a tokenless caller gains no
        # local reap evidence.
        if len(argv) >= 5:
            generation_token = argv[3]
            supervisor_pid = argv[4]
            try:
                marker = subprocess.run(
                    tmux_binary.argv("show-options", "-t", argv[1], "-v", "@ai_cli_session_generation"),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                pane = subprocess.run(
                    tmux_binary.argv("list-panes", "-t", argv[1], "-F", "#{pane_pid}\t#{pane_dead}"),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                live_supervisor = any(
                    fields == [supervisor_pid, "0"]
                    for fields in (line.split("\t") for line in pane.stdout.splitlines())
                )
                if (
                    marker.returncode != 0
                    or marker.stdout.strip() != generation_token
                    or pane.returncode != 0
                    or not supervisor_pid.isdecimal()
                    or int(supervisor_pid) <= 0
                    or not live_supervisor
                ):
                    _out.emit(Tag.INTERNAL, "heartbeat", "heartbeat ledger not written: generation_mismatch", err=True)
                else:
                    from .stale_session_reaper import write_heartbeat

                    if not write_heartbeat(_config.get_xdg_state_home(), argv[1], generation_token):
                        _out.emit(
                            Tag.INTERNAL, "heartbeat", "heartbeat ledger not written: heartbeat_invalid", err=True
                        )
            except Exception:
                _out.emit(Tag.INTERNAL, "heartbeat", "heartbeat ledger not written: heartbeat_invalid", err=True)
        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(open_bus(config).publish_heartbeat(argv[1], data))
        from .session_restart import schedule_auto

        schedule_auto(argv[1], config)
        sys.exit(0)
    elif action == "return-tmux-client":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("return-tmux-client"), err=True)
            sys.exit(1)
        sys.exit(0 if _tmux_ownership.return_switched_client(argv[1]) else 1)
    elif action == "revoke-heartbeat":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("revoke-heartbeat"), err=True)
            sys.exit(1)
        from .stale_session_reaper import remove_heartbeat

        # A clean supervisor exit may revoke only the record it created.  A failed
        # revoke is intentionally non-fatal and cannot remove another generation.
        remove_heartbeat(_config.get_xdg_state_home(), argv[1], argv[2])
        sys.exit(0)
    elif action == "publish-session-event":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("publish-session-event"),
                err=True,
            )
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        session_id = argv[1]
        event_verb = argv[2]
        subject = f"session.{session_id}.{event_verb}"
        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(
                open_bus(config).publish(subject, {"session_id": session_id, "event": event_verb, "ts": time.time()})
            )
        sys.exit(0)
    elif action == "publish":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("publish"), err=True)
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        subject = argv[1]
        try:
            payload = json.loads(argv[2])
        except (json.JSONDecodeError, IndexError):
            payload = {}
        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(open_bus(config).publish(subject, payload))
        sys.exit(0)
    elif action == "quota-subscriber":
        _internal_quota_subscriber(config)
        sys.exit(0)
    elif action == "set-iterm2-name":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("set-iterm2-name"), err=True)
            sys.exit(1)
        # Resolve the physical pane by tty: accept a tty directly, or a tmux
        # session name whose live client tty we look up. tty matching renames
        # exactly the visible pane and can't collide across sessions.
        target = argv[1]
        tty = target if target.startswith("/dev/") else _iterm2._iterm_pane_tty_for_tmux_session(target)
        # Non-zero when nothing was renamed (no iTerm2 API on this host, or no pane on
        # that tty), so the session script can fall back to an escape sequence.
        sys.exit(0 if _iterm2._set_iterm2_name_by_tty(tty, argv[2]) else 1)
    elif action == "refresh-iterm2-sessions":
        # Spawned detached by a launch from an iTerm2 pane; argv[1] is the launch's own
        # record, which the pass leaves alone.
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("refresh-iterm2-sessions"), err=True)
            sys.exit(1)
        _session_registry.refresh(skip_ids={argv[1]}, timeout=_session_registry.DEFERRED_REFRESH_TIMEOUT_SECONDS)
        sys.exit(0)
    elif action == "resume-reconnect":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("resume-reconnect"), err=True)
            sys.exit(1)
        try:
            state = _transport.load_reconnect_handoff(Path(argv[1]))
        except (OSError, ValueError) as exc:
            _out.error(Tag.INTERNAL, "reconnect", f"cannot load reconnect handoff {argv[1]}: {exc}")
            sys.exit(1)
        log_path = str(state.get("launch_log_path") or "")
        launch_log = None
        if log_path:
            from . import launch_logging as _launch_logging

            os.environ[_launch_logging.LAUNCH_LOG_ENV] = log_path
            with contextlib.suppress(OSError):
                launch_log = _launch_logging.open_launch_log(log_path)
                launch_log.install_stderr()
        reporter = _launch_reporter.active()
        record_id = state.get("record_id") or None
        handoff_session_name = str(state.get("session_name") or "") or None
        on_clean_exit = (
            functools.partial(
                _session_launch._mark_session_ended,
                reporter,
                record_id,
                kind="remote",
                name=handoff_session_name,
                remote_session=handoff_session_name,
                launcher_pid=os.getpid(),
            )
            if record_id
            else None
        )
        on_exit_receipt = (lambda: _remote_launch._receive_remote_exit(record_id)) if record_id else None
        try:
            if state["mode"] == "ssh":
                outcome_raw = state.get("outcome_path")
                rc = _transport.run_ssh_with_reconnect(
                    list(state["ssh_args"]),
                    list(state["cleanup_cmd"]),
                    max_attempts=int(state.get("max_attempts", 10)),
                    backoff_seconds=float(state.get("backoff_seconds", 2.0)),
                    max_backoff_seconds=float(state.get("max_backoff_seconds", 30.0)),
                    on_clean_exit=on_clean_exit,
                    stable_seconds=float(state.get("stable_seconds", 300.0)),
                    outcome_path=Path(outcome_raw) if outcome_raw else None,
                    auth_wait_seconds=float(state.get("auth_wait_seconds", 4 * 3600.0)),
                    auth_backoff_seconds=float(state.get("auth_backoff_seconds", 30.0)),
                    max_auth_backoff_seconds=float(state.get("max_auth_backoff_seconds", 900.0)),
                    auth_fault_patterns=tuple(
                        state.get("auth_fault_patterns") or _transport.DEFAULT_AUTH_FAULT_PATTERNS
                    ),
                    network_wait_seconds=float(state.get("network_wait_seconds", 4 * 3600.0)),
                    network_backoff_seconds=float(state.get("network_backoff_seconds", 5.0)),
                    max_network_backoff_seconds=float(state.get("max_network_backoff_seconds", 60.0)),
                    network_fault_patterns=tuple(
                        state.get("network_fault_patterns") or _transport.DEFAULT_NETWORK_FAULT_PATTERNS
                    ),
                    on_exit_receipt=on_exit_receipt,
                    diagnostic_ssh_args=list(state["diagnostic_ssh_args"])
                    if state.get("diagnostic_ssh_args")
                    else None,
                    remote_diagnostic_file=str(state.get("remote_diagnostic_file") or ""),
                    terminal_exit_codes=tuple(
                        state.get("terminal_exit_codes") or _transport.DEFAULT_REMOTE_TERMINAL_EXIT_CODES
                    ),
                    record_id=record_id,
                    _handoff=state,
                )
            else:
                import asyncio as _asyncio

                raw_cfg = state.get("config")
                loop_cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
                try:
                    rc = _asyncio.run(
                        _transport._run_transport_loop(
                            list(state["ssh_args"]),
                            list(state["mosh_args"]),
                            list(state["cleanup_cmd"]),
                            str(state["session_name"]),
                            loop_cfg,
                            tailscale_host=str(state.get("tailscale_host") or ""),
                            diagnostic_ssh_args=list(state["diagnostic_ssh_args"])
                            if state.get("diagnostic_ssh_args")
                            else None,
                            remote_diagnostic_file=str(state.get("remote_diagnostic_file") or ""),
                            on_exit_receipt=on_exit_receipt,
                            on_clean_exit=on_clean_exit,
                            ssh_diagnostic_args=list(state["ssh_diagnostic_args"])
                            if state.get("ssh_diagnostic_args")
                            else None,
                            terminal_exit_codes=tuple(
                                state.get("terminal_exit_codes") or _transport.DEFAULT_REMOTE_TERMINAL_EXIT_CODES
                            ),
                            record_id=record_id,
                            _handoff=state,
                        )
                    )
                finally:
                    _transport._maybe_stop_vpn_watcher()
        finally:
            if launch_log is not None:
                launch_log.close()
        sys.exit(rc or 0)
    elif action == "open-vscode-remote":
        if len(argv) not in (3, 4):
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("open-vscode-remote"),
                err=True,
            )
            sys.exit(1)
        from .vscode import open_vscode_remote

        try:
            status = open_vscode_remote(argv[1], argv[2], argv[3] if len(argv) == 4 else "")
        except (OSError, ValueError) as exc:
            _out.emit(Tag.INTERNAL, "open", f"VS Code remote open failed: {exc}", err=True)
            sys.exit(1)
        sys.exit(status)
    else:
        _out.emit(Tag.INTERNAL, "usage", f"{UNKNOWN_ACTION_USAGE} (unknown action: {action})", err=True)
        sys.exit(1)


async def _on_quota_snapshot_handler(data: dict) -> None:
    """Process one inbound quota.snapshot message.

    Extracted from the ``_on_quota_snapshot_msg`` closure inside
    ``_internal_quota_subscriber`` so it can be unit-tested independently.
    """
    from .quota_db import record_quota_snapshot

    with contextlib.suppress(Exception):
        record_quota_snapshot(
            usage_percent=data["usage_percent"],
            session_pct=data.get("session_pct"),
            weekly_sonnet_pct=data.get("weekly_sonnet_pct"),
            weekly_model_name=data.get("weekly_model_name"),
            extra_pct=data.get("extra_pct"),
            reset_at=data.get("reset_at"),
        )


def _internal_quota_subscriber(config: dict) -> None:
    # Persistent daemon: subscribes to quota.snapshot through a durable consumer on the bus.
    # Runs as a Circus-managed process on Mac, independent of CC session lifecycle.
    # Missed messages during downtime are replayed on reconnect (durable consumer).
    import asyncio

    from .event_bus import open_bus

    # Not covered: subscribe_durable blocks indefinitely on success; exception
    # path requires a live bus to fail mid-subscription.
    with contextlib.suppress(Exception):
        asyncio.run(
            open_bus(config).subscribe_durable(
                "quota.snapshot",
                "quota-subscriber-mac",
                _on_quota_snapshot_handler,
            )
        )


def _cc_live_session_warning(title: str, pid: int | str | None) -> str:
    """Explain why a named Claude Code transcript cannot be continued safely."""
    pid_detail = f" (pid {pid})" if pid is not None else ""
    return (
        f"Cannot continue session '{title}': its Claude Code session is still running{pid_detail}.\n"
        "Run `claude agents` to find and attach to it, or use `--fork-session` to branch a copy.\n"
        "This launch waits for it to exit, then resumes it, rather than start a second copy beside it."
    )
