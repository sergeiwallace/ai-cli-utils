"""Start this host's ``ai reconcile-names`` in the background, at most once an hour.

Each ``ai c`` launch calls :func:`start_background_reconcile`, so a session name whose
worktree and transcript were removed outside this tool is released without anyone
running ``ai release-name``. The launch never waits for it: the reconcile runs detached,
its output replacing ``<state>/name-reconcile-launch.log``, and the time it was started
is kept in ``<state>/name-reconcile-launch.json``. The reconcile tests absence with
``probe_absence``, the name registry's presence probe, as ``ai reconcile-names`` does.
A failure to start it is written to that log and to the ``ai_cli`` logger, never raised.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config as _config
from .atomic_file import replace_file

LOGGER = logging.getLogger(__name__)
INTERVAL_SECONDS = 3600
STAMP_FILENAME = "name-reconcile-launch.json"
LOG_FILENAME = "name-reconcile-launch.log"
WINDOWS_DETACHED = 0x08000000 | 0x00000200


def _last_started(stamp: Path) -> float | None:
    try:
        value = json.loads(stamp.read_text(encoding="utf-8")).get("started_at")
    except (OSError, ValueError, AttributeError):
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _record(stamp: Path, now: float) -> None:
    handle, staged = tempfile.mkstemp(dir=stamp.parent, prefix=f".{stamp.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump({"started_at": now}, out)
        replace_file(staged, stamp)
    finally:
        Path(staged).unlink(missing_ok=True)


def _spawn(argv: list[str], log: Path) -> None:
    with log.open("wb") as out:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=WINDOWS_DETACHED if sys.platform == "win32" else 0,
            start_new_session=sys.platform != "win32",
        )


def start_background_reconcile(*, now: float | None = None) -> bool:
    """Start the reconcile unless one was started within :data:`INTERVAL_SECONDS`; whether it started."""
    state = _config.get_xdg_state_home()
    log = state / LOG_FILENAME
    current = time.time() if now is None else now
    try:
        stamp = state / STAMP_FILENAME
        last = _last_started(stamp)
        if last is not None and 0 <= current - last < INTERVAL_SECONDS:
            return False
        state.mkdir(parents=True, exist_ok=True)
        _record(stamp, current)
        _spawn([sys.executable, "-m", "ai_cli.main", "reconcile-names"], log)
        return True
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        LOGGER.warning("the background name reconcile could not be started: %s", exc)
        with contextlib.suppress(OSError):
            log.write_text(f"the background name reconcile could not be started: {exc}\n", encoding="utf-8")
        return False
