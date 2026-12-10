"""Durable, generation-fenced teardown for an owning-host session."""

import math
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass

import psutil
from portalocker.exceptions import LockException

from . import session_naming, tmux_binary
from . import session_registry as registry
from . import session_run_state as state


@dataclass(frozen=True)
class ProcessIdentity:
    """A PID and its exact ``psutil.Process.create_time()`` timestamp."""

    pid: int
    started_at: float


@dataclass(frozen=True)
class TmuxIdentity:
    """An opaque session ID and its ``@ai_cli_session_generation`` token."""

    session_id: str
    generation: str


@dataclass(frozen=True)
class ExitResult:
    registry_committed: bool
    complete: bool
    errors: tuple[str, ...] = ()


def _process(target: ProcessIdentity) -> psutil.Process | None:
    try:
        proc = psutil.Process(target.pid)
        if proc.create_time() != target.started_at:
            raise ValueError(f"process identity mismatch for pid {target.pid}")
        # A server can be shared by unrelated sessions. This is a refusal check,
        # never a way to discover or select signal targets by process name.
        try:
            name = proc.name()
        except SystemError as exc:
            # On POSIX, name() reads argv for a name of 15 or more characters, and psutil on
            # macOS can raise SystemError there (sysctl KERN_PROCARGS2). An unreadable name
            # could be the tmux server's, so the target is refused.
            raise ValueError(f"refusing to signal pid {target.pid}: process name unreadable") from exc
        if name.split(":", 1)[0] in tmux_binary.server_process_names():
            raise ValueError("refusing to signal a tmux server process")
        if proc.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return None
        return proc
    except psutil.NoSuchProcess:
        return None


def _tmux(args: list[str], timeout: float = 2) -> str | None:
    try:
        result = subprocess.run(tmux_binary.argv(*args), capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        # A loaded host can answer slowly; report it as an ordinary failure to establish ownership.
        raise ValueError("tmux did not answer in time") from exc
    if result.returncode:
        # An already removed session/server is successful idempotent cleanup.
        if any(message in result.stderr for message in ("can't find session:", "no server running on")) or (
            "error connecting to" in result.stderr and "(No such file or directory)" in result.stderr
        ):
            return None
        raise ValueError("tmux ownership or removal could not be established")
    return result.stdout.strip()


def _tmux_server(target: TmuxIdentity, timeout: float = 2) -> int | None:
    answer = _tmux(
        ["display-message", "-p", "-t", target.session_id, "#{session_id}|#{@ai_cli_session_generation}|#{pid}"],
        timeout=timeout,
    )
    if answer is None:
        return None
    fields = answer.split("|")
    if len(fields) != 3 or fields[:2] != [target.session_id, target.generation] or not fields[2].isdigit():
        if fields[0] == "" and _tmux_session_gone(target.session_id, timeout):
            return None
        raise ValueError("tmux session identity mismatch")
    return int(fields[2])


def _tmux_session_gone(session_id: str, timeout: float = 2) -> bool:
    """True when tmux names no session ``session_id``.

    ``display-message`` and ``if-shell -F`` accept a target that names no session and
    expand their format with empty fields, exit 0 (tmux 3.7c), so only ``has-session``
    tells a session that ended from one that changed owner.
    """
    return _tmux(["has-session", "-t", session_id], timeout=timeout) is None


def _cleanup(targets: dict, timeout: float) -> list[str]:
    processes = [ProcessIdentity(**targets[key]) for key in ("agent", "supervisor") if targets.get(key)]
    tmux = TmuxIdentity(**targets["tmux"]) if targets.get("tmux") else None
    # Inspect the exact session before signalling anything: a supplied server pid
    # must never turn a session teardown into teardown of a shared server.
    server = _tmux_server(tmux) if tmux else None
    if server in {target.pid for target in processes}:
        raise ValueError("refusing to signal the shared tmux server pid")
    for target in processes:
        _process(target)
    errors = []

    def send(target, *, force=False):
        proc = _process(target)
        if proc is None:
            return
        if force:
            proc.kill()  # psutil rechecks identity and uses the native Windows API.
        else:
            # Native Windows has no POSIX stop/continue signals. Elsewhere every target is
            # continued first, as process_probe's escalation does: a stopped target acts on
            # SIGTERM only once continued, and one status read cannot be trusted to say it is
            # stopped (macOS CI once read a stopped target as not stopped). SIGCONT to a
            # running process does nothing.
            if sys.platform != "win32":
                proc.send_signal(signal.SIGCONT)
                proc = _process(target)
                if proc is None:
                    return
            proc.send_signal(signal.SIGTERM)

    pending = list(dict.fromkeys(processes))
    for force in (False, True):
        survivors = []
        for target in pending:
            try:
                send(target, force=force)
                survivors.append(target)
            except psutil.NoSuchProcess:
                pass
            except (psutil.Error, ValueError, OSError) as exc:
                errors.append(str(exc))
        deadline = time.monotonic() + timeout
        pending = survivors
        while pending:
            survivors = []
            for target in pending:
                try:
                    if _process(target) is not None:
                        survivors.append(target)
                except (psutil.Error, ValueError, OSError) as exc:
                    errors.append(str(exc))
            pending = survivors
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(min(0.02, max(0, deadline - time.monotonic())))
    errors.extend(f"pid {target.pid} survived teardown" for target in pending)
    # A refused identity must also prevent indirect termination through tmux.
    if tmux and not errors and server is not None:
        answer = _tmux(
            [
                "if-shell",
                "-F",
                "-t",
                tmux.session_id,
                "#{==:#{session_id}|#{@ai_cli_session_generation}," + tmux.session_id + "|" + tmux.generation + "}",
                f"kill-session -t '{tmux.session_id}'",
                "display-message -p __ownership_mismatch__",
            ]
        )
        if answer is not None and "__ownership_mismatch__" in answer and not _tmux_session_gone(tmux.session_id):
            errors.append("tmux session identity mismatch")
    return errors


def exit_session(
    name: str,
    *,
    host: str,
    generation: str,
    agent: ProcessIdentity | None = None,
    supervisor: ProcessIdentity | None = None,
    tmux: TmuxIdentity | None = None,
    timeout: float = 5,
) -> ExitResult:
    """Persist exit before bounded cleanup; execute only on the owning host.

    Callers supply verified run identities, never discovered process names. A retry
    may omit all targets to reuse the identities stored with the committed exit.
    ``host`` must be the caller's locally established host identity. Each wait is
    bounded by ``timeout``; each tmux operation has a separate two-second bound.
    """
    committed = False
    try:
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be finite and nonnegative")
        for target in (agent, supervisor):
            if target and (
                type(target.pid) is not int
                or target.pid <= 1
                or target.pid == os.getpid()
                or not math.isfinite(target.started_at)
                or target.started_at <= 0
            ):
                raise ValueError("invalid process identity or caller pid")
        if tmux and (
            not re.fullmatch(r"\$[0-9]+", tmux.session_id) or not re.fullmatch(r"[A-Za-z0-9_-]+", tmux.generation)
        ):
            raise ValueError("invalid tmux identity")
        targets = {
            "agent": asdict(agent) if agent else None,
            "supervisor": asdict(supervisor) if supervisor else None,
            "tmux": asdict(tmux) if tmux else None,
        }
        saved = state.request_manual_exit(name, host=host, generation=generation, targets=targets)
        committed = True
        errors = []

        def clean(doc):
            row = state._find(doc, name)
            if row.get("generation") != generation or not session_naming.machine_identity(host).matches(
                row.get("owning_host")
            ):
                raise ValueError("session host or generation changed before cleanup")
            try:
                errors.extend(_cleanup(state.exit_teardown(saved)["targets"], timeout))
            except (ValueError, OSError, subprocess.SubprocessError, psutil.Error) as exc:
                errors.append(str(exc))
            state.exit_teardown(row).update(errors=errors, complete=not errors)
            row["exit"] = dict(row["supervisor_exit"])
            return True

        # Keep begin()/other transitions out until all signals and tmux fencing
        # finish. The durable exit was committed in the preceding transaction.
        registry._mutate(clean, timeout=2)
        return ExitResult(True, not errors, tuple(errors))
    except (
        ValueError,
        OSError,
        subprocess.SubprocessError,
        psutil.Error,
        registry.RegistryError,
        LockException,
    ) as exc:
        return ExitResult(committed, False, (str(exc),))


def _verified_agent(row: dict) -> ProcessIdentity | None:
    """The row's recorded agent, when its pid still names that process and generation.

    A ``shared-daemon`` agent never qualifies: its tools descend from the daemon, not from
    this pid, so no ancestry through it proves the session.
    """
    identity = row.get("agent_identity") or {}
    if identity.get("engine_binding") != "exclusive":
        return None
    pid, started_at = identity.get("pid"), identity.get("started_at")
    if (
        type(pid) is not int
        or not isinstance(started_at, (int, float))
        or identity.get("generation") != row.get("generation")
    ):
        return None
    try:
        if abs(psutil.Process(pid).create_time() - started_at) > 0.01:
            return None
    except psutil.Error:
        return None
    return ProcessIdentity(pid, float(started_at))


def _shared_daemon_session(doc: dict, here) -> str | None:
    """The canonical name of the caller's session when its agent is daemon-backed.

    The caller is named by ``AI_SESSION_NAME``, which the launcher exports into the agent.
    That variable is only a name, never ownership evidence: it selects the refusal message.
    """
    caller = os.environ.get("AI_SESSION_NAME", "")
    for row in doc["sessions"]:
        if (
            row.get("kind") == "local"
            and here.matches(row.get("owning_host"))
            and row.get("canonical_name") == caller
            and (row.get("agent_identity") or {}).get("engine_binding") == "shared-daemon"
        ):
            return caller
    return None


def _registry_name(doc: dict, name: str, here) -> str:
    """The registry key for NAME: the key itself, or the one row whose canonical name it is.

    Rows are keyed by tmux session name (``cx-r-<canonical>``); an operator names the
    session by the canonical name every client shows. A row whose run has exited does not
    compete with one that has not, so an old registration launched the other way (local or
    remote) leaves the name resolving to the live one.
    """
    local = [r for r in doc["sessions"] if r.get("kind") == "local"]
    if any(r.get("name") == name for r in local):
        return name
    aliases = {f"{engine}{remote}-{name}" for engine in state.FAMILIES for remote in ("", "-r")}
    rows = [r for r in local if r.get("name") in aliases and here.matches(r.get("owning_host"))]
    matches = [r["name"] for r in rows]
    live = [r["name"] for r in rows if state.run_state(r) != "exited"]
    if len(matches) > 1 and len(live) == 1:
        return live[0]
    if len(matches) > 1:
        raise ValueError(f"session {name!r} names several registered sessions ({', '.join(sorted(matches))})")
    return matches[0] if matches else name


def resolve_exit(name: str | None) -> tuple[dict, dict, bool]:
    """Resolve only recorded process identities; ancestry proves an implicit name.

    Old supervisors without a birth identity must be relaunched before they can
    use this command. Environment variables and launcher PIDs are not ownership
    evidence: both can outlive or be inherited by another session.
    """
    import json

    from .process_probe import StartTimeMatch, normalize_proc_start, probe_for
    from .session_adopt import live_sessions

    doc = registry.load_registry()
    host = state.config.load_config(read_only=True).get("machine", {}).get("host_id") or doc["machine"]
    here = session_naming.machine_identity(host)
    ancestors = {p.pid for p in psutil.Process().parents()}
    sessions = live_sessions()
    probe = probe_for()
    verified = []
    for session in sessions:
        names = (session.name, f"c-{session.name}", f"c-r-{session.name}")
        if (name is None and session.pid not in ancestors) or (name is not None and name not in names):
            continue
        data = json.loads(session.record.read_text(encoding="utf-8"))
        before = psutil.Process(session.pid).create_time()
        if probe.start_time_match(session.pid, normalize_proc_start(data.get("procStart"))) is not StartTimeMatch.MATCH:
            raise ValueError("cannot verify session record process start time; nothing signalled")
        target = ProcessIdentity(session.pid, before)
        _process(target)
        verified.append((session, target))
    if name is None:
        current = [(s, target) for s, target in verified if s.pid in ancestors]
        unverified = (
            "cannot verify current session: expected one ancestor with a matching session record and process start time"
        )
        if len(current) > 1:
            raise ValueError(unverified)
        if current:
            session, _target = current[0]
            names = {session.name, f"c-{session.name}", f"c-r-{session.name}"}
            matches = [
                r
                for r in doc["sessions"]
                if r.get("kind") == "local" and r.get("name") in names and here.matches(r.get("owning_host"))
            ]
        else:
            matches = [
                r
                for r in doc["sessions"]
                if r.get("kind") == "local"
                and here.matches(r.get("owning_host"))
                and (agent := _verified_agent(r)) is not None
                and agent.pid in ancestors
            ]
            if not matches:
                shared = _shared_daemon_session(doc, here)
                if shared:
                    raise ValueError(
                        f"cannot verify current session: {shared} runs on Codex's shared app-server daemon, so no "
                        f"process ancestry proves it from inside; pass the name: ai exit-session {shared}"
                    )
                raise ValueError(unverified)
        if len(matches) != 1:
            raise ValueError(
                "cannot verify current session: session record does not identify one owning-host registry row"
            )
        resolved_name = matches[0]["name"]
    else:
        resolved_name = _registry_name(doc, name, here)
    row = state._find(doc, resolved_name)
    if not here.matches(row.get("owning_host")) or not row.get("generation"):
        raise ValueError("session host or generation cannot be verified")
    saved = state.exit_teardown(row)
    if saved.get("generation") == row["generation"]:
        targets = saved["targets"]
    else:
        supervisor = row.get("supervisor_identity") or {}
        if supervisor.get("generation") != row["generation"]:
            raise ValueError("supervisor identity is missing or stale; relaunch this session before using exit-session")
        target = ProcessIdentity(supervisor["pid"], supervisor["started_at"])
        _process(target)
        agents = [(s, t) for s, t in verified if row["name"] in (s.name, f"c-{s.name}", f"c-r-{s.name}")]
        if len(agents) > 1:
            raise ValueError("multiple agent records claim this session; refusing teardown")
        agent = agents[0][1] if agents else _verified_agent(row)
        if agent and target.pid not in {p.pid for p in psutil.Process(agent.pid).parents()} | {agent.pid}:
            raise ValueError("agent record is not descended from the recorded supervisor")
        targets = {
            "agent": asdict(agent) if agent else None,
            "supervisor": asdict(target),
            "tmux": supervisor.get("tmux"),
        }
    self_exit = any(t and t.get("pid") in ancestors for k, t in targets.items() if k != "tmux")
    return row, targets, self_exit


# Windows process-creation flags, spelled out because ``subprocess`` defines them only on Windows.
WINDOWS_HIDDEN_CONSOLE = 0x08000000  # CREATE_NO_WINDOW
WINDOWS_NEW_PROCESS_GROUP = 0x00000200  # CREATE_NEW_PROCESS_GROUP


def detach_cleanup(name: str, *, host: str, generation: str, timeout: float) -> subprocess.Popen:
    """Continue a committed self-exit outside the agent's terminal/process group."""
    from .session_lifecycle import pinned_python

    path = registry.registry_path().as_posix()
    code = (
        "from pathlib import Path; from ai_cli import session_registry as registry; "
        f"registry.registry_path = lambda: Path({path!r}); "
        "from ai_cli.session_exit import exit_session; "
        f"result = exit_session({name!r}, host={host!r}, generation={generation!r}, timeout={timeout!r}); "
        "sys.exit(0 if result.complete else 1)"
    )
    # On Windows a hidden console of its own, never none at all: a process with no
    # console gives every console program it starts (tmux, git) a new visible window.
    creationflags = WINDOWS_HIDDEN_CONSOLE | WINDOWS_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    return subprocess.Popen(
        pinned_python(code),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        start_new_session=sys.platform != "win32",
    )


def owning_receipt(name: str, generation: str | None = None, timeout: float = 5) -> dict:
    """Read an owning-host generation, optionally tearing down that exact run."""
    local_host = (
        state.config.load_config(read_only=True).get("machine", {}).get("host_id")
        or registry.load_registry()["machine"]
    )
    row = state._find(registry.load_registry(), name)
    if not session_naming.machine_identity(local_host).matches(row.get("owning_host")) or not row.get("generation"):
        raise ValueError("owning host or generation cannot be verified")
    if generation:
        if row["generation"] != generation:
            raise ValueError("session generation changed; nothing signalled")
        row, targets, self_exit = resolve_exit(name)
        if self_exit:
            raise ValueError("remote teardown must run outside the target session")
        result = exit_session(
            name,
            host=local_host,
            generation=generation,
            timeout=timeout,
            agent=ProcessIdentity(**targets["agent"]) if targets.get("agent") else None,
            supervisor=ProcessIdentity(**targets["supervisor"]) if targets.get("supervisor") else None,
            tmux=TmuxIdentity(**targets["tmux"]) if targets.get("tmux") else None,
        )
        if not result.complete:
            raise ValueError("remote cleanup unresolved: " + "; ".join(result.errors))
        row = state._find(registry.load_registry(), name)
    return {
        key: row.get(key)
        for key in (
            "name",
            "owning_host",
            "generation",
            "run_state",
            "changed_at",
            "ended_at",
            "transition_seq",
            "exit",
            "supervisor_exit",
        )
    }


def owning_host_command(row: dict, command: list[str]) -> list[str]:
    """The SSH command line that runs ``command`` on the owning host a remote mirror records."""
    import shlex
    from pathlib import Path

    remote = row.get("remote") or {}
    machine = state.config.get_remote_machine(state.config.load_config(read_only=True), remote.get("alias") or "")
    host = machine.get("vpn_host") or machine.get("host")
    if not host or not remote.get("session"):
        raise ValueError("remote host or session is missing")
    args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", str(machine.get("port", 22))]
    if machine.get("identity_file"):
        args += ["-i", str(Path(machine["identity_file"]).expanduser())]
    args.append(f"{machine['user']}@{host}" if machine.get("user") else host)
    return [*args, 'export PATH="$HOME/.local/bin:$PATH"; ' + shlex.join(command)]


def _remote_receipt(row: dict, *, generation: str | None = None, timeout: float = 5) -> dict:
    import json

    remote = row.get("remote") or {}
    command = ["ai", "sessions", "_exit-receipt", remote.get("session") or ""]
    if generation:
        command += [generation, str(timeout)]
    done = subprocess.run(
        owning_host_command(row, command),
        capture_output=True,
        text=True,
        check=False,
        timeout=15 + 2 * timeout,
    )
    if done.returncode:
        raise ValueError("owning host did not acknowledge the exit receipt")
    receipt = json.loads(done.stdout)
    if (
        not isinstance(receipt, dict)
        or receipt.get("name") != remote["session"]
        or not isinstance(receipt.get("generation"), str)
        or not receipt["generation"]
        or not receipt.get("owning_host")
        or receipt.get("run_state") not in {"running", "exited", "unknown"}
        or (generation and receipt["generation"] != generation)
        or (
            row.get("owning_host")
            and not session_naming.machine_identity(row["owning_host"]).matches(receipt["owning_host"])
        )
    ):
        raise ValueError("invalid owning-host generation receipt")
    return receipt


def _accept_receipt(snapshot: dict, receipt: dict) -> bool:
    teardown = state.exit_teardown(receipt)
    if receipt["run_state"] != "exited" or teardown.get("generation") != receipt["generation"]:
        return False
    if not teardown.get("complete") or not receipt.get("ended_at"):
        raise ValueError("owning-host exit committed; cleanup remains unresolved")

    def update(doc):
        row = next((r for r in doc["sessions"] if r.get("id") == snapshot["id"]), None)
        if row is None or row != snapshot:
            raise ValueError("client mirror changed while awaiting receipt")
        row.update(receipt)
        row["exit_receipt_client_id"] = snapshot["id"]
        return True

    registry._mutate(update, timeout=2)
    return True


def remote_mirror(name: str | None) -> dict | None:
    """An explicit remote mirror is the only authority for selecting a remote host."""
    if name is None:
        return None
    rows = [r for r in registry.load_registry()["sessions"] if r.get("kind") == "remote" and r.get("name") == name]
    if len(rows) > 1:
        raise ValueError("multiple remote mirrors match; remote exit unresolved")
    return rows[0] if rows else None


def request_remote_exit(row: dict, *, timeout: float, dry_run: bool = False) -> None:
    """Fence an owning-host exit and acknowledge it without signalling the client shell."""
    try:
        receipt = _remote_receipt(row, timeout=timeout)
        if dry_run:
            return
        receipt = _remote_receipt(row, generation=receipt["generation"], timeout=timeout)
        if not _accept_receipt(row, receipt):
            raise ValueError("owning host did not acknowledge a completed exit")
    except (ValueError, OSError, subprocess.SubprocessError, registry.RegistryError, LockException) as exc:
        raise ValueError(f"remote exit unresolved: {exc}") from exc


REMOTE_CLEANUP_WAIT = 30.0
REMOTE_CLEANUP_RETRY_INTERVAL = 2.0


def _cleanup_pending(receipt: dict) -> bool:
    """True when the owner committed an exit of this run but has not recorded its cleanup done."""
    teardown = state.exit_teardown(receipt)
    return (
        receipt["run_state"] == "exited"
        and teardown.get("generation") == receipt["generation"]
        and not (teardown.get("complete") and receipt.get("ended_at"))
    )


def _finish_remote_cleanup(row: dict, receipt: dict) -> dict:
    """Retry the owner's generation-fenced cleanup until it completes or the wait runs out.

    The owner commits the exit before it signals anything, so a client sees the agent end
    while that cleanup still runs, and a loaded host can take several seconds to finish it.
    The fenced receipt reruns ``exit_session`` on the identities the committed exit stored, the
    same retry ``ai exit-session`` makes, so it cannot signal a later run of the session.
    """
    deadline = time.monotonic() + REMOTE_CLEANUP_WAIT
    while True:
        try:
            receipt = _remote_receipt(row, generation=receipt["generation"])
        except (ValueError, OSError, subprocess.SubprocessError):
            try:
                receipt = _remote_receipt(row)
            except (ValueError, OSError, subprocess.SubprocessError):
                return receipt
        if not _cleanup_pending(receipt) or time.monotonic() >= deadline:
            return receipt
        time.sleep(REMOTE_CLEANUP_RETRY_INTERVAL)


def _unfinished_cleanup_message(row: dict, receipt: dict) -> str:
    import shlex

    remote = row.get("remote") or {}
    session, host = remote.get("session") or row.get("name"), remote.get("alias") or "the owning host"
    exit_record = receipt.get("supervisor_exit") or {}
    errors = "; ".join(state.exit_teardown(receipt).get("errors") or []) or "it had not finished"
    message = (
        f"remote session {session} on {host} has ended ({exit_record.get('cause') or 'exit'} at "
        f"{receipt.get('ended_at') or exit_record.get('at') or 'an unrecorded time'}), so this client will not "
        f"reconnect. Its cleanup there did not complete: {errors}. To finish the cleanup, run "
        f"`ai exit-session {session}` on {host}"
    )
    relaunch = row.get("relaunch_argv")
    return message + (f"; to start the session again, run `{shlex.join(relaunch)}`." if relaunch else ".")


def receive_remote_exit(record_id: str) -> bool:
    """Check for a manual-exit receipt before either transport retries a connection."""
    import click

    row = next((r for r in registry.load_registry()["sessions"] if r.get("id") == record_id), None)
    if row is None or row.get("kind") != "remote":
        return False
    teardown = state.exit_teardown(row)
    if (
        row.get("exit_receipt_client_id") == record_id
        and row.get("run_state") == "exited"
        and teardown.get("generation") == row.get("generation")
        and teardown.get("complete")
    ):
        # A later host outage cannot revoke a receipt already acknowledged for
        # this client launch. Reattachment creates a new record ID and drops it.
        return True
    try:
        receipt = _remote_receipt(row)
    except (ValueError, OSError, subprocess.SubprocessError):
        # Unreachable hosts prove nothing; ordinary transport recovery still applies.
        return False
    if _cleanup_pending(receipt):
        receipt = _finish_remote_cleanup(row, receipt)
        if _cleanup_pending(receipt):
            raise click.ClickException(_unfinished_cleanup_message(row, receipt))
    try:
        return _accept_receipt(row, receipt)
    except (ValueError, OSError, registry.RegistryError, LockException) as exc:
        raise click.ClickException(f"remote exit unresolved: {exc}") from exc
