"""A pane resized too small for an agent's renderer never ends the session.

An agent whose renderer cannot draw in a very narrow pane exits. The supervisor used to restart it
into that same pane at once, where it exited again within the quick-exit window, so the supervisor
stopped the session and tmux ended it: the attached client was disconnected. The launcher now
holds an agent start until the terminal is big enough again, keeps an intentional stop an
intentional stop, and the launch log names which kind of exit happened.

These tests run the generated script on a real pseudo-terminal with the `test_reload_progress`
harness: the supervisor, its child bodies and `ai internal emit` are real, `claude` is a stand-in
whose renderer fails below 20 columns, and the pane is resized the way tmux resizes it, on the
terminal itself, so the kernel delivers SIGWINCH to the foreground group.
"""

from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip("POSIX-only: the session supervisor is a POSIX shell script on a pty", allow_module_level=True)

import fcntl
import os
import shutil
import struct
import termios
import time
from pathlib import Path

from process_wait import scaled
from test_reload_progress import SESSION, Session, session_factory  # noqa: F401  (the fixture)

pytestmark = pytest.mark.real_pty

ROWS, WIDE, NARROW = 24, 100, 1
HOLD_TEXT = b"Waiting to start the agent"

_NARROW_RENDERER_AGENT = """#!@PYTHON@
import os, signal, sys, time
with open(@STARTED@, "a") as log:
    log.write(f"{os.getpid()}\\n")
def columns():
    return os.get_terminal_size(0).columns
def redraw(*_):
    if columns() < 20:
        sys.exit(1)
signal.signal(signal.SIGWINCH, redraw)
redraw()
print(f"agent drawing at {columns()} columns", flush=True)
while True:
    time.sleep(1)
"""


def _narrow_renderer(original):
    """Stand-ins whose agent exits as a renderer that cannot draw does, below 20 columns.

    It exits at start or on the resize that makes the terminal that narrow; in a wide terminal it
    runs until it is stopped.
    """

    def fakes(bin_dir, *args):
        original(bin_dir, *args)
        agent = bin_dir / "claude"
        started = repr(str(bin_dir.parent / "agent-started"))
        agent.write_text(_NARROW_RENDERER_AGENT.replace("@PYTHON@", sys.executable).replace("@STARTED@", started))
        agent.chmod(0o755)

    return staticmethod(fakes)


def _resize(session: Session, columns: int) -> None:
    fcntl.ioctl(session._master, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, columns, 0, 0))


def _wait_for(session: Session, condition, what: str) -> None:
    deadline = time.monotonic() + scaled(60)
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.1)
    pytest.fail(f"timed out waiting for {what}; ended={session.process.poll()} screen: {session.rows()}")


def _held(session: Session) -> bool:
    return HOLD_TEXT in session.received or session.process.poll() is not None


@pytest.fixture
def launch_log(tmp_path) -> Path:
    path = tmp_path / "state" / "ai-cli-utils" / "launch-logs" / "test-session.log"
    path.parent.mkdir(parents=True)
    path.touch()
    return path


def test_given_an_agent_whose_renderer_fails_when_the_pane_is_narrowed_then_the_session_waits_and_resumes_once_widened(
    session_factory,  # noqa: F811
    monkeypatch,
    launch_log,
):
    """The first agent runs longer than the quick-exit window, so its exit is a healthy run's."""
    monkeypatch.setattr(Session, "_fakes", _narrow_renderer(Session._fakes))
    session = session_factory(reload_on=(), launch_log=launch_log)
    session.wait_for_agents(1)
    time.sleep(4)

    _resize(session, NARROW)
    _wait_for(session, lambda: _held(session), "the narrowed session to hold or end")

    assert session.process.poll() is None, f"a narrowed pane ended the session; screen: {session.rows()}"
    assert len(session.agents()) == 1, "no agent may be started into a terminal too small to draw in"
    log = launch_log.read_text(encoding="utf-8")
    assert "agent exited with status 1" in log
    assert "cause: renderer loss" in log, log

    _resize(session, WIDE)
    session.wait_for_agents(2)
    assert session.process.poll() is None
    assert b"agent drawing at 100 columns" in session.received


def test_given_a_held_start_when_the_operator_stops_the_session_then_it_ends_without_starting_an_agent(
    session_factory,  # noqa: F811
    monkeypatch,
):
    """The stop is the operator's double Ctrl+C, typed at the terminal as the pane delivers it.

    A press that lands while the shell still runs the first press's trap is dropped, so the
    operator presses again until the stop is recorded, as at a real terminal.
    """
    monkeypatch.setattr(Session, "_fakes", _narrow_renderer(Session._fakes))
    session = session_factory(reload_on=())
    session.wait_for_agents(1)
    time.sleep(4)
    _resize(session, NARROW)
    _wait_for(session, lambda: _held(session), "the narrowed session to hold or end")
    assert session.process.poll() is None, f"a narrowed pane ended the session; screen: {session.rows()}"

    state = session.tmp_path / "state" / "ai-cli-utils"
    window, stop = state / f"session-int-escape-{SESSION}", state / f"session-int-exit-{SESSION}"
    os.write(session._master, b"\x03")
    _wait_for(session, lambda: window.exists() and window.read_text().strip().isdigit(), "the first press's window")
    deadline = time.monotonic() + scaled(60)
    while not stop.exists() and session.process.poll() is None and time.monotonic() < deadline:
        os.write(session._master, b"\x03")
        time.sleep(0.5)

    assert session.wait_for_exit() == 0
    assert len(session.agents()) == 1, "an intentional stop must never start the agent again"
    assert b"Returning to the calling shell." in session.received


def test_given_a_clock_read_that_fails_when_the_agent_exits_then_the_run_is_not_taken_for_a_failed_start(
    session_factory,  # noqa: F811
    monkeypatch,
    launch_log,
):
    """A forked `date` that returns nothing made a healthy run read as -<epoch> seconds.

    The supervisor then took that run for a start that exited too quickly and ended the session.
    """
    real_date = shutil.which("date")
    assert real_date
    original = Session._fakes

    def fakes(bin_dir, *args):
        original(bin_dir, *args)
        broken = bin_dir.parent / "clock-broken"
        date = bin_dir / "date"
        date.write_text(f'#!/bin/sh\n[ -e {str(broken)!r} ] && exit 1\nexec {real_date!r} "$@"\n')
        date.chmod(0o755)
        agent = bin_dir / "claude"
        agent.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\n"
            f"started = {str(bin_dir.parent / 'agent-started')!r}\n"
            "with open(started, 'a') as log:\n"
            "    log.write(f'{os.getpid()}\\n')\n"
            "if len(open(started).read().split()) == 1:\n"
            "    time.sleep(4)\n"
            f"    open({str(broken)!r}, 'w').close()\n"
            "    sys.exit(1)\n"
            "time.sleep(600)\n"
        )
        agent.chmod(0o755)

    monkeypatch.setattr(Session, "_fakes", staticmethod(fakes))
    session = session_factory(reload_on=(), launch_log=launch_log)

    _wait_for(session, lambda: len(session.agents()) >= 2 or session.process.poll() is not None, "a restart or an end")

    assert b"exited too quickly" not in session.received, session.rows()
    assert len(session.agents()) == 2
    assert "agent exited with status 1 after -" not in launch_log.read_text(encoding="utf-8")
