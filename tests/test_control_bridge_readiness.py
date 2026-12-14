"""Tests for load-aware control-bridge readiness waits and failure diagnostics."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from process_ownership import spawn_owned

from ai_cli import agy_confined_bridge, agy_control, agy_session, codex_control, codex_session, control_bridge

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="Live control bridge requires POSIX pipes and Unix-domain sockets",
)


@pytest.fixture(autouse=True)
def _restore_process_environ():
    saved = dict(os.environ)
    try:
        yield
    finally:
        for key in list(os.environ):
            if key not in saved:
                os.environ.pop(key, None)
        for key, value in saved.items():
            if os.environ.get(key) != value:
                os.environ[key] = value


def test_given_low_host_load_when_computing_readiness_timeout_then_returns_base_floor(monkeypatch):
    monkeypatch.delenv(control_bridge.READY_TIMEOUT_ENV, raising=False)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.4, 0.3), raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    assert control_bridge.readiness_timeout_seconds() == control_bridge.BASE_READY_TIMEOUT_SECONDS


def test_given_high_host_load_when_computing_readiness_timeout_then_scales_up_to_cap(monkeypatch):
    monkeypatch.delenv(control_bridge.READY_TIMEOUT_ENV, raising=False)
    monkeypatch.setattr(os, "getloadavg", lambda: (12.0, 10.0, 8.0), raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    assert control_bridge.readiness_timeout_seconds() == pytest.approx(45.0)

    monkeypatch.setattr(os, "getloadavg", lambda: (40.0, 32.0, 24.0), raising=False)
    assert control_bridge.readiness_timeout_seconds() == control_bridge.MAX_READY_TIMEOUT_SECONDS


def test_given_env_override_when_computing_readiness_timeout_then_honors_positive_override(monkeypatch):
    monkeypatch.setenv(control_bridge.READY_TIMEOUT_ENV, "12.5")
    assert control_bridge.readiness_timeout_seconds() == pytest.approx(12.5)

    monkeypatch.setenv(control_bridge.READY_TIMEOUT_ENV, "invalid")
    monkeypatch.setattr(os, "getloadavg", lambda: (0.1, 0.1, 0.1), raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    assert control_bridge.readiness_timeout_seconds() == control_bridge.BASE_READY_TIMEOUT_SECONDS


def test_given_missing_getloadavg_when_computing_readiness_timeout_then_falls_back_to_base(monkeypatch):
    monkeypatch.delenv(control_bridge.READY_TIMEOUT_ENV, raising=False)

    def raise_oserror():
        raise OSError("loadavg unavailable")

    monkeypatch.setattr(os, "getloadavg", raise_oserror, raising=False)
    assert control_bridge.readiness_timeout_seconds() == control_bridge.BASE_READY_TIMEOUT_SECONDS


@_POSIX_ONLY
def test_given_slow_cold_start_bridge_when_within_readiness_bound_then_returns_ready():
    child = spawn_owned(
        [sys.executable, "-c", "import time; time.sleep(0.35); print('ready', flush=True); time.sleep(5)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        reply = control_bridge.await_bridge_ready(child, {b"ready\n"}, timeout=3.0)
        assert reply == b"ready\n"
        assert child.poll() is None
    finally:
        child.terminate()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()


@_POSIX_ONLY
def test_given_hung_bridge_when_readiness_timeout_elapses_then_terminates_and_reports_bound_and_pid():
    with tempfile.TemporaryFile(mode="w+b") as err_file:
        child = spawn_owned(
            [
                sys.executable,
                "-c",
                "import sys, time; print('importing modules', file=sys.stderr, flush=True); time.sleep(30)",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err_file,
        )
        try:
            with pytest.raises(control_bridge.ControlBridgeUnavailableError) as exc_info:
                control_bridge.await_bridge_ready(child, {b"ready\n"}, err_file=err_file, timeout=0.35)
        finally:
            if child.stdout is not None:
                child.stdout.close()
        message = str(exc_info.value)
        assert "0.3s" in message or "0.4s" in message
        assert f"bridge pid {child.pid}" in message
        assert "cold import or host load exceeded readiness bound" in message
        assert "importing modules" in message
        assert child.poll() is not None


@_POSIX_ONLY
def test_given_early_exiting_bridge_when_awaiting_ready_then_fails_fast_with_exit_code_and_redacted_hint():
    script = (
        "import sys; "
        'print(\'RuntimeError: bad token {"secret": "top-secret-value"}\', file=sys.stderr, flush=True); '
        "sys.exit(42)"
    )
    with tempfile.TemporaryFile(mode="w+b") as err_file:
        started = time.monotonic()
        child = spawn_owned(
            [sys.executable, "-c", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err_file,
        )
        try:
            with pytest.raises(control_bridge.ControlBridgeUnavailableError) as exc_info:
                control_bridge.await_bridge_ready(child, {b"ready\n"}, err_file=err_file, timeout=15.0)
        finally:
            if child.stdout is not None:
                child.stdout.close()
        elapsed = time.monotonic() - started
        assert elapsed < 5.0
        message = str(exc_info.value)
        assert "exit 42" in message
        assert "<redacted>" in message
        assert "top-secret-value" not in message


@_POSIX_ONLY
def test_given_codex_bridge_unavailable_when_launching_then_exits_76_with_specific_reason(
    tmp_path, monkeypatch, capsys
):
    record = tmp_path / "slot.codex.json"
    monkeypatch.setenv("TMUX_PANE", "%12")
    monkeypatch.setattr(
        codex_session.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["codex", "--version"], returncode=0, stdout="codex-cli 0.171.0\n", stderr=""
        ),
    )
    monkeypatch.setattr(
        codex_session,
        "prepare",
        lambda *_args, **_kwargs: ("new", "config=1", str(record), "tok-123"),
    )

    def fail_bridge(_path: Path) -> None:
        raise control_bridge.ControlBridgeUnavailableError(
            "live control bridge did not become ready within 30.0s (bridge pid 4321 still starting)"
        )

    monkeypatch.setattr(codex_control, "start", fail_bridge)
    rc = codex_session.main(["launch", str(record), str(tmp_path), "myproject-1", "true", "local-tmux"])
    assert rc == 76
    err = capsys.readouterr().err
    assert "did not become ready within 30.0s" in err
    assert "bridge pid 4321" in err
    assert "launch/resume refused" not in err


def test_given_agy_bridge_unavailable_when_launching_then_exits_76_with_specific_reason(tmp_path, monkeypatch, capsys):
    record = tmp_path / "slot.agy.json"
    monkeypatch.setenv("TMUX_PANE", "%12")
    monkeypatch.setattr(agy_session, "subscription_refusal", lambda **_kwargs: None)
    monkeypatch.setattr(agy_session, "_detect_version", lambda _cmd: "antigravity 1.5.14")
    monkeypatch.setattr(agy_session, "_confined_requested", lambda _v: False)
    monkeypatch.setattr(agy_session, "ensure_confirm_plugin", lambda: None)
    monkeypatch.setattr(
        agy_session,
        "prepare",
        lambda *_args, **_kwargs: ("new", str(record), "tok-456"),
    )

    def fail_bridge(_path: Path) -> bool:
        raise control_bridge.ControlBridgeUnavailableError(
            "live control bridge exited before ready (exit 1: ImportError: no module)"
        )

    monkeypatch.setattr(agy_control, "start", fail_bridge)
    from ai_cli import trust

    monkeypatch.setattr(trust, "ensure_agy_workspace_trusted", lambda _p: None)
    rc = agy_session.main(["launch", str(record), str(tmp_path), "myproject-1", "myproject-wt-1", "true", "local-tmux"])
    assert rc == 76
    err = capsys.readouterr().err
    assert "exited before ready (exit 1: ImportError: no module)" in err
    assert "launch/resume refused" not in err


def test_given_confined_bridge_unavailable_when_launching_agy_then_exits_76_with_specific_reason(
    tmp_path, monkeypatch, capsys
):
    workdir = tmp_path / "worktree"
    workdir.mkdir()
    state_dir = tmp_path / "state"
    record = state_dir / "sessions" / "slot.agy.json"
    monkeypatch.setenv("TMUX_PANE", "%12")
    monkeypatch.setattr(agy_session, "subscription_refusal", lambda **_kwargs: None)
    monkeypatch.setattr(agy_session, "_detect_version", lambda _cmd: "antigravity 1.5.14")
    monkeypatch.setattr(agy_session, "_confined_requested", lambda _v: True)
    monkeypatch.setattr(agy_session, "_interactive_launcher", lambda: "/usr/bin/agy-run")
    monkeypatch.setattr(agy_session.config, "get_xdg_state_home", lambda: state_dir)
    monkeypatch.setattr(agy_confined_bridge, "new_bridge", lambda _p: (tmp_path / "bridge", "slot-0123456789abcdef"))

    def fail_confined(_directory: Path, _ref: str):
        raise control_bridge.ControlBridgeUnavailableError(
            "confined confirmation bridge did not become ready within 30.0s (bridge pid 9876 still starting)"
        )

    monkeypatch.setattr(agy_confined_bridge, "start_confined", fail_confined)
    rc = agy_session.main(["launch", str(record), str(workdir), "myproject-1", "myproject-wt-1", "true", "local-tmux"])
    assert rc == 76
    err = capsys.readouterr().err
    assert "confined confirmation bridge did not become ready within 30.0s" in err
    assert "bridge pid 9876" in err
    assert "launch/resume refused" not in err
