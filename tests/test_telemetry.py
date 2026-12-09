"""Tests for telemetry module."""

import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

from ai_cli.telemetry import _get_machine_id, _is_enabled, init_db, record_event, write_event


def test_given_a_new_db_when_events_are_written_then_each_persists_with_its_fields_in_wal_mode(tmp_path):
    conn = init_db(tmp_path / "test.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        write_event(
            conn, "telemetry.action.click", {"button": "save"}, machine="test-host", session="c-session-1", ts=1000.0
        )
        for i in range(4):
            write_event(conn, f"telemetry.action.event{i}", {"i": i}, machine="host", ts=float(i))
        rows = conn.execute("SELECT ts, subject, machine, session, data FROM events ORDER BY id").fetchall()
    finally:
        conn.close()
    assert len(rows) == 5
    ts, subject, machine, session, data = rows[0]
    assert (ts, subject, machine, session, json.loads(data)) == (
        1000.0,
        "telemetry.action.click",
        "test-host",
        "c-session-1",
        {"button": "save"},
    )


class TestRecordEvent:
    def test_record_event_when_disabled_then_returns_false(self):
        with patch("ai_cli.telemetry._is_enabled", return_value=False):
            result = record_event("click", {"button": "save"})
        assert result is False

    def test_record_event_when_enabled_then_writes_to_db(self, tmp_path):
        db_path = tmp_path / "test.db"
        with patch("ai_cli.telemetry._is_enabled", return_value=True):
            with patch("ai_cli.telemetry._DB_PATH", db_path):
                with patch("ai_cli.telemetry._get_machine_id", return_value="test"):
                    # Mock NATS to avoid connection
                    from nats.errors import NoServersError

                    with patch("nats.connect", side_effect=NoServersError):
                        with patch("asyncio.sleep"):
                            result = record_event("click", {"button": "save"})

        assert result is True
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT subject, data FROM events").fetchone()
        assert row[0] == "telemetry.action.click"
        assert json.loads(row[1]) == {"button": "save"}
        conn.close()


def test_given_telemetry_configs_when_checking_enabled_then_only_an_explicit_false_disables_it():
    rows = [
        ({"return_value": {"telemetry": {"enabled": True}}}, True),
        ({"return_value": {"telemetry": {"enabled": False}}}, False),
        ({"return_value": {}}, True),
        ({"side_effect": RuntimeError("broken")}, True),
    ]
    got = []
    for answer, _ in rows:
        with patch("ai_cli.config.load_config", **answer):
            got.append((answer, _is_enabled()))
    assert got == rows


def test_given_ai_host_set_or_nothing_identifying_the_machine_when_naming_it_then_never_the_hostname(
    tmp_path, monkeypatch
):
    """The hostname is the last resort, not the identity: see ai_cli.config."""
    import socket

    monkeypatch.setattr(socket, "gethostname", lambda: "ip-192-0-2-17")
    no_marker = {"machine": {"marker_file": str(tmp_path / "no-such-marker")}}
    monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: no_marker)
    monkeypatch.setenv("AI_HOST", "some-machine")
    assert _get_machine_id() == "some-machine"
    monkeypatch.delenv("AI_HOST")
    assert _get_machine_id() == "unknown"


class TestRecordEventExceptions:
    def test_record_event_when_init_db_raises_then_still_returns_true(self, tmp_path):
        """Lines 107-108: SQLite exception path in record_event."""
        with patch("ai_cli.telemetry._is_enabled", return_value=True):
            with patch("ai_cli.telemetry.init_db", side_effect=sqlite3.OperationalError("disk full")):
                with patch("ai_cli.telemetry._get_machine_id", return_value="test"):
                    with patch("ai_cli.messaging.NATSClient", side_effect=Exception("no nats")):
                        result = record_event("click", {"button": "save"})
        assert result is True


class TestTelemetryWriter:
    def test_telemetry_writer_when_already_running_then_returns_2(self):
        with patch("ai_cli.sync._acquire_pid_file", return_value=False):
            from ai_cli.telemetry import telemetry_writer

            result = telemetry_writer()
        assert result == 2

    def test_telemetry_writer_when_nats_unavailable_then_returns_1(self, tmp_path):
        mock_client = MagicMock()
        mock_client.nc = None
        mock_client.close = AsyncMock()

        async def fake_connect():
            pass  # nc stays None

        mock_client.connect = fake_connect

        with (
            patch("ai_cli.sync._acquire_pid_file", return_value=True),
            patch("ai_cli.sync._release_pid_file"),
            patch("ai_cli.messaging.NATSClient", return_value=mock_client),
            patch("ai_cli.telemetry.init_db") as mock_init_db,
        ):
            mock_conn = MagicMock()
            mock_init_db.return_value = mock_conn

            from ai_cli.telemetry import telemetry_writer

            result = telemetry_writer()
        assert result == 1
        mock_conn.close.assert_called_once()

    def test_telemetry_writer_when_interrupt_then_returns_0(self, tmp_path):
        mock_client = MagicMock()
        mock_client.nc = None
        mock_client.close = AsyncMock()

        async def fake_connect():
            mock_client.nc = MagicMock()

        async def fake_subscribe(*args, **kwargs):
            raise KeyboardInterrupt

        mock_client.connect = fake_connect
        mock_client.subscribe_durable = fake_subscribe

        with (
            patch("ai_cli.sync._acquire_pid_file", return_value=True),
            patch("ai_cli.sync._release_pid_file") as mock_release,
            patch("ai_cli.messaging.NATSClient", return_value=mock_client),
            patch("ai_cli.telemetry.init_db") as mock_init_db,
        ):
            mock_conn = MagicMock()
            mock_init_db.return_value = mock_conn

            from ai_cli.telemetry import telemetry_writer

            result = telemetry_writer()
        assert result == 0
        mock_conn.close.assert_called_once()
        mock_release.assert_called_with("telemetry-writer")

    def test_telemetry_writer_when_event_received_then_writes_to_db(self, tmp_path):
        """Covers lines 139-149 (on_event body) and 158 (return True after subscribe_durable)."""
        mock_client = MagicMock()
        mock_client.nc = None
        mock_client.close = AsyncMock()

        async def fake_connect():
            mock_client.nc = MagicMock()

        async def fake_subscribe_durable(subject, consumer, callback):
            # Invoke on_event with a valid event — covers lines 139-147
            await callback(
                {
                    "subject": "telemetry.action.click",
                    "data": {"btn": "ok"},
                    "machine": "host",
                    "session": "c-session-1",
                    "ts": 1234.0,
                }
            )
            # Returns without blocking — covers line 158 (return True)

        mock_client.connect = fake_connect
        mock_client.subscribe_durable = fake_subscribe_durable

        db_path = tmp_path / "test.db"

        with (
            patch("ai_cli.sync._acquire_pid_file", return_value=True),
            patch("ai_cli.sync._release_pid_file"),
            patch("ai_cli.messaging.NATSClient", return_value=mock_client),
            patch("ai_cli.telemetry._DB_PATH", db_path),
        ):
            from ai_cli.telemetry import telemetry_writer

            result = telemetry_writer()

        assert result == 0
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT subject FROM events").fetchone()
        assert row[0] == "telemetry.action.click"
        conn.close()

    def test_telemetry_writer_when_write_event_raises_then_logs_error(self, tmp_path, capsys):
        """Covers lines 148-149: except Exception in on_event."""
        mock_client = MagicMock()
        mock_client.nc = None
        mock_client.close = AsyncMock()

        async def fake_connect():
            mock_client.nc = MagicMock()

        async def fake_subscribe_durable(subject, consumer, callback):
            await callback({"subject": "test"})

        mock_client.connect = fake_connect
        mock_client.subscribe_durable = fake_subscribe_durable

        db_path = tmp_path / "test.db"

        with (
            patch("ai_cli.sync._acquire_pid_file", return_value=True),
            patch("ai_cli.sync._release_pid_file"),
            patch("ai_cli.messaging.NATSClient", return_value=mock_client),
            patch("ai_cli.telemetry._DB_PATH", db_path),
            patch("ai_cli.telemetry.write_event", side_effect=Exception("db error")),
        ):
            from ai_cli.telemetry import telemetry_writer

            telemetry_writer()

        assert "write error" in capsys.readouterr().err
