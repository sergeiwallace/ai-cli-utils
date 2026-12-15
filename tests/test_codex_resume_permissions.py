"""Resuming a Codex thread through a publisher's app-server must not carry permission flags.

Codex refuses permission overrides when the TUI resumes a task over ``--remote``, so the
policy moves to the app-server the publisher starts. A launch without a publisher keeps the flags.
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from itertools import pairwise
from pathlib import Path

import pytest

from ai_cli import codex_session, config, launch_permissions
from ai_cli.session_launch import terminal as launch_terminal
from ai_cli.session_launch.engine_command import _bare_engine_command

UNLOCKED = "--dangerously-bypass-approvals-and-sandbox"
REMOTE = ["--remote", "unix:///run/session-1.sock"]


pytestmark = pytest.mark.skipif(os.name != "posix", reason="the launch trampoline execs only on POSIX")


class _Handoff(Exception):
    pass


@pytest.fixture
def launched(monkeypatch, tmp_path):
    """Run the trampoline ``launch`` operation and return (exec command, server config seen)."""
    seen: dict[str, object] = {}
    for name in (codex_session.SLOT_RECORD_ENV, codex_session.LAUNCH_TOKEN_ENV, codex_session.ATTACHED_ENV):
        monkeypatch.setenv(name, "restored-after-test")

    def run(*, attach: list[str] | None, thread: str, extra: list[str] = (), sandbox: bool = False):
        def fake_attach(slot, config, server_config=()):
            seen["server_config"] = list(server_config)
            return attach

        def fake_handoff(_prog, command):
            seen["command"] = list(command)
            raise _Handoff

        monkeypatch.setattr(codex_session, "_publisher_attach", fake_attach)
        monkeypatch.setattr(
            codex_session,
            "prepare",
            lambda *a, **k: (thread, "hooks=1", str(tmp_path / "slot.json"), "token"),
        )
        monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda *a, **k: ["--no-daemon"])
        monkeypatch.setattr(codex_session, "_take_prompt", lambda: None)
        monkeypatch.setattr("ai_cli.codex_control.start", lambda *_a, **_k: None)
        monkeypatch.setattr(launch_terminal, "_exec_handoff", fake_handoff)
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="codex-cli 0.174.0\n")
        )
        argv = ["launch", str(tmp_path), str(tmp_path / "r"), "session-1", "false", "tmux"]
        if sandbox:
            argv.append("-s")
        argv += ["--", *extra] if extra else []
        with pytest.raises(_Handoff):
            codex_session.main(argv)
        return seen["command"], seen["server_config"]

    return run


def test_given_publisher_attach_when_resuming_a_thread_then_tui_gets_no_permission_flags(launched):
    command, server_config = launched(attach=REMOTE, thread="11111111-2222-3333-4444-555555555555")

    assert UNLOCKED not in command and "--sandbox" not in command
    assert command[command.index("resume") + 1 : command.index("resume") + 3] == REMOTE
    assert server_config == ["-c", 'approval_policy="never"', "-c", 'sandbox_mode="danger-full-access"']


def test_given_publisher_attach_and_sandbox_when_resuming_then_server_is_sandboxed_not_unlocked(launched):
    command, server_config = launched(attach=REMOTE, thread="11111111-2222-3333-4444-555555555555", sandbox=True)

    assert "--sandbox" not in command and UNLOCKED not in command
    assert server_config == ["-c", 'sandbox_mode="workspace-write"']


def test_given_no_publisher_when_resuming_a_thread_then_permission_flags_stay_on_the_command(launched):
    command, _ = launched(attach=None, thread="11111111-2222-3333-4444-555555555555")
    assert UNLOCKED in command and command.index(UNLOCKED) < command.index("resume")

    command, _ = launched(attach=None, thread="11111111-2222-3333-4444-555555555555", sandbox=True)
    assert command[command.index("--sandbox") : command.index("--sandbox") + 2] == ["--sandbox", "workspace-write"]


def test_given_publisher_attach_when_launching_a_fresh_thread_then_no_resume_and_no_flags(launched):
    command, _ = launched(attach=REMOTE, thread="new")

    assert "resume" not in command and UNLOCKED not in command


@pytest.mark.parametrize("route", ["standalone", "publisher", "bare"])
def test_given_configured_sandbox_when_launching_then_only_scoped_roots_and_session_identity_are_passed(
    launched, monkeypatch, tmp_path, route
):
    config_path = Path(config.config_file_text())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AI_SESSION_NAME", "test-session")
    worktree = tmp_path / "r"
    worktree.mkdir()
    roots = [
        Path.home() / ".local" / "state" / "tracker" / "shared-server",
        tmp_path / 'mail "state"',
        tmp_path / 'mail "state"' / "inbox",
        tmp_path / "main" / ".git" / "main-tree-in-use.lock",
    ]
    configured = ["~/.local/state/tracker/shared-server", *map(str, roots[1:])]

    def render():
        if route == "bare":
            monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])
            monkeypatch.setattr(codex_session, "find_thread", lambda _: None)
            return _bare_engine_command("cx", "test-session", worktree, None, "-s", [], sandbox=True)
        command, server = launched(attach=REMOTE if route == "publisher" else None, thread="new", sandbox=True)
        return server if route == "publisher" else command

    for paths in (configured, configured[:1]):
        config_path.write_text(f"[codex.sandbox]\nwritable_roots = {json.dumps(paths)}\n", encoding="utf-8")
        command = render()
        overrides = {
            key: tomllib.loads(f"value = {value}")["value"]
            for flag, arg in pairwise(command)
            if flag == "-c"
            for key, _, value in [arg.partition("=")]
        }
        assert set(overrides["sandbox_workspace_write.writable_roots"]) == {
            str(path.resolve()) for path in [worktree, *roots[: len(paths)]]
        }
        assert overrides["shell_environment_policy.set.AI_SESSION_NAME"] == "test-session"
        assert overrides["sandbox_workspace_write.exclude_tmpdir_env_var"] is True
        assert overrides["sandbox_workspace_write.exclude_slash_tmp"] is True


@pytest.mark.parametrize("root", ["~", "/"])
def test_given_broad_configured_root_when_launching_bare_then_refuses(monkeypatch, tmp_path, root):
    config_path = Path(config.config_file_text())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(f"[codex.sandbox]\nwritable_roots = [{json.dumps(root)}]\n", encoding="utf-8")
    monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])

    with pytest.raises(launch_permissions.LaunchPermissionError, match="must exclude home and its ancestors"):
        _bare_engine_command("cx", "test-session", tmp_path, None, "-s", [], sandbox=True)
