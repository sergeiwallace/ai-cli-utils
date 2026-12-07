"""Exercise `ai sessions census` through the real command group with a faked census."""

import json

import pytest
from click.testing import CliRunner

from ai_cli import session_commands
from ai_cli.main import _cli_group

THREAD = "00000000-0000-4000-8000-000000000001"
RECORD = "00000000-0000-4000-8000-000000000003"


def _run(monkeypatch, census, *args):
    monkeypatch.setattr(session_commands, "live_codex_sessions", lambda: census)
    return CliRunner().invoke(_cli_group, ["sessions", "census", *args])


@pytest.mark.parametrize("flag", [[], ["--json"], ["-j"]])
def test_given_a_live_session_when_running_census_then_prints_its_row_as_json(monkeypatch, flag):
    rows = [{"thread_id": THREAD, "registry_record_id": RECORD}]

    result = _run(monkeypatch, rows, *flag)

    assert result.exit_code == 0
    assert json.loads(result.stdout) == rows


def test_given_no_live_session_when_running_census_then_prints_an_empty_array(monkeypatch):
    result = _run(monkeypatch, [], "--json")

    assert result.exit_code == 0
    assert json.loads(result.stdout) == []


def test_given_an_unreadable_source_when_running_census_then_prints_null_and_exits_zero(monkeypatch):
    result = _run(monkeypatch, None, "--json")

    assert result.exit_code == 0
    assert json.loads(result.stdout) is None
