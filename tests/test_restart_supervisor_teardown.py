"""The restart-supervisor fixture's session wrapper must end with the test that started it.

The fixture runs the generated session wrapper in a session of its own. Its ``finally:``
cannot clean that up when the test process dies (a killed run, or an xdist worker the
memory guard kills), and the wrapper loops for good once nothing stops it.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest
from process_wait import process_wait_seconds

pytestmark = [
    pytest.mark.real_tmux,  # Allow the fixture executable named tmux; no tmux server is used.
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture"),
]

_WAIT = process_wait_seconds()


def _wait(predicate, seconds=_WAIT):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _alive(process):
    with contextlib.suppress(psutil.Error):
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    return False


def _identified(pairs):
    found = []
    for pid, started in pairs:
        with contextlib.suppress(psutil.NoSuchProcess):
            process = psutil.Process(pid)
            if process.create_time() == started:
                found.append(process)
    return found


def _carrying(text):
    """Every live process whose command line names ``text``: the issue's own acceptance probe."""
    found = []
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error):
            if _alive(process) and any(text in arg for arg in process.cmdline()):
                found.append(process)
    return found


def _safe_pgid(pid: int) -> int | None:
    with contextlib.suppress(OSError):
        return os.getpgid(pid)
    return None


def _session_survivors(supervisor_pid: int | None, root: str | None, started: float) -> list[psutil.Process]:
    """Return live processes still belonging to ``supervisor_pid``'s session/group or rooted in ``root``."""
    if supervisor_pid is None and root is None:
        return []
    found: list[psutil.Process] = []
    own_pid = os.getpid()
    own_group = os.getpgrp()
    own_session = os.getsid(0)
    for process in psutil.process_iter():
        try:
            if process.pid == own_pid or not _alive(process):
                continue
            if float(process.create_time()) < started:
                continue
            pgid = os.getpgid(process.pid)
            sid = os.getsid(process.pid)
            in_supervisor_session = (
                supervisor_pid is not None
                and supervisor_pid not in {own_group, own_session}
                and (pgid == supervisor_pid or sid == supervisor_pid)
            )
            in_root_cwd = False
            if root is not None:
                with contextlib.suppress(psutil.Error, OSError):
                    cwd = process.cwd() or ""
                    in_root_cwd = cwd == root or cwd.startswith(root + os.sep)
            if in_supervisor_session or in_root_cwd:
                found.append(process)
        except (OSError, psutil.Error):
            continue
    return found


def _describe(processes):
    lines = []
    for process in processes:
        with contextlib.suppress(psutil.Error):
            if _alive(process):
                lines.append(
                    f"pid={process.pid} ppid={process.ppid()} pgid={os.getpgid(process.pid)} "
                    f"sid={os.getsid(process.pid)} cmdline={process.cmdline()}"
                )
    return lines


@pytest.mark.parametrize(
    "outcome",
    [
        "pass",
        "fail",
        "kill",
        "worker-kill",
        "watcher-kill",
        "long-lifetime",
        "script-kill",
        "script-watcher-kill",
        "script-long-lifetime",
    ],
)
def test_given_a_running_supervisor_fixture_when_its_test_ends_then_no_wrapper_process_survives(tmp_path, outcome):
    script_fixture = outcome.startswith("script-")
    outcome = outcome.removeprefix("script-")
    lifetime_test = outcome in {"watcher-kill", "long-lifetime"}
    lifetime = process_wait_seconds(16 if script_fixture else 8)
    fixture_import = (
        "from test_session_script_restart_finish import migrated, slot, wrapper as supervisor_fixture"
        if script_fixture
        else "from test_restart_supervisor import supervisor_fixture"
    )
    ready = tmp_path / "ready.json"
    proceed = tmp_path / "proceed"
    inner = tmp_path / "test_inner.py"
    inner.write_text(
        textwrap.dedent(f"""
        import json, os, time
        from pathlib import Path
        import psutil
        import pytest
        {fixture_import}

        @pytest.mark.real_tmux
        @pytest.mark.parametrize("supervisor_fixture", [{("current" if lifetime_test and not script_fixture else None)!r}], indirect=True)
        def test_inner(supervisor_fixture):
            root, supervisor, _ = supervisor_fixture if {script_fixture!r} else (
                supervisor_fixture[0], supervisor_fixture[2], supervisor_fixture[1]
            )
            launches = root / "launches"
            while not launches.exists() or not launches.read_text(encoding="utf-8").endswith("\\n"):
                assert supervisor.poll() is None, "the fixture wrapper exited before its agent started"
                time.sleep(0.05)
            agent = json.loads(launches.read_text(encoding="utf-8").splitlines()[0])["pid"]
            members = []
            for process in psutil.process_iter():
                try:
                    if os.getsid(process.pid) == supervisor.pid:
                        assert os.getpgid(process.pid) == supervisor.pid, "a fixture process left the group"
                        members.append([process.pid, process.create_time()])
                except (OSError, psutil.Error):
                    pass
            assert {{supervisor.pid, agent}} <= {{pid for pid, _ in members}}
            watchers = []
            if {lifetime_test!r}:
                for child in psutil.Process().children():
                    if child.cmdline()[2:] == ["--session", str(supervisor.pid)]:
                        watchers.append(child.pid)
                assert len(watchers) == 1
            staged = Path({str(ready)!r} + ".tmp")
            staged.write_text(json.dumps({{"worker": os.getpid(), "root": str(root), "members": members,
                                          "supervisor": supervisor.pid, "watchers": watchers}}))
            os.replace(staged, {str(ready)!r})
            while not Path({str(proceed)!r}).exists():
                time.sleep(0.01)
            if {outcome!r} == "fail":
                assert False, "deliberate failure"
            if {outcome!r} != "pass":
                time.sleep(300)
        """),
        encoding="utf-8",
    )
    tests_dir = Path(__file__).resolve().parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(tests_dir), str(tests_dir.parent / "src")))}
    if lifetime_test:
        env["RESTART_FIXTURE_LIFETIME_SECONDS"] = str(lifetime if outcome == "watcher-kill" else 3 * lifetime + 10)
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "conftest",
        "-p",
        "no:cacheprovider",
        "-o",
        "addopts=",
        "--rootdir",
        str(tmp_path),
        "--basetemp",
        str(tmp_path / "inner-basetemp"),
        "-q",
        str(inner),
    ]
    if outcome.startswith("worker-"):
        command.extend(["-n", "1", "--max-worker-restart=0"])
    members = []
    supervisor_pid = None
    root = None
    started = time.time() - 1.0
    with (tmp_path / "output").open("w+") as output:
        runner = subprocess.Popen(command, env=env, stdout=output, stderr=subprocess.STDOUT)
        try:
            assert _wait(lambda: ready.exists() or runner.poll() is not None, 3 * _WAIT), Path(output.name).read_text(
                encoding="utf-8"
            )
            assert ready.exists(), Path(output.name).read_text(encoding="utf-8")
            record = json.loads(ready.read_text(encoding="utf-8"))
            root = record["root"]
            supervisor_pid = record["supervisor"]
            members = _identified(record["members"])
            assert len(members) >= 2, "the inner test did not see the wrapper and its child"
            if lifetime_test:
                watcher = psutil.Process(record["watchers"][0])
                watcher.send_signal(signal.SIGKILL)
                assert _wait(lambda: not _alive(watcher))
                assert any(_alive(p) for p in members), "killing the watcher also ended its payload"
            proceed.touch()
            if outcome.endswith("kill") or lifetime_test:
                target = psutil.Process(record["worker"] if outcome.startswith("worker-") else runner.pid)
                target.send_signal(signal.SIGKILL)
            result = runner.wait(timeout=_WAIT)
            assert result == 0 if outcome == "pass" else result != 0
            if lifetime_test:
                assert result == -signal.SIGKILL

            def assert_gone():
                assert _wait(
                    lambda: (
                        not any(_alive(p) for p in members)
                        and not _carrying(root)
                        and not _session_survivors(supervisor_pid, root, started)
                    ),
                    lifetime + 2 if lifetime_test else _WAIT,
                ), (
                    "the supervisor fixture left its wrapper running",
                    _describe([*members, *_carrying(root), *_session_survivors(supervisor_pid, root, started)]),
                )

            if outcome == "long-lifetime":
                with pytest.raises(AssertionError, match="the supervisor fixture left its wrapper running"):
                    assert_gone()
            else:
                assert_gone()
        finally:
            if runner.poll() is None:
                # Preserve identities before killing a runner that failed before publishing its record.
                with contextlib.suppress(psutil.Error):
                    members.extend(psutil.Process(runner.pid).children(recursive=True))
                runner.kill()
                runner.wait(timeout=_WAIT)
            # The fixture has no terminal or reaper heartbeat, so its entire payload
            # stays in the supervisor's group, including children launched after ready.
            deadline = time.monotonic() + _WAIT
            while time.monotonic() < deadline:
                survivors = _session_survivors(supervisor_pid, root, started)
                live_members = [p for p in members if _alive(p)]
                if not survivors and not live_members:
                    break
                if supervisor_pid is not None and any(
                    _alive(p) and _safe_pgid(p.pid) == supervisor_pid for p in [*live_members, *survivors]
                ):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(supervisor_pid, signal.SIGKILL)
                for process in [*live_members, *survivors]:
                    with contextlib.suppress(psutil.Error):
                        if _alive(process):
                            process.kill()
                time.sleep(0.05)
