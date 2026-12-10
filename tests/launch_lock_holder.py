"""A real child process holding a session's launch lock, standing in for a launch in flight."""

from __future__ import annotations

import contextlib
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass

from process_ownership import spawn_owned
from process_wait import process_wait_seconds

_HOLD = (
    "import os, sys, time\n"
    "from ai_cli import launch_lock\n"
    "launch_lock.acquire(sys.argv[1], timeout=0)\n"
    "print('held', os.getpid(), flush=True)\n"
    "time.sleep(600)\n"
)


@dataclass
class LockHolder:
    process: subprocess.Popen[str]
    pid: int

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(timeout=process_wait_seconds())


@contextlib.contextmanager
def launch_lock_held_by_child(session_id: str) -> Iterator[LockHolder]:
    """Start a child that takes ``session_id``'s launch lock; yield it once it holds the lock.

    ``pid`` is the interpreter that holds the lock, as it reported itself. On Windows a venv's
    python.exe is a launcher that runs the interpreter as its own child, so ``Popen.pid`` names
    the launcher, not the holder.

    The child is killed (not asked to exit) on the way out, and waited for, so only the
    kernel's release on process death can free the lock it held.
    """
    child = spawn_owned(
        [sys.executable, "-c", _HOLD, session_id],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        word, _, pid = child.stdout.readline().strip().partition(" ")
        assert word == "held" and pid.isdigit(), (
            f"lock holder did not start: {word!r} {child.stderr.read() if child.stderr else ''}"
        )
        yield LockHolder(child, int(pid))
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=process_wait_seconds())
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                stream.close()
