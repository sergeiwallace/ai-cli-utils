"""Host-wide pacing for acting health recycles.

One JSON ledger under one OS lock records every recycle this host started in the last hour, so
evaluators running in different panes cannot start more than ``max_concurrent`` at once, closer
together than ``min_gap_seconds``, or more often than ``max_per_hour``. A reservation is made
before the restart path runs and released afterwards: kept when the session was signalled,
dropped when a gate refused first, so a refusal never spends the hourly budget.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import portalocker

HOUR_SECONDS = 3600.0
STALE_IN_FLIGHT_SECONDS = 3600.0
LOCK_TIMEOUT_SECONDS = 10


def _ledger(root: Path) -> Path:
    return root / "health-host.json"


@contextlib.contextmanager
def _locked(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with portalocker.Lock(root / "health-host.lock", mode="a", timeout=LOCK_TIMEOUT_SECONDS):
        yield


def _read(root: Path, now: float) -> list[dict]:
    """The live entries; a ledger that is present but unreadable raises ``ValueError``."""
    try:
        text = _ledger(root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    try:
        entries = json.loads(text)["actions"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("unreadable health pacing ledger") from exc
    if not isinstance(entries, list):
        raise ValueError("unreadable health pacing ledger")
    live = []
    for entry in entries:
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("session"), str)
            and isinstance(entry.get("at"), (int, float))
            and isinstance(entry.get("done"), bool)
        ):
            raise ValueError("unreadable health pacing ledger")
        age = now - entry["at"]
        if age < HOUR_SECONDS and (entry["done"] or age < STALE_IN_FLIGHT_SECONDS):
            live.append(entry)
    return live


def _write(root: Path, entries: list[dict]) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=root, prefix=".health-host-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"actions": entries}, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        Path(temporary).replace(_ledger(root))
    finally:
        Path(temporary).unlink(missing_ok=True)


def reserve(root: Path, session: str, health: dict, now: float) -> str | None:
    """Record one in-flight recycle, or return the refusal reason that stops it.

    Reasons: ``stagger-concurrent``, ``stagger-gap``, ``rate-limit``, ``stagger-unavailable``.
    """
    try:
        with _locked(root):
            entries = _read(root, now)
            if sum(not entry["done"] for entry in entries) >= health["max_concurrent"]:
                return "stagger-concurrent"
            if entries and now - max(entry["at"] for entry in entries) < health["min_gap_seconds"]:
                return "stagger-gap"
            if len(entries) >= health["max_per_hour"]:
                return "rate-limit"
            _write(root, [*entries, {"session": session, "at": now, "done": False}])
    except (OSError, ValueError, portalocker.LockException):
        return "stagger-unavailable"
    return None


def release(root: Path, session: str, reserved_at: float, *, acted: bool) -> None:
    """Finish a reservation: keep it as a completed recycle, or drop it when nothing was signalled."""
    with contextlib.suppress(OSError, ValueError, portalocker.LockException), _locked(root):
        now = max(reserved_at, 0.0)
        entries = _read(root, now)
        kept = []
        for entry in entries:
            if entry["session"] == session and entry["at"] == reserved_at:
                if acted:
                    kept.append({**entry, "done": True})
            else:
                kept.append(entry)
        _write(root, kept)
