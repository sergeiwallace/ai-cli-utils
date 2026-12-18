"""Durable, generation-fenced teardown for an owning-host session."""

import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path

import psutil
from portalocker.exceptions import LockException

from . import host_fence, session_naming, tmux_binary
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


def _tmux(args: list[str], timeout: float = 2, *, socket: str | None = None) -> str | None:
    try:
        if socket is not None:
            args = ["-S", socket, *args]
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


def _tmux_session_gone(session_id: str, timeout: float = 2, *, socket: str | None = None) -> bool:
    """True when tmux names no session ``session_id``.

    ``display-message`` and ``if-shell -F`` accept a target that names no session and
    expand their format with empty fields, exit 0 (tmux 3.7c), so only ``has-session``
    tells a session that ended from one that changed owner.
    """
    arguments = ["has-session", "-t", session_id]
    if socket is None:
        return _tmux(arguments, timeout=timeout) is None
    return _tmux(arguments, timeout=timeout, socket=socket) is None


_TMUX_FENCE = "#{session_id}|#{@ai_cli_session_generation}"
_TMUX_PANE_FENCE = (
    _TMUX_FENCE
    + "|#{pid}|#{session_windows}|#{window_linked}|#{window_panes}|#{pane_id}|#{pane_dead}|#{pane_pid}|#{pane_dead_time}"
)


def _kill_tmux(session_id: str, expected: str, *, fence: str = _TMUX_FENCE, socket: str | None = None) -> None:
    if not re.fullmatch(r"\$[0-9]+", session_id):
        raise ValueError("invalid tmux session identity")
    arguments = [
        "if-shell",
        "-F",
        "-t",
        session_id,
        f"#{{==:{fence},{expected}}}",
        f"kill-session -t '{session_id}'",
        "display-message -p __ownership_mismatch__",
    ]
    answer = _tmux(arguments) if socket is None else _tmux(arguments, socket=socket)
    if answer is not None and "__ownership_mismatch__" in answer and not _tmux_session_gone(session_id, socket=socket):
        raise ValueError("tmux session identity mismatch")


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
        _kill_tmux(tmux.session_id, f"{tmux.session_id}|{tmux.generation}")
    return errors


def full_exit_socket(session_id: str, server: int) -> dict:
    """Pin the server socket and birth identity when a compatible wrapper binds."""
    address = os.environ.get("TMUX", "").rsplit(",", 2)[0] or None
    socket = _tmux(["display-message", "-p", "-t", session_id, "#{socket_path}"], socket=address)
    if not socket or not Path(socket).is_absolute():
        raise ValueError("absolute tmux socket path could not be established")
    return {"socket": socket, "pid": server, "started_at": psutil.Process(server).create_time()}


def _maintenance_tmux(tmux: dict, *, dead: bool) -> None:
    """Prove single-pane ownership before arming, or before removing a dead pane.

    tmux 3.8 can omit the PID as soon as the PTY closes. The death time
    corroborates that tmux reaped the child and fences the observed dead pane.
    """
    server, session_id, pane, supervisor = (tmux[k] for k in ("server", "session_id", "pane", "supervisor"))
    if (
        not re.fullmatch(r"\$[0-9]+", session_id)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", tmux["generation"])
        or not re.fullmatch(r"%[0-9]+", pane)
        or type(supervisor) is not int
        or type(server["pid"]) is not int
    ):
        raise ValueError("invalid full-exit tmux identity")
    socket = server["socket"]
    expected = f"{session_id}|{tmux['generation']}|{server['pid']}|1|0|1|{pane}|{int(dead)}"
    if _tmux_session_gone(session_id, socket=socket):
        if dead:
            return
        raise ValueError("exact tmux session is absent")
    if psutil.Process(server["pid"]).create_time() != server["started_at"]:
        raise ValueError("tmux server process identity changed")
    proof = _tmux(["display-message", "-p", "-t", session_id, _TMUX_PANE_FENCE], socket=socket)
    identity, _, death_time = (proof or "").rpartition("|")
    identity, _, pane_pid = identity.rpartition("|")
    reaped_without_pid = dead and not pane_pid and bool(death_time)
    if (
        proof is None
        or identity != expected
        or (death_time and not re.fullmatch(r"[1-9][0-9]*", death_time))
        or (pane_pid != str(supervisor) and not reaped_without_pid)
    ):
        raise ValueError("tmux session does not have the one expected owned pane")
    if dead:
        _kill_tmux(session_id, proof, fence=_TMUX_PANE_FENCE, socket=socket)
        if not _tmux_session_gone(session_id, socket=socket):
            raise ValueError("exact tmux session still exists")


def _checkpoint(path: object, request: str, row: dict, agent: dict) -> dict:
    """Bind the native driver's checkpoint receipt to the request and its contents."""
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError("an absolute checkpoint receipt path is required")
    try:
        with Path(path).open("rb") as handle:
            contents = handle.read(65537)
        receipt = json.loads(contents) if len(contents) <= 65536 else None
    except (OSError, ValueError) as exc:
        raise ValueError("checkpoint receipt could not be read") from exc
    if (
        not isinstance(receipt, dict)
        or receipt.get("name") != row["name"]
        or receipt.get("generation") != row["generation"]
        or receipt.get("agent") != agent
        or receipt.get("request_id") != request
        or not isinstance(receipt.get("conversation_id"), str)
        or not receipt["conversation_id"]
    ):
        raise ValueError("checkpoint receipt lacks the expected request, client, generation or conversation binding")
    return {"path": path, "conversation_id": receipt["conversation_id"], "sha256": hashlib.sha256(contents).hexdigest()}


def _full_exit_row(doc: dict, name: str, generation: str) -> dict:
    row = state._find(doc, name)
    host = state.config.load_config(read_only=True).get("machine", {}).get("host_id") or doc["machine"]
    if (
        not generation
        or row.get("generation") != generation
        or not session_naming.machine_identity(host).matches(row.get("owning_host"))
    ):
        raise ValueError("session host or generation mismatch")
    return row


def _owned_descendants(targets: dict) -> list[dict]:
    supervisor = _process(ProcessIdentity(**targets["supervisor"]))
    agent = _process(ProcessIdentity(**targets["agent"]))
    if supervisor is None or agent is None or supervisor not in agent.parents():
        raise ValueError("live agent ancestry does not match the recorded supervisor")
    if supervisor.pid == os.getpid() or supervisor in psutil.Process().parents():
        raise ValueError("full exit driver must run outside the targeted session")
    if os.getsid(supervisor.pid) != supervisor.pid:
        raise ValueError("supervisor does not own its terminal process session")
    return _descendants(supervisor)


def _descendants(supervisor: psutil.Process) -> list[dict]:
    result = []
    for process in supervisor.children(recursive=True):
        try:
            result.append(asdict(ProcessIdentity(process.pid, process.create_time())))
        except psutil.NoSuchProcess:
            continue
    return result


def _session_processes_remain(supervisor_pid: int) -> bool:
    """Check the POSIX terminal session, including processes reparented during quit."""
    for process in psutil.process_iter(["status"]):
        if process.info["status"] in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            continue
        try:
            if os.getsid(process.pid) == supervisor_pid:
                return True
        except ProcessLookupError:
            continue
    return False


def _require_full_exit_boot(row: dict) -> None:
    from . import session_boot_unit

    cfg = state.settings()
    if not cfg["on_boot"] or state.WIND_DOWN_CAUSE not in cfg["causes"]:
        raise ValueError("boot relaunch for maintenance exits is disabled")
    if (
        row.get("relaunch", "auto") not in ("auto", "always")
        or row.get("remote_takeover")
        or state.tombstone_path(row["name"], row["owning_host"]).exists()
    ):
        raise ValueError("owning session policy or safety state forbids boot relaunch")
    if not session_boot_unit.manage("status").endswith(": installed and enabled"):
        raise ValueError("boot relaunch unit is absent, disabled or outdated")


def _full_exit_targets(row: dict, reboot: bool) -> tuple[str, dict]:
    generation = row["generation"]
    supervisor = row.get("supervisor_identity") or {}
    boot = registry.current_boot_id()
    if not boot or boot != row.get("boot_id"):
        raise ValueError("owning boot identity cannot be verified")
    if state.run_state(row) != "running" or state.exit_teardown(row) or row.get("wind_down") or row.get("probe"):
        raise ValueError("session does not have an unclaimed running generation")
    if (
        supervisor.get("generation") != generation
        or supervisor.get("full_exit_protocol") != state.FULL_EXIT_PROTOCOL
        or not supervisor.get("full_exit_tmux")
    ):
        raise ValueError("supervisor does not support full exit; explicitly relaunch it first")
    agent = _verified_agent(row)
    if agent is None or state.family_for(row["name"]) not in ("claude", "codex", "antigravity"):
        raise ValueError("exclusive client identity is missing or unsupported")
    refusal = state.boot_recipe_refusal(row)
    if refusal:
        raise ValueError(refusal)
    if reboot:
        _require_full_exit_boot(row)
    tmux = dict(supervisor["tmux"], server=supervisor["full_exit_tmux"], supervisor=supervisor["pid"])
    fmt = "#{session_name}|#{pane_id}"
    placement = _tmux(["display-message", "-p", "-t", tmux["session_id"], fmt], socket=tmux["server"]["socket"])
    session_name, _, pane = (placement or "").partition("|")
    if session_name != row["name"] or not re.fullmatch(r"%[0-9]+", pane):
        raise ValueError("tmux pane has no exact session binding")
    tmux["pane"] = pane
    _maintenance_tmux(tmux, dead=False)
    targets = {"agent": asdict(agent), "supervisor": {k: supervisor[k] for k in ("pid", "started_at")}, "tmux": tmux}
    targets["descendants"] = _owned_descendants(targets)
    return boot, targets


def _exit_options(generation: str, request: str, payload: dict) -> dict:
    reboot = payload.get("reboot_auto_launch")
    source, reboot_source = payload.get("source"), payload.get("reboot_source")
    if (
        type(reboot) is not bool
        or source not in ("maintenance", "handoff")
        or not isinstance(reboot_source, str)
        or not reboot_source
    ):
        raise ValueError("request must resolve its source, reboot choice and reboot source")
    return {
        "request_id": request,
        "generation": generation,
        "reboot_auto_launch": reboot,
        "source": source,
        "reboot_source": reboot_source,
    }


def _arm_full_exit(row: dict, request: str, payload: dict) -> dict:
    generation = row["generation"]
    options = _exit_options(generation, request, payload)
    previous = state.full_exit(row)
    if previous:
        if any(previous.get(k) != v for k, v in options.items()) or previous["checkpoint"]["path"] != payload.get(
            "checkpoint"
        ):
            raise ValueError("request conflicts with the committed full exit")
        return previous
    boot, targets = _full_exit_targets(row, options["reboot_auto_launch"])
    checkpoint = _checkpoint(payload.get("checkpoint"), request, row, targets["agent"])
    return dict(
        options,
        version=state.FULL_EXIT_PROTOCOL,
        cause=state.WIND_DOWN_CAUSE,
        phase="armed",
        at=registry._now(),
        boot_id=boot,
        checkpoint=checkpoint,
        targets=targets,
        name=row["name"],
        owning_host=row["owning_host"],
        client=state.family_for(row["name"]),
    )


def _require_exit_boot(intent: dict) -> None:
    if intent["phase"] != "exited" and registry.current_boot_id() != intent["boot_id"]:
        raise ValueError("owning boot changed before completion could be proved")


def full_exit_operation(name: str, generation: str, request: str, operation: str, payload: dict) -> dict:
    """Drive the owning-host maintenance transaction through its durable registry row."""
    from . import session_reconcile, session_restart

    if operation in ("status", "admission", "preflight"):
        row = _full_exit_row(registry.load_registry(), name, generation)
        intent = state.full_exit(row)
        if operation == "admission":
            return {"allowed": not intent, "reason": "full exit owns this generation" if intent else None}
        if operation == "preflight":
            options = _exit_options(generation, request, payload)
            boot, targets = _full_exit_targets(row, options["reboot_auto_launch"])
            return dict(options, phase="ready", boot_id=boot, targets=targets)
        if not intent or intent["request_id"] != request:
            raise ValueError("no matching full exit request")
        _require_exit_boot(intent)
        return intent

    reply: dict = {}

    def change(doc):
        row = _full_exit_row(doc, name, generation)
        intent = state.full_exit(row)
        if operation == "arm":
            armed = _arm_full_exit(row, request, payload)
            _require_exit_boot(armed)
            reply.update(deepcopy(armed))
            if intent:
                return False
            row["wind_down"] = armed
            return True
        if not intent or intent["request_id"] != request:
            raise ValueError("no matching full exit request")
        _require_exit_boot(intent)
        if operation == "cancel":
            if intent["phase"] != "armed":
                raise ValueError("quit may have been submitted; recover this request")
            _maintenance_tmux(intent["targets"]["tmux"], dead=False)
            _owned_descendants(intent["targets"])
            row.pop("wind_down")
            reply.update(deepcopy(intent), phase="cancelled")
            return True
        if operation == "claim-quit":
            reply["quit_authorized"] = intent["phase"] == "armed"
            if reply["quit_authorized"]:
                targets = intent["targets"]
                if _checkpoint(intent["checkpoint"]["path"], request, row, targets["agent"]) != intent["checkpoint"]:
                    raise ValueError("checkpoint receipt changed before quit")
                if intent["reboot_auto_launch"]:
                    _require_full_exit_boot(row)
                _maintenance_tmux(intent["targets"]["tmux"], dead=False)
                for identity in _owned_descendants(targets):
                    if identity not in targets["descendants"]:
                        targets["descendants"].append(identity)
                intent["phase"] = "quit_claimed"
                intent["quit_claimed_at"] = registry._now()
            reply.update(deepcopy(intent))
            return reply["quit_authorized"]
        if operation == "ack-quit":
            if intent["phase"] == "armed":
                raise ValueError("quit was not claimed")
            reply.update(deepcopy(intent))
            if intent.get("quit_acknowledged_at") or intent["phase"] == "exited":
                return False
            intent["quit_acknowledged_at"] = registry._now()
            reply.update(deepcopy(intent))
            return True
        if intent["phase"] == "exited":
            reply.update(deepcopy(intent))
            return False
        if intent["phase"] != "quit_claimed" or not intent.get("supervisor_acknowledged_at"):
            raise ValueError("waiting for the supervisor to acknowledge final stop")
        targets = intent["targets"]
        if any(
            _process(ProcessIdentity(**target)) is not None
            for target in [targets["agent"], targets["supervisor"], *targets["descendants"]]
        ):
            raise ValueError("recorded client, supervisor or owned descendant is still running")
        if _session_processes_remain(targets["supervisor"]["pid"]):
            raise ValueError("a process still belongs to the target terminal session")
        if session_reconcile._process_alive(row) is not False:
            raise ValueError("absence of a replacement client or wrapper could not be proved")
        _maintenance_tmux(targets["tmux"], dead=True)
        if registry._local_session_alive(name, missing_binary_is_absent=False) is not False:
            raise ValueError("absence of the named tmux session could not be proved")
        now = registry._now()
        intent.update(phase="exited", completed_at=now, receipt_id=request)
        evidence = {
            "source": "full_exit",
            "receipt_id": request,
            "generation": generation,
            "client_absent": True,
            "descendants_absent": True,
            "supervisor_absent": True,
            "tmux_absent": True,
        }
        registry.record_exit(row["id"], cause=state.WIND_DOWN_CAUSE, evidence=evidence, at=now, _document=doc)
        row.update(
            run_state="exited",
            exited_unroutable=True,
            changed_at=now,
            ended_at=now,
            supervisor_exit=dict(row["exit"]),
            transition_seq=max(time.monotonic_ns(), row.get("transition_seq", 0) + 1),
        )
        reply.update(deepcopy(intent), evidence=evidence)
        intent["evidence"] = evidence
        return True

    if operation in ("arm", "claim-quit"):
        with session_restart.session_lock(name) as check_lock:
            check_lock()
            if session_restart.state_paths(name)[2].exists():
                raise ValueError("a restart request still owns this session")
            registry._mutate(change, timeout=2)
    else:
        registry._mutate(change, timeout=2)
    return reply


def supervisor_full_exit(name: str, generation: str, supervisor_pid: int, *, authorization: str = "") -> bool:
    """Tell the owning wrapper to finish without spawning a replacement."""
    matched = False

    def change(doc):
        nonlocal matched
        row = state._find(doc, name)
        if row.get("generation") != generation:
            raise ValueError("stale supervisor generation")
        intent = state.full_exit(row)
        if not intent:
            matched = bool(host_fence.refusal(doc, authorization))
            return False
        _require_exit_boot(intent)
        matched = True
        targets = intent["targets"]
        if (
            targets["supervisor"]["pid"] != supervisor_pid
            or supervisor_pid not in {parent.pid for parent in psutil.Process().parents()}
            or _process(ProcessIdentity(**targets["supervisor"])) is None
            or _process(ProcessIdentity(**targets["agent"])) is not None
        ):
            raise ValueError("supervisor cannot prove the recorded client has stopped")
        if intent.get("supervisor_acknowledged_at"):
            return False
        supervisor = psutil.Process(supervisor_pid)
        descendants = targets["descendants"]
        for identity in _descendants(supervisor):
            if identity not in descendants:
                descendants.append(identity)
        intent["supervisor_acknowledged_at"] = registry._now()
        return True

    registry._mutate(change, timeout=2)
    return matched


def exit_session(
    name: str,
    *,
    host: str,
    generation: str,
    agent: ProcessIdentity | None = None,
    supervisor: ProcessIdentity | None = None,
    tmux: TmuxIdentity | None = None,
    timeout: float = 5,
    prevent_relaunch: bool = False,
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
        saved = state.request_manual_exit(
            name, host=host, generation=generation, targets=targets, prevent_relaunch=prevent_relaunch
        )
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
