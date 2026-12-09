"""A real child process holding a session's launch lock, standing in for a launch in flight."""

from __future__ import annotations

import contextlib
import subprocess
import sys
from collections.abc import Iterator

from process_wait import process_wait_seconds

_HOLD = (
    "import sys, time\n"
    "from ai_cli import launch_lock\n"
    "launch_lock.acquire(sys.argv[1], timeout=0)\n"
    "print('held', flush=True)\n"
    "time.sleep(600)\n"
)


@contextlib.contextmanager
def launch_lock_held_by_child(session_id: str) -> Iterator[subprocess.Popen[str]]:
    """Start a child that takes ``session_id``'s launch lock; yield it once it holds the lock.

    The child is killed (not asked to exit) on the way out, and waited for, so only the
    kernel's release on process death can free the lock it held.
    """
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLD, session_id],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        line = child.stdout.readline()
        assert line.strip() == "held", (
            f"lock holder did not start: {line!r} {child.stderr.read() if child.stderr else ''}"
        )
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=process_wait_seconds())
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                stream.close()
