"""Replace a state file that another process may be reading."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

RETRY_SECONDS = 1.0
_FIRST_WAIT = 0.005
_MAX_WAIT = 0.1


def replace_file(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """Move ``src`` over ``dst`` atomically, as ``Path.replace`` does.

    Windows refuses the replace with ``PermissionError`` while any process holds ``dst`` open, and
    the package's readers open state files without a lock. On ``win32`` that error is retried with
    growing waits for at most ``RETRY_SECONDS`` in total, then the last one is raised with ``src``
    still in place. Every other platform makes exactly one ``Path.replace`` call.
    """
    source = Path(src)
    if sys.platform != "win32":
        source.replace(dst)
        return
    deadline = time.monotonic() + RETRY_SECONDS
    wait = _FIRST_WAIT
    while True:
        try:
            source.replace(dst)
            return
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(wait, remaining))
            wait = min(wait * 2, _MAX_WAIT)
