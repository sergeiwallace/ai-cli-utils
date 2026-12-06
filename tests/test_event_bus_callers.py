"""Every NATS caller goes through ``open_bus()``: the boundary, the local backend end to end, and failure."""

import os
import queue
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli.config import config_file_text, get_xdg_state_home

SOURCE = Path(__file__).resolve().parent.parent / "src" / "ai_cli"
RAW_CLIENT_USE = re.compile(r"NATSClient\(|\.nc\.|\.js\.")
CHILD_TIMEOUT = 120
CLI = "from ai_cli.main import cli; cli()"


def _write_config(text: str) -> None:
    path = Path(config_file_text())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _bus_db() -> Path:
    return get_xdg_state_home() / "bus" / "events.db"


def _ai(*args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", CLI, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=CHILD_TIMEOUT,
        check=False,
    )


def _wait_for_consumer(name: str, child: subprocess.Popen) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if child.poll() is not None:
            pytest.fail(f"the consumer process exited with {child.returncode} before subscribing")
        try:
            with sqlite3.connect(_bus_db()) as conn:
                if conn.execute("SELECT 1 FROM consumers WHERE name = ?", (name,)).fetchone():
                    return
        except sqlite3.Error:
            pass
        time.sleep(0.05)
    pytest.fail(f"durable consumer {name} was never created")


def _lines(stream) -> queue.Queue:
    lines: queue.Queue = queue.Queue()

    def pump() -> None:
        for line in stream:
            lines.put(line)

    threading.Thread(target=pump, daemon=True).start()
    return lines


def _read_until(lines: queue.Queue, marker: str) -> list[str]:
    seen: list[str] = []
    deadline = time.monotonic() + CHILD_TIMEOUT
    while time.monotonic() < deadline:
        try:
            line = lines.get(timeout=0.5)
        except queue.Empty:
            continue
        seen.append(line)
        if marker in line:
            return seen
    pytest.fail(f"never saw {marker!r}; output was {seen}")


@pytest.fixture
def local_bus_host(tmp_path, monkeypatch):
    """State, and so the bus database, under ``tmp_path``; the config selects the local backend."""
    for name in ("XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "state"))
    return tmp_path


def _child_env(tmp_path: Path) -> dict:
    """The test's isolated environment, unbuffered, with ``ssh`` unable to reach any host.

    Platform-specific: Windows resolves a bare ``ssh`` only to ``ssh.exe``, so there the
    OpenSSH directory leaves PATH; elsewhere a stub ``ssh`` that exits 255 comes first.
    """
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    if sys.platform == "win32":
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if "openssh" not in p.lower())
    else:
        stub = tmp_path / "bin"
        stub.mkdir()
        ssh = stub / "ssh"
        ssh.write_text("#!/bin/sh\nexit 255\n", encoding="utf-8")
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
        env["PATH"] = f"{stub}{os.pathsep}{env['PATH']}"
    return env


class TestBoundary:
    def test_given_the_package_source_when_scanned_then_only_the_messaging_and_bus_modules_touch_the_raw_client(self):
        offenders = sorted(
            f"{path.relative_to(SOURCE)}:{number}"
            for path in SOURCE.rglob("*.py")
            if path.name not in {"messaging.py", "event_bus.py"}
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
            if RAW_CLIENT_USE.search(line)
        )

        assert offenders == []


class TestLocalBackendEndToEnd:
    def test_given_backend_local_when_sync_push_runs_then_the_sync_watch_process_pulls(self, local_bus_host):
        tmp_path = local_bus_host
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
        _write_config(
            '[messaging]\nbackend = "local"\n\n[messaging.local]\npoll_seconds = 0.2\n\n'
            f"[sync]\nremote_host = 'user@sync-host.invalid'\nremote_url = '{remote.as_uri()}'\n"
            f"staging_dir = '{(tmp_path / 'staging').as_posix()}'\n"
        )
        home = Path.home()
        (home / "projects" / "myproject").mkdir(parents=True)
        from ai_cli.sync import get_local_prefix

        memory = home / ".claude" / "projects" / f"{get_local_prefix()}myproject" / "memory"
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("# myproject\n", encoding="utf-8")
        env = _child_env(tmp_path)

        watcher = subprocess.Popen(
            [sys.executable, "-c", CLI, "sync", "watch", "--verbose"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            env=env,
        )
        try:
            lines = _lines(watcher.stdout)
            _wait_for_consumer("sync-watch", watcher)

            pushed = _ai("sync", "push", "--force", env=env)
            assert pushed.returncode == 0, pushed.stdout + pushed.stderr

            seen = _read_until(lines, "pull complete")
        finally:
            watcher.terminate()
            watcher.wait(timeout=CHILD_TIMEOUT)

        assert any("sync.pull.requested from" in line for line in seen), seen

    def test_given_backend_local_when_quota_publish_runs_then_the_statusline_shows_the_published_reading(
        self, local_bus_host
    ):
        tmp_path = local_bus_host
        state_file = tmp_path / "quota-state.json"
        now = time.time()
        state_file.write_text(
            '{"seven_day_pct": 42.0, '
            f'"seven_day_reset": {now + 3600}, '
            f'"seven_day_updated_at": "{datetime.fromtimestamp(now, UTC).isoformat()}"}}',
            encoding="utf-8",
        )
        _write_config(f"[messaging]\nbackend = \"local\"\n\n[quota]\nstate_file = '{state_file.as_posix()}'\n")
        env = _child_env(tmp_path)

        published = _ai("quota", "publish", env=env)
        assert published.returncode == 0, published.stdout + published.stderr
        assert "seven-day 42.0% sent" in published.stdout

        shown = _ai("quota", "statusline-part", env=env)

        assert shown.returncode == 0, shown.stderr
        assert "42%" in shown.stdout


PUBLISHERS = [
    pytest.param(["internal", "publish-event", "session-1", "started"], id="publish-event"),
    pytest.param(["internal", "publish-heartbeat", "session-1", '{"status": "WORKING"}'], id="publish-heartbeat"),
    pytest.param(["internal", "publish-session-event", "session-1", "started"], id="publish-session-event"),
    pytest.param(["internal", "publish", "sync.pull.requested", '{"machine": "myhost"}'], id="publish"),
]


class TestUnavailableBus:
    @pytest.fixture
    def unusable_local_bus(self, local_bus_host):
        """The bus directory's path is taken by a file, so the database cannot be opened."""
        _write_config('[messaging]\nbackend = "local"\n')
        bus_dir = get_xdg_state_home() / "bus"
        bus_dir.parent.mkdir(parents=True, exist_ok=True)
        bus_dir.write_text("not a directory", encoding="utf-8")

    @pytest.fixture
    def invalid_backend(self, local_bus_host):
        _write_config('[messaging]\nbackend = "redis"\n')

    @pytest.mark.parametrize("bus", ["unusable_local_bus", "invalid_backend"])
    @pytest.mark.parametrize("argv", PUBLISHERS)
    def test_given_the_bus_unavailable_when_an_internal_publisher_runs_then_it_exits_zero(
        self, request, bus, argv, monkeypatch
    ):
        request.getfixturevalue(bus)
        from ai_cli.main import cli

        monkeypatch.setattr(sys, "argv", ["ai", *argv])
        with patch("ai_cli.session_restart.schedule_auto"), pytest.raises(SystemExit) as exited:
            cli()

        assert exited.value.code == 0

    @pytest.mark.parametrize("bus", ["unusable_local_bus", "invalid_backend"])
    def test_given_the_bus_unavailable_when_quota_publish_runs_then_it_exits_zero_and_reports_the_reading(
        self, request, bus, tmp_path, capsys
    ):
        request.getfixturevalue(bus)
        state_file = tmp_path / "quota-state.json"
        now = time.time()
        state_file.write_text(
            '{"seven_day_pct": 42.0, '
            f'"seven_day_reset": {now + 3600}, '
            f'"seven_day_updated_at": "{datetime.fromtimestamp(now, UTC).isoformat()}"}}',
            encoding="utf-8",
        )
        config = Path(config_file_text())
        config.write_text(
            config.read_text(encoding="utf-8") + f"\n[quota]\nstate_file = '{state_file.as_posix()}'\n",
            encoding="utf-8",
        )
        from ai_cli.quota import quota_publish

        assert quota_publish() == 0
        assert "seven-day 42.0% sent" in capsys.readouterr().out

    @pytest.mark.parametrize("bus", ["unusable_local_bus", "invalid_backend"])
    def test_given_the_bus_unavailable_when_telemetry_records_an_event_then_it_still_returns_true(self, request, bus):
        request.getfixturevalue(bus)
        from ai_cli.telemetry import record_event

        with patch("ai_cli.telemetry._is_enabled", return_value=True):
            assert record_event("click", {"button": "save"}) is True
