"""Tests for dual planned-reset weekly pace readings in the Antigravity statusline."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ai_cli import agy_quota
from ai_cli import quota_db as qdb
from ai_cli.planned_reset import WEEKLY_SECONDS, ResetSchedule, auto_plan_codex, load_reset_schedule

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")
_CYCLE_START = datetime(2026, 12, 5, 21, 37, 7, tzinfo=UTC)
_CYCLE_END = _CYCLE_START + timedelta(seconds=WEEKLY_SECONDS)
_ELAPSED_35_NOW = _CYCLE_START + timedelta(seconds=int(WEEKLY_SECONDS * 0.35))


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _sample_payload(now: datetime, *, remaining_fraction: float = 0.75) -> dict:
    reset_dt = now + timedelta(days=4)
    return {
        "cwd": "/home/user/myproject/.worktrees/session-1",
        "session_id": "11111111-2222-4333-8444-555555555555",
        "model": {
            "id": "Gemini 4 Argon (Medium)",
            "display_name": "Gemini 4 Argon (Medium)",
            "effort": "medium",
        },
        "workspace": {
            "current_dir": "/home/user/myproject/.worktrees/session-1",
            "project_dir": "/home/user/myproject/.worktrees/session-1",
        },
        "context_window": {"used_percentage": 14.0},
        "quota": {
            "gemini-weekly": {
                "remaining_fraction": remaining_fraction,
                "reset_time": reset_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "reset_in_seconds": 4 * 86400,
            }
        },
        "agent_state": "idle",
        "plan_tier": "Ultra",
    }


def _write_codex_cache(path: Path, observed_ts: int, doc: dict) -> None:
    path.write_text(f"{observed_ts}\n{json.dumps(doc)}\n", encoding="utf-8")


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_file = tmp_path / "state" / "agy-quota.json"
    monkeypatch.setattr(agy_quota, "agy_quota_settings", lambda: (state_file, 1800.0))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "empty-tmp"))
    monkeypatch.delenv("AI_SESSION_NAME", raising=False)
    monkeypatch.delenv("AI_CLI_SESSION_NAME", raising=False)
    qdb.set_db_path(tmp_path / "quota.db")
    try:
        yield state_file
    finally:
        qdb.set_db_path(None)  # type: ignore[arg-type]


def _assert_reset_bound_takes_the_total_colour(raw: str, total: str, bound: str) -> None:
    """The reset-bound (N%) carries the same colour as the total multiplied %."""
    match = re.search(r"(\x1b\[[0-9;]*m)" + re.escape(total), raw)
    assert match, raw
    assert f"({match.group(1)}{bound}\033[0m)" in raw, raw


def test_given_codex_planned_reset_toml_when_rendered_then_dual_reading_and_merged_reset_appear(
    tmp_path: Path, isolated_env: Path
):
    codex_toml = tmp_path / "codex-weekly-resets.toml"
    codex_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "redeem_margin_hours = 12\n"
        "max_pace_multiplier = 3\n\n"
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(minutes=76)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {
            "used_percent": 58,
            "resets_at": int(_CYCLE_END.timestamp()),
            "window_duration_mins": 10080,
        },
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"codex": str(codex_toml), "agy": None},
                "paths": {"codex_quota_cache": str(codex_cache)},
            }
        ),
        encoding="utf-8",
    )

    raw = agy_quota.render_agy_statusline(
        _sample_payload(_ELAPSED_35_NOW),
        now=_ELAPSED_35_NOW,
        state_path=isolated_env,
        publish=False,
        config_path=cfg_path,
    )
    clean = _strip_ansi(raw)
    assert "cxWk 29% ↓ -6% (58%) 🔄(0/1) ↻" in clean
    assert "\033[1;38;2;16;163;127mcxWk\033[0m" in raw


def test_given_expiring_codex_reset_credit_without_toml_when_rendered_then_auto_plans_dual_reading(
    tmp_path: Path, isolated_env: Path
):
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {
            "used_percent": 58,
            "resets_at": int(_CYCLE_END.timestamp()),
            "window_duration_mins": 10080,
            "reset_credits": {
                "available_count": 2,
                "credits": [
                    {
                        "status": "available",
                        "expiresAt": int((_CYCLE_END + timedelta(hours=1)).timestamp()),
                        "resetType": "codexRateLimits",
                    },
                    {
                        "status": "available",
                        "expiresAt": int((_CYCLE_END + timedelta(days=14)).timestamp()),
                        "resetType": "codexRateLimits",
                    },
                ],
            },
        },
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps({"schema_version": 1, "paths": {"codex_quota_cache": str(codex_cache)}}),
        encoding="utf-8",
    )

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(_ELAPSED_35_NOW),
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "cxWk 29% ↓ -6% (58%) 🔄(0/1) ↻" in clean


def test_given_non_expiring_codex_credit_only_when_rendered_then_normal_single_reading_is_kept(
    tmp_path: Path, isolated_env: Path
):
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {
            "used_percent": 58,
            "resets_at": int(_CYCLE_END.timestamp()),
            "window_duration_mins": 10080,
            "reset_credits": {
                "available_count": 1,
                "credits": [
                    {
                        "status": "available",
                        "expiresAt": int((_CYCLE_END + timedelta(days=20)).timestamp()),
                        "resetType": "codexRateLimits",
                    }
                ],
            },
        },
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps({"schema_version": 1, "paths": {"codex_quota_cache": str(codex_cache)}}),
        encoding="utf-8",
    )

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(_ELAPSED_35_NOW),
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "cxWk 58% → +23% ↻" in clean
    assert "🔄(" not in clean
    assert "(58%)" not in clean


def test_given_toml_and_matching_expiring_credit_when_rendered_then_credit_is_not_double_counted(
    tmp_path: Path, isolated_env: Path
):
    expiry = _CYCLE_END + timedelta(hours=1)
    codex_toml = tmp_path / "codex-weekly-resets.toml"
    codex_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {expiry.strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {
            "used_percent": 60,
            "resets_at": int(_CYCLE_END.timestamp()),
            "window_duration_mins": 10080,
            "reset_credits": {
                "available_count": 1,
                "credits": [
                    {
                        "status": "available",
                        "expiresAt": int(expiry.timestamp()),
                        "resetType": "codexRateLimits",
                    }
                ],
            },
        },
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"codex": str(codex_toml)},
                "paths": {"codex_quota_cache": str(codex_cache)},
            }
        ),
        encoding="utf-8",
    )

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(_ELAPSED_35_NOW),
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "cxWk 30% ↓ -5% (60%) 🔄(0/1)" in clean


def test_given_multiple_expiring_codex_credits_when_auto_planned_then_multiplier_respects_cap(
    tmp_path: Path, isolated_env: Path
):
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    credits = {
        "available_count": 3,
        "credits": [
            {
                "status": "available",
                "expiresAt": int((_CYCLE_END + timedelta(hours=1)).timestamp()),
                "resetType": "codexRateLimits",
            },
            {
                "status": "available",
                "expiresAt": int((_CYCLE_END + timedelta(hours=2)).timestamp()),
                "resetType": "codexRateLimits",
            },
            {
                "status": "available",
                "expiresAt": int((_CYCLE_END + timedelta(hours=3)).timestamp()),
                "resetType": "codexRateLimits",
            },
        ],
    }
    planned = auto_plan_codex(
        ResetSchedule(),
        now=float(now_ts),
        reset_at=float(_CYCLE_END.timestamp()),
        credits=credits,
    )
    budget = planned.budget(float(now_ts), float(_CYCLE_END.timestamp()), float(now_ts))
    assert budget.planned == 2
    assert budget.multiplier == pytest.approx(3.0)

    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {
            "used_percent": 60,
            "resets_at": int(_CYCLE_END.timestamp()),
            "window_duration_mins": 10080,
            "reset_credits": credits,
        },
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps({"schema_version": 1, "paths": {"codex_quota_cache": str(codex_cache)}}),
        encoding="utf-8",
    )

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(_ELAPSED_35_NOW),
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "cxWk 20% ↓ -15% (60%) 🔄(0/2)" in clean


def test_given_redeemed_codex_reset_when_rendered_then_spent_and_current_usage_are_combined(
    tmp_path: Path, isolated_env: Path
):
    redeemed_at = _CYCLE_START + timedelta(days=3)
    redeemed_reset_at = _CYCLE_END + timedelta(days=1)
    now_dt = _CYCLE_START + timedelta(seconds=int(WEEKLY_SECONDS * 0.65))
    now_ts = int(now_dt.timestamp())

    codex_toml = tmp_path / "codex-weekly-resets.toml"
    codex_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"redeemed_at = {redeemed_at.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"redeemed_reset_at = {redeemed_reset_at.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        "redeemed_used_pct = 90\n",
        encoding="utf-8",
    )
    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {
            "used_percent": 50,
            "resets_at": int(redeemed_reset_at.timestamp()),
            "window_duration_mins": 10080,
        },
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"codex": str(codex_toml)},
                "paths": {"codex_quota_cache": str(codex_cache)},
            }
        ),
        encoding="utf-8",
    )

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(now_dt),
            now=now_dt,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "cxWk 70% ↑ +5% (50%) 🔄(1/1) ↻" in clean


def test_given_claude_state_and_planned_reset_toml_when_rendered_then_ccwk_dual_reading_appears(
    tmp_path: Path, isolated_env: Path
):
    cc_start = datetime(2026, 12, 1, 18, 0, 0, tzinfo=UTC)
    cc_end = cc_start + timedelta(seconds=WEEKLY_SECONDS)
    redeemed_at = datetime(2026, 12, 5, 19, 7, 10, tzinfo=UTC)
    now_dt = cc_start + timedelta(seconds=576771)

    claude_toml = tmp_path / "claude-weekly-resets.toml"
    claude_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "redeem_margin_hours = 12\n"
        "max_pace_multiplier = 3\n\n"
        "[[resets]]\n"
        f"window_start = {cc_start.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        "expires_at = 2026-12-10T23:59:59-05:00\n"
        f"redeemed_at = {redeemed_at.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"redeemed_reset_at = {cc_end.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        "redeemed_used_pct = 99\n",
        encoding="utf-8",
    )
    claude_state = tmp_path / "claude-quota.json"
    claude_state.write_text(
        json.dumps(
            {
                "seven_day_pct": 93,
                "seven_day_reset": int(cc_end.timestamp()),
                "seven_day_updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"claude": str(claude_toml)},
                "paths": {"claude_quota_state": str(claude_state)},
            }
        ),
        encoding="utf-8",
    )

    raw = agy_quota.render_agy_statusline(
        _sample_payload(now_dt),
        now=now_dt,
        state_path=isolated_env,
        publish=False,
        config_path=cfg_path,
    )
    clean = _strip_ansi(raw)
    assert "ccWk 96% → +1% (93%) 🔄(1/1) ↻" in clean
    assert "\033[1;38;2;217;119;87mccWk\033[0m" in raw
    _assert_reset_bound_takes_the_total_colour(raw, "96%", "93%")


def test_given_claude_quota_cache_dual_reading_when_rendered_then_preserves_dual_reading_and_appends_reset(
    tmp_path: Path, isolated_env: Path
):
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    claude_cache = tmp_path / "claude-quota-cache"
    claude_cache.write_text(f"{now_ts}\nccWk 96% → +1% (93%) 🔄(1/1)\n", encoding="utf-8")
    claude_state = tmp_path / "claude-quota.json"
    claude_state.write_text(
        json.dumps(
            {
                "seven_day_pct": 93,
                "seven_day_reset": int(_CYCLE_END.timestamp()),
                "seven_day_updated_at": _ELAPSED_35_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "paths": {
                    "claude_quota_cache": str(claude_cache),
                    "claude_quota_state": str(claude_state),
                },
            }
        ),
        encoding="utf-8",
    )

    raw = agy_quota.render_agy_statusline(
        _sample_payload(_ELAPSED_35_NOW),
        now=_ELAPSED_35_NOW,
        state_path=isolated_env,
        publish=False,
        config_path=cfg_path,
    )
    clean = _strip_ansi(raw)
    assert "ccWk 96% → +1% (93%) 🔄(1/1) ↻" in clean
    assert "\033[1;38;2;217;119;87mccWk\033[0m" in raw
    _assert_reset_bound_takes_the_total_colour(raw, "96%", "93%")


def test_given_claude_cache_single_reading_and_active_schedule_when_rendered_then_upgrades_to_dual_reading(
    tmp_path: Path, isolated_env: Path
):
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    claude_toml = tmp_path / "claude-weekly-resets.toml"
    claude_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    claude_cache = tmp_path / "claude-quota-cache"
    claude_cache.write_text(f"{now_ts}\nccWk 58% → +23%\n", encoding="utf-8")
    claude_state = tmp_path / "claude-quota.json"
    claude_state.write_text(
        json.dumps(
            {
                "seven_day_pct": 58,
                "seven_day_reset": int(_CYCLE_END.timestamp()),
                "seven_day_updated_at": _ELAPSED_35_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"claude": str(claude_toml)},
                "paths": {
                    "claude_quota_cache": str(claude_cache),
                    "claude_quota_state": str(claude_state),
                },
            }
        ),
        encoding="utf-8",
    )

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(_ELAPSED_35_NOW),
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "ccWk 29% ↓ -6% (58%) 🔄(0/1) ↻" in clean


def test_given_relative_schedule_and_sibling_claude_toml_when_config_loaded_then_both_resolve_and_footer_reads(
    tmp_path: Path, isolated_env: Path
):
    repo_root = tmp_path / "fleet-repo"
    config_dir = repo_root / "config"
    config_dir.mkdir(parents=True)
    codex_toml = config_dir / "codex-weekly-resets.toml"
    codex_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    claude_toml = config_dir / "claude-weekly-resets.toml"
    claude_toml.write_text(codex_toml.read_text(encoding="utf-8"), encoding="utf-8")
    banked_file = config_dir / "banked-resets.toml"
    banked_file.write_text("", encoding="utf-8")

    now_ts = int(_ELAPSED_35_NOW.timestamp())
    footer_cache = tmp_path / "footer-cache"
    footer_cache.write_text(
        f"cache-key\n{now_ts}\ncxWk 29% ↓ -6% (58%) 🔄(0/1)\nagyWk 25% ↓ -10%\n🔄3 ccWk×1 12/15 cxWk×2 12/12\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"codex": "config/codex-weekly-resets.toml", "agy": None},
                "paths": {
                    "banked_resets_file": str(banked_file),
                    "footer_cache": str(footer_cache),
                },
            }
        ),
        encoding="utf-8",
    )

    loaded = agy_quota.load_statusline_config(cfg_path)
    assert loaded["reset_schedules"]["codex"] == codex_toml
    assert loaded["reset_schedules"]["claude"] == claude_toml
    assert loaded["reset_schedules"]["agy"] is None

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(_ELAPSED_35_NOW),
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "🔄3 ccWk×1 12/15 cxWk×2 12/12" in clean

    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"claude": None, "codex": "config/codex-weekly-resets.toml", "agy": None},
                "paths": {"banked_resets_file": str(banked_file)},
            }
        ),
        encoding="utf-8",
    )
    disabled = agy_quota.load_statusline_config(cfg_path)
    assert disabled["reset_schedules"]["claude"] is None


def test_given_agy_planned_reset_toml_when_rendered_then_agywk_dual_reading_appears(tmp_path: Path, isolated_env: Path):
    agy_toml = tmp_path / "agy-weekly-resets.toml"
    agy_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps({"schema_version": 1, "reset_schedules": {"agy": str(agy_toml)}}),
        encoding="utf-8",
    )
    payload = _sample_payload(_ELAPSED_35_NOW, remaining_fraction=0.42)
    payload["quota"]["gemini-weekly"]["reset_time"] = _CYCLE_END.strftime("%Y-%m-%dT%H:%M:%SZ")
    payload["quota"]["gemini-weekly"]["reset_in_seconds"] = int((_CYCLE_END - _ELAPSED_35_NOW).total_seconds())

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload,
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "agyWk 29% ↓ -6% (58%) 🔄(0/1) ↻" in clean


def test_given_invalid_or_mismatched_schedules_when_rendered_then_fails_open_to_single_reading(
    tmp_path: Path, isolated_env: Path
):
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {
            "used_percent": 58,
            "resets_at": int((_CYCLE_END + timedelta(hours=4)).timestamp()),
            "window_duration_mins": 10080,
        },
    )

    mismatched_toml = tmp_path / "mismatched.toml"
    mismatched_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    malformed_toml = tmp_path / "malformed.toml"
    malformed_toml.write_text("not = [valid toml", encoding="utf-8")
    bad_cap_toml = tmp_path / "bad-cap.toml"
    bad_cap_toml.write_text(
        'account = "test-account"\nnotify_host = "box-1"\nmax_pace_multiplier = 0.5\nresets = []\n',
        encoding="utf-8",
    )
    overlapping_toml = tmp_path / "overlapping.toml"
    overlapping_toml.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        "[[resets]]\n"
        f"window_start = {(_CYCLE_START + timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(days=4)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    missing_toml = tmp_path / "does-not-exist.toml"

    assert load_reset_schedule(malformed_toml).error
    assert load_reset_schedule(bad_cap_toml).error
    assert load_reset_schedule(overlapping_toml).error
    assert load_reset_schedule(missing_toml).error

    for schedule_path in (mismatched_toml, malformed_toml, bad_cap_toml, overlapping_toml, missing_toml):
        cfg_path = tmp_path / f"cfg-{schedule_path.stem}.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "reset_schedules": {"codex": str(schedule_path)},
                    "paths": {"codex_quota_cache": str(codex_cache)},
                }
            ),
            encoding="utf-8",
        )
        clean = _strip_ansi(
            agy_quota.render_agy_statusline(
                _sample_payload(_ELAPSED_35_NOW),
                now=_ELAPSED_35_NOW,
                state_path=isolated_env,
                publish=False,
                config_path=cfg_path,
            )
        )
        assert "cxWk 58%" in clean
        assert "🔄(" not in clean


def test_given_rebased_consecutive_cycles_when_loaded_then_second_cycle_starts_at_prior_redeemed_reset(
    tmp_path: Path,
):
    first_start = datetime(2026, 12, 1, 18, 0, 0, tzinfo=UTC)
    first_redeemed_at = datetime(2026, 12, 5, 18, 0, 0, tzinfo=UTC)
    first_redeemed_reset = datetime(2026, 12, 10, 18, 0, 0, tzinfo=UTC)
    nominal_second_start = datetime(2026, 12, 8, 18, 0, 0, tzinfo=UTC)
    second_expiry = datetime(2026, 12, 18, 18, 0, 0, tzinfo=UTC)

    toml_path = tmp_path / "rebased.toml"
    toml_path.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {first_start.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        "expires_at = 2026-12-08T18:00:00Z\n"
        f"redeemed_at = {first_redeemed_at.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"redeemed_reset_at = {first_redeemed_reset.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        "redeemed_used_pct = 95\n"
        "[[resets]]\n"
        f"window_start = {nominal_second_start.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {second_expiry.strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )

    schedule = load_reset_schedule(toml_path)
    assert not schedule.error
    assert len(schedule.resets) == 2
    assert schedule.resets[1].window_start == first_redeemed_reset

    second_now = first_redeemed_reset + timedelta(days=2)
    second_end = first_redeemed_reset + timedelta(seconds=WEEKLY_SECONDS)
    budget = schedule.budget(second_now.timestamp(), second_end.timestamp(), second_now.timestamp())
    assert budget.planned == 1
    assert budget.redeemed == 0
    assert budget.start == first_redeemed_reset.timestamp()


def test_given_planned_reset_render_when_statusline_runs_then_zero_subprocesses_are_spawned(
    tmp_path: Path, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
):
    def _forbid(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"subprocess unexpectedly invoked: {args!r} {kwargs!r}")

    monkeypatch.setattr(subprocess, "run", _forbid)
    monkeypatch.setattr(subprocess, "Popen", _forbid)

    toml_path = tmp_path / "schedule.toml"
    toml_path.write_text(
        'account = "test-account"\n'
        'notify_host = "box-1"\n'
        "[[resets]]\n"
        f"window_start = {_CYCLE_START.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"expires_at = {(_CYCLE_END + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
        encoding="utf-8",
    )
    now_ts = int(_ELAPSED_35_NOW.timestamp())
    codex_cache = tmp_path / "codex-cache"
    _write_codex_cache(
        codex_cache,
        now_ts,
        {"used_percent": 58, "resets_at": int(_CYCLE_END.timestamp()), "window_duration_mins": 10080},
    )
    claude_state = tmp_path / "claude-quota.json"
    claude_state.write_text(
        json.dumps(
            {
                "seven_day_pct": 58,
                "seven_day_reset": int(_CYCLE_END.timestamp()),
                "seven_day_updated_at": _ELAPSED_35_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "reset_schedules": {"claude": str(toml_path), "codex": str(toml_path)},
                "paths": {
                    "claude_quota_state": str(claude_state),
                    "codex_quota_cache": str(codex_cache),
                },
            }
        ),
        encoding="utf-8",
    )

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(
            _sample_payload(_ELAPSED_35_NOW),
            now=_ELAPSED_35_NOW,
            state_path=isolated_env,
            publish=False,
            config_path=cfg_path,
        )
    )
    assert "ccWk 29% ↓ -6% (58%) 🔄(0/1) ↻" in clean
    assert "cxWk 29% ↓ -6% (58%) 🔄(0/1) ↻" in clean


def test_given_third_party_bucket_sorting_first_when_rendered_then_primary_gemini_weekly_shows(
    tmp_path: Path, isolated_env: Path
):
    """Frozen bug (AIH-5hzxer): live payloads carry 3p-* buckets at 0% that sort before gemini-*."""
    payload = _sample_payload(_ELAPSED_35_NOW, remaining_fraction=0.75)
    payload["quota"]["3p-weekly"] = {"remaining_fraction": 1.0}
    payload["quota"]["3p-5h"] = {"remaining_fraction": 1.0}

    clean = _strip_ansi(
        agy_quota.render_agy_statusline(payload, now=_ELAPSED_35_NOW, state_path=isolated_env, publish=False)
    )
    assert "agyWk 25%" in clean, clean
    assert "agyWk 0%" not in clean, clean
