"""A fake ``agent-wake`` executable for launcher tests: a Python body behind a launcher found on PATH."""

import json
import os
import stat
import sys
from pathlib import Path

SHAPES = Path(__file__).parent / "fixtures" / "agent_wake_service"


def cases() -> list[dict]:
    """Every case in the service-port manifest."""
    return json.loads((SHAPES / "manifest.json").read_text(encoding="utf-8"))["cases"]


def case(case_id: str) -> dict:
    """One manifest case by id (``ensure-unit-started``, ``show-session``)."""
    return next(entry for entry in cases() if entry["id"] == case_id)


def case_ids(command: str) -> list[str]:
    """The ids of every case for ``agent-wake service <command>``."""
    return [entry["id"] for entry in cases() if entry["argv"][:2] == ["service", command]]


def shape_text(case_id: str) -> str:
    """The exact stdout of a case."""
    return (SHAPES / case(case_id)["stdout"]).read_text(encoding="utf-8")


def shape(case_id: str) -> dict:
    """The stdout of a case, parsed."""
    return json.loads(shape_text(case_id))


def exit_code(case_id: str) -> int:
    """The exit code of a case."""
    return case(case_id)["exit"]


def answering(case_id: str, record: Path | None = None) -> str:
    """A fake body that answers ``case_id`` from the manifest, appending its argv to ``record`` when given."""
    log = "" if record is None else f"open({str(record)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
    return (
        "import json, pathlib, sys\n"
        f"shapes = pathlib.Path({str(SHAPES)!r})\n"
        f"case = next(c for c in json.loads((shapes / 'manifest.json').read_text())['cases'] if c['id'] == {case_id!r})\n"
        f"{log}"
        "sys.stdout.write((shapes / case['stdout']).read_text())\n"
        "sys.exit(case['exit'])\n"
    )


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
