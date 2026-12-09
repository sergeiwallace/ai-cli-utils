import asyncio
import socket
import subprocess
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ai_cli.messaging import NATSClient


def _unreachable_local_port() -> int:
    """Bind an ephemeral local port then close it so nothing listens there."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestNATSClientConnectRealBoundary:
    """connect() must return in bounded time against a live-but-
    unreachable server. Exercises the REAL nats-py connect() (unmocked) —
    the defect lives inside nats-py's own initial-connect retry loop
    (`_select_next_server`), which every other test in this file mocks
    away via `patch("nats.connect", ...)`. That mocking is correct for
    testing our own retry/backoff logic, but it can never catch this
    defect, since the defect is what nats.connect() itself does when
    left unmocked.
    """

    def test_connect_returns_within_bounded_time_when_server_unreachable(self):
        port = _unreachable_local_port()
        client = NATSClient(servers=[f"nats://127.0.0.1:{port}"])

        async def run():
            start = time.monotonic()
            await asyncio.wait_for(client.connect(), timeout=20)
            return time.monotonic() - start

        try:
            elapsed = asyncio.run(run())
        except TimeoutError:
            raise AssertionError(
                "NATSClient.connect() did not return within 20s against an "
                "unreachable server — this is the unbounded-retry hang: nats-py's "
                "max_reconnect_attempts=0 does not disable its internal "
                "retry loop (it is treated as unlimited), so "
                "_select_next_server() retries forever and connect() never "
                "returns. Orphaned `ai internal publish` processes were "
                "found alive for 3+ days as a result."
            ) from None

        assert client.nc is None
        assert elapsed < 20


class TestNATSClientConnect:
    def test_connect_leaves_nc_none_after_all_retries_fail(self):
        from nats.errors import NoServersError

        client = NATSClient()

        async def run():
            with (
                patch("nats.connect", new=AsyncMock(side_effect=NoServersError)),
                patch("asyncio.sleep", new=AsyncMock()),
            ):
                await client.connect()

        asyncio.run(run())
        assert client.nc is None

    def test_connect_retries_then_succeeds(self):
        from nats.errors import NoServersError

        client = NATSClient()
        mock_nc = MagicMock()
        call_count = 0

        async def fake_connect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise NoServersError
            return mock_nc

        async def run():
            with patch("nats.connect", new=fake_connect), patch("asyncio.sleep", new=AsyncMock()):
                await client.connect()

        asyncio.run(run())
        assert client.nc is mock_nc
        assert call_count == 3


class TestNATSClientPublish:
    def test_given_each_publish_call_when_connected_then_it_sends_its_subject_and_payload(self):
        rows = [
            (
                lambda c: c.publish_heartbeat("sess-1", {"status": "WORKING"}),
                "fleet.worker.sess-1.heartbeat",
                [b'"status": "WORKING"'],
            ),
            (
                lambda c: c.publish_event("sess-2", "STARTED", {"key": "val"}),
                "fleet.worker.sess-2.event",
                [b'"type": "STARTED"', b'"key": "val"'],
            ),
            (
                lambda c: c.publish("sync.pull.requested", {"machine": "mac"}),
                "sync.pull.requested",
                [b'"machine": "mac"'],
            ),
        ]
        wrong = []
        for call, expected_subject, fragments in rows:
            client = NATSClient()
            mock_nc = MagicMock()
            mock_nc.publish = AsyncMock()

            async def run(client=client, call=call, mock_nc=mock_nc):
                with patch("nats.connect", new=AsyncMock(return_value=mock_nc)):
                    return await call(client)

            result = asyncio.run(run())
            subject, payload = mock_nc.publish.call_args[0]
            if result is not True or subject != expected_subject or not all(f in payload for f in fragments):
                wrong.append((expected_subject, result, subject, payload))
        assert wrong == []

    def test_publish_heartbeat_returns_false_when_nats_unavailable(self):
        from nats.errors import NoServersError

        client = NATSClient()
        connect_mock = AsyncMock(side_effect=NoServersError)
        sleep_mock = AsyncMock()
        tunnel_mock = AsyncMock()

        async def run():
            with (
                patch("nats.connect", new=connect_mock),
                patch("asyncio.sleep", new=sleep_mock),
                patch.object(client, "_open_ssh_tunnel", new=tunnel_mock),
            ):
                return await client.publish_heartbeat("sess-1", {"status": "WORKING"})

        result = asyncio.run(run())
        assert result is False
        assert connect_mock.call_count == 1
        assert connect_mock.call_args.kwargs["max_reconnect_attempts"] == 1
        assert connect_mock.call_args.kwargs["reconnect_time_wait"] == client._HEARTBEAT_RECONNECT_WAIT_SECS
        assert connect_mock.call_args.kwargs["connect_timeout"] == client._HEARTBEAT_CONNECT_DEADLINE_SECS
        sleep_mock.assert_not_called()
        tunnel_mock.assert_not_called()

    @pytest.mark.real_nats
    def test_given_unreachable_broker_when_publishing_heartbeat_then_fails_fast_without_stalling(self):
        import socket
        import time

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            unused_port = probe.getsockname()[1]

        client = NATSClient(servers=[f"nats://127.0.0.1:{unused_port}"])
        started = time.monotonic()
        result = asyncio.run(client.publish_heartbeat("sess-1", {"status": "WORKING"}))
        elapsed = time.monotonic() - started

        assert result is False
        assert elapsed < 1.0, f"publish_heartbeat stalled for {elapsed:.2f}s with an unreachable broker"

    def test_publish_event_returns_false_when_nats_unavailable(self):
        from nats.errors import NoServersError

        client = NATSClient()

        async def run():
            with (
                patch("nats.connect", new=AsyncMock(side_effect=NoServersError)),
                patch("asyncio.sleep", new=AsyncMock()),
            ):
                return await client.publish_event("sess-2", "STARTED")

        result = asyncio.run(run())
        assert result is False

    def test_publish_reuses_existing_connection(self):
        client = NATSClient()
        mock_nc = MagicMock()
        mock_nc.publish = AsyncMock()
        client.nc = mock_nc  # pre-set connection

        async def run():
            with patch("nats.connect", new=AsyncMock()) as mock_connect:
                await client.publish_heartbeat("sess-1", {})
                assert not mock_connect.called  # should not reconnect

        asyncio.run(run())
        mock_nc.publish.assert_called_once()


def test_given_a_connection_a_tunnel_or_neither_when_closed_then_each_is_shut_and_cleared():
    client = NATSClient()
    client.nc = MagicMock(close=AsyncMock())
    nc = client.nc
    tunnel = MagicMock()
    client._tunnel_proc = tunnel
    asyncio.run(client.close())
    nc.close.assert_called_once()
    tunnel.terminate.assert_called_once()
    assert client._tunnel_proc is None
    asyncio.run(NATSClient().close())  # nothing open: must not raise


class TestNATSClientSubscribe:
    def test_given_json_and_malformed_messages_when_subscribed_then_the_callback_gets_each_as_a_dict(self):
        rows = [(b'{"machine": "mac"}', {"machine": "mac"}), (b"not json {", {})]
        got = []
        for data, _ in rows:
            client = NATSClient()
            mock_nc = MagicMock()
            received = []

            async def fake_subscribe(subject, cb, data=data):
                msg = MagicMock()
                msg.data = data
                await cb(msg)

            mock_nc.subscribe = fake_subscribe

            async def on_message(payload, received=received):
                received.append(payload)

            async def run(client=client, mock_nc=mock_nc, on_message=on_message):
                with (
                    patch("nats.connect", new=AsyncMock(return_value=mock_nc)),
                    patch("asyncio.sleep", side_effect=asyncio.CancelledError),
                ):
                    await client.subscribe("sync.pull.requested", on_message)

            asyncio.run(run())
            got.append((data, *received))
        assert got == rows

    def test_subscribe_is_no_op_when_nats_unavailable(self):
        from nats.errors import NoServersError

        client = NATSClient()
        called = []

        async def on_message(data):
            called.append(data)

        async def run():
            with (
                patch("nats.connect", new=AsyncMock(side_effect=NoServersError)),
                patch("asyncio.sleep", new=AsyncMock()),
            ):
                await client.subscribe("sync.pull.requested", on_message)

        asyncio.run(run())
        assert called == []  # No crash, no callback invoked


@pytest.fixture
def off_windows(monkeypatch):
    """Run as Linux: Windows never opens the tunnel, which test_windows_bus_defaults covers.

    A loop is made first, because asyncio picks its loop type from ``sys.platform``.
    """
    asyncio.new_event_loop().close()
    monkeypatch.setattr(sys, "platform", "linux")


def _open_connection():
    conn = MagicMock()
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    return conn


def _port_down_then_up():
    """The reachability probe: refused before the tunnel, open after it."""
    calls = {"n": 0}

    def create_connection(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("refused")
        return _open_connection()

    return create_connection


_LISTED = {"messaging": {"tunnel_hosts": ["example-host"]}}


@pytest.mark.usefixtures("off_windows")
class TestSshTunnel:
    """Tests for NATSClient._open_ssh_tunnel host-list tunnel logic, off Windows."""

    def test_given_hosts_configs_and_port_states_that_need_no_tunnel_when_opening_then_none_is_started(
        self, monkeypatch
    ):
        remote = {"remote": {"host": "192.0.2.1", "user": "user", "port": 22}}
        rows = [
            # label, AI_HOST, config (or the exception load_config raises), port already reachable
            ("unlisted-host", "other-host", {**_LISTED, **remote}, False),
            ("no-section", "example-host", remote, False),
            ("empty-list", "example-host", {"messaging": {"tunnel_hosts": []}, **remote}, False),
            ("invalid-list", "example-host", {"messaging": {"tunnel_hosts": "example-host"}, **remote}, False),
            ("no-host-id", "", {**_LISTED, **remote}, False),
            ("port-reachable", "example-host", {**_LISTED, **remote}, True),
            ("config-fails", "example-host", Exception("no config"), False),
            ("no-remote", "example-host", _LISTED, False),
        ]
        wrong = []
        for label, host, config, reachable in rows:
            monkeypatch.setenv("AI_HOST", host)
            client = NATSClient()
            load = {"side_effect": config} if isinstance(config, Exception) else {"return_value": config}
            probe = {"return_value": _open_connection()} if reachable else {"side_effect": OSError("refused")}
            with (
                patch("ai_cli.config.load_config", **load),
                patch("ai_cli.messaging.socket.create_connection", **probe),
                patch("ai_cli.messaging.subprocess.Popen") as mock_popen,
                patch("asyncio.sleep", new=AsyncMock()),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
            ):
                asyncio.run(client._open_ssh_tunnel())
            if mock_popen.called or client._tunnel_proc is not None:
                wrong.append(label)
        assert wrong == []

    def test_given_remote_configs_when_the_port_is_down_then_the_tunnel_goes_to_the_right_host(self, monkeypatch):
        base = ["ssh", "-fNL", "4222:localhost:4222", "-o", "ConnectTimeout=5"]
        rows = [
            # remote config, vpn active, expected argv
            ({"host": "192.0.2.1", "user": "user", "port": 22}, False, [*base, "-p", "22", "user@192.0.2.1"]),
            (
                {"host": "192.0.2.20", "vpn_host": "192.0.2.1", "user": "user", "port": 22},
                True,
                [*base, "-p", "22", "user@192.0.2.1"],
            ),
            (
                {"host": "192.0.2.20", "vpn_host": "192.0.2.1", "user": "user", "port": 22},
                False,
                [*base, "-p", "22", "user@192.0.2.20"],
            ),
            (
                {"host": "192.0.2.1", "user": "user", "port": 22, "identity_file": "/home/user/.ssh/id_rsa"},
                False,
                [*base, "-i", "/home/user/.ssh/id_rsa", "-p", "22", "user@192.0.2.1"],
            ),
        ]
        monkeypatch.setenv("AI_HOST", "example-host")
        wrong = []
        for remote, vpn, expected in rows:
            client = NATSClient()
            mock_proc = MagicMock()
            with (
                patch("ai_cli.messaging.socket.create_connection", side_effect=_port_down_then_up()),
                patch("ai_cli.messaging.subprocess.Popen", return_value=mock_proc) as mock_popen,
                patch("asyncio.sleep", new=AsyncMock()),
                patch("ai_cli.config.load_config", return_value={**_LISTED, "remote": remote}),
                patch("ai_cli.transport._is_vpn_active", return_value=vpn),
            ):
                asyncio.run(client._open_ssh_tunnel())
            calls = mock_popen.call_args_list
            if (
                len(calls) != 1
                or calls[0].args[0] != expected
                or calls[0].kwargs != {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
                or client._tunnel_proc is not mock_proc
            ):
                wrong.append((remote, vpn, calls))
        assert wrong == []

    def test_when_listed_host_and_tunnel_never_comes_up_then_prints_selinux_diagnostic(self, monkeypatch, capsys):
        monkeypatch.setenv("AI_HOST", "example-host")
        client = NATSClient()
        mock_proc = MagicMock()
        fake_cfg = {
            "messaging": {"tunnel_hosts": ["example-host"]},
            "remote": {"host": "192.0.2.1", "user": "user", "port": 22},
        }
        with (
            patch("ai_cli.messaging.socket.create_connection", side_effect=OSError("refused")),
            patch("ai_cli.messaging.subprocess.Popen", return_value=mock_proc),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("ai_cli.config.load_config", return_value=fake_cfg),
            patch("ai_cli.transport._is_vpn_active", return_value=False),
        ):
            asyncio.run(client._open_ssh_tunnel())
        assert client._tunnel_proc is mock_proc  # proc stored even if port never came up
        err = capsys.readouterr().err
        assert "SSH tunnel to the remote NATS server did not become available" in err
        assert "sshd-session" in err

    def test_given_the_ssh_f_parent_exited_or_still_running_when_the_tunnel_opens_then_it_is_reaped(self, monkeypatch):
        """The `ssh -f` foreground parent exits after auth and must be reaped,
        or it lingers as a zombie for the watcher's whole lifetime. poll() reaps an
        exited parent; one still running is waited on."""
        monkeypatch.setenv("AI_HOST", "example-host")
        fake_cfg = {**_LISTED, "remote": {"host": "192.0.2.1", "user": "user", "port": 22}}
        rows = [
            # poll() answer, wait() called
            (0, False),
            (None, True),
        ]
        got = []
        for poll_answer, _ in rows:
            client = NATSClient()
            mock_proc = MagicMock()
            mock_proc.poll.return_value = poll_answer
            with (
                patch("ai_cli.messaging.socket.create_connection", side_effect=_port_down_then_up()),
                patch("ai_cli.messaging.subprocess.Popen", return_value=mock_proc),
                patch("asyncio.sleep", new=AsyncMock()),
                patch("ai_cli.config.load_config", return_value=fake_cfg),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
            ):
                asyncio.run(client._open_ssh_tunnel())
            assert mock_proc.poll.called
            got.append((poll_answer, mock_proc.wait.called))
        assert got == rows
