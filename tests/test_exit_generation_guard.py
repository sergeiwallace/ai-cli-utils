"""An unattended exit must not follow a name to a replacement generation."""

from click.testing import CliRunner

from ai_cli import main, session_exit


def test_given_replaced_session_when_exit_requested_with_generation_then_nothing_is_signalled(monkeypatch):
    monkeypatch.setattr(session_exit, "remote_mirror", lambda _name: None)
    monkeypatch.setattr(
        session_exit,
        "resolve_exit",
        lambda _name: ({"name": "cx-myrepo-box-test-1", "generation": "new"}, {}, False),
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a replacement session must not be signalled")

    monkeypatch.setattr(session_exit, "exit_session", forbidden)
    result = CliRunner().invoke(main._cli_group, ["exit-session", "cx-myrepo-box-test-1", "-g", "old"])
    assert result.exit_code != 0
    assert "generation" in result.output.lower()


def test_given_matching_generation_when_exit_planned_then_it_is_accepted(monkeypatch):
    monkeypatch.setattr(session_exit, "remote_mirror", lambda _name: None)
    monkeypatch.setattr(
        session_exit,
        "resolve_exit",
        lambda _name: ({"name": "cx-myrepo-box-test-1", "generation": "current"}, {}, False),
    )
    result = CliRunner().invoke(main._cli_group, ["exit-session", "cx-myrepo-box-test-1", "-g", "current", "-d"])
    assert result.exit_code == 0, result.output
    assert "Would exit" in result.output
