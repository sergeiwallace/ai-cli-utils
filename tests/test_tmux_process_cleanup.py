"""Private tmux trees must end even when pytest cannot run its finalizers."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import process_ownership
import psutil
import pytest
from process_wait import process_wait_seconds
from test_session_recovery_shell import _STOP_SECONDS
from test_tmux_default_server_isolation import stand_in_server as sibling_server

stand_in_server = sibling_server

pytestmark = [pytest.mark.real_tmux, pytest.mark.skipif(os.name != "posix", reason="tmux requires POSIX")]

_WAIT = process_wait_seconds()
# The inner test waits up to _STOP_SECONDS for the stop line and again for the banner
# before it publishes; the outer must not give up first, or it times out a healthy run.
_READY_WAIT = 2 * _STOP_SECONDS + _WAIT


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


def _describe(processes):
    """Who is still alive, with what a reaper needs to have reached them."""
    lines = []
    for process in processes:
        with contextlib.suppress(psutil.Error):
            if _alive(process):
                pgid, sid = os.getpgid(process.pid), os.getsid(process.pid)
                lines.append(
                    f"pid={process.pid} ppid={process.ppid()} pgid={pgid} sid={sid} "
                    f"status={process.status()} cmdline={process.cmdline()}"
                )
    return lines


def _identified(pairs):
    found = []
    for pid, started in pairs:
        with contextlib.suppress(psutil.NoSuchProcess):
            process = psutil.Process(pid)
            if process.create_time() == started:
                found.append(process)
    return found


def test_given_a_setuid_process_in_the_tree_when_the_watcher_reaps_then_the_rest_of_the_tree_is_still_killed():
    """A process the watcher may not touch must not stop it reaping the rest.

    macOS ``/bin/ps`` is setuid root, so a session helper that polls it puts a process in
    the tree whose cwd, suspend and kill all answer EPERM, psutil ``AccessDenied``. Measured:
    one such ``ps`` aborted the watcher, leaving the tree alive and SIGSTOPped, and the
    socket directory behind. The stand-in child, like ``ps``, ends once its parent is gone.
    """
    directory = Path(tempfile.mkdtemp(prefix="ai-cli-setuid-"))
    sock = directory / "tmux.sock"
    pane = textwrap.dedent("""
        import os, time
        parent = os.getpid()
        if os.fork() == 0:
            while os.getppid() == parent:
                time.sleep(0.05)
            os._exit(0)
        time.sleep(300)
    """)
    processes = []
    try:
        subprocess.run(
            ["tmux", "-S", str(sock), "new-session", "-d", "-s", "test-session", sys.executable, "-c", pane],
            check=True,
        )
        server = subprocess.run(
            ["tmux", "-S", str(sock), "display-message", "-p", "#{pid} #{pane_pid}"],
            capture_output=True,
            text=True,
            check=True,
        )
        server_pid, pane_pid = map(int, server.stdout.split())
        root = psutil.Process(server_pid)
        assert _wait(lambda: len(root.children(recursive=True)) == 2), "the pane never forked its child"
        processes = [root, *root.children(recursive=True)]
        (privileged,) = psutil.Process(pane_pid).children()
        reader, writer = os.pipe()
        os.close(writer)
        with pytest.MonkeyPatch.context() as patched, os.fdopen(reader) as closed_pipe:
            for name in ("cwd", "suspend", "kill"):
                real = getattr(psutil.Process, name)

                def refuse(process, real=real):
                    if process.pid == privileged.pid:
                        raise psutil.AccessDenied(process.pid)
                    return real(process)

                patched.setattr(psutil.Process, name, refuse)
            patched.setattr(sys, "stdin", closed_pipe)
            process_ownership._watch_tmux_directory(directory, "tmux")
        assert _wait(lambda: not any(_alive(p) for p in processes)), _describe(processes)
        assert not directory.exists()
    finally:
        for process in reversed(processes):
            with contextlib.suppress(psutil.Error):
                if _alive(process):
                    process.kill()
        if directory.exists():
            for socket in directory.iterdir():
                assert socket.is_socket()
                socket.unlink()
            directory.rmdir()


def test_given_a_pane_child_orphaned_in_a_group_of_its_own_when_the_watcher_reaps_then_it_is_gone_too(tmp_path):
    """A pane process that left its group and lost its parent is no longer the server's descendant.

    The session wrapper parks an exec helper in a process group of its own until the
    supervisor wakes it. When the supervisor dies first, the helper is reparented away
    from the tmux server and waits for good. Measured: one stayed alive for hours after
    its run. It never leaves the pane's session, so that is where cleanup must find it.
    """
    directory = Path(tempfile.mkdtemp(prefix="ai-cli-orphan-"))
    sock = directory / "tmux.sock"
    orphan_record = tmp_path / "orphan"
    pane = textwrap.dedent(f"""
        import os, time
        if os.fork() == 0:
            os.setpgid(0, 0)
            if os.fork() == 0:
                with open({str(orphan_record)!r} + ".tmp", "w") as out:
                    out.write(str(os.getpid()))
                os.replace({str(orphan_record)!r} + ".tmp", {str(orphan_record)!r})
                time.sleep(300)
            os._exit(0)
        time.sleep(300)
    """)
    processes = []
    try:
        subprocess.run(
            ["tmux", "-S", str(sock), "new-session", "-d", "-s", "test-session", sys.executable, "-c", pane],
            check=True,
        )
        server = subprocess.run(
            ["tmux", "-S", str(sock), "display-message", "-p", "#{pid}"],
            capture_output=True,
            text=True,
            check=True,
        )
        root = psutil.Process(int(server.stdout))
        assert _wait(orphan_record.exists), "the pane never forked its orphan"
        orphan = psutil.Process(int(orphan_record.read_text(encoding="utf-8")))
        assert _wait(lambda: orphan not in root.children(recursive=True)), "the orphan was never reparented"
        assert os.getpgid(orphan.pid) != os.getpgid(root.pid)
        processes = [root, *root.children(recursive=True), orphan]
        reader, writer = os.pipe()
        os.close(writer)
        with pytest.MonkeyPatch.context() as patched, os.fdopen(reader) as closed_pipe:
            patched.setattr(sys, "stdin", closed_pipe)
            process_ownership._watch_tmux_directory(directory, "tmux")
        assert _wait(lambda: not any(_alive(p) for p in processes)), _describe(processes)
        assert not directory.exists()
    finally:
        for process in reversed(processes):
            with contextlib.suppress(psutil.Error):
                if _alive(process):
                    process.kill()
        if directory.exists():
            for socket in directory.iterdir():
                assert socket.is_socket()
                socket.unlink()
            directory.rmdir()


@pytest.mark.parametrize(
    ("fixture_module", "fixture_name", "outcome"),
    [
        ("test_session_recovery_shell", "tmux_socket", outcome)
        for outcome in ["pass", "fail", "term", "kill", "worker-term", "worker-kill"]
    ]
    + [
        (module, fixture, "kill")
        for module, fixture in [
            ("test_ctrl_z_suspend", "tmux_socket"),
            ("test_session_reload_loop", "tmux_socket"),
            ("test_session_title_follows_resolved_name", "tmux_socket"),
            ("test_session_launch_shell_resolution", "real_tmux_socket"),
            ("test_session_launch_integration", "tmux_server"),
            ("test_stale_session_reaper", "real_tmux_socket"),
            ("conftest", "_isolate_tmux_default_server"),
        ]
    ],
)
def test_given_a_remote_session_when_pytest_ends_then_its_entire_tree_and_socket_are_gone(
    tmp_path, stand_in_server, fixture_module, fixture_name, outcome
):
    ready = tmp_path / "ready.json"
    proceed = tmp_path / "proceed"
    inner = tmp_path / "test_inner.py"
    inner.write_text(
        textwrap.dedent(f"""
        import contextlib, json, os, time
        from pathlib import Path
        import psutil
        import pytest
        from test_session_recovery_shell import _RemoteSession
        from {fixture_module} import {fixture_name} as tmux_socket

        @pytest.mark.real_tmux
        def test_remote(tmux_socket, tmp_path):
            tmux_socket = str(getattr(tmux_socket, "socket_path", tmux_socket))
            if {fixture_module!r} == "conftest":
                tmux_socket = str(Path(tmux_socket) / f"tmux-{{os.getuid()}}" / "default")
                Path(tmux_socket).parent.mkdir()
            session = _RemoteSession(tmux_socket, tmp_path, "test-session", "/bin/bash", logged_in=True)
            session.wait_for_agent()
            import subprocess
            server = subprocess.run(
                ["tmux", "-S", tmux_socket, "display-message", "-p", "#{{pid}}"],
                capture_output=True, text=True, check=True,
            )
            root = psutil.Process(int(server.stdout))
            processes = [root, *root.children(recursive=True)]
            assert any("--ai-cli-heartbeat-ticker" in p.cmdline() for p in processes)
            watchers = []
            for child in psutil.Process().children():
                with contextlib.suppress(psutil.Error):
                    if any(arg.endswith("process_ownership.py") for arg in child.cmdline()):
                        watchers.append(child)
            # Publish atomically: the outer test reads the record as soon as the name exists.
            staged = Path({str(ready)!r} + ".tmp")
            staged.write_text(json.dumps({{
                "worker": os.getpid(), "socket": tmux_socket,
                "processes": [[p.pid, p.create_time()] for p in processes],
                "watchers": [[p.pid, p.create_time()] for p in watchers],
            }}))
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
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(Path(__file__).parent), str(Path.cwd() / "src")))}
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
        "-q",
        str(inner),
    ]
    if outcome.startswith("worker-"):
        command.extend(["-n", "1", "--max-worker-restart=0"])
    processes = []
    sock = None
    with (tmp_path / "output").open("w+") as output:
        runner = subprocess.Popen(command, env=env, stdout=output, stderr=subprocess.STDOUT)
        try:
            assert _wait(lambda: ready.exists() or runner.poll() is not None, _READY_WAIT)
            assert ready.exists(), "inner test did not reach its running agent"
            record = json.loads(ready.read_text())
            sock = Path(record["socket"])
            processes = _identified(record["processes"])
            watchers = _identified(record["watchers"])
            # A startup shell can exit between the snapshot and here (seen on macOS). The tmux
            # server, the first entry, must still be up; what remains is what cleanup must reap.
            processes = [p for p in processes if _alive(p)]
            assert processes and processes[0].pid == record["processes"][0][0]
            proceed.touch()
            if outcome not in {"pass", "fail"}:
                target = psutil.Process(record["worker"] if outcome.startswith("worker-") else runner.pid)
                assert Path(target.cwd()) == Path.cwd()
                target.send_signal(signal.SIGKILL if outcome.endswith("kill") else signal.SIGTERM)
            result = runner.wait(timeout=_WAIT)
            output.seek(0)
            assert result == 0 if outcome == "pass" else result != 0, output.read()
            assert _wait(lambda: not any(_alive(p) for p in processes)), (
                "pytest left its tmux process tree alive",
                {"survivors": _describe(processes), "watchers": _describe(watchers) or "exited"},
            )
            assert _wait(lambda: not sock.parent.exists()), "pytest left its private socket directory behind"
            sibling = stand_in_server / f"tmux-{os.getuid()}" / "default"
            assert (
                subprocess.run(["tmux", "-S", str(sibling), "has-session"], capture_output=True, check=False).returncode
                == 0
            )
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait(timeout=_WAIT)
            # Also bound the RED run: only identities captured from our private server.
            for process in reversed(processes):
                with contextlib.suppress(psutil.Error):
                    if _alive(process):
                        process.ppid()
                        process.cwd()
                        process.kill()
            if sock is not None and sock.exists():
                assert sock.is_socket()
                sock.unlink()
            if sock is not None and sock.parent.exists():
                assert not list(sock.parent.iterdir())
                sock.parent.rmdir()
