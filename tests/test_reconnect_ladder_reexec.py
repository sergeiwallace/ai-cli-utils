"""Tests for re-execing stale remote reconnect ladders into newly installed code."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from conftest import remote_allocation_reply

from ai_cli import transport as _transport
from ai_cli.main import cli
from ai_cli.session_launch.remote import _REMOTE_SHELL_PROBE_CMD

LOADED = "1111111111111111111111111111111111111111"
INSTALLED = "2222222222222222222222222222222222222222"


class _HandoffTriggered(BaseException):
    def __init__(self, path: Path):
        self.path = path


def _stamp(commit: str) -> None:
    path = _transport.get_xdg_state_home() / "last_update_commit.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(commit + "\n", encoding="utf-8")


def _outcome_record() -> dict:
    outcomes = list((_transport.get_xdg_state_home() / "transport-outcomes").glob("*.json"))
    assert len(outcomes) == 1, f"expected one outcome record, found {outcomes}"
    return json.loads(outcomes[0].read_text(encoding="utf-8"))


def _fake_probe(command, **_kwargs):
    if command[-1] == _REMOTE_SHELL_PROBE_CMD:
        return MagicMock(returncode=0, stdout="/usr/bin/bash\n", stderr="")
    if (allocation := remote_allocation_reply(command)) is not None:
        return allocation
    return MagicMock(returncode=1, stdout="")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX exec handoff")
def test_given_update_installed_during_remote_ssh_when_link_drops_then_reexecs_into_new_code_and_marks_clean_exit(
    capsys,
):
    _stamp(LOADED)
    clock = {"now": 0.0}
    calls: list[list[str]] = []
    cleanup_calls: list[list[str]] = []
    ended_records: list[str] = []
    runs = [(255, 3600.0), (255, 3600.0), (0, 60.0)]

    def fake_ssh(argv, **_kwargs):
        calls.append(list(argv))
        if len(calls) == 2:
            _stamp(INSTALLED)
        exit_code, seconds = runs[min(len(calls), len(runs)) - 1]
        clock["now"] += seconds
        return exit_code

    def capture_exec(handoff_path: Path):
        raise _HandoffTriggered(handoff_path)

    def fake_run(command, **_kwargs):
        if isinstance(command, (list, tuple)) and command[-1] == _REMOTE_SHELL_PROBE_CMD:
            return MagicMock(returncode=0, stdout="/usr/bin/bash\n", stderr="")
        if isinstance(command, (list, tuple)) and (allocation := remote_allocation_reply(command)) is not None:
            return allocation
        if isinstance(command, (list, tuple)) and "ai-cli-remote-diag" in " ".join(str(x) for x in command):
            cleanup_calls.append(list(command))
            return MagicMock(returncode=0, stdout="", stderr="")
        return MagicMock(returncode=1, stdout="", stderr="")

    remote = {"host": "h.example.com", "user": "dev", "transport": "ssh"}
    with (
        patch("sys.argv", ["ai", "c", "1", "--remote"]),
        patch("ai_cli.config.load_config", return_value={"remote": remote}),
        patch("ai_cli.session.get_project_prefix", return_value="session"),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.session_launch.launch._track_launch", return_value="rec-42"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("subprocess.run", side_effect=fake_run),
        patch("ai_cli.transport.subprocess.call", side_effect=fake_ssh),
        patch("ai_cli.transport._monotonic", side_effect=lambda: clock["now"]),
        patch("ai_cli.transport.time.sleep"),
        patch("ai_cli.transport.restore_terminal"),
        patch("ai_cli.transport._exec_reconnect_handoff", side_effect=capture_exec),
    ):
        with pytest.raises(_HandoffTriggered) as handoff:
            cli()

    handoff_path = handoff.value.path
    assert handoff_path.is_file()
    argv = _transport._reconnect_reexec_argv(handoff_path)
    assert argv[-3:] == ["internal", "resume-reconnect", str(handoff_path)]
    assert len(calls) == 2
    assert cleanup_calls == []
    first_err = capsys.readouterr().err
    assert f"reloading ai-cli-utils {INSTALLED[:12]}" in first_err
    assert LOADED[:12] in first_err

    def capture_cleanup(cmd, **_kw):
        cleanup_calls.append(list(cmd))
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("sys.argv", ["ai", "internal", "resume-reconnect", str(handoff_path)]),
        patch(
            "ai_cli.session_launch.launch._mark_session_ended",
            side_effect=lambda _rep, rid, **_kw: ended_records.append(rid),
        ),
        patch("ai_cli.session_launch.remote._receive_remote_exit", return_value=False),
        patch("ai_cli.transport.subprocess.call", side_effect=fake_ssh),
        patch("subprocess.run", side_effect=capture_cleanup),
        patch("ai_cli.transport._monotonic", side_effect=lambda: clock["now"]),
        patch("ai_cli.transport.time.sleep"),
        patch("ai_cli.transport.restore_terminal"),
        patch("ai_cli.transport._exec_reconnect_handoff", side_effect=AssertionError("must not re-exec twice")),
    ):
        with pytest.raises(SystemExit) as exited:
            cli()

    assert exited.value.code == 0
    assert not handoff_path.exists()
    assert len(calls) == 3
    assert ended_records == ["rec-42"]
    assert len(cleanup_calls) >= 1
    record = _outcome_record()
    assert record["code_commit"] == INSTALLED
    assert record["verdict"] == "clean_exit"
    assert record["drops"] == 2
    assert record["failed_attempts"] == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX exec handoff")
def test_given_credential_outage_during_reexec_handoff_when_resumed_then_waits_without_burning_attempts():
    _stamp(LOADED)
    clock = {"now": 0.0}
    calls: list[int] = []
    auth_reason = "Error loading SSO Token: The SSO access token has expired.\n"

    def fake_ssh(_argv, stderr=None, **_kwargs):
        calls.append(1)
        idx = len(calls)
        if idx == 1:
            clock["now"] += 3600.0
            _stamp(INSTALLED)
            if stderr is not None:
                stderr.write(auth_reason.encode("utf-8"))
                stderr.flush()
            return 255
        if idx in (2, 3):
            clock["now"] += 2.0
            if stderr is not None:
                stderr.write(auth_reason.encode("utf-8"))
                stderr.flush()
            return 255
        clock["now"] += 60.0
        return 0

    def fake_sleep(seconds: float) -> None:
        clock["now"] += seconds

    remote = {
        "host": "h.example.com",
        "user": "dev",
        "transport": "ssh",
        "reconnect_attempts": 2,
        "reconnect_auth_wait_seconds": 3600,
    }
    with (
        patch("sys.argv", ["ai", "c", "1", "--remote"]),
        patch("ai_cli.config.load_config", return_value={"remote": remote}),
        patch("ai_cli.session.get_project_prefix", return_value="session"),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.session_launch.launch._track_launch", return_value=None),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("subprocess.run", side_effect=_fake_probe),
        patch("ai_cli.transport.subprocess.call", side_effect=fake_ssh),
        patch("ai_cli.transport._monotonic", side_effect=lambda: clock["now"]),
        patch("ai_cli.transport.time.sleep", side_effect=fake_sleep),
        patch("ai_cli.transport.restore_terminal"),
        patch(
            "ai_cli.transport._exec_reconnect_handoff",
            side_effect=lambda p: (_ for _ in ()).throw(_HandoffTriggered(p)),
        ),
    ):
        with pytest.raises(_HandoffTriggered) as handoff:
            cli()

    handoff_path = handoff.value.path
    with (
        patch("sys.argv", ["ai", "internal", "resume-reconnect", str(handoff_path)]),
        patch("ai_cli.transport.subprocess.call", side_effect=fake_ssh),
        patch("ai_cli.transport.subprocess.run"),
        patch("ai_cli.transport._monotonic", side_effect=lambda: clock["now"]),
        patch("ai_cli.transport.time.sleep", side_effect=fake_sleep),
        patch("ai_cli.transport.restore_terminal"),
        patch("ai_cli.transport._exec_reconnect_handoff", side_effect=AssertionError("must not re-exec twice")),
    ):
        with pytest.raises(SystemExit) as exited:
            cli()

    assert exited.value.code == 0
    assert len(calls) == 4
    record = _outcome_record()
    assert record["code_commit"] == INSTALLED
    assert record["verdict"] == "clean_exit"
    assert record["failed_attempts"] == 0
    assert record["auth_faults"] == 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX exec handoff")
def test_given_update_during_vpn_ssh_loop_when_link_drops_then_handoff_resumes_transport_loop():
    _stamp(LOADED)
    clock = {"now": 0.0}
    popen_calls: list[list[str]] = []

    def fake_popen(args, stderr=None, **_kwargs):
        popen_calls.append(list(args))
        idx = len(popen_calls)
        proc = MagicMock()
        proc.pid = 12340 + idx
        if idx == 1:
            proc.returncode = 255
            proc.poll.return_value = 255

            def finish_first():
                clock["now"] += 3600.0
                _stamp(INSTALLED)
                return 255

            proc.wait.side_effect = finish_first
        else:
            proc.returncode = 0
            proc.poll.return_value = 0

            def finish_next():
                clock["now"] += 60.0
                return 0

            proc.wait.side_effect = finish_next
        return proc

    cfg = {"remote": {"host": "h.example.com", "user": "dev", "transport": "mosh", "reconnect_attempts": 5}}
    with (
        patch("ai_cli.transport._is_vpn_active", return_value=True),
        patch("ai_cli.transport.subprocess.Popen", side_effect=fake_popen),
        patch("ai_cli.transport.subprocess.run"),
        patch("ai_cli.transport._monotonic", side_effect=lambda: clock["now"]),
        patch("ai_cli.transport.restore_terminal"),
        patch("ai_cli.event_bus.open_bus", side_effect=RuntimeError("no bus")),
        patch(
            "ai_cli.transport._exec_reconnect_handoff",
            side_effect=lambda p: (_ for _ in ()).throw(_HandoffTriggered(p)),
        ),
    ):
        with pytest.raises(_HandoffTriggered) as handoff:
            asyncio.run(
                _transport._run_transport_loop(
                    ["ssh", "-t", "h", "cmd"],
                    ["mosh", "h"],
                    ["true"],
                    "c-r-session-1",
                    cfg,
                )
            )

    async def _no_sleep(_seconds: float) -> None:
        return None

    handoff_path = handoff.value.path
    with (
        patch("sys.argv", ["ai", "internal", "resume-reconnect", str(handoff_path)]),
        patch("ai_cli.transport._is_vpn_active", return_value=True),
        patch("ai_cli.transport.subprocess.Popen", side_effect=fake_popen),
        patch("ai_cli.transport.subprocess.run"),
        patch("ai_cli.transport._monotonic", side_effect=lambda: clock["now"]),
        patch("ai_cli.transport.asyncio.sleep", new=_no_sleep),
        patch("ai_cli.transport.restore_terminal"),
        patch("ai_cli.event_bus.open_bus", side_effect=RuntimeError("no bus")),
        patch("ai_cli.transport._maybe_stop_vpn_watcher"),
        patch("ai_cli.transport._exec_reconnect_handoff", side_effect=AssertionError("must not re-exec twice")),
    ):
        with pytest.raises(SystemExit) as exited:
            cli()

    assert exited.value.code == 0
    assert len(popen_calls) == 2
    assert not handoff_path.exists()
    record = _outcome_record()
    assert record["code_commit"] == INSTALLED
    assert record["verdict"] == "clean_exit"
    assert record["drops"] == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess exec check")
def test_given_real_handoff_file_when_invoking_reexec_argv_in_subprocess_then_resumes_and_cleans_up(tmp_path):
    _stamp(INSTALLED)
    outcome = tmp_path / "outcome.json"
    handoff = _transport._write_reconnect_handoff(
        {
            "schema_version": _transport.RECONNECT_HANDOFF_SCHEMA_VERSION,
            "mode": "ssh",
            "from_commit": LOADED,
            "target_commit": INSTALLED,
            "launched_at": "2026-12-08T12:00:00+00:00",
            "ssh_args": [sys.executable, "-c", "import sys; sys.exit(0)"],
            "cleanup_cmd": [sys.executable, "-c", "import sys; sys.exit(0)"],
            "max_attempts": 3,
            "backoff_seconds": 0.0,
            "max_backoff_seconds": 0.0,
            "stable_seconds": 300.0,
            "outcome_path": str(outcome),
            "auth_wait_seconds": 60.0,
            "auth_backoff_seconds": 0.0,
            "max_auth_backoff_seconds": 0.0,
            "auth_fault_patterns": list(_transport.DEFAULT_AUTH_FAULT_PATTERNS),
            "diagnostic_ssh_args": None,
            "remote_diagnostic_file": "",
            "terminal_exit_codes": sorted(_transport.DEFAULT_REMOTE_TERMINAL_EXIT_CODES),
            "record_id": None,
            "launch_log_path": "",
            "attempt": 0,
            "drops": 1,
            "auth_faults": 0,
            "auth_elapsed": None,
            "delay": 0.0,
            "auth_delay": 0.0,
            "last_error": "",
            "last_exit_code": 255,
            "cause": "transport",
            "pending_drop": {"returncode": 255, "elapsed": 10.0, "stderr_tail": ""},
        }
    )

    result = subprocess.run(
        _transport._reconnect_reexec_argv(handoff),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not handoff.exists()
    data = json.loads(outcome.read_text(encoding="utf-8"))
    assert data["verdict"] == "clean_exit"
    assert data["code_commit"] == INSTALLED
    assert data["drops"] == 2


def test_given_corrupt_or_missing_handoff_when_resume_reconnect_invoked_then_exits_1_with_clear_error(tmp_path, capsys):
    missing = tmp_path / "missing.json"
    with patch("sys.argv", ["ai", "internal", "resume-reconnect", str(missing)]):
        with pytest.raises(SystemExit) as exited:
            cli()

    assert exited.value.code == 1
    assert "cannot load reconnect handoff" in capsys.readouterr().err

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": 999, "mode": "ssh"}), encoding="utf-8")
    with patch("sys.argv", ["ai", "internal", "resume-reconnect", str(bad)]):
        with pytest.raises(SystemExit) as exited2:
            cli()

    assert exited2.value.code == 1
    assert "unsupported reconnect handoff schema_version" in capsys.readouterr().err
