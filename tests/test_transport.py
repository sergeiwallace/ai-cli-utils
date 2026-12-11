"""Tests for VPN-aware transport loop and Circus watcher lifecycle."""

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ai_cli import output
from ai_cli.launch_logging import open_launch_log
from ai_cli.main import (
    _ensure_tailscale_up,
    _ensure_vpn_watcher,
    _maybe_stop_vpn_watcher,
    _run_transport_loop,
    _write_transport_state,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SSH_ARGS = ["ssh", "-t", "user@host", "bash -l -c 'ai c'"]
MOSH_ARGS = ["mosh", "user@host", "--", "bash", "-l", "-c", "ai c"]
CLEANUP_CMD = ["ai", "internal", "cleanup-session-files", "c-r-session-1"]
SESSION = "c-r-session-1"
CONFIG = {"messaging": {"nats_servers": ["nats://localhost:4222"]}}


def _make_proc(returncode=0, poll_sequence=None):
    """Create a mock Popen that behaves like a real process."""
    proc = MagicMock()
    proc.pid = 12345
    proc.returncode = returncode
    if poll_sequence is not None:
        proc.poll = MagicMock(side_effect=poll_sequence)
    else:
        # Returns None once (running), then returncode (exited)
        proc.poll = MagicMock(side_effect=[None, returncode])
    proc.wait = MagicMock(return_value=returncode)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    return proc


def _run(coro):
    return asyncio.run(coro)


def _state_file(state_dir, *, started_at, parent_pid=None, session="c-r-session-2"):
    """A transport state file as a launcher writes it, for a launcher started at *started_at*."""
    path = state_dir / f"transport-{session}.json"
    path.write_text(
        json.dumps(
            {
                "parent_pid": os.getpid() if parent_pid is None else parent_pid,
                "child_pid": 12345,
                "transport": "mosh",
                "session": session,
                "started_at": started_at.isoformat(),
            }
        )
    )
    return path


def _live_state_file(state_dir):
    return _state_file(state_dir, started_at=datetime.now(UTC))


def _state_file_from_before_a_reboot(state_dir):
    """Written by a launcher that was killed before this process started, so the pid it
    names now belongs to a different process, as after a reboot reuses pids."""
    import psutil

    started = datetime.fromtimestamp(psutil.Process(os.getpid()).create_time() - 3600, UTC)
    return _state_file(state_dir, started_at=started)


# ---------------------------------------------------------------------------
# _write_transport_state
# ---------------------------------------------------------------------------


class TestWriteTransportState:
    def test_when_called_then_writes_json_file(self, tmp_path):
        f = tmp_path / "transport-c-r-session-1.json"
        _write_transport_state(f, SESSION, 999, 12345, "mosh")
        data = json.loads(f.read_text())
        assert data["parent_pid"] == 999
        assert data["child_pid"] == 12345
        assert data["transport"] == "mosh"
        assert data["session"] == SESSION
        assert "started_at" in data


# ---------------------------------------------------------------------------
# _ensure_vpn_watcher
# ---------------------------------------------------------------------------


class TestEnsureVpnWatcher:
    def test_when_no_sessions_then_starts_circus_watcher(self, tmp_path):
        mock_client = MagicMock()
        mock_client.send_message = MagicMock(return_value={"statuses": {}})
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.process_manager._ensure_circusd", return_value="ipc:///tmp/circus.endpoint"),
            patch("ai_cli.transport.shutil.which", return_value="/usr/local/bin/ai"),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            _ensure_vpn_watcher(CONFIG)

        add_calls = [c for c in mock_client.send_message.call_args_list if c[0][0] == "add"]
        assert len(add_calls) == 1
        assert add_calls[0][1]["name"] == "watch-vpn"

    def test_when_transport_files_exist_then_skips_circus(self, tmp_path):
        # Another session already running — watcher already started
        _live_state_file(tmp_path)
        mock_client = MagicMock()
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.process_manager._ensure_circusd", return_value="ipc:///tmp/circus.endpoint"),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            _ensure_vpn_watcher(CONFIG)

        mock_client.send_message.assert_not_called()

    @pytest.mark.parametrize("left_by", ["a_reused_pid", "a_gone_pid"])
    def test_given_a_state_file_left_by_a_killed_launcher_when_a_new_launch_starts_then_the_watcher_starts_and_the_file_is_removed(
        self, tmp_path, left_by
    ):
        """A launcher killed by SIGKILL never reaches the unlink that follows its transport child,
        so its state file stays behind. The next launch read any such file as a live session that
        had already started the watcher, and ran with no VPN switching at all."""
        import psutil

        stale = _state_file_from_before_a_reboot(tmp_path)
        mock_client = MagicMock()
        mock_client.send_message = MagicMock(return_value={"statuses": {}})
        gone = patch("ai_cli.transport.psutil.Process", side_effect=psutil.NoSuchProcess(os.getpid()))
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.process_manager._ensure_circusd", return_value="ipc:///tmp/circus.endpoint"),
            patch("ai_cli.transport.shutil.which", return_value="/usr/local/bin/ai"),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            if left_by == "a_gone_pid":
                with gone:
                    _ensure_vpn_watcher(CONFIG)
            else:
                _ensure_vpn_watcher(CONFIG)

        add_calls = [c for c in mock_client.send_message.call_args_list if c[0][0] == "add"]
        assert len(add_calls) == 1, "a dead launcher's state file stopped the VPN watcher from starting"
        assert not stale.exists()

    def test_given_an_unreadable_state_file_when_a_new_launch_starts_then_it_is_kept_and_counted_as_live(
        self, tmp_path
    ):
        """Only a proved-dead launcher's file is removed: a half-written one may belong to a
        launcher that is writing it right now."""
        partial = tmp_path / "transport-c-r-session-2.json"
        partial.write_text('{"parent_pid": ')
        mock_client = MagicMock()
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.process_manager._ensure_circusd", return_value="ipc:///tmp/circus.endpoint"),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            _ensure_vpn_watcher(CONFIG)

        mock_client.send_message.assert_not_called()
        assert partial.exists()

    def test_when_watcher_already_in_circus_then_skips_add(self, tmp_path):
        mock_client = MagicMock()
        mock_client.send_message = MagicMock(return_value={"statuses": {"watch-vpn": "active"}})
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.process_manager._ensure_circusd", return_value="ipc:///tmp/circus.endpoint"),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            _ensure_vpn_watcher(CONFIG)

        add_calls = [c for c in mock_client.send_message.call_args_list if c[0][0] == "add"]
        assert len(add_calls) == 0

    def test_when_circus_unavailable_then_does_not_raise(self, tmp_path):
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.process_manager._ensure_circusd", side_effect=RuntimeError("circus down")),
        ):
            _ensure_vpn_watcher(CONFIG)  # Should not raise


# ---------------------------------------------------------------------------
# _maybe_stop_vpn_watcher
# ---------------------------------------------------------------------------


class TestMaybeStopVpnWatcher:
    def test_when_no_sessions_remain_then_stops_watcher(self, tmp_path):
        mock_client = MagicMock()
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            _maybe_stop_vpn_watcher()

        mock_client.send_message.assert_called_once_with("rm", name="watch-vpn")

    def test_when_sessions_remain_then_does_not_stop(self, tmp_path):
        _live_state_file(tmp_path)
        mock_client = MagicMock()
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            _maybe_stop_vpn_watcher()

        mock_client.send_message.assert_not_called()

    def test_when_circus_unavailable_then_does_not_raise(self, tmp_path):
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("circus.client.CircusClient", side_effect=Exception("circus down")),
        ):
            _maybe_stop_vpn_watcher()  # Should not raise

    def test_given_only_a_killed_launchers_state_file_when_the_last_session_ends_then_it_stops_the_watcher(
        self, tmp_path
    ):
        _state_file_from_before_a_reboot(tmp_path)
        mock_client = MagicMock()
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("circus.client.CircusClient", return_value=mock_client),
        ):
            _maybe_stop_vpn_watcher()

        mock_client.send_message.assert_called_once_with("rm", name="watch-vpn")


# ---------------------------------------------------------------------------
# _run_transport_loop
# ---------------------------------------------------------------------------


def _mock_nats_client(subscribe_cb_store=None):
    nc = MagicMock()
    nc.nc = MagicMock()
    nc.connect = AsyncMock()
    nc.close = AsyncMock()

    async def fake_subscribe(subject, callback):
        if not nc.nc:
            return
        if subscribe_cb_store is not None:
            subscribe_cb_store["cb"] = callback
        await asyncio.Event().wait()

    nc.subscribe = fake_subscribe
    return nc


class TestRunTransportLoop:
    def test_given_mosh_writes_stderr_when_the_client_exits_then_the_launch_log_keeps_it(self, tmp_path, capfd):
        path = tmp_path / "launch.log"
        path.touch()
        message = "No response on the transport data channel"
        launch_log = open_launch_log(str(path))
        previous = output.attach_file_sink(launch_log.write_line)
        try:
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
                patch("ai_cli.messaging.NATSClient", return_value=_mock_nats_client()),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 120.0]),
            ):
                asyncio.run(
                    _run_transport_loop(
                        SSH_ARGS,
                        [sys.executable, "-c", f"import sys; sys.stderr.write({message!r}); sys.exit(37)"],
                        [sys.executable, "-c", "pass"],
                        SESSION,
                        CONFIG,
                    )
                )
        finally:
            output.attach_file_sink(previous)
            launch_log.close()

        assert message in capfd.readouterr().err
        assert message in path.read_text(encoding="utf-8")

    def test_given_vpn_and_nats_states_when_a_transport_runs_and_exits_then_it_is_chosen_recorded_and_cleaned_up(
        self, tmp_path
    ):
        """No VPN picks mosh, a VPN picks ssh, and a missing NATS changes neither.

        While it runs the session has a state file naming the transport; on a clean
        exit the loop ends, the state file is gone and the cleanup command runs once.
        """
        rows = [
            # vpn active, nats available, expected argv, expected transport
            (False, True, MOSH_ARGS, "mosh"),
            (True, True, SSH_ARGS, "ssh"),
            (False, False, MOSH_ARGS, "mosh"),
        ]
        wrong = []
        for vpn, nats_up, expected_args, expected_transport in rows:
            proc = _make_proc(returncode=0, poll_sequence=[None, 0])
            nc = _mock_nats_client()
            if not nats_up:
                nc.nc = None
            written = []

            def capture_write(path, session, ppid, cpid, transport, _written=written):
                _written.append(transport)
                _write_transport_state(path, session, ppid, cpid, transport)

            async def run(vpn=vpn, nc=nc, proc=proc, capture_write=capture_write):
                with (
                    patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                    patch("ai_cli.transport._is_vpn_active", return_value=vpn),
                    patch("ai_cli.messaging.NATSClient", return_value=nc),
                    patch("subprocess.Popen", return_value=proc) as mock_popen,
                    patch("ai_cli.transport._write_transport_state", side_effect=capture_write),
                    patch("ai_cli.transport._monotonic", side_effect=[0.0, 10.0]),
                    patch("subprocess.run") as mock_run,
                    patch("asyncio.sleep", new_callable=AsyncMock),
                ):
                    await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)
                return [c.args[0] for c in mock_popen.call_args_list], mock_run.call_args_list

            launched, run_calls = asyncio.run(run())
            got = (
                launched,
                written[:1],
                (tmp_path / f"transport-{SESSION}.json").exists(),
                [c.args[0] for c in run_calls].count(CLEANUP_CMD),
            )
            if got != ([expected_args], [expected_transport], False, 1):
                wrong.append(((vpn, nats_up), got))
        assert wrong == []

    def test_given_a_clean_mosh_exit_when_it_was_quick_or_long_then_only_the_quick_one_gets_a_diagnostic(
        self, tmp_path, capsys
    ):
        """Mosh returning 0 after a fast exit is ambiguous — it can be a
        real user detach or the remote side silently failing to start a session
        (e.g. a transient session-name collision). The mosh-fail branch only fires on
        a non-zero return code, so this case previously fell through to a bare, silent
        exit with no diagnostic at all. A session that ran 15s or more and ended
        cleanly is a normal detach and gets no diagnostic noise.
        """
        rows = [(8.0, True), (20.0, False)]
        wrong = []
        for elapsed, diagnosed in rows:
            proc = _make_proc(returncode=0, poll_sequence=[None, 0])
            nc = _mock_nats_client()

            async def run(elapsed=elapsed, proc=proc, nc=nc):
                with (
                    patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                    patch("ai_cli.transport._is_vpn_active", return_value=False),
                    patch("ai_cli.messaging.NATSClient", return_value=nc),
                    patch("subprocess.Popen", return_value=proc),
                    patch("ai_cli.transport._monotonic", side_effect=[0.0, elapsed]),
                    patch("subprocess.run"),
                    patch("asyncio.sleep", new_callable=AsyncMock),
                ):
                    await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)

            asyncio.run(run())
            err = capsys.readouterr().err
            fragments = [f"mosh session ended after {elapsed}s", "exit code 0", "try the command again"]
            shown = [f in err for f in fragments]
            if shown != [diagnosed] * len(fragments):
                wrong.append((elapsed, err))
        assert wrong == []

    def test_when_nats_message_received_then_terminates_proc_and_loops(self, tmp_path):
        """NATS vpn.state.changed → proc.terminate() → reconnect with new transport."""
        subscribe_store = {}
        nc = _mock_nats_client(subscribe_cb_store=subscribe_store)

        # First iteration: mosh (no VPN), terminated by NATS message
        # Second iteration: SSH (VPN active), exits cleanly
        vpn_states = iter([False, True])

        proc1 = MagicMock()
        proc1.pid = 1111
        proc1.returncode = None
        proc1.terminate = MagicMock()
        proc1.wait = MagicMock(return_value=1)
        # Return None twice so vpn_changed.is_set() is checked after the event fires
        proc1.poll = MagicMock(side_effect=[None, None, 1])

        proc2 = _make_proc(returncode=0, poll_sequence=[None, 0])
        procs = iter([proc1, proc2])

        sleep_count = {"n": 0}

        async def fake_sleep(n):
            sleep_count["n"] += 1
            # On first sleep, fire the NATS callback to signal VPN change
            if sleep_count["n"] == 1 and "cb" in subscribe_store:
                await subscribe_store["cb"](MagicMock())

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", side_effect=vpn_states),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", side_effect=lambda args, **kwargs: next(procs)),
                patch("asyncio.sleep", side_effect=fake_sleep),
                # iter 1: start=0.0, end=0.0 (vpn_changed→continue); iter 2: start=0.0, end=10.0
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 0.0, 0.0, 10.0]),
                patch("subprocess.run"),
            ):
                await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)

        asyncio.run(run())
        proc1.terminate.assert_called_once()

    def test_when_mosh_fails_outside_named_diagnostic_windows_then_prints_fallback(self, tmp_path, capsys):
        proc = _make_proc(returncode=1, poll_sequence=[None, 1])
        nc = _mock_nats_client()

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", return_value=proc),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 60.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)

        asyncio.run(run())
        err = capsys.readouterr().err
        assert "mosh exited without a recognized diagnostic branch" in err
        assert "returncode=1, elapsed=60.0s" in err
        assert "please retry and report if it recurs" in err

    def test_when_mosh_fails_fast_with_vpn_then_switches_to_ssh(self, tmp_path):
        proc_mosh = _make_proc(returncode=1, poll_sequence=[None, 1])
        proc_ssh = _make_proc(returncode=0, poll_sequence=[None, 0])
        nc = _mock_nats_client()
        procs = iter([proc_mosh, proc_ssh])
        vpn_states = iter([False, True, True])

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", side_effect=vpn_states),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", side_effect=lambda args, **kwargs: next(procs)) as mock_popen,
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 5.0, 0.0, 10.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
                patch("ai_cli.main.time.sleep"),
            ):
                await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)
                return mock_popen.call_args_list

        call_list = asyncio.run(run())
        # First call: mosh, second call: ssh
        assert call_list[0][0][0] == MOSH_ARGS
        assert call_list[1][0][0] == SSH_ARGS

    def test_given_no_tailscale_host_or_one_that_stays_down_when_mosh_fails_fast_then_it_falls_back_to_ssh(
        self, tmp_path, capsys
    ):
        rows = [None, False]  # no tailscale host; tailscale host whose bring-up fails
        wrong = []
        for tailscale_up in rows:
            popen_calls = iter(
                [_make_proc(returncode=1, poll_sequence=[None, 1]), _make_proc(returncode=0, poll_sequence=[None, 0])]
            )
            nc = _mock_nats_client()
            extra = {} if tailscale_up is None else {"tailscale_host": "100.64.0.1"}

            async def run(popen_calls=popen_calls, nc=nc, extra=extra, tailscale_up=tailscale_up):
                with (
                    patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                    patch("ai_cli.transport._is_vpn_active", return_value=False),
                    patch("ai_cli.messaging.NATSClient", return_value=nc),
                    patch("subprocess.Popen", side_effect=popen_calls) as mock_popen,
                    patch("ai_cli.transport._monotonic", side_effect=[0.0, 1.0, 0.0, 5.0]),
                    patch("subprocess.run"),
                    patch("asyncio.sleep", new_callable=AsyncMock),
                    patch("ai_cli.transport._ensure_tailscale_up", new_callable=AsyncMock, return_value=tailscale_up),
                ):
                    await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG, **extra)
                return [c.args[0] for c in mock_popen.call_args_list]

            launched = asyncio.run(run())
            err = capsys.readouterr().err
            if launched != [MOSH_ARGS, SSH_ARGS] or "falling back to SSH" not in err:
                wrong.append((tailscale_up, launched, err))
        assert wrong == []

    @pytest.mark.parametrize("returncode", [0, 1])
    def test_given_remote_error_then_warning_when_mosh_exits_fast_then_the_error_is_the_last_line(
        self, returncode, tmp_path, capsys
    ):
        """The remote stderr of a failed `ai c -F 1 -r -R` (2026-10-13): a warning follows the error.

        mosh reported that run as exit 0; a non-zero exit used to be read as "host
        unreachable" and re-run the failing command over SSH.
        """
        proc = _make_proc(returncode=returncode, poll_sequence=[None, returncode])
        nc = _mock_nats_client()
        stderr = (
            "[firstmate] firstmate registered: agent hub-fw-chief-1 (FM_HOME=/state/fm)\n"
            "[launch] Error: no matching session found for 'c-r-hub-fw-chief-1'\n"
            "[daemon] stale-session-reaper: failed to start ([Errno 2] No such file or directory: 'circusd')\n"
        )

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", return_value=proc),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 1.0]),
                patch("subprocess.run", side_effect=[MagicMock(returncode=0, stdout=stderr, stderr=""), MagicMock()]),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                await _run_transport_loop(
                    SSH_ARGS,
                    MOSH_ARGS,
                    CLEANUP_CMD,
                    SESSION,
                    CONFIG,
                    diagnostic_ssh_args=["ssh", "user@host"],
                    remote_diagnostic_file=".local/state/ai-cli-utils/transport-errors/failed.stderr",
                )

        asyncio.run(run())
        err = capsys.readouterr().err
        assert "falling back to SSH" not in err
        last = err.strip().splitlines()[-1]
        assert last.endswith(
            "Remote launch failed after 1.0s, giving up: "
            "[launch] Error: no matching session found for 'c-r-hub-fw-chief-1'"
        )

    def test_when_mosh_fast_exit_has_remote_error_then_prints_it_without_reexecuting_command(self, tmp_path, capsys):
        """A diagnostic read must only tail the failed attempt's saved stderr."""
        proc = _make_proc(returncode=0, poll_sequence=[None, 0])
        nc = _mock_nats_client()
        diagnostic_ssh_args = ["ssh", "-T", "-o", "BatchMode=yes", "user@host"]
        diagnostic_result = MagicMock(returncode=0, stdout="create_worktree: refusing to delete it\n", stderr="")

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", return_value=proc),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 1.0]),
                patch("subprocess.run", side_effect=[diagnostic_result, MagicMock()]) as mock_run,
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                await _run_transport_loop(
                    SSH_ARGS,
                    MOSH_ARGS,
                    CLEANUP_CMD,
                    SESSION,
                    CONFIG,
                    diagnostic_ssh_args=diagnostic_ssh_args,
                    remote_diagnostic_file=".local/state/ai-cli-utils/transport-errors/failed.stderr",
                )
                return mock_run.call_args_list

        calls = asyncio.run(run())
        err = capsys.readouterr().err
        assert "create_worktree: refusing to delete it" in err
        assert (
            err.strip()
            .splitlines()[-1]
            .endswith("Remote launch failed after 1.0s, giving up: create_worktree: refusing to delete it")
        )
        diagnostic_command = calls[0].args[0]
        assert diagnostic_command[: len(diagnostic_ssh_args)] == diagnostic_ssh_args
        assert "tail -n 50" in diagnostic_command[-1]
        assert " ai " not in diagnostic_command[-1]

    def test_when_mosh_and_ssh_both_fail_without_vpn_then_gives_up(self, tmp_path, capsys):
        # Mosh fails fast, SSH also fails fast → SSH retry backoff → give up.
        mosh_proc = _make_proc(returncode=1, poll_sequence=[None, 1])
        ssh_proc = _make_proc(returncode=1, poll_sequence=[None, 1])
        nc = _mock_nats_client()
        popen_calls = iter([mosh_proc, ssh_proc])

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", side_effect=popen_calls),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 1.0, 0.0, 1.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
                patch("time.sleep"),
            ):
                await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)

        asyncio.run(run())
        assert "giving up" in capsys.readouterr().err

    def test_when_mosh_fails_and_tailscale_recovers_then_mosh_retried(self, tmp_path, capsys):
        # Mosh fails fast, Tailscale comes up, mosh retried and succeeds.
        mosh_fail = _make_proc(returncode=1, poll_sequence=[None, 1])
        mosh_ok = _make_proc(returncode=0, poll_sequence=[None, 0])
        nc = _mock_nats_client()
        popen_calls = iter([mosh_fail, mosh_ok])

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", side_effect=popen_calls),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 1.0, 0.0, 5.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
                patch("ai_cli.transport._ensure_tailscale_up", new_callable=AsyncMock, return_value=True),
            ):
                await _run_transport_loop(
                    SSH_ARGS,
                    MOSH_ARGS,
                    CLEANUP_CMD,
                    SESSION,
                    CONFIG,
                    tailscale_host="100.64.0.1",
                )

        asyncio.run(run())
        err = capsys.readouterr().err
        assert "Tailscale up" in err
        assert "retrying mosh" in err
        assert "falling back to SSH" not in err

    def test_when_mosh_fails_twice_with_tailscale_reachable_then_ssh_fallback_not_infinite_retry(
        self, tmp_path, capsys
    ):
        # Regression: mosh fails fast, Tailscale/SSH reports
        # reachable (as it always will when only mosh's UDP data channel is
        # blocked, e.g. by a remote firewall), mosh is retried once and fails
        # fast again. Must fall back to SSH instead of retrying forever.
        mosh_fail_1 = _make_proc(returncode=1, poll_sequence=[None, 1])
        mosh_fail_2 = _make_proc(returncode=1, poll_sequence=[None, 1])
        ssh_ok = _make_proc(returncode=0, poll_sequence=[None, 0])
        nc = _mock_nats_client()
        popen_mock = MagicMock(side_effect=[mosh_fail_1, mosh_fail_2, ssh_ok])

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=False),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", popen_mock),
                patch(
                    "ai_cli.transport._monotonic",
                    side_effect=[0.0, 1.0, 0.0, 1.0, 0.0, 10.0],
                ),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
                patch("ai_cli.transport._ensure_tailscale_up", new_callable=AsyncMock, return_value=True),
            ):
                await _run_transport_loop(
                    SSH_ARGS,
                    MOSH_ARGS,
                    CLEANUP_CMD,
                    SESSION,
                    CONFIG,
                    tailscale_host="100.64.0.1",
                )

        asyncio.run(run())
        err = capsys.readouterr().err
        assert popen_mock.call_count == 3
        assert err.count("retrying mosh") == 1
        assert "falling back to ssh" in err.lower()
        assert "UDP" in err
        assert "firewall" in err.lower()

    def test_when_mosh_running_and_vpn_detected_by_poll_then_switches_to_ssh(self, tmp_path):
        """Direct VPN poll fallback: mosh hangs (UDP blocked), NATS unavailable.

        Mosh never exits. The inner loop polls VPN every vpn_poll_interval seconds.
        On the first poll tick (interval=3s / 0.5s = tick 6) VPN is detected and mosh
        is terminated, causing the outer loop to restart with SSH.
        """
        nc = _mock_nats_client()
        nc.nc = None  # NATS unavailable — no vpn.state.changed signal

        # mosh: never exits on its own — simulates UDP-blocked mosh
        proc_mosh = MagicMock()
        proc_mosh.pid = 1111
        proc_mosh.returncode = None
        proc_mosh.terminate = MagicMock()
        proc_mosh.wait = MagicMock(return_value=0)
        # 7 None polls before terminate() kicks in, then stops
        proc_mosh.poll = MagicMock(side_effect=[None] * 7)

        proc_ssh = _make_proc(returncode=0, poll_sequence=[None, 0])
        procs = iter([proc_mosh, proc_ssh])

        # VPN state: False for initial check (→ mosh), True for every poll tick after
        vpn_call_count = {"n": 0}

        def vpn_side_effect(cache_ttl=0):
            vpn_call_count["n"] += 1
            return vpn_call_count["n"] > 1  # First call False, rest True

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", side_effect=vpn_side_effect),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", side_effect=lambda args, **kwargs: next(procs)) as mock_popen,
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 0.0, 0.0, 10.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)
            return mock_popen.call_args_list

        call_list = asyncio.run(run())
        proc_mosh.terminate.assert_called_once()
        assert call_list[0][0][0] == MOSH_ARGS
        assert call_list[1][0][0] == SSH_ARGS

    def test_when_ssh_fails_fast_with_vpn_then_retries_with_backoff(self, tmp_path, capsys):
        """SSH fails quickly while VPN is active → retry with backoff, then give up."""
        # Initial SSH + 3 retries, all failing fast
        procs = iter(
            [
                _make_proc(returncode=1, poll_sequence=[None, 1]),
                _make_proc(returncode=1, poll_sequence=[None, 1]),
                _make_proc(returncode=1, poll_sequence=[None, 1]),
                _make_proc(returncode=1, poll_sequence=[None, 1]),
            ]
        )
        nc = _mock_nats_client()

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", return_value=True),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", side_effect=lambda args, **kwargs: next(procs)),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 1.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
                patch("ai_cli.main.time.sleep"),
            ):
                await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)

        asyncio.run(run())
        assert "giving up" in capsys.readouterr().err

    def test_when_ssh_fails_fast_without_vpn_then_gives_up(self, tmp_path, capsys):
        """SSH exits fast when VPN dropped after the session started → give up."""
        proc = _make_proc(returncode=1, poll_sequence=[None, 1])
        nc = _mock_nats_client()
        # VPN active at start (→ ssh), then gone when SSH exits fast
        vpn_states = iter([True, False])

        async def run():
            with (
                patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
                patch("ai_cli.transport._is_vpn_active", side_effect=vpn_states),
                patch("ai_cli.messaging.NATSClient", return_value=nc),
                patch("subprocess.Popen", return_value=proc),
                patch("ai_cli.transport._monotonic", side_effect=[0.0, 1.0]),
                patch("subprocess.run"),
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                await _run_transport_loop(SSH_ARGS, MOSH_ARGS, CLEANUP_CMD, SESSION, CONFIG)

        asyncio.run(run())
        assert "giving up" in capsys.readouterr().err


class TestEnsureTailscaleUp:
    def test_given_a_reachable_host_or_an_unreachable_one_off_macos_when_ensured_then_only_reachable_is_up(self):
        rows = [(True, "darwin", True), (False, "linux", False)]
        got = []
        for reachable, platform, _ in rows:

            async def run(reachable=reachable, platform=platform):
                with (
                    patch("ai_cli.transport.asyncio.to_thread", new_callable=AsyncMock, return_value=reachable),
                    patch("ai_cli.main.sys.platform", platform),
                ):
                    return await _ensure_tailscale_up("100.64.0.1", timeout=0)

            got.append((reachable, platform, asyncio.run(run())))
        assert got == rows

    def test_given_tailscale_stopped_or_running_on_macos_when_the_host_comes_up_then_only_a_stopped_app_is_opened(
        self,
    ):
        rows = [
            # tailscale already running, app opened
            (False, True),
            (True, False),
        ]
        got = []
        for running, _ in rows:
            open_calls = []
            # Sequence: _reachable(first), _tailscale_running, _reachable(poll→True)
            bool_results = iter([False, running, True])

            async def mock_to_thread(fn, *args, _open_calls=open_calls, _results=bool_results, **kwargs):
                import subprocess as _sp

                if fn is _sp.run:
                    _open_calls.append(args[0] if args else [])
                    return None
                return next(_results)

            async def run(mock_to_thread=mock_to_thread):
                with (
                    patch("ai_cli.transport.asyncio.to_thread", side_effect=mock_to_thread),
                    patch("ai_cli.main.sys.platform", "darwin"),
                    patch("ai_cli.transport.asyncio.sleep", new_callable=AsyncMock),
                ):
                    return await _ensure_tailscale_up("100.64.0.1", timeout=5)

            assert asyncio.run(run()) is True
            opened = any("-gj" in str(c) and "Tailscale" in str(c) for c in open_calls)
            got.append((running, opened))
        assert got == rows

    def test_when_tailscale_does_not_come_up_within_timeout_then_returns_false(self):
        async def run():
            with (
                patch("ai_cli.transport.asyncio.to_thread", new_callable=AsyncMock, return_value=False),
                patch("ai_cli.main.sys.platform", "darwin"),
                patch("ai_cli.transport.asyncio.sleep", new_callable=AsyncMock),
                patch("ai_cli.main.time.monotonic", side_effect=[0.0, 0.0, 100.0]),
            ):
                return await _ensure_tailscale_up("100.64.0.1", timeout=5)

        assert asyncio.run(run()) is False


# Windows refuses to replace a file another handle has open, so the observation this
# test makes (an open reader keeps the old record) exists only on POSIX.
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX replace semantics: an open reader keeps the old file")
def test_given_an_existing_outcome_record_when_it_is_rewritten_then_the_old_record_is_replaced_whole(tmp_path):
    """A client killed mid-write left a 0-byte outcome record.

    Function-level because the run loop cannot be killed inside this write cheaply;
    this pins the frozen bug reproduction. A truncate-then-write rewrites the record
    in place, so a reader of the old record sees it emptied first; a replace leaves
    the old record whole until the new one exists.
    """
    from ai_cli.transport import _write_transport_outcome

    path = tmp_path / "transport-outcomes" / "c-r-session-1.json"
    _write_transport_outcome(path, verdict="reconnecting")
    with path.open() as old_reader:
        _write_transport_outcome(path, verdict="terminated")
        assert json.loads(old_reader.read())["verdict"] == "reconnecting"
    assert json.loads(path.read_text())["verdict"] == "terminated"
    assert [p.name for p in path.parent.iterdir()] == [path.name], "no temp file is left behind"
