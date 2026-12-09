"""Replace a state file that another process may be reading."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

RETRY_SECONDS = 1.0
_FIRST_WAIT = 0.005
_MAX_WAIT = 0.1


def write_private(path: str | os.PathLike[str], data: bytes) -> None:
    """Create or truncate ``path`` holding ``data``, readable and writable by its owner only.

    The file is opened with mode ``0o600`` (refusing a symlink where ``O_NOFOLLOW`` exists) and
    then set to ``0o600`` with ``fchmod`` where the platform has it, so neither the umask nor the
    mode of a file already at ``path`` decides who can write it.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as stream:
        if hasattr(os, "fchmod"):
            os.fchmod(stream.fileno(), 0o600)
        stream.write(data)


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
