"""The fleet cutover from the git-tree registry to Dolt (design Phase 4, T-4.1 to T-4.4).

Every test drives the real ``ai`` commands against a fleet whose old registry is a
git-tree ref of a bare remote under ``tmp_path`` and whose Dolt database is created on
that same remote, as the cutover runbook does. Every host, session and name is invented.
"""

from __future__ import annotations

import json
import shutil

import pytest
from click.testing import CliRunner
from name_fleet import DOLT_REF, HOST, OTHER_HOST, REF, REGISTRY_TEST_TIMEOUT_S, REPO, build_fleet, git

from ai_cli import name_registry as reg
from ai_cli.main import _cli_group
from ai_cli.name_dolt import DoltRegistry


@pytest.fixture(autouse=True)
def _dolt_installed():
    if shutil.which("dolt") is None:
        pytest.skip("the dolt program is not installed: the Dolt cutover tests were not run")


def cli(*args: str):
    return CliRunner().invoke(_cli_group, list(args))


def _slot(machine: str = HOST, label: str | None = None) -> reg.Slot:
    return reg.Slot(repo=REPO, repo_alias=REPO, host_alias="box", label=label, machine=machine, client="claude-code")


def _database(fleet, name: str = "observer") -> DoltRegistry:
    return DoltRegistry(
        fleet.repo,
        dolt_ref=DOLT_REF,
        remote="origin",
        policy_file=fleet.repo / reg.POLICY_MARKER,
        timeout_s=REGISTRY_TEST_TIMEOUT_S,
        attempts=5,
        path=fleet.tmp / f"{name}.dolt",
    )


def _blob(fleet, token: str, at: str = REF) -> bytes:
    """The bytes the old store holds for ``token``'s row at ``at``."""
    return git(fleet.remote, "show", f"{at}:names/{token}.json").encode() + b"\n"


def _spare(fleet, token: str, machine: str = HOST) -> None:
    row = reg.spare_row(name=token, host_alias="box", machine=machine)
    fleet.registry.transact(lambda s: reg.Change({reg.row_path(token): reg.checked_row(row)}, f"spare {token}"))


def _inventory(fleet, host: str = HOST, *, extra: list[dict] | None = None, pending: list | None = None):
    """``host``'s inventory as the runbook captures it: its spare rows in the old store's current tip."""
    rows = [row for row in fleet.registry.snapshot().rows.values() if row["kind"] == "spare" and row["machine"] == host]
    path = fleet.tmp / f"inventory-{host}-{len(list(fleet.tmp.glob('inventory-*')))}.json"
    document = {"host": host, "pending": pending or [], "cached_spares": [*rows, *(extra or [])]}
    path.write_text(json.dumps(document, indent=1))
    return path


def _freeze(fleet) -> str:
    """Run the freeze on the old ref's current tip; the frozen tip it records."""
    result = cli("freeze-names", "-p", git(fleet.remote, "rev-parse", REF))
    assert result.exit_code == 0, result.output
    return git(fleet.remote, "rev-parse", REF)


def _set_writes(fleet, value: str) -> None:
    from ai_cli import name_schema

    _database(fleet, "operator").transact(
        lambda s: reg.Change({name_schema.meta_path("writes_enabled"): value.encode()}, f"writes {value}"), exempt=True
    )


@pytest.fixture
def old_fleet(tmp_path, monkeypatch):
    fleet = build_fleet(tmp_path, monkeypatch, backend="git")
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    return fleet


def test_given_drained_spools_when_frozen_then_one_fast_forward_sets_schema_2_and_the_database_records_its_tip(
    old_fleet,
):
    before = old_fleet.registry.snapshot().generation
    pre_freeze = git(old_fleet.remote, "rev-parse", REF)

    result = cli("freeze-names", "-p", pre_freeze)

    assert result.exit_code == 0, result.output
    frozen = git(old_fleet.remote, "rev-parse", REF)
    assert git(old_fleet.remote, "rev-parse", f"{frozen}^") == pre_freeze
    assert old_fleet.changed() == {reg.GENERATION_JSON}
    after = json.loads(old_fleet.file(reg.GENERATION_JSON))
    assert after["policy"]["schema"] == 2
    assert {**after, "policy": {**after["policy"], "schema": 1}} == before
    meta = _database(old_fleet).snapshot().meta
    assert (meta["frozen_ref"], meta["frozen_tip"], meta["pre_freeze_tip"]) == (REF, frozen, pre_freeze)
    assert meta["writes_enabled"] == "0"
    assert f"frozen: {REF} at {frozen}" in result.output


def test_given_a_frozen_old_store_when_a_client_allocates_there_then_it_refuses_to_update_and_writes_nothing(old_fleet):
    frozen = _freeze(old_fleet)

    with pytest.raises(reg.PolicyUnknownError, match="update ai-cli-utils"):
        reg.reserve_picked(old_fleet.registry, _slot(), words=frozenset())
    with pytest.raises(reg.PolicyUnknownError, match="update ai-cli-utils"):
        reg.reserve_hand_chosen(
            old_fleet.registry, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset()
        )
    checked = cli("check-names")

    assert checked.exit_code == 3 and "schema 2" in checked.output
    assert git(old_fleet.remote, "rev-parse", REF) == frozen


def test_given_the_old_branch_moved_after_the_pre_freeze_tip_when_frozen_then_it_refuses_and_records_nothing(old_fleet):
    pre_freeze = git(old_fleet.remote, "rev-parse", REF)
    _spare(old_fleet, "dora")
    moved = git(old_fleet.remote, "rev-parse", REF)

    result = cli("freeze-names", "-p", pre_freeze)

    assert result.exit_code == 2
    assert "the old branch moved" in result.output
    assert git(old_fleet.remote, "rev-parse", REF) == moved
    assert json.loads(old_fleet.file(reg.GENERATION_JSON))["policy"]["schema"] == 1
    assert "frozen_tip" not in _database(old_fleet).snapshot().meta


def test_given_a_freeze_already_published_when_frozen_again_then_it_publishes_nothing_more(old_fleet):
    pre_freeze = git(old_fleet.remote, "rev-parse", REF)
    frozen = _freeze(old_fleet)

    again = cli("freeze-names", "-p", pre_freeze)

    assert again.exit_code == 0, again.output
    assert "already frozen" in again.output
    assert git(old_fleet.remote, "rev-parse", REF) == frozen


def test_given_a_frozen_tip_with_a_schema_2_policy_when_imported_then_it_is_read_while_git_allocation_still_refuses(
    old_fleet,
):
    reg.reserve_hand_chosen(old_fleet.registry, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset())
    frozen = _freeze(old_fleet)
    tree = old_fleet.registry.snapshot()

    dry = cli("import-names", "--from-ref", REF, "--dry-run")
    real = cli("import-names", "--from-ref", REF)

    assert dry.exit_code == 0 and "dry run: would import" in dry.output, dry.output
    assert real.exit_code == 0 and "imported" in real.output, real.output
    after = _database(old_fleet).snapshot()
    assert after.rows == tree.rows
    assert after.generation == tree.generation and after.policy["schema"] == 2
    with pytest.raises(reg.PolicyUnknownError, match="update ai-cli-utils"):
        reg.reserve_picked(old_fleet.registry, _slot(), words=frozenset())
    assert git(old_fleet.remote, "rev-parse", REF) == frozen


def test_given_an_offline_activation_cached_before_the_freeze_when_published_then_the_frozen_store_refuses_it(
    old_fleet,
):
    _spare(old_fleet, "dora", machine=OTHER_HOST)
    old_host = old_fleet.other_machine("old-host")
    old_host.snapshot()
    reg.take_spare(old_host, _slot(OTHER_HOST), reserved_names=frozenset())
    frozen = _freeze(old_fleet)

    with pytest.raises(reg.WriteRefusedError, match="update ai-cli-utils"):
        reg.publish_spool(old_host, OTHER_HOST)

    assert git(old_fleet.remote, "rev-parse", REF) == frozen
    assert "dora" in reg.read_spool()
