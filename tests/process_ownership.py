"""Shared process-ownership helpers: a test owns every process it starts.

A test that spawns a real process must be structurally unable to orphan it, and
``finally:`` is not enough on its own — it does not run when the run is killed,
when a suite-level timeout fires, or when an xdist worker dies.  So ownership
here is two independent mechanisms, and each one holds when the other does not:

* **A process group of its own.**  :func:`spawn_owned` detaches the child so the
  whole tree it goes on to create can be signalled as one unit.  Killing only the
  direct child orphans its grandchildren, which is how a single unowned spawn
  turns into processes that outlive the run.
* **A bounded lifetime.**  A child spawned through :func:`spawn_owned_python`
  with :data:`OWNED_PROCESS_LIFETIME` exits on its own, so even a teardown that
  never runs at all cannot leave it behind for longer than that.

Never a pattern-matched ``pkill``: it would also match processes this suite does
not own, including the developer's.

Platform behaviour, because the two are genuinely different and a POSIX-only
implementation of this takes the Windows jobs red:

* **POSIX** — ``start_new_session=True`` makes the child a session and process
  group leader; :func:`reap` signals that group with ``SIGTERM`` then ``SIGKILL``.
* **Windows** — ``start_new_session`` is ignored there, so the group comes from
  ``CREATE_NEW_PROCESS_GROUP`` instead, and there is no ``killpg``: ``os.killpg``,
  ``os.getpgid``, ``os.getpgrp`` and ``signal.SIGKILL`` are all POSIX-only and
  referencing any of them unguarded raises ``AttributeError``.  :func:`reap`
  walks the child's descendants with ``psutil`` and kills each, which is the
  closest equivalent teardown available through the handle alone.

Not usable for every spawn.  A test whose subject IS the process group — one that
asserts a child shares the runner's group, or whose payload calls ``os.setsid()``
itself — must keep its own spawn, and says so at the call site.
"""

from __future__ import annotations

import contextlib
import errno
import os
import select
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from typing import IO, Any

import psutil
from process_wait import scaled

# Teardown must survive test-level subprocess mocks.
_REAL_POPEN = subprocess.Popen
_TMUX_BINARY = shutil.which("tmux")

#: Seconds a disposable spawned child sleeps for before exiting by itself.
#: Long enough to outlive any assertion that needs it alive, short enough that a
#: teardown which never runs cannot leave it around for a meaningful time.
OWNED_PROCESS_LIFETIME = 30

#: How long to wait for a signalled process to actually go, per escalation step.
_REAP_TIMEOUT = 5

# Only the payload inherits the pipe writer, so the independent timer exits
# early on EOF after ordinary cleanup. Stay above the shell's reserved fds.
_REPORT_GROUP_AND_EXEC = """\
import fcntl, os, sys
pipe_fd = int(sys.argv[1])
fd = fcntl.fcntl(pipe_fd, fcntl.F_DUPFD, 10)
os.close(pipe_fd)
os.set_inheritable(fd, True)
os.write(fd, f"{os.getpgrp()}\\n".encode())
os.execvp(sys.argv[2], sys.argv[2:])
"""
_LIMIT_GROUP_LIFETIME = """\
import contextlib, os, select, signal, sys
group = sys.stdin.buffer.readline()
if group and not select.select([sys.stdin], [], [], float(sys.argv[1]))[0]:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(int(group), signal.SIGKILL)
"""


def group_spawn_kwargs() -> dict[str, Any]:
    """The ``Popen`` keyword arguments that put the child in a group of its own."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def spawn_owned(command: list[str], **kwargs: Any) -> subprocess.Popen:
    """``Popen`` *command* in its own process group, so :func:`reap` can end it.

    Callers may pass any other ``Popen`` keyword argument.  They may not override
    the group arguments: that is the whole point of the helper, and a silent
    override would leave the child in the runner's group where a group signal
    reaches the test runner itself.
    """
    collisions = sorted(set(kwargs) & set(group_spawn_kwargs()))
    if collisions:
        raise TypeError(f"spawn_owned owns the process group; do not pass {', '.join(collisions)}")
    proc = subprocess.Popen(command, **group_spawn_kwargs(), **kwargs)
    if sys.platform != "win32":
        # The child leads a group of its own, whose id is its pid. Remember it: once the
        # leader exits and is reaped its pid no longer names a group, so a later reap
        # could not otherwise reach a grandchild that outlived it.
        proc.owned_pgid = proc.pid
    return proc


def spawn_owned_python(*code: str, **kwargs: Any) -> subprocess.Popen:
    """:func:`spawn_owned` for ``python -c``, with output discarded by default."""
    kwargs.setdefault("stdout", subprocess.DEVNULL)
    kwargs.setdefault("stderr", subprocess.DEVNULL)
    return spawn_owned([sys.executable, "-c", *code], **kwargs)


def spawn_owned_sleeper(seconds: int = OWNED_PROCESS_LIFETIME, *extra_argv: str) -> subprocess.Popen:
    """A disposable owned child that sleeps *seconds* and then exits by itself.

    *extra_argv* lands in the child's ``sys.argv``, for tests that classify a
    process by its command line rather than by what it does.

    Returns only once the child's command line is the one it was launched with.
    On Linux ``Popen`` returns when ``execve`` passes its point of no return,
    before the kernel has set the new image's argument range, so
    ``/proc/<pid>/cmdline`` can still read empty, or still read the forking
    parent's command line (under pytest-xdist, the worker's bootstrap), which is
    not empty and not this child's.
    """
    proc = spawn_owned_python(f"import time; time.sleep({seconds})", *extra_argv)
    launched = [str(arg) for arg in proc.args][1:]
    deadline = monotonic() + _REAP_TIMEOUT
    while monotonic() < deadline:
        try:
            if psutil.Process(proc.pid).cmdline()[1:] == launched:
                break
        except psutil.Error:
            break
        sleep(0.01)
    return proc


def _reap_windows(proc: subprocess.Popen) -> None:
    """Kill the child and every descendant, then ``wait()`` so it is not a zombie.

    ``psutil`` rather than ``taskkill``: the descendant sweep must not depend on
    ``subprocess`` itself, which many of these tests patch with a ``MagicMock``.
    A patched-out teardown does not fail — it silently reaps nothing.
    """
    victims: list[psutil.Process] = []
    with contextlib.suppress(psutil.Error):
        parent = psutil.Process(proc.pid)
        victims = [*parent.children(recursive=True), parent]
    for victim in victims:
        with contextlib.suppress(psutil.Error):
            victim.kill()
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_REAP_TIMEOUT)


def reap(proc: subprocess.Popen) -> None:
    """Reap the process GROUP: ``SIGTERM``, a bounded wait, then ``SIGKILL``.

    The group rather than the child, because killing only the direct child
    orphans any grandchildren it started.  Always ends in a ``wait()`` so the
    child is not left a zombie — a zombie keeps its ``/proc/<pid>`` entry and
    would therefore still read as *live*.

    Ends only when the group has no members left, not when its leader has exited,
    because a grandchild that ignores ``SIGTERM`` can outlive the leader.

    Safe to call more than once, and on a process that has already exited.
    """
    if sys.platform == "win32":
        _reap_windows(proc)
        return

    # The group recorded at spawn, because the leader's pid stops naming a group once
    # it has exited and been reaped, while a grandchild can outlive it in that group.
    group = getattr(proc, "owned_pgid", None)
    if not isinstance(group, int):
        try:
            group = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError):
            group = None
    # Refuse to signal our own group even if the spawn somehow did not detach:
    # that would take down the test runner rather than the child.
    if group == os.getpgrp():
        group = None

    def alive() -> bool:
        # Poll first: an exited but unreaped leader is a zombie, which still counts as a
        # member of its group.
        leader_running = proc.poll() is None
        if group is None:
            return leader_running
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return leader_running
        return True

    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not alive():
            break
        try:
            if group is not None:
                os.killpg(group, sig)
            else:
                proc.send_signal(sig)
        except (ProcessLookupError, PermissionError):
            break
        deadline = monotonic() + _REAP_TIMEOUT
        while alive() and monotonic() < deadline:
            sleep(0.02)
    # Bounded: a child that survives SIGKILL (stuck in an uninterruptible write)
    # must fail the test with a traceback, not hold the job to its time cap.
    proc.wait(timeout=_REAP_TIMEOUT)


def reap_tree(proc: subprocess.Popen) -> None:
    """Kill *proc*, every descendant it has now, and each descendant's process group.

    For a child whose own descendants leave its group: a job-control shell, or a
    supervisor whose child calls ``setpgrp()``. :func:`reap` signals only the
    root's group, so it misses those, and killing only the root reparents them
    to init, where nothing in this suite can find them again. That is how a
    timed-out supervisor test left its parked child running for days. So the tree
    is read BEFORE anything dies, while the descendants are still reachable
    through their parent, and each one's group is signalled as well, which also
    catches a member that has already been reparented.

    Never this process's own group, which would take down the test runner.
    Safe on a process that has already exited, and always ends in a bounded
    ``wait()``.
    """
    if proc.poll() is not None:
        return
    try:
        victims: list[psutil.Process] = []
        with contextlib.suppress(psutil.Error):
            root = psutil.Process(proc.pid)
            root.suspend()  # a stopped root cannot start a child the snapshot misses
            victims = [*root.children(recursive=True), root]
        groups: set[int] = set()
        if sys.platform != "win32":
            for victim in victims:
                with contextlib.suppress(OSError):
                    groups.add(os.getpgid(victim.pid))
            groups.discard(os.getpgrp())
        for victim in victims:
            with contextlib.suppress(psutil.Error):
                victim.kill()
        for group in groups:
            with contextlib.suppress(OSError):
                os.killpg(group, signal.SIGKILL)
    finally:
        # An interrupted descendant walk must never leave the root stopped.
        with contextlib.suppress(OSError):
            proc.kill()
        proc.wait(timeout=scaled(_REAP_TIMEOUT))


@contextlib.contextmanager
def bounded_supervisor(
    script: Path, diagnostics: IO[str], *, default_lifetime: float, env: dict[str, str] | None = None
) -> Iterator[subprocess.Popen]:
    """Launch a terminal-free POSIX wrapper with an independent group deadline.

    The payload must stay in its own process group. Also watch its session so
    killing the test worker ends the wrapper right away, even before the deadline.
    """
    lifetime = float(os.environ.get("RESTART_FIXTURE_LIFETIME_SECONDS", default_lifetime))
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        timer = _REAL_POPEN(
            [sys.executable, "-I", "-S", "-c", _LIMIT_GROUP_LIFETIME, str(lifetime)],
            stdin=reader,
            stdout=diagnostics,
            stderr=diagnostics,
            start_new_session=True,
        )
        try:
            process = _REAL_POPEN(
                [sys.executable, "-I", "-S", "-c", _REPORT_GROUP_AND_EXEC, str(write_fd), "bash", str(script)],
                stdin=subprocess.DEVNULL,
                stdout=diagnostics,
                stderr=diagnostics,
                start_new_session=True,
                pass_fds=(write_fd,),
                env=env,
            )
            try:
                writer.close()
                with watch_session(process):
                    yield process
            finally:
                reap_tree(process)
        finally:
            writer.close()
            assert timer.wait(timeout=scaled(5)) == 0, "supervisor lifetime timer failed"


def reap_pid_tree(pid: int, *, timeout: float = _REAP_TIMEOUT) -> bool:
    """Stop *pid* and its descendants, escalating from terminate to kill.

    Returns ``True`` if a live process existed and was stopped, ``False`` if *pid*
    was already gone or refused (for example, the current process).
    """
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        root = psutil.Process(pid)
        if not root.is_running() or root.status() == psutil.STATUS_ZOMBIE:
            return False
    except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
        return False

    victims: list[psutil.Process] = []
    with contextlib.suppress(psutil.Error, ProcessLookupError):
        victims = [*root.children(recursive=True), root]
    if not victims:
        victims = [root]

    groups: set[int] = set()
    if sys.platform != "win32":
        own_group = os.getpgrp()
        for victim in victims:
            with contextlib.suppress(OSError):
                groups.add(os.getpgid(victim.pid))
        groups.discard(own_group)

    def _still_alive() -> list[psutil.Process]:
        alive: list[psutil.Process] = []
        for victim in victims:
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError, OSError):
                if victim.is_running() and victim.status() != psutil.STATUS_ZOMBIE:
                    alive.append(victim)
        return alive

    for escalate in (False, True):
        alive = _still_alive()
        if not alive:
            break
        for victim in alive:
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
                if escalate:
                    victim.kill()
                else:
                    victim.terminate()
        if sys.platform != "win32":
            sig = signal.SIGKILL if escalate else signal.SIGTERM
            for group in groups:
                with contextlib.suppress(OSError):
                    os.killpg(group, sig)
        deadline = monotonic() + scaled(timeout)
        while _still_alive() and monotonic() < deadline:
            sleep(0.02)
    return True


@dataclass(frozen=True)
class ReapOutcome:
    """Result of signalling verified processes: live survivors and access-denied targets."""

    survivors: list[psutil.Process]
    unconfirmed: list[psutil.Process]


def reap_verified_processes(
    processes: Sequence[psutil.Process],
    *,
    expected_create_times: dict[int, float] | None = None,
    predicate: Callable[[psutil.Process], bool] | None = None,
    timeout: float = _REAP_TIMEOUT,
) -> ReapOutcome:
    """Stop identity-pinned ``psutil.Process`` handles and owned descendants individually.

    Unlike :func:`reap_pid_tree`, callers supply already-captured ``psutil.Process``
    instances whose ``create_time`` was bound at discovery, optional *predicate* gates
    every descendant before recording it, and no ``os.killpg`` is issued so unrelated
    processes sharing a process group are never signalled.

    A bounded follow-up snapshot pass between ``terminate()`` and ``kill()`` discovers
    owned descendants forked after initial enumeration that remain reachable through a
    live pinned ancestor at capture time, skipping any process whose ``create_time``
    predates its parent's (guarding against recycled parent PIDs). *timeout* is the
    per-step polling budget for signalled targets to exit (excluding snapshot reads).
    """
    own_pid = os.getpid()
    seen: dict[tuple[int, float], psutil.Process] = {}
    unconfirmed: dict[int, psutil.Process] = {}

    def _matches_identity(proc: psutil.Process) -> bool:
        if expected_create_times is None or proc.pid not in expected_create_times:
            return True
        current = float(psutil.Process(proc.pid).create_time())
        return current == expected_create_times[proc.pid]

    def _record(proc: psutil.Process, *, check_predicate: bool) -> bool | None:
        try:
            if proc.pid <= 0 or proc.pid == own_pid:
                return False
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return False
            if not _matches_identity(proc):
                return False
            if check_predicate and predicate is not None and not predicate(proc):
                return False
            key = (proc.pid, float(proc.create_time()))
            if key in seen:
                return None
            seen[key] = proc
            return True
        except psutil.AccessDenied:
            unconfirmed.setdefault(proc.pid, proc)
            return False
        except (psutil.NoSuchProcess, ProcessLookupError, OSError):
            return False

    def _collect_descendants(roots: Sequence[psutil.Process]) -> list[psutil.Process]:
        children_by_ppid: dict[int, list[psutil.Process]] = {}
        for snapshot_proc in psutil.process_iter(["pid", "ppid"]):
            try:
                parent_pid = snapshot_proc.info.get("ppid")
                if isinstance(parent_pid, int) and parent_pid > 0:
                    children_by_ppid.setdefault(parent_pid, []).append(snapshot_proc)
            except (psutil.Error, KeyError, OSError):
                continue

        newly_added: list[psutil.Process] = []
        expanded: set[int] = set()
        for root_proc in roots:
            try:
                if not root_proc.is_running() or not _matches_identity(root_proc):
                    continue
                root_ct = float(root_proc.create_time())
            except psutil.AccessDenied:
                unconfirmed.setdefault(root_proc.pid, root_proc)
                continue
            except (psutil.NoSuchProcess, ProcessLookupError, OSError):
                continue
            if root_proc.pid in expanded:
                continue
            expanded.add(root_proc.pid)
            stack: list[tuple[psutil.Process, float]] = [(root_proc, root_ct)]
            while stack:
                current, current_ct = stack.pop()
                for child in children_by_ppid.get(current.pid, ()):
                    if child.pid in expanded:
                        continue
                    try:
                        child_ct = float(child.create_time())
                    except psutil.AccessDenied:
                        unconfirmed.setdefault(child.pid, child)
                        continue
                    except (psutil.NoSuchProcess, ProcessLookupError, OSError, TypeError, ValueError):
                        continue
                    if child_ct < current_ct:
                        continue
                    added = _record(child, check_predicate=True)
                    if added is True:
                        newly_added.append(child)
                        expanded.add(child.pid)
                        stack.append((child, child_ct))
                    elif added is None:
                        expanded.add(child.pid)
                        stack.append((child, child_ct))
        return newly_added

    _collect_descendants(processes)
    for root in processes:
        _record(root, check_predicate=False)

    if not seen:
        return ReapOutcome(survivors=[], unconfirmed=list(unconfirmed.values()))

    def _still_alive(candidates: Sequence[psutil.Process] | None = None) -> list[psutil.Process]:
        alive: list[psutil.Process] = []
        pool = seen.values() if candidates is None else candidates
        for victim in pool:
            try:
                if victim.is_running() and _matches_identity(victim) and victim.status() != psutil.STATUS_ZOMBIE:
                    alive.append(victim)
            except psutil.AccessDenied:
                unconfirmed.setdefault(victim.pid, victim)
            except (psutil.NoSuchProcess, ProcessLookupError, OSError):
                continue
        return alive

    def _signal_and_wait(targets: Sequence[psutil.Process], *, escalate: bool) -> None:
        for victim in targets:
            try:
                if escalate:
                    victim.kill()
                else:
                    victim.terminate()
            except psutil.AccessDenied:
                unconfirmed.setdefault(victim.pid, victim)
            except (psutil.NoSuchProcess, ProcessLookupError, OSError):
                continue
        deadline = monotonic() + scaled(timeout)
        while _still_alive(targets) and monotonic() < deadline:
            sleep(0.02)

    alive = _still_alive()
    if alive:
        _signal_and_wait(alive, escalate=False)

    late_descendants = _collect_descendants(list(seen.values()))
    if late_descendants:
        _signal_and_wait(late_descendants, escalate=False)
        _collect_descendants(list(seen.values()))

    alive = _still_alive()
    if alive:
        _signal_and_wait(alive, escalate=True)

    return ReapOutcome(survivors=_still_alive(), unconfirmed=list(unconfirmed.values()))


def stop_circusd_by_pidfile(pidfile: Path, *, timeout: float = _REAP_TIMEOUT) -> bool:
    """Stop a test-owned circusd daemon and its watcher children via *pidfile*."""
    try:
        raw = pidfile.read_text(encoding="utf-8").strip()
        pid = int(raw)
    except (OSError, ValueError):
        return False
    stopped = reap_pid_tree(pid, timeout=timeout)
    with contextlib.suppress(OSError):
        pidfile.unlink(missing_ok=True)
    return stopped


@contextlib.contextmanager
def managed_circusd(pidfile: Path, *, timeout: float = _REAP_TIMEOUT) -> Iterator[Path]:
    """Ensure any circusd recorded in *pidfile* is stopped with its watchers at teardown."""
    try:
        yield pidfile
    finally:
        stop_circusd_by_pidfile(pidfile, timeout=timeout)


@contextlib.contextmanager
def owned_process(command: list[str], **kwargs: Any) -> Iterator[subprocess.Popen]:
    """Spawn *command* owned, hand it to the caller, and reap its group after.

    The reap runs whether the body passed, failed or raised, so a cleanup can
    never depend on the assertions above it having succeeded.
    """
    proc = spawn_owned(command, **kwargs)
    try:
        yield proc
    finally:
        reap(proc)


@contextlib.contextmanager
def owned_sleeper(seconds: int = OWNED_PROCESS_LIFETIME, *extra_argv: str) -> Iterator[subprocess.Popen]:
    """:func:`owned_process` for the common case: a disposable sleeping child."""
    proc = spawn_owned_sleeper(seconds, *extra_argv)
    try:
        yield proc
    finally:
        reap(proc)


@contextlib.contextmanager
def watch_tmux_directory(directory: Path) -> Iterator[None]:
    """Own servers in a freshly created private socket directory, even after SIGKILL.

    The detached watcher sees EOF when this worker exits or closes its pipe. It
    remembers descendants while the server runs, including setsid heartbeat
    tickers which a process-group reap cannot reach, and at the end also kills every
    process still in a session it saw, which catches a child orphaned between two
    snapshots. Never use a shared directory.
    """
    assert directory.is_dir() and not directory.is_symlink() and not list(directory.iterdir()), (
        "watch only a new, empty private directory"
    )
    if os.name != "posix":
        # Native Windows cannot host these POSIX tmux trees.
        try:
            yield
        finally:
            shutil.rmtree(directory)
        return
    watcher = _REAL_POPEN(
        [sys.executable, str(Path(__file__).resolve()), str(directory), _TMUX_BINARY or "tmux"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        cwd=directory,
    )
    assert watcher.stdin is not None and watcher.stdout is not None
    try:
        assert watcher.stdout.readline() == b"ready\n", "tmux cleanup watcher did not start"
        yield
    finally:
        watcher.stdin.close()
        watcher.stdout.close()
        assert watcher.wait(timeout=30) == 0, "tmux cleanup watcher failed"
        assert not directory.exists(), "tmux cleanup left its socket directory behind"


def _watch_tmux_directory(directory: Path, tmux: str) -> None:
    """The watcher owns only servers reached through sockets in its private dir."""
    servers: dict[Path, psutil.Process] = {}
    owned: set[psutil.Process] = set()

    def snapshot() -> None:
        for socket in directory.rglob("*"):
            server = servers.get(socket)
            if server is not None:
                with contextlib.suppress(psutil.NoSuchProcess):
                    if server.is_running() and server.status() != psutil.STATUS_ZOMBIE:
                        continue
                del servers[socket]
            if socket.is_socket() and not socket.is_symlink() and socket not in servers:
                probe = subprocess.run(
                    [tmux, "-S", str(socket), "display-message", "-p", "#{pid}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if probe.returncode == 0 and probe.stdout.strip().isdigit():
                    with contextlib.suppress(psutil.NoSuchProcess):
                        server = psutil.Process(int(probe.stdout))
                        assert server.name().startswith("tmux"), "socket did not identify a tmux server"
                        servers[socket] = server
        for server in servers.values():
            with contextlib.suppress(psutil.NoSuchProcess):
                owned.update([server, *server.children(recursive=True)])

    print("ready", flush=True)
    while not select.select([sys.stdin], [], [], 0.05)[0]:
        snapshot()
    snapshot()
    sessions: set[int] = set()
    for process in owned:
        with contextlib.suppress(OSError):
            sessions.add(os.getsid(process.pid))
    _end_owned(owned, sessions, psutil.Process().create_time(), "tmux descendants survived cleanup")
    # This exact directory was created empty by the caller and checked before use.
    if directory.exists():
        assert directory.is_dir() and not directory.is_symlink()
        remove_private_directory(directory)


def remove_private_directory(directory: Path, attempts: int = 5) -> None:
    """Remove ``directory``, again when a process still exiting adds an entry during the removal.

    ``shutil.rmtree`` lists the directory, removes what it listed, then the directory itself, so
    an entry added in between makes the last step fail with ``ENOTEMPTY``. Any other error, and
    the last attempt's, is raised.
    """
    for attempt in range(attempts):
        try:
            shutil.rmtree(directory)
            return
        except OSError as error:
            if error.errno != errno.ENOTEMPTY or attempt == attempts - 1:
                raise
        sleep(0.05)


def _session_members(sessions: set[int], born_after: float) -> set[psutil.Process]:
    """Every live process in one of ``sessions`` that started no earlier than ``born_after``.

    A process keeps its session id through every fork, exec and ``setpgid``, and through
    being orphaned, so this finds what a descendant walk cannot: a child that moved to a
    group of its own and whose parent then died, as the session wrapper's parked exec
    helper does. A session id cannot be handed out again while any process still holds
    it, and ``born_after`` rejects a process from before the watched session existed.
    """
    sessions = sessions - {os.getsid(0)}
    found: set[psutil.Process] = set()
    if not sessions:
        return found
    for process in psutil.process_iter():
        with contextlib.suppress(OSError, psutil.Error):
            if os.getsid(process.pid) in sessions and process.create_time() >= born_after:
                found.add(process)
    return found


def _end_owned(owned: set[psutil.Process], sessions: set[int], born_after: float, failure: str) -> None:
    """Stop, then kill, every owned process, its descendants and every member of ``sessions``."""
    # Stop parents before taking a final descendant snapshot so none can spawn
    # another child during cleanup. psutil pins identity with PID + creation time.
    # A process this user may not inspect or signal (macOS /bin/ps is setuid root, and the
    # session's suspend watchdog polls it) raises AccessDenied. It must not abort the walk:
    # that left the already-stopped tree alive and the directory behind.
    # On macOS psutil can also raise a bare ProcessLookupError (from sysctl) for a process
    # that exited between listing and inspection; that is the same "already gone" case.
    pending = list(owned)
    while pending:
        while pending:
            process = pending.pop()
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
                process.ppid()
                process.cwd()
                process.suspend()
                for child in process.children(recursive=True):
                    if child not in owned:
                        owned.add(child)
                        pending.append(child)
        # A member that was running when the walk started may have forked since, so sweep
        # until a pass finds no member that is not already stopped.
        pending = list(_session_members(sessions, born_after) - owned)
        owned.update(pending)
    for process in owned:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
            process.kill()
    deadline = monotonic() + scaled(_REAP_TIMEOUT)
    while True:
        alive = []
        for process in owned:
            with contextlib.suppress(psutil.NoSuchProcess, ProcessLookupError):
                if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                    alive.append(process)
        if not alive:
            break
        assert monotonic() < deadline, failure
        sleep(0.01)


@contextlib.contextmanager
def watch_session(leader: subprocess.Popen) -> Iterator[None]:
    """End every process in ``leader``'s session on exit, and also if this process dies.

    For a child started with ``start_new_session=True`` that goes on to build a process
    tree of its own, such as a session wrapper that respawns its children. A ``finally:``
    reap does not run when the run is killed or an xdist worker dies, and the tree then
    outlives the run. The detached watcher sees EOF on its stdin in every one of those
    cases, because this process holds the only write end, and kills the session's
    members by pinned identity: never a pattern and never a bare process group.
    """
    if os.name != "posix":
        yield
        return
    watcher = _REAL_POPEN(
        [sys.executable, str(Path(__file__).resolve()), "--session", str(leader.pid)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert watcher.stdin is not None and watcher.stdout is not None
    try:
        assert watcher.stdout.readline() == b"ready\n", "session cleanup watcher did not start"
        yield
    finally:
        watcher.stdin.close()
        watcher.stdout.close()
        assert watcher.wait(timeout=scaled(30)) == 0, "session cleanup watcher failed"


def _watch_session(leader_pid: int) -> None:
    """Own the session ``leader_pid`` leads until stdin closes, then end all of it."""
    leader = psutil.Process(leader_pid)
    assert os.getsid(leader_pid) == leader_pid, "watch only a session leader"
    # Read while the leader is alive: on macOS psutil does not cache it, and asking after
    # the leader exits raises NoSuchProcess, which failed the watcher in CI.
    born_after = leader.create_time()
    owned = {leader}
    print("ready", flush=True)
    # The session sweep at the end finds every member that kept the session; tracking the
    # tree as it runs also catches a descendant that calls setsid() itself.
    while not select.select([sys.stdin], [], [], 0.5)[0]:
        with contextlib.suppress(psutil.Error):
            owned.update(leader.children(recursive=True))
    _end_owned(owned, {leader_pid}, born_after, "session members survived cleanup")


if __name__ == "__main__":
    if sys.argv[1] == "--session":
        _watch_session(int(sys.argv[2]))
    else:
        _watch_tmux_directory(Path(sys.argv[1]), sys.argv[2])


# Exited children whose Popen objects must outlive the test that asked for their pid.
_EXITED_CHILDREN: list[subprocess.Popen] = []


def exited_pid() -> int:
    """The pid of a process that has already exited, kept from being reused.

    Windows hands a freed pid to a new process within moments, and on a busy runner one
    did: a test wrote a "dead" pid into a lock file, an unrelated process took that pid,
    and the code under test rightly saw a live holder. A pid stays reserved while any
    handle to its process is open, so the exited child's Popen, which holds one, is kept
    for the rest of the run. psutil.pid_exists() still reads it as gone, because it asks
    for the exit code rather than for the pid's presence. POSIX keeps no such handle, but
    its pids cycle through a far larger range before one comes back.
    """
    child = _REAL_POPEN([sys.executable, "-c", ""])
    child.wait()
    _EXITED_CHILDREN.append(child)
    return child.pid
