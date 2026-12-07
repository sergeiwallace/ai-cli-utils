"""Sweep interrupt-test tmux directories whose pytest owner and watcher are both gone.

``process_ownership.watch_tmux_directory`` reaps a private tmux tree when its pytest worker
exits, even by SIGKILL, but only while its detached watcher survives. A run killed together
with that watcher (a cgroup or session-wide kill) left a tmux server and its pane tree alive
for about 22 hours. The watcher records the worker pid in ``owner.pid``; a later fixture start
calls :func:`sweep_interrupt_tmux_directories` to finish what a dead pair never did. A
directory is sweepable once it is ``INTERRUPT_TMUX_ORPHAN_AGE`` seconds old; ``OWNER_FILE`` is
the name ``watch_tmux_directory`` writes when it is given socket names.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path
from time import time

import psutil

INTERRUPT_TMUX_PREFIX = "interrupt-"
INTERRUPT_TMUX_SOCKETS = ("tmux.sock", "outer.sock")
INTERRUPT_TMUX_ORPHAN_AGE = 60 * 60
OWNER_FILE = "owner.pid"


def record_owner(directory: Path) -> None:
    """Record the pytest worker that owns a watched socket directory."""
    (directory / OWNER_FILE).write_text(str(os.getpid()), encoding="ascii")


def kill_tmux_sockets(directory: Path, tmux: str, socket_names: tuple[str, ...]) -> bool:
    """Ask the tmux servers behind the named sockets to exit; True when none could not be asked.

    A name that is not a plain socket in this directory (a symlink, a regular file) is never contacted.
    """
    stopped = True
    for name in socket_names:
        socket = directory / name
        try:
            if socket.is_socket() and not socket.is_symlink():
                subprocess.run([tmux, "-S", str(socket), "kill-server"], capture_output=True, check=False, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            stopped = False
    return stopped


def sweep_interrupt_tmux_directories(temp_root: Path) -> None:
    """Retire old interrupt socket directories whose recorded owners are gone.

    Left alone: a directory with a live owner, a young one, one with no readable owner
    record, a symlink, a directory owned by another user or writable by group or others,
    and anything not named ``interrupt-*``.
    """
    cutoff = time() - INTERRUPT_TMUX_ORPHAN_AGE
    for directory in temp_root.glob(f"{INTERRUPT_TMUX_PREFIX}*"):
        try:
            entry = directory.lstat()
            if (
                not stat.S_ISDIR(entry.st_mode)
                or entry.st_uid != os.getuid()
                or entry.st_mode & 0o022
                or entry.st_mtime >= cutoff
            ):
                continue
            owner_fd = os.open(directory / OWNER_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(owner_fd, "rb") as owner_file:
                if not stat.S_ISREG(os.fstat(owner_file.fileno()).st_mode):
                    continue
                recorded = owner_file.read(32).strip()
            if not recorded.isdigit() or not 0 < (owner := int(recorded)) < 2**31 or psutil.pid_exists(owner):
                continue
            if not os.path.samestat(entry, directory.lstat()):
                continue
            stopped = kill_tmux_sockets(directory, shutil.which("tmux") or "tmux", INTERRUPT_TMUX_SOCKETS)
            if stopped and os.path.samestat(entry, directory.lstat()):
                shutil.rmtree(directory)
        except OSError:
            continue
