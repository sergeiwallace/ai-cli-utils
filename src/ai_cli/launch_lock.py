"""One launch of a session at a time, from its worktree sync to its tmux handoff.

Two launchers of the same session used to run that whole stretch in parallel: both
synchronised the worktree and both ran ``tmux new-session``, and the loser's failure
cleanup removed files the winner's pane was running. The lock here is an OS file lock
held through an open handle, so the kernel drops it when the holding process exits or
is killed, and an ``exec`` closes it (Python opens files non-inheritable). A waiting
launch therefore never meets a stale lock, only a live holder or none.

The holder's pid sits in a separate file beside the lock, because Windows locks are
mandatory and a waiter could not read the locked file itself.
"""

from __future__ import annotations

import contextlib
import functools
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import ParamSpec, TypeVar

import portalocker

from . import config as _config

_P = ParamSpec("_P")
_R = TypeVar("_R")

_held: dict[str, portalocker.Lock] = {}


class LaunchLockTimeout(RuntimeError):
    """Another launch of the session held the lock for the whole wait."""


def lock_path(session_id: str) -> Path:
    return _config.get_xdg_state_home() / "launch-locks" / f"{session_id}.lock"


def _holder_path(session_id: str) -> Path:
    return lock_path(session_id).with_suffix(".holder")


def holder(session_id: str) -> str:
    """What the current holder recorded about itself, or "" when nothing readable is there."""
    try:
        return _holder_path(session_id).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _try_lock(path: Path, timeout: float) -> portalocker.Lock:
    lock = portalocker.Lock(str(path), mode="a", timeout=timeout, fail_when_locked=False)
    lock.acquire()
    return lock


def acquire(session_id: str, *, timeout: float, on_wait: Callable[[str], None] | None = None) -> None:
    """Hold ``session_id``'s launch lock until :func:`release`, waiting at most ``timeout`` seconds.

    ``on_wait`` is called once, with the holder's record, when another launch holds it.
    Raises :class:`LaunchLockTimeout` naming the session and holder when the wait runs out.
    """
    if session_id in _held:
        return
    path = lock_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock = _try_lock(path, 0)
    except portalocker.exceptions.LockException:
        if on_wait is not None:
            on_wait(holder(session_id))
        try:
            lock = _try_lock(path, timeout)
        except portalocker.exceptions.LockException as exc:
            found = holder(session_id)
            raise LaunchLockTimeout(
                f"another launch of {session_id} ({found or 'holder not recorded'}) still holds {path} "
                f"after {timeout:g}s; nothing was synchronised or started. Retry once it finishes, or raise "
                "[session] launch_lock_timeout_seconds in config.toml."
            ) from exc
    _held[session_id] = lock
    with contextlib.suppress(OSError):
        _holder_path(session_id).write_text(
            f"pid {os.getpid()}, launching since {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n",
            encoding="utf-8",
        )


def release() -> None:
    """Drop every launch lock this process holds; a no-op when it holds none."""
    while _held:
        _, lock = _held.popitem()
        with contextlib.suppress(Exception):
            lock.release()


def released_on_return(func: Callable[_P, _R]) -> Callable[_P, _R]:
    """Run ``func`` and release whatever launch lock it took, on every way out of it."""

    @functools.wraps(func)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return func(*args, **kwargs)
        finally:
            release()

    return wrapper
