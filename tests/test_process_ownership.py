"""The shared process-ownership helpers must really own what they spawn.

These assert against the operating system, not against the helper's own
bookkeeping: a reap that returns cleanly while leaving the process running is
exactly the failure the helpers exist to prevent, and only ``psutil`` can tell
the two apart.  The tree test is the important one — killing a direct child
without its descendants is what turns one unowned spawn into lasting orphans.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

import psutil
import pytest
from process_ownership import (
    group_spawn_kwargs,
    owned_process,
    owned_sleeper,
    reap,
    reap_tree,
    spawn_owned,
    spawn_owned_sleeper,
)

# A child that starts a grandchild, reports the grandchild's pid, then waits. The
# grandchild is what proves a group reap: a plain `terminate()` on the child
# leaves it running and reparented.
_PARENT_OF_A_GRANDCHILD = (
    "import subprocess, sys, time\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
    "print(kid.pid, flush=True)\n"
    "time.sleep(30)\n"
)

# The same, except the grandchild starts a session (and so a group) of its own, as
# a supervised child that calls setpgrp() does.
_PARENT_OF_A_GROUP_LEAVER = (
    "import subprocess, sys, time\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)\n"
    "print(kid.pid, flush=True)\n"
    "time.sleep(30)\n"
)


def _gone(pid: int, timeout: float = 10.0) -> bool:
    """True once *pid* is neither running nor a zombie holding its own entry.

    Polled rather than read once, because "has exited" and "is observably gone" are
    not the same instant and the gap is platform-dependent. Reading it once made this
    file's tree test intermittently red on Windows CI and nowhere else -- failing on
    main at 843811f and on two unrelated pull requests, always as a bare
    ``assert False`` on a pid whose process the reap had in fact ended.

    Two Windows mechanisms can each produce that, and this bound is correct under
    either, which is why no attempt is made to distinguish them from a host that
    cannot run Windows. A pid stays valid there while any handle to it remains open,
    and ``Popen`` holds one until it is collected, so an exited process can still
    answer ``is_running()``. And Windows recycles pids aggressively, so a freed
    number can be occupied by something new between the reap and the read.

    For a process spawned through ``Popen`` prefer ``proc.poll() is not None``, which
    is authoritative: it reports the exit status of *that* child and cannot be
    confused by another process holding the same number. This helper is for a
    grandchild, where no handle is available and a pid is all there is.
    """
    deadline = monotonic() + timeout
    while True:
        try:
            process = psutil.Process(pid)
            if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if monotonic() >= deadline:
            return False
        sleep(0.05)


def test_given_an_owned_spawn_when_it_starts_then_it_is_really_running():
    with owned_sleeper() as proc:
        assert psutil.pid_exists(proc.pid), "the helper reported a process that never started"
        assert proc.poll() is None


def test_given_an_owned_spawn_when_reaped_then_the_process_is_gone():
    proc = spawn_owned_sleeper()
    reap(proc)

    assert proc.poll() is not None, "reap returned before the process had actually exited"
    assert _gone(proc.pid), "the reaped process is still observable as running"


def test_given_an_already_reaped_process_when_reaped_again_then_it_is_a_no_op():
    proc = spawn_owned_sleeper()
    reap(proc)
    reap(proc)

    assert _gone(proc.pid)


def test_given_a_child_with_a_grandchild_when_reaped_then_the_whole_tree_is_gone():
    """The point of owning a group: a reap must not leave descendants behind."""
    proc = spawn_owned([sys.executable, "-c", _PARENT_OF_A_GRANDCHILD], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline().strip())
    proc.stdout.close()
    assert psutil.pid_exists(grandchild), "the grandchild never started, so this proves nothing"

    reap(proc)

    # poll() for the child we own, _gone() only for the grandchild we do not: poll()
    # reports THIS child's exit status and cannot be answered by another process that
    # inherited its number, which on Windows is a real possibility rather than a
    # theoretical one.
    assert proc.poll() is not None, "reap returned before the child had actually exited"
    assert _gone(grandchild), f"the grandchild {grandchild} outlived the reap of its group"


# A leader that starts a grandchild which ignores SIGTERM, reports its pid, then exits at
# once. The grandchild bounds its own life so a failing reap cannot leave it behind for
# longer than that.
_LEADER_THAT_EXITS_BEFORE_A_STUBBORN_GRANDCHILD = (
    "import subprocess, sys\n"
    "kid = subprocess.Popen([sys.executable, '-c', "
    "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(20)'])\n"
    "print(kid.pid, flush=True)\n"
)


@pytest.mark.skipif(not hasattr(os, "getpgrp"), reason="process groups are POSIX-only")
def test_given_a_leader_that_exited_before_a_sigterm_ignoring_grandchild_when_reaped_then_the_grandchild_is_gone():
    """A reap must not end at the leader: the group outlives it.

    The leader exits first, so a loop that stops when the direct child is gone never
    signals the group, and a grandchild that ignores SIGTERM is never escalated to SIGKILL.
    """
    proc = spawn_owned(
        [sys.executable, "-c", _LEADER_THAT_EXITS_BEFORE_A_STUBBORN_GRANDCHILD], stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline().strip())
    proc.stdout.close()
    assert proc.wait(timeout=10) == 0, "the leader did not exit, so this proves nothing"
    assert psutil.pid_exists(grandchild), "the grandchild never started, so this proves nothing"

    reap(proc)

    assert _gone(grandchild), f"the grandchild {grandchild} outlived the reap of its group"


@pytest.mark.skipif(not hasattr(os, "getpgrp"), reason="process groups are POSIX-only")
def test_given_a_grandchild_in_a_group_of_its_own_when_the_tree_is_reaped_then_it_is_gone_too():
    """A descendant that left its parent's group must not outlive the reap.

    A generated session supervisor's child makes a process group of its own before it
    parks waiting for the terminal. A timed-out test killed only the supervisor, so
    that child was reparented to init and was found still running days later. A group
    reap of the supervisor cannot reach it either, which is why :func:`reap_tree`
    exists.
    """
    proc = spawn_owned([sys.executable, "-c", _PARENT_OF_A_GROUP_LEAVER], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline().strip())
    proc.stdout.close()
    assert os.getpgid(grandchild) != os.getpgid(proc.pid), "the grandchild never left the group"

    reap_tree(proc)

    assert proc.poll() is not None, "reap_tree returned before the child had actually exited"
    assert _gone(grandchild), f"the grandchild {grandchild} outlived the reap of its tree"


def test_given_an_owned_root_when_tree_inspection_is_interrupted_then_the_root_is_killed(monkeypatch):
    proc = spawn_owned_sleeper()

    def interrupt(_process, *, recursive):
        assert recursive
        raise KeyboardInterrupt

    monkeypatch.setattr(psutil.Process, "children", interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            reap_tree(proc)
        assert proc.poll() is not None, "the root survived interrupted tree cleanup"
    finally:
        proc.kill()
        proc.wait(timeout=10)


def _raise_inside_an_owned_process(captured: list[int]) -> None:
    with owned_sleeper() as proc:
        captured.append(proc.pid)
        raise RuntimeError("deliberate")


def test_given_a_failing_body_when_the_context_exits_then_the_process_is_still_reaped():
    """Cleanup must not depend on the assertions above it having passed."""
    captured: list[int] = []
    with pytest.raises(RuntimeError, match="deliberate"):
        _raise_inside_an_owned_process(captured)

    assert _gone(captured[0])


def test_given_extra_argv_when_spawning_a_sleeper_then_the_command_line_carries_it():
    """Tests that classify a process by its argv need to be able to set one."""
    with owned_sleeper(30, "myproject-marker") as proc:
        assert "myproject-marker" in psutil.Process(proc.pid).cmdline()


def test_given_a_group_keyword_when_passed_to_spawn_owned_then_it_is_refused():
    """Silently honouring an override would put the child in the runner's group."""
    key = next(iter(group_spawn_kwargs()))
    with pytest.raises(TypeError, match="owns the process group"):
        spawn_owned([sys.executable, "-c", ""], **{key: False})


@pytest.mark.skipif(not hasattr(os, "getpgrp"), reason="process groups are POSIX-only")
def test_given_an_owned_spawn_on_posix_when_inspected_then_it_leads_its_own_group():
    """Without this the group reap would signal the test runner itself."""
    with owned_sleeper() as proc:
        assert os.getpgid(proc.pid) == proc.pid, "the child is not a process group leader"
        assert os.getpgid(proc.pid) != os.getpgrp(), "the child shares the runner's group"


def test_given_the_platform_when_group_kwargs_are_built_then_they_match_what_it_supports():
    """``start_new_session`` is ignored on Windows, so the group must come from a flag."""
    kwargs = group_spawn_kwargs()
    if sys.platform == "win32":
        assert kwargs == {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        assert kwargs == {"start_new_session": True}


def test_given_an_owned_process_context_when_the_body_returns_then_the_process_is_reaped():
    with owned_process([sys.executable, "-c", f"import time; time.sleep({30})"]) as proc:
        pid = proc.pid
        assert proc.poll() is None

    assert _gone(pid)


class _GoneProcess:
    """A process that exited between listing and inspection, as macOS psutil reports it.

    On macOS psutil can raise a bare ``ProcessLookupError`` from ``sysctl(kinfo_proc)`` for a
    process that already exited, instead of ``psutil.NoSuchProcess``.
    """

    def __getattr__(self, name):
        def gone(*_args, **_kwargs):
            raise ProcessLookupError(3, "no such process (originated from sysctl(kinfo_proc), len == 0)")

        return gone


def test_given_owned_process_gone_with_bare_lookup_error_when_ending_owned_then_cleanup_completes(monkeypatch):
    from tests import process_ownership

    monkeypatch.setattr(process_ownership, "_session_members", lambda sessions, born_after: set())
    process_ownership._end_owned({_GoneProcess()}, set(), 0.0, "owned process survived cleanup")


def test_given_an_entry_appears_while_the_directory_is_removed_when_removing_then_it_is_removed_anyway(
    tmp_path, monkeypatch
):
    """A tmux server still exiting can add a socket between rmtree's listing and its final rmdir."""
    import shutil

    import process_ownership

    directory = tmp_path / "aitmx"
    directory.mkdir()
    (directory / "default").write_text("")
    real_rmdir = os.rmdir
    raced: list[str] = []

    def rmdir(path, *args, **kwargs):
        if not raced and Path(path).name == directory.name:
            raced.append(str(path))
            (directory / "late").write_text("")
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(shutil.os, "rmdir", rmdir)

    process_ownership.remove_private_directory(directory)

    assert raced
    assert not directory.exists()


def test_given_the_directory_cannot_be_emptied_when_removing_then_the_error_is_raised(tmp_path, monkeypatch):
    import errno
    import shutil

    import process_ownership

    directory = tmp_path / "aitmx"
    directory.mkdir()
    calls: list[Path] = []

    def rmtree(path, *args, **kwargs):
        calls.append(path)
        raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))

    monkeypatch.setattr(shutil, "rmtree", rmtree)

    with pytest.raises(OSError, match="Directory not empty"):
        process_ownership.remove_private_directory(directory, attempts=3)
    assert len(calls) == 3
