"""Planned weekly quota reset schedules and banked-credit budget normalization."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import groupby, pairwise
from pathlib import Path
from typing import Any, TypeGuard

WEEKLY_SECONDS = 7 * 24 * 60 * 60
PERCENT = 100.0
DEFAULT_REDEEM_MARGIN_HOURS = 12.0
DEFAULT_MAX_PACE_MULTIPLIER = 3.0


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _is_aware_datetime(value: Any) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def format_multiplier(multiplier: float) -> str:
    """Format a pace multiplier cleanly without trailing zeroes."""
    return f"{multiplier:.2f}".rstrip("0").rstrip(".") + "x"


@dataclass(frozen=True)
class PlannedReset:
    """One planned weekly quota reset entry and optional redemption record."""

    window_start: datetime
    expires_at: datetime
    redeemed_at: datetime | None = None
    redeemed_reset_at: datetime | None = None
    redeemed_used_pct: float | None = None

    @property
    def start(self) -> float:
        return self.window_start.timestamp()

    @property
    def end(self) -> float:
        return self.start + WEEKLY_SECONDS

    @property
    def expiry(self) -> float:
        return self.expires_at.timestamp()

    @property
    def date(self) -> str:
        return self.expires_at.date().isoformat()

    def redemption_is_valid(self) -> bool:
        if self.redeemed_at is None or self.redeemed_reset_at is None:
            return self.redeemed_at is self.redeemed_reset_at is self.redeemed_used_pct is None
        redeemed = self.redeemed_at.timestamp()
        return (
            self.start <= redeemed < self.expiry
            and redeemed < self.redeemed_reset_at.timestamp() <= redeemed + WEEKLY_SECONDS
            and _is_finite_number(self.redeemed_used_pct)
            and self.redeemed_used_pct is not None
            and 0.0 <= float(self.redeemed_used_pct) <= PERCENT
        )


@dataclass(frozen=True)
class WeeklyBudget:
    """Effective weekly budget state for one quota cycle."""

    label: str = ""
    start: float | None = None
    end: float | None = None
    redeemed_at: float | None = None
    spent_pct: float = 0.0
    multiplier: float = 1.0
    reset_date: str = ""
    planned: int = 0
    redeemed: int = 0

    @property
    def stage(self) -> int:
        if self.start is None:
            return 0
        return 2 if self.redeemed_at is not None else 1

    def normalize(self, used: float) -> float:
        if self.stage == 0:
            return used
        return (used + self.spent_pct) / self.multiplier


STANDARD_BUDGET = WeeklyBudget()


@dataclass(frozen=True)
class ResetSchedule:
    """Configured or auto-planned weekly reset schedule for one provider."""

    account: str = ""
    notify_host: str = ""
    resets: tuple[PlannedReset, ...] = ()
    error: str = ""
    redeem_margin_hours: float = DEFAULT_REDEEM_MARGIN_HOURS
    max_pace_multiplier: float = DEFAULT_MAX_PACE_MULTIPLIER

    def planned_pace(self, plan: PlannedReset, count: int = 1) -> tuple[float, str]:
        name = f"planned reset {plan.date}"
        if not plan.redemption_is_valid():
            return 1.0, f"1x (invalid redemption record for {name})"
        available = plan.expiry - plan.start - self.redeem_margin_hours * 3600.0
        if available <= 0.0:
            return 1.0, f"1x ({name} deadline is at or before the cycle start)"
        multiplier = max(float(1 + count), WEEKLY_SECONDS / available)
        if multiplier > self.max_pace_multiplier:
            return 1.0, f"1x ({name} exceeds the maximum pace multiplier)"
        return multiplier, f"{format_multiplier(multiplier)} ({name})"

    def budget(self, now: float, reset: float | None, observed: float | None) -> WeeklyBudget:
        if self.error:
            return WeeklyBudget(f"1x ({self.error})")
        plans = [p for p in self.resets if p.start <= now < p.end]
        if not plans:
            missed = next(
                (p for p in reversed(self.resets) if p.expiry <= now and p.redeemed_at is None),
                None,
            )
            return WeeklyBudget(f"1x (planned reset {missed.date} expired unused)" if missed else "")
        active = [p for p in plans if p.redeemed_at is not None or now < p.expiry]
        if not active:
            return WeeklyBudget(f"1x (planned reset {plans[-1].date} expired unused)")
        plan = min(active, key=lambda p: p.expiry)
        multiplier, label = self.planned_pace(plan, len(active))
        if multiplier <= 1.0:
            return WeeklyBudget(label)
        used = sorted(
            (p for p in active if p.redeemed_at is not None and p.redeemed_at.timestamp() <= now),
            key=lambda p: p.redeemed_at.timestamp() if p.redeemed_at is not None else 0.0,
        )
        redeemed = used[-1].redeemed_at.timestamp() if used and used[-1].redeemed_at is not None else None
        expected = (
            used[-1].redeemed_reset_at.timestamp() if used and used[-1].redeemed_reset_at is not None else plan.end
        )
        if reset is None or abs(reset - expected) >= 1.0 or observed is None or observed < (redeemed or plan.start):
            return WeeklyBudget(f"1x (weekly observation does not match planned reset {plan.date})")
        spent_pct = sum(float(p.redeemed_used_pct) for p in used if p.redeemed_used_pct is not None)
        return WeeklyBudget(
            label=label,
            start=plan.start,
            end=plan.end,
            redeemed_at=redeemed,
            spent_pct=spent_pct,
            multiplier=multiplier,
            reset_date=plan.date,
            planned=len(active),
            redeemed=len(used),
        )


def _rebase_resets(resets: tuple[PlannedReset, ...]) -> tuple[PlannedReset, ...]:
    effective: list[PlannedReset] = []
    for _, rows in groupby(resets, key=lambda p: p.start):
        batch = list(rows)
        start = batch[0].window_start
        if effective:
            previous = effective[-1]
            prior_resets = [
                p.redeemed_reset_at for p in effective if p.start == previous.start and p.redeemed_reset_at is not None
            ]
            start = max(start, *prior_resets) if prior_resets else start
            if previous.end > start.timestamp():
                raise ValueError("overlapping planned reset windows")
        effective.extend(replace(plan, window_start=start) for plan in batch)
    return tuple(effective)


def _validate_detection(raw: Any) -> None:
    if not isinstance(raw, dict):
        raise ValueError("detection must be a mapping")
    allowed = {"floor", "ceiling", "settle_minutes", "min_readings"}
    if set(raw) - allowed:
        raise ValueError("unknown detection setting")
    floor = raw.get("floor", 50.0)
    ceiling = raw.get("ceiling", 5.0)
    settle = raw.get("settle_minutes", 10.0)
    min_readings = raw.get("min_readings", 3)
    if not (
        _is_finite_number(floor)
        and _is_finite_number(ceiling)
        and _is_finite_number(settle)
        and isinstance(min_readings, int)
        and not isinstance(min_readings, bool)
        and 0.0 <= float(ceiling) < float(floor) <= PERCENT
        and float(settle) > 0.0
        and min_readings >= 1
    ):
        raise ValueError("invalid detection values")


def load_reset_schedule(path: Path) -> ResetSchedule:
    """Load and validate a planned weekly reset TOML schedule, failing open with an error marker."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ResetSchedule(error="planned reset configuration missing")
    except OSError:
        return ResetSchedule(error="planned reset configuration unreadable")
    except ValueError:
        return ResetSchedule(error="planned reset configuration malformed")

    try:
        account = data["account"]
        rows = data["resets"]
        host = data["notify_host"]
        margin = data.get("redeem_margin_hours", DEFAULT_REDEEM_MARGIN_HOURS)
        cap = data.get("max_pace_multiplier", DEFAULT_MAX_PACE_MULTIPLIER)
        _validate_detection(data.get("detection", {}))
        allowed_top = {
            "account",
            "notify_host",
            "resets",
            "redeem_margin_hours",
            "max_pace_multiplier",
            "detection",
        }
        if (
            set(data) - allowed_top
            or not isinstance(account, str)
            or not account.strip()
            or not isinstance(host, str)
            or not host.strip()
            or not isinstance(rows, list)
            or not _is_finite_number(margin)
            or float(margin) < 0.0
        ):
            raise ValueError("invalid schedule fields")
        if not _is_finite_number(cap) or float(cap) < 1.0:
            return ResetSchedule(error="planned reset configuration malformed due to invalid max_pace_multiplier")
        allowed_row = {"window_start", "expires_at", "redeemed_at", "redeemed_reset_at", "redeemed_used_pct"}
        parsed_rows: list[PlannedReset] = []
        for row in rows:
            if not isinstance(row, dict) or set(row) - allowed_row:
                raise ValueError("invalid reset row")
            for key, value in row.items():
                if key != "redeemed_used_pct" and not _is_aware_datetime(value):
                    raise ValueError("reset timestamp must be timezone-aware")
            redeemed_used = row.get("redeemed_used_pct")
            parsed_rows.append(
                PlannedReset(
                    window_start=row["window_start"],
                    expires_at=row["expires_at"],
                    redeemed_at=row.get("redeemed_at"),
                    redeemed_reset_at=row.get("redeemed_reset_at"),
                    redeemed_used_pct=float(redeemed_used) if _is_finite_number(redeemed_used) else None,
                )
            )
            if redeemed_used is not None and not _is_finite_number(redeemed_used):
                raise ValueError("redeemed_used_pct must be numeric")
        resets = tuple(sorted(parsed_rows, key=lambda p: p.start))
        if not all(p.redemption_is_valid() for p in resets) or any(
            a.start < b.start < a.end for a, b in pairwise(resets)
        ):
            raise ValueError("invalid or overlapping resets")
        effective = _rebase_resets(resets)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return ResetSchedule(error="planned reset configuration malformed")

    return ResetSchedule(
        account=account,
        notify_host=host,
        resets=effective,
        redeem_margin_hours=float(margin),
        max_pace_multiplier=float(cap),
    )


def _expiring_codex_credits(
    schedule: ResetSchedule, now: float, reset_at: float, credits: dict[str, Any]
) -> list[float]:
    raw_credits = credits.get("credits")
    if not isinstance(raw_credits, list):
        return []
    cycle_start = datetime.fromtimestamp(reset_at - WEEKLY_SECONDS, UTC)
    next_start = datetime.fromtimestamp(reset_at, UTC)
    expiring: list[float] = []
    for row in raw_credits:
        if not isinstance(row, dict):
            continue
        if row.get("status") != "available" or row.get("resetType") != "codexRateLimits":
            continue
        expires = row.get("expiresAt")
        if not _is_finite_number(expires):
            continue
        expires_f = float(expires)
        if expires_f <= now:
            continue
        expiry_dt = datetime.fromtimestamp(expires_f, UTC)
        next_mult, _ = schedule.planned_pace(PlannedReset(next_start, expiry_dt), 1)
        if next_mult > 1.0:
            continue
        curr_mult, _ = schedule.planned_pace(PlannedReset(cycle_start, expiry_dt), 1)
        if curr_mult > 1.0:
            expiring.append(expires_f)
    return sorted(expiring)


def _unmatched_expiries(existing_unredeemed: list[PlannedReset], expiring: list[float]) -> list[float]:
    remaining = list(expiring)
    unmatched = 0
    for plan in existing_unredeemed:
        exact = next((i for i, exp in enumerate(remaining) if abs(plan.expiry - exp) < 1.0), None)
        if exact is not None:
            remaining.pop(exact)
        else:
            unmatched += 1
    return remaining[unmatched:]


def _cycle_matches(plan: PlannedReset, cycle_end: float) -> bool:
    expected = plan.redeemed_reset_at.timestamp() if plan.redeemed_reset_at is not None else plan.end
    return abs(expected - cycle_end) < 1.0


def auto_plan_codex(
    schedule: ResetSchedule,
    *,
    now: float,
    reset_at: float | None,
    credits: dict[str, Any] | None,
    account: str = "",
) -> ResetSchedule:
    """Auto-plan live Codex banked credits that expire before they can survive the next cycle."""
    if (
        schedule.error
        or not _is_finite_number(reset_at)
        or reset_at is None
        or not 0.0 < float(reset_at) - now <= WEEKLY_SECONDS
        or not isinstance(credits, dict)
    ):
        return schedule
    cycle_end = float(reset_at)
    expiring = _expiring_codex_credits(schedule, now, cycle_end, credits)
    matching = [p for p in schedule.resets if _cycle_matches(p, cycle_end)]
    existing_unredeemed = [p for p in matching if p.redeemed_at is None]
    remaining = _unmatched_expiries(existing_unredeemed, expiring)
    if not remaining:
        return schedule
    cycle_start_dt = datetime.fromtimestamp(cycle_end - WEEKLY_SECONDS, UTC)
    active = [p for p in matching if p.redeemed_at is not None or now < p.expiry]
    added: list[PlannedReset] = []
    for exp in remaining:
        candidate = PlannedReset(cycle_start_dt, datetime.fromtimestamp(exp, UTC))
        combined_active = [*active, *added, candidate]
        earliest = min(combined_active, key=lambda p: p.expiry)
        if schedule.planned_pace(earliest, len(combined_active))[0] <= 1.0:
            break
        added.append(candidate)
    if not added:
        return schedule
    kept = [p for p in schedule.resets if _cycle_matches(p, cycle_end) or not (p.start <= now < p.end)]
    combined = tuple(sorted((*kept, *added), key=lambda p: p.start))
    return replace(schedule, account=schedule.account or account, resets=combined)
