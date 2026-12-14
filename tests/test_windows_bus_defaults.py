"""Windows defaults for the event bus, end to end.

On Windows the default config publishes without reaching for a NATS server, never starts an
``ssh`` tunnel, and delivers between two ``ai`` processes through the local bus.

The two real-process tests run on every OS. Windows runs them with no config file at all, which
is what proves the default; elsewhere the default is NATS, so they set ``backend = "local"`` to
exercise the same processes. The heartbeat child imports the CLI before it starts the clock, so
the one-second bound measures the command rather than how fast the runner starts an interpreter.
"""

import asyncio
import contextlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from nats.errors import NoServersError
from process_ownership import spawn_owned

from ai_cli.config import config_file_text, get_xdg_state_home
from ai_cli.messaging import NATSClient

CHILD_TIMEOUT = 120
CLI = "from ai_cli.main import cli; cli()"
DEFAULT_NATS_PORT = 4222
TIMED_HEARTBEAT = """\
import json, sys, time
from ai_cli.main import cli
sys.argv = ["ai", "internal", "publish-heartbeat", "session-1", '{"status": "WORKING"}']
start = time.perf_counter()
try:
    cli()
    code = 0
except SystemExit as exc:
    code = exc.code
print(json.dumps({"seconds": time.perf_counter() - start, "code": code}))
"""


@pytest.fixture
def nats_port() -> int:
    """Where a NATS client in the child would connect.

    Windows runs with no config file, so it is the default port. Elsewhere the config names a
    free port, so a NATS client another process on the machine runs is not counted.
    """
    if sys.platform == "win32":
        return DEFAULT_NATS_PORT
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def host(tmp_path, monkeypatch, nats_port) -> dict:
    """A fresh home, config and state under ``tmp_path``, and the environment a child ``ai`` gets."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in ("XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "config"))
    for name in ("XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "state"))
    if sys.platform != "win32":
        config = Path(config_file_text())
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            f'[messaging]\nbackend = "local"\nnats_servers = ["nats://localhost:{nats_port}"]\n',
            encoding="utf-8",
        )
    return dict(os.environ, PYTHONUNBUFFERED="1")


def _bus_db() -> Path:
    return get_xdg_state_home() / "bus" / "events.db"


def _nats_port_listeners(port: int) -> list[socket.socket]:
    """Listen where a NATS client would connect, so any attempt to reach the port is seen."""
    listeners = []
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        listener = socket.socket(family, socket.SOCK_STREAM)
        try:
            listener.bind((address, port))
        except OSError as exc:
            listener.close()
            if family == socket.AF_INET:
                for opened in listeners:
                    opened.close()
                pytest.fail(f"port {port} on {address} is taken, so a connect to it cannot be observed: {exc}")
            continue
        listener.listen(16)
        listener.setblocking(False)
        listeners.append(listener)
    return listeners


def _accepted(listeners: list[socket.socket]) -> list[str]:
    peers = []
    for listener in listeners:
        while True:
            try:
                conn, peer = listener.accept()
            except (BlockingIOError, InterruptedError):
                break
            conn.close()
            peers.append(str(peer))
    return peers


def test_given_the_default_config_when_publish_heartbeat_runs_then_no_nats_connect_and_under_a_second(host, nats_port):
    listeners = _nats_port_listeners(nats_port)
    try:
        child = subprocess.run(
            [sys.executable, "-c", TIMED_HEARTBEAT],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=host,
            timeout=CHILD_TIMEOUT,
            check=False,
        )
        connects = _accepted(listeners)
    finally:
        for listener in listeners:
            listener.close()

    assert child.returncode == 0, child.stdout + child.stderr
    result = json.loads(child.stdout.strip().splitlines()[-1])
    assert result["code"] == 0, child.stderr
    assert connects == [], f"publish-heartbeat connected to port {nats_port}: {connects}"
    assert result["seconds"] < 1.0, f"publish-heartbeat took {result['seconds']:.2f} s"
    with contextlib.closing(sqlite3.connect(_bus_db())) as conn:
        rows = conn.execute("SELECT subject, payload FROM events").fetchall()
    assert [(subject, json.loads(payload)) for subject, payload in rows] == [
        ("fleet.worker.session-1.heartbeat", {"status": "WORKING"})
    ]


@pytest.mark.parametrize(("platform", "ssh_started"), [("win32", False), ("linux", True)])
def test_given_a_listed_tunnel_host_and_no_server_when_nats_client_connects_then_ssh_starts_only_off_windows(
    monkeypatch, platform, ssh_started
):
    """The loop is made before ``sys.platform`` changes, because asyncio picks its loop type from it."""
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("AI_HOST", "example-host")
    config = {
        "messaging": {"tunnel_hosts": ["example-host"]},
        "remote": {"host": "192.0.2.1", "user": "user", "port": 22},
    }
    with (
        patch("ai_cli.config.load_config", return_value=config),
        patch("ai_cli.transport._is_vpn_active", return_value=False),
        patch("ai_cli.messaging.socket.create_connection", side_effect=OSError("refused")),
        patch("ai_cli.messaging.subprocess.Popen") as popen,
        patch("nats.connect", new=AsyncMock(side_effect=NoServersError)),
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        client = NATSClient()
        try:
            loop.run_until_complete(client.connect())
        finally:
            loop.close()

    started = [call.args[0] for call in popen.call_args_list if call.args and call.args[0][0] == "ssh"]
    assert bool(started) is ssh_started, started
    assert client.nc is None


def _wait_for_consumer(name: str, child: subprocess.Popen) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if child.poll() is not None:
            pytest.fail(f"the consumer process exited with {child.returncode} before subscribing")
        with contextlib.suppress(sqlite3.Error):
            with contextlib.closing(sqlite3.connect(_bus_db())) as conn:
                if conn.execute("SELECT 1 FROM consumers WHERE name = ?", (name,)).fetchone():
                    return
        time.sleep(0.05)
    pytest.fail(f"durable consumer {name} was never created")


def _recorded_usage(quota_db: Path, child: subprocess.Popen) -> list[float]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        with contextlib.suppress(sqlite3.Error):
            with contextlib.closing(sqlite3.connect(quota_db)) as conn:
                usage = [row[0] for row in conn.execute("SELECT usage_percent FROM quota_snapshots")]
            if usage:
                return usage
        if child.poll() is not None:
            pytest.fail(f"the consumer process exited with {child.returncode} before recording the snapshot")
        time.sleep(0.1)
    return []


def test_given_the_default_config_when_one_ai_process_publishes_then_a_durable_consumer_in_another_receives_it(
    host,
):
    consumer = spawn_owned(
        [sys.executable, "-c", CLI, "internal", "quota-subscriber"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=host,
    )
    try:
        _wait_for_consumer("quota-subscriber-mac", consumer)
        published = subprocess.run(
            [sys.executable, "-c", CLI, "internal", "publish", "quota.snapshot", '{"usage_percent": 42.5}'],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=host,
            timeout=CHILD_TIMEOUT,
            check=False,
        )
        assert published.returncode == 0, published.stdout + published.stderr
        usage = _recorded_usage(Path(host["HOME"]) / ".local" / "state" / "ai-cli" / "quota.db", consumer)
    finally:
        consumer.terminate()
        consumer.wait(timeout=CHILD_TIMEOUT)

    assert usage == [42.5]
