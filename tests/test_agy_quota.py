"""Tests for Antigravity (agy) quota ingestion, freshness/unknown preservation, NATS sync, and statuslines."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import posix_shell
import pytest
from click.testing import CliRunner

from ai_cli import agy_quota, quota
from ai_cli import quota_db as qdb
from ai_cli.main import _cli_group

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")
_FIXED_NOW = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _sample_agy_payload(
    *,
    remaining_fraction: float | None = 0.9378,
    reset_time: str = "2026-07-06T07:50:32Z",
    reset_in_seconds: int = 417032,
    plan_tier: str = "Ultra",
    extra_buckets: dict | None = None,
) -> dict:
    weekly: dict = {"reset_time": reset_time, "reset_in_seconds": reset_in_seconds}
    if remaining_fraction is not None:
        weekly["remaining_fraction"] = remaining_fraction
    buckets = {"gemini-weekly": weekly}
    if extra_buckets:
        buckets.update(extra_buckets)
    return {
        "cwd": "/home/user/myproject/.worktrees/myproject-wt-1",
        "session_id": "12345678-abcd-4ef0-8123-456789abcdef",
        "conversation_id": "12345678-abcd-4ef0-8123-456789abcdef",
        "model": {
            "id": "Gemini 4 Argon (Medium)",
            "display_name": "Gemini 4 Argon (Medium)",
            "effort": "medium",
        },
        "workspace": {
            "current_dir": "/home/user/myproject/.worktrees/myproject-wt-1",
            "project_dir": "/home/user/myproject/.worktrees/myproject-wt-1",
        },
        "version": "1.5.14",
        "context_window": {
            "total_input_tokens": 88244,
            "total_output_tokens": 61074,
            "context_window_size": 1048576,
            "used_percentage": 14.24,
            "remaining_percentage": 85.76,
        },
        "product": "antigravity",
        "quota": buckets,
        "agent_state": "idle",
        "plan_tier": plan_tier,
        "email": "user@example.com",
    }


@pytest.fixture
def agy_state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_file = tmp_path / "state" / "agy-quota.json"
    monkeypatch.setattr(
        agy_quota,
        "agy_quota_settings",
        lambda: (state_file, 1800.0),
    )
    return state_file


@pytest.fixture
def isolated_quota_db(tmp_path: Path):
    qdb.set_db_path(tmp_path / "quota.db")
    try:
        yield tmp_path / "quota.db"
    finally:
        qdb.set_db_path(None)  # type: ignore[arg-type]


def test_given_valid_agy_payload_when_parsed_then_used_pct_and_no_email_are_recorded():
    parsed = agy_quota.parse_statusline_payload(_sample_agy_payload(), now=_FIXED_NOW)
    assert parsed is not None
    assert parsed["provider"] == "agy"
    assert parsed["plan_tier"] == "Ultra"
    assert "email" not in json.dumps(parsed)
    weekly = parsed["buckets"]["gemini-weekly"]
    assert weekly["comparable"] is True
    assert weekly["window_kind"] == "seven_day"
    assert weekly["remaining_fraction"] == pytest.approx(0.9378)
    assert weekly["used_percent"] == pytest.approx(6.22)
    assert weekly["reset_at"] == "2026-07-06T07:50:32Z"


def test_given_incomparable_remaining_amount_only_when_evaluated_then_unknown_is_preserved(agy_state_file: Path):
    payload = _sample_agy_payload(remaining_fraction=None)
    payload["quota"]["gemini-weekly"]["remaining_amount"] = 420
    agy_quota.record_agy_statusline_payload(payload, now=_FIXED_NOW, state_path=agy_state_file)

    status = agy_quota.read_agy_quota_status(now=_FIXED_NOW, state_path=agy_state_file, allow_kv_fallback=False)
    assert status["status"] == "unknown"
    assert status["used_percent"] is None
    assert status["remaining_fraction"] is None
    bucket = status["buckets"]["gemini-weekly"]
    assert bucket["status"] == "unknown"
    assert bucket["comparable"] is False
    assert bucket["remaining_amount"] == 420.0


def test_given_disabled_bucket_when_evaluated_then_unknown_is_preserved(agy_state_file: Path):
    payload = _sample_agy_payload()
    payload["quota"]["gemini-weekly"]["disabled"] = True
    agy_quota.record_agy_statusline_payload(payload, now=_FIXED_NOW, state_path=agy_state_file)

    status = agy_quota.read_agy_quota_status(now=_FIXED_NOW, state_path=agy_state_file, allow_kv_fallback=False)
    assert status["status"] == "unknown"
    assert status["used_percent"] is None
    assert status["buckets"]["gemini-weekly"]["disabled"] is True


def test_given_missing_state_file_when_evaluated_then_status_is_unknown(agy_state_file: Path):
    status = agy_quota.read_agy_quota_status(now=_FIXED_NOW, state_path=agy_state_file, allow_kv_fallback=False)
    assert status["status"] == "unknown"
    assert status["buckets"] == {}
    assert status["used_percent"] is None


def test_given_stale_or_expired_reading_when_evaluated_then_status_is_stale_and_segment_empty(agy_state_file: Path):
    agy_quota.record_agy_statusline_payload(_sample_agy_payload(), now=_FIXED_NOW, state_path=agy_state_file)

    stale_now = _FIXED_NOW + timedelta(seconds=1801)
    status = agy_quota.read_agy_quota_status(now=stale_now, state_path=agy_state_file, allow_kv_fallback=False)
    assert status["status"] == "stale"
    assert (
        agy_quota.render_agy_statusline_segment(now=stale_now, state_path=agy_state_file, allow_kv_fallback=False) == ""
    )

    past_reset = datetime(2026, 7, 6, 8, 0, 0, tzinfo=UTC)
    expired = agy_quota.read_agy_quota_status(now=past_reset, state_path=agy_state_file, allow_kv_fallback=False)
    assert expired["status"] == "stale"
    assert expired["buckets"]["gemini-weekly"]["reason"] == "reset time has passed"


def test_given_partial_update_when_recorded_then_prior_bucket_timestamp_is_not_relabeled_fresh(agy_state_file: Path):
    first = _sample_agy_payload(
        extra_buckets={"gemini-5h": {"remaining_fraction": 0.80, "reset_in_seconds": 12000}},
    )
    agy_quota.record_agy_statusline_payload(first, now=_FIXED_NOW, state_path=agy_state_file)

    later = _FIXED_NOW + timedelta(minutes=10)
    second = _sample_agy_payload(remaining_fraction=0.90)
    agy_quota.record_agy_statusline_payload(second, now=later, state_path=agy_state_file)

    saved = json.loads(agy_state_file.read_text(encoding="utf-8"))
    assert saved["buckets"]["gemini-weekly"]["updated_at"] == "2026-07-01T12:10:00Z"
    assert saved["buckets"]["gemini-5h"]["updated_at"] == "2026-07-01T12:00:00Z"


def test_given_local_missing_and_kv_fresh_when_read_then_kv_reading_is_used(agy_state_file: Path, monkeypatch):
    kv_doc = agy_quota.parse_statusline_payload(_sample_agy_payload(), now=_FIXED_NOW)
    monkeypatch.setattr(agy_quota, "read_agy_quota_kv", lambda: kv_doc)

    status = agy_quota.read_agy_quota_status(now=_FIXED_NOW, state_path=agy_state_file, allow_kv_fallback=True)
    assert status["status"] == "ok"
    assert status["used_percent"] == pytest.approx(6.22)
    assert status["remaining_fraction"] == pytest.approx(0.9378)


def test_given_fresh_weekly_and_five_hour_buckets_when_rendered_then_both_appear_in_google_blue(agy_state_file: Path):
    payload = _sample_agy_payload(
        remaining_fraction=0.75,
        extra_buckets={"gemini-5h": {"remaining_fraction": 0.60, "reset_in_seconds": 10800}},
    )
    agy_quota.record_agy_statusline_payload(payload, now=_FIXED_NOW, state_path=agy_state_file)

    rendered = agy_quota.render_agy_statusline_segment(
        now=_FIXED_NOW,
        state_path=agy_state_file,
        allow_kv_fallback=False,
    )
    clean = _strip_ansi(rendered)
    assert "agyWk 25%" in clean
    assert "agy5h 40%" in clean
    assert "\033[1;38;2;66;133;244m" in rendered
    assert "\n" not in rendered


def test_given_agy_statusline_cli_when_invoked_with_stdin_then_persists_and_outputs_single_line(
    agy_state_file: Path, isolated_quota_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    now = datetime.now(UTC)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg-config"))
    monkeypatch.delenv("AI_SESSION_NAME", raising=False)
    monkeypatch.delenv("AI_CLI_SESSION_NAME", raising=False)
    qdb.record_quota_snapshot(usage_percent=42.0, reset_at=(now + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    monkeypatch.setattr(agy_quota, "publish_agy_quota", lambda **kwargs: False)
    payload = _sample_agy_payload(
        remaining_fraction=0.9378,
        reset_time=(now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        reset_in_seconds=5 * 86400,
    )
    payload["cwd"] = "/home/user/repo-alpha/.worktrees/session-wt-1"
    payload["workspace"] = {
        "current_dir": "/home/user/repo-alpha/.worktrees/session-wt-1",
        "project_dir": "/home/user/repo-alpha/.worktrees/session-wt-1",
    }

    result = CliRunner().invoke(
        _cli_group,
        ["quota", "render-statusline"],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line]
    assert len(lines) == 1
    clean = _strip_ansi(lines[0])
    parts = [part.strip() for part in clean.split("│")]
    assert "Argon (med)" in parts
    assert "session-wt-1" in parts
    assert "Gemini 4" not in clean
    assert "repo-alpha" not in clean
    assert "⎇" not in clean
    assert "Ultra" not in clean
    assert "14%" in clean
    assert "agyWk 6%" in clean
    assert "ccWk 42%" in clean
    assert clean.index("Argon (med)") < clean.index("session-wt-1") < clean.index("14%")
    assert clean.index("ccWk 42%") < clean.index("agyWk 6%")
    assert agy_state_file.is_file()


def test_given_malformed_stdin_when_render_statusline_runs_then_it_degrades_to_one_line(
    agy_state_file: Path, isolated_quota_db: Path
):
    result = CliRunner().invoke(_cli_group, ["quota", "render-statusline"], input="not json")
    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line]
    assert len(lines) == 1
    assert "--%" in _strip_ansi(lines[0])
    assert not agy_state_file.exists()


def test_given_fresh_agy_state_when_quota_status_json_runs_then_both_providers_are_emitted(
    agy_state_file: Path, isolated_quota_db: Path
):
    qdb.record_quota_snapshot(usage_percent=33.0, reset_at="2026-07-07T06:00:00Z")
    now = datetime.now(UTC)
    payload = _sample_agy_payload(
        remaining_fraction=0.88,
        reset_time=(now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        reset_in_seconds=3 * 86400,
    )
    agy_quota.record_agy_statusline_payload(payload, now=now, state_path=agy_state_file)

    res_json = CliRunner().invoke(_cli_group, ["quota", "status", "-j"])
    assert res_json.exit_code == 0, res_json.output
    doc = json.loads(res_json.output)
    assert doc["claude"]["latest_snapshot"]["usage_percent"] == pytest.approx(33.0)
    assert doc["agy"]["status"] == "ok"
    assert doc["agy"]["used_percent"] == pytest.approx(12.0)
    assert doc["agy"]["remaining_fraction"] == pytest.approx(0.88)

    res_text = CliRunner().invoke(_cli_group, ["quota", "status"])
    assert res_text.exit_code == 0, res_text.output
    assert "Antigravity (agy): 12.0% used (88.0% remaining; status: ok, plan: Ultra" in res_text.output


def test_given_agy_provider_flag_when_statusline_part_runs_then_it_emits_agy_segment(
    agy_state_file: Path,
):
    now = datetime.now(UTC)
    payload = _sample_agy_payload(
        remaining_fraction=0.70,
        reset_time=(now + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        reset_in_seconds=4 * 86400,
    )
    agy_quota.record_agy_statusline_payload(payload, now=now, state_path=agy_state_file)

    res = CliRunner().invoke(_cli_group, ["quota", "statusline-part", "-p", "agy"])
    assert res.exit_code == 0, res.output
    assert "agyWk 30%" in _strip_ansi(res.output)


def test_given_env_segment_agy_weekly_when_rendered_then_google_adapter_is_used(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_CLI_QUOTA_STATUSLINE_SEGMENT", "agy-weekly")
    monkeypatch.setenv("AI_CLI_QUOTA_STATUSLINE_PCT", "20")
    monkeypatch.delenv("AI_CLI_QUOTA_STATUSLINE_RESET", raising=False)
    rendered = quota._render_env_statusline_segment("agy-weekly")
    assert "agyWk 20%" in _strip_ansi(rendered)
    assert "\033[1;38;2;66;133;244m" in rendered


def test_given_fresh_agy_state_when_quota_publish_runs_then_agy_publisher_is_called(
    tmp_path: Path, agy_state_file: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    missing_cc = tmp_path / "missing-cc-quota.json"
    monkeypatch.setattr(quota, "_quota_state_settings", lambda: (missing_cc, 1800.0))
    called = []
    monkeypatch.setattr(agy_quota, "publish_agy_quota", lambda: called.append(True) or True)

    code = quota.quota_publish()
    assert code == 0
    assert called == [True]
    assert "agy snapshot sent" in capsys.readouterr().out


def test_given_xdg_state_home_when_agy_quota_settings_loaded_then_uses_ai_cli_utils_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from ai_cli import config as _config

    custom_state = tmp_path / "xdg-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(custom_state))
    monkeypatch.setattr(_config, "load_config", lambda *a, **kw: {"quota": {}})
    path, max_age = agy_quota.agy_quota_settings()
    assert path == _config.get_xdg_state_home() / "agy-quota.json"
    assert path.parent.name == "ai-cli-utils"
    assert max_age == 1800.0


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not available")
@pytest.mark.skipif(sys.platform == "win32", reason="statusline-command.sh requires POSIX bash")
def test_given_agy_quota_when_cc_statusline_runs_then_refreshes_in_background_without_hardcoded_path(tmp_path: Path):
    import time

    home = tmp_path / "home"
    home.mkdir()
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    val_file = tmp_path / "agy-val.txt"
    val_file.write_text("agyWk 12%\n", encoding="utf-8")
    fake_ai = bin_dir / "ai"
    fake_ai.write_text(
        "#!/usr/bin/env bash\n"
        f'if [[ "$*" == *"-p agy"* ]]; then cat "{val_file}"; '
        'elif [[ "$*" == *"statusline-part"* ]]; then echo "ccWk 40%"; fi\n',
        encoding="utf-8",
    )
    fake_ai.chmod(0o755)
    script = Path(__file__).resolve().parents[1] / "src" / "ai_cli" / "data" / "statusline-command.sh"
    sample_cc = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "context_window": {"used_percentage": 22, "total_input_tokens": 1000, "total_output_tokens": 200},
            "workspace": {"project_dir": "/tmp"},
        }
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "TMPDIR": str(tmpdir),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TMUX": "",
        "COLUMNS": "200",
        "GIT_BRANCH_CACHE": "main",
        "CC_BILLING_MODE": "subscription",
    }
    cache_file = tmpdir / f".ai-sl-agy-quota-{os.getuid()}"
    # 1. Cold start works with NO hardcoded ~/.local/state/ai-cli/agy-quota.json file and refreshes in background.
    res1 = subprocess.run(
        [posix_shell.require_bash(), str(script)],
        input=sample_cc,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert res1.returncode == 0, res1.stderr
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline and (
        not cache_file.is_file() or "agyWk 12%" not in cache_file.read_text(encoding="utf-8")
    ):
        time.sleep(0.05)
    assert cache_file.is_file() and "agyWk 12%" in cache_file.read_text(encoding="utf-8")

    # 2. Warm render serves cached segment immediately.
    res2 = subprocess.run(
        [posix_shell.require_bash(), str(script)],
        input=sample_cc,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    lines = [line for line in res2.stdout.splitlines() if line]
    assert len(lines) == 1
    assert "ccWk 40%" in res2.stdout
    assert "agyWk 12%" in res2.stdout

    # 3. Stale cache (45s old) serves stale value immediately while refreshing to new value in background.
    lock_file = tmpdir / f".ai-sl-agy-quota-lock-{os.getuid()}"
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline and lock_file.exists():
        time.sleep(0.05)
    val_file.write_text("agyWk 15%\n", encoding="utf-8")
    cache_file.write_text(f"{int(time.time()) - 45}\nagyWk 12%\n", encoding="utf-8")
    res3 = subprocess.run(
        [posix_shell.require_bash(), str(script)],
        input=sample_cc,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert res3.returncode == 0, res3.stderr
    assert "agyWk 12%" in res3.stdout
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline and "agyWk 15%" not in cache_file.read_text(encoding="utf-8"):
        time.sleep(0.05)
    assert "agyWk 15%" in cache_file.read_text(encoding="utf-8")


def test_given_fresh_agy_state_when_publish_agy_quota_runs_then_nats_subjects_and_kv_are_written(
    agy_state_file: Path, monkeypatch: pytest.MonkeyPatch
):
    now = datetime.now(UTC)
    payload = _sample_agy_payload(
        remaining_fraction=0.80,
        reset_time=(now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        reset_in_seconds=5 * 86400,
    )
    agy_quota.record_agy_statusline_payload(payload, now=now, state_path=agy_state_file)
    monkeypatch.setenv("AI_HOST", "box-1")
    published: list[tuple[str, dict]] = []
    kv_puts: list[tuple[str, dict]] = []

    class FakeKV:
        async def put(self, key: str, value: bytes) -> None:
            kv_puts.append((key, json.loads(value.decode())))

    class FakeJS:
        async def key_value(self, bucket: str) -> FakeKV:
            assert bucket == "core_state"
            return FakeKV()

    class FakeNATSClient:
        def __init__(self, servers):
            self.nc = object()
            self.js = FakeJS()

        async def connect(self):
            return None

        async def publish(self, subject: str, data: dict):
            published.append((subject, data))

        async def close(self):
            return None

    with (
        patch("ai_cli.messaging.NATSClient", FakeNATSClient),
        patch("ai_cli.config.load_config", return_value={"messaging": {"nats_servers": ["nats://127.0.0.1:4222"]}}),
    ):
        assert agy_quota.publish_agy_quota(now=now, state_path=agy_state_file) is True

    subjects = [s for s, _ in published]
    assert "quota.agy.snapshot" in subjects
    assert "hw.events.usage.agy.snapshot" in subjects
    kv_keys = [k for k, _ in kv_puts]
    assert "quota.agy.current.box-1" in kv_keys
    assert "quota.agy.current" in kv_keys


def test_given_fresh_and_stale_codex_cache_when_render_agy_statusline_runs_then_fresh_cxwk_is_included(
    tmp_path: Path, agy_state_file: Path, isolated_quota_db: Path, monkeypatch: pytest.MonkeyPatch
):
    now = datetime.now(UTC)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    cache = tmp_path / f".ai-sl-codexweeklypct-{uid}"
    cache.write_text(
        f"{int(now.timestamp())}\n"
        + json.dumps(
            {"used_percent": 65, "resets_at": int((now + timedelta(days=3)).timestamp()), "window_duration_mins": 10080}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(agy_quota, "publish_agy_quota", lambda **kwargs: False)
    payload = _sample_agy_payload(
        remaining_fraction=0.90,
        reset_time=(now + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        reset_in_seconds=4 * 86400,
    )
    line = agy_quota.render_agy_statusline(payload, now=now, state_path=agy_state_file, publish=False)
    clean = _strip_ansi(line)
    assert "agyWk 10%" in clean
    assert "cxWk 65%" in clean
    assert "\033[1;38;2;16;163;127m" in line

    # Stale cache (>900s) is omitted cleanly without failing.
    cache.write_text(
        f"{int(now.timestamp()) - 1200}\n" + json.dumps({"used_percent": 65}),
        encoding="utf-8",
    )
    stale_line = agy_quota.render_agy_statusline(payload, now=now, state_path=agy_state_file, publish=False)
    assert "cxWk" not in _strip_ansi(stale_line)


@pytest.mark.parametrize(
    ("payload", "expected_sym"),
    [
        ({"agent_state": "working"}, "▶"),
        ({"agent_state": "idle"}, "✓"),
        ({"agent_state": "error"}, "✗"),
        ({"agent_state": "idle", "tool_confirmation_pending": True}, "⏸"),
        ({}, "✦"),
    ],
)
def test_given_agy_state_payload_when_render_title_runs_then_plain_text_title_is_emitted(
    monkeypatch: pytest.MonkeyPatch, payload: dict, expected_sym: str
):
    monkeypatch.setenv("AI_SESSION_NAME", "myproject-wt-1")
    res = CliRunner().invoke(_cli_group, ["sessions", "render-title"], input=json.dumps(payload))
    assert res.exit_code == 0, res.output
    out = res.stdout.strip()
    assert out == f"{expected_sym} myproject-wt-1"
    assert "\033[" not in out


def test_given_no_session_name_and_malformed_stdin_when_render_title_runs_then_falls_back_cleanly(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("AI_SESSION_NAME", raising=False)
    monkeypatch.delenv("AI_CLI_SESSION_NAME", raising=False)
    res_wt = CliRunner().invoke(
        _cli_group,
        ["sessions", "render-title"],
        input=json.dumps({"agent_state": "working", "cwd": "/home/user/myproject/.worktrees/myproject-wt-1"}),
    )
    assert res_wt.exit_code == 0, res_wt.output
    assert res_wt.stdout.strip() == "▶ myproject-wt-1"

    res_bad = CliRunner().invoke(_cli_group, ["sessions", "render-title"], input="not json")
    assert res_bad.exit_code == 0, res_bad.output
    assert res_bad.stdout.strip().startswith("✦")


@pytest.mark.parametrize(
    ("model_payload", "expected"),
    [
        ({"id": "gemini-4-neon-medium"}, "Neon (med)"),
        ({"id": "gemini-4-hydrogen-high"}, "Hydrogen (high)"),
        ({"id": "gemini-4-carbon-low"}, "Carbon (low)"),
        ({"id": "gemini-4-neon-xhigh"}, "Neon (xhigh)"),
        ({"id": "gemini-4-neon"}, "Neon"),
        (
            {"id": "Gemini 4 Argon (Medium)", "display_name": "Gemini 4 Argon (Medium)", "effort": "medium"},
            "Argon (med)",
        ),
        ({"id": "gemini-4-hydrogen-high", "display_name": "G4 Hydrogen"}, "Hydrogen (high)"),
        ("G4 Neon (Low)", "Neon (low)"),
        ({}, "Antigravity"),
    ],
)
def test_given_model_payload_when_short_label_formatted_then_generation_prefix_stripped_and_effort_preserved(
    model_payload: dict | str, expected: str
):
    assert agy_quota._short_model_label({"model": model_payload}) == expected


def test_given_model_display_options_when_overridden_then_prefix_and_effort_toggles_apply():
    payload = {
        "model": {"id": "Gemini 4 Argon (Medium)", "display_name": "Gemini 4 Argon (Medium)", "effort": "medium"}
    }
    assert (
        agy_quota._short_model_label(payload, strip_generation_prefix=False, show_effort=True) == "Gemini 4 Argon (med)"
    )
    assert agy_quota._short_model_label(payload, strip_generation_prefix=True, show_effort=False) == "Argon"


def test_given_session_env_and_client_flags_when_rendered_then_session_and_plan_tier_follow_config(
    tmp_path: Path, agy_state_file: Path, isolated_quota_db: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_path = tmp_path / "statusline-config.json"
    monkeypatch.setenv("AI_SESSION_NAME", "demo-session-7")
    payload = _sample_agy_payload(remaining_fraction=0.80)
    payload["cwd"] = "/home/user/repo-alpha/.worktrees/wt-ignored"
    payload["workspace"] = {"current_dir": payload["cwd"], "project_dir": payload["cwd"]}

    default_line = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
        )
    )
    assert "demo-session-7" in default_line
    assert "repo-alpha" not in default_line
    assert "⎇" not in default_line
    assert "Ultra" not in default_line

    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "clients": {
                    "agy": {
                        "show_session": True,
                        "show_project": True,
                        "show_worktree_icon": True,
                        "show_plan_tier": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    opt_in_line = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
        )
    )
    assert "repo-alpha" in opt_in_line
    assert "⎇" in opt_in_line
    assert "Ultra" in opt_in_line


def test_given_notifications_snapshots_when_rendered_then_wake_unread_stale_fallback_and_storage_alert_work(
    tmp_path: Path, agy_state_file: Path, isolated_quota_db: Path, monkeypatch: pytest.MonkeyPatch
):
    monitor_dir = tmp_path / "inbox-monitor"
    monitor_dir.mkdir()
    sessions_dir = tmp_path / "agent-mail-sessions"
    sessions_dir.mkdir()
    alert_file = tmp_path / "storage.notice"
    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "paths": {
                    "inbox_monitor_dir": str(monitor_dir),
                    "agent_mail_sessions_dir": str(sessions_dir),
                    "storage_alert_file": str(alert_file),
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AI_SESSION_NAME", "demo-slot-1")
    payload = _sample_agy_payload(remaining_fraction=0.85)
    now_ts = int(_FIXED_NOW.timestamp())

    missing_line = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
        )
    )
    assert "⚡?" in missing_line

    snap = monitor_dir / "demo-slot-1.statusline.json"
    snap.write_text(
        json.dumps(
            {
                "schema": "fleet-inbox-statusline/v1",
                "at": now_ts - 30,
                "wake": "degraded",
                "gi": 1,
                "am": 2,
                "bz": 3,
                "ot": 1,
                "hd": 1,
            }
        ),
        encoding="utf-8",
    )
    alert_file.write_text(f"{now_ts + 300} storage-critical: disk / 96%\n", encoding="utf-8")
    fresh_raw = agy_quota.render_agy_statusline(
        payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
    )
    fresh_clean = _strip_ansi(fresh_raw)
    assert "disk / 96%" in fresh_clean
    assert "\033[31mdisk / 96%\033[0m" in fresh_raw
    assert "\033[33m⚡!\033[0m" in fresh_raw
    assert "\033[1;33m📬7 📥1 ✉2 🐝3 ot1 hd1\033[0m" in fresh_raw

    alert_file.write_text(f"{now_ts - 10} storage-critical: expired\n", encoding="utf-8")
    snap.write_text(
        json.dumps(
            {"schema": "fleet-inbox-statusline/v1", "at": now_ts - 10, "wake": "off", "gi": 0, "am": 0, "bz": 0}
        ),
        encoding="utf-8",
    )
    off_raw = agy_quota.render_agy_statusline(
        payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
    )
    assert "expired" not in _strip_ansi(off_raw)
    assert "\033[31m⚡off\033[0m" in off_raw
    assert "📬" not in _strip_ansi(off_raw)

    snap.write_text(
        json.dumps({"schema": "fleet-inbox-statusline/v1", "at": now_ts - 10, "wake": "on", "gi": 0, "am": 0, "bz": 0}),
        encoding="utf-8",
    )
    clean_on = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
        )
    )
    assert "⚡" not in clean_on
    assert "📬" not in clean_on

    snap.write_text(
        json.dumps({"schema": "fleet-inbox-statusline/v1", "at": now_ts - 240, "wake": "on", "gi": 2}),
        encoding="utf-8",
    )
    stale_no_fallback = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
        )
    )
    assert "⚡? 📬?" in stale_no_fallback

    fallback_snap = sessions_dir / "demo-slot-1.statusline.json"
    fallback_snap.write_text(json.dumps({"gi": 2, "am": 1, "bz": 0}), encoding="utf-8")
    stale_with_fallback = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
        )
    )
    assert "⚡? 📬3 📥2 ✉1" in stale_with_fallback

    fallback_snap.write_text(json.dumps({"class": "direct", "count": 4}), encoding="utf-8")
    legacy_fallback = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
        )
    )
    assert "⚡? 📬4" in legacy_fallback


def test_given_statusline_config_order_omit_and_thresholds_when_rendered_then_overrides_apply(
    tmp_path: Path, agy_state_file: Path, isolated_quota_db: Path, monkeypatch: pytest.MonkeyPatch
):
    xdg_cfg = tmp_path / "xdg-config"
    fleet_cfg = xdg_cfg / "ai-fleet" / "statusline-config.json"
    fleet_cfg.parent.mkdir(parents=True)
    fleet_cfg.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "thresholds": {"context": {"yellow_at": 10, "red_at": 15}},
                "order": ["context", "model", "agy-weekly", "clock"],
                "omit": ["clock"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    payload = _sample_agy_payload(remaining_fraction=0.75)
    payload["context_window"]["used_percentage"] = 12.0

    raw = agy_quota.render_agy_statusline(payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False)
    clean = _strip_ansi(raw)
    parts = [part.strip() for part in clean.split("│")]
    assert len(parts) == 3
    assert "12%" in parts[0]
    assert "\033[33m12%\033[0m" in raw
    assert parts[1] == "Argon (med)"
    assert parts[2].startswith("agyWk 25%")

    fleet_cfg.write_text("{not-valid-json", encoding="utf-8")
    fallback_line = _strip_ansi(
        agy_quota.render_agy_statusline(payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False)
    )
    assert "Argon (med)" in fallback_line
    assert "12%" in fallback_line


def test_given_all_canonical_segments_when_rendered_then_every_segment_id_is_handled_and_in_order(
    tmp_path: Path, agy_state_file: Path, isolated_quota_db: Path, monkeypatch: pytest.MonkeyPatch
):
    assert set(agy_quota.DEFAULT_STATUSLINE_ORDER).issubset(set(agy_quota.SEGMENT_RENDERERS))

    now_ts = int(_FIXED_NOW.timestamp())
    monitor_dir = tmp_path / "inbox-monitor"
    monitor_dir.mkdir()
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / "12345678-abcd-4ef0-8123-456789abcdef.slug").write_text("ptr-slug-1\n", encoding="utf-8")
    (monitor_dir / "ptr-slug-1.statusline.json").write_text(
        json.dumps({"schema": "inbox-statusline/v1", "at": now_ts - 5, "wake": "on", "gi": 1, "bz": 2}),
        encoding="utf-8",
    )
    claude_cache = tmp_path / "claude-weekly.cache"
    claude_cache.write_text(f"{now_ts}\nccWk 38% → -4%\n", encoding="utf-8")
    claude_state = tmp_path / "claude-quota.json"
    claude_state.write_text(
        json.dumps(
            {
                "seven_day_pct": 38,
                "seven_day_reset": now_ts + 3 * 86400,
                "seven_day_updated_at": _FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "five_hour_pct": 22,
                "five_hour_reset": now_ts + 7200,
                "five_hour_updated_at": _FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    codex_cache = tmp_path / "codex-weekly.cache"
    codex_cache.write_text(
        f"{now_ts}\n"
        + json.dumps(
            {
                "used_percent": 55,
                "resets_at": now_ts + 4 * 86400,
                "window_duration_mins": 10080,
                "five_hour": {"used_percent": 18, "resets_at": now_ts + 5400, "window_duration_mins": 300},
            }
        ),
        encoding="utf-8",
    )
    banked_cache = tmp_path / "banked-resets.cache"
    banked_cache.write_text(f"{now_ts}\n🎟2\n", encoding="utf-8")
    spend_file = tmp_path / "api-spend"
    spend_file.write_text(f"{now_ts}\n1.25\n9.50\n42.00\n", encoding="utf-8")
    cache_hit_file = tmp_path / "cache-hit"
    cache_hit_file.write_text(f"{now_ts}\n87\n", encoding="utf-8")
    tip_file = tmp_path / "tips.txt"
    tip_file.write_text("Press Ctrl+R to search\n", encoding="utf-8")

    cfg_path = tmp_path / "statusline-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "paths": {
                    "inbox_monitor_dir": str(monitor_dir),
                    "agent_mail_sessions_dir": str(sessions_dir),
                    "claude_weekly_cache": str(claude_cache),
                    "claude_quota_state_file": str(claude_state),
                    "codex_weekly_cache": str(codex_cache),
                    "banked_resets_cache": str(banked_cache),
                    "api_spend_file": str(spend_file),
                    "cache_hit_file": str(cache_hit_file),
                    "tip_file": str(tip_file),
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AI_SESSION_NAME", "env-slot-9")
    payload = _sample_agy_payload(
        remaining_fraction=0.80,
        extra_buckets={"gemini-5h": {"remaining_fraction": 0.70, "reset_in_seconds": 9000}},
    )
    raw = agy_quota.render_agy_statusline(
        payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=cfg_path
    )
    clean = _strip_ansi(raw)
    expected_sequence = [
        "Argon (med)",
        "env-slot-9",
        "14%",
        "ccWk 38%",
        "cxWk 55%",
        "agyWk 20%",
        "📬3 📥1 🐝2",
        "🎟2",
        "cc5h 22%",
        "cx5h 18%",
        "agy5h 30%",
        "$1.25",
        "Σ24h $9.50",
        "Σ7d $42.00",
        "↑87%",
        "Press Ctrl+R to search",
    ]
    positions = [clean.index(token) for token in expected_sequence]
    assert positions == sorted(positions)
    assert clean.count("ccWk") == 1
    assert clean.count("cxWk") == 1
    assert clean.count("agyWk") == 1
    assert "↻" in clean

    standalone_cfg = tmp_path / "standalone-reset.json"
    standalone_cfg.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "order": ["agy-weekly-reset", "codex-weekly-reset", "claude-weekly-reset"],
                "paths": {
                    "claude_quota_state_file": str(claude_state),
                    "codex_weekly_cache": str(codex_cache),
                },
            }
        ),
        encoding="utf-8",
    )
    reset_only = _strip_ansi(
        agy_quota.render_agy_statusline(
            payload, now=_FIXED_NOW, state_path=agy_state_file, publish=False, config_path=standalone_cfg
        )
    )
    assert "agyWk ↻" in reset_only
    assert "cxWk ↻" in reset_only
    assert "ccWk ↻" in reset_only
