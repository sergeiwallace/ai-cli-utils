"""Tests for the event-bus seam: ``open_bus()`` backend selection and ``NatsBus`` parity."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from nats.errors import NoServersError
from nats.js.errors import KeyNotFoundError

from ai_cli.config import config_file_text, get_xdg_state_home
from ai_cli.event_bus import LocalBus, NatsBus, open_bus
from ai_cli.messaging import NATSClient

pytestmark = pytest.mark.auto_bus_backend


class _RecordingKeyValue:
    def __init__(self, log: list, store: dict) -> None:
        self._log = log
        self._store = store

    async def put(self, key, value):
        self._log.append(("kv.put", key, json.loads(value)))
        self._store[key] = value
        return 1

    async def get(self, key):
        self._log.append(("kv.get", key))
        if key not in self._store:
            raise KeyNotFoundError

        class _Entry:
            value = self._store[key]

        return _Entry()


class _RecordingJetStream:
    def __init__(self, log: list, store: dict) -> None:
        self._log = log
        self._store = store

    async def find_stream_name_by_subject(self, subject):
        self._log.append(("js.find_stream", subject))
        raise Exception("stream not found")

    async def add_stream(self, name, subjects):
        self._log.append(("js.add_stream", name, list(subjects)))

    async def publish(self, subject, data):
        self._log.append(("js.publish", subject, json.loads(data)))

    async def subscribe(self, subject, durable, cb):
        self._log.append(("js.subscribe", subject, durable))

    async def key_value(self, bucket):
        self._log.append(("js.key_value", bucket))
        return _RecordingKeyValue(self._log, self._store)


class _RecordingNats:
    """Stands in for the object ``nats.connect`` returns, recording every call made on it."""

    def __init__(self) -> None:
        self.log: list = []
        self.store: dict = {}
        self._js = _RecordingJetStream(self.log, self.store)

    def jetstream(self):
        return self._js

    async def publish(self, subject, data):
        self.log.append(("nc.publish", subject, json.loads(data)))

    async def subscribe(self, subject, cb):
        self.log.append(("nc.subscribe", subject))

    async def close(self):
        self.log.append(("nc.close",))


def _write_config(text: str) -> None:
    path = Path(config_file_text())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run_recorded(operation, servers=None) -> tuple[list, list]:
    """Run ``operation`` against a recording NATS connection; return its call log and connect servers."""
    fake = _RecordingNats()
    connect = AsyncMock(return_value=fake)

    async def run():
        with patch("nats.connect", new=connect), patch("asyncio.sleep", side_effect=asyncio.CancelledError):
            await operation()

    asyncio.run(run())
    return fake.log, [call.kwargs["servers"] for call in connect.await_args_list]


async def _noop_callback(data):
    return None


class TestOpenBusBackendSelection:
    def test_given_backend_nats_when_open_bus_then_returns_nats_bus_with_configured_servers(self):
        bus = open_bus({"messaging": {"backend": "nats", "nats_servers": ["nats://192.0.2.10:4222"]}})

        assert isinstance(bus, NatsBus)
        assert isinstance(bus.client, NATSClient)
        assert bus.client.servers == ["nats://192.0.2.10:4222"]

    def test_given_backend_nats_when_published_then_connects_to_configured_servers(self):
        config = {"messaging": {"backend": "nats", "nats_servers": ["nats://192.0.2.10:4222"]}}

        async def operation():
            await open_bus(config).publish("sync.pull.requested", {"machine": "myhost"})

        _log, servers = _run_recorded(operation)

        assert servers == [["nats://192.0.2.10:4222"]]

    def test_given_no_nats_servers_when_open_bus_then_uses_localhost_default(self):
        bus = open_bus({"messaging": {"backend": "nats"}})

        assert bus.client.servers == ["nats://localhost:4222"]

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    def test_given_backend_auto_on_posix_when_open_bus_then_returns_nats_bus(self, platform, monkeypatch):
        monkeypatch.setattr("sys.platform", platform)

        assert isinstance(open_bus({"messaging": {"backend": "auto"}}), NatsBus)

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    def test_given_no_backend_key_on_posix_when_open_bus_then_auto_returns_nats_bus(self, platform, monkeypatch):
        monkeypatch.setattr("sys.platform", platform)

        assert isinstance(open_bus({}), NatsBus)

    def test_given_backend_auto_on_windows_when_open_bus_then_returns_local_bus(self, monkeypatch):
        monkeypatch.setattr("sys.platform", "win32")

        bus = open_bus({"messaging": {"backend": "auto"}})

        assert isinstance(bus, LocalBus)

    def test_given_backend_local_when_open_bus_then_returns_local_bus_in_the_state_directory_with_defaults(self):
        bus = open_bus({"messaging": {"backend": "local"}})

        assert isinstance(bus, LocalBus)
        assert bus.path == get_xdg_state_home() / "bus" / "events.db"
        assert (bus.retention_days, bus.max_events, bus.poll_seconds) == (7, 100000, 2.0)

    def test_given_local_settings_in_the_config_file_when_open_bus_then_the_bus_uses_them(self):
        _write_config(
            '[messaging]\nbackend = "local"\n\n[messaging.local]\n'
            "retention_days = 2\nmax_events = 50\npoll_seconds = 0.5\n"
        )

        bus = open_bus()

        assert (bus.retention_days, bus.max_events, bus.poll_seconds) == (2, 50, 0.5)

    @pytest.mark.parametrize(
        ("key", "value"),
        [("retention_days", 0), ("max_events", -1), ("max_events", 1.5), ("poll_seconds", "2"), ("poll_seconds", True)],
    )
    def test_given_an_invalid_local_setting_when_open_bus_then_raises_value_error_naming_it(self, key, value):
        with pytest.raises(ValueError, match=f"messaging.local.{key}"):
            open_bus({"messaging": {"backend": "local", "local": {key: value}}})

    @pytest.mark.parametrize("value", ["redis", "", "NATS", 3, None])
    def test_given_unknown_backend_when_open_bus_then_raises_value_error_naming_allowed_values(self, value):
        with pytest.raises(ValueError, match="auto") as excinfo:
            open_bus({"messaging": {"backend": value}})

        message = str(excinfo.value)
        assert "nats" in message
        assert "local" in message

    def test_given_config_file_changes_backend_when_open_bus_called_twice_then_second_uses_new_value(self):
        _write_config('[messaging]\nbackend = "nats"\nnats_servers = ["nats://192.0.2.10:4222"]\n')
        first = open_bus()

        _write_config('[messaging]\nbackend = "redis"\n')
        with pytest.raises(ValueError, match="redis"):
            open_bus()

        assert isinstance(first, NatsBus)
        assert first.client.servers == ["nats://192.0.2.10:4222"]

    def test_given_config_file_changes_servers_when_open_bus_called_twice_then_second_uses_new_servers(self):
        _write_config('[messaging]\nbackend = "nats"\nnats_servers = ["nats://192.0.2.10:4222"]\n')
        first = open_bus()
        _write_config('[messaging]\nbackend = "nats"\nnats_servers = ["nats://192.0.2.20:4222"]\n')
        second = open_bus()

        assert first.client.servers == ["nats://192.0.2.10:4222"]
        assert second.client.servers == ["nats://192.0.2.20:4222"]


class TestNatsBusParity:
    """Each operation through ``NatsBus`` makes the same NATS calls as the direct ``NATSClient`` call."""

    def test_given_publish_when_through_bus_then_same_subject_payload_and_stream_as_client(self):
        payload = {"machine": "myhost"}

        async def direct():
            await NATSClient().publish("sync.pull.requested", payload)

        async def via_bus():
            assert await NatsBus().publish("sync.pull.requested", payload) is True

        direct_log, _ = _run_recorded(direct)
        bus_log, _ = _run_recorded(via_bus)

        assert bus_log == direct_log
        assert ("js.add_stream", "sync", ["sync.>"]) in bus_log
        assert ("js.publish", "sync.pull.requested", payload) in bus_log

    def test_given_publish_event_when_through_bus_then_same_subject_payload_and_stream_as_client(self):
        async def direct():
            await NATSClient().publish_event("session-1", "started", {"cwd": "myproject"})

        async def via_bus():
            assert await NatsBus().publish_event("session-1", "started", {"cwd": "myproject"}) is True

        with patch("time.time", return_value=1000.0):
            direct_log, _ = _run_recorded(direct)
            bus_log, _ = _run_recorded(via_bus)

        assert bus_log == direct_log
        assert (
            "js.publish",
            "fleet.worker.session-1.event",
            {"type": "started", "data": {"cwd": "myproject"}, "ts": 1000.0},
        ) in bus_log
        assert ("js.add_stream", "fleet", ["fleet.worker.>"]) in bus_log

    def test_given_publish_heartbeat_when_through_bus_then_same_subject_payload_and_stream_as_client(self):
        data = {"status": "idle"}

        async def direct():
            await NATSClient().publish_heartbeat("session-1", data)

        async def via_bus():
            assert await NatsBus().publish_heartbeat("session-1", data) is True

        direct_log, _ = _run_recorded(direct)
        bus_log, _ = _run_recorded(via_bus)

        assert bus_log == direct_log
        assert ("js.publish", "fleet.worker.session-1.heartbeat", data) in bus_log

    def test_given_subscribe_when_through_bus_then_same_core_subscription_as_client(self):
        async def direct():
            await NATSClient().subscribe("vpn.state.changed", _noop_callback)

        async def via_bus():
            await NatsBus().subscribe("vpn.state.changed", _noop_callback)

        direct_log, _ = _run_recorded(direct)
        bus_log, _ = _run_recorded(via_bus)

        assert bus_log == direct_log
        assert ("nc.subscribe", "vpn.state.changed") in bus_log

    def test_given_subscribe_durable_when_through_bus_then_same_consumer_and_stream_as_client(self):
        async def direct():
            await NATSClient().subscribe_durable("telemetry.action.>", "telemetry-sink", _noop_callback)

        async def via_bus():
            await NatsBus().subscribe_durable("telemetry.action.>", "telemetry-sink", _noop_callback)

        direct_log, _ = _run_recorded(direct)
        bus_log, _ = _run_recorded(via_bus)

        assert bus_log == direct_log
        assert ("js.add_stream", "telemetry", ["telemetry.>"]) in bus_log
        assert ("js.subscribe", "telemetry.action.>", "telemetry-sink") in bus_log

    def test_given_kv_put_when_through_bus_then_same_bucket_key_and_value_as_client(self):
        value = {"session_pct": 42.0, "ts": 1000.0}

        async def direct():
            client = NATSClient()
            await client.connect()
            kv = await client.js.key_value("hw_state")
            await kv.put("quota.claude.current.myhost", json.dumps(value).encode())

        async def via_bus():
            assert await NatsBus().kv_put("hw_state", "quota.claude.current.myhost", value) is True

        direct_log, _ = _run_recorded(direct)
        bus_log, _ = _run_recorded(via_bus)

        assert bus_log == direct_log
        assert ("kv.put", "quota.claude.current.myhost", value) in bus_log

    def test_given_kv_get_when_through_bus_then_same_bucket_and_key_and_decoded_value_as_client(self):
        value = {"session_pct": 42.0}
        fake = _RecordingNats()
        fake.store["quota.claude.current"] = json.dumps(value).encode()
        results: dict = {}

        async def run():
            with patch("nats.connect", new=AsyncMock(return_value=fake)):
                client = NATSClient()
                await client.connect()
                kv = await client.js.key_value("hw_state")
                results["direct"] = json.loads((await kv.get("quota.claude.current")).value)
                direct_calls = len(fake.log)
                results["bus"] = await NatsBus().kv_get("hw_state", "quota.claude.current")
                results["logs"] = (fake.log[:direct_calls], fake.log[direct_calls:])

        asyncio.run(run())

        direct_log, bus_log = results["logs"]
        assert bus_log == direct_log
        assert results["bus"] == results["direct"] == value

    def test_given_absent_key_when_kv_get_then_returns_none(self):
        async def via_bus():
            assert await NatsBus().kv_get("hw_state", "quota.claude.current") is None

        _run_recorded(via_bus)

    def test_given_open_bus_when_closed_then_closes_nats_connection(self):
        async def via_bus():
            bus = NatsBus()
            await bus.publish("sync.pull.requested", {})
            await bus.close()

        log, _ = _run_recorded(via_bus)

        assert log[-1] == ("nc.close",)


class TestNatsBusUnreachable:
    def _unreachable(self, operation):
        async def run():
            with (
                patch("nats.connect", new=AsyncMock(side_effect=NoServersError)),
                patch("asyncio.sleep", new=AsyncMock()),
            ):
                return await operation()

        return asyncio.run(run())

    def test_given_nats_unreachable_when_publish_then_returns_false_without_raising(self):
        assert self._unreachable(lambda: NatsBus().publish("sync.pull.requested", {"machine": "myhost"})) is False

    def test_given_nats_unreachable_when_kv_put_then_returns_false_without_raising(self):
        assert self._unreachable(lambda: NatsBus().kv_put("hw_state", "quota.claude.current", {})) is False

    def test_given_nats_unreachable_when_kv_get_then_returns_none_without_raising(self):
        assert self._unreachable(lambda: NatsBus().kv_get("hw_state", "quota.claude.current")) is None
