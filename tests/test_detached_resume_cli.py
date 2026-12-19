"""Detached mode belongs to the launcher and must never leak into client arguments."""

import pytest
from click.testing import CliRunner

from ai_cli.main import _cli_group
from ai_cli.session_cli import command


@pytest.mark.parametrize("flag", ["--detached", "-B"])
@pytest.mark.parametrize("engine", ["cx", "c", "g", "p"])
def test_given_detached_resume_when_parsed_then_launcher_receives_flag(monkeypatch, engine, flag):
    calls = []
    monkeypatch.setattr(command._config, "load_config", dict)
    monkeypatch.setattr(command._session_launch, "_do_session_launch", lambda **kwargs: calls.append(kwargs))
    result = CliRunner().invoke(_cli_group, [engine, "session-1", "-p", "myproject", "-r", flag, "--dry-run"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["resume"] is True
    assert calls[0]["detached"] is True
    assert calls[0]["attach"] is False
    assert flag not in calls[0]["extra_args"]


def test_given_remote_detached_when_dispatched_then_the_remote_launcher_receives_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(command._config, "load_config", dict)
    monkeypatch.setattr(command._session_launch, "_do_session_launch", lambda **kwargs: calls.append(kwargs))
    result = CliRunner().invoke(
        _cli_group, ["cx", "session-1", "-p", "myproject", "-r", "-R", "--detached", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert calls[0]["remote"] is True
    assert calls[0]["detached"] is True
    assert calls[0]["remote_args"].count("--detached") == 1
    assert "--detached" not in calls[0]["extra_args"]


@pytest.mark.parametrize("conflict", ["--bare", "--split"])
def test_given_detached_with_an_incompatible_mode_when_parsed_then_it_refuses(monkeypatch, conflict):
    calls = []
    monkeypatch.setattr(command._session_launch, "_do_session_launch", lambda **kwargs: calls.append(kwargs))
    result = CliRunner().invoke(_cli_group, ["cx", "session-1", "--detached", conflict])
    assert result.exit_code != 0
    assert "--detached cannot be combined" in result.output
    assert calls == []
