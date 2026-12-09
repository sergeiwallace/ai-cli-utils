"""Tests for JetStream-upgraded NATSClient."""

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

from ai_cli.messaging import NATSClient


class TestNATSClientJetStreamConnect:
    def test_connect_when_successful_then_sets_js_handle(self):
        client = NATSClient()
        mock_nc = MagicMock()
        mock_js = MagicMock()
        mock_nc.jetstream.return_value = mock_js

        async def run():
            with patch("nats.connect", new=AsyncMock(return_value=mock_nc)):
                await client.connect()

        asyncio.run(run())
        assert client.nc is mock_nc
        assert client.js is mock_js

    def test_connect_when_nats_unavailable_then_js_remains_none(self):
        from nats.errors import NoServersError

        client = NATSClient()

        async def run():
            with patch("nats.connect", new=AsyncMock(side_effect=NoServersError)):
                with patch("asyncio.sleep", new=AsyncMock()):
                    await client.connect()

        asyncio.run(run())
        assert client.nc is None
        assert client.js is None


def test_given_subjects_when_mapped_to_streams_then_each_design_stream_is_reached_and_unknowns_have_none():
    rows = [
        ("fleet.worker.sess-1.heartbeat", "fleet"),
        ("sync.pull.requested", "sync"),
        ("session.abc123.started", "session"),
        ("memory.dream.started", "memory"),
        ("quota.snapshot.updated", "quota"),
        ("telemetry.cc.usage", "telemetry"),
        ("task.queue.added", "task"),
        ("health.host.checked", "health"),
        ("unknown.thing.here", None),
    ]
    assert [(s, NATSClient._stream_for_subject(s)) for s, _ in rows] == rows


def test_given_jetstream_working_or_failing_when_publishing_then_one_path_delivers_it():
    """JetStream carries the publish when it works; a JetStream error falls back to core."""
    rows = [
        # JetStream publish error, JetStream called, core called
        (None, True, False),
        (Exception("JS error"), True, True),
    ]
    got = []
    for js_error, _, _ in rows:
        client = NATSClient()
        mock_nc = MagicMock()
        mock_js = MagicMock()
        mock_js.publish = AsyncMock(side_effect=js_error)
        mock_js.find_stream_name_by_subject = AsyncMock(return_value="sync")
        mock_nc.jetstream.return_value = mock_js
        mock_nc.publish = AsyncMock()

        async def run(client=client, mock_nc=mock_nc):
            with patch("nats.connect", new=AsyncMock(return_value=mock_nc)):
                return await client.publish("sync.pull.requested", {"machine": "mac"})

        assert asyncio.run(run()) is True
        got.append((js_error, mock_js.publish.call_count == 1, mock_nc.publish.call_count == 1))
    assert got == rows


class TestNATSClientDurableSubscribe:
    def test_given_jetstream_states_when_subscribing_durably_then_each_message_reaches_the_callback(self):
        """JetStream delivers when it works; no JetStream, or a stream that cannot be
        ensured, falls back to a core subscription; a malformed payload arrives as {}."""

        def js_with(data):
            mock_js = MagicMock()
            mock_js.find_stream_name_by_subject = AsyncMock(return_value="sync")

            async def fake_js_subscribe(subject, durable, cb):
                msg = MagicMock()
                msg.data = data
                msg.ack = AsyncMock()
                await cb(msg)

            mock_js.subscribe = fake_js_subscribe
            return mock_js

        rows = [
            # label, jetstream handle, core payload, _ensure_stream raises, expected
            ("jetstream", js_with(b'{"machine": "mac"}'), None, False, [{"machine": "mac"}]),
            ("no jetstream", None, b'{"key": "val"}', False, [{"key": "val"}]),
            ("ensure raises", MagicMock(), b'{"key": "fallback"}', True, [{"key": "fallback"}]),
            ("invalid json", js_with(b"not valid json {{{"), None, False, [{}]),
        ]
        wrong = []
        for label, js, core_payload, ensure_raises, expected in rows:
            client = NATSClient()
            mock_nc = MagicMock()
            mock_nc.jetstream.return_value = js
            received = []

            async def fake_core_subscribe(subject, cb, core_payload=core_payload):
                msg = MagicMock()
                msg.data = core_payload
                await cb(msg)

            mock_nc.subscribe = fake_core_subscribe

            async def on_message(data, received=received):
                received.append(data)

            ensure = (
                patch.object(NATSClient, "_ensure_stream", new=AsyncMock(side_effect=Exception("stream error")))
                if ensure_raises
                else contextlib.nullcontext()
            )

            async def run(client=client, mock_nc=mock_nc, on_message=on_message, ensure=ensure):
                with (
                    patch("nats.connect", new=AsyncMock(return_value=mock_nc)),
                    ensure,
                    patch("asyncio.sleep", side_effect=asyncio.CancelledError),
                ):
                    await client.subscribe_durable("sync.pull.requested", "sync-watch", on_message)

            asyncio.run(run())
            if received != expected:
                wrong.append((label, received))
        assert wrong == []

    def test_subscribe_durable_when_nc_unavailable_then_returns_immediately(self):
        client = NATSClient()
        # nc stays None — connect() is a no-op

        async def run():
            with patch.object(client, "connect", new=AsyncMock()):
                await client.subscribe_durable("sync.pull.requested", "test", AsyncMock())

        asyncio.run(run())  # must not raise


def test_given_jetstream_states_when_ensuring_a_stream_then_it_is_ensured_only_with_jetstream():
    rows = []
    no_js = NATSClient()
    rows.append(("no jetstream", no_js, False))
    already = NATSClient()
    already.js = MagicMock()
    already._streams_ensured.add("sync")
    rows.append(("already ensured", already, True))
    created = NATSClient()
    created.js = MagicMock()
    created.js.find_stream_name_by_subject = AsyncMock(side_effect=Exception("not found"))
    created.js.add_stream = AsyncMock()
    rows.append(("created", created, True))

    got = [(label, asyncio.run(client._ensure_stream("sync.pull.requested"))) for label, client, _ in rows]
    assert got == [(label, expected) for label, _, expected in rows]
    assert "sync" in created._streams_ensured
    created.js.add_stream.assert_called_once_with(name="sync", subjects=["sync.>"])
