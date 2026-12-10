"""Tests that verbose ``ai update`` streams tagged child output live before the child exits."""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai_cli.main import cli
from ai_cli.self_update import _do_update_or_deploy


class _SpyStdout(io.StringIO):
    def __init__(self, on_write):
        super().__init__()
        self._on_write = on_write

    def write(self, s: str) -> int:
        written = super().write(s)
        self._on_write(s)
        return written


def test_given_slow_update_child_when_verbose_ai_update_runs_then_tagged_lines_reach_stdout_before_child_exits(
    tmp_path,
):
    project = tmp_path / "checkout"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "myproject"\nversion = "0.1.0"\n', encoding="utf-8")

    gate = tmp_path / "release-child.flag"
    timed_out = tmp_path / "child-timed-out.flag"
    child_script = (
        "import pathlib, sys, time\n"
        "print('step-1 downloading', flush=True)\n"
        f"gate = pathlib.Path({str(gate)!r})\n"
        "deadline = time.monotonic() + 5.0\n"
        "while not gate.exists():\n"
        "    if time.monotonic() > deadline:\n"
        f"        pathlib.Path({str(timed_out)!r}).write_text('timeout')\n"
        "        sys.exit(9)\n"
        "    time.sleep(0.02)\n"
        "print('step-2 installed', flush=True)\n"
    )

    real_popen = subprocess.Popen
    active_uv_proc: list[subprocess.Popen[str]] = []
    streamed_before_exit = False

    def on_stdout_write(chunk: str) -> None:
        nonlocal streamed_before_exit
        if "step-1 downloading" in chunk and active_uv_proc:
            if active_uv_proc[0].poll() is None:
                streamed_before_exit = True
            gate.write_text("go", encoding="utf-8")

    def fake_run(cmd, **_kwargs):
        return MagicMock(returncode=0, stdout="", stderr="")

    def fake_popen(cmd, **kwargs):
        if cmd and Path(cmd[0]).stem == "uv":
            proc = real_popen(
                [sys.executable, "-u", "-c", child_script],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            active_uv_proc.append(proc)
            return proc
        proc = MagicMock()
        proc.stdout = io.StringIO("")
        proc.wait.return_value = 0
        proc.__enter__.return_value = proc
        proc.__exit__.return_value = False
        return proc

    spy = _SpyStdout(on_stdout_write)
    with (
        patch("sys.argv", ["ai", "update"]),
        patch("sys.stdout", spy),
        patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(project)}}),
        patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path / "state"),
        patch("ai_cli.self_update._running_uv_tool_venv", return_value=None),
        patch("ai_cli.self_update._should_use_uv_link_mode_copy", return_value=False),
        patch("subprocess.run", side_effect=fake_run),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        with pytest.raises(SystemExit) as exc:
            cli()

    assert exc.value.code == 0
    assert not timed_out.exists(), "child timed out waiting for step-1 line to be relayed before exit"
    assert streamed_before_exit, "step-1 line did not reach stdout while the child process was still running"
    out = spy.getvalue()
    assert "[update] update: step-1 downloading" in out
    assert "[update] update: step-2 installed" in out


def test_given_quiet_update_when_install_fails_then_diagnosis_still_relays_to_stderr(tmp_path, capsys):
    project = tmp_path / "checkout"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "myproject"\nversion = "0.1.0"\n', encoding="utf-8")

    def fake_run(cmd, **_kwargs):
        if cmd and Path(cmd[0]).stem == "uv" and "install" in cmd:
            return MagicMock(returncode=1, stdout="", stderr="uv error: build failed\n")
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path / "state"),
        patch("ai_cli.self_update._running_uv_tool_venv", return_value=None),
        patch("ai_cli.self_update._should_use_uv_link_mode_copy", return_value=False),
        patch("subprocess.run", side_effect=fake_run),
    ):
        with pytest.raises(SystemExit) as exc:
            _do_update_or_deploy(force_reinstall=False, config={"deploy": {"project_path": str(project)}}, quiet=True)

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "uv error: build failed" in captured.err
