"""A resumed thread keeps its latest model and effort unless explicitly overridden."""

import json
import sys
from unittest.mock import patch

import pytest

from ai_cli import codex_session
from ai_cli.session_launch import engine_command, terminal


def test_given_missing_thread_history_when_resuming_then_model_fallback_is_visible(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty"))
    monkeypatch.setattr(codex_session, "find_thread", lambda _: "11111111-1111-1111-1111-111111111111")
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    result = engine_command._bare_engine_command("cx", "test-session", tmp_path, None, "", [])
    assert "resume" in result
    assert "could not restore" in capsys.readouterr().err.lower()


def test_given_unknown_last_thread_when_resuming_then_model_fallback_is_visible(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(codex_session, "find_thread", lambda _: None)
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    result = engine_command._bare_engine_command("cx", "test-session", tmp_path, None, "", [], resume=True)
    assert "--last" in result
    assert "could not restore" in capsys.readouterr().err.lower()


def test_given_explicit_settings_when_history_is_missing_then_no_fallback_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty"))
    monkeypatch.setattr(codex_session, "find_thread", lambda _: "11111111-1111-1111-1111-111111111111")
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    args = ["-m", "chosen-model", "-c", 'model_reasoning_effort="high"']
    result = engine_command._bare_engine_command("cx", "test-session", tmp_path, None, "", args)
    assert "chosen-model" in result
    assert "could not restore" not in capsys.readouterr().err.lower()


def test_given_nested_reasoning_effort_when_bare_resuming_then_effort_is_restored(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    path = home / "sessions" / "rollout-11111111-1111-1111-1111-111111111111.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "type": "turn_context",
                "payload": {"model": "saved-model", "collaboration_mode": {"settings": {"reasoning_effort": "high"}}},
            }
        )
        + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(codex_session, "find_thread", lambda _: "11111111-1111-1111-1111-111111111111")
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    result = engine_command._bare_engine_command("cx", "test-session", tmp_path, None, "", [])
    assert 'model_reasoning_effort="high"' in result


def test_given_thread_history_when_bare_resuming_then_latest_model_and_effort_are_used(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    path = (
        home
        / "sessions"
        / "2026"
        / "01"
        / "01"
        / "rollout-2026-01-01T00-00-00-11111111-1111-1111-1111-111111111111.jsonl"
    )
    path.parent.mkdir(parents=True)
    path.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "turn_context", "payload": {"model": "old-model", "effort": "low"}},
                {"type": "turn_context", "payload": {"model": "new-model", "effort": "high"}},
            ]
        )
        + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(codex_session, "find_thread", lambda _: "11111111-1111-1111-1111-111111111111")
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    result = engine_command._bare_engine_command("cx", "test-session", tmp_path, None, "", [])
    assert result[result.index("-m") + 1] == "new-model"
    assert 'model_reasoning_effort="high"' in result


@pytest.mark.skipif(sys.platform == "win32", reason="Codex writer exec is deliberately refused on Windows")
def test_given_thread_history_when_tmux_resuming_then_explicit_model_wins(tmp_path, monkeypatch):
    monkeypatch.setenv(codex_session.SLOT_RECORD_ENV, "fixture")
    monkeypatch.setenv(codex_session.LAUNCH_TOKEN_ENV, "fixture")
    home = tmp_path / "codex"
    path = home / "sessions" / "rollout-11111111-1111-1111-1111-111111111111.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "turn_context", "payload": {"model": "saved-model", "effort": "high"}}) + "\n")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(
        codex_session,
        "prepare",
        lambda *_a, **_kw: (
            "11111111-1111-1111-1111-111111111111",
            "hooks.SessionStart=[]",
            str(tmp_path / "slot.json"),
            "token",
        ),
    )
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    monkeypatch.setattr(
        codex_session.subprocess,
        "run",
        lambda *_a, **_kw: type("R", (), {"returncode": 0, "stdout": "codex-cli 0.172.0\n"})(),
    )
    commands = []
    with (
        patch("ai_cli.codex_control.start"),
        patch.object(terminal, "_exec_handoff", side_effect=lambda _, argv: commands.append(argv)),
    ):
        assert (
            codex_session.main(
                [
                    "launch",
                    str(tmp_path / "slot.json"),
                    str(tmp_path),
                    "test-session",
                    "false",
                    "local-tmux",
                    "--",
                    "-m",
                    "chosen-model",
                ]
            )
            == 0
        )
    assert commands[0][commands[0].index("-m") + 1] == "chosen-model"
    assert 'model_reasoning_effort="high"' in commands[0]
    assert "saved-model" not in commands[0]
