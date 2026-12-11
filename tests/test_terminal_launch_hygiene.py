"""Tests for OS-agnostic terminal capability guards and launch input hygiene."""

from __future__ import annotations

import ctypes
import os
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import posix_shell
import pytest
from conftest import make_iterm2_config
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import iterm2, main, notifications, session_restart, session_script, transport
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import terminal as launch_terminal

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

_TERMINAL_QUERY_PATTERNS = (
    re.compile(r"\x1b\[[0-9;?]*n"),
    re.compile(r"\x1b\[[?>=]?[0-9;]*c"),
    re.compile(r"\x1b\[\?[0-9;]*u"),
    re.compile(r"\x1b\[\?[0-9;]*\$p"),
    re.compile(r"\x1b\][0-9]+;[^\x07\x1b]*\?(?:\x07|\x1b\\)"),
)


def _contains_terminal_query(payload: str) -> bool:
    return any(pattern.search(payload) for pattern in _TERMINAL_QUERY_PATTERNS)


@pytest.fixture(autouse=True)
def _clean_terminal_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("LC_TERMINAL", "TERM_PROGRAM", "WT_SESSION"):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"LC_TERMINAL": "", "TERM_PROGRAM": "", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "", "WT_SESSION": ""}, True),
        ({"LC_TERMINAL": "", "TERM_PROGRAM": "iTerm.app", "WT_SESSION": ""}, True),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "iTerm.app", "WT_SESSION": ""}, True),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "tmux", "WT_SESSION": ""}, True),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "screen", "WT_SESSION": ""}, True),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "", "WT_SESSION": "wt-guid-123"}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "mintty", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "vscode", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "Apple_Terminal", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "WezTerm", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "", "TERM_PROGRAM": "iTerm.app", "WT_SESSION": "wt-guid-123"}, False),
    ],
)
def test_given_terminal_environment_when_detecting_iterm2_then_rejects_non_iterm2_emulators(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    expected: bool,
) -> None:
    """iTerm2 detection must reject Windows Terminal and non-iTerm2 emulators even with leaked LC_TERMINAL."""
    for key, value in env.items():
        if value:
            monkeypatch.setenv(key, value)
        else:
            monkeypatch.delenv(key, raising=False)

    assert iterm2._is_iterm2() is expected


def test_given_leaked_lc_terminal_when_building_tmux_env_flags_then_overrides_it_empty_for_non_iterm2() -> None:
    """New tmux sessions override leaked LC_TERMINAL=iTerm2, keep non-iTerm2 values, and preserve nested clears."""
    vscode_flags = launch_engine_command.build_tmux_env_flags({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "vscode"})
    vscode_other_flags = launch_engine_command.build_tmux_env_flags(
        {"LC_TERMINAL": "WezTerm", "TERM_PROGRAM": "vscode"}
    )
    wt_leaked_flags = launch_engine_command.build_tmux_env_flags({"LC_TERMINAL": "iTerm2", "WT_SESSION": "wt-guid"})
    wt_clean_flags = launch_engine_command.build_tmux_env_flags({"WT_SESSION": "wt-guid"})
    nested_cleared_flags = launch_engine_command.build_tmux_env_flags({"TERM_PROGRAM": "tmux", "LC_TERMINAL": ""})
    iterm_flags = launch_engine_command.build_tmux_env_flags({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "iTerm.app"})

    assert "LC_TERMINAL=iTerm2" not in vscode_flags
    assert "LC_TERMINAL=" in vscode_flags
    assert "LC_TERMINAL=WezTerm" in vscode_other_flags
    assert "LC_TERMINAL=iTerm2" not in wt_leaked_flags
    assert "LC_TERMINAL=" in wt_leaked_flags
    assert "LC_TERMINAL=" in wt_clean_flags
    assert "LC_TERMINAL=" in nested_cleared_flags
    assert "LC_TERMINAL=iTerm2" in iterm_flags


def test_given_terminal_restore_sequence_when_inspected_then_contains_no_query_sequences() -> None:
    """Launch-time terminal restore emits only pure reset sequences and never terminal queries."""
    assert not _contains_terminal_query(transport._TERMINAL_RESTORE)


def test_given_non_iterm2_terminal_when_profile_color_and_badge_emitters_run_then_output_has_no_iterm2_escapes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path,
) -> None:
    """Non-iTerm2 terminals receive zero OSC 1337 or OSC 1 escape sequences from any launcher emitter."""
    monkeypatch.setenv("LC_TERMINAL", "iTerm2")
    monkeypatch.setenv("TERM_PROGRAM", "mintty")
    monkeypatch.setenv("AI_TMUX_SESSION", "c-myproject-1")
    monkeypatch.setenv("ITERM2_SESSION_NUM", "1")

    iterm2._emit_iterm2_profile_setup("myproject-1", "c", session="c-myproject-1")

    mgr = notifications.NotificationManager("c-myproject-1")
    mgr.lock_file = tmp_path / "nonexistent.lock"
    mgr.emit_badge("done")

    cfg = make_iterm2_config()
    with (
        patch("ai_cli.iterm2._load_iterm2_config", return_value=cfg),
        patch("ai_cli.icon_generator.cleanup_session_files"),
        patch("ai_cli.icon_generator.generate_session_icon", return_value=None),
        patch("ai_cli.icon_generator.generate_dynamic_profile"),
    ):
        with pytest.raises(SystemExit) as exc:
            main._do_color("#e74c3c")
        assert exc.value.code == 0

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "\033]1337;" not in combined
    assert "\033]1;" not in combined
    assert not _contains_terminal_query(combined)


def test_given_malformed_hex_color_when_do_color_runs_then_refuses_without_emitting_escape(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid #-prefixed arguments in `ai color` are rejected before any OSC emission."""
    monkeypatch.setenv("LC_TERMINAL", "iTerm2")
    monkeypatch.setenv("AI_TMUX_SESSION", "c-myproject-1")
    with patch("ai_cli.iterm2._load_iterm2_config", return_value=make_iterm2_config()):
        with pytest.raises(SystemExit) as exc:
            main._do_color("#e74c3c\x07injected")
        assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "\033]1337;" not in captured.out


def test_given_c0_and_c1_controls_in_session_env_when_do_color_runs_then_strips_controls_from_osc(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Both C0 and C1 control characters (including U+009C ST) are stripped from OSC 1337 SetProfile."""
    monkeypatch.setenv("LC_TERMINAL", "iTerm2")
    monkeypatch.setenv("AI_TMUX_SESSION", "c-my\x07\x1b\x9cproject-1")
    with (
        patch("ai_cli.iterm2._load_iterm2_config", return_value=make_iterm2_config()),
        patch("ai_cli.icon_generator.cleanup_session_files"),
        patch("ai_cli.icon_generator.generate_session_icon", return_value=None),
        patch("ai_cli.icon_generator.generate_dynamic_profile"),
    ):
        with pytest.raises(SystemExit) as exc:
            main._do_color("#e74c3c")
        assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "\033]1337;SetProfile=ai-cli:c-myproject-1\007" in out
    assert "\x9c" not in out


@pytest.mark.skipif(sys.platform == "win32", reason="requires bash to execute rendered session-script helpers")
@pytest.mark.parametrize(
    ("env_overrides", "expect_output"),
    [
        ({"LC_TERMINAL": "", "TERM_PROGRAM": "", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "mintty", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "", "WT_SESSION": "wt-123"}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "vscode", "WT_SESSION": ""}, False),
        ({"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "tmux", "WT_SESSION": ""}, True),
        ({"LC_TERMINAL": "", "TERM_PROGRAM": "iTerm.app", "WT_SESSION": ""}, True),
    ],
)
def test_given_rendered_session_script_when_iterm2_helpers_run_then_non_iterm2_writes_nothing(
    tmp_path,
    env_overrides: dict[str, str],
    expect_output: bool,
) -> None:
    """Rendered _iterm2_fleet_setup and _iterm2_status emit nothing on non-iTerm2 terminals and no queries ever."""
    if posix_shell.bash() is None:
        pytest.skip("bash not installed")
    script = session_script.get_engine_script("c", "myproject-1", "c-myproject-1", "c-myproject-", "myproject")
    start = script.index("_it2() {")
    end = script.index("# Extract session number", start)
    helpers = script[start:end]
    snippet = (
        "TMUX=''\n"
        "tmux() { return 0; }\n"
        "tmux_session='c-myproject-1'\n"
        "ai_name='myproject-1'\n"
        "_iterm2_color='e74c3c'\n"
        "_iterm2_show_type_sym='1'\n"
        "_iterm2_show_status_sym='1'\n"
        + helpers
        + '\n_iterm2_fleet_setup "$tmux_session"\n'
        + '_iterm2_status "running" "cc" "$tmux_session"\n'
    )
    script_file = tmp_path / "check_iterm2.sh"
    script_file.write_text(snippet, encoding="utf-8")
    run_env = {**os.environ, **env_overrides}
    result = subprocess.run(
        [posix_shell.require_bash(), str(script_file)],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not _contains_terminal_query(result.stdout)
    if expect_output:
        assert "\033]1337;SetProfile=ai-cli:myproject-1\007" in result.stdout
        assert "\033]1337;SetColors=tab=e74c3c\007" in result.stdout
        assert "\033]1;" in result.stdout
    else:
        assert result.stdout == ""


@pytest.mark.skipif(sys.platform == "win32", reason="requires bash to execute rendered session-script helpers")
def test_given_attached_non_darwin_tmux_when_iterm2_rename_runs_then_emits_osc1_synchronously_without_ai_call(
    tmp_path,
) -> None:
    """On attached non-macOS hosts, _iterm2_rename emits OSC 1 synchronously and never invokes set-iterm2-name."""
    if posix_shell.bash() is None:
        pytest.skip("bash not installed")
    script = session_script.get_engine_script("c", "myproject-1", "c-myproject-1", "c-myproject-", "myproject")
    start = script.index("_it2() {")
    end = script.index("# Extract session number", start)
    helpers = script[start:end]
    snippet = (
        "TMUX='/tmp/tmux-1000/default,123,0'\n"
        "uname() { echo Linux; }\n"
        "tmux() { echo '/dev/pts/1: c-myproject-1'; }\n"
        "ai() { echo 'UNEXPECTED_AI_CALL' >&2; return 1; }\n"
        "tmux_session='c-myproject-1'\n"
        "ai_name='myproject-1'\n"
        "_iterm2_color='e74c3c'\n"
        "_iterm2_show_type_sym='1'\n"
        "_iterm2_show_status_sym='1'\n" + helpers + '\n_iterm2_rename "c-myproject-1"\n'
    )
    script_file = tmp_path / "check_attached_linux.sh"
    script_file.write_text(snippet, encoding="utf-8")
    run_env = {**os.environ, "LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "tmux", "WT_SESSION": ""}
    result = subprocess.run(
        [posix_shell.require_bash(), str(script_file)],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "UNEXPECTED_AI_CALL" not in result.stderr
    assert "\033Ptmux;\033\033]1;c-myproject-1\007\033\\" in result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX pty")
def test_given_unread_bytes_in_pty_when_flush_terminal_input_runs_then_discards_stale_input() -> None:
    """Stale query replies or escape bytes queued in stdin are discarded before the agent starts."""
    import pty
    import select
    import tty

    leader, follower = pty.openpty()
    follower_file = os.fdopen(os.dup(follower), "r", encoding="utf-8", errors="ignore")
    try:
        tty.setraw(follower)
        os.write(leader, b"\x1b[12;34Rstale-reply")
        assert select.select([follower], [], [], 1.0)[0]

        transport.flush_terminal_input(stdin=follower_file)

        assert not select.select([follower], [], [], 0.1)[0]
    finally:
        follower_file.close()
        os.close(follower)
        os.close(leader)


@pytest.mark.parametrize(
    ("handle_value", "expect_flush"),
    [
        (42, True),
        (0, False),
        (None, False),
        (ctypes.c_void_p(-1).value, False),
    ],
)
def test_given_windows_console_handle_when_flush_terminal_input_runs_then_flushes_only_valid_handles(
    monkeypatch: pytest.MonkeyPatch,
    handle_value: int | None,
    expect_flush: bool,
) -> None:
    """Windows flush binds argtypes/restype and calls FlushConsoleInputBuffer only for valid handles."""
    fake_get_std_handle = MagicMock(return_value=handle_value)
    fake_flush = MagicMock(return_value=1)
    fake_kernel32 = SimpleNamespace(GetStdHandle=fake_get_std_handle, FlushConsoleInputBuffer=fake_flush)
    fake_win_dll = MagicMock(return_value=fake_kernel32)
    fake_ctypes = SimpleNamespace(
        WinDLL=fake_win_dll,
        c_uint32=ctypes.c_uint32,
        c_void_p=ctypes.c_void_p,
        c_int=ctypes.c_int,
    )
    fake_stdin = MagicMock()
    fake_stdin.isatty.return_value = True

    monkeypatch.setattr(transport.os, "name", "nt")
    monkeypatch.setattr(transport._out, "stream_is_tty", lambda *, file=None: True)
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)

    transport.flush_terminal_input(stdin=fake_stdin)

    fake_win_dll.assert_called_once_with("kernel32", use_last_error=True)
    assert fake_get_std_handle.argtypes == [ctypes.c_uint32]
    assert fake_get_std_handle.restype is ctypes.c_void_p
    assert fake_flush.argtypes == [ctypes.c_void_p]
    assert fake_flush.restype is ctypes.c_int
    fake_get_std_handle.assert_called_once_with(transport._WINDOWS_STD_INPUT_HANDLE & 0xFFFFFFFF)
    if expect_flush:
        fake_flush.assert_called_once_with(42)
    else:
        fake_flush.assert_not_called()


def test_given_teardown_restore_terminal_when_called_then_does_not_flush_operator_typeahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Teardown restore_terminal resets modes without discarding operator type-ahead queued for the local shell."""
    flushed = False

    def _mark_flush(*_args, **_kwargs) -> None:
        nonlocal flushed
        flushed = True

    monkeypatch.setattr(transport, "flush_terminal_input", _mark_flush)
    monkeypatch.setattr(transport._out, "stream_is_tty", lambda *, file=None: True)
    monkeypatch.setattr(transport._out, "raw", lambda *_a, **_kw: None)
    monkeypatch.setattr(transport._out, "reclaim_terminal", lambda *_a, **_kw: None)

    transport.restore_terminal()

    assert flushed is False


def test_given_bare_launch_when_interactive_handoff_runs_then_restores_and_flushes_before_exec(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Interactive bare launches clear terminal modes and flush stdin before execing the agent."""
    call_order: list[str] = []

    def _record_restore(*_args, **_kwargs) -> None:
        call_order.append("restore_terminal")

    def _record_flush(*_args, **_kwargs) -> None:
        call_order.append("flush_terminal_input")

    def _record_exec(project_root, command, handoff=None) -> None:
        call_order.append("exec_with_direnv")
        raise SystemExit(0)

    monkeypatch.setattr(main._transport, "restore_terminal", _record_restore)
    monkeypatch.setattr(main._transport, "flush_terminal_input", _record_flush)
    monkeypatch.setattr(launch_terminal, "_exec_with_direnv", _record_exec)
    monkeypatch.setattr(launch_terminal, "_refresh_claude_plugins", lambda: None)

    with (
        patch("ai_cli.config.load_config", return_value={}),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.session.get_project_prefix", return_value="mp"),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.session.create_worktree", return_value=(tmp_path, None)),
        patch("ai_cli.session_launch.identity._resolve_session_identity", return_value=("c-mp-1", "mp-1")),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.session_launch_state.register_launch"),
        patch("ai_cli.session_launch.engine_command._bare_engine_command", return_value=["claude", "--name", "mp-1"]),
    ):
        with pytest.raises(SystemExit) as exc:
            session_launch._do_session_launch(
                engine="c",
                name="1",
                resume=False,
                once=False,
                notify=False,
                sandbox=False,
                remote=False,
                project="",
                is_remote=False,
                project_prefix_override=None,
                extra_args=[],
                config={},
                bare=True,
                no_worktree=True,
                no_direnv=True,
            )
        assert exc.value.code == 0

    assert call_order == ["restore_terminal", "flush_terminal_input", "exec_with_direnv"]


def test_given_pre_hygiene_supervisor_script_when_checked_for_restart_compatibility_then_is_compatible() -> None:
    """Running supervisors from before the terminal-hygiene update still certify for hot reload."""
    expected = session_script.get_engine_script("c", "myproject-1", "c-myproject-1", "c-myproject-", "myproject")
    previous = (
        expected.replace(
            f"{shlex.quote(sys.executable)} -c 'from ai_cli.transport import flush_terminal_input; flush_terminal_input()' 2>/dev/null || true",
            "python3 -c 'import termios; termios.tcflush(0, termios.TCIFLUSH)' 2>/dev/null || true",
        )
        .replace(
            "        printf '\\033Ptmux;\\033%b\\033\\\\' \"$1\" || true\n      else\n        printf '%b' \"$1\" || true",
            "        printf '\\033Ptmux;\\033%b\\033\\\\' \"$1\"\n      else\n        printf '%b' \"$1\"",
        )
        .replace(
            "    _is_iterm2_terminal() {\n"
            '      [[ -n "${WT_SESSION:-}" ]] && return 1\n'
            '      if [[ "${TERM_PROGRAM:-}" == "iTerm.app" ]]; then\n'
            "        return 0\n"
            "      fi\n"
            '      if [[ -n "${TERM_PROGRAM:-}" && "$TERM_PROGRAM" != "tmux" && "$TERM_PROGRAM" != "screen" ]]; then\n'
            "        return 1\n"
            "      fi\n"
            '      [[ "${LC_TERMINAL:-}" == "iTerm2" ]]\n'
            "    }\n\n",
            "",
        )
        .replace(
            'if [[ "$(uname -s 2>/dev/null)" == Darwin ]] && [[ $(tmux list-clients -t "$tmux_session" 2>/dev/null | wc -l) -gt 0 ]]; then',
            'if [[ $(tmux list-clients -t "$tmux_session" 2>/dev/null | wc -l) -gt 0 ]]; then',
        )
        .replace(
            "_is_iterm2_terminal || return 0",
            '[[ "$LC_TERMINAL" != "iTerm2" && "$TERM_PROGRAM" != "iTerm.app" ]] && return 0',
        )
    )
    assert previous != expected
    assert session_restart._compatible(previous, expected) is True
