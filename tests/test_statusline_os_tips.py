"""The statusline's prompt-box shortcut tips follow the operating system, never the machine id.

Which word-navigation modifier the prompt box takes (Opt on macOS, Alt elsewhere, Alt
under Git Bash on Windows) is a fact about the OS the terminal runs on. ``AI_HOST`` names
a machine, and a machine name that happens to contain "windows" or read "mac" says
nothing about the shell rendering the statusline.

Each case pins the OS through a stubbed ``uname`` and the rotating tip through a stubbed
``date +%s``. The tip index is ``epoch / 45 % len(tips)``, and the word-navigation tip is
the second of the six OS tips appended after the 19 general ones, so index 20 shows it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import posix_shell
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "src" / "ai_cli" / "data" / "statusline-command.sh"

WORD_NAV_EPOCH = 20 * 45

MAC_TIP = "Opt+←/→: word back/fwd"
GIT_BASH_TIP = "Alt+←/→: word back/fwd (Git Bash)"
LINUX_TIP = "Alt+←/→: word back/fwd"

pytestmark = [
    pytest.mark.skipif(shutil.which("jq") is None, reason="jq not available"),
    pytest.mark.skipif(sys.platform == "win32", reason="statusline-command.sh requires POSIX bash"),
]


def _render(tmp_path: Path, uname_s: str, ai_host: str | None) -> str:
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    bin_dir = tmp_path / "bin"
    for directory in (home, tmpdir, bin_dir):
        directory.mkdir()
    real_date = shutil.which("date")
    real_uname = shutil.which("uname")
    (bin_dir / "date").write_text(
        f'#!/bin/sh\nif [ "$*" = "+%s" ]; then echo {WORD_NAV_EPOCH}; else exec {real_date} "$@"; fi\n',
        encoding="utf-8",
    )
    (bin_dir / "uname").write_text(
        f'#!/bin/sh\nif [ "$*" = "-s" ]; then echo {uname_s}; else exec {real_uname} "$@"; fi\n',
        encoding="utf-8",
    )
    (bin_dir / "ai").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    payload = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "session_id": "OSTIPS",
            "context_window": {"used_percentage": 22, "total_input_tokens": 1000, "total_output_tokens": 200},
            "workspace": {"project_dir": "/tmp"},
        }
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "TMPDIR": str(tmpdir),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TMUX": "",
        "COLUMNS": "400",
        "GIT_BRANCH_CACHE": "main",
        "CC_BILLING_MODE": "subscription",
    }
    env.pop("AI_HOST", None)
    if ai_host is not None:
        env["AI_HOST"] = ai_host
    result = subprocess.run(
        [posix_shell.require_bash(), str(SCRIPT)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("ai_host", ["example-windows", "mac"])
def test_given_linux_and_a_machine_id_naming_another_os_when_rendering_then_the_linux_tip_shows(
    tmp_path: Path, ai_host: str
) -> None:
    out = _render(tmp_path, "Linux", ai_host)

    assert LINUX_TIP in out
    assert GIT_BASH_TIP not in out
    assert MAC_TIP not in out


def test_given_darwin_and_a_machine_id_naming_windows_when_rendering_then_the_mac_tip_shows(tmp_path: Path) -> None:
    out = _render(tmp_path, "Darwin", "example-windows")

    assert MAC_TIP in out
    assert LINUX_TIP not in out


@pytest.mark.parametrize("uname_s", ["MINGW64_NT-10.0-19045", "MSYS_NT-10.0-19045", "CYGWIN_NT-10.0-19045"])
def test_given_git_bash_on_windows_and_no_machine_id_when_rendering_then_the_git_bash_tip_shows(
    tmp_path: Path, uname_s: str
) -> None:
    out = _render(tmp_path, uname_s, None)

    assert GIT_BASH_TIP in out
    assert MAC_TIP not in out
