"""A session's launch script is refreshed while that session's shell is running it.

Re-attaching to a running session (``ai c NAME`` while ``c-NAME`` runs) rewrites
``sessions/c-NAME.sh`` so the running wrapper sees a new mtime and hot-reloads. The
write is a rename over the old file, never an in-place rewrite. On Windows the
running bash holds the old file open, and a plain rename over it raised
``PermissionError: [WinError 5]``, which crashed the attach.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import posix_shell
import pytest
from process_ownership import owned_process

from ai_cli.session_launch import engine_command as launch_engine_command

_BASH = posix_shell.bash()


def _script(version: str, started: Path) -> str:
    marker = started.as_posix()
    return f'#!/bin/bash\n# {version}\n: > "{marker}"\nwhile :; do sleep 1; done\n'


@pytest.mark.skipif(sys.platform != "win32" or _BASH is None, reason="Windows file locking, needs bash")
def test_given_a_running_session_script_when_it_is_refreshed_then_the_new_script_replaces_it(tmp_path):
    script = tmp_path / "sessions" / "c-demo-box-1.sh"
    started = tmp_path / "started"
    assert launch_engine_command._write_launch_script_if_changed(script, _script("v1", started))

    with owned_process([_BASH, str(script)]) as shell:
        deadline = time.monotonic() + 30
        while not started.exists():
            assert shell.poll() is None, "the session script exited before it started"
            assert time.monotonic() < deadline, "the session script never started"
            time.sleep(0.05)

        changed = launch_engine_command._write_launch_script_if_changed(script, _script("v2", started))

        assert changed is True
        assert "# v2" in script.read_text(encoding="utf-8")
        assert shell.poll() is None, "refreshing the script stopped the running session"
    assert sorted(path.name for path in script.parent.iterdir()) == [script.name]


def test_given_the_running_script_cannot_be_replaced_when_refreshed_on_windows_then_it_is_moved_aside_first(
    tmp_path, monkeypatch
):
    script = tmp_path / "sessions" / "c-demo-box-1.sh"
    started = tmp_path / "started"
    launch_engine_command._write_launch_script_if_changed(script, _script("v1", started))
    real_replace = Path.replace

    def replace(self, target):
        if Path(target) == script and script.exists():
            raise PermissionError(13, "Access is denied", str(target), 5)
        return real_replace(self, target)

    monkeypatch.setattr(launch_engine_command, "_RUNNING_FILES_REFUSE_REPLACE", True)
    monkeypatch.setattr(Path, "replace", replace)

    assert launch_engine_command._write_launch_script_if_changed(script, _script("v2", started)) is True
    assert "# v2" in script.read_text(encoding="utf-8")
    assert sorted(path.name for path in script.parent.iterdir()) == [script.name]


def test_given_a_rename_refused_off_windows_when_refreshed_then_the_error_is_raised(tmp_path, monkeypatch):
    script = tmp_path / "sessions" / "c-demo-box-1.sh"
    started = tmp_path / "started"
    launch_engine_command._write_launch_script_if_changed(script, _script("v1", started))

    def replace(self, target):
        raise PermissionError(13, "Permission denied", str(target))

    monkeypatch.setattr(launch_engine_command, "_RUNNING_FILES_REFUSE_REPLACE", False)
    monkeypatch.setattr(Path, "replace", replace)

    with pytest.raises(PermissionError):
        launch_engine_command._write_launch_script_if_changed(script, _script("v2", started))
    assert "# v1" in script.read_text(encoding="utf-8")
