"""Antigravity (agy) quota ingestion, freshness tracking, NATS sync, and statusline rendering.

Antigravity pipes a JSON state object on stdin to its configured ``statusLine`` command.
When the user runs on a subscription plan, the payload includes a ``quota`` map keyed by
bucket ID (for example ``gemini-weekly`` or five-hour buckets) with ``remaining_fraction``
or ``remaining_amount``, ``reset_time``, ``reset_in_seconds``, and optional ``disabled``.

This module ingests those readings into an atomic local state file
(``$XDG_STATE_HOME/ai-cli-utils/agy-quota.json`` by default), preserves ``unknown`` whenever a
route is absent, disabled, stale, expired, or incomparable (such as ``remaining_amount``
without ``remaining_fraction``), publishes fresh snapshots to NATS for cross-machine
consumers, and renders compact statusline output for both Antigravity and Claude Code.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import uuid as _uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import output as _out
from . import quota as _quota
from .atomic_file import replace_file
from .output import Untagged
from .planned_reset import (
    STANDARD_BUDGET,
    ResetSchedule,
    WeeklyBudget,
    auto_plan_codex,
    load_reset_schedule,
)

_RESET = _quota._STATUSLINE_RESET
_DIM = _quota._STATUSLINE_DIM
_BOLD = _quota._STATUSLINE_BOLD
_GREEN = _quota._STATUSLINE_GREEN
_YELLOW = _quota._STATUSLINE_YELLOW
_RED = _quota._STATUSLINE_RED
_CYAN = _quota._STATUSLINE_CYAN
_MAGENTA = _quota._STATUSLINE_MAGENTA
_GOOGLE_BLUE = _quota._STATUSLINE_GOOGLE_BLUE
_BOLD_YELLOW = _quota._STATUSLINE_BOLD_YELLOW
_DIM_ITALIC = _quota._STATUSLINE_DIM_ITALIC
_ANTHROPIC_ORANGE = _quota.CLAUDE_WEEKLY_QUOTA.identity_color
_OPENAI_TEAL = _quota.CODEX_WEEKLY_QUOTA.identity_color

_AGY_QUOTA_STATE_FILENAME = "agy-quota.json"
_AGY_QUOTA_MAX_AGE_SECONDS_DEFAULT = 1800
_AGY_PUBLISH_THROTTLE_SECONDS = 60
_CODEX_CACHE_MAX_AGE_SECONDS = 900
_CLAUDE_CACHE_MAX_AGE_SECONDS = 900
_INBOX_MONITOR_MAX_AGE_SECONDS = 180
_BANKED_RESETS_MAX_AGE_SECONDS = 900
_SPEND_CACHE_MAX_AGE_SECONDS = 900
_CACHE_HIT_MAX_AGE_SECONDS = 600
_FIVE_HOUR_SECONDS = 5 * 60 * 60
_WEEKLY_SECONDS = 7 * 24 * 60 * 60

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_STORAGE_ALERT_RE = re.compile(r"^[A-Za-z0-9_./%:;,() -]+$")
_MODEL_GEN_PREFIX_RE = re.compile(r"^(?:gemini[\s-]+\d+(?:\.\d+)?|g\d+)[\s-]+", re.IGNORECASE)
_MODEL_PAREN_EFFORT_RE = re.compile(
    r"\s*\((low|med|medium|high|xhigh|extra[\s_-]?high|minimal|min|max)\)\s*$",
    re.IGNORECASE,
)
_MODEL_SUFFIX_EFFORT_RE = re.compile(
    r"[\s-]+(low|med|medium|high|xhigh|extra[\s_-]?high|minimal)\s*$",
    re.IGNORECASE,
)
_PLAIN_CCWK_RE = re.compile(r"^ccWk\s+(\d+)%(.*)$")
_PLAIN_CCWK_PACE_RE = re.compile(r"^ccWk\s+(\d+)%\s+([↑↓→])\s+([+-]\d+)%(.*)$")
_LEGACY_RESET_ICON_RE = re.compile(r"🔄(?!\()")
_PLAIN_RESET_BOUND_RE = re.compile(r"^(\s+)\((\d+)%\)")
_EFFORT_ALIASES: dict[str, str] = {
    "low": "low",
    "med": "med",
    "medium": "med",
    "high": "high",
    "xhigh": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
    "extra high": "xhigh",
    "minimal": "min",
    "min": "min",
    "max": "max",
}
_DEFAULT_TIPS: tuple[str, ...] = (
    "/compact to free context",
    "/model to switch models",
    "/clear resets context",
    "Esc interrupts agent",
    "Ctrl+R: search history",
)

DEFAULT_STATUSLINE_ORDER: tuple[str, ...] = (
    "clock",
    "model",
    "session",
    "context",
    "claude-weekly",
    "codex-weekly",
    "agy-weekly",
    "notifications",
    "banked-resets",
    "claude-five-hour",
    "codex-five-hour",
    "agy-five-hour",
    "claude-five-hour-reset",
    "claude-weekly-reset",
    "codex-five-hour-reset",
    "codex-weekly-reset",
    "agy-five-hour-reset",
    "agy-weekly-reset",
    "session-cost",
    "day-cost",
    "week-cost",
    "cache-hit",
    "tip",
)

DEFAULT_AGY_CLIENT_CONFIG: dict[str, bool] = {
    "show_session": True,
    "show_project": False,
    "show_worktree_icon": False,
    "show_plan_tier": False,
    "strip_model_generation_prefix": True,
    "show_model_effort": True,
    "show_tip": False,
}

_STATUSLINE_PATH_ENV_MAP: dict[str, str] = {
    "inbox_monitor_dir": "AI_STATUSLINE_INBOX_MONITOR_DIR",
    "agent_mail_sessions_dir": "AI_STATUSLINE_AGENT_MAIL_SESSIONS_DIR",
    "storage_alert_file": "AI_STATUSLINE_STORAGE_ALERT_FILE",
    "banked_resets_cache": "AI_STATUSLINE_BANKED_RESETS_CACHE",
    "footer_cache": "AI_STATUSLINE_FOOTER_CACHE",
    "claude_weekly_cache": "AI_STATUSLINE_CLAUDE_WEEKLY_CACHE",
    "claude_quota_state_file": "AI_STATUSLINE_CLAUDE_QUOTA_STATE_FILE",
    "codex_weekly_cache": "AI_STATUSLINE_CODEX_WEEKLY_CACHE",
    "claude_reset_schedule": "AI_STATUSLINE_CLAUDE_RESET_SCHEDULE",
    "codex_reset_schedule": "AI_STATUSLINE_CODEX_RESET_SCHEDULE",
    "agy_reset_schedule": "AI_STATUSLINE_AGY_RESET_SCHEDULE",
    "api_spend_dir": "AI_STATUSLINE_API_SPEND_DIR",
    "api_spend_file": "AI_STATUSLINE_API_SPEND_FILE",
    "cache_hit_file": "AI_STATUSLINE_CACHE_HIT_FILE",
    "tip_file": "AI_STATUSLINE_TIP_FILE",
}


def default_agy_quota_state_path() -> Path:
    """Return the default XDG state path for Antigravity quota readings."""
    from .config import get_xdg_state_home

    return get_xdg_state_home() / _AGY_QUOTA_STATE_FILENAME


def agy_quota_settings() -> tuple[Path, float]:
    """Return ``(state_file_path, max_age_seconds)`` from ``[quota]`` in ``config.toml``."""
    try:
        from .config import load_config

        section = load_config().get("quota", {})
    except Exception:
        section = {}
    if not isinstance(section, dict):
        section = {}
    raw_path = section.get("agy_state_file")
    if isinstance(raw_path, str) and raw_path.strip():
        path = Path(raw_path.strip()).expanduser()
    else:
        path = default_agy_quota_state_path()
    try:
        max_age = float(section.get("max_age_seconds", _AGY_QUOTA_MAX_AGE_SECONDS_DEFAULT))
    except (TypeError, ValueError):
        max_age = float(_AGY_QUOTA_MAX_AGE_SECONDS_DEFAULT)
    return path, max_age


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) else None


def _parse_iso_epoch(raw: Any) -> tuple[str | None, float | None]:
    if not isinstance(raw, str) or not raw.strip():
        return None, None
    text = raw.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    dt_utc = dt.astimezone(UTC)
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), dt_utc.timestamp()


def _classify_window(
    bucket_id: str, reset_in_seconds: float | None, reset_epoch: float | None, now_ts: float
) -> tuple[str, int]:
    lower = bucket_id.lower()
    if any(token in lower for token in ("week", "7d", "weekly", "seven_day")):
        return "seven_day", _WEEKLY_SECONDS
    if any(token in lower for token in ("5h", "five", "hour", "session", "short")):
        return "five_hour", _FIVE_HOUR_SECONDS
    remaining = reset_in_seconds
    if remaining is None and reset_epoch is not None:
        remaining = reset_epoch - now_ts
    if remaining is not None and remaining > 24 * 3600:
        return "seven_day", _WEEKLY_SECONDS
    if remaining is not None and remaining > 0:
        return "five_hour", _FIVE_HOUR_SECONDS
    return "other", _WEEKLY_SECONDS


def parse_statusline_payload(payload: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any] | None:
    """Extract normalized, non-PII Antigravity quota readings from a statusLine JSON payload.

    Returns ``None`` when the payload carries no usable ``quota`` mapping. Buckets with
    ``disabled=True`` or incomparable ``remaining_amount`` (without ``remaining_fraction``)
    are preserved with ``comparable=False`` so downstream consumers treat them as ``unknown``.
    """
    if not isinstance(payload, dict):
        return None
    raw_quota = payload.get("quota")
    if not isinstance(raw_quota, dict) or not raw_quota:
        return None

    observed_dt = (now or datetime.now(UTC)).astimezone(UTC)
    observed_iso = observed_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = observed_dt.timestamp()

    buckets: dict[str, dict[str, Any]] = {}
    for bucket_id, raw_bucket in raw_quota.items():
        if not isinstance(bucket_id, str) or not bucket_id.strip() or not isinstance(raw_bucket, dict):
            continue
        disabled = bool(raw_bucket.get("disabled", False))
        reset_at, reset_epoch = _parse_iso_epoch(raw_bucket.get("reset_time"))
        reset_in = _finite_number(raw_bucket.get("reset_in_seconds"))
        if reset_epoch is None and reset_in is not None and reset_in >= 0:
            reset_dt = observed_dt + timedelta(seconds=reset_in)
            reset_at = reset_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            reset_epoch = reset_dt.timestamp()

        window_kind, window_seconds = _classify_window(bucket_id, reset_in, reset_epoch, now_ts)
        rem_frac = _finite_number(raw_bucket.get("remaining_fraction"))
        rem_amount = _finite_number(raw_bucket.get("remaining_amount"))

        if disabled:
            buckets[bucket_id] = {
                "bucket_id": bucket_id,
                "disabled": True,
                "comparable": False,
                "window_kind": window_kind,
                "window_seconds": window_seconds,
                "remaining_fraction": None,
                "used_percent": None,
                "remaining_amount": rem_amount,
                "reset_at": reset_at,
                "reset_epoch": reset_epoch,
                "updated_at": observed_iso,
            }
            continue

        if rem_frac is not None and 0.0 <= rem_frac <= 1.0:
            used_pct = round(max(0.0, min(100.0, (1.0 - rem_frac) * 100.0)), 2)
            buckets[bucket_id] = {
                "bucket_id": bucket_id,
                "disabled": False,
                "comparable": True,
                "window_kind": window_kind,
                "window_seconds": window_seconds,
                "remaining_fraction": round(rem_frac, 6),
                "used_percent": used_pct,
                "remaining_amount": rem_amount,
                "reset_at": reset_at,
                "reset_epoch": reset_epoch,
                "updated_at": observed_iso,
            }
        else:
            # Preserve incomparable or malformed bucket measurements explicitly as unknown.
            buckets[bucket_id] = {
                "bucket_id": bucket_id,
                "disabled": False,
                "comparable": False,
                "window_kind": window_kind,
                "window_seconds": window_seconds,
                "remaining_fraction": None,
                "used_percent": None,
                "remaining_amount": rem_amount,
                "reset_at": reset_at,
                "reset_epoch": reset_epoch,
                "updated_at": observed_iso,
            }

    if not buckets:
        return None

    model = payload.get("model")
    model_id: str | None = None
    model_display: str | None = None
    if isinstance(model, dict):
        raw_id = model.get("id")
        raw_display = model.get("display_name")
        model_id = raw_id if isinstance(raw_id, str) and raw_id else None
        model_display = raw_display if isinstance(raw_display, str) and raw_display else None
    elif isinstance(model, str) and model:
        model_id = model
        model_display = model

    plan_tier = payload.get("plan_tier")
    version = payload.get("version")

    return {
        "schema_version": 1,
        "provider": "agy",
        "source": "agy_statusline",
        "plan_tier": plan_tier if isinstance(plan_tier, str) and plan_tier else None,
        "model_id": model_id,
        "model_display": model_display,
        "client_version": version if isinstance(version, str) and version else None,
        "updated_at": observed_iso,
        "buckets": buckets,
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
            fh.write("\n")
        replace_file(Path(tmp_name), path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _read_raw_state(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def record_agy_statusline_payload(
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
) -> dict[str, Any] | None:
    """Parse and atomically persist an Antigravity statusLine quota payload.

    Unmentioned prior buckets retain their original ``updated_at`` timestamps so an old
    bucket reading is never relabeled fresh.
    """
    parsed = parse_statusline_payload(payload, now=now)
    if parsed is None:
        return None
    target = state_path or agy_quota_settings()[0]
    existing = _read_raw_state(target)
    merged_buckets: dict[str, Any] = {}
    if existing and isinstance(existing.get("buckets"), dict):
        for key, value in existing["buckets"].items():
            if isinstance(key, str) and isinstance(value, dict):
                merged_buckets[key] = value
    merged_buckets.update(parsed["buckets"])
    merged = {
        **parsed,
        "plan_tier": parsed["plan_tier"] or (existing.get("plan_tier") if existing else None),
        "buckets": merged_buckets,
    }
    _atomic_write_json(target, merged)
    return merged


def _evaluate_bucket(bucket: dict[str, Any], now_ts: float, max_age: float) -> dict[str, Any]:
    bucket_id = str(bucket.get("bucket_id", ""))
    disabled = bool(bucket.get("disabled", False))
    comparable = bool(bucket.get("comparable", False))
    used_pct = _finite_number(bucket.get("used_percent"))
    rem_frac = _finite_number(bucket.get("remaining_fraction"))
    reset_at, reset_epoch = _parse_iso_epoch(bucket.get("reset_at"))
    if reset_epoch is None:
        reset_epoch = _finite_number(bucket.get("reset_epoch"))
    updated_at, updated_epoch = _parse_iso_epoch(bucket.get("updated_at"))
    window_kind = str(bucket.get("window_kind", "other"))
    window_seconds_raw = _finite_number(bucket.get("window_seconds"))
    window_seconds = int(window_seconds_raw) if window_seconds_raw and window_seconds_raw > 0 else _WEEKLY_SECONDS

    status = "unknown"
    reason = ""
    if disabled:
        status = "unknown"
        reason = "bucket disabled"
    elif not comparable or used_pct is None or rem_frac is None or not (0.0 <= used_pct <= 100.0):
        status = "unknown"
        reason = "no comparable remaining_fraction"
    elif updated_epoch is None:
        status = "unknown"
        reason = "missing observation timestamp"
    elif reset_epoch is not None and reset_epoch < now_ts:
        status = "stale"
        reason = "reset time has passed"
    elif now_ts - updated_epoch > max_age:
        status = "stale"
        reason = "observation older than max_age_seconds"
    else:
        status = "ok"

    return {
        "bucket_id": bucket_id,
        "status": status,
        "reason": reason,
        "disabled": disabled,
        "comparable": comparable,
        "window_kind": window_kind,
        "window_seconds": window_seconds,
        "used_percent": used_pct if status != "unknown" else None,
        "remaining_fraction": rem_frac if status != "unknown" else None,
        "remaining_amount": _finite_number(bucket.get("remaining_amount")),
        "reset_at": reset_at,
        "reset_epoch": reset_epoch,
        "updated_at": updated_at,
    }


def _select_primary_bucket(buckets: dict[str, dict[str, Any]]) -> str | None:
    """Choose the primary bucket: prefer fresh seven-day, then fresh five-hour, then highest used."""
    ok_items = [item for item in buckets.values() if item["status"] == "ok"]
    candidates = ok_items or [item for item in buckets.values() if item["status"] == "stale"]
    if not candidates:
        return None
    rank = {"seven_day": 0, "five_hour": 1, "other": 2}
    candidates.sort(
        key=lambda item: (
            rank.get(item["window_kind"], 2),
            -(item["used_percent"] if item["used_percent"] is not None else -1.0),
            item["bucket_id"],
        )
    )
    return candidates[0]["bucket_id"]


def read_agy_quota_kv() -> dict[str, Any] | None:
    """Read the latest Antigravity quota state from the event bus key-value store (300ms cap)."""
    machine = os.environ.get("AI_HOST", "")
    kv_key = f"quota.agy.current.{machine}" if machine else "quota.agy.current"
    result: list[dict[str, Any] | None] = [None]

    def _read() -> None:
        import asyncio

        from .event_bus import NatsBus, open_bus

        try:
            from .config import load_config as _load_config

            cfg = _load_config()
            bus = open_bus(cfg)
        except Exception:
            return
        if isinstance(bus, NatsBus) and not cfg.get("messaging", {}).get("nats_servers"):
            return

        async def _read_kv() -> dict[str, Any] | None:
            loaded = await bus.kv_get("core_state", kv_key)
            if loaded is None and machine:
                loaded = await bus.kv_get("core_state", "quota.agy.current")
            return loaded

        async def _do() -> None:
            try:
                with contextlib.suppress(Exception):
                    loaded = await asyncio.wait_for(_read_kv(), timeout=0.45)
                    if isinstance(loaded, dict):
                        result[0] = loaded
            finally:
                with contextlib.suppress(Exception):
                    await bus.close()

        with contextlib.suppress(Exception):
            asyncio.run(_do())

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    thread.join(timeout=0.3)
    return result[0]


def _evaluate_raw_state(raw: dict[str, Any] | None, now_ts: float, max_age: float) -> dict[str, Any]:
    if not raw or not isinstance(raw.get("buckets"), dict) or not raw["buckets"]:
        return {
            "provider": "agy",
            "status": "unknown",
            "plan_tier": raw.get("plan_tier") if isinstance(raw, dict) else None,
            "updated_at": raw.get("updated_at") if isinstance(raw, dict) else None,
            "primary_bucket": None,
            "used_percent": None,
            "remaining_fraction": None,
            "reset_at": None,
            "reset_epoch": None,
            "window_seconds": None,
            "buckets": {},
        }

    evaluated: dict[str, dict[str, Any]] = {}
    for key, val in raw["buckets"].items():
        if isinstance(key, str) and isinstance(val, dict):
            evaluated[key] = _evaluate_bucket({**val, "bucket_id": val.get("bucket_id", key)}, now_ts, max_age)

    primary_id = _select_primary_bucket(evaluated)
    primary = evaluated[primary_id] if primary_id else None
    overall_status = primary["status"] if primary else "unknown"
    return {
        "provider": "agy",
        "status": overall_status,
        "plan_tier": raw.get("plan_tier") if isinstance(raw.get("plan_tier"), str) else None,
        "updated_at": raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None,
        "primary_bucket": primary_id,
        "used_percent": primary["used_percent"] if primary and primary["status"] != "unknown" else None,
        "remaining_fraction": primary["remaining_fraction"] if primary and primary["status"] != "unknown" else None,
        "reset_at": primary["reset_at"] if primary else None,
        "reset_epoch": primary["reset_epoch"] if primary else None,
        "window_seconds": primary["window_seconds"] if primary else None,
        "buckets": evaluated,
    }


def read_agy_quota_status(
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
    allow_kv_fallback: bool = True,
) -> dict[str, Any]:
    """Return the current Antigravity quota status (local state file, then optional NATS KV)."""
    default_path, max_age = agy_quota_settings()
    target = state_path or default_path
    now_ts = (now or datetime.now(UTC)).astimezone(UTC).timestamp()

    local_raw = _read_raw_state(target)
    local_status = _evaluate_raw_state(local_raw, now_ts, max_age)
    if local_status["status"] == "ok" or not allow_kv_fallback:
        return local_status

    kv_raw = read_agy_quota_kv()
    if kv_raw is not None:
        kv_status = _evaluate_raw_state(kv_raw, now_ts, max_age)
        if kv_status["status"] == "ok":
            return kv_status
    return local_status


_PUBLISH_TIMEOUT_S = 1.5
_STATUSLINE_PUBLISH_TIMEOUT_S = 0.4
_PUBLISH_CLOSE_TIMEOUT_S = 0.2


def publish_agy_quota(
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
    timeout_s: float = _PUBLISH_TIMEOUT_S,
) -> bool:
    """Publish fresh Antigravity quota state to the event bus when current; returns True if sent."""
    import asyncio

    default_path, max_age = agy_quota_settings()
    target = state_path or default_path
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    raw = _read_raw_state(target)
    status = _evaluate_raw_state(raw, now_dt.timestamp(), max_age)
    if status["status"] != "ok" or raw is None:
        return False

    from .event_bus import NatsBus, open_bus

    try:
        from .config import load_config

        cfg = load_config()
    except Exception:
        cfg = {}
    try:
        bus = open_bus(cfg)
    except Exception:
        return False
    if isinstance(bus, NatsBus) and not cfg.get("messaging", {}).get("nats_servers", True):
        return False

    machine = os.environ.get("AI_HOST", "")
    snapshot_payload = {
        **raw,
        "machine": machine,
        "used_percent": status["used_percent"],
        "remaining_fraction": status["remaining_fraction"],
        "primary_bucket": status["primary_bucket"],
        "reset_at": status["reset_at"],
        "ts": now_dt.timestamp(),
    }

    sent = False

    async def _send() -> None:
        nonlocal sent
        if await bus.connect():
            await bus.publish("quota.agy.snapshot", snapshot_payload)
            hw_payload = {
                "id": str(_uuid.uuid4()),
                "machine": machine,
                "used_pct": status["used_percent"],
                "remaining_fraction": status["remaining_fraction"],
                "plan_tier": status["plan_tier"],
                "reset_at": status["reset_at"],
                "scraped_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "raw": json.dumps(snapshot_payload, sort_keys=True),
            }
            await bus.publish("hw.events.usage.agy.snapshot", hw_payload)
            if machine:
                await bus.kv_put("core_state", f"quota.agy.current.{machine}", snapshot_payload)
            await bus.kv_put("core_state", "quota.agy.current", snapshot_payload)
            sent = True

    async def _do_publish() -> None:
        try:
            await asyncio.wait_for(_send(), timeout=timeout_s)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(bus.close(), timeout=min(timeout_s, _PUBLISH_CLOSE_TIMEOUT_S))

    with contextlib.suppress(Exception):
        asyncio.run(_do_publish())
    return sent


def _format_reset_short(reset_epoch: float | None) -> str:
    if reset_epoch is None:
        return ""
    try:
        dt = datetime.fromtimestamp(reset_epoch).astimezone()
    except (OSError, OverflowError, ValueError):
        return ""
    hour_12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{dt.month}/{dt.day} {hour_12} {ampm}"


def render_agy_statusline_segment(
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
    allow_kv_fallback: bool = True,
    include_reset: bool = False,
) -> str:
    """Render a compact single-line Antigravity quota segment for CC, Codex, or agy statuslines."""
    from .quota import AGY_FIVE_HOUR_QUOTA, AGY_WEEKLY_QUOTA, AntigravityQuotaAdapter, QuotaStatuslineSegment

    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    now_ts = now_dt.timestamp()
    status = read_agy_quota_status(now=now_dt, state_path=state_path, allow_kv_fallback=allow_kv_fallback)
    if status["status"] != "ok":
        return ""

    parts: list[str] = []
    buckets = status["buckets"]
    ok_buckets = [b for b in buckets.values() if b["status"] == "ok"]
    rank = {"seven_day": 0, "five_hour": 1, "other": 2}
    ok_buckets.sort(key=lambda b: (rank.get(b["window_kind"], 2), b["bucket_id"]))

    seen_kinds: set[str] = set()
    primary_reset_epoch: float | None = None
    for bucket in ok_buckets:
        kind = bucket["window_kind"]
        if kind in seen_kinds:
            continue
        seen_kinds.add(kind)
        used_pct = bucket["used_percent"]
        if used_pct is None:
            continue
        if kind == "seven_day":
            adapter = AGY_WEEKLY_QUOTA
        elif kind == "five_hour":
            adapter = AGY_FIVE_HOUR_QUOTA
        else:
            adapter = AntigravityQuotaAdapter("agy", bucket["window_seconds"])
        segment = QuotaStatuslineSegment(adapter)
        reset_epoch = bucket["reset_epoch"]
        if primary_reset_epoch is None and reset_epoch is not None:
            primary_reset_epoch = reset_epoch
        if reset_epoch is not None:
            parts.append(segment.render(used_pct, reset_epoch, now_ts))
        else:
            parts.append(segment.render_without_pace(used_pct))
        if len(parts) >= 2:
            break

    if not parts:
        return ""
    rendered = " ".join(parts)
    if include_reset and primary_reset_epoch is not None:
        reset_str = _format_reset_short(primary_reset_epoch)
        if reset_str:
            rendered = f"{rendered} {_GOOGLE_BLUE}agy{_RESET} \U0001f504 {_CYAN}{reset_str}{_RESET}"
    return rendered


def _format_reset_compact(reset_epoch: float | None) -> str:
    if reset_epoch is None:
        return ""
    try:
        dt = datetime.fromtimestamp(reset_epoch).astimezone()
    except (OSError, OverflowError, ValueError):
        return ""
    hour_12 = dt.hour % 12 or 12
    ampm = "a" if dt.hour < 12 else "p"
    if dt.minute:
        return f"{dt.month}/{dt.day} {hour_12}:{dt.minute:02d}{ampm}"
    return f"{dt.month}/{dt.day} {hour_12}{ampm}"


def default_statusline_config_path() -> Path:
    """Return the shared statusline config path under ``XDG_CONFIG_HOME/ai-fleet``."""
    from .config import resolve_base_dir

    return resolve_base_dir("XDG_CONFIG_HOME", Path.home() / ".config") / "ai-fleet" / "statusline-config.json"


def _parse_threshold_pair(raw: Any, default_yellow: float, default_red: float) -> dict[str, float]:
    yellow = default_yellow
    red = default_red
    if isinstance(raw, dict):
        parsed_yellow = _finite_number(raw.get("yellow_at"))
        parsed_red = _finite_number(raw.get("red_at"))
        if parsed_yellow is not None and 0.0 <= parsed_yellow <= 100.0:
            yellow = parsed_yellow
        if parsed_red is not None and 0.0 <= parsed_red <= 100.0:
            red = parsed_red
    if red < yellow:
        red = yellow
    return {"yellow_at": yellow, "red_at": red}


def _collect_omit_ids(raw_omit: Any, billing_mode: str, host: str) -> set[str]:
    result: set[str] = set()
    if isinstance(raw_omit, list):
        for item in raw_omit:
            if isinstance(item, str) and item.strip():
                result.add(item.strip())
    elif isinstance(raw_omit, dict):
        billing_map = raw_omit.get("billing")
        if isinstance(billing_map, dict):
            billing_items = billing_map.get(billing_mode)
            if isinstance(billing_items, list):
                for item in billing_items:
                    if isinstance(item, str) and item.strip():
                        result.add(item.strip())
        host_map = raw_omit.get("host")
        if isinstance(host_map, dict) and host:
            host_items = host_map.get(host)
            if isinstance(host_items, list):
                for item in host_items:
                    if isinstance(item, str) and item.strip():
                        result.add(item.strip())
    return result


def _parse_order_list(raw_order: Any) -> list[str] | None:
    if not isinstance(raw_order, list) or not raw_order:
        return None
    seen: set[str] = set()
    parsed: list[str] = []
    for item in raw_order:
        if isinstance(item, str) and item.strip():
            seg_id = item.strip()
            if seg_id not in seen:
                seen.add(seg_id)
                parsed.append(seg_id)
    return parsed or None


def _resolve_path(paths: dict[str, Path], *keys: str) -> Path | None:
    for key in keys:
        candidate = paths.get(key)
        if candidate is not None:
            return candidate
    return None


def _schedule_base_dirs(config_path: Path, paths: dict[str, Path]) -> list[Path]:
    candidates: list[Path] = []
    for key in ("banked_resets_file", "source_config"):
        path_val = paths.get(key)
        if path_val is not None:
            candidates.append(path_val.parent.parent)
            candidates.append(path_val.parent)
    candidates.append(config_path.parent)
    seen: set[Path] = set()
    unique: list[Path] = []
    for directory in candidates:
        if directory not in seen:
            seen.add(directory)
            unique.append(directory)
    return unique


def _resolve_schedule_path(raw_value: Any, base_dirs: list[Path]) -> Path | None:
    if not isinstance(raw_value, str) or not raw_value.strip():
        return None
    candidate = Path(raw_value.strip()).expanduser()
    if candidate.is_absolute():
        return candidate
    for base in base_dirs:
        resolved = base / candidate
        if resolved.is_file():
            return resolved
    return base_dirs[0] / candidate if base_dirs else candidate


def _resolve_reset_schedules(
    raw: dict[str, Any],
    statusline_section: dict[str, Any],
    paths: dict[str, Path],
    config_path: Path,
) -> dict[str, Path | None]:
    raw_schedules = raw.get("reset_schedules")
    if not isinstance(raw_schedules, dict):
        raw_schedules = statusline_section.get("reset_schedules")
    schedules_map = raw_schedules if isinstance(raw_schedules, dict) else {}
    base_dirs = _schedule_base_dirs(config_path, paths)

    resolved: dict[str, Path | None] = {}
    for provider in ("claude", "codex", "agy"):
        override = paths.get(f"{provider}_reset_schedule")
        if override is not None:
            resolved[provider] = override
            continue
        if provider in schedules_map:
            resolved[provider] = _resolve_schedule_path(schedules_map.get(provider), base_dirs)
            continue
        if provider == "claude" and (bool(schedules_map) or "banked_resets_file" in paths):
            found: Path | None = None
            for base in base_dirs:
                for rel in (Path("config") / "claude-weekly-resets.toml", Path("claude-weekly-resets.toml")):
                    candidate = base / rel
                    if candidate.is_file():
                        found = candidate
                        break
                if found is not None:
                    break
            resolved[provider] = found
            continue
        resolved[provider] = None
    return resolved


def load_statusline_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load shared statusline configuration, failing open to canonical defaults."""
    target = config_path or default_statusline_config_path()
    raw = _read_raw_state(target) or {}

    thresholds_raw = raw.get("thresholds")
    if not isinstance(thresholds_raw, dict):
        thresholds_raw = {}
    thresholds = {
        "context": _parse_threshold_pair(thresholds_raw.get("context"), 50.0, 80.0),
        "quota": _parse_threshold_pair(thresholds_raw.get("quota"), 50.0, 75.0),
    }

    clients_raw = raw.get("clients")
    agy_raw = clients_raw.get("agy") if isinstance(clients_raw, dict) else None
    if not isinstance(agy_raw, dict):
        agy_raw = {}
    agy_opts = dict(DEFAULT_AGY_CLIENT_CONFIG)
    for key in DEFAULT_AGY_CLIENT_CONFIG:
        val = agy_raw.get(key)
        if isinstance(val, bool):
            agy_opts[key] = val

    statusline_section = raw.get("statusline")
    if not isinstance(statusline_section, dict):
        statusline_section = {}

    order = (
        _parse_order_list(agy_raw.get("order"))
        or _parse_order_list(raw.get("order"))
        or _parse_order_list(statusline_section.get("order"))
        or list(DEFAULT_STATUSLINE_ORDER)
    )

    billing_mode = (
        "api" if os.environ.get("CLAUDE_CODE_USE_BEDROCK") else (os.environ.get("CC_BILLING_MODE") or "subscription")
    )
    host = (os.environ.get("AI_HOST") or "").strip()
    omit = (
        _collect_omit_ids(raw.get("omit"), billing_mode, host)
        | _collect_omit_ids(statusline_section.get("omit"), billing_mode, host)
        | _collect_omit_ids(agy_raw.get("omit"), billing_mode, host)
    )

    paths: dict[str, Path] = {}
    raw_paths = raw.get("paths")
    if isinstance(raw_paths, dict):
        for key, value in raw_paths.items():
            if isinstance(key, str) and isinstance(value, str) and value.strip():
                paths[key] = Path(value.strip()).expanduser()
    for key, env_var in _STATUSLINE_PATH_ENV_MAP.items():
        if key not in paths:
            env_val = (os.environ.get(env_var) or "").strip()
            if env_val:
                paths[key] = Path(env_val).expanduser()

    reset_schedules = _resolve_reset_schedules(raw, statusline_section, paths, target)

    return {
        "schema_version": 1,
        "thresholds": thresholds,
        "order": order,
        "omit": omit,
        "paths": paths,
        "reset_schedules": reset_schedules,
        "agy": agy_opts,
    }


def _normalize_effort(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    return _EFFORT_ALIASES.get(cleaned)


def _short_model_label(
    payload: dict[str, Any],
    *,
    strip_generation_prefix: bool = True,
    show_effort: bool = True,
) -> str:
    model = payload.get("model")
    raw_display = ""
    raw_id = ""
    effort: str | None = None
    if isinstance(model, dict):
        raw_display = str(model.get("display_name") or "").strip()
        raw_id = str(model.get("id") or "").strip()
        effort = _normalize_effort(model.get("effort") or model.get("reasoning_effort"))
    elif isinstance(model, str) and model.strip():
        raw_display = model.strip()
        raw_id = raw_display
    if effort is None:
        effort = _normalize_effort(payload.get("effort") or payload.get("reasoning_effort"))

    base = raw_display or raw_id or "Antigravity"

    for candidate in (raw_display, raw_id):
        if effort is not None or not candidate:
            continue
        paren_match = _MODEL_PAREN_EFFORT_RE.search(candidate)
        if paren_match:
            effort = _normalize_effort(paren_match.group(1))
            continue
        suffix_match = _MODEL_SUFFIX_EFFORT_RE.search(candidate)
        if suffix_match:
            effort = _normalize_effort(suffix_match.group(1))

    base = _MODEL_PAREN_EFFORT_RE.sub("", base).strip()
    if "-" in base or " " in base:
        suffix_match = _MODEL_SUFFIX_EFFORT_RE.search(base)
        if suffix_match and (raw_id == base or base == base.lower() or "-" in base):
            base = base[: suffix_match.start()].strip()

    if strip_generation_prefix:
        stripped = _MODEL_GEN_PREFIX_RE.sub("", base).strip()
        if stripped:
            base = stripped

    if base and base == base.lower() and ("-" in base or base.isalpha()):
        base = " ".join(part.capitalize() for part in base.replace("-", " ").split())

    label = f"{base} ({effort})" if (show_effort and effort and base) else (base or "Antigravity")
    return label[:28] + ("…" if len(label) > 28 else "")


def _project_and_worktree(payload: dict[str, Any]) -> tuple[str, str]:
    workspace = payload.get("workspace")
    raw_dir = ""
    if isinstance(workspace, dict):
        raw_dir = str(workspace.get("current_dir") or workspace.get("project_dir") or "")
    if not raw_dir:
        raw_dir = str(payload.get("cwd") or Path.cwd())
    normalized = raw_dir.replace("\\", "/").rstrip("/")
    for marker in ("/.worktrees/", "/.claude/worktrees/"):
        if marker in normalized:
            repo_part, wt_part = normalized.split(marker, 1)
            return Path(repo_part).name or repo_part, wt_part.split("/", 1)[0]
    return Path(normalized).name or normalized, ""


def _threshold_color(pct: float, yellow_at: float, red_at: float) -> str:
    if pct >= red_at:
        return _RED
    if pct >= yellow_at:
        return _YELLOW
    return _GREEN


def _format_context_part(
    payload: dict[str, Any],
    *,
    yellow_at: float = 50.0,
    red_at: float = 80.0,
) -> str:
    glyph = os.environ.get("AI_SL_CTX_GLYPH") or "\U0001fa9f"
    pad = os.environ.get("AI_SL_CTX_PAD", " ")
    ctx = payload.get("context_window")
    used = _finite_number(ctx.get("used_percentage")) if isinstance(ctx, dict) else None
    if used is None:
        return f"{glyph}{pad}{_DIM}--%{_RESET}"
    clamped = max(0, min(100, round(used)))
    color = _threshold_color(float(clamped), yellow_at, red_at)
    return f"{glyph}{pad}{color}{clamped}%{_RESET}"


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def _resolve_notification_slug(payload: dict[str, Any], agent_mail_sessions_dir: Path | None) -> str:
    if agent_mail_sessions_dir is not None:
        for key in ("session_id", "conversation_id"):
            raw_sid = payload.get(key)
            if isinstance(raw_sid, str) and _SLUG_RE.fullmatch(raw_sid):
                pointer = agent_mail_sessions_dir / f"{raw_sid}.slug"
                try:
                    candidate = pointer.read_text(encoding="utf-8").splitlines()[0].strip()
                except (OSError, IndexError):
                    candidate = ""
                if _SLUG_RE.fullmatch(candidate):
                    return candidate
    for env_var in ("AI_SESSION_NAME", "AI_CLI_SESSION_NAME"):
        candidate = (os.environ.get(env_var) or "").strip()
        if _SLUG_RE.fullmatch(candidate):
            return candidate
    _, wt = _project_and_worktree(payload)
    if wt and _SLUG_RE.fullmatch(wt):
        return wt
    return ""


def _read_storage_alert(storage_alert_file: Path | None, now_ts: float) -> str:
    if storage_alert_file is None:
        return ""
    try:
        if storage_alert_file.is_symlink() or not storage_alert_file.is_file():
            return ""
        first_line = storage_alert_file.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError, UnicodeError):
        return ""
    if " " not in first_line:
        return ""
    expires_raw, msg = first_line.split(" ", 1)
    msg = msg.strip()
    if not expires_raw.isdigit() or not msg or len(msg) > 512:
        return ""
    if now_ts > int(expires_raw):
        return ""
    if not _STORAGE_ALERT_RE.fullmatch(msg):
        return ""
    if msg.startswith("storage-critical: "):
        return f"{_RED}{msg.removeprefix('storage-critical: ')}{_RESET}"
    if msg.startswith("storage-alert: "):
        return f"{_YELLOW}{msg.removeprefix('storage-alert: ')}{_RESET}"
    color = _RED if "critical" in msg.lower() else _YELLOW
    return f"{color}{msg}{_RESET}"


def _read_unread_notifications(
    payload: dict[str, Any],
    paths: dict[str, Path],
    now_ts: float,
) -> str:
    monitor_dir = paths.get("inbox_monitor_dir")
    sessions_dir = paths.get("agent_mail_sessions_dir")
    if monitor_dir is None and sessions_dir is None:
        return ""

    monitor_exists = monitor_dir is not None and monitor_dir.is_dir()
    icon = f"{_DIM}⚡?{_RESET}" if monitor_exists else ""
    fallback_display = icon

    slug = _resolve_notification_slug(payload, sessions_dir)
    if not slug:
        return fallback_display

    fresh = False
    active_doc: dict[str, Any] | None = None
    if monitor_dir is not None:
        monitor_doc = _read_raw_state(monitor_dir / f"{slug}.statusline.json")
        if monitor_doc is not None:
            schema = monitor_doc.get("schema")
            schema_ok = (isinstance(schema, str) and schema.endswith("inbox-statusline/v1")) or schema is None
            at_val = _non_negative_int(monitor_doc.get("at"))
            if schema_ok and at_val is not None:
                if now_ts - at_val <= _INBOX_MONITOR_MAX_AGE_SECONDS:
                    fresh = True
                    active_doc = monitor_doc
                    wake = monitor_doc.get("wake")
                    if wake == "on":
                        icon = ""
                    elif wake == "degraded":
                        icon = f"{_YELLOW}⚡!{_RESET}"
                    elif wake == "off":
                        icon = f"{_RED}⚡off{_RESET}"
                else:
                    fallback_display = f"{_DIM}⚡? 📬?{_RESET}"

    legacy = 0
    if not fresh:
        if sessions_dir is None:
            return fallback_display
        fallback_doc = _read_raw_state(sessions_dir / f"{slug}.statusline.json")
        if fallback_doc is None:
            return fallback_display
        active_doc = fallback_doc
        if "gi" not in fallback_doc and fallback_doc.get("class") == "direct":
            legacy = _non_negative_int(fallback_doc.get("count")) or 0

    if active_doc is None:
        return fallback_display

    gi = _non_negative_int(active_doc.get("gi")) or 0
    am = _non_negative_int(active_doc.get("am")) or 0
    bz = _non_negative_int(active_doc.get("bz")) or 0
    ot = _non_negative_int(active_doc.get("ot")) or 0
    hd = _non_negative_int(active_doc.get("hd")) or 0
    total = gi + am + bz + ot + legacy
    if total == 0 and hd == 0:
        return icon

    parts = [f"📬{total}"]
    if gi > 0:
        parts.append(f"📥{gi}")
    if am > 0:
        parts.append(f"✉{am}")
    if bz > 0:
        parts.append(f"🐝{bz}")
    if ot > 0:
        parts.append(f"ot{ot}")
    if hd > 0:
        parts.append(f"hd{hd}")
    counts = f"{_BOLD_YELLOW}{' '.join(parts)}{_RESET}"
    return f"{icon} {counts}" if icon else counts


def _planned_pace_arrow(delta: float) -> str:
    if delta > 1.0:
        return "↑"
    if delta < -1.0:
        return "↓"
    return "→"


def _render_planned_weekly_segment(
    segment: _quota.QuotaStatuslineSegment,
    used_pct: float,
    reset_epoch: float,
    now_ts: float,
    budget: WeeklyBudget,
) -> str:
    budget_pct = budget.normalize(used_pct)
    pace_reset = budget.end if budget.end is not None else reset_epoch
    delta = segment.pace_delta(budget_pct, pace_reset, now_ts)
    pace_color = segment.color_for_delta(delta)
    arrow = _planned_pace_arrow(delta)
    return (
        f"{segment.adapter.identity_color}{segment.adapter.label}{_RESET} "
        f"{pace_color}{round(budget_pct)}%{_RESET} "
        f"{arrow} {pace_color}{round(delta):+d}%{_RESET} "
        f"({pace_color}{round(used_pct)}%{_RESET}) \U0001f504({budget.redeemed}/{budget.planned})"
    )


def _format_cached_ccwk(raw_text: str, quota_thresholds: dict[str, float]) -> str:
    pace_match = _PLAIN_CCWK_PACE_RE.match(raw_text)
    if pace_match:
        pct_int = int(pace_match.group(1))
        arrow = pace_match.group(2)
        delta_int = int(pace_match.group(3))
        rest = pace_match.group(4)
        seg = _quota.QuotaStatuslineSegment(_quota.CLAUDE_WEEKLY_QUOTA)
        pace_color = seg.color_for_delta(float(delta_int))
        rest = _PLAIN_RESET_BOUND_RE.sub(lambda m: f"{m.group(1)}({pace_color}{m.group(2)}%{_RESET})", rest, count=1)
        return (
            f"{_ANTHROPIC_ORANGE}ccWk{_RESET} "
            f"{pace_color}{pct_int}%{_RESET} "
            f"{arrow} {pace_color}{delta_int:+d}%{_RESET}{rest}"
        )
    plain_match = _PLAIN_CCWK_RE.match(raw_text)
    if plain_match:
        pct_int = int(plain_match.group(1))
        rest = plain_match.group(2)
        color = _threshold_color(
            float(pct_int),
            quota_thresholds["yellow_at"],
            quota_thresholds["red_at"],
        )
        return f"{_ANTHROPIC_ORANGE}ccWk{_RESET} {color}{pct_int}%{_RESET}{rest}"
    return raw_text


def _read_claude_state_for_agy(
    payload: dict[str, Any],
    paths: dict[str, Path],
    quota_thresholds: dict[str, float],
    now_ts: float,
    *,
    reset_schedule_path: Path | None = None,
) -> tuple[str, float | None, str, float | None]:
    """Read Claude weekly and five-hour statusline data without invoking subprocesses."""
    from .quota import CLAUDE_FIVE_HOUR_QUOTA, CLAUDE_WEEKLY_QUOTA, QuotaStatuslineSegment, read_latest_snapshot

    weekly_text = ""
    weekly_reset: float | None = None
    five_hour_text = ""
    five_hour_reset: float | None = None

    weekly_cache = _resolve_path(paths, "claude_weekly_cache", "claude_quota_cache")
    if weekly_cache is not None:
        try:
            lines = weekly_cache.read_text(encoding="utf-8").splitlines()
            if len(lines) >= 2:
                cached_ts = float(lines[0].strip())
                raw_text = lines[1].strip()
                if (
                    raw_text
                    and raw_text != "NONE"
                    and now_ts - cached_ts <= _CLAUDE_CACHE_MAX_AGE_SECONDS
                    and cached_ts <= now_ts + 60
                ):
                    weekly_text = _format_cached_ccwk(raw_text, quota_thresholds)
        except (OSError, ValueError):
            pass

    state_doc: dict[str, Any] | None = None
    state_file = _resolve_path(paths, "claude_quota_state_file", "claude_quota_state")
    if state_file is not None:
        state_doc = _read_raw_state(state_file)

    if state_doc is not None:
        _, fallback_updated = _parse_iso_epoch(state_doc.get("updated_at"))
        sd_reset = _finite_number(state_doc.get("seven_day_reset"))
        if sd_reset is None:
            _, sd_reset = _parse_iso_epoch(state_doc.get("seven_day_reset"))
        if sd_reset is not None and sd_reset >= now_ts:
            weekly_reset = sd_reset
        sd_pct = _finite_number(state_doc.get("seven_day_pct"))
        _, sd_updated = _parse_iso_epoch(state_doc.get("seven_day_updated_at"))
        obs_ts = sd_updated if sd_updated is not None else fallback_updated
        if (
            sd_pct is not None
            and 0.0 <= sd_pct <= 100.0
            and obs_ts is not None
            and now_ts - obs_ts <= _AGY_QUOTA_MAX_AGE_SECONDS_DEFAULT
            and (sd_reset is None or sd_reset >= now_ts)
        ):
            budget = (
                load_reset_schedule(reset_schedule_path).budget(now_ts, sd_reset, obs_ts)
                if reset_schedule_path is not None and sd_reset is not None
                else STANDARD_BUDGET
            )
            if not weekly_text or (budget.planned > 0 and "\U0001f504(" not in weekly_text):
                seg = QuotaStatuslineSegment(CLAUDE_WEEKLY_QUOTA)
                if budget.planned > 0 and sd_reset is not None:
                    weekly_text = _render_planned_weekly_segment(seg, sd_pct, sd_reset, now_ts, budget)
                elif sd_reset is not None:
                    weekly_text = seg.render(sd_pct, sd_reset, now_ts)
                else:
                    weekly_text = seg.render_without_pace(sd_pct)

        fh_pct = _finite_number(state_doc.get("five_hour_pct"))
        fh_reset = _finite_number(state_doc.get("five_hour_reset"))
        if fh_reset is None:
            _, fh_reset = _parse_iso_epoch(state_doc.get("five_hour_reset"))
        _, fh_updated = _parse_iso_epoch(state_doc.get("five_hour_updated_at"))
        fh_obs = fh_updated if fh_updated is not None else fallback_updated
        if (
            fh_pct is not None
            and 0.0 <= fh_pct <= 100.0
            and fh_obs is not None
            and now_ts - fh_obs <= _AGY_QUOTA_MAX_AGE_SECONDS_DEFAULT
            and (fh_reset is None or fh_reset > now_ts)
        ):
            fh_seg = QuotaStatuslineSegment(CLAUDE_FIVE_HOUR_QUOTA)
            five_hour_text = (
                fh_seg.render(fh_pct, fh_reset, now_ts) if fh_reset is not None else fh_seg.render_without_pace(fh_pct)
            )
            five_hour_reset = fh_reset

    rate_limits = payload.get("rate_limits")
    if isinstance(rate_limits, dict) and not five_hour_text:
        fh_raw = rate_limits.get("five_hour")
        if isinstance(fh_raw, dict):
            fh_pct = _finite_number(fh_raw.get("used_percentage"))
            fh_reset = _finite_number(fh_raw.get("resets_at"))
            if fh_pct is not None and 0.0 <= fh_pct <= 100.0 and (fh_reset is None or fh_reset > now_ts):
                fh_seg = QuotaStatuslineSegment(CLAUDE_FIVE_HOUR_QUOTA)
                five_hour_text = (
                    fh_seg.render(fh_pct, fh_reset, now_ts)
                    if fh_reset is not None
                    else fh_seg.render_without_pace(fh_pct)
                )
                five_hour_reset = fh_reset

    if not weekly_text or weekly_reset is None:
        try:
            snap = read_latest_snapshot()
        except Exception:
            snap = None
        if snap is not None:
            _, snap_reset = _parse_iso_epoch(snap.reset_at)
            if weekly_reset is None and snap_reset is not None and snap_reset >= now_ts:
                weekly_reset = snap_reset
            if not weekly_text:
                segment = QuotaStatuslineSegment(CLAUDE_WEEKLY_QUOTA)
                if snap_reset is not None:
                    weekly_text = segment.render(snap.weekly_all_models_pct, snap_reset, now_ts)
                else:
                    weekly_text = segment.render_without_pace(snap.weekly_all_models_pct)

    return weekly_text, weekly_reset, five_hour_text, five_hour_reset


def _read_claude_segment_for_agy() -> str:
    """Read Claude weekly quota without invoking slow external subprocesses."""
    weekly_text, _, _, _ = _read_claude_state_for_agy({}, {}, {"yellow_at": 50.0, "red_at": 75.0}, time.time())
    return weekly_text


def _read_codex_state_for_agy(
    now_ts: float,
    paths: dict[str, Path],
    quota_thresholds: dict[str, float],
    *,
    reset_schedule_path: Path | None = None,
) -> tuple[str, float | None, str, float | None]:
    """Read cached Codex weekly and five-hour quotas written by statusline helpers with zero subprocesses.

    Matches the POSIX ``statusline-command.sh`` writer path (``${TMPDIR:-/tmp}/.ai-sl-codexweeklypct-${UID:-0}``);
    on Windows, Git Bash's ``$UID`` is not exposed via ``os.getuid``, so cached ``cxWk`` display is POSIX-only
    for now unless ``TMPDIR`` and uid 0 are explicitly seeded.
    """
    from .quota import CodexQuotaAdapter, QuotaStatuslineSegment

    cache_path = _resolve_path(paths, "codex_weekly_cache", "codex_quota_cache")
    if cache_path is None:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        # Platform-specific: mirror POSIX `${TMPDIR:-/tmp}` literally so TMP/TEMP cannot diverge from the shell writer.
        tmp_dir = Path(os.environ.get("TMPDIR") or ("/tmp" if os.name == "posix" else tempfile.gettempdir()))
        cache_path = tmp_dir / f".ai-sl-codexweeklypct-{uid}"
    try:
        lines = cache_path.read_text(encoding="utf-8").splitlines()
        if len(lines) < 2:
            return "", None, "", None
        cached_ts = float(lines[0].strip())
        if now_ts - cached_ts > _CODEX_CACHE_MAX_AGE_SECONDS or cached_ts > now_ts + 60:
            return "", None, "", None
        raw_json = lines[1].strip()
        if not raw_json or raw_json == "NONE":
            return "", None, "", None
        doc = json.loads(raw_json)
    except (OSError, ValueError):
        return "", None, "", None
    if not isinstance(doc, dict):
        return "", None, "", None

    weekly_text = ""
    weekly_reset: float | None = None
    used_pct = _finite_number(doc.get("used_percent"))
    reset_epoch = _finite_number(doc.get("resets_at"))
    window_mins = _finite_number(doc.get("window_duration_mins")) or 10080.0
    if used_pct is not None and 0.0 <= used_pct <= 100.0:
        window_seconds = int(window_mins * 60) if window_mins > 0 else _WEEKLY_SECONDS
        segment = QuotaStatuslineSegment(CodexQuotaAdapter("cxWk", window_seconds))
        if reset_epoch is not None and reset_epoch >= now_ts:
            budget = STANDARD_BUDGET
            if window_seconds == _WEEKLY_SECONDS:
                schedule = (
                    load_reset_schedule(reset_schedule_path) if reset_schedule_path is not None else ResetSchedule()
                )
                raw_credits = doc.get("reset_credits")
                credits_dict = raw_credits if isinstance(raw_credits, dict) else None
                schedule = auto_plan_codex(schedule, now=now_ts, reset_at=reset_epoch, credits=credits_dict)
                budget = schedule.budget(now_ts, reset_epoch, cached_ts)
            if budget.planned > 0:
                weekly_text = _render_planned_weekly_segment(segment, used_pct, reset_epoch, now_ts, budget)
            else:
                weekly_text = segment.render(used_pct, reset_epoch, now_ts)
            weekly_reset = reset_epoch
        else:
            weekly_text = segment.render_without_pace(used_pct)

    five_hour_text = ""
    five_hour_reset: float | None = None
    fh_doc = doc.get("five_hour")
    if isinstance(fh_doc, dict):
        fh_pct = _finite_number(fh_doc.get("used_percent"))
        fh_reset = _finite_number(fh_doc.get("resets_at"))
        if fh_pct is not None and 0.0 <= fh_pct <= 100.0 and fh_reset is not None and fh_reset > now_ts:
            fh_int = max(0, min(100, round(fh_pct)))
            color = _threshold_color(float(fh_int), quota_thresholds["yellow_at"], quota_thresholds["red_at"])
            five_hour_text = f"{_OPENAI_TEAL}cx5h{_RESET} {color}{fh_int}%{_RESET}"
            five_hour_reset = fh_reset

    return weekly_text, weekly_reset, five_hour_text, five_hour_reset


def _read_codex_segment_for_agy(now_ts: float) -> str:
    weekly_text, _, _, _ = _read_codex_state_for_agy(now_ts, {}, {"yellow_at": 50.0, "red_at": 75.0})
    return weekly_text


def _read_banked_resets(paths: dict[str, Path], now_ts: float) -> str:
    cache_path = _resolve_path(paths, "banked_resets_cache", "footer_cache")
    if cache_path is None:
        return ""
    try:
        raw = cache_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    stripped = raw.strip()
    if not stripped or stripped == "NONE":
        return ""
    if stripped.startswith("{"):
        try:
            doc = json.loads(stripped)
        except ValueError:
            return ""
        if not isinstance(doc, dict):
            return ""
        at_val = _finite_number(doc.get("at"))
        if at_val is not None and (now_ts - at_val > _BANKED_RESETS_MAX_AGE_SECONDS or at_val > now_ts + 60):
            return ""
        text = doc.get("text")
        return text.strip() if isinstance(text, str) and text.strip() and text.strip() != "NONE" else ""
    lines = raw.splitlines()
    if len(lines) >= 5 and lines[1].strip().isdigit():
        ts = float(lines[1].strip())
        if now_ts - ts > _BANKED_RESETS_MAX_AGE_SECONDS or ts > now_ts + 60:
            return ""
        text = lines[4].strip()
        return text if text and text != "NONE" else ""
    if len(lines) >= 2 and lines[0].strip().isdigit():
        ts = float(lines[0].strip())
        if now_ts - ts > _BANKED_RESETS_MAX_AGE_SECONDS or ts > now_ts + 60:
            return ""
        text = lines[1].strip()
        return text if text and text != "NONE" else ""
    text = lines[0].strip()
    return text if text and text != "NONE" else ""


def _read_spend_values(
    payload: dict[str, Any],
    paths: dict[str, Path],
    now_ts: float,
) -> tuple[float | None, float | None, float | None] | None:
    spend_file = paths.get("api_spend_file")
    if spend_file is None:
        spend_dir = _resolve_path(paths, "api_spend_dir", "spend_cache_dir")
        if spend_dir is None:
            return None
        sid = payload.get("session_id") or payload.get("conversation_id") or ""
        if not isinstance(sid, str) or not _SLUG_RE.fullmatch(sid):
            return None
        spend_file = spend_dir / f"api-spend-{sid}"
    try:
        lines = spend_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    if len(lines) < 2:
        return None
    try:
        ts = float(lines[0].strip())
    except ValueError:
        return None
    if now_ts - ts > _SPEND_CACHE_MAX_AGE_SECONDS or ts > now_ts + 60:
        return None

    def _parse_amount(idx: int) -> float | None:
        if idx >= len(lines):
            return None
        raw = lines[idx].strip()
        if not raw:
            return None
        try:
            val = float(raw)
        except ValueError:
            return None
        return val if math.isfinite(val) and val >= 0.0 else None

    return _parse_amount(1), _parse_amount(2), _parse_amount(3)


def _read_cache_hit(paths: dict[str, Path], now_ts: float) -> str:
    cache_path = paths.get("cache_hit_file")
    if cache_path is None:
        return ""
    try:
        lines = cache_path.read_text(encoding="utf-8").splitlines()
        if len(lines) < 2:
            return ""
        ts = float(lines[0].strip())
        pct = int(lines[1].strip())
    except (OSError, ValueError):
        return ""
    if now_ts - ts > _CACHE_HIT_MAX_AGE_SECONDS or ts > now_ts + 60 or pct <= 0 or pct > 100:
        return ""
    color = _GREEN if pct >= 80 else (_YELLOW if pct >= 60 else _RED)
    return f"{color}↑{pct}%{_RESET}"


def _read_tip(paths: dict[str, Path], show_tip: bool, now_ts: float) -> str:
    tip_file = paths.get("tip_file")
    if tip_file is not None:
        try:
            lines = [line.strip() for line in tip_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, UnicodeError):
            lines = []
        if lines:
            chosen = lines[int(now_ts) // 45 % len(lines)]
            return f"{_DIM_ITALIC}{chosen}{_RESET}"
    if not show_tip:
        return ""
    chosen = _DEFAULT_TIPS[int(now_ts) // 45 % len(_DEFAULT_TIPS)]
    return f"{_DIM_ITALIC}{chosen}{_RESET}"


def _select_agy_window_bucket(status: dict[str, Any], window_kind: str) -> dict[str, Any] | None:
    buckets = status.get("buckets")
    if not isinstance(buckets, dict):
        return None
    matches = [
        b
        for b in buckets.values()
        if isinstance(b, dict)
        and b.get("status") == "ok"
        and b.get("window_kind") == window_kind
        and _finite_number(b.get("used_percent")) is not None
    ]
    if not matches:
        return None
    primary = status.get("primary_bucket")
    family = primary.rsplit("-", 1)[0] if isinstance(primary, str) and "-" in primary else ""
    if family:
        matches = [b for b in matches if str(b.get("bucket_id", "")).startswith(f"{family}-")] or matches
    matches.sort(key=lambda b: str(b.get("bucket_id", "")))
    return matches[0]


def _render_agy_bucket(
    bucket: dict[str, Any] | None,
    window_kind: str,
    now_ts: float,
    *,
    reset_schedule_path: Path | None = None,
) -> tuple[str, float | None]:
    if bucket is None:
        return "", None
    from .quota import AGY_FIVE_HOUR_QUOTA, AGY_WEEKLY_QUOTA, QuotaStatuslineSegment

    used_pct = _finite_number(bucket.get("used_percent"))
    if used_pct is None:
        return "", None
    adapter = AGY_WEEKLY_QUOTA if window_kind == "seven_day" else AGY_FIVE_HOUR_QUOTA
    segment = QuotaStatuslineSegment(adapter)
    reset_epoch = _finite_number(bucket.get("reset_epoch"))
    if reset_epoch is not None:
        if window_kind == "seven_day" and reset_schedule_path is not None and reset_epoch >= now_ts:
            _, observed_epoch = _parse_iso_epoch(bucket.get("updated_at"))
            budget = load_reset_schedule(reset_schedule_path).budget(now_ts, reset_epoch, observed_epoch)
            if budget.planned > 0:
                return _render_planned_weekly_segment(segment, used_pct, reset_epoch, now_ts, budget), reset_epoch
        text = segment.render(used_pct, reset_epoch, now_ts)
        return text, reset_epoch if reset_epoch >= now_ts else None
    return segment.render_without_pace(used_pct), None


@dataclass
class _StatuslineRenderContext:
    payload: dict[str, Any]
    now_dt: datetime
    now_ts: float
    state_path: Path
    sl_config: dict[str, Any]
    active_order: tuple[str, ...]
    active_set: frozenset[str]
    agy_weekly_text: str
    agy_weekly_reset: float | None
    agy_five_hour_text: str
    agy_five_hour_reset: float | None
    claude_weekly_text: str
    claude_weekly_reset: float | None
    claude_five_hour_text: str
    claude_five_hour_reset: float | None
    codex_weekly_text: str
    codex_weekly_reset: float | None
    codex_five_hour_text: str
    codex_five_hour_reset: float | None
    spend_values: tuple[float | None, float | None, float | None] | None


def _should_merge_reset(ctx: _StatuslineRenderContext, main_id: str, reset_id: str, main_text: str) -> bool:
    return main_id in ctx.active_set and reset_id in ctx.active_set and bool(main_text)


def _append_reset_suffix(text: str, reset_epoch: float | None) -> str:
    if not text or reset_epoch is None or "↻" in text or _LEGACY_RESET_ICON_RE.search(text):
        return text
    formatted = _format_reset_compact(reset_epoch)
    return f"{text} {_CYAN}↻{formatted}{_RESET}" if formatted else text


def _render_standalone_reset(brand_color: str, label: str, reset_epoch: float | None) -> str:
    formatted = _format_reset_compact(reset_epoch)
    if not formatted:
        return ""
    return f"{brand_color}{label}{_RESET} {_CYAN}↻{formatted}{_RESET}"


def _render_clock_segment(ctx: _StatuslineRenderContext) -> str:
    clock = ctx.now_dt.astimezone().strftime("%H:%M")
    return f"{_DIM}{clock}{_RESET}"


def _render_model_segment(ctx: _StatuslineRenderContext) -> str:
    agy_opts = ctx.sl_config["agy"]
    return _short_model_label(
        ctx.payload,
        strip_generation_prefix=agy_opts["strip_model_generation_prefix"],
        show_effort=agy_opts["show_model_effort"],
    )


def _render_session_segment(ctx: _StatuslineRenderContext) -> str:
    agy_opts = ctx.sl_config["agy"]
    if not agy_opts["show_session"]:
        return ""
    project, wt = _project_and_worktree(ctx.payload)
    session_name = (os.environ.get("AI_SESSION_NAME") or os.environ.get("AI_CLI_SESSION_NAME") or "").strip()
    if agy_opts["show_project"]:
        if wt:
            wt_disp = wt if len(wt) <= 18 else f"{wt[:17]}…"
            if agy_opts["show_worktree_icon"]:
                return f"{_BOLD}{project}{_RESET} {_MAGENTA}⎇{_RESET} {_DIM}{wt_disp}{_RESET}"
            return f"{_BOLD}{project}{_RESET} {_DIM}{wt_disp}{_RESET}"
        return f"{_BOLD}{project}{_RESET}" if project else ""
    label = session_name or wt
    if not label:
        return ""
    if agy_opts["show_worktree_icon"] and not session_name and wt:
        return f"{_MAGENTA}⎇{_RESET} {label}"
    return label


def _render_context_segment(ctx: _StatuslineRenderContext) -> str:
    ctx_thresh = ctx.sl_config["thresholds"]["context"]
    return _format_context_part(ctx.payload, yellow_at=ctx_thresh["yellow_at"], red_at=ctx_thresh["red_at"])


def _render_claude_weekly_segment(ctx: _StatuslineRenderContext) -> str:
    if not ctx.claude_weekly_text:
        return ""
    if _should_merge_reset(ctx, "claude-weekly", "claude-weekly-reset", ctx.claude_weekly_text):
        return _append_reset_suffix(ctx.claude_weekly_text, ctx.claude_weekly_reset)
    return ctx.claude_weekly_text


def _render_claude_weekly_reset_segment(ctx: _StatuslineRenderContext) -> str:
    if _should_merge_reset(ctx, "claude-weekly", "claude-weekly-reset", ctx.claude_weekly_text):
        return ""
    return _render_standalone_reset(_ANTHROPIC_ORANGE, "ccWk", ctx.claude_weekly_reset)


def _render_claude_five_hour_segment(ctx: _StatuslineRenderContext) -> str:
    if not ctx.claude_five_hour_text:
        return ""
    if _should_merge_reset(ctx, "claude-five-hour", "claude-five-hour-reset", ctx.claude_five_hour_text):
        return _append_reset_suffix(ctx.claude_five_hour_text, ctx.claude_five_hour_reset)
    return ctx.claude_five_hour_text


def _render_claude_five_hour_reset_segment(ctx: _StatuslineRenderContext) -> str:
    if _should_merge_reset(ctx, "claude-five-hour", "claude-five-hour-reset", ctx.claude_five_hour_text):
        return ""
    return _render_standalone_reset(_ANTHROPIC_ORANGE, "cc5h", ctx.claude_five_hour_reset)


def _render_codex_weekly_segment(ctx: _StatuslineRenderContext) -> str:
    if not ctx.codex_weekly_text:
        return ""
    if _should_merge_reset(ctx, "codex-weekly", "codex-weekly-reset", ctx.codex_weekly_text):
        return _append_reset_suffix(ctx.codex_weekly_text, ctx.codex_weekly_reset)
    return ctx.codex_weekly_text


def _render_codex_weekly_reset_segment(ctx: _StatuslineRenderContext) -> str:
    if _should_merge_reset(ctx, "codex-weekly", "codex-weekly-reset", ctx.codex_weekly_text):
        return ""
    return _render_standalone_reset(_OPENAI_TEAL, "cxWk", ctx.codex_weekly_reset)


def _render_codex_five_hour_segment(ctx: _StatuslineRenderContext) -> str:
    if not ctx.codex_five_hour_text:
        return ""
    if _should_merge_reset(ctx, "codex-five-hour", "codex-five-hour-reset", ctx.codex_five_hour_text):
        return _append_reset_suffix(ctx.codex_five_hour_text, ctx.codex_five_hour_reset)
    return ctx.codex_five_hour_text


def _render_codex_five_hour_reset_segment(ctx: _StatuslineRenderContext) -> str:
    if _should_merge_reset(ctx, "codex-five-hour", "codex-five-hour-reset", ctx.codex_five_hour_text):
        return ""
    return _render_standalone_reset(_OPENAI_TEAL, "cx5h", ctx.codex_five_hour_reset)


def _render_agy_weekly_segment(ctx: _StatuslineRenderContext) -> str:
    if not ctx.agy_weekly_text:
        return ""
    if _should_merge_reset(ctx, "agy-weekly", "agy-weekly-reset", ctx.agy_weekly_text):
        return _append_reset_suffix(ctx.agy_weekly_text, ctx.agy_weekly_reset)
    return ctx.agy_weekly_text


def _render_agy_weekly_reset_segment(ctx: _StatuslineRenderContext) -> str:
    if _should_merge_reset(ctx, "agy-weekly", "agy-weekly-reset", ctx.agy_weekly_text):
        return ""
    return _render_standalone_reset(_GOOGLE_BLUE, "agyWk", ctx.agy_weekly_reset)


def _render_agy_five_hour_segment(ctx: _StatuslineRenderContext) -> str:
    if not ctx.agy_five_hour_text:
        return ""
    if _should_merge_reset(ctx, "agy-five-hour", "agy-five-hour-reset", ctx.agy_five_hour_text):
        return _append_reset_suffix(ctx.agy_five_hour_text, ctx.agy_five_hour_reset)
    return ctx.agy_five_hour_text


def _render_agy_five_hour_reset_segment(ctx: _StatuslineRenderContext) -> str:
    if _should_merge_reset(ctx, "agy-five-hour", "agy-five-hour-reset", ctx.agy_five_hour_text):
        return ""
    return _render_standalone_reset(_GOOGLE_BLUE, "agy5h", ctx.agy_five_hour_reset)


def _render_notifications_segment(ctx: _StatuslineRenderContext) -> str:
    paths = ctx.sl_config["paths"]
    storage_part = _read_storage_alert(paths.get("storage_alert_file"), ctx.now_ts)
    unread_part = _read_unread_notifications(ctx.payload, paths, ctx.now_ts)
    return " ".join(part for part in (storage_part, unread_part) if part)


def _render_banked_resets_segment(ctx: _StatuslineRenderContext) -> str:
    return _read_banked_resets(ctx.sl_config["paths"], ctx.now_ts)


def _render_session_cost_segment(ctx: _StatuslineRenderContext) -> str:
    if ctx.spend_values is None or ctx.spend_values[0] is None:
        return ""
    return f"{_DIM}${_RESET}{ctx.spend_values[0]:.2f}"


def _render_day_cost_segment(ctx: _StatuslineRenderContext) -> str:
    if ctx.spend_values is None or ctx.spend_values[1] is None:
        return ""
    return f"{_DIM}Σ24h ${_RESET}{ctx.spend_values[1]:.2f}"


def _render_week_cost_segment(ctx: _StatuslineRenderContext) -> str:
    if ctx.spend_values is None or ctx.spend_values[2] is None:
        return ""
    return f"{_DIM}Σ7d ${_RESET}{ctx.spend_values[2]:.2f}"


def _render_cache_hit_segment(ctx: _StatuslineRenderContext) -> str:
    return _read_cache_hit(ctx.sl_config["paths"], ctx.now_ts)


def _render_tip_segment(ctx: _StatuslineRenderContext) -> str:
    return _read_tip(ctx.sl_config["paths"], ctx.sl_config["agy"]["show_tip"], ctx.now_ts)


def _render_plan_tier_segment(ctx: _StatuslineRenderContext) -> str:
    if not ctx.sl_config["agy"]["show_plan_tier"]:
        return ""
    plan_tier = ctx.payload.get("plan_tier")
    if isinstance(plan_tier, str) and plan_tier.strip():
        return f"{_GOOGLE_BLUE}{plan_tier.strip()}{_RESET}"
    return ""


SegmentRenderer = Callable[[_StatuslineRenderContext], str]

SEGMENT_RENDERERS: dict[str, SegmentRenderer] = {
    "clock": _render_clock_segment,
    "model": _render_model_segment,
    "session": _render_session_segment,
    "context": _render_context_segment,
    "claude-weekly": _render_claude_weekly_segment,
    "codex-weekly": _render_codex_weekly_segment,
    "agy-weekly": _render_agy_weekly_segment,
    "notifications": _render_notifications_segment,
    "banked-resets": _render_banked_resets_segment,
    "claude-five-hour": _render_claude_five_hour_segment,
    "codex-five-hour": _render_codex_five_hour_segment,
    "agy-five-hour": _render_agy_five_hour_segment,
    "claude-five-hour-reset": _render_claude_five_hour_reset_segment,
    "claude-weekly-reset": _render_claude_weekly_reset_segment,
    "codex-five-hour-reset": _render_codex_five_hour_reset_segment,
    "codex-weekly-reset": _render_codex_weekly_reset_segment,
    "agy-five-hour-reset": _render_agy_five_hour_reset_segment,
    "agy-weekly-reset": _render_agy_weekly_reset_segment,
    "session-cost": _render_session_cost_segment,
    "day-cost": _render_day_cost_segment,
    "week-cost": _render_week_cost_segment,
    "cache-hit": _render_cache_hit_segment,
    "tip": _render_tip_segment,
    "plan-tier": _render_plan_tier_segment,
}


def _should_publish_throttled(state_path: Path, now_ts: float) -> bool:
    stamp_path = state_path.parent / ".agy-quota-publish-ts"
    try:
        prev = float(stamp_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        prev = 0.0
    if now_ts - prev < _AGY_PUBLISH_THROTTLE_SECONDS:
        return False
    with contextlib.suppress(OSError):
        stamp_path.parent.mkdir(parents=True, exist_ok=True)
        stamp_path.write_text(f"{int(now_ts)}\n", encoding="utf-8")
    return True


def render_agy_statusline(
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
    publish: bool = True,
    config_path: Path | None = None,
) -> str:
    """Ingest an Antigravity statusLine JSON payload and render a compact single-line TUI bar."""
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    now_ts = now_dt.timestamp()
    target = state_path or agy_quota_settings()[0]

    recorded = record_agy_statusline_payload(payload, now=now_dt, state_path=target)
    if publish and recorded is not None and _should_publish_throttled(target, now_ts):
        with contextlib.suppress(Exception):
            publish_agy_quota(now=now_dt, state_path=target, timeout_s=_STATUSLINE_PUBLISH_TIMEOUT_S)

    sl_config = load_statusline_config(config_path)
    omit_set: set[str] = sl_config["omit"]
    active_order = tuple(seg for seg in sl_config["order"] if seg not in omit_set)
    active_set = frozenset(active_order)
    paths: dict[str, Path] = sl_config["paths"]
    reset_schedules: dict[str, Path | None] = sl_config["reset_schedules"]
    quota_thresholds: dict[str, float] = sl_config["thresholds"]["quota"]

    agy_weekly_text = ""
    agy_weekly_reset: float | None = None
    agy_five_hour_text = ""
    agy_five_hour_reset: float | None = None
    if active_set & {"agy-weekly", "agy-weekly-reset", "agy-five-hour", "agy-five-hour-reset"}:
        agy_status = read_agy_quota_status(now=now_dt, state_path=target, allow_kv_fallback=False)
        agy_weekly_text, agy_weekly_reset = _render_agy_bucket(
            _select_agy_window_bucket(agy_status, "seven_day"),
            "seven_day",
            now_ts,
            reset_schedule_path=reset_schedules.get("agy"),
        )
        agy_five_hour_text, agy_five_hour_reset = _render_agy_bucket(
            _select_agy_window_bucket(agy_status, "five_hour"), "five_hour", now_ts
        )

    claude_weekly_text = ""
    claude_weekly_reset: float | None = None
    claude_five_hour_text = ""
    claude_five_hour_reset: float | None = None
    if active_set & {"claude-weekly", "claude-weekly-reset", "claude-five-hour", "claude-five-hour-reset"}:
        claude_weekly_text, claude_weekly_reset, claude_five_hour_text, claude_five_hour_reset = (
            _read_claude_state_for_agy(
                payload,
                paths,
                quota_thresholds,
                now_ts,
                reset_schedule_path=reset_schedules.get("claude"),
            )
        )

    codex_weekly_text = ""
    codex_weekly_reset: float | None = None
    codex_five_hour_text = ""
    codex_five_hour_reset: float | None = None
    if active_set & {"codex-weekly", "codex-weekly-reset", "codex-five-hour", "codex-five-hour-reset"}:
        codex_weekly_text, codex_weekly_reset, codex_five_hour_text, codex_five_hour_reset = _read_codex_state_for_agy(
            now_ts,
            paths,
            quota_thresholds,
            reset_schedule_path=reset_schedules.get("codex"),
        )

    spend_values = (
        _read_spend_values(payload, paths, now_ts) if active_set & {"session-cost", "day-cost", "week-cost"} else None
    )

    ctx = _StatuslineRenderContext(
        payload=payload,
        now_dt=now_dt,
        now_ts=now_ts,
        state_path=target,
        sl_config=sl_config,
        active_order=active_order,
        active_set=active_set,
        agy_weekly_text=agy_weekly_text,
        agy_weekly_reset=agy_weekly_reset,
        agy_five_hour_text=agy_five_hour_text,
        agy_five_hour_reset=agy_five_hour_reset,
        claude_weekly_text=claude_weekly_text,
        claude_weekly_reset=claude_weekly_reset,
        claude_five_hour_text=claude_five_hour_text,
        claude_five_hour_reset=claude_five_hour_reset,
        codex_weekly_text=codex_weekly_text,
        codex_weekly_reset=codex_weekly_reset,
        codex_five_hour_text=codex_five_hour_text,
        codex_five_hour_reset=codex_five_hour_reset,
        spend_values=spend_values,
    )

    segments: list[str] = []
    for seg_id in active_order:
        renderer = SEGMENT_RENDERERS.get(seg_id)
        if renderer is None:
            continue
        rendered_part = renderer(ctx)
        if rendered_part:
            segments.append(rendered_part)

    if sl_config["agy"]["show_plan_tier"] and "plan-tier" not in active_set and "plan-tier" not in omit_set:
        plan_part = _render_plan_tier_segment(ctx)
        if plan_part:
            segments.append(plan_part)

    sep = f"{_DIM}│{_RESET}"
    line = f" {sep} ".join(segments)
    return line.replace("\r", " ").replace("\n", " ") + _RESET


def render_agy_title(payload: dict[str, Any]) -> str:
    """Render a plain-text single-line terminal title for Antigravity's ``title`` setting."""
    if payload.get("tool_confirmation_pending"):
        sym = "⏸"
    else:
        state = str(payload.get("agent_state") or "").lower()
        sym = {
            "working": "▶",
            "tool_use": "▶",
            "reviewing": "▶",
            "idle": "✓",
            "error": "✗",
            "initializing": "↻",
            "authenticating": "↻",
        }.get(state, "✦")
    session_name = os.environ.get("AI_SESSION_NAME") or os.environ.get("AI_CLI_SESSION_NAME")
    if session_name:
        label = session_name
    else:
        project, wt = _project_and_worktree(payload)
        label = wt or project
    return f"{sym} {label}".replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()


def cmd_render_agy_title() -> int:
    """CLI entrypoint for ``ai sessions render-title``: read stdin JSON and emit plain text."""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    _out.raw(Untagged.STATUSLINE, render_agy_title(payload))
    return 0


def cmd_render_agy_statusline() -> int:
    """CLI entrypoint for ``ai quota render-statusline``: read stdin JSON and emit one line."""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    _out.raw(Untagged.STATUSLINE, render_agy_statusline(payload))
    return 0
