"""Regression tests for remote SSH drops, reconnects, and error surfacing."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import shlex
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import posix_shell
import pytest
from conftest import remote_allocation_reply

from ai_cli import output, transport
from ai_cli.launch_logging import open_launch_log
from ai_cli.main import _run_transport_loop, cli
from ai_cli.session_launch.remote import _REMOTE_SHELL_PROBE_CMD

local_posix_shell = pytest.mark.skipif(
    sys.platform == "win32" or posix_shell.bash() is None,
    reason="runs the remote shell wrapper under a local POSIX shell",
)

DIAGNOSTIC = ".local/state/ai-cli-utils/transport-errors/refused.stderr"
REFUSAL = (
    "[remote host-a] [launch] migrate: Error: refusing to launch session-2: "
    "the migration session-1 -> session-2 is partial; finish it with "
    "`ai migrate-session session-1 session-2 --finish -r /home/user/myproject`, then launch again"
)
CLEANUP_CMD = ["ai", "internal", "cleanup-session-files", "c-r-session-1"]
MOSH_ARGS = ["mosh", "dev@server.example.com", "--", "bash", "-l", "-c", "ai c"]
SSH_ARGS = ["ssh", "-t", "dev@server.example.com", "bash -l -c 'ai c'"]


def _mock_nats():
    nc = MagicMock()
    nc.nc = None
    nc.connect = AsyncMock()
    nc.close = AsyncMock()
    return nc


def _make_proc(returncode: int, *, stderr_text: str = "", poll_sequence: list[int | None] | None = None):
    proc = MagicMock()
    proc.pid = 4242
    proc.returncode = returncode
    proc.poll = MagicMock(side_effect=poll_sequence if poll_sequence is not None else [None, returncode])
    proc.wait = MagicMock(return_value=returncode)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    proc._stderr_text = stderr_text
    return proc


def _spawn_writing_stderr(procs):
    it = iter(procs)

    def fake_popen(_args, **kwargs):
        proc = next(it)
        sink = kwargs.get("stderr")
        if sink is not None and proc._stderr_text:
            sink.write(proc._stderr_text.encode())
            sink.flush()
        return proc

    return fake_popen


def _capture_remote_argv(transport_mode: str):
    captured: dict = {}

    def fake_probe(command, **_kwargs):
        if command[-1] == _REMOTE_SHELL_PROBE_CMD:
            return MagicMock(returncode=0, stdout="/usr/bin/bash\n", stderr="")
        if (allocation := remote_allocation_reply(command)) is not None:
            return allocation
        return MagicMock(returncode=1, stdout="")

    async def fake_loop(ssh_args, mosh_args, *_args, **kwargs):
        captured["ssh_args"] = ssh_args
        captured["mosh_args"] = mosh_args
        captured["kwargs"] = kwargs
        return 0

    def fake_runner(ssh_args, cleanup_cmd, **kwargs):
        captured["ssh_args"] = ssh_args
        captured["cleanup_cmd"] = cleanup_cmd
        captured["kwargs"] = kwargs
        return 0

    config = {"remote": {"host": "server.example.com", "user": "dev", "transport": transport_mode}}
    with (
        patch("ai_cli.main.sys.platform", "linux"),
        patch("ai_cli.main.shutil.which", return_value="/usr/bin/tmux"),
        patch("sys.argv", ["ai", "c", "1", "--remote"]),
        patch("ai_cli.config.load_config", return_value=config),
        patch("ai_cli.session.get_project_prefix", return_value="session"),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.main.subprocess.run", side_effect=fake_probe),
        patch("ai_cli.transport._is_vpn_active", return_value=False),
        patch("ai_cli.transport._run_transport_loop", side_effect=fake_loop),
        patch("ai_cli.transport.run_ssh_with_reconnect", side_effect=fake_runner),
        patch("ai_cli.transport._ensure_vpn_watcher"),
        patch("ai_cli.transport._maybe_stop_vpn_watcher"),
    ):
        with pytest.raises(SystemExit):
            cli()
    return captured


@pytest.mark.parametrize("transport_mode", ["mosh", "ssh"])
def test_given_remote_launch_when_ssh_argv_is_built_then_it_captures_remote_stderr_and_sets_connect_timeout(
    transport_mode,
):
    captured = _capture_remote_argv(transport_mode)
    ssh_args = captured["ssh_args"]

    assert "ConnectTimeout=10" in ssh_args
    assert 'tee "$diagnostic_file" >&2' in ssh_args[-1]
    assert '"$diagnostic_file.status"' in ssh_args[-1]


@local_posix_shell
def test_given_ssh_remote_refusal_under_transport_loop_when_remote_exits_78_then_terminal_and_launch_log_record_reason(
    tmp_path, capsys
):
    from ai_cli.session_launch.remote import _mosh_remote_command

    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    log_path = tmp_path / "local-launch.log"
    log_path.touch()

    remote_cmd = f'(printf "%s\\n" {shlex.quote(REFUSAL)} >&2; exit 78)'
    wrapped = _mosh_remote_command(remote_cmd, DIAGNOSTIC)
    sim_ssh = (
        f"({wrapped}) >/dev/null 2>/dev/null; rc=$?; printf 'Connection to server.example.com closed.\\n' >&2; exit $rc"
    )
    ssh_args = [posix_shell.require_bash(), "-c", sim_ssh]
    clock = itertools.chain([0.0, 2.0], itertools.repeat(2.0))

    launch_log = open_launch_log(str(log_path))
    previous = output.attach_file_sink(launch_log.write_line)
    try:

        async def run():
            with (
                patch.dict(os.environ, {"HOME": str(home)}),
                patch("ai_cli.transport.get_xdg_state_home", return_value=state),
                patch("ai_cli.transport._is_vpn_active", return_value=True),
                patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
                patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                return await _run_transport_loop(
                    ssh_args,
                    MOSH_ARGS,
                    [sys.executable, "-c", "pass"],
                    "c-r-session-2",
                    {"messaging": {"nats_servers": []}},
                    diagnostic_ssh_args=[posix_shell.require_bash(), "-c"],
                    ssh_diagnostic_args=[posix_shell.require_bash(), "-c"],
                    remote_diagnostic_file=DIAGNOSTIC,
                )

        code = asyncio.run(run())
    finally:
        output.attach_file_sink(previous)
        launch_log.close()

    err = capsys.readouterr().err
    log_text = log_path.read_text(encoding="utf-8")
    assert code == transport.REMOTE_LAUNCH_REFUSED_EXIT
    assert "refusing to launch session-2" in err
    assert "ai migrate-session session-1 session-2 --finish -r /home/user/myproject" in err
    assert "refused to launch" in err.lower()
    assert "refusing to launch session-2" in log_text
    assert "refused to launch" in log_text.lower()
    assert not (home / DIAGNOSTIC).exists()


@local_posix_shell
def test_given_ssh_remote_refusal_under_pure_ssh_when_remote_exits_78_then_terminal_launch_log_and_outcome_record_reason(
    tmp_path, capsys, monkeypatch
):
    from ai_cli.session_launch.remote import _mosh_remote_command

    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    log_path = tmp_path / "local-launch.log"
    log_path.touch()
    outcome_path = state / "transport-outcomes" / "c-r-session-2.json"

    remote_cmd = f'(printf "%s\\n" {shlex.quote(REFUSAL)} >&2; exit 78)'
    wrapped = _mosh_remote_command(remote_cmd, DIAGNOSTIC)
    sim_ssh = (
        f"({wrapped}) >/dev/null 2>/dev/null; rc=$?; printf 'Connection to server.example.com closed.\\n' >&2; exit $rc"
    )
    monkeypatch.setenv("HOME", str(home))

    launch_log = open_launch_log(str(log_path))
    previous = output.attach_file_sink(launch_log.write_line)
    try:
        code = transport.run_ssh_with_reconnect(
            [posix_shell.require_bash(), "-c", sim_ssh],
            [sys.executable, "-c", "pass"],
            outcome_path=outcome_path,
            diagnostic_ssh_args=[posix_shell.require_bash(), "-c"],
            remote_diagnostic_file=DIAGNOSTIC,
        )
    finally:
        output.attach_file_sink(previous)
        launch_log.close()

    err = capsys.readouterr().err
    log_text = log_path.read_text(encoding="utf-8")
    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
    assert code == transport.REMOTE_LAUNCH_REFUSED_EXIT
    assert "refusing to launch session-2" in err
    assert err.index("refusing to launch session-2") < err.lower().index("refused to launch")
    assert "refusing to launch session-2" in log_text
    assert outcome["verdict"] == "refused"
    assert outcome["cause"] == "remote_launch"
    assert "refusing to launch session-2" in outcome["last_error"]


def test_given_ssh_remote_refusal_without_diagnostic_file_when_transport_loop_exits_78_then_actionable_error_is_emitted(
    tmp_path, capsys
):
    log_path = tmp_path / "local-launch.log"
    log_path.touch()
    proc = _make_proc(
        transport.REMOTE_LAUNCH_REFUSED_EXIT,
        stderr_text="Connection to server.example.com closed.\n",
    )

    launch_log = open_launch_log(str(log_path))
    previous = output.attach_file_sink(launch_log.write_line)
    try:

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=True),
                patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
                patch("subprocess.Popen", side_effect=_spawn_writing_stderr([proc])),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 2.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                return await _run_transport_loop(
                    SSH_ARGS,
                    MOSH_ARGS,
                    CLEANUP_CMD,
                    "c-r-session-2",
                    {"messaging": {"nats_servers": []}},
                )

        code = asyncio.run(run())
    finally:
        output.attach_file_sink(previous)
        launch_log.close()

    err = capsys.readouterr().err
    log_text = log_path.read_text(encoding="utf-8")
    assert code == transport.REMOTE_LAUNCH_REFUSED_EXIT
    assert "refused to launch" in err.lower()
    assert "launch-logs" in err
    assert "refused to launch" in log_text.lower()


def test_given_established_ssh_session_in_transport_loop_when_connection_drops_then_it_reconnects_automatically(
    tmp_path, capsys
):
    log_path = tmp_path / "local-launch.log"
    log_path.touch()
    dropped = _make_proc(255, stderr_text="Connection to server.example.com closed.\n")
    reattached = _make_proc(0)
    popen_mock = MagicMock(side_effect=_spawn_writing_stderr([dropped, reattached]))
    clock = iter([0.0, 120.0, 122.0, 182.0])

    launch_log = open_launch_log(str(log_path))
    previous = output.attach_file_sink(launch_log.write_line)
    try:

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=True),
                patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
                patch("subprocess.Popen", popen_mock),
                patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
                patch("ai_cli.transport.restore_terminal") as restore,
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                code = await _run_transport_loop(
                    SSH_ARGS,
                    MOSH_ARGS,
                    CLEANUP_CMD,
                    "c-r-session-1",
                    {"messaging": {"nats_servers": []}},
                )
                return code, restore.call_count

        code, restore_calls = asyncio.run(run())
    finally:
        output.attach_file_sink(previous)
        launch_log.close()

    err = capsys.readouterr().err
    log_text = log_path.read_text(encoding="utf-8")
    assert code == 0
    assert popen_mock.call_count == 2
    assert restore_calls >= 2
    assert "Connection lost (ssh exit 255)" in err
    assert "reattaching in" in err
    assert "Connection lost (ssh exit 255)" in log_text


def test_given_established_ssh_session_in_transport_loop_when_reconnects_exhausted_then_it_exits_nonzero_with_actionable_error(
    tmp_path, capsys
):
    log_path = tmp_path / "local-launch.log"
    log_path.touch()
    procs = [
        _make_proc(255, stderr_text="Connection to server.example.com closed.\n"),
        _make_proc(255, stderr_text="ssh: connect to host server.example.com port 22: Connection refused\n"),
        _make_proc(255, stderr_text="ssh: connect to host server.example.com port 22: Connection refused\n"),
    ]
    popen_mock = MagicMock(side_effect=_spawn_writing_stderr(procs))
    clock = iter([0.0, 120.0, 122.0, 124.0, 128.0, 130.0])
    config = {
        "messaging": {"nats_servers": []},
        "remote": {"reconnect_attempts": 3, "reconnect_backoff": 1.0},
    }

    launch_log = open_launch_log(str(log_path))
    previous = output.attach_file_sink(launch_log.write_line)
    try:

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=True),
                patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
                patch("subprocess.Popen", popen_mock),
                patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                return await _run_transport_loop(
                    SSH_ARGS,
                    MOSH_ARGS,
                    CLEANUP_CMD,
                    "c-r-session-1",
                    config,
                )

        code = asyncio.run(run())
    finally:
        output.attach_file_sink(previous)
        launch_log.close()

    err = capsys.readouterr().err
    log_text = log_path.read_text(encoding="utf-8")
    outcome = json.loads((tmp_path / "transport-outcomes" / "c-r-session-1.json").read_text(encoding="utf-8"))
    assert code == 255
    assert popen_mock.call_count == 3
    assert "giving up" in err
    assert "ssh exit 255" in err
    assert "reattach with the same command" in err.lower()
    assert "giving up" in log_text
    assert outcome["verdict"] == "gave_up"
    assert outcome["last_exit_code"] == 255
    assert outcome["drops"] == 3


def test_given_long_lived_ssh_session_in_transport_loop_when_drops_follow_stable_runs_then_budget_resets(tmp_path):
    procs = [
        _make_proc(255, stderr_text="Connection to server.example.com closed.\n"),
        _make_proc(255, stderr_text="Connection to server.example.com closed.\n"),
        _make_proc(255, stderr_text="Connection to server.example.com closed.\n"),
        _make_proc(0),
    ]
    popen_mock = MagicMock(side_effect=_spawn_writing_stderr(procs))
    clock = iter([0.0, 600.0, 605.0, 1205.0, 1210.0, 1810.0, 1815.0, 1875.0])
    config = {
        "messaging": {"nats_servers": []},
        "remote": {"reconnect_attempts": 2, "reconnect_stable_seconds": 300},
    }

    async def run():
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.transport._is_vpn_active", return_value=True),
            patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
            patch("subprocess.Popen", popen_mock),
            patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
            patch("subprocess.run"),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            return await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, "c-r-session-1", config)

    code = asyncio.run(run())
    assert code == 0
    assert popen_mock.call_count == 4


def test_given_reconnect_backoff_when_jitter_is_computed_then_delay_stays_within_bounded_spread():
    samples = [transport._jittered_backoff(4.0) for _ in range(32)]
    assert all(4.0 <= value <= 5.0 for value in samples)
    assert len(set(samples)) > 1


def test_given_default_sshd_max_startups_when_checked_then_low_limit_is_flagged_with_fix(tmp_path):
    cfg = tmp_path / "sshd_config"
    cfg.write_text("#MaxStartups 10:30:100\n", encoding="utf-8")
    warning = transport.check_local_sshd_max_startups(
        sshd_config_path=cfg,
        sshd_config_dir=tmp_path / "sshd_config.d",
        sshd_binary="/usr/sbin/sshd",
    )
    assert warning is not None
    assert "MaxStartups" in warning
    assert "60:30:200" in warning


def test_given_raised_sshd_max_startups_when_checked_then_no_warning_is_returned(tmp_path):
    cfg = tmp_path / "sshd_config"
    cfg.write_text("Include sshd_config.d/*.conf\n", encoding="utf-8")
    dropin = tmp_path / "sshd_config.d"
    dropin.mkdir()
    (dropin / "99-sessions.conf").write_text("MaxStartups 60:30:200\n", encoding="utf-8")
    warning = transport.check_local_sshd_max_startups(
        sshd_config_path=cfg,
        sshd_config_dir=dropin,
        sshd_binary="/usr/sbin/sshd",
    )
    assert warning is None


def test_given_established_ssh_session_in_transport_loop_when_remote_exits_1_then_it_reconnects_automatically(
    tmp_path, capsys
):
    procs = [
        _make_proc(1, stderr_text="Connection to server.example.com closed.\n"),
        _make_proc(0),
    ]
    popen_mock = MagicMock(side_effect=_spawn_writing_stderr(procs))
    clock = iter([0.0, 130.0, 132.0, 190.0])

    async def run():
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.transport._is_vpn_active", return_value=True),
            patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
            patch("subprocess.Popen", popen_mock),
            patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
            patch("subprocess.run"),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            return await _run_transport_loop(
                SSH_ARGS,
                MOSH_ARGS,
                CLEANUP_CMD,
                "c-r-session-1",
                {"messaging": {"nats_servers": []}},
            )

    code = asyncio.run(run())
    err = capsys.readouterr().err
    assert code == 0
    assert popen_mock.call_count == 2
    assert "Connection lost (ssh exit 1)" in err
    assert "reattaching in" in err


def test_given_auth_fault_in_transport_loop_when_credentials_return_then_it_waits_without_spending_transport_budget(
    tmp_path, capsys
):
    auth_reason = "SSO token is expired -- Token has expired and refresh failed\n"
    procs = [
        _make_proc(255, stderr_text=auth_reason),
        _make_proc(255, stderr_text=auth_reason),
        _make_proc(0),
    ]
    popen_mock = MagicMock(side_effect=_spawn_writing_stderr(procs))
    clock = {"now": 0.0}

    def advance_clock():
        val = clock["now"]
        clock["now"] += 10.0
        return val

    async def fake_sleep(seconds):
        clock["now"] += seconds

    config = {
        "messaging": {"nats_servers": []},
        "remote": {"reconnect_attempts": 1, "reconnect_auth_wait_seconds": 1800},
    }

    async def run():
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.transport._is_vpn_active", return_value=True),
            patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
            patch("subprocess.Popen", popen_mock),
            patch("ai_cli.transport._monotonic", side_effect=advance_clock),
            patch("subprocess.run"),
            patch("asyncio.sleep", side_effect=fake_sleep),
        ):
            return await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, "c-r-session-1", config)

    code = asyncio.run(run())
    err = capsys.readouterr().err
    outcome = json.loads((tmp_path / "transport-outcomes" / "c-r-session-1.json").read_text(encoding="utf-8"))
    assert code == 0
    assert popen_mock.call_count == 3
    assert "re-authenticate" in err.lower()
    assert outcome["failed_attempts"] == 0
    assert outcome["auth_faults"] == 2


def test_given_network_outage_in_transport_loop_when_network_returns_then_it_waits_without_spending_transport_budget(
    tmp_path, capsys
):
    network_reason = "ssh: connect to host server.example.com port 22: No route to host\n"
    procs = [
        _make_proc(255, stderr_text=network_reason),
        _make_proc(255, stderr_text=network_reason),
        _make_proc(0),
    ]
    popen_mock = MagicMock(side_effect=_spawn_writing_stderr(procs))
    clock = {"now": 0.0}

    def advance_clock():
        val = clock["now"]
        clock["now"] += 10.0
        return val

    async def fake_sleep(seconds):
        clock["now"] += seconds

    config = {
        "messaging": {"nats_servers": []},
        "remote": {"reconnect_attempts": 1, "reconnect_network_wait_seconds": 1800},
    }

    async def run():
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.transport._is_vpn_active", return_value=True),
            patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
            patch("subprocess.Popen", popen_mock),
            patch("ai_cli.transport._monotonic", side_effect=advance_clock),
            patch("subprocess.run"),
            patch("asyncio.sleep", side_effect=fake_sleep),
        ):
            return await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, "c-r-session-1", config)

    code = asyncio.run(run())
    err = capsys.readouterr().err
    outcome = json.loads((tmp_path / "transport-outcomes" / "c-r-session-1.json").read_text(encoding="utf-8"))
    assert code == 0
    assert popen_mock.call_count == 3
    assert "does not use the reconnect budget" in err
    assert outcome["failed_attempts"] == 0
    assert outcome["network_faults"] == 2


def test_given_sigkilled_ssh_and_banner_timeouts_in_transport_loop_when_the_host_recovers_then_it_reattaches_without_spending_budget(
    tmp_path, capsys
):
    """The SSH leg of the VPN-switching loop classifies a client-host fault the same way the
    pure-SSH runner does: an ssh child killed by SIGKILL (exit -9) and a banner-exchange
    timeout wait on the local clock instead of ending the session on a one-attempt budget."""
    banner_reason = "Connection timed out during banner exchange\nConnection to UNKNOWN port 65535 timed out\n"
    procs = [
        _make_proc(-9),
        _make_proc(255, stderr_text=banner_reason),
        _make_proc(-9),
        _make_proc(0),
    ]
    popen_mock = MagicMock(side_effect=_spawn_writing_stderr(procs))
    clock = {"now": 0.0}

    def advance_clock():
        val = clock["now"]
        clock["now"] += 10.0
        return val

    async def fake_sleep(seconds):
        clock["now"] += seconds

    config = {
        "messaging": {"nats_servers": []},
        "remote": {"reconnect_attempts": 1, "reconnect_local_wait_seconds": 1800},
    }

    async def run():
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.transport._is_vpn_active", return_value=True),
            patch("ai_cli.messaging.NATSClient", return_value=_mock_nats()),
            patch("subprocess.Popen", popen_mock),
            patch("ai_cli.transport._monotonic", side_effect=advance_clock),
            patch("subprocess.run"),
            patch("asyncio.sleep", side_effect=fake_sleep),
        ):
            return await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, "c-r-session-1", config)

    code = asyncio.run(run())
    err = capsys.readouterr().err
    outcome = json.loads((tmp_path / "transport-outcomes" / "c-r-session-1.json").read_text(encoding="utf-8"))
    assert code == 0
    assert popen_mock.call_count == 4
    assert ("exit -9" if sys.platform == "win32" else "killed by SIGKILL") in err
    assert "Network unreachable" not in err
    assert outcome["failed_attempts"] == 0
    assert outcome["local_faults"] == 3
