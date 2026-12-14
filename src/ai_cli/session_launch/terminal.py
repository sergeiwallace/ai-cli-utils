"""Hand the launching process over to a session: exec, tmux attach, PTY host, direnv and the wake watcher."""

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

from .. import cli_help as _cli_help
from .. import compact_transport as _compact_transport
from .. import config as _config
from .. import direnv_setup as _direnv_setup
from .. import iterm2 as _iterm2
from .. import launch_imports as _launch_imports
from .. import launch_lock as _launch_lock
from .. import output as _out
from .. import retry as _retry
from .. import session as _session
from .. import session_script as _session_script
from .. import tmux_binary
from .. import tmux_ownership as _tmux_ownership
from .. import transport as _transport
from ..config import _find_project_dir
from ..launch_reporter import LaunchReporter
from ..output import Tag


def _environment_roots() -> list[Path]:
    """The ``[project] environment_repo`` checkout (when configured), then the cwd."""
    repo = _config.get_environment_repo()
    return [_find_project_dir(repo), Path.cwd()] if repo else [Path.cwd()]


AGENT_WAKE_RELEASE = "99cd7d399c12376b033273621007129c9a31f40f"


def agent_wake_install_command() -> str:
    """``uv tool install`` for the pinned agent-wake release, published by the same owner as this package."""
    repository = _cli_help.repository_url()
    if repository is None:
        return "uv tool install agent-wake"
    owner = repository.rsplit("/", 1)[0]
    return f"uv tool install 'agent-wake @ git+{owner}/agent-wake@{AGENT_WAKE_RELEASE}'"


def _agent_wake() -> str | None:
    """The ``agent-wake`` command on ``PATH``, whose ``service`` port runs the optional wake sidecar."""
    return shutil.which("agent-wake")


def _run_wake_sidecar(agent_wake: str, command: str) -> subprocess.CompletedProcess[str]:
    """``agent-wake service <command> --json`` under the ``wake_sidecar`` retry policy, read now.

    Only a timeout is retried: both commands are idempotent reads or ensures, so a second
    try cannot start the unit twice, and any answer the CLI gives is definite.
    """

    def attempt(current: _retry.Attempt) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [agent_wake, "service", command, "--json"],
                capture_output=True,
                text=True,
                timeout=current.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise _WakeSidecarTimeoutError(f"{command} did not finish within {current.timeout:g} s") from exc

    def retrying(current: _retry.Attempt, exc: Exception, next_timeout: float) -> None:
        message = f"wake sidecar {exc} (attempt {current.number} of {current.of}); retrying with {next_timeout:g} s"
        if command == "ensure":
            _out.warning(Tag.DAEMON, "ensure", message)
        else:
            _out.warning(Tag.DAEMON, "watch", message)

    return _retry.run(
        "wake_sidecar",
        attempt,
        transient=lambda exc: isinstance(exc, _WakeSidecarTimeoutError),
        on_retry=retrying,
    )


class _WakeSidecarTimeoutError(Exception):
    """One wake-sidecar call that did not answer within its attempt's timeout."""


def _session_wake_watch_loop(config: dict, slug: str) -> str | None:
    """Resolve the optional watcher command using the effective sidecar mode."""
    if sys.platform == "win32":
        return None
    agent_wake = _agent_wake()
    if agent_wake is None:
        return None
    try:
        completed = _run_wake_sidecar(agent_wake, "show")
        if completed.returncode != 0:
            return None
        result = json.loads(completed.stdout)
        if (
            not isinstance(result, dict)
            or result.get("enabled") is not True
            or result.get("mode") not in {"session", "both"}
        ):
            return None
        command = shlex.join([agent_wake, "service", "watch", "--session", slug])
        # POSIX-only: the shell belongs to the tmux window and retries every exit.
        return f"while :; do {command}; sleep 2; done"
    except (OSError, _retry.RetryExhaustedError, ValueError, TypeError):
        _out.warning(Tag.DAEMON, "watch", "wake watcher unavailable; launch continues")
        return None


def _start_session_wake_watcher(
    config: dict, tmux_session: str, slug: str, *, loop: str | None = None, socket: str | None = None
) -> None:
    """Run the optional session watcher under tmux, independent of the agent.

    The new-window call is bounded by one attempt's timeout and never retried: a second
    new-window would open a second watcher.
    """
    loop = loop or _session_wake_watch_loop(config, slug)
    if loop is None:
        return
    try:
        created = subprocess.run(
            tmux_binary.argv_for_socket(
                socket, "new-window", "-d", "-t", f"{tmux_session}:", "-n", "wake-watch", "sh", "-c", loop
            ),
            capture_output=True,
            timeout=_retry.policy("wake_sidecar").timeout_for(1),
            check=False,
        )
        if created.returncode != 0:
            _out.warning(Tag.DAEMON, "watch", "could not create wake watcher window; launch continues")
    except (OSError, subprocess.TimeoutExpired):
        _out.warning(Tag.DAEMON, "watch", "wake watcher unavailable; launch continues")


def _exec_handoff(file: str, args: list[str], *, detach_on_windows: bool = False) -> NoReturn:
    """Replace this process with ``file``; the one exec in the package.

    An exec skips ``atexit``, so an open line would stay open and buffered output
    would be lost: both are settled here first.

    Windows has no exec. CPython emulates it by starting ``file`` as a new process and
    ending this one at once, so the shell that ran ``ai`` sees it exit and prints its
    prompt while ``file`` still runs on the same console. The shell and ``file`` then
    take turns reading the keyboard, and a tmux client or agent there gets almost none
    of what is typed. So on Windows ``file`` runs on this console as a child, and this
    process waits and exits with its status. Ctrl+C reaches every process on the
    console, so this one ignores it and leaves it to the child.

    ``detach_on_windows`` keeps the emulated exec, for a ``file`` that must not have this
    program still running: an upgrade replacing this program's own files.
    """
    _launch_lock.release()
    _out.flush_sinks()
    if sys.platform != "win32" or detach_on_windows:
        os.execvp(file, args)
    sys.exit(_run_on_this_console(file, args))


def _run_on_this_console(file: str, args: list[str]) -> int:
    """Run ``file`` as a child on this process's console and return its exit status."""
    from ..foreground import run_in_foreground

    return run_in_foreground(args, executable=file)


def _exec_tmux(args: list[str]) -> NoReturn:
    """Replace this process with the tmux command line ``args`` (from ``tmux_binary.argv``).

    The file exec'd is ``args[0]``, the resolved multiplexer, so ``[tmux] binary`` decides
    it exactly as it decides every other tmux call.

    The terminal's input modes are cleared first. The client inherits whatever key and
    mouse modes the terminal already holds, and a program that died before resetting
    them (a killed launcher, a hand-run attach whose connection dropped) leaves keys
    arriving as escape sequences. tmux re-sends the modes it wants on attach, but it
    never clears a kitty keyboard flag, so nothing else repairs that.
    """
    _transport.restore_terminal()
    _transport.flush_terminal_input()
    _exec_handoff(args[0], args)


def _tmux_client_here() -> "tuple[str, str] | str | None":
    """The tmux client showing this process's pane, as ``(session id, client tty)``.

    ``None`` when no client is attached to the pane's session, and a string saying why
    when tmux cannot answer. Asked only inside tmux (``TMUX`` set). The pane is the one
    ``TMUX_PANE`` names, on the server ``TMUX`` names, which is the server every ``tmux``
    call from here reaches. Only a client attached to the pane's own session counts:
    ``#{client_tty}`` in a pane's format is expanded from some other client when its
    session has none, and switching that client moves an unrelated terminal.
    """
    pane = os.environ.get("TMUX_PANE", "")
    if not pane:
        return "TMUX is set but TMUX_PANE is not, so tmux cannot say which pane this is"
    try:
        shown = subprocess.run(
            tmux_binary.argv("display-message", "-p", "-t", pane, "#{session_id}"),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"tmux could not be asked which client shows this pane ({exc})"
    session_id = (shown.stdout or "").strip()
    if shown.returncode != 0 or not session_id.startswith("$"):
        detail = _decode_tmux_stderr(shown.stderr or "").strip() or "no answer"
        return f"the tmux server that TMUX names does not know pane {pane} ({detail})"
    try:
        listed = subprocess.run(
            tmux_binary.argv("list-clients", "-t", session_id, "-F", "#{client_activity}\t#{client_tty}"),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"tmux could not be asked which client shows this pane ({exc})"
    if listed.returncode != 0:
        detail = _decode_tmux_stderr(listed.stderr or "").strip() or "no answer"
        return f"tmux could not list the clients of this pane's session ({detail})"
    rows = (line.partition("\t") for line in (listed.stdout or "").splitlines())
    clients = [(int(activity), tty) for activity, _, tty in rows if activity.isdigit() and tty]
    if not clients:
        return None
    return session_id, max(clients)[1]


def _run_remote_tmux_attach(args: list[str], *, session_name: str, launch_log_path: str) -> NoReturn:
    """Run ``tmux attach-session`` as a direct foreground child and log its end status on exit.

    Used on the ``--is-remote`` server side so a remote attach client's end time, exit status,
    and terminating signal are persisted to that session's launch log instead of disappearing
    behind ``execvp``. Stdin, stdout, and stderr remain directly inherited by ``tmux`` with no
    intermediary PTY.
    """
    from ..foreground import run_in_foreground
    from ..launch_logging import record_remote_attach_exit

    _launch_lock.release()
    _transport.restore_terminal()
    _transport.flush_terminal_input()
    _out.flush_sinks()
    started = time.monotonic()
    received_signal: int | None = None

    def _note_signal(signum: int) -> None:
        nonlocal received_signal
        if received_signal is None:
            received_signal = signum

    try:
        rc = run_in_foreground(
            args,
            executable=args[0],
            forward_signals=("SIGHUP", "SIGTERM"),
            on_signal=_note_signal,
        )
    except OSError as exc:
        record_remote_attach_exit(
            launch_log_path,
            session_name,
            127,
            time.monotonic() - started,
            failure=exc,
        )
        sys.exit(127)

    with contextlib.suppress(Exception):
        record_remote_attach_exit(
            launch_log_path,
            session_name,
            rc,
            time.monotonic() - started,
            received_signal=received_signal,
        )
    sys.exit(128 + (-rc) if rc < 0 else rc)


def _attach_for_launch(
    target: str,
    *,
    session_name: str,
    is_remote: bool,
    launch_log_path: str | None,
    detach_others: bool = False,
    socket: str | None = None,
) -> NoReturn:
    """Attach the terminal for a session launch, logging attach-client exit on remote launches."""
    nested_same_socket = bool(os.environ.get("TMUX")) and (not socket or tmux_binary.active_socket_name() == socket)
    if is_remote and launch_log_path and not nested_same_socket:
        _run_remote_tmux_attach(
            tmux_binary.argv_for_socket(socket, "attach-session", *(["-d"] if detach_others else []), "-t", target),
            session_name=session_name,
            launch_log_path=launch_log_path,
        )
    if detach_others and socket:
        _attach_terminal(target, detach_others=True, socket=socket)
    elif detach_others:
        _attach_terminal(target, detach_others=True)
    elif socket:
        _attach_terminal(target, socket=socket)
    else:
        _attach_terminal(target)


def _attach_terminal(target: str, *, detach_others: bool = False, socket: str | None = None) -> NoReturn:
    """Put this terminal on tmux session ``target``: the one way a launch enters a session.

    Outside tmux the terminal becomes the session's client (``attach-session``, exec'd), so
    when the session ends its client exits and the shell that ran ``ai`` has the terminal
    again. Inside tmux a client cannot nest, so the client already showing this pane is
    switched to ``target`` and ``target`` records where it came from: the session's
    teardown sends it back there, to the shell that ran ``ai`` in its own pane
    (:func:`tmux_ownership.return_switched_client`).
    """
    if os.environ.get("TMUX") and (not socket or tmux_binary.active_socket_name() == socket):
        _switch_tmux_client(target, socket=socket)
    else:
        _exec_tmux(
            tmux_binary.argv_for_socket(socket, "attach-session", *(["-d"] if detach_others else []), "-t", target)
        )


def _switch_tmux_client(target: str, *, socket: str | None = None) -> NoReturn:
    """Switch the tmux client showing this pane to ``target``, recording where it came from; exit."""
    here = _tmux_client_here()
    if here is None:
        here = "no tmux client shows this pane's session, so there is no terminal to switch"
    refusal = here if isinstance(here, str) else ""
    if not refusal:
        origin, client = here
        tmux_cmd = tmux_binary.command(socket=socket) if socket else None
        recorded = (
            _tmux_ownership.record_return(target, origin, client, tmux_command=tmux_cmd)
            if tmux_cmd
            else _tmux_ownership.record_return(target, origin, client)
        )
        if not recorded:
            refusal = f"this pane is already in {target}, or tmux would not record where its client came from"
        else:
            switched = subprocess.run(
                tmux_binary.argv_for_socket(socket, "switch-client", "-c", client, "-t", target),
                capture_output=True,
                text=True,
                check=False,
            )
            if switched.returncode != 0:
                refusal = _decode_tmux_stderr(switched.stderr or "").strip() or "tmux refused the switch"
    if refusal:
        _out.error(Tag.LAUNCH, "tmux", f"could not switch this terminal's tmux client to {target}: {refusal}")
        sys.exit(1)
    _out.flush_sinks()
    sys.exit(0)


def _refresh_claude_plugins() -> None:
    from ..plugin_refresh import refresh_plugins

    def emit(level: str, text: str) -> None:
        _out.emit(Tag.SESSION, "refresh", text, err=True, level=_EMIT_LEVELS[level])

    refresh_plugins(emit)


def _runs_on_pty(compact_transport: _compact_transport.CompactTransport | None, *, agy_print_bare: bool) -> bool:
    """Whether the bare launch hosts the agent on a launcher-owned pty.

    Only when the compact transport resolved to the pty, the launch is not a headless
    print run, and this platform can import ``pty_host`` at all. The last check means a
    Windows launch never imports or calls the POSIX-only module, whatever it was handed,
    and takes the plain handoff instead.
    """
    return (
        compact_transport is not None
        and compact_transport.kind == "pty"
        and not agy_print_bare
        and _launch_imports.supported("pty_host")
    )


def _pty_handoff(
    session: str,
    *,
    launch_log: str = "",
    diagnostic_path: str = "",
    on_start: Callable[[int], None] | None = None,
) -> Callable[[str, list[str]], NoReturn]:
    """A handoff that runs the agent on a launcher-owned pty instead of exec'ing it.

    Used on the bare paths when the compact transport resolved to the pty, so the
    auto-compact prompt can be submitted without tmux. ``pty_host`` is POSIX-only and
    imported here, on the one path that can reach it.
    """

    def handoff(file: str, args: list[str]) -> NoReturn:
        from .. import pty_host

        _launch_lock.release()
        try:
            sys.exit(
                pty_host.host(
                    file,
                    args,
                    session=session,
                    launch_log=launch_log,
                    diagnostic_path=diagnostic_path,
                    on_start=on_start,
                )
            )
        except FileNotFoundError:
            raise
        except OSError as exc:
            _out.error(Tag.LAUNCH, "handoff", f"could not start the session on a launcher-owned pty: {exc}")
            sys.exit(1)

    return handoff


def _name_new_codex_session(
    command: list[str], ai_name: str, reporter: LaunchReporter, *, tmux_target: str | None, fifo: Path | None
) -> None:
    """Have a detached helper type ``/rename <ai_name>`` into a Codex that resumes no named thread.

    ``tmux_target`` is the pane the session runs in, ``fifo`` the bare pty's submission
    FIFO. With neither (a native Windows bare launch, or a bare exec), nothing can type into
    the session, so the operator is told once how to name it; later launches then resume it
    by name.
    """
    if command[:2] == ["codex", "resume"] and "--last" not in command:
        return
    if tmux_target is None and fifo is None:
        reporter.warning(
            "session", f"this terminal cannot be typed into; type /rename {ai_name} once in Codex to name it"
        )
        return
    where = ["-f", str(fifo)] if fifo is not None else [str(tmux_target)]
    try:
        _iterm2._spawn_detached(
            [sys.executable, "-m", "ai_cli.main", "internal", "name-codex-session", *where, ai_name]
        )
    except OSError as exc:
        reporter.warning("session", f"could not start the Codex namer ({exc}); type /rename {ai_name} once in Codex")


def _bare_agent_handoff(
    session_id: str, *, on_pty: bool, launch_log: str, diagnostic_path: str, probe: bool = False
) -> Callable[[str, list[str]], NoReturn]:
    """The bare launch's handoff, recording the agent it starts on the session's row.

    Only an interactive agent is recorded: a headless Antigravity print run is a piped,
    one-shot process, so the caller keeps the plain exec for it instead of this handoff.

    On the pty the agent is the pty host's child, recorded on a background thread once it
    is spawned, so waiting for its exec never delays the terminal relay. On a POSIX
    exec the exec (and direnv's own exec) keeps this pid and its start time for the agent,
    so this process is recorded inside the handoff, once the row's generation has begun,
    and from the argv about to run: its own command line is still the launcher's and
    cannot change while the call blocks. Windows has no exec (``execvp`` starts a new
    process), so nothing is recorded there. A failure to record never stops the launch.
    """
    from .. import session_run_state as _run_state

    def record(pid: int, cmdline: list[str] | None = None) -> None:
        with contextlib.suppress(Exception):
            _run_state.record_agent(session_id, pid, cmdline=cmdline)

    def record_in_background(pid: int) -> None:
        threading.Thread(target=record, args=(pid,), daemon=True).start()

    if on_pty:
        return _pty_handoff(
            session_id,
            launch_log=launch_log,
            diagnostic_path=diagnostic_path,
            on_start=None if probe else record_in_background,
        )
    if probe or sys.platform == "win32":
        return _exec_handoff

    def record_then_exec(file: str, args: list[str]) -> NoReturn:
        record(os.getpid(), list(args))
        _exec_handoff(file, args)

    return record_then_exec


def _exec_with_direnv(
    project_root: Path, command: list[str], handoff: Callable[[str, list[str]], NoReturn] = _exec_handoff
) -> None:
    """Replace this process with ``command``, under direnv when that is possible.

    direnv is an enhancement, never a precondition for starting a session.  Three
    cases are handled explicitly, because ``direnv exec`` fails *closed*: on an
    unapproved (or erroring) ``.envrc`` it exits non-zero and never runs the
    command at all.  Exec'ing it unconditionally therefore turned a mere trust
    prompt into a launch that died with only "…/.envrc is blocked" on stderr and
    no engine ever started.

    - No ``.envrc`` anywhere above the target: nothing to load, exec directly.
      This also lets sessions start on hosts without direnv installed.
    - ``.envrc`` present and usable: exec through ``direnv exec`` as before.
    - ``.envrc`` present but blocked/erroring: warn with the approval command and
      exec the engine anyway, without the project environment.  Losing project
      env vars is a degraded session; losing the session entirely is not
      recoverable from inside the tool.
    - ``.envrc`` present but direnv not installed: skip the approval hint (it
      would fail anyway) and exec the engine directly.

    The decision itself lives in :func:`_direnv_prefix` so the tmux ``--once``
    launch path applies the identical policy instead of its own hardcode.

    *handoff* is the exec itself, or :func:`_pty_handoff` on a bare launch whose
    compact transport is the launcher-owned pty; both raise ``FileNotFoundError``
    for a program that cannot be run.
    """
    prefix = _direnv_prefix(project_root)
    if prefix:
        # FileNotFoundError falls through to a direct exec below
        with contextlib.suppress(FileNotFoundError):
            handoff(prefix[0], [*prefix, *command])

    try:
        handoff(command[0], command)
    except FileNotFoundError:
        _out.error(Tag.LAUNCH, "handoff", f"{command[0]} not found on PATH.")
        sys.exit(1)


def _prepare_project_environment(directory: Path, config: dict, *, no_direnv: bool, reporter: LaunchReporter) -> None:
    """Approve the session worktree's ``.envrc`` before the handoff, or refuse the launch.

    The launcher's half of :func:`ai_cli.session.prepare_project_environment`; the
    session script's child body runs the same policy before every agent start through
    ``ai internal prepare-project-env``. A refusal exits before anything is handed off.
    """
    if no_direnv:
        reporter.detail("direnv", f"{directory / '.envrc'}: approval skipped (-D/--no-direnv)")
        return
    result = _session.prepare_project_environment(directory, config=config)
    if result.level is _out.Level.DETAIL:
        reporter.detail("direnv", result.message)
    elif result.ready:
        reporter.phase("direnv").outcome(result.message)
    else:
        reporter.error("direnv", result.message)
        sys.exit(1)


def _direnv_prefix(project_root: Path) -> list[str]:
    """The argv prefix that runs a program under direnv at ``project_root``, else ``[]``.

    That is ``direnv exec <root>``, or on native Windows, where ``direnv exec`` cannot
    run a native program, :mod:`ai_cli.direnv_exec` (see there).

    The single place the "direnv is an enhancement, never a precondition" policy
    described in :func:`_exec_with_direnv` is decided, so every launch path — bare
    exec and the tmux ``--once`` variants alike — makes the same call instead of
    hardcoding ``direnv exec`` and failing closed with exit 127 on a host that
    simply does not have direnv installed.
    """
    envrc = _find_envrc(project_root)
    if envrc is not None and _direnv_env_usable(project_root):
        from ..direnv_exec import prefix

        return prefix(project_root)
    if envrc is not None and _direnv_installed():
        _out.warning(
            Tag.LAUNCH,
            "direnv",
            f"direnv could not load {envrc} — starting without the project environment.\n"
            f"  Approve it with:  direnv allow {envrc.parent}",
        )
    return []


def _find_envrc(start: Path) -> "Path | None":
    """Return the nearest ``.envrc`` at or above ``start``, or None if there is none.

    direnv searches parent directories, so a repo without its own ``.envrc`` can
    still inherit one; checking only ``start`` would skip a usable environment.
    """
    try:
        resolved = start.resolve()
    except OSError:
        resolved = start
    for directory in (resolved, *resolved.parents):
        candidate = directory / ".envrc"
        if candidate.is_file():
            return candidate
    return None


def _direnv_installed() -> bool:
    """True when direnv is available on PATH."""
    return shutil.which("direnv") is not None


def _direnv_env_usable(project_root: Path) -> bool:
    """True when direnv can actually load the environment for ``project_root``.

    Delegates to the one portable probe so this and the worktree auto-approval in
    ``session.py`` cannot disagree. The previous ``direnv exec <dir> true`` probe
    always failed on Windows -- ``true`` is not an executable there -- which made
    this report "unusable" on a perfectly healthy setup and produced the endless
    approval nagging. See :func:`ai_cli.direnv_setup.envrc_loads`.
    """
    return _direnv_setup.envrc_loads(project_root)


def _session_shell_or_exit() -> str:
    """The interpreter tmux should run the session script with, or exit(1).

    Delegates the preference order to :func:`session_script.resolve_session_shell`
    (zsh first, bash as fallback) so the launcher and the template it generates
    can never disagree about which shell the session runs under.

    Exiting here is the point of the helper. ``tmux new-session`` returns 0 even
    when the pane's interpreter does not exist: the pane dies on exec, tmux tears
    the session down, and the attach that follows prints a bare ``[exited]`` with
    nothing to act on. An explicit error names the missing dependency instead.
    """
    shell = _session_script.resolve_session_shell()
    if shell is None:
        _out.error(
            Tag.LAUNCH,
            "session",
            "no usable shell for the tmux session — neither "
            f"{' nor '.join(_session_script.SESSION_SHELL_PREFERENCE)} was found on PATH.\n"
            "  Install one of them and retry (e.g. `sudo dnf install zsh` / `sudo apt install zsh`).",
        )
        sys.exit(1)
    return shell


def _decode_tmux_stderr(raw: str | bytes) -> str:
    """Decode captured tmux stderr without hiding the original diagnostic."""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


_EMIT_LEVELS = {"info": _out.Level.INFO, "warning": _out.Level.WARNING, "error": _out.Level.ERROR}


def _tmux_session_has_live_pane(session_name: str, *, socket: str | None = None) -> bool:
    """True when tmux has a session named exactly ``session_name`` with a live pane.

    The ``=name:`` target is load-bearing: a bare name is a PREFIX match in tmux, so
    ``c-x-1`` would answer for a live ``c-x-10``, and on tmux 3.7 a bare ``=name`` still
    resolves a window called ``name`` in another session.
    """
    result = subprocess.run(
        tmux_binary.argv_for_socket(socket, "list-panes", "-s", "-t", f"={session_name}:", "-F", "#{pane_dead}"),
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and "0" in (result.stdout or "").split()
