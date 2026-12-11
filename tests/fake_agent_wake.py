"""A fake ``agent-wake`` executable for launcher tests: a Python body behind a launcher found on PATH."""

import json
import os
import stat
import sys
from pathlib import Path

SHAPES = Path(__file__).parent / "fixtures" / "agent_wake_service"


def shape(name: str) -> dict:
    """One frozen service-port answer, by file stem (``ensure-unit-started``, ``show-session``)."""
    return json.loads((SHAPES / f"{name}.json").read_text(encoding="utf-8"))


def shape_text(name: str) -> str:
    """The same answer as the exact text the port prints."""
    return (SHAPES / f"{name}.json").read_text(encoding="utf-8")


def exit_code(name: str) -> int:
    """The exit code the port returns with that answer."""
    return int((SHAPES / f"{name}.exit").read_text(encoding="utf-8").strip())


def install(directory: Path, body: str) -> Path:
    """Write ``body`` as the fake's Python source and return the ``agent-wake`` launcher beside it.

    The body sits in ``agent_wake_fake.py``, so ``Path(__file__).parent`` in it is ``directory``.
    On POSIX the launcher is a shell script that execs Python, so a timeout's kill reaches the
    fake itself. Windows has no exec: there the launcher is a ``.cmd`` whose Python child outlives
    a kill of ``cmd.exe``.
    """
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / "agent_wake_fake.py"
    source.write_text(body, encoding="utf-8")
    if sys.platform == "win32":
        launcher = directory / "agent-wake.cmd"
        launcher.write_text(f'@"{sys.executable}" "{source}" %*\r\n', encoding="utf-8")
        return launcher
    launcher = directory / "agent-wake"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{source}" "$@"\n', encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


def prepend_to_path(monkeypatch, directory: Path) -> None:
    """Put ``directory`` first on PATH, so ``shutil.which("agent-wake")`` finds the fake."""
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ.get('PATH', '')}")
