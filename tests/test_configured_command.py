"""A configured command that is a ``#!`` script runs on Windows too.

Windows' CreateProcess cannot start a script, so a configured resolver, restore or register
command written as ``#!/usr/bin/env bash`` failed there with ``[WinError 193] %1 is not a valid
Win32 application`` and never ran. The launcher now reads the ``#!`` line itself on Windows.

Off Windows the same refusal is reproduced at the real process boundary with a script that
lacks its execute bit: the kernel refuses to start it, as CreateProcess refuses any script,
while ``bash <script>`` still runs it. ``NATIVE_WINDOWS`` is set so the Windows path is taken.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli import configured_command
from ai_cli.internal_dispatch import handle_internal

SESSION_ID = "11111111-1111-4111-8111-111111111111"
off_windows = pytest.mark.skipif(
    sys.platform == "win32", reason="the missing execute bit stands in for CreateProcess off Windows"
)


def _unstartable_script(path: Path, first_line: str, body: str) -> Path:
    """A script the OS will not start directly: no execute bit, and no .exe on Windows."""
    path.write_text(f"{first_line}\n{body}", encoding="utf-8", newline="\n")
    path.chmod(0o644)
    return path


def _restore(command: list[str], capsys) -> tuple[int, str]:
    config = {"resume_restore": {"command": command}}
    with patch("ai_cli.config.load_config", return_value=config), pytest.raises(SystemExit) as exc_info:
        handle_internal(["restore-transcript", SESSION_ID])
    return exc_info.value.code, capsys.readouterr().err


@pytest.fixture
def windows_start(monkeypatch):
    monkeypatch.setattr(configured_command, "NATIVE_WINDOWS", True)


@off_windows
def test_given_env_bash_restore_script_when_windows_runs_it_then_bash_runs_the_script(tmp_path, capsys, windows_start):
    done = tmp_path / "restored"
    script = _unstartable_script(
        tmp_path / "restore-transcript", "#!/usr/bin/env bash", f'printf "%s" "$2" > "{done.as_posix()}"\n'
    )

    status, err = _restore([str(script), "--session-id", "{session_id}"], capsys)

    assert status == 0, err
    assert done.read_text(encoding="utf-8") == SESSION_ID


@off_windows
def test_given_script_names_a_missing_interpreter_when_windows_runs_it_then_the_resume_stops_naming_it(
    tmp_path, capsys, windows_start
):
    script = _unstartable_script(tmp_path / "restore-transcript", "#!/usr/bin/env no-such-shell-xyz", "exit 0\n")

    status, err = _restore([str(script), "{session_id}"], capsys)

    assert status != 0
    assert "no-such-shell-xyz" in err
    assert "#! line" in err


@pytest.mark.skipif(sys.platform != "win32", reason="CreateProcess and WinError 193 are Windows-only")
def test_given_bash_shebang_restore_script_on_windows_when_resuming_then_it_runs(tmp_path, capsys):
    done = tmp_path / "restored"
    script = _unstartable_script(
        tmp_path / "restore-transcript", "#!/usr/bin/env bash", f'printf "%s" "$1" > "{done.as_posix()}"\n'
    )

    status, err = _restore([str(script), "{session_id}"], capsys)

    assert status == 0, err
    assert done.read_text(encoding="utf-8") == SESSION_ID
