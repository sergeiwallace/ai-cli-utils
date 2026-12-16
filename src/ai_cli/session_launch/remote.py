"""Launch a session on a remote machine: remote shell probe, allocation request and the mosh plan."""

import contextlib
import json
import re
import shlex
import subprocess
import sys

from .. import config as _config
from .. import launch_reporter as _launch_reporter
from .. import output as _out
from .. import remote_machines as _remote_machines
from .. import retry as _retry
from ..launch_logging import AGENT_DIAGNOSTIC_ENV, REMOTE_DIAGNOSTIC_ENV
from ..launch_reporter import LaunchReporter
from ..output import Tag
from . import alias_guard as _alias_guard
from . import engine_command as _engine_command

# Probe run on the remote host's OWN default login shell (never assumed to be
# zsh) to pick the interpreter for the "-l -c <remote_cmd>" wrapper mosh/ssh
# hand to the remote. Mirrors session_script.SESSION_SHELL_PREFERENCE (zsh
# preferred, bash fallback); /bin/sh is a last-resort so a remote host with
# neither still gets a working shell instead of a bare execvp crash.
_REMOTE_SHELL_PROBE_CMD = "command -v zsh || command -v bash || echo /bin/sh"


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


def _missing_ssh_message(program: str) -> str:
    hint = "the Windows OpenSSH Client feature or Git for Windows" if sys.platform == "win32" else "OpenSSH"
    return f"'{program}' not found on PATH; install {hint}, then re-run"


def _resolve_remote_shell(preflight_ssh_args: list[str]) -> str:
    """Probe the remote host for an available login shell.

    Hardcoding "zsh" here previously meant a remote host without it (e.g. a
    minimal Fedora box) failed with mosh-server's own execvp error --
    invisible to the user because mosh's terminal-restore erases it before
    printing "[mosh is exiting.]". Falls back to "bash" on any
    probe failure (unreachable host, timeout) so a real connectivity problem
    still surfaces via the normal mosh/ssh path instead of failing here.
    """
    with contextlib.suppress(Exception):
        result = subprocess.run(
            [*preflight_ssh_args, _REMOTE_SHELL_PROBE_CMD],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        stdout = result.stdout
        if isinstance(stdout, str) and stdout.strip():
            found = stdout.strip().splitlines()[0].strip()
            if found:
                return found
    return "bash"


def _update_remote_ai_cli(preflight_ssh_args: list[str], remote_shell: str) -> tuple[bool, str]:
    """Best-effort: bring the remote host's own ai-cli-utils to current origin/main.

    A remote launch runs the generated supervisor entirely from the REMOTE
    host's own installed ai-cli-utils, not the local one -- a fix merged here
    does nothing for a remote session until that host's checkout is pulled and
    reinstalled. Nothing else keeps it current: the local session-launch
    auto-update (``_auto_update_if_stale``) only reinstalls when the local
    tree's packaged-source fingerprint drifts from what is installed, which
    says nothing about whether that local tree itself is behind origin. A
    remote host's checkout is not actively worked in day to day, so without
    this it silently falls behind -- measured at 40 (Framework) and 34
    (Hetzner) commits stale, including the fix for the exact
    "could not promote child process group to terminal foreground" hang this
    gap let two live remote sessions hit.

    ``ai update --quiet`` already does the pull + version-busted reinstall and
    is quiet by design for exactly this call site (see its own docstring). A
    failure here must never block the actual session launch -- swallowed and
    reported, not raised -- and is bounded by a timeout so a stalled fetch
    cannot hang the launch the way the promotion bug itself did.
    """
    remote_command = 'export PATH="$HOME/.local/bin:$PATH"; ai update --quiet'
    try:
        result = subprocess.run(
            [*preflight_ssh_args, f"{remote_shell} -l -c {shlex.quote(remote_command)}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "timed out after 30s"
    except Exception as exc:
        # A preflight step must never crash the launch -- matches
        # _resolve_remote_shell's own catch-all fallback for the same reason.
        return False, str(exc)
    output = (result.stdout or result.stderr or "").strip()
    if result.returncode != 0:
        return False, output or f"exit {result.returncode}"
    return True, output or "current"


class _RemoteCallCutOffError(Exception):
    """A remote call ended without an answer: it overran its timeout or was killed from outside.

    ``result`` is the call's completed process when there is one, so an exhausted retry can
    still report the call's own exit status.
    """

    def __init__(self, message: str, result: subprocess.CompletedProcess | None) -> None:
        super().__init__(message)
        self.result = result


# Platform difference: Python's ``signal`` module on Windows has no SIGKILL, SIGHUP or
# SIGQUIT, so signal names come from this fixed POSIX table instead. It is also the
# right table for a remote status: the remote shell numbers signals the POSIX way
# whatever OS the launcher runs on.
_POSIX_SIGNAL_NAMES = {1: "SIGHUP", 2: "SIGINT", 3: "SIGQUIT", 6: "SIGABRT", 9: "SIGKILL", 13: "SIGPIPE", 15: "SIGTERM"}


# Signals that end a call from outside it (an external kill, a shutdown) rather than
# from the user: a call cut off by one never ran to an answer, so asking again is safe.
_TRANSIENT_KILL_SIGNALS = frozenset({"SIGKILL", "SIGTERM"})


# Platform difference: only on POSIX does a negative subprocess status mean a signal.
# On Windows it is an NTSTATUS such as 0xC000013A read as a signed int.
_NEGATIVE_STATUS_IS_SIGNAL = sys.platform != "win32"


def _local_signal_status(returncode: int) -> bool:
    return returncode < 0 and _NEGATIVE_STATUS_IS_SIGNAL


def _exit_signal(returncode: int) -> str | None:
    """The POSIX name of the signal behind an ssh call's exit status, or None.

    A negative status (POSIX only) means the local ssh client itself was killed. A
    status above 128 is how the remote shell reports a command a signal ended.
    """
    if _local_signal_status(returncode):
        return _POSIX_SIGNAL_NAMES.get(-returncode)
    if 128 < returncode < 255:
        return _POSIX_SIGNAL_NAMES.get(returncode - 128)
    return None


def _remote_exit_text(returncode: int) -> str:
    sig = _exit_signal(returncode)
    if _local_signal_status(returncode):
        return f"the local ssh client was killed by {sig or f'signal {-returncode}'}"
    if returncode == 255:
        return "exit 255: ssh could not reach the remote host"
    if sig is not None:
        return f"exit {returncode}: the remote command was killed by {sig}"
    return f"exit {returncode}"


def _remote_call_killed_silently(result: subprocess.CompletedProcess) -> bool:
    if result.returncode == 0 or (result.stdout or "").strip() or (result.stderr or "").strip():
        return False
    return _exit_signal(result.returncode) in _TRANSIENT_KILL_SIGNALS


def _remote_allocation_failure_detail(stdout: str, stderr: str) -> str:
    """Extract the remote allocator's failure reason rather than echoing progress lines."""
    prefix_re = re.compile(
        r"^(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [A-Z]{2,5}\s+)?"
        r"(?:\[[^\]]+\]\s+)?"
        r"(?:[a-z][a-z0-9-]*:\s+)?"
        r"(?:error:\s*)?",
        re.IGNORECASE,
    )
    explicit_error_re = re.compile(r"\berror:", re.IGNORECASE)
    progress_re = re.compile(r"(?:\[launch\]\s+session:\s+)(?!error:|warning:)", re.IGNORECASE)

    def strip_prefix(line: str) -> str:
        stripped = prefix_re.sub("", line).strip()
        return stripped or line

    stderr_lines = [clean for line in stderr.splitlines() if (clean := _out.inert(line).strip())]
    stdout_lines = [clean for line in stdout.splitlines() if (clean := _out.inert(line).strip())]
    for lines in (stderr_lines, stdout_lines):
        error_indices = [idx for idx, line in enumerate(lines) if explicit_error_re.search(line)]
        if error_indices:
            tail = [strip_prefix(line) for line in lines[error_indices[-1] :]]
            return "\n".join(tail)
    non_progress_stderr = [line for line in stderr_lines if not progress_re.search(line)]
    if non_progress_stderr:
        return "\n".join(strip_prefix(line) for line in non_progress_stderr)
    if stdout_lines:
        return "\n".join(strip_prefix(line) for line in stdout_lines)
    if stderr_lines:
        return strip_prefix(stderr_lines[-1])
    return "no output"


def _request_remote_session_allocation(
    ssh_args: list[str],
    engine: str,
    project_prefix: str,
    name: str,
    remote_shell: str,
    naming_args: "list[str] | tuple[str, ...]" = (),
) -> tuple[str, str]:
    """Return the canonical session identity allocated by the remote host.

    The remote allocator answers with an existing live session for the slot when
    there is one, and that session may be one the remote host launched itself
    (``<engine>-<ai_name>``) rather than one another machine launched there
    (``<engine>-r-<ai_name>``). Both are attachable identities; only a fresh slot
    is always ``-r-``.
    """
    custom = naming_args[naming_args.index("--name") + 1] if "--name" in naming_args[:-1] else ""
    for value in (custom, name):
        _alias_guard.refuse_alias_name(
            engine, value, _launch_reporter.active(), project_prefix, host_alias=_alias_guard.ANY_HOST
        )
    remote_command = (
        'export PATH="$HOME/.local/bin:$PATH"; '
        f"ai internal allocate-session-name {shlex.quote(engine)} {shlex.quote(project_prefix)} {shlex.quote(name)}"
        + "".join(f" {shlex.quote(arg)}" for arg in naming_args)
    )
    ssh_command = [*ssh_args, f"{remote_shell} -l -c {shlex.quote(remote_command)}"]

    def attempt(current: _retry.Attempt) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(ssh_command, capture_output=True, text=True, timeout=current.timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise _RemoteCallCutOffError(f"no answer within {current.timeout:g} s", None) from exc
        if _remote_call_killed_silently(result):
            raise _RemoteCallCutOffError(_remote_exit_text(result.returncode), result)
        return result

    def retrying(current: _retry.Attempt, exc: Exception, next_timeout: float) -> None:
        _launch_reporter.active().warning(
            "session",
            f"remote session-name allocation was cut off ({exc}); "
            f"retrying (attempt {current.number + 1} of {current.of}, {next_timeout:g} s)",
        )

    try:
        result = _retry.run(
            "remote_allocation",
            attempt,
            transient=lambda exc: isinstance(exc, _RemoteCallCutOffError),
            on_retry=retrying,
        )
    except _retry.RetryExhaustedError as exhausted:
        cut_off = exhausted.last
        if not isinstance(cut_off, _RemoteCallCutOffError) or cut_off.result is None:
            raise RuntimeError(f"remote session-name allocation failed: {exhausted}") from exhausted
        result = cut_off.result
    if result.returncode != 0:
        detail = _remote_allocation_failure_detail(result.stdout or "", result.stderr or "")
        message = f"remote session-name allocation failed ({_remote_exit_text(result.returncode)}): {detail}"
        from .. import name_prompt as _name_prompt

        requested_name = None
        for idx, arg in enumerate(naming_args):
            if arg == "--name" and idx + 1 < len(naming_args):
                requested_name = naming_args[idx + 1]
                break
        refusal = _name_prompt.parse_remote_refusal(
            result.returncode, result.stdout, result.stderr, requested_name=requested_name
        )
        if refusal is not None:
            raise _name_prompt.RemoteAllocationRefusedError(refusal, message)
        raw_output = "\n".join(part for part in ((result.stderr or "").strip(), (result.stdout or "").strip()) if part)
        if raw_output:
            _launch_reporter.active().detail("session", raw_output)
        raise RuntimeError(message)
    try:
        allocation = json.loads(result.stdout)
        session_id = allocation["session_id"]
        ai_name = allocation["ai_name"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("remote session-name allocation returned an invalid response") from exc
    if not isinstance(session_id, str) or not isinstance(ai_name, str) or not ai_name:
        raise RuntimeError("remote session-name allocation returned an invalid identity")
    if session_id not in (f"{engine}-r-{ai_name}", f"{engine}-{ai_name}"):
        raise RuntimeError(
            f"remote session-name allocation returned inconsistent identities: session {session_id!r} "
            f"is neither {engine}-r-{ai_name} nor {engine}-{ai_name}"
        )
    return session_id, ai_name


def _request_remote_chief_session(
    ssh_args: list[str], remote_shell: str, remote_args: "list[str] | tuple[str, ...]" = (), *, engine: str = ""
) -> str:
    """Return the tmux session of the chief the remote host is running, or ``""``.

    An unnumbered chief request leaves the choice to the remote host, so this machine
    cannot compose the session's name. The remote host answers from its own registration
    and tmux sessions. Anything short of a clear answer (no chief running there, several
    candidates, a remote ``ai`` that predates the command, an unreadable reply) returns
    ``""`` and the caller keeps its own placeholder name. An ownership refusal
    from the host prevents dispatch.
    """
    remote_command = 'export PATH="$HOME/.local/bin:$PATH"; ai internal resolve-chief-session' + "".join(
        f" {shlex.quote(arg)}" for arg in (engine, *remote_args) if arg
    )
    try:
        result = subprocess.run(
            [*ssh_args, f"{remote_shell} -l -c {shlex.quote(remote_command)}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    if result.returncode == 2 and engine:
        raise RuntimeError(_remote_allocation_failure_detail(result.stdout or "", result.stderr or ""))
    if result.returncode != 0:
        return ""
    try:
        session_id = json.loads(result.stdout)["session_id"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return ""
    return session_id if isinstance(session_id, str) else ""


def _remote_agent_diagnostic_setup(path: str) -> str:
    return (
        f'export {AGENT_DIAGNOSTIC_ENV}="$HOME/{path}.agent"; '
        f'( umask 077; mkdir -p "$(dirname "${AGENT_DIAGNOSTIC_ENV}")" '
        f'&& touch "${AGENT_DIAGNOSTIC_ENV}" ) 2>/dev/null; '
    )


def _mosh_remote_command(remote_cmd: str, remote_diagnostic_file: str) -> str:
    """The shell command mosh runs on the remote host for ``remote_cmd``.

    Mosh restores the terminal after the remote command exits, which erases what it printed,
    and it carries no exit status back. Copy stderr to a file while also showing it live.
    This captures errors even before the remote launch log is initialized. Keep stdout on
    the terminal and record a failed command's own status separately from the pipe's status.
    The launch log mirror captures reporter lines independently of the shared terminal.
    """
    return (
        _remote_agent_diagnostic_setup(remote_diagnostic_file) + f'diagnostic_file="$HOME/{remote_diagnostic_file}"; '
        f'export {REMOTE_DIAGNOSTIC_ENV}="$diagnostic_file.launch"; '
        f'( umask 077; : > "${REMOTE_DIAGNOSTIC_ENV}" ); '
        'rm -f "$diagnostic_file" "$diagnostic_file.status"; '
        "exec 3>&1; "
        f"{{ ( {remote_cmd} ) 3>&-; "
        "remote_exit_code=$?; "
        'if [ "$remote_exit_code" -ne 0 ]; then printf "%s\\n" "$remote_exit_code" > "$diagnostic_file.status"; fi; '
        '} 2>&1 1>&3 | ( umask 077; tee "$diagnostic_file" >&2 ); '
        'remote_exit_code=0; if [ -f "$diagnostic_file.status" ]; '
        'then IFS= read -r remote_exit_code < "$diagnostic_file.status"; '
        'else rm -f "$diagnostic_file"; '
        'if [ -f "$diagnostic_file.launch" ]; then rm -f "$diagnostic_file.launch"; fi; fi; '
        'if [ ! -s "$diagnostic_file.agent" ]; then rm -f "$diagnostic_file.agent"; fi; '
        'exit "$remote_exit_code"'
    )


def _print_remote_launch_plan(
    *,
    engine: str,
    user: str,
    host: str,
    vpn_host: str,
    port: str,
    transport: str,
    remote_project: str,
    remote_prefix: str,
    name: str,
    resume: bool,
    bare: bool,
    remote_args: "list[str] | None" = None,
    confined: bool = False,
    permission_args: "list[str] | None" = None,
) -> None:
    """Report what a remote launch would do, having probed or mutated nothing.

    Mirrors ``_print_launch_plan``'s contract for the ``--remote`` path: no
    SSH/mosh connection at all (not even the read-only shell probe), no remote
    ``ai update``, no remote session allocation, no iTerm2 profile write. An
    unnamed launch's session identity can therefore not be resolved here --
    that requires asking the remote host for its next free slot -- so the plan
    states the request that would be made rather than a resolved id.
    """
    target = f"{user}@{vpn_host}" if vpn_host != host else f"{user}@{host}"
    remote_cmd = (
        f"ai {engine} --is-remote --project-prefix {shlex.quote(remote_prefix)} --project {shlex.quote(remote_project)}"
    )
    for remote_arg in remote_args or []:
        remote_cmd += f" {shlex.quote(remote_arg)}"
    if resume:
        remote_cmd += " --resume"
    if confined:
        remote_cmd += " --confined"
    for perm_arg in permission_args or []:
        remote_cmd += f" {shlex.quote(perm_arg)}"
    remote_cmd += f" {shlex.quote(name)}" if name else " <session name resolved via remote allocation at launch time>"
    perm_note = (
        f"{' '.join(permission_args)} (overrides remote machine profile)"
        if permission_args
        else "remote machine profile default"
    )
    lines = [
        "dry run -- nothing was created, started, or reaped.",
        f"  engine       {_engine_command._engine_display_name(engine)}",
        f"  mode         remote, {'bare' if bare else 'tmux'}",
        f"  target host  {target}:{port} ({transport})",
        "  session      "
        + (name or f"next available {remote_prefix}-prefixed slot on the remote host (not allocated)"),
        f"  project      {remote_project}   (prefix {remote_prefix})",
        f"  permissions  {perm_note}",
        f"  remote cmd   {remote_cmd}",
    ]
    if "--firstmate" in (remote_args or []):
        lines.insert(
            -1,
            "  role         firstmate: the remote host decides from its own chief home and tmux -- "
            "attach to its running chief, resume a registered chief that has stopped, or register a new one "
            "under its own host alias; a different running chief is refused",
        )
    _out.emit(Tag.PLAN, "plan", "\n".join(lines))


def _resolve_remote_project(project: str, config: dict) -> tuple[str, str]:
    """Return the project a remote-side launch should enter, and what supplied it.

    The three sources are tried in the order the launch trusts them, and strictly
    one at a time: ``get_remote_machine`` raises when no default machine is
    configured, so a launch that was handed ``--project`` must never reach it.
    """
    if project:
        return project, "-p/--project"
    configured = _config.get_remote_machine(config).get("project")
    if configured:
        return configured, "[remote] project in the config file"
    main_project = _config._get_main_project_name()
    if main_project:
        return main_project, "[project] main_project in the config file"
    return "", ""


def _receive_remote_exit(record_id):
    from ..session_exit import receive_remote_exit

    return receive_remote_exit(record_id)
