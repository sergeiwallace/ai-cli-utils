"""``ai resolve-name``: the current title of a session title, read from the rename ledger."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner
from name_fleet import HOST, build_fleet

from ai_cli import name_registry as reg
from ai_cli.main import _cli_group

pytestmark = [pytest.mark.usefixtures("registry_backend"), pytest.mark.registry_backends("git", "sqlite")]


def cli(*args: str):
    return CliRunner().invoke(_cli_group, list(args))


def _record_renames(fleet, *pairs: tuple[str, str, str]) -> None:
    writes: dict[str, bytes | None] = {}
    for old, new, status in pairs:
        record = {**reg.migration_record(old, new, HOST, "claude-code"), "status": status}
        writes[reg.migration_path(old)] = reg.encode_json(record)
    fleet.registry.transact(lambda snapshot: reg.Change(writes, "renames (fixture)"))


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    return build_fleet(tmp_path, monkeypatch)


def test_given_a_title_renamed_twice_when_resolved_then_the_last_title_and_every_hop_come_back(fleet):
    _record_renames(
        fleet, ("myproject-1", "myproject-box-cleo", "complete"), ("myproject-box-cleo", "myproject-box-dora", "intent")
    )

    result = cli("resolve-name", "-j", "myproject-1")
    long_form = cli("resolve-name", "--json", "myproject-1")

    assert result.exit_code == 0, result.output
    answer = json.loads(result.output.strip().splitlines()[-1])
    assert answer["current"] == "myproject-box-dora"
    assert answer["renamed"] is True
    assert [(hop["old_title"], hop["new_title"], hop["status"]) for hop in answer["chain"]] == [
        ("myproject-1", "myproject-box-cleo", "complete"),
        ("myproject-box-cleo", "myproject-box-dora", "intent"),
    ]
    assert json.loads(long_form.output.strip().splitlines()[-1]) == answer


def test_given_a_renamed_title_when_resolved_as_text_then_the_rename_path_ends_in_the_current_title(fleet):
    _record_renames(fleet, ("myproject-1", "myproject-box-cleo", "complete"))

    result = cli("resolve-name", "myproject-1")

    assert result.exit_code == 0, result.output
    assert result.output.strip().endswith("myproject-1 -> myproject-box-cleo")


def test_given_a_title_never_renamed_when_resolved_then_it_resolves_to_itself(fleet):
    _record_renames(fleet, ("myproject-1", "myproject-box-cleo", "complete"))

    result = cli("resolve-name", "-j", "myproject-box-milo")

    assert result.exit_code == 0, result.output
    answer = json.loads(result.output.strip().splitlines()[-1])
    assert answer == {"title": "myproject-box-milo", "current": "myproject-box-milo", "renamed": False, "chain": []}


def test_given_a_ledger_that_loops_when_resolved_then_it_refuses_naming_the_loop(fleet):
    _record_renames(
        fleet, ("myproject-1", "myproject-box-cleo", "complete"), ("myproject-box-cleo", "myproject-1", "complete")
    )

    result = cli("resolve-name", "-j", "myproject-1")

    assert result.exit_code == 2
    assert "loops: myproject-1 -> myproject-box-cleo -> myproject-1" in result.output
    assert '"current"' not in result.output


@pytest.mark.registry_backends("git")
def test_given_an_unreachable_registry_when_resolved_then_it_exits_75_and_never_answers_with_the_title(fleet):
    _record_renames(fleet, ("myproject-1", "myproject-box-cleo", "complete"))
    fleet.offline()

    result = cli("resolve-name", "-j", "myproject-1")

    assert result.exit_code == 75
    assert "cannot read the rename ledger" in result.output
    assert '"current"' not in result.output
