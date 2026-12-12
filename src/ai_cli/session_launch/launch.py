"""Launch a session: the ``ai c``/``ai g``/``ai p``/``ai cx`` launch flow."""

import contextlib
import functools
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import uuid as uuid_module
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

from .. import agy_session as _agy_session
from .. import compact_transport as _compact_transport
from .. import config as _config
from .. import direnv_setup as _direnv_setup
from .. import firstmate as _firstmate
from .. import iterm2 as _iterm2
from .. import launch_lock as _launch_lock
from .. import launch_permissions as _launch_permissions
from .. import launch_reporter as _launch_reporter
from .. import output as _out
from .. import pi_session as _pi_session
from .. import process_manager as _process_manager
from .. import remote_machines as _remote_machines
from .. import session as _session
from .. import session_launch_state as _session_launch_state
from .. import session_model as _session_model
from .. import session_naming as _session_naming
from .. import session_registry as _session_registry
from .. import session_script as _session_script
from .. import stale_session_reaper as _stale_session_reaper
from .. import tmux_binary
from .. import tmux_ownership as _tmux_ownership
from .. import tmux_setup as _tmux_setup
from .. import transcript_restore as _transcript_restore
from .. import transport as _transport
from .. import windows_ownership as _windows_ownership
from ..git_repair import (
    GitProbeError,
    _git_env,
    detect_missing_tracked_symlinks,
    detect_phantom_deleted_files,
    operation_in_progress,
    pull_rebase_autostash,
    repair_bare_worktree_config,
    sync_worktree_branch,
    unmerged_paths,
)
from ..launch_logging import AGENT_DIAGNOSTIC_ENV, LaunchLog
from ..launch_reporter import LaunchReporter
from ..output import Tag, Untagged
from . import agy_once as _agy_once
from . import claude_resume as _claude_resume
from . import engine_command as _engine_command
from . import identity as _session_identity
from . import migration as _launch_migration
from . import remote as _remote_launch
from . import terminal as _terminal


def _format_git_failure_detail(stderr: str | None, stdout: str | None, *, max_lines: int = 5) -> str:
    """Return a bounded summary of git's failure lines, keeping context before the final fatal/error."""
    raw = (stderr or "").strip() or (stdout or "").strip()
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return ""
    last_err_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.startswith(("error:", "fatal:")):
            last_err_idx = idx
    if last_err_idx is not None:
        start = max(0, last_err_idx - max_lines + 1)
        selected = lines[start : last_err_idx + 1]
    else:
        selected = lines[-max_lines:]
    return " Last git error: " + " | ".join(selected)


def _has_conflict_or_unknown(repo_root) -> bool:
    """True if the repo has conflict stages, or if that cannot be determined.

    Fails closed on purpose: callers use this to decide whether a destructive
    cleanup is safe, and "I could not check" must never license discarding
    someone's in-progress conflict resolution.
    """
    try:
        return bool(unmerged_paths(repo_root))
    except GitProbeError:
        return True


def _print_launch_plan(
    *,
    engine: str,
    session_id: str,
    ai_name: str,
    bare: bool,
    remote: bool,
    worktree_enabled: bool,
    sandbox: bool,
    extra_args: "list[str]",
    probe: bool = False,
    agy_command: str = "agy",
    confined: bool = False,
    permissions: "_launch_permissions.LaunchPermissions | None" = None,
) -> None:
    """Report what a launch would do, having done none of it.

    Deliberately reports the RESOLVED values, not the requested ones: the session
    index, the tmux-vs-bare decision after config and the tmux preflight, and the
    worktree path. Those are the answers a dry run is asked for, and none of them
    is visible from the command line alone.
    """
    # Each of these is a git call, seconds apiece on a loaded host, so the lookup is a timed phase.
    with _launch_reporter.active().phase("worktree", "looking up the session worktree") as lookup:
        repo_root = _session.detect_repo_root()
        slot = _session.session_worktree_slot(Path(repo_root), ai_name, probe=probe) if repo_root else None
        worktree = str(slot[0]) if worktree_enabled and slot else None
        branch = slot[1] if worktree and slot else "n/a"
        reused = None
        if worktree and repo_root:
            # create_worktree reuses a registered slot as-is, so its HEAD is what launches.
            with contextlib.suppress(OSError, RuntimeError):
                reused = _session._registered_worktree_at(
                    Path(worktree), _session.registered_worktrees(Path(repo_root))
                )
            if reused is not None:
                branch = f"{_session._current_branch(reused) or 'detached HEAD'}   (reused worktree keeps its branch)"
        lookup.outcome("registered worktree found" if reused is not None else "no registered worktree")
    lines = [
        "dry run -- nothing was created, started, or reaped.",
        f"  engine     {_engine_command._engine_display_name(engine)}",
        f"  mode       {'remote' if remote else 'local'}, {'bare' if bare else 'tmux'}",
        f"  session    {ai_name}   (tmux target: {session_id})",
        f"  worktree   {worktree or 'disabled for this launch'}",
        f"  branch     {branch}",
        *(permissions.plan_lines() if permissions is not None else []),
        f"  sandbox    {'on' if sandbox else 'off'}",
    ]
    if extra_args:
        lines.append(f"  engine args {' '.join(extra_args)}")
    _out.emit(Tag.PLAN, "plan", "\n".join(lines))
    if engine == "g" and not bare:
        with _config.inspection_only():
            record = _config.get_xdg_state_home() / "sessions" / f"{session_id}.agy.json"
        cwd = Path(worktree).resolve() if worktree else Path.cwd()
        try:
            conversation = _agy_session.bound_slot_conversation(record, cwd, session_id)
        except (OSError, ValueError):
            conversation = None
        if conversation is not None:
            _print_agy_tmux_launch(
                record,
                cwd,
                session_id,
                ai_name,
                agy_command,
                sandbox=sandbox,
                confined=confined,
                extra_args=extra_args,
            )


def _print_agy_tmux_launch(
    record: Path,
    cwd: Path,
    target: str,
    title: str,
    command: str,
    *,
    sandbox: bool = False,
    confined: bool = False,
    extra_args: Sequence[str] = (),
) -> None:
    argv = _agy_session.launch_command(
        command,
        record,
        cwd,
        target,
        title,
        fresh=False,
        route="paired-host-tmux" if target.startswith("g-r-") else "local-tmux",
        sandbox=sandbox,
        confined=confined,
        extra_args=extra_args,
    )
    _out.raw(Untagged.SHELL_COMMAND, _agy_session.tmux_launch_line(target, cwd, argv))


def _exit_missing_project_dir(project_name: str, project_dir: Path, source: str, relaunch: str) -> NoReturn:
    """Refuse the launch when the project directory it must enter is not there.

    Both chdir sites below used to be a bare ``if project_dir.exists()`` with no
    else, so an absent directory skipped the chdir and carried on in whatever cwd
    the process started in -- ``$HOME`` for an SSH-driven remote launch. The
    session then created its worktree there and resolved every git command against
    the wrong root, printing nothing at all; the only symptom was noticing much
    later that the session was in the wrong place. The directory is
    the launch target, so its absence is fatal rather than skippable.
    """
    host = _config.detect_machine_profile()["host_id"]
    _launch_reporter.active().error(
        "remote",
        f"the project directory for this session does not exist on {host}.\n"
        f"  project: {project_name} (from {source})\n"
        f"  expected at: {project_dir}\n"
        f"  Fix: check out the repository at that path on {host}, or relaunch naming a project "
        "that exists there:\n"
        f"    {relaunch}",
    )
    sys.exit(1)


_NAMING_FLAGS_WITH_VALUE = ("-N", "--name")


_NAMING_FLAGS = (
    "-w",
    "--with-name",
    "-u",
    "--no-name",
    "-S",
    "--session-names",
    "-a",
    "--allow-name",
)


def _without_naming_flags(argv: list[str]) -> list[str]:
    kept: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
        elif arg in _NAMING_FLAGS_WITH_VALUE:
            skip = True
        elif not (arg in _NAMING_FLAGS or arg.startswith("--name=")):
            kept.append(arg)
    return kept


def _relaunch_argv(name: str, session_name: str) -> list[str]:
    """The ``ai`` command line that brings back this exact session when re-run.

    The launching command line as typed, unless re-running it would allocate a fresh
    slot: with no name, or a name without a trailing index (``ai c foo`` takes the next
    free ``foo-N``), the resolved session name is added or put in its place, and
    ``build_session_name`` maps a full session name back to the same slot.
    """
    argv = ["ai", *sys.argv[1:]]
    if name and (name.isdigit() or name.rsplit("-", 1)[-1].isdigit()):
        return argv
    # A human-named session is brought back by its full title, which reattaches; the
    # naming flags that chose it would ask for a second reservation.
    argv = _without_naming_flags(argv)
    if name and name in argv[1:]:
        argv[len(argv) - 1 - argv[::-1].index(name)] = session_name
        return argv
    return [*argv, session_name]


def _holds_canonical_record(session_name: str) -> bool:
    """Whether this machine's session registry holds a non-probe record for ``session_name``."""
    try:
        sessions = _session_registry.load_registry()["sessions"]
    except Exception:
        return False
    return any(
        record.get("kind") == "local" and record.get("name") == session_name and not record.get("probe")
        for record in sessions
    )


def _track_launch(
    reporter: LaunchReporter, *, kind: str, name: str, session_name: str, remote: dict | None = None
) -> str | None:
    """Record this launch in the iTerm2 session registry and return the record id.

    Bookkeeping never changes a launch's outcome: any failure (a bad config key, an
    unwritable state directory, an iTerm2 that does not answer) is one warning, and the
    session launches untracked.
    """
    try:
        outcome = _session_registry.track_launch(
            kind=kind, name=session_name, relaunch_argv=_relaunch_argv(name, session_name), remote=remote
        )
    except Exception as exc:
        reporter.warning("terminal", f"iTerm2 session registry not updated ({exc}); launching anyway")
        return None
    if outcome.warning:
        reporter.warning("terminal", f"iTerm2 session registry: {outcome.warning}")
    return outcome.record_id


def _mark_session_ended(
    reporter: LaunchReporter,
    record_id: str,
    *,
    kind: str | None = None,
    name: str | None = None,
    remote_alias: str | None = None,
    remote_session: str | None = None,
    launcher_pid: int | None = None,
) -> None:
    try:
        _session_registry.mark_ended(
            record_id,
            kind=kind,
            name=name,
            remote_alias=remote_alias,
            remote_session=remote_session,
            launcher_pid=launcher_pid,
        )
    except Exception as exc:
        reporter.warning("terminal", f"iTerm2 session registry not updated after a clean exit ({exc})")


def _infer_remote_project_from_name(name: str, *, resume: bool) -> str | None:
    """Infer the registered project name from a qualified remote session request."""
    bare = _session_naming.launch_title(name)
    if not bare or "-" not in bare:
        return None
    registered = _config.registered_project_names()
    if not registered:
        return None
    bare_lower = bare.lower()
    host_aliases = _session_naming.known_host_aliases()
    for alias, project_name in sorted(registered.items(), key=lambda item: len(item[0]), reverse=True):
        prefix = f"{alias}-"
        if not bare_lower.startswith(prefix):
            continue
        rest = bare_lower[len(prefix) :]
        if not rest:
            continue
        first_segment, sep, tail = rest.partition("-")
        if bare != name or resume or (sep and tail and first_segment in host_aliases):
            return project_name
    return None


def _launch_hosts_text(
    remote_cfg: dict | None,
    remote_alias: str,
    *,
    is_remote: bool = False,
    remote_machine: _remote_machines.RemoteMachine | None = None,
    requested_alias: str = "",
) -> str:
    """Name the machine this launcher runs on and the one the session will run on."""
    local = _config.detect_machine_profile()["host_id"]
    return _remote_machines.format_launch_host_summary(
        remote_machine,
        remote_cfg,
        remote_alias,
        requested_alias=requested_alias,
        local_host=local,
        is_remote=is_remote,
    )


def _report_detached_launch(
    session_name: str, reporter: LaunchReporter, split: bool = False, *, socket: str | None = None
) -> None:
    """Report success only after tmux confirms a live pane; with ``split``, attach it in an iTerm2 split."""
    has_live = (
        _terminal._tmux_session_has_live_pane(session_name, socket=socket)
        if socket
        else _terminal._tmux_session_has_live_pane(session_name)
    )
    if not has_live:
        reporter.error("tmux", f"session '{session_name}' has no live pane after launch")
        sys.exit(1)
    socket_hint = f"-L {socket} " if socket else ""
    reporter.phase("session").outcome(
        f"{session_name} running detached; attach with `tmux {socket_hint}attach -t ={session_name}`"
    )
    if split:
        _split_attach(session_name, reporter)


def _caller_terminal_tty() -> str:
    """The tty of the terminal pane this launch was typed in, or "".

    Inside tmux the process's own tty is a tmux pane, so the tty of the tmux client
    showing this pane (the terminal pane the user sees) is the one the terminal knows.
    """
    if os.environ.get("TMUX"):
        here = _terminal._tmux_client_here()
        return here[1] if isinstance(here, tuple) else ""
    return _iterm2._current_pane_tty()


def _split_attach(session_name: str, reporter: LaunchReporter) -> None:
    """Attach ``session_name`` in a vertical iTerm2 split of the launching pane, keeping its focus.

    Every failure only warns: the session is already running detached and stays so.
    Platform-specific: iTerm2 exists only on macOS, so on Linux and Windows the split is
    reported, never attempted.
    """
    attach_hint = f"attach with `ai attach {session_name}`"
    if sys.platform != "darwin" or not _iterm2._is_iterm2():
        reporter.warning("terminal", f"split needs iTerm2 on macOS; the session was started detached: {attach_hint}")
        return
    command = shlex.join(tmux_binary.argv("attach-session", "-t", f"={session_name}"))
    failure = _iterm2.split_attach_by_tty(_caller_terminal_tty(), command)
    if failure:
        reporter.warning(
            "terminal", f"iTerm2 split failed ({failure}); the session keeps running detached: {attach_hint}"
        )
        return
    reporter.phase("session").outcome(f"{session_name} attached in an iTerm2 split pane")


@_launch_lock.released_on_return
def _preflight_direnv(
    *, config: dict, dry_run: bool, project: str, project_prefix_override: str, remote: bool, reporter: LaunchReporter
) -> None:
    """Check direnv for the repository the session runs in, installing it unless this is a dry run."""
    # A dry run reports what is missing but installs nothing.
    # -p names the repo the session runs in, so its .envrc decides, not the cwd's.
    _direnv_root = Path.cwd()
    if project and not remote:
        try:
            aliases = _config.get_project_aliases(project=project, prefix=project_prefix_override)
            _named_dir = _config._find_project_dir(_config.resolve_project_alias(project, aliases))
        except _config.ProjectPrefixError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
        if _named_dir.is_dir():
            _direnv_root = _named_dir
    _direnv_result = _direnv_setup.ensure_direnv(_direnv_root, config, auto_install=not dry_run)
    # ensure_direnv reports its own installs and remediation through the active
    # reporter; the fast no-op is verbose-only so a routine launch is not told
    # about a check that took milliseconds and changed nothing.
    if _direnv_result.installed:
        reporter.detail("direnv", _direnv_result.detail or "ready")


def _resolve_remote_host(*, config: dict, is_remote: bool, remote: bool, remote_machine: str, reporter: LaunchReporter):
    """Resolve the machine a remote launch targets, and report the launch's host line."""
    resolved_machine: _remote_machines.RemoteMachine | None = None
    remote_cfg: dict | None = None
    remote_alias = ""
    typed_remote_alias = ""
    if remote:
        try:
            resolved_machine, remote_cfg, remote_alias, typed_remote_alias = (
                _remote_machines.resolve_or_pick_remote_machine(
                    config,
                    remote_machine,
                    interactive=_config._can_prompt(),
                )
            )
        except _remote_machines.RemoteMachineCancelledError as exc:
            reporter.error("request", str(exc))
            sys.exit(130)
        except _config.RemoteMachineError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
    reporter.phase("host").outcome(
        _launch_hosts_text(
            remote_cfg,
            remote_alias,
            is_remote=is_remote,
            remote_machine=resolved_machine,
            requested_alias=typed_remote_alias,
        )
    )
    return remote_cfg, remote_alias


def _resolve_project_prefix(
    *,
    is_remote: bool,
    name: str,
    project: str,
    project_prefix_override: str,
    remote: bool,
    reporter: LaunchReporter,
    resume: bool,
):
    """Resolve the launch's project and its task prefix, refusing an unresolvable one before any probe."""
    if remote and not project and not project_prefix_override and name:
        try:
            inferred_project = _infer_remote_project_from_name(name, resume=resume)
        except _config.ProjectPrefixError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
        if inferred_project:
            project = inferred_project

    if project_prefix_override:
        try:
            project_prefix = _config.validate_task_prefix(project_prefix_override)
        except (_config.ProjectPrefixError, _session_naming.NamingConventionError) as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
    elif project:
        # An explicit project always derives its prefix from that project's
        # registered root, whether the session is local or remote.
        if "/" in project or "\\" in project:
            reporter.error("request", "--project name must not contain path separators")
            sys.exit(1)
        try:
            aliases = _config.get_project_aliases(project=project)
            _lp_name = _config.resolve_project_alias(project, aliases)
            project_prefix = _config.resolve_project_prefix_by_name(_lp_name)
        except _config.ProjectPrefixError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
    else:
        # No explicit project and no prefix override: the prefix would be derived
        # from cwd. If cwd isn't a resolvable project (not under ~/projects, not
        # registered, not inside an existing ai session), fail loudly instead of
        # fabricating a session from an unrelated directory (the old silent
        # "myproject"/cwd-derived fallback). Escape hatch: pass -p <project>.
        if not is_remote and not _session.is_current_project_resolved():
            reporter.error(
                "request",
                "no task prefix is registered for this repository.\n"
                f"  cwd: {Path.cwd()}\n"
                "  Fix: register the repository once, then retry:\n"
                f"    ai register -p {Path.cwd()} -x PREFIX",
            )
            sys.exit(1)
        try:
            project_prefix = _session.get_project_prefix()
        except _config.ProjectPrefixError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
    if is_remote and project:
        try:
            _config.validate_remote_project(project, project_prefix)
        except _config.ProjectPrefixError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
    return project, project_prefix


def _preflight_tmux(
    *,
    bare: bool,
    detached: bool,
    dry_run: bool,
    remote: bool,
    reporter: LaunchReporter,
    split: bool,
    tmux_reason: str,
    tmux_report_wanted: bool,
):
    """Decide whether tmux can host this session, degrading to bare or refusing before anything exists."""
    tmux_auto_installed: str | None = None
    # Bare because tmux turned out unusable, as opposed to bare because it was
    # asked for. The two need different reports: a requested bare launch must
    # invoke tmux zero times, while a degraded one has already invoked it and owes
    # the operator the reason it could not be used.
    tmux_degraded = False
    _tmux_refusal = None if bare or remote else tmux_binary.resolve().refusal
    if _tmux_refusal:
        if detached:
            raise RuntimeError(_tmux_refusal)
        reporter.error(
            "tmux",
            f"{_tmux_refusal}\n  Nothing was created. Or launch with -b/--bare, which uses no tmux at all.",
        )
        sys.exit(1)

    if not bare and not remote and not _tmux_setup.tmux_runs():
        if detached:
            raise RuntimeError("detached replay requires a working tmux executable")
        # No package manager installs a tmux on Windows unattended (psmux, the native
        # one, and a WSL/MSYS2/Cygwin tmux are installed by hand), so fall straight
        # through to bare without a notice; every other platform gets a
        # repair-then-install attempt and then the same fallback, loudly.
        if sys.platform == "win32":
            bare = True
            tmux_reason = _engine_command._WINDOWS_NO_TMUX
        else:
            _tmux_present_before = _tmux_setup.tmux_present()
            _tmux_install = _tmux_setup.ensure_tmux(auto_install=not dry_run)
            # Degrade on `unusable`, never on `not installed`. The difference is
            # positive evidence: a tmux absent from PATH, or one that names a
            # shared library it cannot load, is established to be unusable. A tmux
            # that simply did not answer `-V` in the expected shape is not, and
            # trading detach/reattach away over an unparsed version string would
            # be a worse bug than the one this preflight exists to catch.
            bare = _tmux_install.unusable
            tmux_degraded = bare
            if _tmux_install.installed and _tmux_install.tool != "loader-path":
                # Only a package-manager route is an install. The loader repair
                # puts nothing on the machine, and it has already printed its own
                # accurate line naming the library and the directory -- reporting
                # it as "auto-installed via loader-path" claimed a mutation that
                # never happened.
                tmux_auto_installed = _tmux_install.tool
            elif _tmux_install.unusable and _tmux_present_before:
                tmux_reason = "tmux is installed but cannot load a shared library it needs"
            elif _tmux_install.unusable:
                tmux_reason = "tmux is absent and could not be installed unattended"

    # A tmux that RUNS can still be unable to expand format strings, and every
    # ownership guarantee in this launcher is built on `#{session_id}`: such a build
    # answers `new-session -P -F '#{session_id}'` with the literal `#session_id`, so
    # the opaque id and the generation marker are both unobtainable and the session
    # cannot be fenced for a later kill.
    #
    # Degrading HERE is the whole point. Before this, the condition surfaced at
    # `new-session` — after the worktree had been created, synchronized and
    # registered — so every attempt exited 1 and left a worktree, a registry entry
    # and possibly a live session the operator had to remove by hand. Deciding it
    # in the preflight is the same ordering the version refusal above relies on.
    #
    # SCOPE, stated rather than implied: this covers the case where a tmux server
    # is ALREADY RUNNING, which is one read-only query. It deliberately does not
    # start a server to find out — `formats_expand` defaults `allow_probe=False`
    # because a session-creating call in a launch preflight is exactly what the
    # suite's mocked tmux boundary rejects, and rightly so. With no server running
    # the condition is still only discoverable at `new-session`, which reports it
    # accurately and exits; auto-falling back to bare from that point needs the
    # launch flow restructured and is tracked separately.
    #
    # It is explicitly NOT a version mismatch, and must not be reported as one: a
    # server freshly started by the same client answers `#version` too, so the
    # "restart the server so its version matches" remedy cannot work. Measured on an
    # MSYS2 build: with no server running beforehand, a brand-new server returned
    # `#session_id`, `#version`, `#pid` and `#session_name` while a plain literal
    # came back verbatim.
    if not bare and not remote and _tmux_setup.formats_expand() is False:
        if detached:
            raise RuntimeError("detached replay requires tmux format support")
        bare = True
        tmux_degraded = True
        tmux_reason = (
            "tmux runs but does not expand format strings, so session ownership "
            "cannot be established (a server restart does not change this)"
        )

    if split and bare:
        reporter.warning(
            "terminal",
            f"{_session_identity.SPLIT_OPTS[1]} needs a tmux session, and this launch runs bare"
            f"{f' ({tmux_reason})' if tmux_reason else ''}, so nothing is split",
        )

    # One block per launch: presence, path, client version, the running server's
    # version, the resolved mode and its reason. stderr so it never contaminates
    # anything parsing stdout. Client and server are separate lines on purpose --
    # the server answers every format query, so a client-only version would state
    # a compatibility that may not hold mid-upgrade.
    _tmux_socket: str | None = None
    if tmux_report_wanted:
        # A bare launch queries no version: it must invoke tmux zero times,
        # which test_bare_worktree pins and which is the right contract --
        # bare mode has already decided tmux is not part of this session. A
        # DEGRADED bare launch is the exception: it reached tmux already, and
        # reporting "version not queried" for a binary we just watched fail would
        # hide the one fact the operator needs.
        _tmux_report = _tmux_setup.probe(query_versions=not bare or tmux_degraded)
        for _tmux_phase, _tmux_outcome in _tmux_setup.report_lines(
            report=_tmux_report,
            bare=bare,
            reason=tmux_reason,
            auto_installed=tmux_auto_installed,
        ):
            if _tmux_phase == "Warning":
                reporter.warning("tmux", _tmux_outcome)
            else:
                reporter.phase(_tmux_phase).outcome(_tmux_outcome)

        # REFUSE before creating anything when the client and the running server
        # are different versions. Measured 2026-09-06: with a
        # NEWER client against an OLDER live server, `new-session -d` SUCCEEDED
        # and the attach then died with `open terminal failed: not a terminal`,
        # so five sessions were created that the operator could not enter. Every
        # one had to be found and killed by hand.
        #
        # Deliberately version-agnostic, and kept that way on purpose: the check
        # is client != server, never a named pair. The harness replaced its own
        # exact-version tmux allowlist with a floor on 2026-09-06 because naming
        # builds in code is precisely what kept locking hosts out of the compact
        # send path -- an allowlist that recurred four times across two
        # subsystems. Do not reintroduce a version literal here.
        #
        # Refusing is strictly better than warning, and it has to happen HERE:
        # once the session exists, the damage (an unreachable session holding a
        # worktree and a task namespace) is already done. A warning printed
        # beside a successful-looking launch is the shape that produced the
        # incident.
        if _tmux_report.versions_disagree:
            _tmux_socket = None if bare else _tmux_report.upgrade_socket
            if _tmux_socket is None:
                reporter.error(
                    "tmux",
                    f"{_tmux_report.kind} client is "
                    f"{_tmux_report.client_version} ({_tmux_report.path}) but the running server is "
                    f"{_tmux_report.server_version}.\n"
                    "  With more than one tmux installed, the server may belong to the other one: stop it\n"
                    "  with that tmux's own `tmux kill-server`, and keep one tmux first on PATH.\n"
                    "  A session created now would be unattachable: the server "
                    "accepts new-session, then the\n"
                    "  attach fails with 'open terminal failed: not a terminal', "
                    "leaving a session you cannot enter.\n"
                    "  A tmux server keeps its version until its LAST session "
                    "exits, so either:\n"
                    "    - exit every session on the running server, then relaunch "
                    "(it restarts at the client's version), or\n"
                    "    - launch with -b/--bare, which uses no tmux at all.",
                )
                sys.exit(1)
            reporter.phase("tmux").outcome(
                f"launching on fallback socket {_tmux_socket} while default server stays on {_tmux_report.server_version}"
            )
    _tmux_cmd = tmux_binary.command(socket=_tmux_socket) if _tmux_socket else None
    return bare, tmux_reason, _tmux_socket, _tmux_cmd


def _resolve_compact_transport(
    *, agy_print_mode: bool, bare: bool, config: dict, remote: bool, reporter: LaunchReporter, tmux_reason: str
):
    """Settle the transport the session's auto-compact prompt goes through, refusing a launch that has none."""
    compact_transport = None
    if not remote and not agy_print_mode:
        compact_transport = _compact_transport.resolve(
            tmux_usable=not bare,
            tmux_detail=tmux_reason,
            config=config,
        )
        if compact_transport.must_refuse:
            reporter.error("compact", _compact_transport.refusal_message(compact_transport))
            sys.exit(1)
        # A platform-limited launch is a detail, not a warning: nothing the operator
        # can do at launch clears it, so repeating it on every launch is noise. It
        # stays discoverable in `ai doctor`, in `-v` launches and in the launch log.
        if compact_transport.platform_limited:
            reporter.detail("compact", _compact_transport.advisory_message(compact_transport))
        else:
            reporter.detail("compact", compact_transport.detail)
    return compact_transport


def _check_engine_prerequisites(
    *,
    agy_argv: list[str],
    agy_cmd: str,
    configured_pi_provider: str | None,
    dry_run: bool,
    engine: str,
    extra_args: "list[str]",
    pi_model: str | None,
    remote: bool,
    reporter: LaunchReporter,
):
    """Refuse a launch whose engine executable or arguments cannot run, and return the agy sign-in cache token."""
    if engine == "p" and not shutil.which("pi"):
        reporter.error("request", "pi executable not found on PATH. Install pi, then retry.")
        sys.exit(1)
    if engine == "p":
        try:
            _pi_session.validate_launch_args(pi_model=pi_model, extra_args=extra_args)
        except _pi_session.PiLaunchArgError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
        pi_warning = _pi_session.omitted_provider_warning(
            configured_provider=configured_pi_provider,
            pi_model=pi_model,
            extra_args=extra_args,
        )
        if pi_warning:
            reporter.warning("mode", pi_warning)
    if engine == "cx" and not shutil.which("codex"):
        reporter.error("request", "codex executable not found on PATH. Install Codex, then retry.")
        sys.exit(1)
    if engine == "g":
        try:
            _agy_session.validate_launch_args([*agy_argv[1:], *extra_args])
        except _agy_session.IdentityError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
    agy_sign_in_token: str | None = None
    if engine == "g" and not remote and not dry_run:
        if not agy_argv or not shutil.which(agy_argv[0]):
            reporter.error(
                "request",
                f"Antigravity executable {agy_cmd!r} not found on PATH. "
                "Install agy or set [agy] command in config.toml, then retry.",
            )
            sys.exit(1)
        refusal = _agy_session.subscription_refusal(executable=agy_argv[0])
        if refusal:
            reporter.error("request", refusal)
            sys.exit(1)
        agy_sign_in_token = _agy_session.sign_in_cache_token(agy_argv[0])
    return agy_sign_in_token


def _launch_on_remote_host(
    *,
    allow_partial_migration: bool,
    bare: bool,
    config: dict,
    confined: bool,
    dry_run: bool,
    engine: str,
    extra_args: "list[str]",
    launch_log: LaunchLog | None,
    name: str,
    naming: "_session_identity._NamingRequest | None",
    project: str,
    project_prefix: str,
    remote_alias: str,
    remote_args: "list[str] | None",
    remote_cfg: dict | None,
    remote_perm_args: list[str],
    reporter: LaunchReporter,
    resume: bool,
) -> None:
    """Hand the launch to the remote host over mosh or SSH; the local launch never continues past it."""
    if remote_cfg is None:
        raise RuntimeError("remote machine was not resolved")
    host = remote_cfg.get("host", "")
    if not host:
        # Most often this is the command typed on the wrong machine (on the remote
        # itself, which has no remote of its own), so say where it ran and both ways out.
        reporter.error(
            "remote",
            "[remote] host not set in ~/.config/ai-cli-utils/config.toml.\n"
            f"  -R launches the session on the configured remote host, and this machine "
            f"({_config.detect_machine_profile()['host_id']}) has none.\n"
            "  To launch here, drop -R. To launch on the remote, run the command from the client machine.",
        )
        sys.exit(1)
    user = remote_cfg.get("user", "ubuntu")
    port = str(remote_cfg.get("port", 22))
    id_file = remote_cfg.get("identity_file", "")
    transport = remote_cfg.get("transport", "mosh")
    raw_project = project or _config.get_current_project_name()
    try:
        aliases = _config.get_project_aliases(project=raw_project, prefix=project_prefix)
    except _config.ProjectPrefixError as exc:
        reporter.error("request", str(exc))
        sys.exit(1)
    if project and ("/" in project or "\\" in project):
        reporter.error("request", "--project name must not contain path separators")
        sys.exit(1)
    remote_project = _config.resolve_project_alias(raw_project, aliases)
    # When -p is provided, derive prefix from the target project's task_prefix
    if project:
        try:
            remote_prefix = _config.resolve_project_prefix_by_name(remote_project)
        except _config.ProjectPrefixError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
    else:
        remote_prefix = project_prefix
    # vpn_host: direct-IP host used for SSH when VPN is active (bypasses Tailscale/WireGuard
    # which becomes unreachable when a split-tunneling VPN like Mullvad takes over routing).
    # Falls back to host when not set.
    vpn_host = remote_cfg.get("vpn_host", "") or host

    # THE remote dry-run exit, placed before any network I/O (not even the
    # read-only shell probe below): everything from this point on either
    # talks to the remote host or hands off to it. Mirrors the local dry-run
    # exit's placement rule (see the comment on that check) -- one return
    # above every remote side effect, not a guard bolted onto each one.
    if dry_run:
        _remote_launch._print_remote_launch_plan(
            engine=engine,
            user=user,
            host=host,
            vpn_host=vpn_host,
            port=port,
            transport=transport,
            remote_project=remote_project,
            remote_prefix=remote_prefix,
            name=name,
            resume=resume,
            bare=bare,
            remote_args=remote_args or [],
            confined=confined,
            permission_args=remote_perm_args,
        )
        return

    # KEEPALIVE on the one connection that is long-lived. This is HARDENING, and
    # explicitly NOT the fix for a dropped link ending the session -- saying so because the obvious reading
    # is wrong. `ssh -G` against the reporting operator's own configured target already
    # resolved `serveraliveinterval 30` and `serveralivecountmax 3` out of their
    # ssh_config, so the drop they reported was not caused by a missing keepalive.
    # `transport.run_ssh_with_reconnect` is what actually addresses that report.
    #
    # Setting them here regardless is still worth doing: it makes this tool's behaviour
    # independent of whatever ~/.ssh/config a given machine happens to carry, and an
    # established session otherwise sends nothing while the operator reads rather than
    # types, which is what lets an idle-flow reaper -- a NAT, a corporate firewall, a
    # managed channel's idle timeout -- collect it. Every other ssh invocation in this
    # function sets ConnectTimeout, which bounds *setup* and says nothing about an
    # established session; tunnel.py already set exactly this pair for its own
    # short-lived forward.
    #
    # Configurable because no single value serves both a 20-minute reaper and a
    # 60-second one, and an operator on a hostile network should not have to edit
    # source to survive it.
    alive_interval = remote_cfg.get("server_alive_interval", 30)
    alive_count_max = remote_cfg.get("server_alive_count_max", 3)
    connect_timeout = remote_cfg.get("connect_timeout", 10)
    ssh_args = [
        "ssh",
        "-t",
        "-p",
        port,
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        f"ServerAliveInterval={alive_interval}",
        "-o",
        f"ServerAliveCountMax={alive_count_max}",
    ]
    # ConnectTimeout=10 bounds the shell probe + session allocation
    # preflight the same way mosh_args's own ConnectTimeout does below --
    # neither should hang silently when the host is unreachable.
    preflight_ssh_args = ["ssh", "-T", "-p", port, "-o", "ConnectTimeout=10"]
    if id_file:
        identity_file = str(Path(id_file).expanduser())
        ssh_args += ["-i", identity_file]
        preflight_ssh_args += ["-i", identity_file]
    ssh_args.append(f"{user}@{vpn_host}")
    preflight_ssh_args.append(f"{user}@{vpn_host}")
    with reporter.phase("remote", "probing configured host") as _remote_phase:
        remote_shell = _remote_launch._resolve_remote_shell(preflight_ssh_args)
        _remote_phase.outcome("host ready")
    # A write, unlike the read-only shell probe above it -- it runs `ai
    # update` on the remote host. Unconditional here because the remote
    # dry-run exit above already returned before this line is ever reached.
    with reporter.phase("update", "syncing remote ai-cli-utils") as _update_phase:
        _remote_update_ok, _remote_update_detail = _remote_launch._update_remote_ai_cli(
            preflight_ssh_args, remote_shell
        )
        _update_phase.outcome(_remote_update_detail if _remote_update_ok else f"skipped ({_remote_update_detail})")
    if not _remote_update_ok:
        reporter.warning(
            "update",
            f"remote ai-cli-utils update did not complete ({_remote_update_detail}); "
            "continuing to session allocation against a possibly stale remote version.",
        )
    # Prepend ~/.local/bin to PATH so `ai` is found on the remote side even
    # when the shell is a non-interactive login shell (<remote_shell> -l -c)
    # that does not source the shell's rc file where the uv env PATH setup
    # typically lives.
    remote_cmd = f'export PATH="$HOME/.local/bin:$PATH"; ai {engine} --is-remote --project-prefix {shlex.quote(remote_prefix)} --project {shlex.quote(remote_project)}'
    # The firstmate arguments (``--firstmate`` and its home options): the remote
    # ``ai`` resolves, checks and registers the chief against its own machine.
    for _remote_arg in remote_args or []:
        remote_cmd += f" {shlex.quote(_remote_arg)}"
    if resume:
        remote_cmd += " --resume"
    if confined:
        remote_cmd += " --confined"
    for _perm_arg in remote_perm_args:
        remote_cmd += f" {shlex.quote(_perm_arg)}"
    if allow_partial_migration:
        remote_cmd += f" {_session_identity.ALLOW_PARTIAL_MIGRATION_OPTS[1]}"
    # The local wrapper owns transport state, an iTerm profile, and its
    # cleanup command.  It must use the exact session identity the remote
    # launch will create.  Guessing ``...-1`` for unnamed launches made all
    # wrappers to a host share those resources even though the remote tmux
    # sessions were separately numbered. A numeric slot is asked about too: the
    # remote host joins its own host alias into the name, and only it knows that
    # alias or which session (a migrated one, or one named before the alias joined
    # the name) the slot resolves to. Composing `<engine>-r-<prefix>-<slot>` here
    # titled the pane and keyed the transport after a session that does not exist.
    remote_session_id = ""
    # An unnumbered chief request (`ai c -F -R`, `ai c chief -R`) means whichever
    # chief the remote host has, which only that host's registration can say: a slot
    # allocated here would be the next free index, a second chief the remote refuses.
    # A -N/--name chief is left to the remote host too, which checks its running chief
    # before it reserves the name; the name rides in remote_args.
    remote_picks_chief = "--firstmate" in (remote_args or []) and (
        bool(naming and naming.custom) or not _firstmate.is_numbered_slot(_firstmate.chief_slot(name))
    )
    # The tmux session the pane is titled after. For an unnumbered chief only the remote
    # host knows it, so it is asked; the placeholder below stands in when it cannot say.
    remote_pane_session = ""
    if remote_picks_chief:
        remote_pane_session = _remote_launch._request_remote_chief_session(
            preflight_ssh_args, remote_shell, remote_args or []
        )
        reporter.phase("session").outcome(f"{remote_pane_session or name} (the remote host selects its chief)")
    else:
        # With -r the remote host is asked for the existing session NAME names, and it
        # refuses rather than reserving one when there is none.
        _effective_naming = naming or _session_identity._NamingRequest()
        _session_step = "finding the remote session to resume" if resume else "allocating remote session"
        from .. import name_prompt as _name_prompt

        with reporter.phase("session", _session_step) as _session_phase:
            try:
                if not resume and _effective_naming.custom:
                    _io = _name_prompt.PromptIO(
                        terminal=_config._can_prompt(),
                        ask=_session_identity._prompt_line,
                        say=lambda message: reporter.warning("session", message),
                    )

                    def _allocate_remote(candidate: str | None, allow_override: bool) -> tuple[str, str]:
                        req = (
                            replace(_effective_naming, custom=candidate, allow_name=allow_override)
                            if candidate is not None
                            else replace(_effective_naming, custom=None, allow_name=False, session_names=True)
                        )
                        return _remote_launch._request_remote_session_allocation(
                            preflight_ssh_args,
                            engine,
                            remote_prefix,
                            name,
                            remote_shell,
                            [*_session_identity._naming_cli_args(req), "--project", remote_project],
                        )

                    remote_session_id, remote_ai_name = _name_prompt.choose_remote_by_hand(
                        _effective_naming.custom,
                        io=_io,
                        allocate=_allocate_remote,
                        allow_name=_effective_naming.allow_name,
                    )
                else:
                    remote_session_id, remote_ai_name = _remote_launch._request_remote_session_allocation(
                        preflight_ssh_args,
                        engine,
                        remote_prefix,
                        name,
                        remote_shell,
                        [
                            *_session_identity._naming_cli_args(_effective_naming),
                            "--project",
                            remote_project,
                            *(["--firstmate"] if "--firstmate" in (remote_args or []) else []),
                            *(["--resume"] if resume else []),
                        ],
                    )
            except _name_prompt.PromptExit as exc:
                reporter.error("session", exc.message)
                sys.exit(exc.code)
            except RuntimeError as exc:
                reporter.error("session", str(exc))
                sys.exit(1)
            _new_note = (
                None if resume else _session_identity._new_session_note(engine, name, remote_prefix, remote_ai_name)
            )
            _session_phase.outcome(_new_note or f"resolved {remote_session_id}")
    if launch_log is not None and remote_session_id:
        launch_log.rekey(remote_session_id)
    if remote_session_id:
        for _naming_arg in _session_identity._remote_launch_naming_args(naming or _session_identity._NamingRequest()):
            remote_cmd += f" {_naming_arg}"
        remote_cmd += f" {shlex.quote(remote_session_id)}"
    elif name:
        remote_cmd += f" {shlex.quote(name)}"
    if engine == "g" and extra_args:
        remote_cmd += " -- " + " ".join(shlex.quote(arg) for arg in extra_args)
    remote_diagnostic_file = f".local/state/ai-cli-utils/transport-errors/{uuid_module.uuid4().hex}.stderr"
    mosh_remote_cmd = _remote_launch._mosh_remote_command(remote_cmd, remote_diagnostic_file)
    # Emit iTerm2 profile/color before mosh/ssh takes over the pane.
    # mosh blocks all \033]1337; sequences from the remote side, so this
    # is the only opportunity to set the profile and tab color.
    _r_ai_name = (
        remote_session_id
        or remote_pane_session
        or _session._new_session_display_name(engine, remote_prefix, name, True)
    )
    _iterm2_remote_slot = _iterm2._assign_iterm2_color_slot(_r_ai_name, engine)
    _iterm2._emit_iterm2_profile_setup(
        _r_ai_name,
        engine,
        _r_ai_name,
        slot=_iterm2_remote_slot,
        vscode_authority=remote_cfg.get("vscode_authority"),
    )

    _cleanup_cmd = ["ai", "internal", "cleanup-session-files", _r_ai_name]
    # The ssh_config/remote-machine ALIAS only: the registry never holds a host, user
    # or key path, and relaunch_argv is the `ai` command line, never this ssh one.
    _registry_remote = {"alias": remote_alias, "session": _r_ai_name}
    ssh_remote_cmd = _remote_launch._mosh_remote_command(remote_cmd, remote_diagnostic_file)
    ssh_args.append(f"{remote_shell} -l -c {shlex.quote(ssh_remote_cmd)}")

    diagnostic_ssh_args = ["ssh", "-T", "-p", port, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if id_file:
        diagnostic_ssh_args += ["-i", str(Path(id_file).expanduser())]
    ssh_diagnostic_args = [*diagnostic_ssh_args, f"{user}@{vpn_host}"]
    diagnostic_ssh_args.append(f"{user}@{host}")

    # Build mosh_args unconditionally — needed for both initial connection
    # and for reconnecting after a VPN drop while on SSH.
    # mosh always uses the primary host (Tailscale/LAN) since it only runs without VPN.
    # ConnectTimeout=10 on the SSH phase ensures mosh fails fast (error + exit) instead
    # of hanging silently for ~2 minutes when the host is unreachable (e.g. Tailscale down).
    mosh_args = ["mosh"]
    _mosh_ssh = "ssh -o ConnectTimeout=10"
    if port != "22":
        _mosh_ssh += f" -p {port}"
    if id_file:
        _mosh_ssh += f" -i {shlex.quote(str(Path(id_file).expanduser()))}"
    mosh_args += ["--ssh", _mosh_ssh]
    mosh_args.append(f"{user}@{host}")
    mosh_args += ["--", remote_shell, "-l", "-c", mosh_remote_cmd]

    _remote_terminal_exits = (
        frozenset({_agy_session.EXIT_PRINT_EMPTY, _transport.REMOTE_LAUNCH_REFUSED_EXIT})
        if engine == "g"
        else _transport.DEFAULT_REMOTE_TERMINAL_EXIT_CODES
    )

    if transport == "mosh":
        reporter.phase("transport").outcome("mosh selected")
        _transport._ensure_vpn_watcher(config)
        import asyncio as _asyncio

        _record_id = _track_launch(reporter, kind="remote", name=name, session_name=_r_ai_name, remote=_registry_remote)
        _on_clean_exit = (
            functools.partial(
                _mark_session_ended,
                reporter,
                _record_id,
                kind="remote",
                name=_r_ai_name,
                remote_alias=_registry_remote.get("alias"),
                remote_session=_registry_remote.get("session"),
                launcher_pid=os.getpid(),
            )
            if _record_id
            else None
        )
        try:
            reporter.handoff(engine=_engine_command._engine_display_name(engine), session=_r_ai_name)
            _transport_code = _asyncio.run(
                _transport._run_transport_loop(
                    ssh_args,
                    mosh_args,
                    _cleanup_cmd,
                    _r_ai_name,
                    config,
                    tailscale_host=host,
                    diagnostic_ssh_args=diagnostic_ssh_args,
                    remote_diagnostic_file=remote_diagnostic_file,
                    on_exit_receipt=(lambda: _remote_launch._receive_remote_exit(_record_id)) if _record_id else None,
                    on_clean_exit=_on_clean_exit,
                    ssh_diagnostic_args=ssh_diagnostic_args,
                    terminal_exit_codes=_remote_terminal_exits,
                    record_id=_record_id,
                )
            )
        finally:
            _transport._maybe_stop_vpn_watcher()
        sys.exit(_transport_code or 0)
    else:
        # Pure SSH transport — no VPN switching.
        if shutil.which(ssh_args[0]) is None:
            reporter.error("transport", _remote_launch._missing_ssh_message(ssh_args[0]))
            sys.exit(127)
        reporter.phase("transport").outcome(
            "SSH selected (Windows has no SIGHUP: closing the window skips the exit cleanup; detach instead)"
            if sys.platform == "win32"
            else "SSH selected"
        )
        _record_id = _track_launch(reporter, kind="remote", name=name, session_name=_r_ai_name, remote=_registry_remote)
        reporter.handoff(engine=_engine_command._engine_display_name(engine), session=_r_ai_name)
        # Runs the session in-process instead of `execvp`-ing a shell.
        # The exec was what made this path fragile: it replaced this process, so a
        # dropped connection ended the session outright and left no Python behind to
        # reconnect or to hand the terminal back -- even though the remote side runs
        # under tmux and was still sitting there, detached and intact. Keeping the
        # interpreter alive costs one idle parent process and buys bounded reattach
        # plus a real `finally`. The mosh path has always looped like this.
        sys.exit(
            _transport.run_ssh_with_reconnect(
                ssh_args,
                _cleanup_cmd,
                max_attempts=remote_cfg.get("reconnect_attempts", 10),
                backoff_seconds=remote_cfg.get("reconnect_backoff", 2.0),
                stable_seconds=remote_cfg.get("reconnect_stable_seconds", 300),
                outcome_path=_transport.transport_outcome_path(_r_ai_name),
                **_transport.outage_wait_settings(remote_cfg),
                # A partial, not a lambda: pyright narrows `_record_id` here in the
                # conditional, but not inside a closure in a function this large.
                on_clean_exit=(
                    functools.partial(
                        _mark_session_ended,
                        reporter,
                        _record_id,
                        kind="remote",
                        name=_r_ai_name,
                        remote_alias=_registry_remote.get("alias"),
                        remote_session=_registry_remote.get("session"),
                        launcher_pid=os.getpid(),
                    )
                    if _record_id
                    else None
                ),
                on_exit_receipt=(lambda: _remote_launch._receive_remote_exit(_record_id)) if _record_id else None,
                diagnostic_ssh_args=ssh_diagnostic_args,
                remote_diagnostic_file=remote_diagnostic_file,
                terminal_exit_codes=_remote_terminal_exits,
                record_id=_record_id,
            )
        )


def _enter_launch_directory(
    *,
    bare: bool,
    config: dict,
    dry_run: bool,
    engine: str,
    is_remote: bool,
    name: str,
    project: str,
    project_prefix: str,
    replay_recipe: dict | None,
    reporter: LaunchReporter,
    take_over: bool,
) -> None:
    """Change into the directory the session runs from: the replay's, the reattached session's, or the project's."""
    if replay_recipe is not None:
        os.chdir(replay_recipe["cwd"])
    elif is_remote:
        # Resolve the same target used below before requiring the project selected
        # for a fresh launch. Reattach must use the existing session's checkout.
        remote_session_exists = False
        if name and not bare:
            try:
                remote_naming = _session_naming.resolve_launch_naming(
                    project_prefix, config, prompt=True, dry_run=dry_run
                )
                remote_session_id, remote_ai_name = _session.build_session_name(
                    engine,
                    remote_naming.prefix,
                    name,
                    config,
                    is_remote=True,
                    legacy_prefix=remote_naming.legacy_prefix,
                )
            except (_session_naming.HostAliasError, _session.SessionSlotAmbiguityError) as exc:
                reporter.error("session", str(exc))
                sys.exit(1)
            remote_session_exists = remote_session_id in _session._tmux_session_names()
            if not remote_session_exists:
                _session_identity._guard_stopped_local_home(
                    engine, remote_session_id, remote_ai_name, take_over=take_over, dry_run=dry_run, reporter=reporter
                )
        if remote_session_exists:
            from ..canonical_worktrees import (
                CanonicalWorktreeRegistryError,
                _load_registry,
                get_canonical_worktree_registry_path,
            )

            try:
                # The public path-only reader cannot identify a session. Reuse the
                # validated loader rather than parsing a second registry format.
                entries = _load_registry(get_canonical_worktree_registry_path())["worktrees"]
                # Match the entry by either name the session goes by, whatever engine
                # wrote it. The registry is keyed by PATH and each registration
                # overwrites the entry's engine and name, so the launcher's own
                # `(c, c-r-<ai_name>)` is replaced moments later by the environment's
                # SessionStart hook writing `(claude-session-start, <ai_name>)` --
                # the shape a real host almost always holds. The engine
                # scopes nothing here: ai_name has no engine segment, so every engine's
                # session in one slot shares one worktree, and the prefixed name
                # already carries its engine.
                session_keys = {remote_session_id.casefold(), remote_ai_name.casefold()}
                session_paths = {
                    Path(entry["path"])
                    for entry in entries
                    if str(entry.get("session_name", "")).casefold() in session_keys
                }
                if len(session_paths) > 1:
                    raise CanonicalWorktreeRegistryError(f"multiple canonical worktrees for {remote_session_id}")
                if session_paths:
                    reattach_dir = session_paths.pop()
                else:
                    # Sessions launched without worktrees (or before registration
                    # was introduced) still have a tmux-owned pane directory. A dead
                    # pane reports no current path, only the one it started in --
                    # the directory its launch stood in, which is where a relaunch
                    # (it recreates a dead session) must stand too.
                    result = subprocess.run(
                        tmux_binary.argv(
                            "display-message",
                            "-p",
                            "-t",
                            f"={remote_session_id}:",
                            "#{?pane_current_path,#{pane_current_path},#{pane_start_path}}",
                        ),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if result.returncode != 0 or not result.stdout.strip():
                        raise CanonicalWorktreeRegistryError(f"cannot resolve directory for {remote_session_id}")
                    reattach_dir = Path(result.stdout.strip())
                os.chdir(reattach_dir)
            except (CanonicalWorktreeRegistryError, OSError) as exc:
                reporter.error("worktree", f"cannot enter existing session directory: {exc}")
                sys.exit(1)
        if not remote_session_exists:
            raw_project, project_source = _remote_launch._resolve_remote_project(project, config)
            if raw_project:
                try:
                    aliases = _config.get_project_aliases(project=raw_project, prefix=project_prefix)
                    project_name = _config.resolve_project_alias(raw_project, aliases)
                except _config.ProjectPrefixError as exc:
                    reporter.error("request", str(exc))
                    sys.exit(1)
                project_dir = _config._find_project_dir(project_name)
                if not project_dir.is_dir():
                    _exit_missing_project_dir(project_name, project_dir, project_source, f"ai {engine} -R -p PROJECT")
                os.chdir(project_dir)
    elif project:
        # Local session with explicit -p PROJECT: cd to the project directory so that
        # worktrees and session data resolve relative to the correct root.
        # Mirrors the is_remote path above, refusal included -- an absent directory
        # strands the session in the wrong root identically either way, and only the
        # remote half of that is reachable without passing -p.
        try:
            aliases = _config.get_project_aliases(project=project, prefix=project_prefix)
            _local_project = _config.resolve_project_alias(project, aliases)
        except _config.ProjectPrefixError as exc:
            reporter.error("request", str(exc))
            sys.exit(1)
        _local_project_dir = _config._find_project_dir(_local_project)
        if not _local_project_dir.is_dir():
            _exit_missing_project_dir(_local_project, _local_project_dir, "-p/--project", f"ai {engine} -p PROJECT")
        os.chdir(_local_project_dir)


def _resolve_launch_naming(
    *,
    bare: bool,
    config: dict,
    dry_run: bool,
    engine: str,
    name: str,
    naming: "_session_identity._NamingRequest | None",
    probe: bool,
    project_prefix: str,
    project_prefix_override: str,
    replay_recipe: dict | None,
    reporter: LaunchReporter,
):
    """Resolve this host's launch naming and validate the requested name against it."""
    try:
        launch_naming = (
            _session_naming.LaunchNaming(project_prefix, project_prefix, project_prefix.rsplit("-", 1)[-1], False)
            if replay_recipe is not None
            else _session_naming.resolve_launch_naming(project_prefix, config, prompt=True, dry_run=dry_run)
        )
    except _session_naming.HostAliasError as exc:
        reporter.error("session", str(exc))
        sys.exit(1)
    try:
        if project_prefix_override:
            owner = _session.detect_repo_root()
            if owner and Path(owner).is_dir():
                registered_alias = _session_naming.registered_repo_alias(Path(owner))
                if project_prefix.lower() != registered_alias:
                    raise _session_naming.naming_refusal(
                        "repo alias", project_prefix, f"use {registered_alias!r} for the owning repository"
                    )
        legacy_titles = []
        legacy_repo = None
        requested_title = _session_naming.launch_title(name)
        if requested_title.startswith(f"{project_prefix.lower()}-") and launch_naming.legacy_prefix:
            legacy_titles = (
                [_session._session_slot_name(engine, item) for item in _session._tmux_session_names()]
                if not bare
                else []
            )
            legacy_repo = Path(_session.detect_repo_root() or _config._project_root(Path.cwd()))
            if (legacy_repo / ".worktrees" / requested_title).is_dir():
                legacy_titles.append(requested_title)
        # Probe dispatch prepends its own marker to the user's slot or label.
        _session_naming.validate_launch_input(
            name.partition("-")[2] if probe else name,
            repo_alias=project_prefix.lower(),
            host_alias=_session_naming.resolve_host_alias() if replay_recipe is not None else launch_naming.host_alias,
            legacy_titles=legacy_titles,
            legacy_repo=legacy_repo,
        )
        if naming and naming.custom:
            _session_naming.validate_session_text(naming.custom)
    except _session_naming.HostAliasError as exc:
        reporter.error("session", str(exc))
        sys.exit(1)
    return launch_naming


def _print_dry_run_plan(
    *,
    resume_root_path: Path | None,
    agy_cmd: str,
    bare: bool,
    config: dict,
    confined: bool,
    effective_agy_args: "list[str]",
    engine: str,
    extra_args: "list[str]",
    is_remote: bool,
    launch_log: LaunchLog | None,
    no_worktree: bool,
    permissions: _launch_permissions.LaunchPermissions,
    probe: bool,
    remote: bool,
    reporter: LaunchReporter,
    resolve_identity: Callable[..., tuple[str, str]],
    resume_target: "_session_identity._ResumeTarget | None",
    use_sandbox: bool,
) -> None:
    """Report what the launch would do, then stop above every write."""
    if resume_target is not None and resume_target.session:
        _out.emit(
            Tag.PLAN,
            "plan",
            "\n".join(
                [
                    "dry run -- nothing was created, started, or reaped.",
                    f"  engine     {_engine_command._engine_display_name(engine)}",
                    f"  action     attach to tmux session {resume_target.session}",
                    "  created    nothing",
                ]
            ),
        )
        return
    try:
        session_id, ai_name = (
            (_session_identity._session_id(engine, resume_target.title, is_remote), resume_target.title)
            if resume_target is not None
            else resolve_identity(plan_only=True)
        )
    except _session.SessionSlotAmbiguityError as exc:
        reporter.error("session", str(exc))
        sys.exit(1)
    if launch_log is not None and session_id:
        launch_log.rekey(session_id)
    _dry_run_saved_no_worktree = (
        engine == "g"
        and not no_worktree
        and resume_target is not None
        and bool(resume_target.title)
        and _session_identity._saved_agy_no_worktree_cwd(session_id, resume_root_path) is not None
    )
    _print_launch_plan(
        engine=engine,
        session_id=session_id,
        ai_name=ai_name,
        bare=bare,
        remote=remote,
        worktree_enabled=(
            config.get("worktree", {}).get("enabled", True) and not no_worktree and not _dry_run_saved_no_worktree
        ),
        sandbox=use_sandbox,
        extra_args=effective_agy_args if engine == "g" else extra_args,
        probe=probe,
        agy_command=agy_cmd,
        confined=confined,
        permissions=permissions,
    )


def _reattach_resumed_session(
    *,
    attach: bool,
    engine: str,
    is_remote: bool,
    launch_log: LaunchLog | None,
    launch_log_path: str | None,
    name: str,
    reporter: LaunchReporter,
    resume_target: "_session_identity._ResumeTarget",
    split: bool,
) -> None:
    """Attach to the running tmux session a resume resolved."""
    session = resume_target.session
    if launch_log is not None and session:
        rekeyed = launch_log.rekey(session)
        if rekeyed is not None:
            launch_log_path = str(rekeyed)
    _resume_socket: str | None = None
    _discovered = tmux_binary.discover_sockets()
    if len(_discovered) > 1:
        _resume_sockets = [
            sock
            for sock in _discovered
            if subprocess.run(
                tmux_binary.argv_for_socket(sock, "has-session", "-t", f"={session}"),
                capture_output=True,
                check=False,
            ).returncode
            == 0
        ]
        if len(_resume_sockets) > 1:
            reporter.error(
                "resume",
                f"session '{session}' exists on multiple tmux sockets ({', '.join(_resume_sockets)}); "
                f"attach explicitly with: tmux -L <socket> attach-session -t ={session}",
            )
            sys.exit(1)
        if _resume_sockets and _resume_sockets[0] != tmux_binary.DEFAULT_SOCKET:
            _resume_socket = _resume_sockets[0]
    _session_launch_state.reattach(session)
    if not is_remote:
        _track_launch(reporter, kind="local", name=name, session_name=session)
    reporter.handoff(engine=_engine_command._engine_display_name(engine), session=session)
    if _resume_socket:
        _claude_resume._resume_suspended_panes(session, socket=_resume_socket)
    else:
        _claude_resume._resume_suspended_panes(session)
    if not attach:
        if _resume_socket:
            _report_detached_launch(session, reporter, split=split, socket=_resume_socket)
        else:
            _report_detached_launch(session, reporter, split=split)
        return
    _terminal._attach_for_launch(
        session,
        session_name=session,
        is_remote=is_remote,
        launch_log_path=launch_log_path,
        socket=_resume_socket,
    )


def _reattach_live_slot_writer(
    *,
    attach: bool,
    detached: bool,
    engine: str,
    is_remote: bool,
    launch_log: LaunchLog | None,
    launch_log_path: str | None,
    name: str,
    reporter: LaunchReporter,
    session_id: str,
    split: bool,
) -> bool:
    """Reattach to the tmux session already running this slot's agy or Codex writer; return True when it did."""
    from .. import slot_writer_recovery as _slot_writer_recovery

    _slot_suffix = "agy" if engine == "g" else "codex"
    _slot_record = _config.get_xdg_state_home() / "sessions" / f"{session_id}.{_slot_suffix}.json"
    _live_owner = _slot_writer_recovery.find_live_writer_tmux_owner(_slot_record)
    if _live_owner is not None:
        if detached:
            _msg = (
                f"{_engine_command._engine_display_name(engine)} writer for {session_id} is already live "
                f"(pid {_live_owner.pid}) in tmux session '{_live_owner.session_name}'; "
                "detached launch refused to avoid a slot collision"
            )
            reporter.error("session", _msg)
            raise RuntimeError(_msg)
        if _live_owner.socket is not None:
            reporter.error(
                "session",
                f"{_engine_command._engine_display_name(engine)} writer for {session_id} is already live "
                f"(pid {_live_owner.pid}) in tmux session '{_live_owner.session_name}' on socket "
                f"{_live_owner.socket}; refusing to create a conflicting session. "
                f"Attach with `tmux -S {shlex.quote(_live_owner.socket)} attach -t ={_live_owner.session_name}`.",
            )
            sys.exit(1)
        reporter.warning(
            "session",
            f"{_engine_command._engine_display_name(engine)} writer for {session_id} is already live "
            f"(pid {_live_owner.pid}) in tmux session '{_live_owner.session_name}'; "
            "reattaching instead of creating a conflicting session.",
        )
        if launch_log is not None and _live_owner.session_name:
            rekeyed = launch_log.rekey(_live_owner.session_name)
            if rekeyed is not None:
                launch_log_path = str(rekeyed)
        _session_launch_state.reattach(_live_owner.session_name)
        if not is_remote:
            _track_launch(reporter, kind="local", name=name, session_name=_live_owner.session_name)
        reporter.handoff(engine=_engine_command._engine_display_name(engine), session=_live_owner.session_name)
        _claude_resume._resume_suspended_panes(_live_owner.session_name)
        if not attach:
            _report_detached_launch(_live_owner.session_name, reporter, split=split)
            return True
        _terminal._attach_for_launch(
            _live_owner.session_name,
            session_name=_live_owner.session_name,
            is_remote=is_remote,
            launch_log_path=launch_log_path,
        )
    return False


def _prepare_session_worktree(
    *,
    tmux_socket: str | None,
    ai_name: str,
    bare: bool,
    engine: str,
    probe: bool,
    reporter: LaunchReporter,
    sandbox: bool,
    session_id: str,
):
    """Create or reuse the session worktree, record it as canonical and synchronize it with main."""
    probe_repo = None
    # Repair backstop, early — before any git work this launch does.
    # repo_root is the shared main working tree and must never be
    # core.bare=true / carry a stale core.worktree, regardless of source
    # (leaked GIT_* env, a prior interrupted worktree op, CC's own
    # isolation:worktree tool, ...).
    for _repaired in _windows_ownership.repair_refused_repository(Path.cwd()):
        reporter.phase("worktree").outcome(
            f"gave {_repaired} back to this user: git refused it as owned by Administrators"
        )
    _repair_root = _session.detect_repo_root()
    if _repair_root:
        repair_bare_worktree_config(_repair_root)
    with reporter.phase("worktree", "creating isolated worktree") as _worktree_phase:
        try:
            worktree_result = (
                _session.create_worktree(ai_name, with_status=True, probe=True)
                if probe
                else _session.create_worktree(ai_name, with_status=True)
            )
        except RuntimeError as exc:
            reporter.error(
                "worktree",
                # Deliberately does NOT offer -W/--no-worktree as the way out: it
                # launches in the repository root, which is the exact outcome this
                # message is refusing, so advertising it here talks the user into
                # breaking session isolation to escape a message about isolation.
                f"could not create or reuse the isolated session worktree; refusing to launch in the "
                f"repository root. {exc} Re-run once the git worktree error above is resolved.",
            )
            sys.exit(1)
        if isinstance(worktree_result, tuple):
            worktree_path, worktree_created = worktree_result
        else:
            # Compatibility for callers that replace create_worktree in-process.
            worktree_path, worktree_created = worktree_result, False
        if not worktree_path:
            git_said = _windows_ownership.git_refusal(Path.cwd())
            reporter.error(
                "worktree",
                # Same reasoning as the RuntimeError branch above: -W/--no-worktree
                # is not the escape hatch from a refusal to use the repository root.
                "could not create or reuse the isolated session worktree; refusing to launch in the "
                "repository root."
                + (f" git said: {git_said}" if git_said else "")
                + " Re-run once the git worktree error is resolved.",
            )
            sys.exit(1)
        # The opt-out is named on creation only: a directory appearing under
        # .worktrees/ is the surprise, and reuse has nothing to opt out of.
        _worktree_phase.outcome(
            f"created {worktree_path} (disable with -W/--no-worktree, or [worktree] enabled = false in config.toml)"
            if worktree_created
            else f"reusing {worktree_path}"
        )
    from ..canonical_worktrees import CanonicalWorktreeRegistryError, register_canonical_worktree

    if probe:
        # A probe's worktree is scratch: recording it would tell every deletion guard
        # it is a session home that must never be reaped.
        probe_repo = _repair_root
        reporter.detail("worktree", "probe worktree: not recorded as a canonical session worktree")
    else:
        try:
            registry_action, registry_path = register_canonical_worktree(
                worktree_path, engine=engine, session_name=session_id
            )
        except CanonicalWorktreeRegistryError as exc:
            reporter.error("worktree", f"{exc}; refusing to launch an unprotected canonical session worktree.")
            sys.exit(1)
        reporter.detail("worktree", f"canonical registry {registry_action}: {registry_path}")
    # A launch that is about to ATTACH to a running engine must leave its checkout's
    # git state alone: the sync below resets the index, rebases the branch and
    # stashes/pops uncommitted edits, all under an agent that is working in that
    # tree right now. It used to run for every launch, before the
    # has-session check further down that knows the session is live. A session
    # with only dead panes is replaced rather than attached, and --sandbox replaces
    # a live one, so both of those are still synchronized for the engine they start.
    if engine == "p" and worktree_path and not sandbox:
        from .. import pi_adopt as _pi_adopt

        _has_live_pi_pane = (
            _terminal._tmux_session_has_live_pane(session_id, socket=tmux_socket)
            if tmux_socket
            else _terminal._tmux_session_has_live_pane(session_id)
        )
        if not (not bare and _has_live_pi_pane):
            live_pids = _pi_adopt.find_live_pi_pids(worktree_path, session_name=ai_name)
            if live_pids:
                live_tmux = _claude_resume._find_live_pi_tmux_session(session_id, ai_name)
                if live_tmux is not None:
                    session_id = live_tmux
                    bare = False
                else:
                    reporter.error(
                        "resume",
                        _claude_resume._live_pi_refusal_message(ai_name, live_pids, worktree_path, bare=bare),
                    )
                    sys.exit(1)
    attaching_live = (
        bool(worktree_path)
        and not bare
        and not sandbox
        and (
            _terminal._tmux_session_has_live_pane(session_id, socket=tmux_socket)
            if tmux_socket
            else _terminal._tmux_session_has_live_pane(session_id)
        )
    )
    if attaching_live:
        reporter.phase("worktree").outcome(
            f"sync skipped: {session_id} is running in {worktree_path.name if worktree_path else ''}; "
            "attaching without touching its git state"
        )
    if worktree_path and not attaching_live:
        # Self-healing: detect index corruption (many staged deletions that don't reflect
        # disk state) BEFORE --autostash captures the corrupt state. If left unfixed,
        # --autostash saves the corrupt index, rebase runs cleanly, then pops the corrupt
        # stash back — perpetuating the corruption across sessions.
        # Threshold matches corrupt-index-guard.sh (50 staged deletions).
        _deleted = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=D"],
            capture_output=True,
            text=True,
            cwd=worktree_path,
            env=_git_env(),
            check=False,
        )
        if len(_deleted.stdout.strip().splitlines()) > 50:
            subprocess.run(
                ["git", "read-tree", "HEAD"], capture_output=True, cwd=worktree_path, env=_git_env(), check=False
            )
            subprocess.run(
                ["git", "update-index", "--refresh"],
                capture_output=True,
                cwd=worktree_path,
                env=_git_env(),
                check=False,
            )
            reporter.phase("worktree").outcome(
                f"index corruption auto-healed in {worktree_path.name} "
                f"({len(_deleted.stdout.strip().splitlines())} staged deletions reset to HEAD)"
            )
        # Sync worktree with any changes that landed on main from other sessions.
        # Shape B: this pull exits 0 even when its automatic stash pop
        # conflicted, so `returncode` alone cannot gate the launch. pull_rebase_autostash
        # measures repo state either side of the call instead.
        _conflicted_before = _has_conflict_or_unknown(worktree_path)
        try:
            _in_progress_before: str | None = operation_in_progress(worktree_path)
        except GitProbeError:
            _in_progress_before = "unknown"
        try:
            _stale_ref_lock_prover = _config.read_stale_ref_lock_config(_config.load_config())
        except ValueError as exc:
            reporter.warning("worktree", f"{exc}; stale ref locks are not cleared before this sync")
            _stale_ref_lock_prover = None
        with reporter.phase("worktree", "synchronizing") as _sync_phase:
            _sync = sync_worktree_branch(
                worktree_path,
                published_mode=_config.get_worktree_published_branch_sync(),
                pull_fn=pull_rebase_autostash,
                expected_branch=(
                    f"{_session.PROBE_BRANCH_PREFIX if probe else _session.SESSION_BRANCH_PREFIX}{ai_name}"
                ),
                stale_ref_lock_prover=_stale_ref_lock_prover,
            )
            pull, stranded = _sync.process, _sync.stranded
            if _sync.ref_locks:
                reporter.warning("worktree", f"{_sync.ref_locks} (in {worktree_path.name})")
            _detail = ""
            if pull.returncode and not stranded:
                _detail = _format_git_failure_detail(pull.stderr, pull.stdout)
            if pull.returncode == 0 and not stranded and _sync.summary:
                _sync_phase.outcome(_sync.summary)
            if pull.returncode != 0 and not stranded and _sync.arm == "published-fetch-failed":
                reporter.warning(
                    "worktree",
                    f"{_sync.summary} in worktree {worktree_path.name} — starting on the branch as-is.{_detail}",
                )
            elif pull.returncode != 0 and not stranded and _sync.arm == "published-merge-failed":
                if not _conflicted_before and not _in_progress_before:
                    subprocess.run(
                        ["git", "merge", "--abort"],
                        capture_output=True,
                        cwd=worktree_path,
                        env=_git_env(),
                        check=False,
                    )
                reporter.warning(
                    "worktree",
                    f"{_sync.summary} in worktree {worktree_path.name} — starting on the branch as-is.{_detail}",
                )
            elif pull.returncode != 0 and not stranded and not _conflicted_before and not _in_progress_before:
                # Reset only when the tree was clean beforehand, so this cleanup can
                # only ever undo work THIS launch started. Doing it unconditionally
                # would abort a rebase the user is part-way through and wipe their
                # conflict resolution — the opposite of the intent.
                subprocess.run(
                    ["git", "rebase", "--abort"],
                    capture_output=True,
                    cwd=worktree_path,
                    env=_git_env(),
                    check=False,
                )
                subprocess.run(
                    ["git", "restore", "--staged", "."],
                    capture_output=True,
                    cwd=worktree_path,
                    env=_git_env(),
                    check=False,
                )
                reporter.warning(
                    "worktree",
                    f"git pull --rebase failed in worktree {worktree_path.name} "
                    f"(exit {pull.returncode}) — starting the session on the branch as-is "
                    f"(it may be behind main). Index restored to HEAD.{_detail}",
                )
            elif pull.returncode != 0 and not stranded:
                reporter.warning(
                    "worktree",
                    f"git pull --rebase failed in worktree {worktree_path.name} "
                    f"(exit {pull.returncode}). Left as-is — this worktree already had "
                    f"a conflict in progress and nothing here will discard it.{_detail}",
                )
            if stranded:
                # Refuse the launch. Dropping an agent into a worktree whose index
                # carries conflict stages is how phantom deletions spread
                # across six worktrees. Nothing is auto-repaired: the user's work is
                # in the stash and only they can say how to reconcile it.
                reporter.error(
                    "worktree",
                    f"syncing worktree {worktree_path.name} stranded it ({stranded}).\n"
                    f"  `git pull --rebase --autostash` exited {pull.returncode} but did not finish cleanly.\n"
                    f"  Refusing to launch a session into a conflicted worktree.\n"
                    f"  Nothing was discarded. Inspect, then resolve:\n"
                    f"    git -C {worktree_path} status\n"
                    f"    git -C {worktree_path} stash list",
                )
                sys.exit(1)
            # Repair backstop again after this launch's git work.
            if _repair_root:
                repair_bare_worktree_config(_repair_root)
            # Shape A: a Claude Code `isolation: worktree` checkout can silently
            # drop tracked symlinks (confirmed: 21 symlinks missing from disk in one
            # sub-agent worktree while HEAD and origin/main both had them, no error
            # anywhere). Not something this launcher can fix at the source, but it can
            # stop it from being silent.
            _missing_symlinks = detect_missing_tracked_symlinks(worktree_path)
            if _missing_symlinks:
                reporter.warning(
                    "worktree",
                    f"{worktree_path.name} is missing {len(_missing_symlinks)} tracked "
                    f"symlink(s) present in HEAD (checkout dropped them silently) — "
                    f"e.g. {_missing_symlinks[0]}. Restore with "
                    f"`git -C {worktree_path} checkout -- <path>`.",
                )
            # Shape C: a tracked REGULAR file the index still holds but that
            # is gone from disk. Neither check above can see it — there is no stranded
            # stash (pre-commit uses its own patch file under ~/.cache/pre-commit, not
            # `git stash`) and the mode is not 120000. pre-commit's `staged_files_only`
            # then re-applies the deletion after every hook run, so the worktree never
            # self-heals and `git status` looks identical each time.
            _phantom = detect_phantom_deleted_files(worktree_path)
            if _phantom:
                reporter.warning(
                    "worktree",
                    f"{worktree_path.name} is missing {len(_phantom)} tracked "
                    f"file(s) that the index still holds — e.g. {_phantom[0]}. "
                    f"Committing now would delete content that is still live on the "
                    f"remote. Restore with "
                    f"`git -C {worktree_path} checkout -- <path>` before committing.",
                )
            _sync_phase.outcome("ready")
    return worktree_path, probe_repo, attaching_live, session_id, bare


def _launch_bare(
    *,
    register_run_state: Callable[..., None],
    agent_diagnostic_path: str,
    auth: str,
    agy_cmd: str,
    agy_recovery_args: tuple[str, ...],
    agy_sign_in_token: str | None,
    ai_name: str,
    bare: bool,
    compact_transport: _compact_transport.CompactTransport | None,
    confined: bool,
    effective_agy_args: "list[str]",
    engine: str,
    extra_args: "list[str]",
    launch_log_path: str | None,
    pi_model: str | None,
    pi_provider: str,
    probe: bool,
    reporter: LaunchReporter,
    resume: bool,
    sandbox_flag: str,
    session_id: str,
    use_sandbox: bool,
    uuid: str | None,
    worktree_path: Path | None,
):
    """Run the engine in this terminal without tmux, or return the session a live tmux session takes over."""
    # Bare launch: no tmux, but everything else the tmux path sets up has now
    # run — worktree created and synced, ai_name assigned, resume target
    # resolved. cd into the worktree first: `direnv exec DIR cmd` loads DIR's
    # environment but does NOT change the working directory, so without this
    # the engine would start in the repo root with the worktree's env.
    target_root = worktree_path or Path.cwd()
    try:
        os.chdir(target_root)
    except OSError as exc:
        reporter.error("session", f"cannot enter session directory {target_root}: {exc}")
        sys.exit(1)
    # Pin the identity the tmux session script exports: the canonical name for every
    # agent, and the task-list namespace for Claude Code and Codex, so the CC task
    # panel survives process restarts and a Codex session resolves its caller.
    os.environ["AI_SESSION_NAME"] = ai_name
    if engine in ("c", "cx"):
        os.environ["CLAUDE_CODE_TASK_LIST_ID"] = ai_name
    try:
        command = _engine_command._bare_engine_command(
            engine,
            ai_name,
            target_root,
            uuid,
            sandbox_flag,
            effective_agy_args if engine == "g" else extra_args,
            resume=resume,
            pi_provider=pi_provider,
            pi_model=pi_model,
            session_id=session_id,
            agy_cmd=agy_cmd,
            sandbox=use_sandbox,
            confined=confined,
            agy_recovery_args=agy_recovery_args,
        )
    except _transcript_restore.TranscriptRestoreError as exc:
        reporter.error("resume", str(exc))
        sys.exit(1)
    except _claude_resume._LiveClaudeSessionError as exc:
        # tmux can reattach only when it already owns the live process. A
        # raw bare process has no shared terminal to attach to, so refuse
        # rather than silently fork another Claude Code session.
        tmux_session = (
            subprocess.run(tmux_binary.argv("has-session", "-t", f"={session_id}"), capture_output=True, check=False)
            if tmux_binary.which()
            else None
        )
        if tmux_session is not None and tmux_session.returncode == 0:
            bare = False
        else:
            pid_detail = f" (pid {exc.pid})" if exc.pid is not None else ""
            reporter.error(
                "resume",
                f"session '{exc.title}' is still running{pid_detail}; bare mode cannot reattach "
                f"to {exc.transcript}.\n"
                "Launch aborted to avoid starting a duplicate Claude Code process. "
                "Return to the terminal running the existing session.",
            )
            sys.exit(1)
    except _claude_resume._LivePiSessionError as exc:
        live_tmux = _claude_resume._find_live_pi_tmux_session(session_id, ai_name)
        if live_tmux is not None:
            session_id = live_tmux
            bare = False
        else:
            reporter.error(
                "resume",
                _claude_resume._live_pi_refusal_message(exc.title, exc.pids, exc.workspace, bare=True),
            )
            sys.exit(1)
    else:
        register_run_state(new_start=True)
        if agy_sign_in_token:
            os.environ[_agy_session.SIGN_IN_VERIFIED_ENV] = agy_sign_in_token
        if engine == "c":
            _terminal._refresh_claude_plugins()
        reporter.handoff(engine=_engine_command._engine_display_name(engine), session=ai_name)
        agy_print_bare = engine == "g" and _agy_session.is_print_mode([*shlex.split(agy_cmd)[1:], *extra_args])
        if not agy_print_bare:
            _transport.restore_terminal()
            _transport.flush_terminal_input()
        on_pty = _terminal._runs_on_pty(compact_transport, agy_print_bare=agy_print_bare)
        if engine == "cx":
            fifo = None
            if on_pty:
                from ..pty_host import submit_fifo_path

                fifo = submit_fifo_path(session_id)
            _terminal._name_new_codex_session(command, ai_name, reporter, tmux_target=None, fifo=fifo)
        handoff = (
            _terminal._exec_handoff
            if agy_print_bare
            else _terminal._bare_agent_handoff(
                session_id,
                on_pty=on_pty,
                launch_log=launch_log_path or "",
                diagnostic_path=agent_diagnostic_path,
                probe=probe,
            )
        )
        if launch_log_path and engine in ("g", "cx"):
            from ..launch_logging import LAUNCH_LOG_ENV as _LAUNCH_LOG_ENV

            os.environ[_LAUNCH_LOG_ENV] = launch_log_path
        _terminal._exec_with_direnv(
            target_root,
            command,
            handoff=handoff if probe else _session_launch_state.handoff(session_id, handoff, authorization=auth),
        )
    return session_id, bare


def _launch_once(
    *,
    register_run_state: Callable[..., None],
    tmux_cmd: tuple[str, ...] | None,
    tmux_env_flags: list[str],
    tmux_socket: str | None,
    agy_cmd: str,
    agy_recovery_args: tuple[str, ...],
    ai_name: str,
    attach: bool,
    config: dict,
    confined: bool,
    detached: bool,
    effective_agy_args: "list[str]",
    engine: str,
    extra_args: "list[str]",
    is_remote: bool,
    launch_log_path: str | None,
    name: str,
    pi_model: str | None,
    pi_provider: str,
    probe: bool,
    replay_bare: bool,
    replay_recipe: dict | None,
    reporter: LaunchReporter,
    resume: bool,
    sandbox_flag: str,
    session_id: str,
    split: bool,
    use_sandbox: bool,
    uuid: str | None,
    worktree_path: Path | None,
) -> None:
    """Run a single-run (``--once``) session, or replay a bare one, in a tmux session of its own."""
    if (
        replay_bare
        and replay_recipe is not None
        and engine == "g"
        and not _agy_once._is_agy_replay_command(replay_recipe["command"])
    ):
        msg = f"cannot replay legacy Gemini CLI recipe for {session_id} with ai g; relaunch with `ai g`."
        reporter.error("session", msg)
        if detached:
            raise RuntimeError(msg)
        sys.exit(1)
    register_run_state(new_start=True)
    if engine == "c":
        _terminal._refresh_claude_plugins()
    target_root = worktree_path or Path.cwd()
    cd_prefix = f"cd {shlex.quote(str(target_root))} && "
    # Resolved once for the whole --once branch: the pane interpreter must
    # exist (an absent one dies on exec and shows only `[exited]`), and direnv
    # must be optional (an absent one made `direnv exec` fail closed at 127).
    _session_shell = (
        replay_recipe["shell"] if replay_recipe is not None and replay_bare else _terminal._session_shell_or_exit()
    )
    _direnv = _terminal._direnv_prefix(target_root)
    if not is_remote and not detached and not probe:
        _track_launch(reporter, kind="local", name=name, session_name=session_id)
    if replay_bare and replay_recipe is not None:
        command = replay_recipe["command"]
    elif replay_recipe is not None:
        command = _engine_command._bare_engine_command(
            engine,
            ai_name,
            target_root,
            uuid,
            sandbox_flag,
            effective_agy_args if engine == "g" else extra_args,
            pi_provider=pi_provider,
            pi_model=pi_model,
            session_id=session_id,
            agy_cmd=agy_cmd,
            sandbox=use_sandbox,
            confined=confined,
        )
    elif engine == "c":
        command = ["claude"]
        if not _engine_command._is_root() and not use_sandbox:
            command += [_launch_permissions.CLAUDE_UNLOCKED_FLAG, *_launch_permissions.CLAUDE_UNLOCKED_SETTINGS]
        policy = _session_model.load_policy()
        if policy is not None:
            command += _session_model.claude_launch_flags(
                policy,
                is_firstmate=_session_model.is_firstmate_session(
                    ai_name, chief_session_name=_session_model.read_firstmate_session_name()
                ),
            )
        command += [*_session_model.claude_append_system_prompt_flags(), "--name", ai_name]
    elif engine == "g":
        command = _agy_session.launch_command(
            agy_cmd,
            _config.get_xdg_state_home() / "sessions" / f"{session_id}.agy.json",
            target_root,
            session_id,
            ai_name,
            fresh=not resume,
            route="paired-host-tmux" if is_remote else "local-tmux",
            sandbox=use_sandbox,
            confined=confined,
            extra_args=effective_agy_args,
            recovery_args=agy_recovery_args,
        )
    else:
        command = _engine_command._bare_engine_command(
            engine,
            ai_name,
            target_root,
            uuid,
            sandbox_flag,
            list(extra_args) if engine == "p" else [],
            pi_provider=pi_provider,
            pi_model=pi_model,
            sandbox=use_sandbox,
        )
        if engine == "cx":
            _terminal._name_new_codex_session(command, ai_name, reporter, tmux_target=session_id, fifo=None)
    once_pane_cmd = cd_prefix + _session_launch_state.single_run_shell(
        session_id, command if replay_bare else [*_direnv, *command], launch_log_path, probe=probe
    )
    if engine == "g":
        if detached and _session_registry._local_session_alive(session_id) is not False:
            raise RuntimeError("session already exists or tmux could not be checked")
        loop = _terminal._session_wake_watch_loop(config, ai_name) if not is_remote and not detached else None
        pre_respawn = (
            (
                lambda ident: (
                    _terminal._start_session_wake_watcher(
                        config, ident.session_id, ai_name, loop=loop, socket=tmux_socket
                    )
                    if tmux_socket
                    else _terminal._start_session_wake_watcher(config, ident.session_id, ai_name, loop=loop)
                )
            )
            if loop is not None
            else None
        )
        try:
            once_identity = _agy_once._create_marked_agy_once_session(
                session_id,
                tmux_env_flags,
                _session_shell,
                once_pane_cmd,
                pre_respawn=pre_respawn,
                socket=tmux_socket,
            )
        except RuntimeError as exc:
            if detached:
                raise
            reporter.error("tmux", str(exc))
            sys.exit(1)
        if detached:
            return
        if not attach:
            if tmux_socket:
                _report_detached_launch(session_id, reporter, split=split, socket=tmux_socket)
            else:
                _report_detached_launch(session_id, reporter, split=split)
            return
        once_live = (
            _tmux_ownership.capture_tmux_session_identity(
                once_identity.session_id, expected_generation=once_identity.generation, tmux_command=tmux_cmd
            )
            if tmux_cmd
            else _tmux_ownership.capture_tmux_session_identity(
                once_identity.session_id, expected_generation=once_identity.generation
            )
        )
        if once_live is None:
            _agy_once._handle_once_session_exited_before_attach(session_id, launch_log_path, reporter)
            return
        reporter.handoff(engine=_engine_command._engine_display_name(engine), session=ai_name)
        if is_remote and launch_log_path:
            _terminal._run_remote_tmux_attach(
                tmux_binary.argv_for_socket(tmux_socket, "attach-session", "-t", once_identity.session_id),
                session_name=session_id,
                launch_log_path=launch_log_path,
            )
        _terminal._exec_tmux(tmux_binary.argv_for_socket(tmux_socket, "attach-session", "-t", once_identity.session_id))
        return
    identity_flags = ["-e", f"AI_SESSION_NAME={ai_name}"]
    if engine in ("c", "cx"):
        identity_flags += ["-e", f"CLAUDE_CODE_TASK_LIST_ID={ai_name}"]
    once_args = (
        "-s",
        session_id,
        *tmux_env_flags,
        *identity_flags,
        "--",
        _session_shell,
        "-c",
        once_pane_cmd,
    )
    once_argv = tmux_binary.argv_for_socket(tmux_socket, "new-session", *once_args)
    once_detached_argv = tmux_binary.argv_for_socket(tmux_socket, "new-session", "-d", *once_args)
    if detached:
        if _session_registry._local_session_alive(session_id) is not False:
            raise RuntimeError("session already exists or tmux could not be checked")
        result = subprocess.run(
            once_detached_argv,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError("could not create detached one-shot session")
        return
    # Preserve the attached one-shot path when no extra window is needed.
    loop = _terminal._session_wake_watch_loop(config, ai_name) if not is_remote else None
    if loop is None and attach and not os.environ.get("TMUX"):
        reporter.handoff(engine=_engine_command._engine_display_name(engine), session=ai_name)
        if is_remote and launch_log_path:
            _terminal._run_remote_tmux_attach(once_argv, session_name=session_id, launch_log_path=launch_log_path)
        _terminal._exec_tmux(once_argv)
    result = subprocess.run(
        once_detached_argv,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        reporter.error("tmux", "could not create one-shot session")
        sys.exit(1)
    if tmux_socket:
        _terminal._start_session_wake_watcher(config, f"={session_id}", ai_name, loop=loop, socket=tmux_socket)
    else:
        _terminal._start_session_wake_watcher(config, f"={session_id}", ai_name, loop=loop)
    if not attach:
        if tmux_socket:
            _report_detached_launch(session_id, reporter, split=split, socket=tmux_socket)
        else:
            _report_detached_launch(session_id, reporter, split=split)
        return
    reporter.handoff(engine=_engine_command._engine_display_name(engine), session=ai_name)
    _terminal._attach_for_launch(
        f"={session_id}",
        session_name=session_id,
        is_remote=is_remote,
        launch_log_path=launch_log_path,
        socket=tmux_socket,
    )


def _probe_existing_tmux_session(
    *,
    tmux_cmd: tuple[str, ...] | None,
    tmux_socket: str | None,
    ai_name: str,
    detached: bool,
    engine: str,
    reporter: LaunchReporter,
    sandbox: bool,
    session_id: str,
    worktree_path: Path | None,
):
    """Find the tmux session this launch reattaches to, replacing a sandboxed or dead one first."""
    existing = subprocess.run(
        tmux_binary.argv_for_socket(tmux_socket, "has-session", "-t", f"={session_id}"),
        capture_output=True,
        check=False,
    )
    if detached and existing.returncode == 0:
        raise RuntimeError("session already exists; detached replay refuses a duplicate")
    if existing.returncode == 0 and sandbox:
        identity = (
            _tmux_ownership.capture_tmux_session_identity(f"={session_id}:", tmux_command=tmux_cmd)
            if tmux_cmd
            else _tmux_ownership.capture_tmux_session_identity(f"={session_id}:")
        )
        if identity is None:
            reporter.error(
                "tmux", f"tmux session '{session_id}' exists but is not owned by this tool; refusing to replace it"
            )
            sys.exit(1)
        replaced = (
            _tmux_ownership.kill_owned_tmux_session(identity, tmux_command=tmux_cmd)
            if tmux_cmd
            else _tmux_ownership.kill_owned_tmux_session(identity)
        )
        if not replaced:
            reporter.error("tmux", f"tmux session '{session_id}' changed before replacement; refusing to kill it")
            sys.exit(1)
        existing = subprocess.run(
            tmux_binary.argv_for_socket(tmux_socket, "has-session", "-t", f"={session_id}"),
            capture_output=True,
            check=False,
        )
    if existing.returncode == 0:
        # A supervisor crash leaves the tmux session alive with
        # a dead pane and no process to react to a fresh script. Reattaching to it
        # just shows the frozen final output forever instead of relaunching, so
        # treat an all-dead-pane session as absent and let it recreate below. The
        # fingerprint captures that all-dead state and the exact opaque session
        # identity together, then fences both atomically before any kill.
        adapter = (
            _stale_session_reaper.SubprocessTmuxAdapter(tmux_command=tmux_cmd)
            if tmux_cmd
            else _stale_session_reaper.SubprocessTmuxAdapter()
        )
        try:
            candidate = next(
                (item for item in adapter.sessions() if item.session_name == session_id),
                None,
            )
            fingerprint = adapter.capture_fingerprint(candidate) if candidate is not None else None
        except (OSError, RuntimeError, ValueError):
            fingerprint = None
            candidate = None
        if (
            candidate is not None
            and fingerprint is not None
            and adapter.fence_and_kill(candidate.session_id, fingerprint)
        ):
            existing = subprocess.run(
                tmux_binary.argv_for_socket(tmux_socket, "has-session", "-t", f"={session_id}"),
                capture_output=True,
                check=False,
            )
    if engine == "g" and existing.returncode == 0:
        live_refusal = (
            _agy_once._verify_live_agy_tmux_session(session_id, socket=tmux_socket)
            if tmux_socket
            else _agy_once._verify_live_agy_tmux_session(session_id)
        )
        if live_refusal:
            reporter.error("session", live_refusal)
            sys.exit(1)
    if engine == "p" and existing.returncode != 0:
        from .. import pi_adopt as _pi_adopt

        pi_workspace = worktree_path or Path.cwd()
        live_pids = _pi_adopt.find_live_pi_pids(pi_workspace, session_name=ai_name)
        if live_pids:
            live_tmux = (
                None if (sandbox or detached) else _claude_resume._find_live_pi_tmux_session(session_id, ai_name)
            )
            if live_tmux is not None:
                session_id = live_tmux
                existing = subprocess.CompletedProcess(tmux_binary.argv("has-session", "-t", f"={session_id}"), 0)
            else:
                reporter.error(
                    "resume",
                    _claude_resume._live_pi_refusal_message(ai_name, live_pids, pi_workspace, bare=False),
                )
                sys.exit(1)
    return existing, session_id


def _reattach_tmux_session(
    *,
    tmux_socket: str | None,
    ai_name: str,
    attach: bool,
    engine: str,
    is_remote: bool,
    launch_log_path: str | None,
    name: str,
    probe: bool,
    reporter: LaunchReporter,
    session_id: str,
    split: bool,
) -> None:
    """Attach to the existing tmux session after refreshing its iTerm2 setup and window name."""
    # Session exists — write fresh script (hot-reload detection), configure
    # for iTerm2, then attach (detach stale clients). The pane is renamed by
    # live client tty inside the session script, so there is no GUID to
    # reconcile here on re-attach.
    if tmux_socket:
        _iterm2._configure_tmux_for_iterm2(session_id, socket=tmux_socket)
    else:
        _iterm2._configure_tmux_for_iterm2(session_id)
    active_window = subprocess.run(
        tmux_binary.argv_for_socket(tmux_socket, "display-message", "-p", "-t", f"={session_id}", "#{window_name}"),
        capture_output=True,
        text=True,
        check=False,
    )
    if (active_window.stdout or "").strip() != "wake-watch":
        if tmux_socket:
            _iterm2._rename_tmux_window(session_id, ai_name, socket=tmux_socket)
        else:
            _iterm2._rename_tmux_window(session_id, ai_name)
    if not is_remote and not probe:
        _track_launch(reporter, kind="local", name=name, session_name=session_id)
    reporter.handoff(engine=_engine_command._engine_display_name(engine), session=ai_name)
    if tmux_socket:
        _claude_resume._resume_suspended_panes(session_id, socket=tmux_socket)
    else:
        _claude_resume._resume_suspended_panes(session_id)
    if not attach:
        if tmux_socket:
            _report_detached_launch(session_id, reporter, split=split, socket=tmux_socket)
        else:
            _report_detached_launch(session_id, reporter, split=split)
        return
    _terminal._attach_for_launch(
        session_id,
        session_name=session_id,
        is_remote=is_remote,
        launch_log_path=launch_log_path,
        detach_others=True,
        socket=tmux_socket,
    )


def _create_tmux_session(
    *,
    script_path: str,
    agy_recovery_args: tuple[str, ...],
    tmux_cmd: tuple[str, ...] | None,
    tmux_env_flags: list[str],
    tmux_socket: str | None,
    ai_name: str,
    attach: bool,
    config: dict,
    detached: bool,
    engine: str,
    is_remote: bool,
    launch_log_path: str | None,
    name: str,
    probe: bool,
    reporter: LaunchReporter,
    session_id: str,
    split: bool,
) -> None:
    """Create the owned tmux session that runs the session script, then attach to it."""
    # New session: create detached so tmux options can be set before attaching.
    # tmux always allocates a PTY for the pane regardless of client attachment,
    # so Claude Code gets a proper PTY once we attach immediately after.
    _session_shell = _terminal._session_shell_or_exit()
    # For engine g, create the session with a placeholder command first so the
    # supervisor/agent never starts until @ai_cli_client=agy is durably written.
    _initial_pane_cmd = (_session_shell, "-c", "sleep 60") if engine == "g" else (_session_shell, script_path)
    result = subprocess.run(
        tmux_binary.argv_for_socket(
            tmux_socket,
            "new-session",
            "-d",
            "-P",
            "-F",
            "#{session_id}",
            "-s",
            session_id,
            *tmux_env_flags,
            "--",
            *_initial_pane_cmd,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raw = result.stderr
        stderr = _terminal._decode_tmux_stderr(raw).strip()
        # Mac tmux may not support `--` separator — retry without it
        result2 = subprocess.run(
            tmux_binary.argv_for_socket(
                tmux_socket,
                "new-session",
                "-d",
                "-P",
                "-F",
                "#{session_id}",
                "-s",
                session_id,
                *tmux_env_flags,
                *_initial_pane_cmd,
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        if result2.returncode != 0:
            raw2 = result2.stderr
            stderr2 = _terminal._decode_tmux_stderr(raw2).strip()
            reporter.error(
                "tmux",
                f"failed to create tmux session '{session_id}'\n  (with --): {stderr}\n  (without --): {stderr2}",
            )
            sys.exit(1)
        result = result2
    _id_status, created_session_id = _tmux_ownership.classify_new_session_output(
        result.stdout if isinstance(result.stdout, str) else ""
    )
    if _id_status != "ok":
        _ownership_lines = [f"failed to establish ownership of tmux session '{session_id}'"]
        if _id_status == "format-not-expanded":
            _ownership_lines += [
                f"  tmux returned the literal {created_session_id!r} rather than a session id"
                " like '$0', so it is not expanding format strings.",
                # The server-restart suggestion this used to carry was FALSE and is
                # deliberately gone: measured on an MSYS2 build with no server
                # running beforehand, a brand-new server started by the same client
                # answered `#session_id` and `#version` exactly the same way, so a
                # restart cannot change the outcome. Sending the operator to restart
                # was sending them to a dead end.
                "  Retrying will not help, and neither will restarting the tmux server:"
                " a freshly started\n"
                "  server on such a build does not expand formats either. Relaunch with"
                " -b/--bare to skip tmux,\n"
                "  or use a tmux build whose format strings work.",
            ]
        # new-session reported success, so a session under this name probably exists.
        # It is deliberately NOT killed here: without an opaque id or generation marker
        # it cannot be fenced, and an unfenced `kill-session -t <name>` would destroy a
        # replacement another process created in the interim -- the exact race the
        # *_replacement_survives_* launch tests pin. Report it and let the operator act.
        _socket_hint = f"-L {tmux_socket} " if tmux_socket else ""
        _ownership_lines.append(
            f"  A session named '{session_id}' may remain; remove it with: tmux {_socket_hint}kill-session -t {session_id}"
        )
        reporter.error("tmux", "\n".join(_ownership_lines))
        sys.exit(1)
    generation = secrets.token_urlsafe(32)
    marked = subprocess.run(
        tmux_binary.argv_for_socket(
            tmux_socket, "set-option", "-t", created_session_id, "@ai_cli_session_generation", generation
        ),
        capture_output=True,
        check=False,
    )
    if marked.returncode != 0:
        reporter.error("tmux", f"failed to establish ownership of tmux session '{session_id}'")
        sys.exit(1)
    identity = (
        _tmux_ownership.capture_tmux_session_identity(
            created_session_id, expected_generation=generation, tmux_command=tmux_cmd
        )
        if tmux_cmd
        else _tmux_ownership.capture_tmux_session_identity(created_session_id, expected_generation=generation)
    )
    if identity is None:
        reporter.error("tmux", f"failed to establish ownership of tmux session '{session_id}'")
        sys.exit(1)
    if engine == "g":
        _marked_agy = (
            _tmux_ownership.set_owned_tmux_option(identity, _agy_once._TMUX_CLIENT_OPTION, "agy", tmux_command=tmux_cmd)
            if tmux_cmd
            else _tmux_ownership.set_owned_tmux_option(identity, _agy_once._TMUX_CLIENT_OPTION, "agy")
        )
        if not _marked_agy:
            _engine_command._discard_script_of_killed_session(Path(script_path), identity, tmux_cmd)
            reporter.error("tmux", f"failed to mark tmux session '{session_id}' as Antigravity (agy)")
            sys.exit(1)
    tmux_mouse_mode = "off" if engine == "p" else "on"
    # How the session ends when its supervisor cannot end it (tmux_ownership.configure_session_end).
    # remain-on-exit is required, as it always was; the rest backs up the supervisor's own
    # teardown, so a tmux that refuses it (one older than 2.2) is reported and the launch goes on.
    # Captured before anything else can split it: the session's only pane is its supervisor's.
    _supervisor_pane = (
        _tmux_ownership.pane_id_of(f"{identity.session_id}:", tmux_command=tmux_cmd)
        if tmux_cmd
        else _tmux_ownership.pane_id_of(f"{identity.session_id}:")
    )
    _end_refused = (
        _tmux_ownership.configure_session_end(identity.session_id, _supervisor_pane, tmux_command=tmux_cmd)
        if tmux_cmd
        else _tmux_ownership.configure_session_end(identity.session_id, _supervisor_pane)
    )
    tmux_options = (
        tmux_binary.argv_for_socket(tmux_socket, "set-option", "-t", identity.session_id, "mouse", tmux_mouse_mode),
        tmux_binary.argv_for_socket(tmux_socket, "set-option", "-s", "set-clipboard", "on"),
    )
    configured_ok = "remain-on-exit" not in _end_refused and all(
        subprocess.run(tmux_option, capture_output=True, check=False).returncode == 0 for tmux_option in tmux_options
    )
    if not configured_ok:
        _engine_command._discard_script_of_killed_session(Path(script_path), identity, tmux_cmd)
        reporter.error("tmux", f"failed to configure tmux session '{session_id}'")
        sys.exit(1)
    if _end_refused:
        reporter.warning(
            "tmux",
            f"tmux refused {', '.join(_end_refused)} for session '{session_id}': if its supervisor dies "
            "without ending it, an attached terminal stays on the dead pane until it detaches",
        )
    if engine == "g":
        _respawned = (
            _tmux_ownership.respawn_owned_tmux_pane(
                identity, (_session_shell, script_path, *agy_recovery_args), tmux_command=tmux_cmd
            )
            if tmux_cmd
            else _tmux_ownership.respawn_owned_tmux_pane(identity, (_session_shell, script_path, *agy_recovery_args))
        )
        if not _respawned:
            _engine_command._discard_script_of_killed_session(Path(script_path), identity, tmux_cmd)
            reporter.error("tmux", f"failed to start Antigravity session in tmux session '{session_id}'")
            sys.exit(1)
    if detached:
        reporter.phase("session").outcome(f"{session_id} running detached")
        return
    if tmux_socket:
        _iterm2._configure_tmux_for_iterm2(identity.session_id, socket=tmux_socket)
        _iterm2._rename_tmux_window(identity.session_id, ai_name, socket=tmux_socket)
    else:
        _iterm2._configure_tmux_for_iterm2(identity.session_id)
        _iterm2._rename_tmux_window(identity.session_id, ai_name)
    if not is_remote:
        if tmux_socket:
            _terminal._start_session_wake_watcher(config, identity.session_id, ai_name, socket=tmux_socket)
        else:
            _terminal._start_session_wake_watcher(config, identity.session_id, ai_name)
    if not is_remote and not probe:
        _track_launch(reporter, kind="local", name=name, session_name=session_id)
    if not attach:
        if tmux_socket:
            _report_detached_launch(session_id, reporter, split=split, socket=tmux_socket)
        else:
            _report_detached_launch(session_id, reporter, split=split)
        return
    reporter.handoff(engine=_engine_command._engine_display_name(engine), session=ai_name)
    _terminal._attach_for_launch(
        identity.session_id,
        session_name=session_id,
        is_remote=is_remote,
        launch_log_path=launch_log_path,
        detach_others=True,
        socket=tmux_socket,
    )


def _do_session_launch(
    engine: str,
    name: str,
    resume: bool,
    once: bool,
    bare: bool,
    notify: bool,
    sandbox: bool,
    no_worktree: bool,
    remote: bool,
    project: str,
    is_remote: bool,
    project_prefix_override: str,
    extra_args: "list[str]",
    config: dict,
    remote_machine: str = "",
    no_direnv: bool = False,
    reporter: LaunchReporter | None = None,
    launch_log_path: str | None = None,
    launch_log: LaunchLog | None = None,
    dry_run: bool = False,
    remote_args: "list[str] | None" = None,
    detached: bool = False,
    replay_recipe: dict | None = None,
    attach: bool = True,
    naming: "_session_identity._NamingRequest | None" = None,
    allow_partial_migration: bool = False,
    probe: bool = False,
    launch_reason: str = "",
    split: bool = False,
    confined: bool = False,
    unlocked: bool = False,
    agy_overrides: "_launch_permissions.AgyLaunchOverrides | None" = None,
    agy_recovery: tuple[str, ...] = (),
    take_over: bool = False,
    firstmate: bool = False,
    full_exit_boot: str = "",
) -> None:
    agent_diagnostic_path = os.environ.pop(AGENT_DIAGNOSTIC_ENV, "")
    # One reporter for every line this launch prints. Defaulting to the active one
    # keeps this function and the helpers below it (worktree creation, the direnv
    # and tmux preflights) on the same quiet/verbose policy and the same stream.
    if reporter is None:
        reporter = _launch_reporter.active()
    # tmux is a C binary, not a Python package -- `libtmux` in [dependencies] is
    # only the client library, so tmux can never be auto-installed by pip/uv and
    # must be preflighted here.
    #
    # Resolution order: the per-machine `[session] use_tmux`
    # setting wins outright; with no setting tmux is the default rather than an
    # opt-in; a missing tmux is installed unattended where a package manager can
    # do it; and if it is still missing the launch continues in bare mode.
    #
    # That last step is the whole point. tmux exists to keep sessions alive for
    # detach/reattach -- remote access from a phone, surviving a dropped SSH
    # connection, `ai ls`/`ai attach`. It is an enhancement, so its absence must
    # degrade the launch, never block it: this used to exit 1 on every non-Windows
    # host without tmux, which made a missing enhancement fatal.
    # Track WHY the mode was chosen, not just what it is: the report below is
    # useless if it can only say "bare" without naming the decision that got
    # there. An operator seeing bare mode cannot otherwise tell a config opt-out
    # from a missing binary from a failed install.
    tmux_reason = "tmux is the default session mode"
    if bare:
        tmux_reason = "--bare requested"
    if not detached and _tmux_setup.config_opts_out(config):
        bare = True
        tmux_reason = "[session] use_tmux = false in config.toml"

    agy_cmd = config.get("agy", {}).get("command") or "agy"
    agy_argv = shlex.split(agy_cmd) if engine == "g" else []
    agy_print_mode = engine == "g" and not remote and _agy_session.is_print_mode([*agy_argv[1:], *extra_args])
    if agy_print_mode and not detached:
        # Headless print runs are synchronous and non-interactive; resolve bare before
        # the tmux preflight and version gate so tmux is never probed or required.
        if not bare:
            tmux_reason = "Antigravity headless print mode runs synchronously without tmux"
        bare = True

    # The runnability preflight and the report are both emitted further down,
    # AFTER input validation: a launch rejected for a bad --project-prefix must
    # reach no probe at all, which is the no-side-effect-before-rejection contract
    # test_session_launch_integration pins. Only the config opt-out above is
    # resolved this early, because reading a dict spawns nothing.
    # On Windows with no tmux the fallback is deliberately silent (see below), so
    # suppress the report there rather than adding a notice to the one path that
    # is documented not to have one.
    # Not for a remote dispatch either: the tmux that will host the session lives
    # on the REMOTE host, so reporting the local binary's version would state a
    # fact about the wrong machine.
    # A configured multiplexer that is missing is never silent, on Windows included.
    tmux_report_wanted = not remote and not (
        sys.platform == "win32" and not _tmux_setup.tmux_present() and not tmux_binary.resolve().missing
    )

    # direnv preflight, alongside tmux above for the same reason: it is a native
    # binary that pip/uv can never supply. Unlike tmux it is never fatal — the
    # engine runs fine without a project environment, and making a launch depend
    # on it is a regression that was already fixed once. So this
    # auto-installs when it can and otherwise prints remediation and continues.
    if not no_direnv:
        _preflight_direnv(
            config=config,
            dry_run=dry_run,
            project=project,
            project_prefix_override=project_prefix_override,
            remote=remote,
            reporter=reporter,
        )

    # Only the explicit remote-origin flag marks a session launched by another host.
    if replay_recipe is None:
        is_remote = _session._resolve_is_remote(is_remote)

    remote_cfg, remote_alias = _resolve_remote_host(
        config=config, is_remote=is_remote, remote=remote, remote_machine=remote_machine, reporter=reporter
    )

    # Discovery is useful when creating an unqualified session, but a named
    # session or explicit project already identifies the launch target.  Do not
    # make that targeted launch wait for unrelated project-registration input.
    if (
        not project_prefix_override
        and not name
        and not project
        and not _config.validate_registry_completeness(interactive=_out.stdin_is_tty())
    ):
        sys.exit(1)

    try:
        _session_naming.validate_session_text(name, partial=True)
    except _session_naming.NamingConventionError as exc:
        reporter.error("request", str(exc))
        sys.exit(1)

    project, project_prefix = _resolve_project_prefix(
        is_remote=is_remote,
        name=name,
        project=project,
        project_prefix_override=project_prefix_override,
        remote=remote,
        reporter=reporter,
        resume=resume,
    )
    # Now that the inputs are known good, resolve whether tmux can actually host
    # this session. The question is whether tmux RUNS, not whether it is on PATH:
    # conflating those is what let a tmux whose shared library had vanished with a
    # rebuilt container filesystem pass this preflight, report "launching inside
    # tmux", get a worktree created and synchronized, and only then die at
    # `tmux new-session` on the loader's own error. Resolving it
    # here means an unusable tmux degrades to bare BEFORE anything exists, which
    # is the same ordering the version-mismatch refusal below is built on.
    # Not for a remote dispatch, for the same reason the report below is skipped
    # there: the tmux that will host the session lives on the REMOTE host, so the
    # local binary's health says nothing about whether this launch can work, and
    # degrading to bare over it would be a decision about the wrong machine.
    # A `[tmux] binary` that names no executable is refused by name, before any repair,
    # install or bare fallback: the operator chose one multiplexer for this machine, and
    # neither the tmux on PATH nor a session without one is what was configured.
    bare, tmux_reason, _tmux_socket, _tmux_cmd = _preflight_tmux(
        bare=bare,
        detached=detached,
        dry_run=dry_run,
        remote=remote,
        reporter=reporter,
        split=split,
        tmux_reason=tmux_reason,
        tmux_report_wanted=tmux_report_wanted,
    )

    # tmux refuses to nest a client, so an attached launch from inside a tmux pane switches
    # the client already showing this pane to the new session (_attach_terminal), and the
    # session sends it back here when it ends. Where that switch cannot work, refuse here,
    # above every write: refused at the handoff, a name would be held by a session that
    # never ran, after the worktree was synchronized. A dry run attaches nothing.
    _switches_tmux_client = bool(
        not remote and not bare and attach and not detached and not dry_run and os.environ.get("TMUX")
    )
    _tmux_here = _terminal._tmux_client_here() if _switches_tmux_client else None
    if isinstance(_tmux_here, str):
        reporter.error(
            "tmux",
            "this terminal is already inside a tmux session, and its tmux client cannot be switched to the new "
            f"session: {_tmux_here}.\n"
            "  Nothing was reserved or created. Either:\n"
            "    - run the command from a terminal outside tmux (or detach this one first), or\n"
            "    - launch with -b/--bare to run the agent in this pane without tmux.",
        )
        sys.exit(1)
    if _switches_tmux_client and _tmux_here is None:
        reporter.warning(
            "tmux",
            "no tmux client shows this pane's session, so no terminal is switched to the new session; it runs detached",
        )
        attach = False

    # The session's auto-compact prompt is submitted through the terminal that owns
    # the engine process, and a running process's controlling terminal cannot be
    # relocated afterwards -- so the transport is settled HERE, at launch, or never.
    # Either one satisfies it: tmux where tmux hosts the session, a harness-owned pty
    # on the bare paths.
    #
    # A transport that was achievable here and is not available is a REFUSAL, and it
    # exits rather than warning: a session the harness cannot compact does not fail
    # now, it fails hours later when it fills its context, which is the defect this
    # exists to kill. The refusal sits above every write this launch performs -- the
    # dry-run exit, workspace trust, the worktree, the session record -- for the same
    # reason the tmux version refusal above does: once any of those exist, refusing
    # has already cost the operator cleanup.
    #
    # A platform with NO pty API is the separate third case and must not refuse.
    # `os.openpty` is POSIX-only, so a Windows host without tmux can satisfy neither
    # side however it is configured, and refusing would strand the launch route there
    # -- reintroducing the resolved hard exit on Windows without tmux and breaking the launcher's contract
    # that a missing enhancement degrades a launch rather than blocking it. It still
    # says so once, because silent degradation is the shape being eliminated.
    #
    # A remote dispatch is excluded, like the tmux probes above it: the terminal that
    # will own the session is on the REMOTE host, so a local probe would be a verdict
    # about the wrong machine.
    try:
        permissions = _launch_permissions.resolve_launch_permissions(
            engine,
            config,
            sandbox=sandbox,
            unlocked=unlocked,
            agy_overrides=agy_overrides,
            print_mode=agy_print_mode,
        )
    except _launch_permissions.LaunchPermissionError as exc:
        reporter.error("request", str(exc))
        sys.exit(1)
    remote_perm_args = (
        _launch_permissions.remote_permission_args(
            engine=engine,
            sandbox=sandbox,
            unlocked=unlocked,
            agy_overrides=agy_overrides,
        )
        if remote
        else []
    )
    use_sandbox = permissions.agy_sandbox if engine == "g" else permissions.is_sandboxed
    sandbox_flag = "-s" if use_sandbox else "--no-sandbox"
    if remote:
        _perm_log = (
            f"permissions override: {' '.join(remote_perm_args)}"
            if remote_perm_args
            else "permissions: remote machine profile default"
        )
        reporter.phase("mode").outcome(_perm_log)
    else:
        reporter.phase("mode").outcome(permissions.log_summary())
    pi_cfg = config.get("pi", {})
    configured_pi_provider = pi_cfg.get("provider")
    pi_provider = configured_pi_provider or "openai-codex"
    pi_model = pi_cfg.get("model") or None
    if agy_print_mode:
        # Headless print runs are synchronous and non-interactive; even a detached
        # invocation that passed the tmux gates above must run bare rather than in tmux.
        bare = True

    compact_transport = _resolve_compact_transport(
        agy_print_mode=agy_print_mode,
        bare=bare,
        config=config,
        remote=remote,
        reporter=reporter,
        tmux_reason=tmux_reason,
    )

    agy_sign_in_token = _check_engine_prerequisites(
        agy_argv=agy_argv,
        agy_cmd=agy_cmd,
        configured_pi_provider=configured_pi_provider,
        dry_run=dry_run,
        engine=engine,
        extra_args=extra_args,
        pi_model=pi_model,
        remote=remote,
        reporter=reporter,
    )

    if not name and extra_args:
        name = extra_args[0]
        extra_args = extra_args[1:]

    effective_agy_args = (
        permissions.agy_extra_args(extra_args, print_mode=agy_print_mode) + list(extra_args)
        if engine == "g" and not remote
        else list(extra_args)
    )

    if remote:
        _launch_on_remote_host(
            allow_partial_migration=allow_partial_migration,
            bare=bare,
            config=config,
            confined=confined,
            dry_run=dry_run,
            engine=engine,
            extra_args=extra_args,
            launch_log=launch_log,
            name=name,
            naming=naming,
            project=project,
            project_prefix=project_prefix,
            remote_alias=remote_alias,
            remote_args=remote_args,
            remote_cfg=remote_cfg,
            remote_perm_args=remote_perm_args,
            reporter=reporter,
            resume=resume,
        )
        return

    # When running as the remote side of an --remote session, cd into the project directory
    # before creating the worktree so git commands work correctly.
    _enter_launch_directory(
        bare=bare,
        config=config,
        dry_run=dry_run,
        engine=engine,
        is_remote=is_remote,
        name=name,
        project=project,
        project_prefix=project_prefix,
        replay_recipe=replay_recipe,
        reporter=reporter,
        take_over=take_over,
    )

    # THE dry-run exit, and it belongs here rather than lower down: the next
    # statement registers workspace trust, which writes. Everything from this
    # point on mutates something -- trust state, the stale-session sweep, the
    # worktree and its branch, session records, and finally an exec into the
    # engine -- so a dry run that returned "after resolving the plan" would
    # already have done two of those. Resolving the session name is read-only, so
    # the plan is still reported with real values.
    #
    # It is deliberately ONE return placed above every write, not a `not dry_run`
    # condition bolted onto each of them: guards added per-call are exactly how
    # one gets missed, and a missed one here means a flag that promises to do
    # nothing quietly doing something.
    # The host alias is this machine's, so it is resolved only once the launch is
    # known to run HERE: a remote dispatch above names its session on the remote
    # host, which resolves its own alias when it runs this same code. On a host no
    # registry names, a terminal is asked for the alias; a dry run asks and plans with
    # the answer but writes no registry, which keeps it above every write.
    launch_naming = _resolve_launch_naming(
        bare=bare,
        config=config,
        dry_run=dry_run,
        engine=engine,
        name=name,
        naming=naming,
        probe=probe,
        project_prefix=project_prefix,
        project_prefix_override=project_prefix_override,
        replay_recipe=replay_recipe,
        reporter=reporter,
    )
    naming_prefix = launch_naming.prefix

    worktree_wanted = bool(config.get("worktree", {}).get("enabled", True)) and not no_worktree

    def resolve_identity(*, plan_only: bool) -> tuple[str, str]:
        return _session_identity._resolve_session_identity(
            engine,
            naming_prefix,
            name,
            config,
            is_remote=is_remote,
            use_tmux=not bare,
            legacy_prefix=launch_naming.legacy_prefix,
            naming=naming or _session_identity._NamingRequest(),
            repo=_config.get_current_project_name(),
            repo_alias=project_prefix,
            host_alias=launch_naming.host_alias,
            worktree=worktree_wanted,
            dry_run=plan_only,
            reporter=reporter,
            firstmate=firstmate,
        )

    # -r/--resume NAME reaches an existing session or refuses, and it is decided HERE,
    # above the dry-run exit and every write: a resume that fell through to naming
    # reserved a fresh first name for a NAME no session held.
    resume_target: _session_identity._ResumeTarget | None = None
    _resume_root_path: Path | None = None
    if resume and replay_recipe is None:
        try:
            _resume_root = _session.detect_repo_root()
        except RuntimeError:
            _resume_root = None
        _resume_root_path = Path(_resume_root) if _resume_root else None
        try:
            resume_target = _session_identity._resolve_resume_target(
                engine,
                naming_prefix,
                launch_naming.legacy_prefix,
                name,
                is_remote=is_remote,
                bare=bare,
                repo_root=_resume_root_path,
                reporter=reporter,
                firstmate=firstmate,
            )
        except _session.SessionSlotAmbiguityError as exc:
            reporter.error("resume", str(exc))
            sys.exit(1)

    if dry_run:
        _print_dry_run_plan(
            resume_root_path=_resume_root_path,
            agy_cmd=agy_cmd,
            bare=bare,
            config=config,
            confined=confined,
            effective_agy_args=effective_agy_args,
            engine=engine,
            extra_args=extra_args,
            is_remote=is_remote,
            launch_log=launch_log,
            no_worktree=no_worktree,
            permissions=permissions,
            probe=probe,
            remote=remote,
            reporter=reporter,
            resolve_identity=resolve_identity,
            resume_target=resume_target,
            use_sandbox=use_sandbox,
        )
        return

    # Register workspace trust for the launch directory before starting Claude
    # Code. With ~/projects trusted as an ancestor, CC suppresses the trust
    # dialog for subfolders but still exact-matches gitRoot(cwd) when loading
    # permissions.allow — so an unregistered workspace silently drops its
    # .claude/settings.json permissions (GH #72896). This covers the bare and
    # --no-worktree paths; create_worktree() covers the worktree path.
    if engine == "c":
        from ..trust import ensure_workspace_trusted

        ensure_workspace_trusted([Path.cwd()])

    # NOTE: bare mode does NOT short-circuit here. It shares the worktree
    # creation, session naming, and resume resolution below with the tmux path,
    # and execs the engine once that setup is done (see the `if bare:` block
    # after worktree setup). Returning early here was a long-standing bug: on any
    # machine with `[session] use_tmux = false` — or any `-b/--bare` launch —
    # `ai c N` silently degraded to a plain `claude` in the repo root, with no
    # worktree isolation, no --name, and no session resume. Nothing about
    # worktrees requires tmux; the two concerns were only ever coupled by the
    # order of these statements.

    # -r/--resume attaches to the running tmux session it resolved above. A stopped
    # session it resolved is relaunched under its own title below, which resumes its
    # worktree and conversation; in bare mode that relaunch is the only form.
    if resume_target is not None and resume_target.title:
        reporter.phase("resume").outcome(
            f"no tmux session runs {resume_target.title}; relaunching it from its worktree and conversation"
        )
    recovery_session = ""
    if agy_recovery and resume_target is not None and resume_target.session:
        recovery_session = resume_target.session
        panes = subprocess.run(
            tmux_binary.argv_for_socket(
                _tmux_socket, "list-panes", "-s", "-t", f"={recovery_session}:", "-F", "#{pane_dead}"
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        if panes.returncode != 0 or set(panes.stdout.split()) != {"1"}:
            reporter.error("session", "Antigravity recovery requires a stopped slot on this tmux server.")
            sys.exit(1)
        resume_target = _session_identity._ResumeTarget(title=_session._session_slot_name(engine, recovery_session))
    if resume_target is not None and resume_target.session:
        _reattach_resumed_session(
            attach=attach,
            engine=engine,
            is_remote=is_remote,
            launch_log=launch_log,
            launch_log_path=launch_log_path,
            name=name,
            reporter=reporter,
            resume_target=resume_target,
            split=split,
        )
        return

    # Stale-session sweeping and index discovery both drive tmux. In bare mode
    # there is no tmux server to query (it may not even be installed), so skip
    # the sweep and let build_session_name fall back to its non-tmux path.
    if not bare and replay_recipe is None:
        _session.cleanup_stale_sessions(config)
    current_project_name = replay_recipe["project"] if replay_recipe is not None else _config.get_current_project_name()
    try:
        if replay_recipe is not None:
            session_id = replay_recipe["session_name"]
            ai_name = session_id.removeprefix(f"{engine}-").removeprefix("r-")
        elif resume_target is not None:
            session_id, ai_name = (
                recovery_session or _session_identity._session_id(engine, resume_target.title, is_remote),
                resume_target.title,
            )
        else:
            session_id, ai_name = resolve_identity(plan_only=False)
    except _session.SessionSlotAmbiguityError as exc:
        reporter.error("session", str(exc))
        sys.exit(1)
    session_id, ai_name = _launch_migration._auto_migrate_legacy_launch(
        engine=engine,
        name=name,
        session_id=session_id,
        ai_name=ai_name,
        repo_alias=project_prefix,
        launch_naming=launch_naming,
        config=config,
        interactive=attach,
        replay=replay_recipe is not None,
        is_remote=is_remote,
        reporter=reporter,
    )
    if probe:
        _new_note = f"probe session {ai_name}: no first name, never relaunched, not a canonical session"
    else:
        _new_note = (
            _session_identity._new_session_note(engine, name, naming_prefix, ai_name)
            if replay_recipe is None and resume_target is None
            else None
        )
    reporter.phase("session").outcome(_new_note or f"resolved {ai_name}")
    if launch_log is not None and session_id:
        rekeyed = launch_log.rekey(session_id)
        if rekeyed is not None:
            launch_log_path = str(rekeyed)
    if (
        engine in ("g", "cx")
        and not bare
        and not sandbox
        and not agy_recovery
        and not probe
        and replay_recipe is None
        and not _terminal._tmux_session_has_live_pane(session_id)
    ) and _reattach_live_slot_writer(
        attach=attach,
        detached=detached,
        engine=engine,
        is_remote=is_remote,
        launch_log=launch_log,
        launch_log_path=launch_log_path,
        name=name,
        reporter=reporter,
        session_id=session_id,
        split=split,
    ):
        return
    if probe and _holds_canonical_record(session_id):
        reporter.error(
            "session",
            f"{session_id} is the title of a canonical session this machine records, and a "
            f"{'/'.join(_session_identity.PROBE_OPTS)} launch never takes one over. Nothing was created. "
            f"Give the probe its own label: `ai {engine} {_session_identity.PROBE_OPTS[0]} NAME`.",
        )
        sys.exit(1)
    # A recipe replay starts NEW's tmux session too, so it is the same safe moment. A partial
    # migration raises here, before the worktree, tmux or engine is touched. A launch that
    # will attach to NEW's live tmux session (the same test the worktree sync makes below)
    # finishes only what is safe while NEW runs, so a part left only warns: refusing it would
    # leave the running session unreachable until it is stopped.
    _launch_migration._finish_recorded_migrations(
        ai_name,
        reporter,
        engine=engine,
        allow_partial=allow_partial_migration,
        offer_override=replay_recipe is None,
        attaching_live=lambda: (
            replay_recipe is None
            and not bare
            and not sandbox
            and (
                _terminal._tmux_session_has_live_pane(session_id, socket=_tmux_socket)
                if _tmux_socket
                else _terminal._tmux_session_has_live_pane(session_id)
            )
        ),
    )
    if engine == "c":
        _launch_migration._queue_migration_context(ai_name, session_id, reporter)

    try:
        _launch_lock.acquire(
            session_id,
            timeout=_config.get_launch_lock_timeout(config),
            on_wait=lambda found: reporter.phase("session").outcome(
                f"another launch of {session_id} ({found or 'holder not recorded'}) is between its worktree "
                "sync and its tmux handoff; waiting for it"
            ),
        )
    except _launch_lock.LaunchLockTimeout as exc:
        reporter.error("session", str(exc))
        if detached:
            raise RuntimeError(str(exc)) from exc
        sys.exit(1)

    restored = launch_reason or is_remote or remote
    auth, _fx_env = _session_launch_state.admit(reporter, session_id, full_exit_boot, name, restored, detached)
    # Worktree setup
    worktree_path = Path(replay_recipe["cwd"]) if replay_recipe is not None else None
    probe_repo = None
    _attaching_live = False
    saved_agy_no_worktree_cwd = (
        _session_identity._saved_agy_no_worktree_cwd(session_id, _resume_root_path)
        if engine == "g"
        and not no_worktree
        and replay_recipe is None
        and resume_target is not None
        and resume_target.title
        else None
    )
    if saved_agy_no_worktree_cwd is not None and _resume_root_path is not None:
        no_worktree = True
        if saved_agy_no_worktree_cwd == _resume_root_path.resolve() or bare or once:
            worktree_path = saved_agy_no_worktree_cwd
        elif Path.cwd().resolve() != saved_agy_no_worktree_cwd:
            reporter.error(
                "worktree",
                f"stopped Antigravity slot '{session_id}' was launched with --no-worktree in "
                f"{saved_agy_no_worktree_cwd}; run from that directory to resume it",
            )
            sys.exit(1)
        reporter.phase("worktree").outcome(f"reusing saved --no-worktree directory {saved_agy_no_worktree_cwd}")
    if replay_recipe is None and config.get("worktree", {}).get("enabled", True) and not no_worktree:
        worktree_path, probe_repo, _attaching_live, session_id, bare = _prepare_session_worktree(
            tmux_socket=_tmux_socket,
            ai_name=ai_name,
            bare=bare,
            engine=engine,
            probe=probe,
            reporter=reporter,
            sandbox=sandbox,
            session_id=session_id,
        )

    if not _attaching_live:
        # After the sync, which can change the .envrc a direnv approval is keyed on.
        _terminal._prepare_project_environment(
            worktree_path or Path.cwd(), config, no_direnv=no_direnv, reporter=reporter
        )

    # Antigravity (engine "g") resolves its confirmed conversation ID inside agy_session.
    uuid = None

    def _register_run_state(*, new_start):
        try:
            if detached:
                _process_manager._start_stale_session_reaper_for_launch()
            if replay_recipe is not None:
                _session_launch_state.reattach(session_id)
                return
            _launch_opts: dict[str, object] = {
                "once": once,
                "bare": bare,
                "sandbox": use_sandbox,
                "no_worktree": no_worktree,
                "no_direnv": no_direnv,
                "is_remote": is_remote,
            }
            if unlocked:
                _launch_opts["unlocked"] = True
            if engine == "g" and agy_overrides is not None:
                _agy_recipe_opts = agy_overrides.to_recipe_dict()
                if _agy_recipe_opts:
                    _launch_opts["agy_options"] = _agy_recipe_opts
            _session_launch_state.register_launch(
                session_id,
                new_start=new_start,
                engine=engine,
                cwd=Path(worktree_path or Path.cwd()),
                project=current_project_name,
                project_prefix=project_prefix,
                options=_launch_opts,
                extra_args=list(extra_args),
                probe=probe,
            )
        except Exception as exc:
            reporter.error("session", f"cannot persist session launch state: {type(exc).__name__}; launch refused")
            sys.exit(1)

    agy_recovery_args = (*agy_recovery, session_id) if agy_recovery else ()
    if bare:
        session_id, bare = _launch_bare(
            register_run_state=_register_run_state,
            agent_diagnostic_path=agent_diagnostic_path,
            auth=auth,
            agy_cmd=agy_cmd,
            agy_sign_in_token=agy_sign_in_token,
            ai_name=ai_name,
            bare=bare,
            compact_transport=compact_transport,
            confined=confined,
            effective_agy_args=effective_agy_args,
            agy_recovery_args=agy_recovery_args,
            engine=engine,
            extra_args=extra_args,
            launch_log_path=launch_log_path,
            pi_model=pi_model,
            pi_provider=pi_provider,
            probe=probe,
            reporter=reporter,
            resume=resume,
            sandbox_flag=sandbox_flag,
            session_id=session_id,
            use_sandbox=use_sandbox,
            uuid=uuid,
            worktree_path=worktree_path,
        )

    # tmux panes inherit their session environment from the long-lived server,
    # not the process that runs `tmux new-session`. Carry the launch context so
    # a server created before this launch cannot select a stale script or agent.
    # The pane is renamed by live client tty, so ITERM_SESSION_ID is intentionally
    # excluded.
    _env_reason = "" if launch_reason == "terminal_restore" else launch_reason
    _tmux_env_flags = _engine_command.build_tmux_env_flags(os.environ, launch_reason=_env_reason) + _fx_env
    if agent_diagnostic_path:
        _tmux_env_flags += ["-e", f"{AGENT_DIAGNOSTIC_ENV}={agent_diagnostic_path}"]
    if agy_sign_in_token:
        _tmux_env_flags += ["-e", f"{_agy_session.SIGN_IN_VERIFIED_ENV}={agy_sign_in_token}"]

    replay_bare = replay_recipe is not None and replay_recipe["options"].get("bare")
    if once or replay_bare:
        _launch_once(
            register_run_state=_register_run_state,
            tmux_cmd=_tmux_cmd,
            tmux_env_flags=_tmux_env_flags,
            tmux_socket=_tmux_socket,
            agy_cmd=agy_cmd,
            agy_recovery_args=agy_recovery_args,
            ai_name=ai_name,
            attach=attach,
            config=config,
            confined=confined,
            detached=detached,
            effective_agy_args=effective_agy_args,
            engine=engine,
            extra_args=extra_args,
            is_remote=is_remote,
            launch_log_path=launch_log_path,
            name=name,
            pi_model=pi_model,
            pi_provider=pi_provider,
            probe=probe,
            replay_bare=replay_bare,
            replay_recipe=replay_recipe,
            reporter=reporter,
            resume=resume,
            sandbox_flag=sandbox_flag,
            session_id=session_id,
            split=split,
            use_sandbox=use_sandbox,
            uuid=uuid,
            worktree_path=worktree_path,
        )
        return

    # Assign iTerm2 color slot before generating the script so both the pre-launch
    # emission and the embedded bash variables use the same slot.
    _iterm2_cfg = _iterm2._load_iterm2_config()
    _iterm2_slot = _iterm2._assign_iterm2_color_slot(ai_name, engine, project_name=current_project_name)

    # The session name records who launched it: reattaching to an existing session
    # from either locality keeps that session's own local or remote script identity
    # rather than converting it or failing metadata agreement.
    script_is_remote = session_id.casefold().startswith(f"{engine}-r-")
    script_family = f"{engine}{'-r' if script_is_remote else ''}-"
    # A legacy-named session reattached in the migration window keeps the prefix it was named with.
    script_prefix = (
        naming_prefix if session_id.casefold().startswith(f"{script_family}{naming_prefix}-") else project_prefix
    )
    _session_naming.validate_script_metadata(
        {
            "engine": engine,
            "ai_name": ai_name,
            "session": session_id,
            "worktree_dir": str(worktree_path) if worktree_path else None,
            "is_remote": script_is_remote,
        },
        probe_repo=probe_repo,
    )
    script = _session_script.get_engine_script(
        engine,
        ai_name,
        session_id,
        f"{script_family}{script_prefix}-",
        project_prefix,
        uuid,
        use_sandbox,
        str(worktree_path) if worktree_path else None,
        notify=notify,
        is_remote=script_is_remote,
        project_name=current_project_name,
        iterm2_slot=_iterm2_slot,
        iterm2_cfg=_iterm2_cfg,
        agy_cmd=agy_cmd if engine == "g" else None,
        agy_args=effective_agy_args if engine == "g" and effective_agy_args else None,
        agy_confined=confined if engine == "g" else False,
        claude_args=list(extra_args) if engine == "c" and extra_args else None,
        codex_args=list(extra_args) if engine == "cx" and extra_args else None,
        resume=resume,
        pi_provider=pi_provider,
        pi_model=pi_model,
        pi_args=list(extra_args) if engine == "p" and extra_args else None,
        launch_log_path=launch_log_path,
        probe=probe,
        probe_repo=probe_repo,
    )
    # Emit iTerm2 profile/color/title now, before tmux takes over the pane.
    # This fires in the current shell (no DCS wrapping needed) so it works
    # for new tabs, split panes, and re-attaches alike.
    if not detached:
        _iterm2._emit_iterm2_profile_setup(
            ai_name, engine, session_id, slot=_iterm2_slot, project_name=current_project_name
        )

    # Check if session already exists (e.g., re-attaching after disconnect). Every
    # probe of THIS session's existence or identity uses the exact `=NAME` target: a
    # bare name is a unique-PREFIX match in tmux, so with slot 1 free and slot 10 live
    # `-t c-x-1` answers for c-x-10 -- which attached to slot 10, and under --sandbox
    # killed it as the session "to replace".
    existing, session_id = _probe_existing_tmux_session(
        tmux_cmd=_tmux_cmd,
        tmux_socket=_tmux_socket,
        ai_name=ai_name,
        detached=detached,
        engine=engine,
        reporter=reporter,
        sandbox=sandbox and not agy_recovery,
        session_id=session_id,
        worktree_path=worktree_path,
    )
    if agy_recovery and existing.returncode == 0:
        reporter.error("session", "Antigravity recovery requires a stopped slot. Stop the running session first.")
        sys.exit(1)
    # Stable script path: refreshed on every launch/re-attach so the session script's
    # mtime check detects updates (e.g. after `ai update`) and hot-reloads. Written
    # only when the template actually changed — otherwise a plain re-attach would bump
    # the mtime and make the running wrapper exec a pointless reload.
    _register_run_state(new_start=existing.returncode != 0)
    _sessions_dir = _config.get_xdg_state_home() / "sessions"
    _script_path = str(_sessions_dir / f"{session_id}.sh")
    _engine_command._write_launch_script_if_changed(Path(_script_path), script)

    if existing.returncode == 0:
        _reattach_tmux_session(
            tmux_socket=_tmux_socket,
            ai_name=ai_name,
            attach=attach,
            engine=engine,
            is_remote=is_remote,
            launch_log_path=launch_log_path,
            name=name,
            probe=probe,
            reporter=reporter,
            session_id=session_id,
            split=split,
        )
    else:
        _create_tmux_session(
            script_path=_script_path,
            agy_recovery_args=agy_recovery_args,
            tmux_cmd=_tmux_cmd,
            tmux_env_flags=_tmux_env_flags,
            tmux_socket=_tmux_socket,
            ai_name=ai_name,
            attach=attach,
            config=config,
            detached=detached,
            engine=engine,
            is_remote=is_remote,
            launch_log_path=launch_log_path,
            name=name,
            probe=probe,
            reporter=reporter,
            session_id=session_id,
            split=split,
        )
