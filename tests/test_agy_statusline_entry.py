"""Regression tests for the fast Antigravity statusline/title CLI entry path and bounded publish."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli import agy_quota

FORBIDDEN_FAST_IMPORTS = (
    "ai_cli.main",
    "ai_cli.live_sessions",
    "ai_cli.transport",
    "ai_cli.session_launch",
    "portalocker",
)


def _sample_payload(now: datetime) -> dict[str, object]:
    return {
        "session_id": "test-session-1",
        "agent_state": "working",
        "model": "gemini",
        "cwd": "/home/user/myproject",
        "quota": {
            "gemini-weekly": {
                "remaining_fraction": 0.75,
                "reset_time": (now + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "reset_in_seconds": 4 * 86400,
            }
        },
    }


def test_given_entry_module_run_as_script_when_render_title_runs_then_emits_title(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "AI_SESSION_NAME": "session-1",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "ai_cli._entry", "sessions", "render-title"],
        input=json.dumps({"agent_state": "working"}),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "▶ session-1"


def test_given_render_statusline_args_when_entry_runs_then_emits_statusline_without_importing_main_or_portalocker(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    payload = _sample_payload(now)
    payload.pop("quota")
    meta_path = tmp_path / "meta.json"
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from ai_cli._entry import main\n"
        "try:\n"
        "    main(['quota', 'render-statusline'])\n"
        "except SystemExit as exc:\n"
        "    rc = exc.code\n"
        "else:\n"
        "    rc = 0\n"
        f"loaded = [m for m in {FORBIDDEN_FAST_IMPORTS!r} if m in sys.modules]\n"
        f"Path({str(meta_path)!r}).write_text(json.dumps({{'rc': rc, 'loaded': loaded}}), encoding='utf-8')\n"
    )
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "AI_SESSION_NAME": "session-1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["rc"] == 0
    assert meta["loaded"] == [], f"fast path imported heavy modules: {meta['loaded']}"
    assert "session-1" in proc.stdout


def test_given_render_title_args_when_entry_runs_then_emits_title_without_importing_main_or_portalocker(
    tmp_path: Path,
) -> None:
    code = (
        "import json, sys\n"
        "from ai_cli._entry import main\n"
        "try:\n"
        "    main(['sessions', 'render-title'])\n"
        "except SystemExit as exc:\n"
        "    rc = exc.code\n"
        "else:\n"
        "    rc = 0\n"
        f"loaded = [m for m in {FORBIDDEN_FAST_IMPORTS!r} if m in sys.modules]\n"
        "sys.stderr.write(json.dumps({'rc': rc, 'loaded': loaded}))\n"
    )
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "AI_SESSION_NAME": "session-1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps({"agent_state": "working"}),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    meta = json.loads(proc.stderr)
    assert meta["rc"] == 0
    assert meta["loaded"] == [], f"fast path imported heavy modules: {meta['loaded']}"
    assert proc.stdout.strip() == "▶ session-1"


def test_given_help_flag_for_render_statusline_when_entry_runs_then_falls_through_to_click_cli() -> None:
    code = (
        "import sys\n"
        "from ai_cli._entry import main\n"
        "sys.argv = ['ai', 'quota', 'render-statusline', '--help']\n"
        "main()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "render-statusline" in proc.stdout


def test_given_stalled_nats_bus_when_publish_agy_quota_runs_then_it_returns_false_within_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    state_file = tmp_path / "agy-quota.json"
    agy_quota.record_agy_statusline_payload(_sample_payload(now), now=now, state_path=state_file)
    monkeypatch.setenv("AI_HOST", "box-1")

    connect_called = False

    class StalledBus:
        async def connect(self) -> bool:
            nonlocal connect_called
            connect_called = True
            await asyncio.sleep(2.5)
            return True

        async def close(self) -> None:
            await asyncio.sleep(2.5)

    with (
        patch("ai_cli.event_bus.open_bus", return_value=StalledBus()),
        patch("ai_cli.config.load_config", return_value={"messaging": {"nats_servers": ["nats://127.0.0.1:4222"]}}),
    ):
        t0 = time.monotonic()
        sent = agy_quota.publish_agy_quota(now=now, state_path=state_file, timeout_s=0.15)
        elapsed = time.monotonic() - t0

    assert connect_called is True
    assert sent is False
    assert elapsed < 0.8, f"publish_agy_quota hung past timeout: {elapsed:.2f}s"


def test_given_stalled_nats_bus_when_render_agy_statusline_runs_then_it_completes_within_statusline_publish_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    state_file = tmp_path / "agy-quota.json"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("AI_SESSION_NAME", "session-1")
    monkeypatch.setenv("AI_HOST", "box-1")
    connect_called = False

    class StalledBus:
        async def connect(self) -> bool:
            nonlocal connect_called
            connect_called = True
            await asyncio.sleep(2.5)
            return True

        async def close(self) -> None:
            await asyncio.sleep(2.5)

    with (
        patch("ai_cli.event_bus.open_bus", return_value=StalledBus()),
        patch("ai_cli.config.load_config", return_value={"messaging": {"nats_servers": ["nats://127.0.0.1:4222"]}}),
    ):
        t0 = time.monotonic()
        line = agy_quota.render_agy_statusline(
            _sample_payload(now),
            now=now,
            state_path=state_file,
            publish=True,
        )
        elapsed = time.monotonic() - t0

    assert connect_called is True
    assert "session-1" in line
    assert elapsed < 1.5, f"render_agy_statusline stalled on publish: {elapsed:.2f}s"
