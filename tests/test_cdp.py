"""Tests for ai cdp start/stop/status subcommand."""

import dataclasses
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest
from process_ownership import owned_sleeper, reap, spawn_owned, spawn_owned_sleeper

from ai_cli import tunnel
from ai_cli.main import (
    _cmd_cdp_start,
    _cmd_cdp_status,
    _cmd_cdp_stop,
    _find_chrome_binary,
    cli,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(binary_path="", port=9222):
    cfg = {}
    if binary_path or port != 9222:
        cfg["cdp"] = {}
        if binary_path:
            cfg["cdp"]["binary_path"] = binary_path
        if port != 9222:
            cfg["cdp"]["port"] = port
    return cfg


_REAL_WRITE_PROCESS_IDENTITY = tunnel._write_process_identity


def _write_stub_process_identity(path: Path, pid: int, port: int) -> bool:
    identity = tunnel._ManagedProcessIdentity(
        version=tunnel._PROCESS_STATE_VERSION,
        pid=pid,
        create_time=1.0,
        executable="/usr/bin/chrome",
        command=("/usr/bin/chrome", f"--remote-debugging-port={port}"),
        port=port,
    )
    payload = dataclasses.asdict(identity)
    payload["command"] = list(identity.command)
    path.write_text(json.dumps(payload, sort_keys=True))
    return True


@pytest.fixture(autouse=True)
def _managed_process_state_writer():
    with patch("ai_cli.tunnel._write_process_identity", side_effect=_write_stub_process_identity):
        yield


def test_given_cdp_identity_stub_when_compared_to_real_writer_then_shape_matches_and_reader_accepts_it(tmp_path):
    stub_path = tmp_path / "stub.pid"
    real_path = tmp_path / "real.pid"

    assert tunnel._write_process_identity(stub_path, os.getpid(), 9222) is True
    assert _REAL_WRITE_PROCESS_IDENTITY(real_path, os.getpid(), 9222) is True

    stub_payload = json.loads(stub_path.read_text())
    real_payload = json.loads(real_path.read_text())
    stub_identity = tunnel._read_process_identity(stub_path, 9222)
    real_identity = tunnel._read_process_identity(real_path, 9222)

    assert stub_identity is not None
    assert real_identity is not None
    assert (stub_identity.pid, stub_identity.port) == (os.getpid(), 9222)
    assert set(stub_payload) == set(real_payload)
    assert {k: type(v) for k, v in stub_payload.items()} == {k: type(v) for k, v in real_payload.items()}


# ---------------------------------------------------------------------------
# _find_chrome_binary
# ---------------------------------------------------------------------------


class TestFindChromeBinary:
    def test_when_binary_path_configured_and_exists_then_returns_it(self, tmp_path):
        chrome = tmp_path / "chrome"
        chrome.write_text("")
        config = {"cdp": {"binary_path": str(chrome)}}
        assert _find_chrome_binary(config) == str(chrome)

    def test_when_binary_path_configured_but_missing_then_returns_none(self, tmp_path):
        config = {"cdp": {"binary_path": str(tmp_path / "nothere")}}
        assert _find_chrome_binary(config) is None

    def test_when_no_config_and_shutil_which_finds_candidate_then_returns_it(self):
        with patch("shutil.which", side_effect=lambda c: "/usr/bin/chromium" if c == "chromium" else None):
            with patch.object(sys, "platform", "linux"):
                result = _find_chrome_binary({})
        assert result == "/usr/bin/chromium"

    def test_when_no_config_and_path_exists_on_macos_then_returns_it(self):
        mac_path = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        with patch("shutil.which", return_value=None):
            with patch("ai_cli.main.Path.exists", return_value=True):
                with patch.object(sys, "platform", "darwin"):
                    result = _find_chrome_binary({})
        assert result == mac_path

    def test_when_nothing_found_then_returns_none(self):
        with patch("shutil.which", return_value=None):
            with patch("ai_cli.main.Path.exists", return_value=False):
                result = _find_chrome_binary({})
        assert result is None

    def test_when_windows_and_nothing_found_then_returns_none(self):
        with patch("shutil.which", return_value=None):
            with patch("ai_cli.main.Path.exists", return_value=False):
                with patch.object(sys, "platform", "win32"):
                    result = _find_chrome_binary({})
        assert result is None

    # Microsoft Edge, added because some managed endpoints ship Edge and no Chrome.
    # Each platform gets its own case: the candidate lists are per-platform, so one
    # passing case says nothing about the other two.
    #
    # These simulate "only Edge exists" by matching a distinctive TOKEN rather than
    # comparing a stringified Path to a literal. `str(Path(...))` is separator-dependent:
    # on Windows, `str(WindowsPath("/Applications/Microsoft Edge.app/..."))` comes back
    # with backslashes, so an equality check against the POSIX literal matches nothing,
    # every candidate reports absent and the finder returns None. That is how the first
    # version of this test passed on macOS and failed on the Windows CI runner.

    def test_when_only_edge_exists_on_macos_then_returns_edge(self):
        edge = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
        with patch("shutil.which", return_value=None):
            with patch("ai_cli.main.Path.exists", lambda self: "Microsoft Edge.app" in str(self)):
                with patch.object(sys, "platform", "darwin"):
                    result = _find_chrome_binary({})
        assert result == edge

    def test_when_only_edge_exists_on_windows_then_returns_edge(self):
        edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
        with patch("shutil.which", return_value=None):
            with patch("ai_cli.main.Path.exists", lambda self: "msedge.exe" in str(self)):
                with patch.object(sys, "platform", "win32"):
                    result = _find_chrome_binary({})
        # The x86 path is listed before the 64-bit one, so "any msedge.exe exists"
        # must resolve to it -- which also pins the intended within-Edge ordering.
        assert result == edge

    def test_when_only_edge_on_path_on_linux_then_returns_edge(self):
        with patch(
            "shutil.which",
            side_effect=lambda c: "/usr/bin/microsoft-edge" if c == "microsoft-edge" else None,
        ):
            with patch("ai_cli.main.Path.exists", return_value=False):
                with patch.object(sys, "platform", "linux"):
                    result = _find_chrome_binary({})
        assert result == "/usr/bin/microsoft-edge"

    def test_when_chrome_and_edge_both_exist_then_chrome_still_wins(self):
        # Ordering control. Edge is appended last precisely so that adding it cannot
        # change what a machine already carrying Chrome resolves to; without this case
        # a reordering regression would pass the three cases above unnoticed.
        with patch("shutil.which", return_value=None):
            with patch("ai_cli.main.Path.exists", return_value=True):
                with patch.object(sys, "platform", "darwin"):
                    result = _find_chrome_binary({})
        assert result == "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def _simulate_linux(target):
    """Run a Linux-branch test on any host that can represent Linux paths.

    ``_linux_display_env`` returns ``{}`` off Linux, so a test about Linux display
    composition has to declare the platform to reach the code at all. Two things
    beyond ``sys.platform`` are then needed, and they belong together here rather
    than at five call sites where the second keeps getting forgotten.

    ``os.getuid`` -- the Linux branch calls it just past the early return, and it
    exists only on POSIX. Patched with ``create=True``, which is load-bearing:
    ``patch.object`` refuses an attribute the host does not already have, and on
    Windows that is exactly this one. Fixing the uid at 1000 also keeps the
    composed ``/run/user/<uid>`` path identical on every host.

    A Windows skip -- not a workaround, a real limit. ``pathlib`` chooses its
    flavour from ``os.name`` at import time, so no patch can make ``Path`` produce
    a ``PosixPath`` there. ``Path("/run/user/1000")`` is a ``WindowsPath`` whose
    ``str()`` is ``\\run\\user\\1000`` and whose ``is_absolute()`` is False, so
    ``resolve_base_dir`` rejects it with ``ValueError: fallback for
    XDG_RUNTIME_DIR must be an absolute path`` -- correctly, per the XDG spec's
    relative-path rule. A Windows host cannot represent the Linux paths this
    branch composes, so it cannot host these assertions. macOS can, and does.
    """
    target = pytest.mark.skipif(
        sys.platform == "win32",
        reason="pathlib cannot produce POSIX-absolute paths on Windows, so the Linux branch is unrepresentable",
    )(target)
    target = patch.object(os, "getuid", lambda: 1000, create=True)(target)
    return patch.object(sys, "platform", "linux")(target)


# ---------------------------------------------------------------------------
# _cmd_cdp_start
# ---------------------------------------------------------------------------


@_simulate_linux
class TestCmdCdpStart:
    @pytest.fixture(autouse=True)
    def _requested_port_free(self):
        # Keep these tests deterministic: the requested port is free, so the
        # auto-increment path is not taken (that path has its own test class).
        with patch("ai_cli.tunnel._port_in_use", return_value=False):
            yield

    def test_when_not_running_then_launches_chrome_and_writes_pid(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, True, {})

        pid_file = tmp_path / "cdp-9222.pid"
        assert pid_file.exists()
        identity = tunnel._read_process_identity(pid_file, 9222)
        assert identity is not None
        assert (identity.pid, identity.port) == (12345, 9222)

    def test_launch_args_carry_remote_allow_origins_exactly_once(self, tmp_path):
        # Chromium and Edge 111+ reject a DevTools handshake whose Origin is not allowed,
        # and the rejection presents as a hang, so the flag's absence has no error to find.
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, True, {})

        argv = mock_popen.call_args[0][0]
        assert argv.count("--remote-allow-origins=*") == 1

    @pytest.mark.parametrize(
        ("config", "expected"),
        [({}, "--class=cdp-chrome"), ({"cdp": {"wm_class": "myapp"}}, "--class=myapp")],
        ids=["default", "configured"],
    )
    def test_given_linux_when_starting_then_passes_the_window_class(self, tmp_path, config, expected):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel.get_xdg_data_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=MagicMock(pid=12345)) as mock_popen,
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, False, config)

        argv = mock_popen.call_args.args[0]
        assert [arg for arg in argv if arg.startswith("--class=")] == [expected]

    def test_when_not_running_then_prints_ready(self, tmp_path, capsys):
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, True, {})

        assert "CDP ready at localhost:9222" in capsys.readouterr().out

    def test_when_readiness_poll_times_out_then_prints_warning(self, tmp_path, capsys):
        mock_proc = MagicMock()
        mock_proc.pid = 99
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen", side_effect=OSError("refused")),
            patch("ai_cli.main.time.monotonic", side_effect=[0.0, 10.0]),
            patch("ai_cli.main.time.sleep"),
        ):
            _cmd_cdp_start(9222, True, {})

        out = capsys.readouterr().out
        assert "not yet responding" in out
        assert "(PID 99)" in out

    def test_when_readiness_poll_retries_then_sleeps_and_succeeds(self, tmp_path, capsys):
        mock_proc = MagicMock()
        mock_proc.pid = 99
        # urlopen raises once, then succeeds; monotonic never exceeds deadline
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen", side_effect=[OSError("refused"), None]),
            patch("ai_cli.main.time.monotonic", side_effect=[0.0, 0.1, 0.2]),
            patch("ai_cli.main.time.sleep") as mock_sleep,
        ):
            _cmd_cdp_start(9222, True, {})

        mock_sleep.assert_called_once_with(0.25)
        assert "CDP ready" in capsys.readouterr().out

    def test_when_already_running_then_prints_message_and_returns(self, tmp_path, capsys):
        pid_file = tmp_path / "cdp-9222.pid"
        pid_file.write_text("55555")
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._registered_process", return_value=(MagicMock(pid=55555), MagicMock())),
            patch("subprocess.Popen") as mock_popen,
        ):
            _cmd_cdp_start(9222, True, {})

        mock_popen.assert_not_called()
        assert "already running" in capsys.readouterr().out

    def test_when_stale_pid_file_then_cleans_up_and_starts(self, tmp_path):
        pid_file = tmp_path / "cdp-9222.pid"
        pid_file.write_text("55555")
        mock_proc = MagicMock()
        mock_proc.pid = 66666
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._pid_alive", return_value=False),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, True, {})

        identity = tunnel._read_process_identity(pid_file, 9222)
        assert identity is not None
        assert (identity.pid, identity.port) == (66666, 9222)

    def test_when_no_browser_found_then_exits_1_naming_all_three(self, tmp_path, capsys):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value=None),
        ):
            with pytest.raises(SystemExit) as exc:
                _cmd_cdp_start(9222, True, {})

        assert exc.value.code == 1
        # Naming every binary it looked for is the difference between "install something"
        # and an actionable message on a machine that has Edge but no Chrome.
        err = capsys.readouterr().err
        assert "Chrome" in err
        assert "Chromium" in err
        assert "Microsoft Edge" in err

    def test_when_incognito_false_then_flag_not_passed(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, False, {})

        cmd = mock_popen.call_args[0][0]
        assert "--incognito" not in cmd

    def test_when_incognito_true_then_flag_passed(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, True, {})

        cmd = mock_popen.call_args[0][0]
        assert "--incognito" in cmd

    def test_when_custom_port_then_pid_file_uses_that_port(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9333, True, {})

        assert (tmp_path / "cdp-9333.pid").exists()

    def test_when_tunnel_true_then_calls_tunnel_start_with_reverse(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._cmd_tunnel_start") as mock_tunnel,
        ):
            _cmd_cdp_start(9222, True, {}, tunnel=True, forward=False)

        mock_tunnel.assert_called_once_with(9222, 9222, forward=False, config={})

    def test_when_tunnel_true_and_forward_then_calls_tunnel_start_with_forward(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._cmd_tunnel_start") as mock_tunnel,
        ):
            _cmd_cdp_start(9222, True, {}, tunnel=True, forward=True)

        mock_tunnel.assert_called_once_with(9222, 9222, forward=True, config={})

    def test_when_tunnel_false_then_does_not_call_tunnel_start(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._cmd_tunnel_start") as mock_tunnel,
        ):
            _cmd_cdp_start(9222, True, {})

        mock_tunnel.assert_not_called()


# ---------------------------------------------------------------------------
# _cmd_cdp_start — macOS path
# ---------------------------------------------------------------------------


@patch.object(sys, "platform", "darwin")
class TestCmdCdpStartMacOS:
    @pytest.fixture(autouse=True)
    def _requested_port_free(self):
        # Keep these tests deterministic: the requested port is free, so the
        # auto-increment path is not taken (that path has its own test class).
        with patch("ai_cli.tunnel._port_in_use", return_value=False):
            yield

    @pytest.mark.parametrize("config", [{}, {"cdp": {"wm_class": "myapp"}}], ids=["default", "configured"])
    def test_when_on_macos_then_uses_open_na_not_popen(self, tmp_path, config):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch(
                "ai_cli.tunnel._find_chrome_binary",
                return_value="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ),
            patch("subprocess.run") as mock_run,
            patch("subprocess.Popen") as mock_popen,
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._find_chrome_pid_by_port", return_value=12345),
        ):
            _cmd_cdp_start(9222, True, config)

        mock_popen.assert_not_called()
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[:3] == ["open", "-na", "Google Chrome"]
        assert "--remote-debugging-port=9222" in cmd
        assert "--args" in cmd
        assert not any(arg.startswith("--class=") for arg in cmd)

    def test_launch_args_carry_remote_allow_origins_exactly_once(self, tmp_path):
        # The macOS launch goes through `open -na`, a different code path from Popen, so the
        # Linux case for this flag does not cover it.
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch(
                "ai_cli.tunnel._find_chrome_binary",
                return_value="/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ),
            patch("subprocess.run") as mock_run,
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._find_chrome_pid_by_port", return_value=12345),
        ):
            _cmd_cdp_start(9222, True, {})

        cmd = mock_run.call_args[0][0]
        assert cmd[:3] == ["open", "-na", "Microsoft Edge"]
        assert cmd.count("--remote-allow-origins=*") == 1

    def test_when_on_macos_with_chromium_then_derives_app_name_from_path(self, tmp_path):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch(
                "ai_cli.tunnel._find_chrome_binary", return_value="/Applications/Chromium.app/Contents/MacOS/Chromium"
            ),
            patch("subprocess.run") as mock_run,
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._find_chrome_pid_by_port", return_value=99),
        ):
            _cmd_cdp_start(9222, True, {})

        cmd = mock_run.call_args[0][0]
        assert cmd[2] == "Chromium"

    def test_when_on_macos_and_ready_then_finds_pid_and_writes_pid_file(self, tmp_path):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch(
                "ai_cli.tunnel._find_chrome_binary",
                return_value="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ),
            patch("subprocess.run"),
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._find_chrome_pid_by_port", return_value=55555),
        ):
            _cmd_cdp_start(9222, True, {})

        pid_file = tmp_path / "cdp-9222.pid"
        assert pid_file.exists()
        identity = tunnel._read_process_identity(pid_file, 9222)
        assert identity is not None
        assert (identity.pid, identity.port) == (55555, 9222)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="spawns and reaps a real process under the class's darwin patch; reap needs a real POSIX host",
    )
    def test_given_other_processes_argv_raising_system_error_when_started_then_the_browser_pid_is_still_found(
        self, tmp_path, monkeypatch
    ):
        """psutil on macOS can raise SystemError, not AccessDenied, reading another process's argv
        (``sysctl(KERN_PROCARGS2)``); one such process must not end the scan for the browser."""
        browser = spawn_owned_sleeper(60, "--remote-debugging-port=9222")
        try:
            real_cmdline = psutil.Process.cmdline

            def cmdline(self):
                if self.pid != browser.pid:
                    raise SystemError("<built-in function proc_cmdline> returned a result with an exception set")
                return real_cmdline(self)

            monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
            with (
                patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
                patch(
                    "ai_cli.tunnel._find_chrome_binary",
                    return_value="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                ),
                patch("subprocess.run"),
                patch("urllib.request.urlopen"),
            ):
                _cmd_cdp_start(9222, True, {})
        finally:
            reap(browser)

        identity = tunnel._read_process_identity(tmp_path / "cdp-9222.pid", 9222)
        assert identity is not None
        assert (identity.pid, identity.port) == (browser.pid, 9222)

    def test_when_on_macos_and_no_pid_found_then_no_pid_file(self, tmp_path, capsys):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch(
                "ai_cli.tunnel._find_chrome_binary",
                return_value="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ),
            patch("subprocess.run"),
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._find_chrome_pid_by_port", return_value=None),
        ):
            _cmd_cdp_start(9222, True, {})

        assert not (tmp_path / "cdp-9222.pid").exists()

    def test_when_on_macos_passes_extra_first_run_flags(self, tmp_path):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch(
                "ai_cli.tunnel._find_chrome_binary",
                return_value="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ),
            patch("subprocess.run") as mock_run,
            patch("urllib.request.urlopen"),
            patch("ai_cli.tunnel._find_chrome_pid_by_port", return_value=1),
        ):
            _cmd_cdp_start(9222, True, {})

        cmd = mock_run.call_args[0][0]
        assert "--no-first-run" in cmd
        assert "--no-default-browser-check" in cmd
        assert "--disable-default-apps" in cmd


# ---------------------------------------------------------------------------
# _linux_display_env / Linux Popen env threading (KC-qx6)
# ---------------------------------------------------------------------------


# These assert Linux display composition, so they must declare the platform they are
# about rather than inheriting the host's. Without it the whole class
# asserts against whatever the runner happens to be.
@_simulate_linux
class TestLinuxDisplayEnv:
    @pytest.fixture(autouse=True)
    def _isolated_x11_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tunnel, "_X11_SOCKET_DIR", tmp_path / "no-x11-unix")

    def test_when_runtime_dir_has_wayland_socket_and_xauth_then_all_resolved(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        (tmp_path / "wayland-0").touch()
        (tmp_path / ".mutter-Xwaylandauth.ABC123").touch()

        env = tunnel._linux_display_env()

        assert env["XDG_RUNTIME_DIR"] == str(tmp_path)
        assert env["WAYLAND_DISPLAY"] == "wayland-0"
        assert env["DISPLAY"] == ":0"
        assert env["XAUTHORITY"] == str(tmp_path / ".mutter-Xwaylandauth.ABC123")

    def test_when_no_wayland_socket_then_wayland_display_not_set(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

        env = tunnel._linux_display_env()

        assert "WAYLAND_DISPLAY" not in env

    def test_when_caller_already_set_a_value_then_it_is_not_overridden(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-caller-supplied")
        monkeypatch.setenv("DISPLAY", ":7")
        monkeypatch.setenv("XAUTHORITY", "/caller/supplied/xauth")
        (tmp_path / "wayland-0").touch()
        (tmp_path / ".mutter-Xwaylandauth.ABC123").touch()

        env = tunnel._linux_display_env()

        assert "WAYLAND_DISPLAY" not in env
        assert "DISPLAY" not in env
        assert "XAUTHORITY" not in env

    def test_given_non_zero_wayland_and_kde_xauth_when_resolved_then_discovers_active_session_vars(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        (runtime_dir / "wayland-1").touch()
        (runtime_dir / "wayland-1.lock").touch()
        (runtime_dir / "xauth_KDE123").touch()
        (runtime_dir / "bus").touch()
        x11_dir = tmp_path / "x11"
        x11_dir.mkdir()
        (x11_dir / "X1").touch()
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

        env = tunnel._linux_display_env(x11_socket_dir=x11_dir)

        assert env["WAYLAND_DISPLAY"] == "wayland-1"
        assert env["DISPLAY"] == ":1"
        assert env["XAUTHORITY"] == str(runtime_dir / "xauth_KDE123")
        assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={runtime_dir / 'bus'}"

    def test_given_home_xauthority_only_when_resolved_then_falls_back_to_home_xauthority(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        xauth = home_dir / ".Xauthority"
        xauth.write_text("cookie", encoding="utf-8")
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_dir))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

        env = tunnel._linux_display_env(x11_socket_dir=tmp_path / "empty-x11")

        assert env["XAUTHORITY"] == str(xauth)
        assert env["DISPLAY"] == ":0"


@_simulate_linux
class TestCmdCdpStartLinuxDisplayEnv:
    @pytest.fixture(autouse=True)
    def _requested_port_free(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tunnel, "_X11_SOCKET_DIR", tmp_path / "no-x11-unix")
        with patch("ai_cli.tunnel._port_in_use", return_value=False):
            yield

    def test_given_no_display_env_when_cdp_start_on_linux_then_popen_receives_resolved_display_vars(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        (tmp_path / "wayland-0").touch()
        (tmp_path / ".mutter-Xwaylandauth.ABC123").touch()

        mock_proc = MagicMock()
        mock_proc.pid = 12345
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, True, {})

        _, kwargs = mock_popen.call_args
        assert kwargs["env"]["WAYLAND_DISPLAY"] == "wayland-0"
        assert kwargs["env"]["DISPLAY"] == ":0"
        assert kwargs["env"]["XAUTHORITY"] == str(tmp_path / ".mutter-Xwaylandauth.ABC123")

    def test_given_browser_exits_before_identity_capture_when_cdp_start_fails_then_error_includes_exit_and_display_env(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        (tmp_path / "wayland-0").touch()

        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("ai_cli.tunnel._write_process_identity", return_value=False),
            pytest.raises(SystemExit) as exc_info,
        ):
            _cmd_cdp_start(9222, True, {})

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "could not capture CDP process identity; browser was stopped" in err
        assert "browser exited with status 1" in err
        assert "WAYLAND_DISPLAY=wayland-0" in err
        assert "DISPLAY=:0" in err


@pytest.mark.skipif(sys.platform != "linux", reason="Linux display-env resolution only applies on Linux")
class TestCdpStartRealChromeBoundary:
    """Real-boundary regression for KC-qx6: a mocked Popen cannot prove the CDP
    port actually opens -- the original bug shipped with a green mocked test
    suite. This launches the real Chrome binary with the ambient display
    environment stripped, exactly as an agent-tool subprocess sees it."""

    @pytest.mark.unconstrained_memory
    def test_given_stripped_display_env_when_real_chrome_launched_then_cdp_port_opens(self, monkeypatch, tmp_path):
        chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
        for candidate in (
            "/root/.local/share/chrome-for-testing",
            str(Path.home() / ".local/share/chrome-for-testing"),
        ):
            if chrome:
                break
            found = list(Path(candidate).glob("chrome/*/chrome-linux64/chrome")) if Path(candidate).exists() else []
            if found:
                chrome = str(found[0])
        if not chrome:
            pytest.skip("no real Chrome/Chromium binary available on this machine")
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        if not (Path(runtime_dir) / "wayland-0").exists():
            pytest.skip("no live Wayland session on this machine to prove the real fix against")

        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("XAUTHORITY", raising=False)

        port = 19412
        user_data_dir = tmp_path / "chrome-profile"
        user_data_dir.mkdir()
        stdout_log = tmp_path / "chrome-stdout.log"
        stderr_log = tmp_path / "chrome-stderr.log"
        popen_env = {**os.environ, **tunnel._linux_display_env()}
        # Owned, because Chrome is a process TREE: it forks a zygote, a GPU
        # process and a renderer per tab, and `proc.terminate()` on the launcher
        # alone leaves every one of them running and reparented. Only a group
        # reap ends the whole browser.
        with stdout_log.open("wb") as out_fh, stderr_log.open("wb") as err_fh:
            proc = spawn_owned(
                [
                    chrome,
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={user_data_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-default-apps",
                ],
                stdout=out_fh,
                stderr=err_fh,
                env=popen_env,
            )
        try:
            deadline = time.monotonic() + 10.0
            opened = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=0.5)
                    opened = True
                    break
                except OSError:
                    time.sleep(0.25)
            if not opened:
                pytest.fail(
                    f"real Chrome never opened the CDP port; chrome={chrome!r} "
                    f"returncode={proc.poll()!r} stderr={stderr_log.read_text(errors='replace')!r} "
                    f"stdout={stdout_log.read_text(errors='replace')!r}"
                )
        finally:
            reap(proc)


_EDGE_BINARIES = {
    "darwin": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
    "win32": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
}


def _real_edge() -> str | None:
    for candidate in _EDGE_BINARIES.get(sys.platform, []):
        if Path(candidate).exists():
            return candidate
    return shutil.which("microsoft-edge") or shutil.which("microsoft-edge-stable")


def _read_edge_install(edge: str) -> None:
    """Read every file of the Edge install once, so a cold disk is paid before any deadline.

    On a fresh hosted Linux runner the install is not in the page cache: reading its
    711 MB took 40-48 s, the first launch took 34-40 s to open its DevTools port, and a
    launch after the read took 4.5 s and later ones under 0.5 s (measured, Ubuntu runner,
    2026-11). Under the suite's own disk load the cold launch overran the 60 s port
    deadline while Edge was still alive and starting. The read itself needs no deadline:
    it either progresses or the job's timeout ends it.
    """
    binary = Path(edge).resolve()
    # A macOS app keeps its frameworks beside Contents/MacOS, so read the whole bundle.
    root = next((parent for parent in binary.parents if parent.suffix == ".app"), binary.parent)
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            try:
                with path.open("rb") as handle:
                    while handle.read(1 << 20):
                        pass
            except OSError:
                # An unreadable file (a lock, a permission) is not on the startup path
                # this warms; Edge itself reports anything it cannot load.
                continue


def _security_agent_windows() -> set[int]:
    """Window numbers of on-screen windows owned by SecurityAgent, which draws keychain dialogs.

    Empty off macOS. Read in-process through CoreGraphics, a read-only query that needs no
    helper process. Owner names are readable without Screen Recording permission and window
    titles are not, so this matches the owner and the caller compares against a baseline.
    """
    if sys.platform != "darwin":
        return set()
    import ctypes

    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    vp = ctypes.c_void_p
    cg.CGWindowListCopyWindowInfo.restype = vp
    cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetCount.argtypes = [vp]
    cf.CFArrayGetValueAtIndex.restype = vp
    cf.CFArrayGetValueAtIndex.argtypes = [vp, ctypes.c_long]
    cf.CFDictionaryGetValue.restype = vp
    cf.CFDictionaryGetValue.argtypes = [vp, vp]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFStringGetCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFNumberGetValue.restype = ctypes.c_bool
    cf.CFNumberGetValue.argtypes = [vp, ctypes.c_int, vp]
    cf.CFRelease.argtypes = [vp]
    owner_key = vp.in_dll(cg, "kCGWindowOwnerName")
    number_key = vp.in_dll(cg, "kCGWindowNumber")
    on_screen_only, utf8, sint64 = 1, 0x08000100, 4

    windows = cg.CGWindowListCopyWindowInfo(on_screen_only, 0)
    found: set[int] = set()
    try:
        for i in range(cf.CFArrayGetCount(windows)):
            info = cf.CFArrayGetValueAtIndex(windows, i)
            owner = cf.CFDictionaryGetValue(info, owner_key)
            name = ctypes.create_string_buffer(256)
            if not owner or not cf.CFStringGetCString(owner, name, len(name), utf8):
                continue
            if name.value == b"SecurityAgent":
                number = ctypes.c_int64()
                cf.CFNumberGetValue(cf.CFDictionaryGetValue(info, number_key), sint64, ctypes.byref(number))
                found.add(number.value)
    finally:
        cf.CFRelease(windows)
    return found


# On macOS every launch of the installed Edge, headless or not, leaves a phantom Edge tile in
# the Dock's recent applications when it quits (measured on macOS on 2026-10-24).
# An explicit opt-in permits this installed-application integration test.
_INSTALLED_APP_OPT_IN = "FLEET_TESTKIT_ALLOW_INSTALLED_APP_LAUNCH"


@pytest.mark.skipif(
    sys.platform == "darwin" and os.environ.get(_INSTALLED_APP_OPT_IN) != "1",
    reason=f"each launch of the installed Edge leaves a Dock tile; set {_INSTALLED_APP_OPT_IN}=1 to run",
)
class TestCdpEdgeRealBoundary:
    """Real-boundary check for Edge and ``--remote-allow-origins=*``.

    Edge rejects a DevTools WebSocket upgrade whose Origin it does not allow, and a client
    that does not surface the HTTP status just waits, so a mocked suite cannot tell whether
    the flag does anything. This launches the real Edge headless (no window, so no focus
    change) and round-trips one command over the WebSocket from a client that SENDS an
    Origin. ``/json/version`` alone would not do: it answers even when the upgrade is refused.
    Both arms run, so the test also proves the flag is still load-bearing on this build.
    """

    @pytest.mark.unconstrained_memory
    @pytest.mark.parametrize("allow_origins", [True, False], ids=["with-flag", "without-flag"])
    def test_given_real_edge_when_a_client_with_an_origin_attaches_then_only_the_flag_lets_it_in(
        self, tmp_path, allow_origins
    ):
        import asyncio

        websockets = pytest.importorskip("websockets")
        refused = pytest.importorskip("websockets.exceptions").InvalidStatus
        edge = _real_edge()
        if not edge:
            pytest.skip("no real Microsoft Edge binary on this machine")

        profile = tmp_path / "edge-profile"
        args = [
            edge,
            # Port 0: Edge picks a free port and writes it to DevToolsActivePort in the
            # profile, so there is no race for a port chosen here and nothing to guess.
            "--remote-debugging-port=0",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--disable-gpu",
            "--headless=new",
        ]
        if sys.platform == "linux":
            # Linux CI runners restrict unprivileged user namespaces, so Edge's sandbox
            # aborts at startup (SIGABRT, measured on the hosted Ubuntu runner). The
            # sandbox is not what this test is about.
            args.append("--no-sandbox")
        if sys.platform == "darwin":
            # The suite points HOME at an empty temp dir, where macOS finds no default
            # keychain. Edge writes its "Safe Storage" key there at startup, so without this
            # flag every run raised SecurityAgent's "A keychain cannot be found to store
            # Microsoft Edge" dialog on the operator's screen.
            args.append("--use-mock-keychain")
        if allow_origins:
            args.append("--remote-allow-origins=*")
        env = None
        if sys.platform == "win32":
            # Platform-specific: the suite points USERPROFILE at an empty temp dir, and
            # Windows Edge with no USERPROFILE\AppData\Local runs its renderers but never
            # starts DevTools or writes DevToolsActivePort. Measured on the hosted runner:
            # an empty home and homes holding only AppData\Roaming, Desktop, Documents or
            # Downloads all failed; AppData\Local alone opened the port in 0.25s.
            edge_home = tmp_path / "edge-home"
            (edge_home / "AppData" / "Local").mkdir(parents=True)
            env = {**os.environ, "USERPROFILE": str(edge_home)}
        _read_edge_install(edge)
        dialogs_before = _security_agent_windows()
        proc = spawn_owned(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        try:
            ws_url = None
            active = profile / "DevToolsActivePort"
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    lines = active.read_text(encoding="utf-8").splitlines() if active.is_file() else []
                except OSError:
                    # Windows Edge holds the file open without read-sharing while it
                    # writes it, so a read in that window is refused: not written yet.
                    lines = []
                if len(lines) >= 2:
                    ws_url = f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}"
                    break
                time.sleep(0.25)
            assert ws_url, (
                f"real Edge never opened its CDP port; returncode={proc.poll()!r}, "
                f"DevToolsActivePort present={active.is_file()}, profile present={profile.is_dir()}"
            )
            # The keychain dialog was measured up 0.6 s after launch, before the CDP port.
            assert _security_agent_windows() <= dialogs_before, (
                "launching the real Edge raised a SecurityAgent (keychain) dialog"
            )

            async def attach() -> dict:
                # A generous handshake bound: on a loaded CI runner Edge has written its
                # port file well before its DevTools socket answers an upgrade.
                async with websockets.connect(ws_url, origin="http://example.com", open_timeout=20) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "Browser.getVersion"}))
                    return json.loads(await asyncio.wait_for(ws.recv(), 5))

            async def bounded() -> dict:
                # In-process bound: a refused upgrade may hang rather than error, and a hang
                # must fail this test instead of wedging the run.
                return await asyncio.wait_for(attach(), 30)

            if allow_origins:
                reply = asyncio.run(bounded())
                assert reply["id"] == 1
                assert "Edg/" in reply["result"]["product"]
            else:
                with pytest.raises((OSError, TimeoutError, refused)):
                    asyncio.run(bounded())
        finally:
            reap(proc)


# ---------------------------------------------------------------------------
# _cmd_cdp_stop
# ---------------------------------------------------------------------------


class TestCmdCdpStop:
    def test_when_running_then_terminates_and_removes_pid(self, tmp_path, capsys):
        pid_file = tmp_path / "cdp-9222.pid"
        pid_file.write_text("12345")
        mock_proc = MagicMock()
        identity = MagicMock(pid=12345)
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._read_process_identity", return_value=identity),
            patch("ai_cli.tunnel._matching_process", return_value=mock_proc),
        ):
            _cmd_cdp_stop(9222)

        mock_proc.terminate.assert_called_once()
        assert not pid_file.exists()
        assert "stopped" in capsys.readouterr().out

    def test_when_no_pid_file_then_prints_message_and_returns(self, tmp_path, capsys):
        mock_proc = MagicMock()
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._registered_process", return_value=(MagicMock(pid=77777), mock_proc)),
        ):
            _cmd_cdp_stop(9222)

        mock_proc.terminate.assert_not_called()
        assert "No CDP process registered" in capsys.readouterr().out

    def test_given_legacy_pid_reused_when_cdp_stop_runs_then_live_process_survives(self, tmp_path, capsys):
        with owned_sleeper() as sibling:
            pid_file = tmp_path / "cdp-9222.pid"
            pid_file.write_text(str(sibling.pid))
            with patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path):
                _cmd_cdp_stop(9222)

            assert sibling.poll() is None
            assert not pid_file.exists()
            assert "no process was stopped" in capsys.readouterr().out

    def test_given_full_process_identity_when_cdp_stop_runs_then_terminates_exact_process(self, tmp_path):
        # Owned so this sleeper is its own process group and can be reaped as one: a test owns every
        # process it starts, and the cleanup below must not depend on the assertions passing. Without
        # it a failure here left a 60-second sleeper running, which is precisely how this suite
        # accumulated orphans across runs.
        sibling = spawn_owned_sleeper(60)
        try:
            # Record the identity only once it has STOPPED CHANGING. On macOS psutil's `exe()` and
            # `cmdline()[0]` both change within a process's first moments -- from the venv symlink
            # that was exec'd to the resolved framework binary:
            #   at spawn    .../.venv/bin/python
            #   moments later .../Python.app/Contents/MacOS/Python
            # `tunnel._matching_process` compares both with EXACT equality, so a pid file recorded
            # inside that window can never match and `cdp stop` classifies its own record as stale
            # and kills nothing. That is the whole reason this looked like flakiness rather than a
            # bug: in isolation the test finished INSIDE the window, so the stale values matched each
            # other and it passed; under the parallel suite the stop landed after the flip and it
            # failed. The captured stdout said "Removed stale CDP record ... no process was stopped",
            # which is a mismatch, not a slow kill.
            #
            # A FRESH `psutil.Process` per poll is required: psutil memoises `exe()` and `cmdline()`
            # per instance, so polling one long-lived object compares a cached value with itself and
            # "stabilises" immediately on the pre-flip reading.
            def _identity_now() -> tuple[float, str, tuple[str, ...]]:
                probe = psutil.Process(sibling.pid)
                return probe.create_time(), probe.exe(), tuple(probe.cmdline())

            previous = None
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                current = _identity_now()
                if current == previous:
                    break
                previous = current
                time.sleep(0.05)
            else:
                pytest.fail("the sleeper's reported identity never stabilised, so no pid file could match it")

            assert previous is not None
            create_time, executable, command = previous
            pid_file = tmp_path / "cdp-9222.pid"
            # Hand-built on purpose, and NOT through `tunnel._write_process_identity`: this module's
            # autouse `_managed_process_state_writer` fixture replaces that writer with a stub that
            # records only `{"pid", "port"}`. Routing through it here writes a record
            # `_read_process_identity` rejects outright for its four missing fields, so the stop
            # cannot even read its own file. This test needs the real six-field shape.
            pid_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "pid": sibling.pid,
                        "create_time": create_time,
                        "executable": executable,
                        "command": list(command),
                        "port": 9222,
                    }
                )
            )

            with patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path):
                _cmd_cdp_stop(9222)

            # Generous only for load: with the identity race gone the kill is prompt, but a fully
            # parallel suite on a loaded machine still deserves more than the original 5s.
            returncode = sibling.wait(timeout=30)
            assert returncode is not None, "cdp stop did not terminate the process it was given"
            # The return code above is the proof the kill landed. This only rules out the pid still
            # running, and only off Windows. There the exited process lingers while a handle to it
            # is open, and `sibling` holds one, so pid_exists(), is_running() and even status() can
            # still answer "running" after wait() returned: status() reads the system process list,
            # where the process stays until the kernel finishes tearing it down. A loaded CI runner
            # widened that window enough to fail this assertion with the process already dead.
            # On Windows wait() returning is itself the kernel's exit signal for that handle.
            if sys.platform != "win32":
                try:
                    still_running = psutil.Process(sibling.pid).status() == psutil.STATUS_RUNNING
                except psutil.NoSuchProcess:
                    still_running = False
                assert not still_running, (
                    "the pid survived the stop, so the exact-process termination contract is broken"
                )
            assert not pid_file.exists()
        finally:
            # Reap the GROUP, through the shared helper rather than by hand here. The hand-rolled
            # version of this referenced `signal.SIGKILL` unconditionally and raised
            # `AttributeError: module 'signal' has no attribute 'SIGKILL'` on Windows, taking all
            # three Windows jobs red: `os.killpg`, `os.getpgid` and `signal.SIGKILL` are POSIX-only,
            # and `start_new_session` is ignored on Windows. One implementation of that platform
            # split, in `tests/process_ownership.py`, is the point.
            reap(sibling)

    def test_when_process_already_dead_then_still_removes_pid_file(self, tmp_path):
        import psutil as _psutil

        pid_file = tmp_path / "cdp-9222.pid"
        pid_file.write_text("12345")
        mock_proc = MagicMock()
        mock_proc.terminate.side_effect = _psutil.NoSuchProcess(12345)
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel.psutil.Process", return_value=mock_proc),
        ):
            _cmd_cdp_stop(9222)

        assert not pid_file.exists()

    def test_when_custom_port_then_reads_correct_pid_file(self, tmp_path):
        pid_file = tmp_path / "cdp-9333.pid"
        pid_file.write_text("77777")
        mock_proc = MagicMock()
        identity = MagicMock(pid=77777)
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._read_process_identity", return_value=identity),
            patch("ai_cli.tunnel._matching_process", return_value=mock_proc),
        ):
            _cmd_cdp_stop(9333)

        mock_proc.terminate.assert_called_once()

    def test_when_tunnel_true_then_calls_tunnel_stop(self, tmp_path):
        pid_file = tmp_path / "cdp-9222.pid"
        pid_file.write_text("12345")
        mock_proc = MagicMock()
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel.psutil.Process", return_value=mock_proc),
            patch("ai_cli.tunnel._cmd_tunnel_stop") as mock_tunnel_stop,
        ):
            _cmd_cdp_stop(9222, tunnel=True)

        mock_tunnel_stop.assert_called_once_with(9222)

    def test_when_tunnel_false_then_does_not_call_tunnel_stop(self, tmp_path):
        pid_file = tmp_path / "cdp-9222.pid"
        pid_file.write_text("12345")
        mock_proc = MagicMock()
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel.psutil.Process", return_value=mock_proc),
            patch("ai_cli.tunnel._cmd_tunnel_stop") as mock_tunnel_stop,
        ):
            _cmd_cdp_stop(9222)

        mock_tunnel_stop.assert_not_called()


# ---------------------------------------------------------------------------
# _cmd_cdp_status
# ---------------------------------------------------------------------------


class TestCmdCdpStatus:
    def test_when_no_pid_files_then_prints_none_registered(self, tmp_path, capsys):
        with patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path):
            _cmd_cdp_status()

        assert "No CDP processes registered" in capsys.readouterr().out

    def test_when_alive_process_then_reports_alive(self, tmp_path, capsys):
        (tmp_path / "cdp-9222.pid").write_text("12345")
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._registered_process", return_value=(MagicMock(pid=12345), MagicMock())),
        ):
            _cmd_cdp_status()

        assert "alive" in capsys.readouterr().out

    def test_when_dead_process_then_reports_dead_and_removes_pid(self, tmp_path, capsys):
        pid_file = tmp_path / "cdp-9222.pid"
        pid_file.write_text("12345")
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._pid_alive", return_value=False),
        ):
            _cmd_cdp_status()

        assert "stale record" in capsys.readouterr().out
        assert not pid_file.exists()

    def test_when_multiple_ports_then_reports_each(self, tmp_path, capsys):
        (tmp_path / "cdp-9222.pid").write_text("111")
        (tmp_path / "cdp-9333.pid").write_text("222")
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._pid_alive", return_value=True),
        ):
            _cmd_cdp_status()

        out = capsys.readouterr().out
        assert "9222" in out
        assert "9333" in out


# ---------------------------------------------------------------------------
# Dispatch via cli()
# ---------------------------------------------------------------------------


class TestCdpDispatch:
    def test_when_cdp_start_then_calls_cmd_cdp_start(self, tmp_path):
        with (
            patch("sys.argv", ["ai", "cdp", "start"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9222, True, {}, tunnel=False, forward=False)

    def test_when_cdp_start_with_port_flag_then_uses_custom_port(self, tmp_path):
        with (
            patch("sys.argv", ["ai", "cdp", "start", "--port", "9333"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9333, True, {}, tunnel=False, forward=False)

    def test_when_cdp_start_with_short_port_flag_then_uses_custom_port(self):
        with (
            patch("sys.argv", ["ai", "cdp", "start", "-p", "8888"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(8888, True, {}, tunnel=False, forward=False)

    def test_when_cdp_start_with_no_incognito_then_passes_false(self):
        with (
            patch("sys.argv", ["ai", "cdp", "start", "--no-incognito"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9222, False, {}, tunnel=False, forward=False)

    def test_when_cdp_start_with_short_no_incognito_flag_then_passes_false(self):
        with (
            patch("sys.argv", ["ai", "cdp", "start", "-I"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9222, False, {}, tunnel=False, forward=False)

    def test_when_cdp_start_and_config_has_port_then_uses_config_port(self):
        with (
            patch("sys.argv", ["ai", "cdp", "start"]),
            patch("ai_cli.config.load_config", return_value={"cdp": {"port": 9999}}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9999, True, {"cdp": {"port": 9999}}, tunnel=False, forward=False)

    def test_when_cdp_start_with_tunnel_flag_then_passes_tunnel_true(self):
        with (
            patch("sys.argv", ["ai", "cdp", "start", "--tunnel"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9222, True, {}, tunnel=True, forward=False)

    def test_when_cdp_start_with_short_t_tunnel_flag_then_passes_tunnel_true(self):
        with (
            patch("sys.argv", ["ai", "cdp", "start", "-t"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9222, True, {}, tunnel=True, forward=False)

    def test_when_cdp_start_with_tunnel_and_forward_flags_then_passes_both(self):
        with (
            patch("sys.argv", ["ai", "cdp", "start", "-t", "-L"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_start") as mock_start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_start.assert_called_once_with(9222, True, {}, tunnel=True, forward=True)

    def test_when_cdp_stop_then_calls_cmd_cdp_stop(self):
        with (
            patch("sys.argv", ["ai", "cdp", "stop"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_stop") as mock_stop,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_stop.assert_called_once_with(9222, tunnel=False)

    def test_when_cdp_stop_with_port_flag_then_uses_custom_port(self):
        with (
            patch("sys.argv", ["ai", "cdp", "stop", "--port", "9333"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_stop") as mock_stop,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_stop.assert_called_once_with(9333, tunnel=False)

    def test_when_cdp_stop_with_short_port_flag_then_uses_custom_port(self):
        with (
            patch("sys.argv", ["ai", "cdp", "stop", "-p", "7777"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_stop") as mock_stop,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_stop.assert_called_once_with(7777, tunnel=False)

    def test_when_cdp_stop_with_tunnel_flag_then_passes_tunnel_true(self):
        with (
            patch("sys.argv", ["ai", "cdp", "stop", "--tunnel"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_stop") as mock_stop,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_stop.assert_called_once_with(9222, tunnel=True)

    def test_when_cdp_stop_with_short_t_tunnel_flag_then_passes_tunnel_true(self):
        with (
            patch("sys.argv", ["ai", "cdp", "stop", "-t"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_stop") as mock_stop,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_stop.assert_called_once_with(9222, tunnel=True)

    def test_when_cdp_status_then_calls_cmd_cdp_status(self):
        with (
            patch("sys.argv", ["ai", "cdp", "status"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.tunnel._cmd_cdp_status") as mock_status,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        mock_status.assert_called_once()

    def test_when_cdp_unknown_action_then_exits_1(self, capsys):
        with (
            patch("sys.argv", ["ai", "cdp", "restart"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "No such command 'restart'" in err or "Unknown cdp action" in err

    def test_when_cdp_no_action_then_exits_1(self, capsys):
        with (
            patch("sys.argv", ["ai", "cdp"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 1
        assert "Usage" in capsys.readouterr().err


class TestClearStaleSingletonLock:
    """Self-heal: a stale SingletonLock from a dead PID blocks Chrome launch."""

    def _make_locks(self, d, pid):
        (d / "SingletonLock").symlink_to(f"myhost-{pid}")
        (d / "SingletonCookie").symlink_to("12345")
        (d / "SingletonSocket").symlink_to("/tmp/sock")

    def test_when_lock_pid_dead_then_removes_all_singleton_artifacts(self, tmp_path):
        self._make_locks(tmp_path, 999111)
        with patch("ai_cli.tunnel._pid_alive", return_value=False):
            cleared = tunnel._clear_stale_singleton_lock(tmp_path)
        assert cleared is True
        assert not (tmp_path / "SingletonLock").is_symlink()
        assert not (tmp_path / "SingletonCookie").is_symlink()
        assert not (tmp_path / "SingletonSocket").is_symlink()

    def test_when_lock_pid_alive_then_keeps_lock(self, tmp_path):
        self._make_locks(tmp_path, 4242)
        with patch("ai_cli.tunnel._pid_alive", return_value=True):
            cleared = tunnel._clear_stale_singleton_lock(tmp_path)
        assert cleared is False
        assert (tmp_path / "SingletonLock").is_symlink()

    def test_when_no_lock_then_noop_returns_false(self, tmp_path):
        assert tunnel._clear_stale_singleton_lock(tmp_path) is False

    def test_when_lock_target_unparseable_then_returns_false(self, tmp_path):
        (tmp_path / "SingletonLock").symlink_to("no-pid-here-xyz")
        with patch("ai_cli.tunnel._pid_alive", return_value=False) as mock_alive:
            cleared = tunnel._clear_stale_singleton_lock(tmp_path)
        assert cleared is False
        assert not mock_alive.called  # never reached the liveness check
        assert (tmp_path / "SingletonLock").is_symlink()

    @_simulate_linux
    def test_cmd_cdp_start_clears_stale_lock_before_launch(self, tmp_path):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel.get_xdg_data_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("ai_cli.tunnel._clear_stale_singleton_lock") as mock_clear,
            patch("subprocess.Popen", return_value=MagicMock(pid=1)),
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, False, {})
        mock_clear.assert_called_once()


# ---------------------------------------------------------------------------
# Occupied-port robustness (AI-CLI: detect foreign holder + auto-increment)
# ---------------------------------------------------------------------------


class TestPortInUse:
    def test_free_port_returns_false(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()  # nothing listening now
        assert tunnel._port_in_use(port) is False

    def test_listening_port_returns_true(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        try:
            assert tunnel._port_in_use(port) is True
        finally:
            s.close()


class TestNextFreePort:
    def test_returns_start_when_free(self):
        with patch("ai_cli.tunnel._port_in_use", return_value=False):
            assert tunnel._next_free_port(9222) == 9222

    def test_skips_occupied_ports(self):
        def occupied(p, host="127.0.0.1"):
            return p in (9222, 9223)

        with patch("ai_cli.tunnel._port_in_use", side_effect=occupied):
            assert tunnel._next_free_port(9222) == 9224

    def test_returns_none_when_all_taken(self):
        with patch("ai_cli.tunnel._port_in_use", return_value=True):
            assert tunnel._next_free_port(9222, limit=5) is None


@_simulate_linux
class TestCmdCdpStartPortConflict:
    def test_when_port_in_use_then_increments_and_launches_on_next_free(self, tmp_path, capsys):
        mock_proc = MagicMock()
        mock_proc.pid = 777

        def occupied(p, host="127.0.0.1"):
            return p == 9222  # requested port taken; 9223 free

        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("ai_cli.tunnel._port_in_use", side_effect=occupied),
            patch("subprocess.Popen", return_value=mock_proc),
            patch("urllib.request.urlopen"),
        ):
            _cmd_cdp_start(9222, True, {})

        out = capsys.readouterr().out
        assert "9222 is in use" in out
        assert "starting CDP on 9223" in out
        assert (tmp_path / "cdp-9223.pid").exists()
        identity = tunnel._read_process_identity(tmp_path / "cdp-9223.pid", 9223)
        assert identity is not None
        assert (identity.pid, identity.port) == (777, 9223)
        assert not (tmp_path / "cdp-9222.pid").exists()

    def test_when_no_free_port_then_exits_nonzero(self, tmp_path):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._port_in_use", return_value=True),
        ):
            with pytest.raises(SystemExit) as exc:
                _cmd_cdp_start(9222, True, {})
        assert exc.value.code == 1


@_simulate_linux
class TestCdpLaunchAttestation:
    def test_given_cdp_start_when_ready_then_writes_v1_attestation_and_profile_sentinel(self, tmp_path):
        state_dir = tmp_path / "state"
        user_data_dir = tmp_path / "chrome-data"
        mock_proc = MagicMock()
        mock_proc.pid = os.getpid()
        version_response = MagicMock()
        version_response.read.return_value = json.dumps({"Browser": "Chrome/135.0.0.0"}).encode("utf-8")

        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=state_dir),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("ai_cli.tunnel._port_in_use", return_value=False),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch("urllib.request.urlopen", return_value=version_response),
        ):
            _cmd_cdp_start(9222, False, {"cdp": {"profile_dir": str(user_data_dir), "profile_directory": "Work"}})

        launched_args = mock_popen.call_args.args[0]
        canonical_root = user_data_dir.resolve()
        assert f"--user-data-dir={canonical_root}" in launched_args
        assert "--profile-directory=Work" in launched_args

        attestation_path = tunnel.cdp_attestation_path(state_dir, 9222)
        assert attestation_path.is_file()
        record = json.loads(attestation_path.read_text(encoding="utf-8"))
        assert record["schema"] == "ai-cli-cdp-launch-v1"
        assert record["endpoint_host"] == "127.0.0.1"
        assert record["port"] == 9222
        assert record["pid"] == os.getpid()
        assert record["browser_product"] == "Chrome/135.0.0.0"
        assert record["user_data_dir"] == str(canonical_root)
        assert record["profile_directory"] == "Work"
        assert isinstance(record["process_started_at"], str) and record["process_started_at"]

        sentinel_path = Path(record["profile_sentinel_path"])
        assert sentinel_path.is_absolute()
        assert sentinel_path.parent == canonical_root / "Work"
        assert sentinel_path.is_file() and not sentinel_path.is_symlink()
        sentinel_payload = json.loads(sentinel_path.read_text(encoding="utf-8"))
        assert sentinel_payload["schema"] == "ai-cli-cdp-launch-v1"
        assert sentinel_payload["profile_directory"] == "Work"
        assert sentinel_payload["port"] == 9222

    @pytest.mark.parametrize("bad_profile", ["", ".", "..", "a/b", "a\\b"])
    def test_given_invalid_profile_directory_when_cdp_start_runs_then_refuses_with_error(
        self, tmp_path, capsys, bad_profile
    ):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("ai_cli.tunnel._port_in_use", return_value=False),
            patch("subprocess.Popen") as mock_popen,
        ):
            with pytest.raises(SystemExit) as exc:
                _cmd_cdp_start(
                    9222, True, {"cdp": {"profile_dir": str(tmp_path / "data")}}, profile_directory=bad_profile
                )

        assert exc.value.code == 1
        assert "invalid CDP profile directory" in capsys.readouterr().err
        mock_popen.assert_not_called()

    def test_given_symlink_profile_directory_when_cdp_start_runs_then_refuses_fail_closed(self, tmp_path, capsys):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        external = tmp_path / "outside"
        external.mkdir()
        (data_dir / "Default").symlink_to(external)

        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("ai_cli.tunnel._find_chrome_binary", return_value="/usr/bin/chromium"),
            patch("ai_cli.tunnel._port_in_use", return_value=False),
            patch("subprocess.Popen") as mock_popen,
        ):
            with pytest.raises(SystemExit) as exc:
                _cmd_cdp_start(9222, True, {"cdp": {"profile_dir": str(data_dir)}})

        assert exc.value.code == 1
        assert "must not be a symlink" in capsys.readouterr().err
        mock_popen.assert_not_called()

    def test_given_live_and_stale_cdp_records_when_status_json_runs_then_emits_only_live_attestations(
        self, tmp_path, capsys
    ):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "cdp-9222.pid").write_text("12345")
        (state_dir / "cdp-9333.pid").write_text("99999")
        live_record = {
            "browser_product": "Chrome/135.0.0.0",
            "endpoint_host": "127.0.0.1",
            "pid": 12345,
            "port": 9222,
            "process_started_at": "Wed Dec  9 10:00:00 2026",
            "profile_directory": "Default",
            "profile_sentinel_path": str(tmp_path / "Default" / tunnel.CDP_PROFILE_SENTINEL_NAME),
            "schema": "ai-cli-cdp-launch-v1",
            "user_data_dir": str(tmp_path),
        }
        tunnel.cdp_attestation_path(state_dir, 9222).write_text(json.dumps(live_record), encoding="utf-8")
        tunnel.cdp_attestation_path(state_dir, 9333).write_text(
            json.dumps({**live_record, "port": 9333, "pid": 99999}), encoding="utf-8"
        )

        def fake_registered(path: Path, port: int):
            if port == 9222:
                return (MagicMock(pid=12345), MagicMock())
            return None

        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=state_dir),
            patch("ai_cli.tunnel._registered_process", side_effect=fake_registered),
        ):
            _cmd_cdp_status(as_json=True)

        parsed = json.loads(capsys.readouterr().out)
        assert parsed == [live_record]
        assert not (state_dir / "cdp-9333.pid").exists()
        assert not tunnel.cdp_attestation_path(state_dir, 9333).exists()

    def test_given_cdp_stop_when_run_then_removes_attestation_file(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        pid_file = state_dir / "cdp-9222.pid"
        pid_file.write_text("12345")
        att_file = tunnel.cdp_attestation_path(state_dir, 9222)
        att_file.write_text(json.dumps({"schema": "ai-cli-cdp-launch-v1"}), encoding="utf-8")

        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=state_dir),
            patch("ai_cli.tunnel._read_process_identity", return_value=None),
        ):
            _cmd_cdp_stop(9222)

        assert not pid_file.exists()
        assert not att_file.exists()
