"""The engine commands' shared options and their dispatch to the ordinary or the chief launch."""

import os
import shutil
import sys
from dataclasses import replace

import click

from .. import config as _config
from .. import firstmate as _firstmate
from .. import launch_permissions as _launch_permissions
from .. import launch_reporter as _launch_reporter
from .. import output as _out
from .. import process_manager as _process_manager
from .. import self_update as _self_update
from .. import session_naming as _session_naming
from .. import transport as _transport
from .. import tunnel as _tunnel
from .. import windows_ownership as _windows_ownership
from ..client_checkout import ClientState
from ..extensions import run_launch_extensions
from ..launch_logging import REMOTE_DIAGNOSTIC_ENV, create_launch_log
from ..launch_reporter import LaunchReporter
from ..session_launch import engine_command as _engine_command
from ..session_launch import identity as _session_identity
from ..session_launch import launch as _session_launch
from ..session_launch import terminal as _terminal
from . import chief as _chief
from . import install as _install
from . import services as _services

SESSION_CONTEXT = {
    "ignore_unknown_options": True,
    "allow_extra_args": True,
    "help_option_names": ["-h", "--help"],
}


def _session_command(engine: str):
    """Factory for the shared provider session-launch commands."""

    def _impl(
        ctx,
        name,
        resume,
        once,
        bare,
        notify,
        sandbox,
        unlocked,
        no_worktree,
        no_direnv,
        remote,
        remote_machine,
        project,
        is_remote,
        project_prefix,
        quiet,
        verbose,
        dry_run=False,
        detached=False,
        remote_args=(),
        naming=None,
        allow_partial_migration=False,
        probe=False,
        split=False,
        confined=False,
        agy_overrides=None,
        agy_recovery=(),
        take_over=False,
        firstmate=False,
    ):
        if remote_machine and not remote:
            raise click.UsageError("--remote-machine requires -R/--remote")
        # The remote side of -R prints its own launcher lines beside the launching machine's;
        # each is marked with this host so the two headers are told apart.
        previous_origin = _out.set_origin(_session_naming.host_id() or "host") if is_remote else None
        # Startup hooks happen only when launching a new session.
        launch_log = create_launch_log(name or engine, entry="ai c --is-remote" if is_remote else "ai c")
        launch_log.install_stderr()
        reporter = LaunchReporter(quiet=quiet, verbose=verbose, stream=launch_log.live_stderr)
        # Active for exactly the launch: a successful launch execs and never returns,
        # and a refused one unwinds through the finally, so a reporter bound to this
        # process's stderr and log never outlives the launch that created it.
        previous_reporter = reporter.activate()
        previous_file_sink = _out.attach_file_sink(launch_log.write_line)
        launch_reason = _install._take_launch_reason(os.environ)
        try:
            mode = _install._launch_mode_label(remote=remote or is_remote, bare=bare)
            reporter.start(
                engine=_engine_command._engine_display_name(engine),
                mode=mode,
                continuing=os.environ.pop(_install._LAUNCH_REEXEC_ENV, "") == "1",
            )
            config = _config.load_config()
            reporter.detail("request", "configuration loaded")
            elevated_refusal = _windows_ownership.elevated_launch_refusal(config)
            if elevated_refusal:
                reporter.error("start", elevated_refusal)
                sys.exit(1)
            # A dry run must not reinstall this CLI or start a tunnel either. Both
            # sit above _session_launch._do_session_launch, so its own dry-run exit cannot cover
            # them: measured, `ai c 98 --dry-run` re-installed the tool and re-exec'd
            # itself before printing a plan that claimed nothing had happened.
            if not dry_run:
                _services._ensure_dolt_server()
                if not remote:
                    _services._ensure_wake_sidecar(config)
                _install.trigger_background_update()
                with reporter.phase("install", "checking installed version") as install_phase:
                    origin = _install._launch_install_origin()
                    skip_auto_update = _self_update._auto_update_skipped()
                    client = (
                        None if skip_auto_update else (_install._sync_launch_client(config, origin) if remote else None)
                    )
                    stamp_file = (
                        None if skip_auto_update else _config.get_xdg_state_home() / "last_install_fingerprint.txt"
                    )
                    check = None
                    try:
                        check = _install._check_launch_install(config, stamp_file)
                    except TimeoutError:
                        reporter.warning("install", "version check timed out; continuing with the installed version.")
                    except OSError:
                        reporter.warning("install", "version check could not read the source or state; continuing.")
                    reexec = (
                        not skip_auto_update
                        and check is not None
                        and _self_update._auto_update_if_stale(config, check=check) is True
                    )
                    if check is None:
                        version, decision = "unknown", "version unchecked"
                    else:
                        version = check.version
                        decision = _install._install_decision(client, reexec, skipped=skip_auto_update)
                    reexec = reexec or (client is not None and client.check.state is ClientState.SYNCED)
                    install_phase.outcome(f"{origin.value} {version}; {decision}")
                if client is not None and client.check.state is ClientState.BEHIND:
                    reporter.warning(
                        "install",
                        f"this machine's ai-cli-utils checkout {client.checkout} is {client.check.behind} "
                        f"commit(s) behind origin/main and was NOT updated: {client.check.reason}.\n"
                        f"  The launch continues on the older client. Fix it, then re-run the launch:\n"
                        f"    {client.check.fix}",
                    )
                if reexec:
                    ai_bin = shutil.which("ai") or "ai"
                    os.environ[_install._LAUNCH_REEXEC_ENV] = "1"
                    if launch_reason:
                        # The continuation is this same launch, so it takes this reason again.
                        os.environ[_engine_command._LAUNCH_REASON_VAR] = launch_reason
                    if launch_log.mirror_path:
                        # The re-run launch is the one that may refuse, so it keeps the copy.
                        os.environ[REMOTE_DIAGNOSTIC_ENV] = launch_log.mirror_path
                    _terminal._exec_handoff(ai_bin, [ai_bin, *sys.argv[1:]])
                _tunnel._ensure_nats_tunnel(config)
                if not remote:
                    _process_manager._start_stale_session_reaper_for_launch()
                    # After any re-exec, so each runs once per launch, on the host the session runs on.
                    run_launch_extensions(config, reporter, launch_log.path)
            _session_launch._do_session_launch(
                engine=engine,
                name=name,
                resume=resume,
                once=once,
                bare=bare,
                notify=notify,
                sandbox=sandbox,
                unlocked=unlocked,
                no_worktree=no_worktree,
                remote=remote,
                project=project,
                is_remote=is_remote,
                project_prefix_override=project_prefix,
                extra_args=list(ctx.args),
                config=config,
                remote_machine=remote_machine,
                no_direnv=no_direnv,
                reporter=reporter,
                launch_log_path=str(launch_log.path) if launch_log.path is not None else None,
                launch_log=launch_log,
                dry_run=dry_run,
                remote_args=list(remote_args),
                detached=detached,
                attach=_out.stdin_is_tty() and not split and not detached,
                naming=naming,
                allow_partial_migration=allow_partial_migration,
                probe=probe,
                launch_reason=launch_reason,
                split=split,
                confined=confined,
                agy_overrides=agy_overrides,
                agy_recovery=agy_recovery,
                take_over=take_over,
                firstmate=firstmate,
            )
        except Exception as exc:
            launch_log.record_exception(exc)
            raise
        finally:
            _launch_reporter.activate(previous_reporter)
            _out.attach_file_sink(previous_file_sink)
            if previous_origin is not None:
                _out.set_origin(previous_origin)
            # Released here, not at process exit: Windows refuses to delete or prune a
            # file another handle still holds, and a launch that returns may be followed
            # by another in the same process.
            launch_log.close()

    _impl.__name__ = f"cmd_session_{engine}"
    return _impl


def _session_options(func):
    """Decorator that adds the shared session-launch options."""
    func = click.pass_context(func)
    func = click.argument("name", required=False, default="")(func)
    func = click.option(
        "-r",
        "--resume",
        is_flag=True,
        help=(
            "Resume the existing session NAME names (its title, first name or index; running or stopped). "
            "Refuses, creating nothing, when no session holds NAME"
        ),
    )(func)
    func = click.option("-o", "--once", is_flag=True, help="Run once without tmux auto-resume loop")(func)
    func = click.option(
        *_session_identity.PROBE_OPTS,
        "probe",
        is_flag=True,
        help=(
            "Launch a throwaway probe or test session (PREFIX-probe[-NAME]-N): no first name, a worktree "
            "outside the repository that is not a canonical session worktree, no boot relaunch"
        ),
    )(func)
    func = click.option("-b", "--bare", is_flag=True, help="Run bare tool without tmux at all")(func)
    func = click.option("-B", "--detached", is_flag=True, help="Start or resume the session without attaching")(func)
    func = click.option("-n", "--notify", is_flag=True, help="Fire system notifications on task completion")(func)
    func = click.option(
        "-s",
        "--sandbox",
        is_flag=True,
        help="Run in sandboxed mode with approvals (overrides machine profile; default: unlocked)",
    )(func)
    func = click.option(
        "-U",
        "--unlocked",
        is_flag=True,
        help="Run fully unlocked without sandbox or approval prompts (overrides machine profile)",
    )(func)
    func = click.option("-W", "--no-worktree", is_flag=True, help="Disable git worktree isolation")(func)
    func = click.option(
        "-D", "--no-direnv", is_flag=True, help="Skip the direnv preflight, auto-install and .envrc approval"
    )(func)
    func = click.option("-q", "--quiet", is_flag=True, help="Suppress launch progress output")(func)
    func = click.option("-v", "--verbose", is_flag=True, help="Show additional launch progress details")(func)
    # MUST be a declared option, not merely handled. SESSION_CONTEXT sets
    # ignore_unknown_options, so an undeclared --dry-run is swallowed into
    # ctx.args and forwarded verbatim to the engine -- the launch proceeds for
    # real, creates a worktree and a branch, and starts a session. A flag whose
    # entire promise is "do nothing" silently doing everything is the worst
    # available failure, and docs/tools/ai-cli-usage.md has advertised this flag
    # for `ai c`/`ai g` the whole time.
    func = click.option(
        "-d",
        "--dry-run",
        is_flag=True,
        help="Print the resolved launch plan and exit; creates and starts nothing",
    )(func)
    func = click.option(
        *_session_identity.ALLOW_PARTIAL_MIGRATION_OPTS,
        "allow_partial_migration",
        is_flag=True,
        help=(
            "Start the session even though a recorded migration to its name is partial; "
            "the parts left are written into the launch log"
        ),
    )(func)
    func = click.option(
        *_session_identity.TAKE_OVER_OPTS,
        "take_over",
        is_flag=True,
        help=(
            "With -R: launch even though the remote host's own session for this home is registered but "
            "not running, and record the takeover so that host's boot relaunch skips its session"
        ),
    )(func)
    func = click.option(
        "-F",
        "--firstmate",
        "chief",
        is_flag=True,
        help="Launch as the firstmate session (one per machine; with -R, on the remote machine)",
    )(func)
    # The chief options ride on every engine command because --chief does: they are
    # refused rather than ignored without it, so a typo cannot silently launch an
    # ordinary session that looks like it was aimed at the chief home.
    func = click.option(
        "-k",
        "--machine-key",
        default="",
        help=f"With -F: machine key naming the chief home (default: ${_firstmate.MACHINE_KEY_ENV})",
    )(func)
    func = click.option(
        "-H",
        "--fm-home",
        default="",
        help="With -F: chief home directory (default: <[firstmate] homes_dir>/<machine-key>)",
    )(func)
    # Human session names. -N/--name is declared, so it is never forwarded to the engine.
    func = click.option(
        "-N",
        "--name",
        "human_name",
        default=None,
        help="Use this first name for the new session",
    )(func)
    func = click.option(
        "-a",
        "--allow-name",
        is_flag=True,
        help="With -N: add the name to the name database without asking, even when it is an English word",
    )(func)
    func = click.option("-w", "--with-name", is_flag=True, help="With a label, keep a first name after it")(func)
    func = click.option("-u", "--no-name", is_flag=True, help="With a label, drop the first name")(func)
    func = click.option("-S", "--session-names", is_flag=True, help="Use a first name for this launch")(func)
    func = click.option("-R", "--remote", is_flag=True, help="Run session on the default remote machine")(func)
    func = click.option(
        *_session_identity.SPLIT_OPTS,
        "split",
        is_flag=True,
        help=(
            "Start the session detached and attach it in a vertical iTerm2 split of this pane, "
            "keeping the focus here (macOS iTerm2; elsewhere the session is only started detached)"
        ),
    )(func)
    func = click.option("-m", "--remote-machine", default="", help="Remote-machine alias to use with -R/--remote")(func)
    func = click.option(
        "-p",
        "--project",
        default="",
        help="Project to open on remote server (directory name, e.g. 'myproject', 'webapp')",
    )(func)
    func = click.option(
        "--is-remote",
        is_flag=True,
        hidden=True,
        help="Internal: set by the local machine on the command it runs on the remote one",
    )(func)
    return click.option(
        "--project-prefix",
        default="",
        hidden=True,
        help="Internal: the project prefix a recorded or forwarded launch already resolved",
    )(func)


def _probe_naming(
    naming: _session_identity._NamingRequest, options: dict, *, chief: bool
) -> _session_identity._NamingRequest:
    """The naming a ``-t/--probe`` launch takes: an index title under the ``probe`` label.

    A probe is never a canonical session, so every flag that would name, reach or host
    one is refused before anything is written. ``options["name"]`` becomes ``probe`` or
    ``probe-NAME``, and the launch names it by index, never from the name registry.
    """
    conflicts = [
        flag
        for flag, given in (
            ("-r/--resume", options.get("resume")),
            ("-N/--name", naming.custom),
            ("-w/--with-name", naming.with_name),
            ("-u/--no-name", naming.no_name),
            ("-S/--session-names", naming.session_names is True),
            ("-F/--firstmate", chief),
            ("-R/--remote", options.get("remote")),
        )
        if given
    ]
    if conflicts:
        raise click.UsageError(
            f"{'/'.join(_session_identity.PROBE_OPTS)} launches a throwaway session that holds no first name and is never "
            f"resumed, relaunched or hosted remotely, so it cannot be combined with {', '.join(conflicts)}"
        )
    name = str(options.get("name") or "")
    options["name"] = f"probe-{name}" if name else "probe"
    return replace(naming, session_names=False)


def _dispatch_session(engine: str, ctx, options: dict) -> None:
    """Route one engine command's options to the ordinary or the firstmate launch.

    The chief options are not part of ``_session_command``'s signature, so they are
    consumed here; without ``-F`` they are a usage error rather than a silent no-op.
    """
    from ..background_attach import drop_parent_agent_identity
    from ..codex_session import codex_passthrough_args

    drop_parent_agent_identity(os.environ)
    project = str(options.get("project") or "")
    if project.startswith("-"):
        # Click hands `-p -myproject` the dash-led token as the value, so the typo would otherwise
        # surface as "unknown project -myproject" (or, for a chief, as a refusal of the project).
        raise click.UsageError(
            f"-p/--project got {project!r}, which starts with '-'; no project alias does. "
            f"Did you mean `-p {project.lstrip('-')}`?"
        )
    name = str(options.get("name") or "")
    if any(char.isspace() for char in name):
        # A shell that does not split a variable on spaces (zsh, unquoted) passes
        # `session-1 -p myproject` as ONE argument: the launch never sees -p, derives the
        # project from the cwd, and names a new session after the whole string.
        raise click.UsageError(
            f"NAME {name!r} contains whitespace, and no session name does. If it holds options, "
            f"pass each as its own argument: `ai {engine} {' '.join(name.split())}`"
        )
    if options.get("split") and (options.get("remote") or options.get("bare")):
        conflict = "-R/--remote" if options.get("remote") else "-b/--bare"
        raise click.UsageError(
            f"{_session_identity.SPLIT_OPTS[1]} attaches a local tmux session in an iTerm2 split and cannot be combined with {conflict}"
        )
    if options.get("detached") and (options.get("bare") or options.get("split")):
        raise click.UsageError("--detached cannot be combined with --bare or --split")
    if options.get("sandbox") and options.get("unlocked"):
        raise click.UsageError("cannot combine -s/--sandbox and -U/--unlocked")
    if engine == "cx" and codex_passthrough_args(ctx.args) != ctx.args:
        raise click.UsageError("--event-completion requires --restart-session, which only supports Claude Code")
    take_over = options.pop("take_over", False)
    if take_over and not (options.get("remote") or options.get("is_remote")):
        raise click.UsageError(
            f"{'/'.join(_session_identity.TAKE_OVER_OPTS)} takes over a session home on a remote host; add -R/--remote"
        )
    chief = options.pop("chief", False)
    machine_key = options.pop("machine_key", "")
    fm_home = options.pop("fm_home", "")
    confined = options.pop("confined", False)
    agy_skip_permissions = options.pop("agy_skip_permissions", None)
    agy_agent_mode = options.pop("agy_agent_mode", None)
    agy_remote_control = options.pop("agy_remote_control", None)
    agy_effort = options.pop("agy_effort", None)
    agy_model = options.pop("agy_model", None)
    start_fresh = options.pop("start_fresh", False)
    adopt_conversation = options.pop("adopt_conversation", None)
    if start_fresh and adopt_conversation is not None:
        raise click.UsageError("cannot combine --start-fresh and --adopt-conversation")
    agy_recovery = ()
    if start_fresh:
        agy_recovery = ("--start-fresh",)
    elif adopt_conversation is not None:
        agy_recovery = ("--adopt-conversation", adopt_conversation)
    if agy_recovery and (not name or options.get("probe")):
        raise click.UsageError("Antigravity recovery requires the name of a stopped slot")
    if agy_recovery and options.get("remote"):
        raise click.UsageError("Run Antigravity recovery directly on the host that owns the stopped slot")
    try:
        agy_overrides = (
            _launch_permissions.AgyLaunchOverrides.from_cli(
                skip_permissions=agy_skip_permissions,
                agent_mode=agy_agent_mode,
                remote_control=agy_remote_control,
                effort=agy_effort,
                model=agy_model,
            )
            if engine == "g"
            else None
        )
    except _launch_permissions.LaunchPermissionError as exc:
        raise click.UsageError(str(exc)) from exc
    naming = _session_identity._NamingRequest.from_options(options)
    chief_name = _firstmate.setting("session_name").casefold()
    retired = _firstmate.retired_segment(name)
    if (
        retired
        and not options.get("remote")
        and not (chief and not naming.custom and _firstmate.is_chief_positional(name, first_name=True))
        and not _firstmate.is_registered_chief(name, fm_home, machine_key)
    ):
        raise click.UsageError(
            f"{name!r} carries the retired firstmate segment {retired!r}; chiefs are now named with "
            f"{chief_name!r}: launch `ai {engine} {chief_name}[-SUFFIX]`, and move a session still named "
            f"with {retired!r} with `ai migrate-session OLD NEW`"
        )
    if chief_name and name.casefold() == chief_name and ctx.args and ctx.args[0].isdigit():
        # `ai c chief 1` is `ai c chief-1`: the number is the chief's index, not an
        # argument for the engine, which is where an extra positional otherwise goes.
        name = f"{chief_name}-{ctx.args[0]}"
        options["name"] = name
        ctx.args = ctx.args[1:]
    if not chief and _firstmate.is_chief_positional(name):
        # `ai c chief[-N]` is the chief launch itself, not an ordinary session that
        # happens to look like one: it must register, export FM_HOME and the role.
        chief = True
    elif not chief and _firstmate.names_a_chief(name):
        raise click.UsageError(
            f"{name!r} looks like a firstmate name but is not {chief_name} or {chief_name}-N; "
            f"launch the chief as `ai c {chief_name}[-N]`, or add a suffix with `ai c -F SUFFIX`"
        )
    if options.get("probe"):
        naming = _probe_naming(naming, options, chief=chief)
    remote_args: list[str] = []
    try:
        if chief:
            remote_args = _chief._prepare_chief_launch(engine, machine_key, fm_home, options, naming)
        elif machine_key or fm_home:
            raise click.UsageError(
                "-k/--machine-key and -H/--fm-home name a firstmate home; add -F/--firstmate (to launch one"
            )
        else:
            # A chief that launches an ordinary session would otherwise hand it the chief's
            # role and home through the inherited environment.
            os.environ.pop(_firstmate.ROLE_ENV, None)
            os.environ.pop(_firstmate.FM_HOME_ENV, None)
        if take_over and options.get("remote"):
            remote_args = [*remote_args, _session_identity.TAKE_OVER_OPTS[1]]
        if options.get("detached") and options.get("remote"):
            remote_args = [*remote_args, "--detached"]
        _session_command(engine)(
            ctx,
            **options,
            remote_args=remote_args,
            naming=naming,
            confined=confined,
            agy_overrides=agy_overrides,
            agy_recovery=agy_recovery,
            take_over=take_over,
            firstmate=chief,
        )
    except SystemExit as exc:
        # As the remote side of -R, a launch that refused before handing off exits with a
        # code of its own, so the dispatcher's reconnect ladder can tell a refusal, which
        # every retry repeats, from a dropped link (whose exit status ssh also relays).
        if options.get("is_remote") and exc.code == 1:
            sys.exit(_transport.REMOTE_LAUNCH_REFUSED_EXIT)
        raise
