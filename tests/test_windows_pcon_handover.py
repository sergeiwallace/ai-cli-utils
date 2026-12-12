"""Windows session panes run with MSYS pseudo-console handover disabled.

Under Git Bash every MSYS child that exits while it owns the console's pseudo console
can print ``fhandler_console::pcon_hand_over_proc: Acquiring pcon_ho_mutex failed``
straight onto the shared console, over the agent's TUI. The MSYS runtime reads its
``MSYS`` options when a process starts, so the session pane's shell needs
``disable_pcon`` in the environment it is started with, and the session script exports
it again before it forks anything, so the heartbeat ticker and every re-run of the script
start with it too.
"""

from __future__ import annotations

import itertools
import shutil
import subprocess
import sys

import pytest

from ai_cli import session_restart, session_script
from ai_cli.session_launch import engine_command

PCON_BLOCK_START = "    # BEGIN MSYS OPTIONS\n"


def _script(monkeypatch, *, windows: bool) -> str:
    monkeypatch.setattr(session_script, "_native_windows_launcher", lambda: windows)
    return session_script.get_engine_script("c", "session-1", "c-session-1", "c-session-", "myproject")


def _msys_flags(flags: list[str]) -> list[str]:
    return [value for flag, value in itertools.pairwise(flags) if flag == "-e" and value.startswith("MSYS=")]


@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        (None, "MSYS=disable_pcon"),
        ("", "MSYS=disable_pcon"),
        ("winsymlinks:nativestrict", "MSYS=winsymlinks:nativestrict disable_pcon"),
        ("disable_pcon winsymlinks:nativestrict", "MSYS=disable_pcon winsymlinks:nativestrict"),
    ],
    ids=["unset", "empty", "other-option", "already-set"],
)
def test_given_windows_when_building_tmux_env_flags_then_msys_carries_disable_pcon_once(
    monkeypatch, inherited, expected
):
    monkeypatch.setattr(sys, "platform", "win32")
    env = {"PATH": "/usr/bin"} if inherited is None else {"PATH": "/usr/bin", "MSYS": inherited}

    assert _msys_flags(engine_command.build_tmux_env_flags(env)) == [expected]


def test_given_posix_when_building_tmux_env_flags_then_no_msys_flag_is_passed(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    assert _msys_flags(engine_command.build_tmux_env_flags({"PATH": "/usr/bin", "MSYS": "x"})) == []


def test_given_windows_script_when_rendered_then_msys_options_are_set_before_anything_runs(monkeypatch):
    script = _script(monkeypatch, windows=True)

    assert script.startswith(PCON_BLOCK_START), script[:200]
    assert script.index(PCON_BLOCK_START) < script.index("--ai-cli-heartbeat-ticker")


def test_given_posix_script_when_rendered_then_it_sets_no_msys_options(monkeypatch):
    script = _script(monkeypatch, windows=False)

    assert "MSYS" not in script.replace("MSYS2", "")


@pytest.mark.skipif(shutil.which("bash") is None, reason="runs the rendered block under bash")
@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        (None, "disable_pcon"),
        ("winsymlinks:nativestrict", "winsymlinks:nativestrict disable_pcon"),
        ("disable_pcon", "disable_pcon"),
        ("nodisable_pcon_x", "nodisable_pcon_x disable_pcon"),
    ],
    ids=["unset", "other-option", "already-set", "lookalike-option"],
)
def test_given_rendered_windows_block_when_bash_runs_it_then_a_child_sees_merged_msys(monkeypatch, inherited, expected):
    script = _script(monkeypatch, windows=True)
    block = script[: script.index("    # END MSYS OPTIONS\n")]
    env = {"PATH": "/usr/bin:/bin"} if inherited is None else {"PATH": "/usr/bin:/bin", "MSYS": inherited}

    child = subprocess.run(
        ["bash", "-c", block + '\nbash -c \'printf "%s" "$MSYS"\''],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert child.stdout == expected


def test_given_windows_supervisor_started_before_msys_options_when_compared_then_it_is_compatible(monkeypatch):
    current = _script(monkeypatch, windows=True)
    previous = current[current.index("    # END MSYS OPTIONS\n") + len("    # END MSYS OPTIONS\n") :]

    assert session_restart._compatible(previous, current)
