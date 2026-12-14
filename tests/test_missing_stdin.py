"""A process started with no console has ``sys.stdin`` set to None; the CLI treats that as no terminal."""

import sys
from unittest.mock import patch

import pytest
from conftest import run_cli

from ai_cli import output


def test_given_no_stdin_when_asked_whether_stdin_is_a_terminal_then_it_is_not(monkeypatch):
    monkeypatch.setattr(sys, "stdin", None)

    assert output.stdin_is_tty() is False


@pytest.mark.parametrize("flags", [["-A"], []])
def test_given_no_stdin_when_a_session_launches_then_it_is_treated_as_no_terminal(monkeypatch, flags):
    monkeypatch.setattr(sys, "stdin", None)
    seen: dict = {}

    with patch("ai_cli.session_launch.launch._do_session_launch", side_effect=lambda **kwargs: seen.update(kwargs)):
        code, _, stderr = run_cli(["ai", "c", *flags, "-d", "1"])

    assert code == 0, stderr
    assert seen["attach"] is False
