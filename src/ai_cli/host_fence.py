"""Boot-scoped launch admission and census in the local session registry."""

import getpass
import os
import time
from dataclasses import asdict

from . import session_registry as registry
from .process_probe import probe_for

_FENCE = "host_fence"
_RESERVATIONS = "launch_reservations"


def _boot() -> str:
    boot = registry.current_boot_id()
    if not boot:
        raise ValueError("cannot establish the current boot ID")
    return boot


def _holder(fence: dict) -> str:
    return f"host fence held by {fence['holder']} (request {fence['request_id']})"


def refusal(doc: dict, authorization: str = "") -> str | None:
    fence = doc.get(_FENCE)
    if authorization != "explicit" and fence and fence["boot_id"] == _boot():
        return _holder(fence)
    return None


def take(request_id: str) -> None:
    if not request_id.strip():
        raise ValueError("request ID must not be empty")

    def change(doc):
        if fence := doc.get(_FENCE):
            if fence["request_id"] != request_id:
                raise ValueError(_holder(fence))
            return False
        doc[_FENCE] = {
            "request_id": request_id,
            "boot_id": _boot(),
            "taken_at": registry._now(),
            "holder": getpass.getuser(),
            "taken_ns": time.monotonic_ns(),
        }
        return True

    registry._mutate(change, dirty=False, timeout=2)


def release(request_id: str) -> None:
    def change(doc):
        if not (fence := doc.get(_FENCE)):
            return False
        if fence["request_id"] != request_id:
            raise ValueError(_holder(fence))
        del doc[_FENCE]
        return True

    registry._mutate(change, dirty=False, timeout=2)


def _live_reservations(doc: dict, boot: str) -> list[dict]:
    """Keep reservations whose launcher cannot be proved gone."""
    probe = probe_for()
    live = []
    for row in doc.get(_RESERVATIONS, []):
        pid = row["pid"]
        if row["boot_id"] != boot or probe.has_ended(pid):
            continue
        current = probe.capture_identity(pid)
        if current and row.get("identity") and asdict(current) != row["identity"]:
            continue
        live.append(row)
    return live


def reserve(doc: dict, name: str) -> bool:
    """Record admission under the same lock as take, until registration or launcher death."""
    boot = registry.current_boot_id()
    if not boot:
        return False
    pid = os.getpid()
    identity = probe_for().capture_identity(pid)
    doc[_RESERVATIONS] = [row for row in _live_reservations(doc, boot) if (row["name"], row["pid"]) != (name, pid)]
    doc[_RESERVATIONS].append(
        {
            "name": name,
            "boot_id": boot,
            "pid": pid,
            "identity": asdict(identity) if identity else None,
            "admitted_ns": time.monotonic_ns(),
        }
    )
    return True


def settle(doc: dict, name: str) -> None:
    """Clear the reservation in the same write that registers this launch."""
    if _RESERVATIONS in doc:
        remaining = [row for row in doc[_RESERVATIONS] if (row["name"], row["pid"]) != (name, os.getpid())]
        if remaining:
            doc[_RESERVATIONS] = remaining
        else:
            del doc[_RESERVATIONS]


def status() -> dict:
    doc = registry.load_registry()
    if not (fence := doc.get(_FENCE)):
        return {
            "state": "none",
            "holder": None,
            "request_id": None,
            "boot_id": None,
            "taken_at": None,
            "reservations": [],
        }
    boot = _boot()
    current = fence["boot_id"] == boot
    reservations = _live_reservations(doc, boot) if current else []
    return {
        "state": "held" if current else "stale-boot",
        **{key: fence[key] for key in ("holder", "request_id", "boot_id", "taken_at")},
        "reservations": [
            {"name": row["name"], "pid": row["pid"], "identity": row.get("identity")}
            for row in reservations
            if row["admitted_ns"] <= fence["taken_ns"]
        ],
    }
