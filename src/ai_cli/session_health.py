"""Read-only health samples for a supervised session, and the trigger streaks built on them.

Observe only. Nothing here signals a process, injects a command or opens an environment
block, a command line or a transcript. Every reader returns ``None`` when it cannot read,
and an unreadable metric never asserts a trigger.
"""

from __future__ import annotations

import os
import socket
import statistics
import time
from dataclasses import dataclass
from pathlib import Path

KIB_PER_GIB = 1024 * 1024
PROC = Path("/proc")


@dataclass(frozen=True)
class TreeSample:
    rss_kib: int
    swap_kib: int
    ticks: int


def _status_kib(text: str, field: str) -> int | None:
    for line in text.splitlines():
        if line.startswith(f"{field}:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def _stat_ticks(text: str) -> int | None:
    """Sum utime, stime, cutime and cstime (stat fields 14 to 17).

    The command name is parenthesised and may hold spaces, so the split is after the last ")".
    A reaped child's time moves into its parent's cutime and cstime, so summing all four over the
    live tree never loses an exited child's ticks.
    """
    tail = text.rpartition(")")[2].split()
    if len(tail) < 15 or not all(field.isdigit() for field in tail[11:15]):
        return None
    return sum(int(field) for field in tail[11:15])


def sample_tree(pids: list[int], root: int, proc: Path = PROC) -> TreeSample | None:
    """Sum RSS, swap and CPU ticks over ``pids``. ``root`` must be readable, else ``None``.

    A child that exits between listing and reading is skipped: a tree changes under a sample.
    A kernel thread or a zombie carries no VmRSS and adds nothing.
    """
    rss = swap = ticks = 0
    root_seen = False
    for pid in pids:
        try:
            status = (proc / str(pid) / "status").read_text(encoding="ascii", errors="replace")
            stat = (proc / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
        except OSError:
            continue
        pid_rss = _status_kib(status, "VmRSS")
        pid_ticks = _stat_ticks(stat)
        if pid_rss is None or pid_ticks is None:
            if pid == root:
                return None
            continue
        rss += pid_rss
        swap += _status_kib(status, "VmSwap") or 0
        ticks += pid_ticks
        root_seen = root_seen or pid == root
    return TreeSample(rss, swap, ticks) if root_seen else None


def host_pressure(proc: Path = PROC) -> dict:
    """Memory pressure ``some avg10`` and the cumulative swap page counters; ``None`` when unreadable."""
    avg10: float | None = None
    try:
        for line in (proc / "pressure" / "memory").read_text(encoding="ascii").splitlines():
            if line.startswith("some "):
                fields = dict(part.split("=", 1) for part in line.split()[1:] if "=" in part)
                avg10 = float(fields["avg10"])
    except (OSError, KeyError, ValueError):
        avg10 = None
    pages: int | None = None
    try:
        counters = dict(
            line.split()[:2] for line in (proc / "vmstat").read_text(encoding="ascii").splitlines() if line.strip()
        )
        pages = int(counters["pswpin"]) + int(counters["pswpout"])
    except (OSError, KeyError, ValueError):
        pages = None
    return {"memory_some_avg10": avg10, "swap_pages": pages}


def connect_latency_ms(path: str | None, timeout: float = 5.0) -> float | None:
    """Time one passive connect to the messaging socket; ``None`` when there is no socket or it fails."""
    if not path or not isinstance(path, str):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(timeout)
            start = time.monotonic()
            probe.connect(path)
            return (time.monotonic() - start) * 1000
    except OSError:
        return None


LINUX_USER_HZ = 100


def clock_ticks_per_second() -> int:
    sysconf = getattr(os, "sysconf", None)
    if sysconf is None:
        return LINUX_USER_HZ
    try:
        return int(sysconf("SC_CLK_TCK"))
    except (ValueError, OSError):
        return LINUX_USER_HZ


def _advance_streak(state: dict, name: str, value: float | None, threshold: float, settings: dict) -> bool:
    """Hysteresis: assert after N samples at or above the threshold, clear at or below the ratio."""
    streak = state.setdefault("streak", {})
    asserted = state.setdefault("asserted", {})
    if threshold <= 0 or value is None:
        streak[name] = 0
        asserted[name] = False
        return False
    if value >= threshold:
        streak[name] = streak.get(name, 0) + 1
        if streak[name] >= settings["assert_samples"]:
            asserted[name] = True
    elif value <= threshold * settings["clear_ratio"]:
        streak[name] = 0
        asserted[name] = False
    elif not asserted.get(name):
        streak[name] = 0
    return bool(asserted.get(name))


def _transcript_grew(state: dict, size: int | None) -> bool | None:
    """Whether the transcript changed since the last sample; ``None`` when either size is unknown."""
    previous = state.get("transcript")
    state["transcript"] = size
    if size is None or previous is None:
        return None
    return size != previous


TRIGGER_METRICS = {
    "rss": ("tree",),
    "swap": ("tree",),
    "responsiveness": (),
    "wasted_cpu": ("tree", "transcript", "cpu_baseline"),
    "age": ("age", "tree", "transcript", "cpu_baseline"),
}


def unknown_metric_vetoes(result: dict) -> bool:
    """Whether an unknown metric blocks acting on this observation.

    An unknown metric vetoes only the asserted triggers that read it; age counts only with sustained
    wasted CPU, as it proposes nothing alone. With no trigger counted any unknown metric vetoes.
    ``metrics["unknown"]`` still lists every unknown metric for the log.
    """
    unknown = set(result["metrics"]["unknown"])
    asserted = {name for name, on in result["triggers"].items() if on is True}
    if "wasted_cpu" not in asserted:
        asserted.discard("age")
    if not asserted:
        return bool(unknown)
    return any(unknown.intersection(TRIGGER_METRICS.get(name, unknown)) for name in asserted)


def advance(
    state: dict,
    sample: TreeSample | None,
    *,
    age_seconds: float | None,
    latency_ms: float | None,
    now: float,
    settings: dict,
    ticks_per_second: int,
    generation: list | tuple | None = None,
    transcript_bytes: int | None = None,
) -> tuple[dict, dict]:
    """Fold one sample into ``state``; return ``(state, verdict)`` with metrics, triggers and ``would_recycle``.

    Wasted CPU is CPU above the session's own settled baseline while its transcript does not grow.
    The baseline is the median of its last ``idle_baseline_samples`` settled samples, so no absolute
    floor applies; a sample above baseline plus ``idle_margin_pct`` never enters it. Until a full
    baseline exists the session is unknown, never idle. Age proposes only together with sustained
    wasted CPU, which alone never proposes anything.
    A total that falls means a process left the tree without being reaped inside it and its ticks
    are gone: a new window starts rather than a negative rate or a stale baseline.
    State belongs to one ``generation`` (the agent's pid and start time): a different or unknown
    generation starts clean, and a missing sample or transcript size ends the run, so neither can
    bridge a streak.
    """
    wanted = None if generation is None else list(generation)
    if state.get("generation") != wanted:
        state = {"generation": wanted}
    cpu_pct: float | None = None
    previous = state.get("cpu")
    if sample is None:
        state.pop("idle_since", None)
        state["cpu"] = None
    else:
        if isinstance(previous, dict):
            elapsed = now - previous.get("at", now)
            moved = sample.ticks - previous.get("ticks", sample.ticks)
            if elapsed >= settings["sample_window_seconds"] and moved >= 0:
                cpu_pct = moved / ticks_per_second / elapsed * 100
            elif moved < 0:
                state["cpu"] = None
        if cpu_pct is not None or not isinstance(state.get("cpu"), dict):
            state["cpu"] = {"ticks": sample.ticks, "at": now}
    grew = _transcript_grew(state, transcript_bytes)
    baseline = state.setdefault("baseline", [])
    window = settings["idle_baseline_samples"]
    median = statistics.median(baseline[-window:]) if len(baseline) >= window else None
    if cpu_pct is None or grew is not False:
        state.pop("idle_since", None)
    elif median is None:
        state.pop("idle_since", None)
        baseline.append(round(cpu_pct, 2))
        del baseline[:-window]
    elif cpu_pct > median + settings["idle_margin_pct"]:
        state.setdefault("idle_since", now)
    else:
        state.pop("idle_since", None)
        baseline.append(round(cpu_pct, 2))
        del baseline[:-window]
    idle_for = now - state["idle_since"] if "idle_since" in state else 0.0
    wasted = settings["idle_cpu_window_seconds"] > 0 and idle_for >= settings["idle_cpu_window_seconds"]
    rss_gib = sample.rss_kib / KIB_PER_GIB if sample else None
    swap_gib = sample.swap_kib / KIB_PER_GIB if sample else None
    triggers = {
        "rss": _advance_streak(state, "rss", rss_gib, settings["rss_gib"], settings),
        "swap": _advance_streak(state, "swap", swap_gib, settings["swap_gib"], settings),
        "responsiveness": _advance_streak(
            state, "responsiveness", latency_ms, settings["connect_latency_ms"], settings
        ),
        "wasted_cpu": wasted,
        "age": bool(
            age_seconds is not None and settings["age_hours"] > 0 and age_seconds >= settings["age_hours"] * 3600
        ),
    }
    unknown = sorted(
        name
        for name, value in (
            ("tree", sample),
            ("age", age_seconds),
            ("transcript", transcript_bytes),
            ("cpu_baseline", median if sample is not None else 0),
        )
        if value is None
    )
    metrics = {
        "age_hours": None if age_seconds is None else round(age_seconds / 3600, 2),
        "rss_gib": None if rss_gib is None else round(rss_gib, 3),
        "swap_gib": None if swap_gib is None else round(swap_gib, 3),
        "cpu_pct": None if cpu_pct is None else round(cpu_pct, 2),
        "cpu_baseline_pct": None if median is None else round(median, 2),
        "connect_latency_ms": None if latency_ms is None else round(latency_ms, 1),
        "unknown": unknown,
    }
    proposed = triggers["rss"] or triggers["swap"] or triggers["responsiveness"] or (triggers["age"] and wasted)
    return state, {"metrics": metrics, "triggers": triggers, "would_recycle": bool(proposed)}
