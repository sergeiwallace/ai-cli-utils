"""Session reclamation must work on macOS and Windows, not only on Linux.

The defect these tests pin was two coupled halves:

* **Linux-only inspection.** Everything the launcher asked about a recorded pid --
  its state, and whether it is still the process the record was written for -- was
  read straight out of ``/proc/<pid>/stat``. macOS and Windows have no procfs, so
  every reader answered None, the "is this really that process" gate could never be
  satisfied, and reclamation returned False before touching anything. No error was
  raised: the feature was a silent, permanent no-op on two of three platforms.
* **Signals that do not exist.** The escalation sent ``signal.SIGCONT`` and
  ``signal.SIGKILL``, neither of which Windows defines (measured: only ``SIGTERM``
  of the three exists there). Reaching that code would have raised
  ``AttributeError`` -- so fixing the first half alone converts a silent no-op into
  a hard crash, which is why one change has to answer both.

The tests below are arranged as inspection, identity, termination, resolution, then
the whole registry path end to end. The end-to-end section forces the no-procfs
implementation on *any* host (by pointing the procfs root at somewhere that does not
exist), so the platform whose reclamation was dead is exercised on every machine
that runs this suite rather than only on a Mac or a Windows box.

Every process these tests reason about is real, and every termination is real. The
one thing faked is ``psutil.Process.status`` reporting ``stopped``: Windows has no
job-control stop, and psutil only answers ``stopped`` there when it can see every
thread suspended -- a suspended sleeping process still read ``running`` when
measured on Windows 11. That single value is the system boundary; the process, the
registry record, the escalation and the prune are all genuine.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from process_ownership import reap, spawn_owned_python

from ai_cli import process_probe
from ai_cli.main import _cc_record_liveness, _cc_session_is_live
from ai_cli.process_probe import ProcfsProbe, PsutilProbe, StartTimeMatch, probe_for

#: Long enough that no test races the process's own exit, short enough that one
#: escaping a killed run cannot linger for the rest of the day.
_SLEEP_SECONDS = 60

_SLEEPER = f"import time; time.sleep({_SLEEP_SECONDS})"

#: A sleeper that wraps a second one, the shape a session wrapper has: the pid in the
#: registry is the leader, and its child must be reaped with it rather than orphaned.
_WRAPPER = f"""
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", {_SLEEPER!r}])
sys.stdout.write(str(child.pid) + "\\n")
sys.stdout.flush()
time.sleep({_SLEEP_SECONDS})
"""

#: A Windows FILETIME counts 100-nanosecond intervals from 1601-01-01 UTC.
_FILETIME_TICKS_PER_SECOND = 10_000_000
_FILETIME_EPOCH_OFFSET_SECONDS = 11_644_473_600


def _filetime(epoch_seconds: float) -> str:
    """Render ``epoch_seconds`` the way a real record does on Windows.

    Measured on Windows 11: ``procStart`` is a decimal *string* holding a FILETIME,
    which agreed with ``psutil.create_time()`` to under a microsecond for every live
    session on the host.
    """
    return str(round((epoch_seconds + _FILETIME_EPOCH_OFFSET_SECONDS) * _FILETIME_TICKS_PER_SECOND))


def _wait_for(predicate, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _write_stat(proc_dir: Path, pid: int, state: str = "S", starttime: int = 777) -> None:
    """A synthetic ``/proc/<pid>/stat`` whose comm carries spaces and parens."""
    (proc_dir / str(pid)).mkdir(parents=True, exist_ok=True)
    fields = [state] + [str(n) for n in range(4, 22)] + [str(starttime)]
    (proc_dir / str(pid) / "stat").write_text(f"{pid} (claude (worker) 1) " + " ".join(fields) + "\n")


def _write_registry(home: Path, pid: int, session_id: str, proc_start: object = None, name: str = "") -> Path:
    """Write the ``~/.claude/sessions/<pid>.json`` record that marks a live session."""
    sessions = home / ".claude" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    record: dict = {"pid": pid, "sessionId": session_id, "kind": "background"}
    if proc_start is not None:
        record["procStart"] = proc_start
    if name:
        record["name"] = name
    entry = sessions / f"{pid}.json"
    entry.write_text(json.dumps(record))
    return entry


@pytest.fixture
def sleeper():
    """Spawn real sleeping processes; guarantee every one is ended and reaped.

    The leader is returned as its ``Popen``, which gives each test an exit oracle
    (``poll()``) that owes nothing to the code under test -- and reaps it, so a
    terminated child never lingers as a zombie that the next assertion misreads.

    The wrapped grandchild has no ``Popen`` here, so it is held as a
    ``psutil.Process`` captured while it was still alive. That is what arms
    psutil's own pid-reuse guard: the object caches ``(pid, create_time)`` and
    ``kill()`` refuses once that no longer identifies the pid's occupant. Reaping
    it by bare number instead cannot refuse, because most of these tests end the
    grandchild themselves and its number is already free by teardown -- measured,
    the ordinary path rather than a rare race -- so the reap would aim at whatever
    the OS had since given that number to.
    """
    leaders: list[subprocess.Popen] = []
    wrapped: list[psutil.Process] = []

    def spawn(with_child: bool = False) -> tuple[subprocess.Popen, int]:
        if not with_child:
            proc = subprocess.Popen([sys.executable, "-c", _SLEEPER])
            leaders.append(proc)
            assert _wait_for(lambda: psutil.pid_exists(proc.pid)), "sleeper never started"
            return proc, 0
        proc = subprocess.Popen([sys.executable, "-c", _WRAPPER], stdout=subprocess.PIPE, text=True)
        leaders.append(proc)
        assert proc.stdout is not None
        child_pid = int(proc.stdout.readline())
        proc.stdout.close()
        with contextlib.suppress(psutil.Error, OSError):
            wrapped.append(psutil.Process(child_pid))
        return proc, child_pid

    yield spawn

    for child in wrapped:
        with contextlib.suppress(psutil.Error, OSError):
            child.kill()
    for proc in leaders:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=15)


@pytest.fixture
def no_procfs(monkeypatch, tmp_path):
    """Resolve every probe to psutil, as on macOS and Windows, whatever the host."""
    monkeypatch.setattr(process_probe, "_procfs_root", lambda: tmp_path / "no-procfs-here")


def _report_stopped(monkeypatch, pid: int) -> None:
    """Make psutil report ``pid`` as stopped for as long as it is really running.

    The passthrough matters: once the process has actually exited, the real status
    (or the real ``NoSuchProcess``) must come back through, or the termination's own
    confirmation would be reading the fake and could never see it end.
    """
    real_status = psutil.Process.status

    def status(self):
        actual = real_status(self)
        if self.pid == pid and actual not in PsutilProbe.ended_states:
            return psutil.STATUS_STOPPED
        return actual

    monkeypatch.setattr(psutil.Process, "status", status)


def _record_aimed_pids(monkeypatch) -> list[int]:
    """Record every pid the escalation aims a psutil termination call at.

    The real call still runs, so a guard that stopped excluding a pid would really
    end that process -- this only adds an account of what was aimed at, which
    answers "was it signalled" directly instead of inferring it from whether the
    process is still alive afterwards.
    """
    aimed: list[int] = []

    for action in ("terminate", "resume", "kill"):
        real = getattr(psutil.Process, action)

        def record(self, _real=real):
            aimed.append(self.pid)
            return _real(self)

        monkeypatch.setattr(psutil.Process, action, record)

    return aimed


# --- inspection: presence, state, and what those states mean --------------------


def test_given_a_running_process_when_probed_without_procfs_then_present_and_not_ended(sleeper):
    proc, _ = sleeper()
    probe = PsutilProbe()

    assert probe.is_present(proc.pid) is True
    assert probe.has_ended(proc.pid) is False
    assert probe.is_abandoned(proc.pid) is False
    # A process that was just spawned can sit briefly in uninterruptible disk-sleep while it
    # execs and loads under I/O load; it is still alive, which is all this test asserts.
    assert probe.state(proc.pid) in {
        psutil.STATUS_RUNNING,
        psutil.STATUS_SLEEPING,
        psutil.STATUS_IDLE,
        psutil.STATUS_DISK_SLEEP,
    }


def test_given_an_exited_process_when_probed_without_procfs_then_it_has_ended(sleeper):
    proc, _ = sleeper()
    proc.kill()
    proc.wait(timeout=15)

    assert PsutilProbe().has_ended(proc.pid) is True


def test_given_a_stopped_process_when_probed_without_procfs_then_abandoned(monkeypatch, sleeper):
    proc, _ = sleeper()
    _report_stopped(monkeypatch, proc.pid)

    probe = PsutilProbe()
    assert probe.state(proc.pid) == psutil.STATUS_STOPPED
    assert probe.is_abandoned(proc.pid) is True
    assert probe.has_ended(proc.pid) is False, "a stopped process is present, not gone"


def test_given_psutil_raises_zombie_process_when_state_is_read_then_it_reads_as_a_zombie(monkeypatch):
    """macOS can raise rather than answer for an exited-but-unreaped process."""

    def _raise(self):
        raise psutil.ZombieProcess(self.pid)

    monkeypatch.setattr(psutil.Process, "status", _raise)
    probe = PsutilProbe()

    assert probe.state(os.getpid()) == psutil.STATUS_ZOMBIE
    assert probe.has_ended(os.getpid()) is True


def test_given_psutil_denies_access_when_state_is_read_then_the_state_is_unknown(monkeypatch):
    """A process owned by somebody else must degrade, not raise -- and not read as gone."""

    def _deny(self):
        raise psutil.AccessDenied(self.pid)

    monkeypatch.setattr(psutil.Process, "status", _deny)
    probe = PsutilProbe()

    assert probe.state(os.getpid()) is None
    assert probe.has_ended(os.getpid()) is False


def test_given_procfs_stat_with_parens_in_comm_when_probed_then_the_state_is_field_three(tmp_path):
    """Splitting the whole line shifts every field for a process named ``claude (worker) 1``."""
    _write_stat(tmp_path, 4242, state="T")
    probe = ProcfsProbe(tmp_path)

    assert probe.state(4242) == "T"
    assert probe.is_abandoned(4242) is True
    assert probe.has_ended(4242) is False


def test_given_a_procfs_zombie_when_probed_then_it_has_ended(tmp_path):
    _write_stat(tmp_path, 4242, state="Z")

    assert ProcfsProbe(tmp_path).has_ended(4242) is True


def test_given_a_running_procfs_process_when_probed_then_neither_ended_nor_abandoned(tmp_path):
    """Control for the two above: the same parsing must still recognise a running process."""
    _write_stat(tmp_path, 4242, state="S")
    probe = ProcfsProbe(tmp_path)

    assert probe.has_ended(4242) is False
    assert probe.is_abandoned(4242) is False


def test_given_no_procfs_entry_when_probed_then_absent_and_ended(tmp_path):
    probe = ProcfsProbe(tmp_path)

    assert probe.is_present(4242) is False
    assert probe.has_ended(4242) is True
    assert probe.state(4242) is None


# --- identity: is this pid still the process the record was written for? --------


def test_given_a_windows_filetime_string_when_matched_against_the_live_process_then_identified(sleeper):
    """The measured shape of a real Windows record: a decimal string holding a FILETIME."""
    proc, _ = sleeper()
    recorded = _filetime(psutil.Process(proc.pid).create_time())

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.MATCH


def test_given_epoch_seconds_when_matched_against_the_live_process_then_identified(sleeper):
    proc, _ = sleeper()
    recorded = round(psutil.Process(proc.pid).create_time())

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.MATCH


def test_given_epoch_milliseconds_when_matched_against_the_live_process_then_identified(sleeper):
    """The unit these same records use for ``startedAt``."""
    proc, _ = sleeper()
    recorded = round(psutil.Process(proc.pid).create_time() * 1000)

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.MATCH


def test_given_a_start_time_from_an_hour_earlier_when_matched_then_unproven(sleeper):
    """A recycled pid: the same number, a different process. It must not be identified."""
    proc, _ = sleeper()
    recorded = _filetime(psutil.Process(proc.pid).create_time() - 3600)

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.UNPROVEN


def test_given_no_recorded_start_time_when_matched_then_unrecorded(sleeper):
    proc, _ = sleeper()

    assert PsutilProbe().start_time_match(proc.pid, None) is StartTimeMatch.UNRECORDED


def test_given_a_non_numeric_recorded_start_time_when_matched_then_unrecorded(sleeper):
    proc, _ = sleeper()

    assert PsutilProbe().start_time_match(proc.pid, "not-a-time") is StartTimeMatch.UNRECORDED


def test_given_a_boolean_recorded_start_time_when_matched_then_unrecorded(sleeper):
    """``True`` is an ``int`` in Python; it is not a clock reading."""
    proc, _ = sleeper()

    assert PsutilProbe().start_time_match(proc.pid, True) is StartTimeMatch.UNRECORDED


def test_given_a_procfs_tick_count_when_matched_without_procfs_then_unrecorded(sleeper):
    """A Linux ``starttime`` is in boot ticks, and means nothing to a psutil clock.

    Answering ``UNRECORDED`` rather than guessing keeps the launcher's historical
    refusal instead of authorising a termination from a number in an unknown unit.
    """
    proc, _ = sleeper()

    assert PsutilProbe().start_time_match(proc.pid, 777) is StartTimeMatch.UNRECORDED


def test_given_psutil_cannot_see_the_process_when_matched_then_unproven(monkeypatch):
    """The branch is "psutil cannot see it", so simulate exactly that and nothing else.

    This used to kill a real sleeper and assert UNPROVEN on its pid, which is a POSIX-only
    observation dressed as a portable one. On Windows a pid stays queryable while ANY handle
    to it is open, and the ``sleeper`` fixture deliberately holds the ``Popen`` for teardown
    -- so ``create_time()`` still returned the dead process's real birth time, it still
    matched ``recorded``, and the probe answered MATCH. Correctly: that pid genuinely was
    still identified as the recorded process. Measured on main at ``c27c983``, test-windows
    of run 36368188335.

    Mocking at the psutil boundary is the honest way to reach this branch, because the
    branch is about what the probe does with an unavailable answer, not about how the OS
    decides to release a pid. The real-process behaviour is covered by the test below.
    """

    def raise_no_such_process(_pid):
        raise psutil.NoSuchProcess(4242)

    monkeypatch.setattr(psutil, "Process", raise_no_such_process)

    assert PsutilProbe().start_time_match(4242, _filetime(time.time())) is StartTimeMatch.UNPROVEN


def test_given_a_live_pid_and_a_mismatched_record_when_matched_then_never_claims_a_match(sleeper):
    """The safety property that must hold on every platform: no MATCH for a wrong identity.

    That is what would otherwise let a reclaim signal the wrong process after a pid was
    reused. Asserted against a LIVE process on purpose. A first attempt killed the process
    first, which looked stronger and was actually weaker: on POSIX the dead pid raises
    ``NoSuchProcess`` and the probe returns UNPROVEN from the exception path, so the
    comparison under test was never reached and the assertion passed for the wrong reason.
    Measured -- widening ``_START_TIME_TOLERANCE_SECONDS`` to 999999 left that version
    green, which is the definition of a test that cannot fail.

    A live process forces the comparison on every platform, so the same widening now turns
    this red.
    """
    proc, _ = sleeper()
    recorded = _filetime(psutil.Process(proc.pid).create_time() - 3600)

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.UNPROVEN


def test_given_matching_procfs_start_ticks_when_matched_then_identified(tmp_path):
    _write_stat(tmp_path, 4242, starttime=777)

    assert ProcfsProbe(tmp_path).start_time_match(4242, 777) is StartTimeMatch.MATCH


def test_given_different_procfs_start_ticks_when_matched_then_unproven(tmp_path):
    _write_stat(tmp_path, 4242, starttime=999)

    assert ProcfsProbe(tmp_path).start_time_match(4242, 777) is StartTimeMatch.UNPROVEN


@pytest.mark.skipif(
    not hasattr(signal, "SIGCONT"),
    reason="ProcfsProbe's escalation names SIGCONT/SIGKILL; Windows defines neither and uses PsutilProbe instead",
)
def test_given_pid_identity_swaps_before_termination_when_reclaimed_then_no_signal_is_sent(tmp_path, monkeypatch):
    """A stale identity must block every signal, even after an earlier match succeeded.

    Gated on the signal names rather than on the platform, because that is the actual
    dependency. ``end_process`` evaluates ``signal.SIGCONT`` to build its argument
    *before* ``send`` can refuse on the stale identity, so the attribute lookup
    happens even on the path that sends nothing -- which is why asserting "no signal
    is sent" still raised ``AttributeError`` on Windows. ``ProcfsProbe`` is the Linux
    implementation and is never the probe selected there; the ``PsutilProbe``
    equivalent below covers the same contract on Windows and macOS.
    """
    _write_stat(tmp_path, 4242, starttime=777)
    probe = ProcfsProbe(tmp_path)
    assert probe.start_time_match(4242, 777) is StartTimeMatch.MATCH
    _write_stat(tmp_path, 4242, starttime=888)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(probe, "_signal_group", lambda _pid: 0)
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))

    probe.end_process(4242, 777)
    assert sent == []


def test_given_psutil_identity_swaps_before_termination_when_reclaimed_then_no_signal_is_sent(sleeper, monkeypatch):
    """The non-procfs backend must also fail closed before every escalation stage."""
    proc, _ = sleeper()
    probe = PsutilProbe()
    identity = psutil.Process(proc.pid).create_time()
    assert probe.start_time_match(proc.pid, identity) is StartTimeMatch.MATCH
    sent: list[str] = []
    monkeypatch.setattr(probe, "start_time_match", lambda _pid, _identity: StartTimeMatch.UNPROVEN)
    monkeypatch.setattr(psutil.Process, "terminate", lambda _proc: sent.append("term"))
    monkeypatch.setattr(psutil.Process, "resume", lambda _proc: sent.append("cont"))
    monkeypatch.setattr(psutil.Process, "kill", lambda _proc: sent.append("kill"))

    assert probe.end_process(proc.pid, identity, timeout=0) is False
    assert sent == []


def test_given_a_procfs_start_time_as_a_string_when_matched_then_unrecorded(tmp_path):
    """``/proc`` ticks are compared as exact integers; anything else cannot refute."""
    _write_stat(tmp_path, 4242, starttime=777)

    assert ProcfsProbe(tmp_path).start_time_match(4242, "777") is StartTimeMatch.UNRECORDED


@pytest.mark.parametrize("stat_body", ["", "4242 (claude) S", "4242 claude S 1 2 3", "no-parens-at-all"])
def test_given_a_malformed_procfs_stat_when_matched_then_unproven(tmp_path, stat_body):
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "stat").write_text(stat_body)

    assert ProcfsProbe(tmp_path).start_time_match(4242, 777) is StartTimeMatch.UNPROVEN


# --- termination without procfs, and without POSIX-only signals -----------------


def test_given_a_wrapped_process_when_ended_without_procfs_then_the_whole_tree_goes(sleeper):
    """A wrapper's child must be reaped with it, not left running with no parent."""
    proc, child_pid = sleeper(with_child=True)

    assert PsutilProbe().end_process(proc.pid, psutil.Process(proc.pid).create_time()) is True
    assert proc.poll() is not None
    assert _wait_for(lambda: not psutil.pid_exists(child_pid)), f"wrapped pid {child_pid} was orphaned"


def test_given_no_sigkill_or_sigcont_when_a_process_is_ended_then_it_still_ends(sleeper, monkeypatch):
    """Unavailable platform-specific psutil operations must not prevent termination.

    Simulate the unavailable operations at psutil's boundary. Removing attributes
    from the shared ``signal`` module instead changes psutil's own POSIX internals,
    so it cannot demonstrate this probe's fallback behavior.
    """
    proc, _ = sleeper()

    def unavailable(self):
        raise OSError("operation is unavailable on this platform")

    monkeypatch.setattr(psutil.Process, "resume", unavailable)
    monkeypatch.setattr(psutil.Process, "kill", unavailable)

    assert PsutilProbe().end_process(proc.pid, psutil.Process(proc.pid).create_time()) is True
    assert proc.poll() is not None


def test_given_a_process_that_ignores_the_graceful_request_when_ended_then_it_is_killed(sleeper, monkeypatch):
    """The escalation must not stop at the polite request, which can change nothing."""
    proc, _ = sleeper()
    monkeypatch.setattr(psutil.Process, "terminate", lambda self: None)

    assert PsutilProbe().end_process(proc.pid, psutil.Process(proc.pid).create_time(), timeout=0.5) is True
    assert proc.poll() is not None


def test_given_a_pid_that_is_already_gone_when_ended_then_it_reports_ended(sleeper):
    proc, _ = sleeper()
    identity = psutil.Process(proc.pid).create_time()
    proc.kill()
    proc.wait(timeout=15)

    assert PsutilProbe().end_process(proc.pid, identity, timeout=0.5) is True


def test_given_the_callers_own_pid_when_targets_are_collected_then_it_is_excluded(sleeper):
    """The guard itself, read off the target set, with nothing impersonated.

    The caller here is the pytest worker, whose liveness is not in question because
    it is running this assertion. So this covers the exclusion unconditionally, on
    every platform, whatever happens to any other process on the host.
    """
    sleeper()  # a real child, so the descendant walk has something to return

    targets = PsutilProbe()._tree(os.getpid())

    assert os.getpid() not in [target.pid for target in targets]


def test_given_the_recorded_pid_is_the_caller_when_ended_then_it_is_not_signalled(sleeper, monkeypatch):
    """``ai c`` can be launched from inside the session being reclaimed.

    The launcher is impersonated by pointing ``os.getpid`` at the sleeper, so the
    guard can be driven through the real entry point without the test asking a
    process to kill the pytest worker it is running in.

    The oracle is which pids the escalation aims at, never whether the sleeper is
    still breathing afterwards. A real process can be ended by something outside
    this test, and was: on Windows CI this test failed twice while the guard was
    working perfectly, both times reporting the sleeper as ``status='terminated'``
    -- so ``end_process`` honestly answered "it has ended" and the old
    ``is False`` assertion, which read the sleeper's liveness rather than this
    code's behavior, failed for it.
    """
    proc, _ = sleeper()
    probe = PsutilProbe()
    identity = psutil.Process(proc.pid).create_time()
    aimed = _record_aimed_pids(monkeypatch)
    monkeypatch.setattr(os, "getpid", lambda: proc.pid)

    # The property is that the CALLER was excluded, not that the tree is empty.
    #
    # `== []` was the same environment-falsifiable oracle an earlier fix removed from the
    # assertion below, left behind in the precondition: it also claims no unrelated
    # process on the host reports this pid as its parent. Windows cannot promise that.
    # It never reparents an orphan, so a process whose parent has exited keeps the dead
    # parent's pid recorded, and Windows recycles pids aggressively -- so once our
    # sleeper is given a recently-freed number, unrelated processes start looking like
    # its children. Measured on Windows CI (run 36360403720): `assert [1820] == []`,
    # with the guard working correctly. Intermittent on main for the same reason,
    # failing at 843811f and 466984d while passing at 34f5f57, 209e554 and 564d3c1.
    #
    # Asserting the caller's absence is falsifiable by this code and by nothing else:
    # only a regression in _tree's own "the current process is never a target" filter
    # can break it, which is exactly the behavior under test.
    assert proc.pid not in [target.pid for target in probe._tree(proc.pid)], (
        "_tree must exclude the calling process, since `ai c` can be launched from inside the session being reclaimed"
    )
    probe.end_process(proc.pid, identity, timeout=0)

    assert proc.pid not in aimed, "the caller's own process must never be signalled"


def test_given_a_platform_without_procfs_when_a_manual_hint_is_asked_for_then_it_is_ascii(sleeper):
    """Printed to a console, so it must survive a code page that has no dashes."""
    hint = PsutilProbe().manual_end_hint(4242)

    assert "4242" in hint
    assert hint.isascii()


def test_given_procfs_when_a_manual_hint_is_asked_for_then_it_continues_before_terminating(tmp_path):
    """The remedy has to include the continue: a stopped process cannot act otherwise."""
    hint = ProcfsProbe(tmp_path).manual_end_hint(4242)

    assert "kill -CONT 4242" in hint
    assert hint.isascii()


# --- one place decides which implementation answers -----------------------------


def test_given_procfs_is_absent_when_a_probe_is_resolved_then_psutil_answers(monkeypatch, tmp_path):
    monkeypatch.setattr(process_probe, "_procfs_root", lambda: tmp_path / "absent")

    assert isinstance(probe_for(), PsutilProbe)


def test_given_procfs_is_present_when_a_probe_is_resolved_then_procfs_answers(monkeypatch, tmp_path):
    monkeypatch.setattr(process_probe, "_procfs_root", lambda: tmp_path)
    _write_stat(tmp_path, 4242, state="T")

    probe = probe_for()

    assert isinstance(probe, ProcfsProbe)
    assert probe.state(4242) == "T", "the resolved probe must read the procfs it was given"


def test_given_an_injected_proc_dir_when_a_probe_is_resolved_then_it_reads_that_directory(tmp_path):
    _write_stat(tmp_path, 4242, state="T")

    assert probe_for(tmp_path).state(4242) == "T"


def test_given_an_injected_proc_dir_that_does_not_exist_when_a_probe_is_resolved_then_psutil_answers(tmp_path):
    """The rule the pid-liveness check has always applied, kept intact."""
    assert isinstance(probe_for(tmp_path / "absent"), PsutilProbe)


# --- the registry path, end to end, on a platform with no procfs ----------------


def test_given_a_stopped_session_without_procfs_when_liveness_checked_then_it_is_reclaimed(
    tmp_path, monkeypatch, sleeper, no_procfs, capsys
):
    """The defect itself: off Linux this returned "live" and reclaimed nothing, forever.

    Nothing here is mocked except the one status word Windows cannot produce. The
    process, its registry record in the shape a real Windows host writes, the
    termination and the prune are all real.
    """
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    session_id = "aaaaaaaa-0000-4000-8000-0000000000a1"
    proc, _ = sleeper()
    entry = _write_registry(
        tmp_path,
        proc.pid,
        session_id,
        proc_start=_filetime(psutil.Process(proc.pid).create_time()),
        name="myproject-3",
    )
    _report_stopped(monkeypatch, proc.pid)

    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (False, None)

    assert _wait_for(lambda: proc.poll() is not None), "the abandoned process was never ended"
    assert not entry.exists(), "the stale record must be pruned once the process is gone"
    assert f"pid {proc.pid}" in capsys.readouterr().err


def test_given_a_running_session_without_procfs_when_liveness_checked_then_it_blocks_and_survives(
    tmp_path, monkeypatch, sleeper, no_procfs
):
    """The negative constraint, and the proof that identity matching really matches.

    Without it, "reclaim the abandoned ones" is satisfiable by a probe that answers
    False to everything. It also fails if the FILETIME identity token stops being
    recognised, because an unrecognised one answers "unproven" rather than "live".
    """
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    session_id = "bbbbbbbb-0000-4000-8000-0000000000b2"
    proc, _ = sleeper()
    entry = _write_registry(
        tmp_path,
        proc.pid,
        session_id,
        proc_start=_filetime(psutil.Process(proc.pid).create_time()),
        name="myproject-4",
    )

    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (True, proc.pid)
    assert proc.poll() is None, "a session that is genuinely in use must not be terminated"
    assert entry.exists()


def test_given_a_recycled_pid_without_procfs_when_liveness_checked_then_the_name_is_free(
    tmp_path, monkeypatch, sleeper, no_procfs
):
    """A live pid whose start time is not the record's is a stranger, not this session.

    Off Linux this answered "live" and reserved the session name for as long as the
    unrelated process happened to hold that pid.
    """
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    session_id = "cccccccc-0000-4000-8000-0000000000c3"
    proc, _ = sleeper()
    entry = _write_registry(
        tmp_path,
        proc.pid,
        session_id,
        proc_start=_filetime(psutil.Process(proc.pid).create_time() - 3600),
        name="myproject-5",
    )

    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (False, None)
    assert proc.poll() is None, "a process the record cannot claim must never be signalled"
    assert entry.exists(), "only a provably gone pid is pruned"


def test_given_a_stopped_session_that_cannot_be_identified_without_procfs_then_it_is_left_alone(
    tmp_path, monkeypatch, sleeper, no_procfs, capsys
):
    """Killing on a pid alone would eventually kill a stranger that inherited it."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    session_id = "dddddddd-0000-4000-8000-0000000000d4"
    proc, _ = sleeper()
    entry = _write_registry(
        tmp_path,
        proc.pid,
        session_id,
        proc_start=_filetime(psutil.Process(proc.pid).create_time() - 3600),
        name="myproject-6",
    )
    _report_stopped(monkeypatch, proc.pid)

    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (False, None)

    assert proc.poll() is None, "an unidentifiable process must survive"
    assert entry.exists()
    assert "cannot prove" in capsys.readouterr().err


def test_given_another_sessions_stopped_process_without_procfs_when_liveness_checked_then_left_alone(
    tmp_path, monkeypatch, sleeper, no_procfs
):
    """Every launch walks the whole registry; ending someone else's process would sweep."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    proc, _ = sleeper()
    entry = _write_registry(
        tmp_path,
        proc.pid,
        "eeeeeeee-0000-4000-8000-0000000000e5",
        proc_start=_filetime(psutil.Process(proc.pid).create_time()),
        name="myproject-9",
    )
    _report_stopped(monkeypatch, proc.pid)

    resumed = "ffffffff-0000-4000-8000-0000000000f6"
    assert _cc_session_is_live(Path(f"/x/{resumed}.jsonl")) == (False, None)

    assert proc.poll() is None, "another session's stopped process must survive"
    assert entry.exists(), "another session's record must survive"


def test_given_a_dead_pid_without_procfs_when_liveness_checked_then_the_record_is_pruned(
    tmp_path, monkeypatch, sleeper, no_procfs
):
    """The record outlives the process, and nothing else ages it out.

    Windows gives a freed pid to a new process quickly, and a record whose pid a
    stranger now holds is kept as ``unproven`` by design. So an attempt counts only
    when the pid was still free after the check, and a reused one is retried with
    a fresh sleeper.
    """
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    for _attempt in range(5):
        proc, _ = sleeper()
        proc.kill()
        proc.wait(timeout=15)
        entry = _write_registry(tmp_path, proc.pid, "11111111-0000-4000-8000-000000000117", proc_start=_filetime(0))
        result = _cc_session_is_live(Path("/x/22222222-0000-4000-8000-000000000228.jsonl"))
        if not psutil.pid_exists(proc.pid):
            break
        entry.unlink(missing_ok=True)
    else:
        pytest.fail("the killed sleeper's pid was reused on every attempt")

    assert result == (False, None)
    assert not entry.exists()


def test_given_a_stopped_process_without_procfs_when_a_record_is_classified_then_abandoned(
    tmp_path, sleeper, monkeypatch, no_procfs
):
    """The verdict the launcher acts on, isolated from the walk that reclaims it."""
    proc, _ = sleeper()
    _report_stopped(monkeypatch, proc.pid)
    recorded = _filetime(psutil.Process(proc.pid).create_time())

    assert _cc_record_liveness({"pid": proc.pid, "procStart": recorded}) == "abandoned"


def test_given_a_running_process_without_procfs_when_a_record_is_classified_then_live(sleeper, no_procfs):
    """Control for the verdict above, and for the identity comparison behind it."""
    proc, _ = sleeper()
    recorded = _filetime(psutil.Process(proc.pid).create_time())

    assert _cc_record_liveness({"pid": proc.pid, "procStart": recorded}) == "live"


def test_given_a_recycled_pid_without_procfs_when_a_record_is_classified_then_unproven(sleeper, no_procfs):
    proc, _ = sleeper()
    recorded = _filetime(psutil.Process(proc.pid).create_time() - 3600)

    assert _cc_record_liveness({"pid": proc.pid, "procStart": recorded}) == "unproven"


# --- a REALLY stopped session, on any POSIX host ---------------------------------
#
# Everything above fakes the one status word Windows cannot produce. That left macOS,
# which can stop a process for real, with no test that ever did: the procfs suite
# skips there, so a stopped session was never driven through the registry path on the
# platform where `procStart` also arrives in a form the probe did not read. These
# tests SIGSTOP a real process group and fake nothing about the process.

_LSTART_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_LSTART_MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

#: The bound a whole reclamation must finish within: both halves of the escalation
#: at their full timeout, plus slack for a loaded host.
_RECLAIM_BOUND_SECONDS = 2 * process_probe._END_TIMEOUT_SECONDS + 5


def _lstart_utc(epoch_seconds: float) -> str:
    """Render a start time the way Claude Code writes ``procStart`` on macOS.

    Measured: ``ps -o lstart`` text in UTC, truncated to the second, with the day
    space-padded (``Mon Oct  5 21:28:33 2026``). Built by hand so the test does not
    depend on the runner's locale.
    """
    t = time.gmtime(int(epoch_seconds))
    clock = f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d}"
    return f"{_LSTART_DAYS[t.tm_wday]} {_LSTART_MONTH_NAMES[t.tm_mon - 1]} {t.tm_mday:>2} {clock} {t.tm_year}"


def _lstart_local(epoch_seconds: float) -> str:
    """Render a start time as ``ps -o lstart`` text in the host's local timezone."""
    t = time.localtime(int(epoch_seconds))
    clock = f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d}"
    return f"{_LSTART_DAYS[t.tm_wday]} {_LSTART_MONTH_NAMES[t.tm_mon - 1]} {t.tm_mday:>2} {clock} {t.tm_year}"


def _status(pid: int) -> str | None:
    try:
        return psutil.Process(pid).status()
    except psutil.Error:
        return None


@pytest.fixture
def stopped_wrapper():
    """A real session-shaped process group, SIGSTOPped; reaped whatever the test did.

    The leader leads a group of its own (``spawn_owned``) and wraps a child, the shape
    of a session wrapper. The whole group is stopped, as job control stops it, and
    the kernel's own state is waited on before the test starts. Teardown continues
    the group first: a stopped process cannot act on the SIGTERM ``reap`` sends.
    """
    if not hasattr(signal, "SIGSTOP"):
        pytest.skip("no job-control stop on this platform: a process cannot be stopped for real")
    proc = spawn_owned_python(_WRAPPER, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        child = psutil.Process(int(proc.stdout.readline()))
        proc.stdout.close()

        # Re-sent on every poll: a stop is idempotent, and on the hosted macOS runner one
        # group-wide SIGSTOP intermittently left the child running past the wait bound.
        def group_stopped() -> bool:
            os.killpg(proc.pid, signal.SIGSTOP)
            return _status(proc.pid) == _status(child.pid) == psutil.STATUS_STOPPED

        assert _wait_for(group_stopped), (
            f"group never reached stopped: leader {_status(proc.pid)!r}, child {_status(child.pid)!r}"
        )
        yield proc, child
    finally:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGCONT)
        reap(proc)


def test_given_a_really_stopped_session_with_an_lstart_record_when_resumed_then_its_group_is_ended_and_pruned(
    tmp_path, monkeypatch, stopped_wrapper, no_procfs, capsys
):
    """The reported defect end to end, in the record shape macOS really writes.

    Before ``procStart``'s lstart form was read, this record could never prove which
    process it named, so the launcher reported the stopped process and left it
    stopped for good: the name was freed but the process, and its wrapped child,
    never ended. Absence is read from the OS, never from a signal's return code.
    """
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    proc, child = stopped_wrapper
    session_id = "dddddddd-0000-4000-8000-0000000000d4"
    record_start = _lstart_utc(psutil.Process(proc.pid).create_time())
    entry = _write_registry(tmp_path, proc.pid, session_id, proc_start=record_start, name="session-1")

    assert _cc_record_liveness({"pid": proc.pid, "procStart": record_start}) == "abandoned"

    started = time.monotonic()
    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (False, None)
    assert time.monotonic() - started < _RECLAIM_BOUND_SECONDS

    assert _wait_for(lambda: proc.poll() is not None), "the stopped leader was never ended"
    assert _wait_for(lambda: not child.is_running()), "the wrapped child was orphaned rather than ended"
    assert not entry.exists(), "the record must be pruned once its process is gone"
    err = capsys.readouterr().err
    assert f"pid {proc.pid}" in err
    assert psutil.STATUS_STOPPED in err


def test_given_a_really_stopped_process_whose_lstart_disagrees_when_resumed_then_it_is_left_alone(
    tmp_path, monkeypatch, stopped_wrapper, no_procfs, capsys
):
    """A record that cannot prove the stopped process is its own never authorises a kill."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    proc, child = stopped_wrapper
    session_id = "eeeeeeee-0000-4000-8000-0000000000e5"
    record_start = _lstart_utc(psutil.Process(proc.pid).create_time() - 2 * 86400)
    entry = _write_registry(tmp_path, proc.pid, session_id, proc_start=record_start, name="session-2")

    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (False, None)

    assert proc.poll() is None
    assert child.is_running()
    assert _status(proc.pid) == psutil.STATUS_STOPPED, "an unidentified process must not even be continued"
    assert entry.exists()
    assert "cannot prove" in capsys.readouterr().err


def test_given_a_running_session_with_an_lstart_record_when_resumed_then_it_blocks_and_survives(
    tmp_path, monkeypatch, sleeper, no_procfs
):
    """The negative constraint: a session genuinely in use keeps its name and its process."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    proc, _ = sleeper()
    session_id = "ffffffff-0000-4000-8000-0000000000f6"
    record_start = _lstart_utc(psutil.Process(proc.pid).create_time())
    entry = _write_registry(tmp_path, proc.pid, session_id, proc_start=record_start, name="session-3")

    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (True, proc.pid)
    assert proc.poll() is None
    assert entry.exists()


def test_given_an_lstart_record_when_matched_against_the_live_process_then_identified(sleeper):
    proc, _ = sleeper()
    recorded = _lstart_utc(psutil.Process(proc.pid).create_time())

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.MATCH


def test_given_a_local_lstart_record_when_matched_against_the_live_process_then_identified(
    tmp_path, monkeypatch, sleeper, no_procfs
):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    proc, _ = sleeper()
    session_id = "ffffffff-0000-4000-8000-0000000000f7"
    recorded = _lstart_local(psutil.Process(proc.pid).create_time())
    entry = _write_registry(tmp_path, proc.pid, session_id, proc_start=recorded, name="session-4")

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.MATCH
    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (True, proc.pid)
    assert proc.poll() is None
    assert entry.exists()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="POSIX TZ switching required to test DST fall-back folds")
def test_given_an_ambiguous_dst_lstart_record_when_matched_then_both_folds_identify(monkeypatch):
    from datetime import datetime as real_datetime
    from zoneinfo import ZoneInfo

    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        zone = ZoneInfo("America/New_York")
        fold0 = real_datetime(2026, 11, 1, 1, 30, 0, fold=0, tzinfo=zone).timestamp()
        fold1 = real_datetime(2026, 11, 1, 1, 30, 0, fold=1, tzinfo=zone).timestamp()
        assert fold1 - fold0 == 3600.0
        recorded = "Sun Nov  1 01:30:00 2026"
        for create_ts in (fold0, fold1):
            monkeypatch.setattr(
                psutil, "Process", lambda _pid, ts=create_ts: type("P", (), {"create_time": lambda self: ts})()
            )
            assert PsutilProbe().start_time_match(4242, recorded) is StartTimeMatch.MATCH
        unmatched_ts = fold0 - 2 * 86400
        monkeypatch.setattr(
            psutil, "Process", lambda _pid, ts=unmatched_ts: type("P", (), {"create_time": lambda self: ts})()
        )
        assert PsutilProbe().start_time_match(4242, recorded) is StartTimeMatch.UNPROVEN
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


def test_given_a_recycled_pid_with_an_lstart_record_when_matched_then_unproven_and_name_freed(
    tmp_path, monkeypatch, sleeper, no_procfs
):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    proc, _ = sleeper()
    session_id = "ffffffff-0000-4000-8000-0000000000f8"
    recorded = _lstart_utc(psutil.Process(proc.pid).create_time() - 2 * 86400)
    entry = _write_registry(tmp_path, proc.pid, session_id, proc_start=recorded, name="session-5")

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.UNPROVEN
    assert _cc_record_liveness({"pid": proc.pid, "procStart": recorded}) == "unproven"
    assert _cc_session_is_live(Path(f"/x/{session_id}.jsonl")) == (False, None)
    assert proc.poll() is None
    assert entry.exists()


@pytest.mark.parametrize("recorded", ["Mon Foo 12 21:28:33 2026", "Mon Oct 12 21:28 2026", "Mon Oct 32 21:28:33 2026"])
def test_given_a_malformed_lstart_record_when_matched_then_unrecorded(sleeper, recorded):
    proc, _ = sleeper()

    assert PsutilProbe().start_time_match(proc.pid, recorded) is StartTimeMatch.UNRECORDED
