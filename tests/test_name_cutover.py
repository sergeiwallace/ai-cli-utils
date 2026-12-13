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

pytestmark = pytest.mark.timeout(900)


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


def test_given_a_stale_cache_spare_the_frozen_tip_holds_as_a_session_when_imported_then_the_session_row_stays_alone(
    old_fleet,
):
    _spare(old_fleet, "dora")
    stale = _inventory(old_fleet)
    reg.reserve_hand_chosen(old_fleet.registry, "dora", _slot(), add=False, via="x", added_by="t", words=frozenset())
    frozen = _blob(old_fleet, "dora")
    assert json.loads(frozen)["kind"] == "session"
    _freeze(old_fleet)

    result = cli("import-names", "-q", str(stale))

    assert result.exit_code == 0, result.output
    assert "cache-only spares quarantined: 0" in result.output
    after = _database(old_fleet).snapshot()
    assert reg.encode_json(after.rows["dora"]) == frozen
    assert [token for token, row in after.rows.items() if row["state"] == reg.QUARANTINED] == []
    found = json.loads(cli("find-names", "-t", reg.QUARANTINED, "-j").stdout)
    assert found == []
    verdict, reason = reg.check_hand_chosen(after, "dora", _slot(OTHER_HOST), frozenset(), spool={})
    assert verdict == "held" and "dora" in reason


def test_given_a_frozen_spare_and_a_different_cache_only_spare_when_imported_then_only_the_cache_only_one_is_quarantined(
    old_fleet,
):
    _spare(old_fleet, "dora")
    cache_only = reg.spare_row(name="milo", host_alias="box", machine=HOST)
    inventory = _inventory(old_fleet, extra=[cache_only])
    frozen = _blob(old_fleet, "dora")
    _freeze(old_fleet)

    result = cli("import-names", "-q", str(inventory))

    assert result.exit_code == 0, result.output
    assert "cache-only spares quarantined: 1 (milo)" in result.output
    after = _database(old_fleet).snapshot()
    assert reg.encode_json(after.rows["dora"]) == frozen
    assert after.rows["milo"] == {**cache_only, "state": reg.QUARANTINED}
    found = json.loads(cli("find-names", "-t", reg.QUARANTINED, "-j").stdout)
    assert [entry["name"] for entry in found] == ["milo"]


def test_given_cached_tokens_held_in_every_state_when_imported_twice_then_every_row_is_kept_exactly_and_nothing_is_written(
    old_fleet,
):
    registry = old_fleet.registry
    _spare(old_fleet, "dora")
    reg.reserve_hand_chosen(registry, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset())
    reg.reserve_label(registry, _slot(), "review-hugo")
    reg.reserve_for_migration(registry, _slot(), f"{REPO}-7", name="iris", max_length=None, words=frozenset())
    reg.reserve_for_migration(registry, _slot(), f"{REPO}-8", name="jude", max_length=None, words=frozenset())
    reg.mark_migration_incomplete(registry, f"{REPO}-8", HOST, [{"kind": "worktree", "identifier": "x"}])
    held = ["dora", "cleo", "hugo", "iris", "jude"]
    stale = [reg.spare_row(name=token, host_alias="box", machine=OTHER_HOST) for token in held]
    stale.append(reg.spare_row(name="nora", host_alias="box", machine=OTHER_HOST))
    inventory = _inventory(old_fleet, OTHER_HOST, extra=stale)
    frozen = {token: _blob(old_fleet, token) for token in held}
    _freeze(old_fleet)

    first = cli("import-names", "-q", str(inventory))
    quarantined = _database(old_fleet).snapshot().rows["nora"]
    tip = git(old_fleet.remote, "rev-parse", DOLT_REF)
    second = cli("import-names", "-q", str(inventory))

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0 and "nothing to import" in second.output, second.output
    assert "cached spares already held, kept unchanged: 6" in second.output
    assert git(old_fleet.remote, "rev-parse", DOLT_REF) == tip
    after = _database(old_fleet, "after").snapshot()
    assert {token: reg.encode_json(after.rows[token]) for token in held} == frozen
    assert after.rows["nora"] == quarantined and quarantined["state"] == reg.QUARANTINED


def test_given_an_import_with_quarantines_when_it_completes_then_no_ordinary_dolt_allocation_is_accepted(old_fleet):
    inventory = _inventory(old_fleet, extra=[reg.spare_row(name="milo", host_alias="box", machine=HOST)])
    assert cli("import-names", "-q", str(inventory)).exit_code == 0
    database = _database(old_fleet, "launcher")
    tip = git(old_fleet.remote, "rev-parse", DOLT_REF)

    with pytest.raises(reg.WriteRefusedError, match="writes turned off"):
        reg.reserve_hand_chosen(database, "nora", _slot(), add=False, via="x", added_by="t", words=frozenset())

    assert git(old_fleet.remote, "rev-parse", DOLT_REF) == tip


def test_given_two_inventories_caching_one_token_for_different_machines_when_imported_then_nothing_is_written(
    old_fleet,
):
    one = _inventory(old_fleet, HOST, extra=[reg.spare_row(name="milo", host_alias="box", machine=HOST)])
    two = _inventory(old_fleet, OTHER_HOST, extra=[reg.spare_row(name="milo", host_alias="box", machine=OTHER_HOST)])

    result = cli("import-names", "-q", str(one), "-q", str(two))

    assert result.exit_code == 2
    assert "cache milo as different spare rows" in result.output
    assert git(old_fleet.remote, "for-each-ref", DOLT_REF) == ""


@pytest.fixture
def quarantined(old_fleet, monkeypatch):
    """A fleet whose Dolt database holds ``milo`` quarantined for this host, with writes turned on."""
    inventory = _inventory(old_fleet, extra=[reg.spare_row(name="milo", host_alias="box", machine=HOST)])
    _freeze(old_fleet)
    assert cli("import-names", "-q", str(inventory)).exit_code == 0
    _set_writes(old_fleet, "1")
    monkeypatch.setattr("ai_cli.name_commands._known_hosts", lambda: frozenset({HOST, OTHER_HOST}))
    old_fleet.inventory = inventory
    old_fleet.database = _database(old_fleet, "host")
    return old_fleet


@pytest.mark.parametrize("command", ["release-name", "reassign-name"])
def test_given_a_quarantined_spare_when_released_or_reassigned_then_it_refuses_as_quarantined_with_exit_2(
    quarantined, command, monkeypatch
):
    monkeypatch.setattr(reg, "discover", lambda: reg.Discovery(quarantined.database))
    tip = git(quarantined.remote, "rev-parse", DOLT_REF)
    extra = ["-t", OTHER_HOST, "-r", "moved"] if command == "reassign-name" else []

    result = cli(command, "milo", *extra)

    assert result.exit_code == 2, result.output
    assert reg.QUARANTINED in result.output
    assert git(quarantined.remote, "rev-parse", DOLT_REF) == tip
    assert _database(quarantined, "check").snapshot().rows["milo"]["state"] == reg.QUARANTINED


@pytest.mark.parametrize("event", ["activate-spare", "migrate-to-own-spare"])
def test_given_a_quarantined_spare_of_this_host_when_taken_by_hand_then_it_refuses_as_quarantined(quarantined, event):
    tip = git(quarantined.remote, "rev-parse", DOLT_REF)

    def take() -> None:
        if event == "activate-spare":
            reg.reserve_hand_chosen(
                quarantined.database, "milo", _slot(), add=False, via="x", added_by="t", words=frozenset()
            )
        else:
            reg.reserve_for_migration(
                quarantined.database, _slot(), f"{REPO}-7", name="milo", max_length=None, words=frozenset()
            )

    with pytest.raises(reg.HandChosenRefusedError, match=reg.QUARANTINED):
        take()

    assert git(quarantined.remote, "rev-parse", DOLT_REF) == tip


def test_given_a_quarantined_spare_when_this_host_is_offline_then_no_offline_launch_takes_it(quarantined):
    database = quarantined.database
    reg.set_name_status(database, ["milo"], "approved", actor="owner", recorded_by="t")
    database.snapshot()
    quarantined.offline()

    with pytest.raises(reg.SparesExhaustedError):
        reg.take_spare(database, _slot(), reserved_names=frozenset())

    assert reg.read_spool() == {}


def test_given_the_inventory_of_an_upgraded_host_when_quarantines_are_reconciled_then_each_becomes_what_it_proves(
    old_fleet,
):
    spares = [reg.spare_row(name=token, host_alias="box", machine=HOST) for token in ("milo", "nora")]
    other = reg.spare_row(name="kurt", host_alias="box", machine=OTHER_HOST)
    captured = _inventory(old_fleet, extra=spares)
    assert (
        cli("import-names", "-q", str(captured), "-q", str(_inventory(old_fleet, OTHER_HOST, extra=[other]))).exit_code
        == 0
    )
    title = _slot().title_for("nora")
    activation = reg.activate_spare(
        spares[1], title=title, repo=REPO, repo_alias=REPO, label=None, client="claude-code", worktree=None
    )
    upgraded = _inventory(old_fleet, extra=spares, pending=[{**activation, "op": "activate"}])

    result = cli("reconcile-names", "-q", str(upgraded))

    assert result.exit_code == 0, result.output
    assert "reconciled as spares: milo" in result.output
    assert "reconciled as activations: nora" in result.output
    assert "still quarantined: kurt" in result.output
    after = _database(old_fleet).snapshot()
    assert after.rows["milo"] == spares[0]
    assert after.rows["nora"] == activation
    assert after.rows["kurt"]["state"] == reg.QUARANTINED
    assert after.meta["writes_enabled"] == "0"


def test_given_an_inventory_listing_pending_activations_by_file_name_when_reconciled_then_nothing_is_written(old_fleet):
    spare = reg.spare_row(name="milo", host_alias="box", machine=HOST)
    assert cli("import-names", "-q", str(_inventory(old_fleet, extra=[spare]))).exit_code == 0
    tip = git(old_fleet.remote, "rev-parse", DOLT_REF)

    result = cli("reconcile-names", "-q", str(_inventory(old_fleet, extra=[spare], pending=["milo.json"])))

    assert result.exit_code == 2
    assert "by name only" in result.output
    assert git(old_fleet.remote, "rev-parse", DOLT_REF) == tip


def test_given_a_quarantine_when_reconciled_as_a_dry_run_then_nothing_is_written_until_it_is_reconciled(old_fleet):
    spare = reg.spare_row(name="milo", host_alias="box", machine=HOST)
    inventory = _inventory(old_fleet, extra=[spare])
    assert cli("import-names", "-q", str(inventory)).exit_code == 0
    tip = git(old_fleet.remote, "rev-parse", DOLT_REF)

    dry = cli("reconcile-names", "-q", str(inventory), "-d")

    assert dry.exit_code == 0, dry.output
    assert "would reconcile as spares: milo" in dry.output
    assert git(old_fleet.remote, "rev-parse", DOLT_REF) == tip
    found = json.loads(cli("find-names", "-t", reg.QUARANTINED, "-j").stdout)
    assert [entry["name"] for entry in found] == ["milo"]

    real = cli("reconcile-names", "-q", str(inventory))

    assert real.exit_code == 0 and "reconciled as spares: milo" in real.output, real.output
    assert "would" not in real.output
    assert _database(old_fleet, "after").snapshot().rows["milo"] == spare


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


def test_given_the_old_branch_changed_after_the_freeze_when_imported_then_the_import_refuses(old_fleet):
    _freeze(old_fleet)
    old_fleet.registry.transact(lambda s: reg.Change({"README.md": b"a late commit\n"}, "late"))

    result = cli("import-names")

    assert result.exit_code == 2
    assert "changed after the freeze" in result.output
    assert _database(old_fleet).snapshot().rows == {}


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


def _flip_policy(fleet, to: str = "dolt") -> None:
    """Point the environment checkout's policy at the Dolt database, or back at the git tree."""
    from name_fleet import POLICY_TOML, dolt_policy

    (fleet.repo / reg.POLICY_MARKER).write_text(dolt_policy(POLICY_TOML) if to == "dolt" else POLICY_TOML)


@pytest.fixture
def imported(old_fleet):
    _freeze(old_fleet)
    assert cli("import-names").exit_code == 0
    return old_fleet


def test_given_a_schema_1_git_policy_when_writes_are_enabled_then_it_refuses_naming_the_policy(imported):
    tip = git(imported.remote, "rev-parse", DOLT_REF)

    result = cli("set-name-writes", "on")

    assert result.exit_code == 2
    assert "is not schema = 2 with registry_backend" in result.output
    assert "frozen tip" not in result.output
    assert git(imported.remote, "rev-parse", DOLT_REF) == tip
    assert _database(imported).snapshot().meta["writes_enabled"] == "0"


def test_given_the_old_ref_moved_from_its_frozen_tip_when_writes_are_enabled_then_it_refuses_naming_the_tip(imported):
    imported.registry.transact(lambda s: reg.Change({"README.md": b"a late commit\n"}, "late"))
    _flip_policy(imported)
    tip = git(imported.remote, "rev-parse", DOLT_REF)

    result = cli("set-name-writes", "on")

    assert result.exit_code == 2
    assert "not its frozen tip" in result.output and "schema = 2" not in result.output
    assert git(imported.remote, "rev-parse", DOLT_REF) == tip


def test_given_no_recorded_freeze_when_writes_are_enabled_then_it_refuses(old_fleet):
    assert cli("import-names").exit_code == 0
    _flip_policy(old_fleet)

    result = cli("set-name-writes", "on")

    assert result.exit_code == 2
    assert "records no frozen tip" in result.output
    assert _database(old_fleet).snapshot().meta["writes_enabled"] == "0"


def test_given_every_precondition_when_writes_are_turned_on_then_off_then_each_is_one_dolt_commit(imported):
    _flip_policy(imported)
    reader = _database(imported, "log")

    on = cli("set-name-writes", "on")
    again = cli("set-name-writes", "on")
    off = cli("set-name-writes", "off")

    assert on.exit_code == 0 and "Dolt writes on" in on.output, on.output
    assert again.exit_code == 0 and "already on" in again.output
    assert off.exit_code == 0 and "Dolt writes off" in off.output
    reader.snapshot()
    log = [row["message"] for row in reader.sql_rows("select message from dolt_log;\n")[0]]
    assert log[:2] == ["session-names: disable Dolt writes", "session-names: enable Dolt writes"]
    assert reader.snapshot().meta["writes_enabled"] == "0"


CUTOVER_ORACLE = """\
preapproved = ["ada", "bob"]
addition = ["zora"]
original_table = [{session = "myrepo-1", name = "kurt"}]
corrected_table = [{session = "myrepo-1", name = "nora"}]
superseded = "kurt"
replacement = "nora"
exclusions = []
answers = []
verdicts = []
"""


def _seed_cutover(fleet) -> None:
    from ai_cli import name_import

    (fleet.repo / name_import.ORACLE_PATH).write_text(CUTOVER_ORACLE)
    git(fleet.repo, "add", name_import.ORACLE_PATH)
    git(fleet.repo, "commit", "-q", "-m", "the owner-approved oracle")
    pinned = git(fleet.repo, "rev-parse", "HEAD")
    digest = name_import.oracle_digest_of(CUTOVER_ORACLE)
    (fleet.repo / name_import.CUTOVER_RECORD).write_text(f'oracle_commit = "{pinned}"\noracle_sha256 = "{digest}"\n')
    manifest = fleet.tmp / "seed.toml"
    manifest.write_text('revision = "seed-1"\nactor = "owner"\nreason = "approvals"\n' + CUTOVER_ORACLE)
    result = cli("seed-name-verdicts", "-f", str(manifest))
    assert result.exit_code == 0, result.output


@pytest.fixture
def validated(old_fleet):
    """A frozen tree with a session and a spare, imported with one cache-only quarantine, then seeded."""
    reg.reserve_hand_chosen(old_fleet.registry, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset())
    _spare(old_fleet, "dora")
    _freeze(old_fleet)
    inventory = _inventory(old_fleet, extra=[reg.spare_row(name="milo", host_alias="box", machine=HOST)])
    assert cli("import-names", "-q", str(inventory)).exit_code == 0
    _seed_cutover(old_fleet)
    old_fleet.inventory = inventory
    return old_fleet


def test_given_the_frozen_tree_the_attested_seed_and_the_quarantines_when_checked_in_cutover_mode_then_it_exits_0(
    validated,
):
    result = cli("check-names", "-c", "-j")

    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["problems"] == []
    counts = report["counts"]
    assert counts["frozen_held"] == {"session": 1, "spare": 1}
    assert counts["quarantined"] == ["milo"]
    assert counts["held"] == 3
    assert counts["seed_added"] == ["zora"] and counts["names"] == 14
    assert counts["approved"] == 3 and counts["scoped_verdicts"] == 1


@pytest.mark.parametrize("defect", ["extra-hold", "changed-row", "no-seed", "other-oracle"])
def test_given_a_database_that_differs_from_the_frozen_tree_or_seed_when_checked_in_cutover_mode_then_it_exits_1(
    old_fleet, defect
):
    reg.reserve_hand_chosen(old_fleet.registry, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset())
    _freeze(old_fleet)
    assert cli("import-names").exit_code == 0
    if defect != "no-seed":
        _seed_cutover(old_fleet)
    database = _database(old_fleet, "editor")
    if defect == "extra-hold":
        spare = reg.spare_row(name="nora", host_alias="box", machine=HOST)
        database.transact(lambda s: reg.Change({reg.row_path("nora"): reg.checked_row(spare)}, "extra"), exempt=True)
    elif defect == "changed-row":
        row = {**database.snapshot().rows["cleo"], "client": "codex"}
        database.transact(lambda s: reg.Change({reg.row_path("cleo"): reg.checked_row(row)}, "edit"), exempt=True)
    elif defect == "other-oracle":
        from ai_cli import name_import

        (old_fleet.repo / name_import.CUTOVER_RECORD).write_text('oracle_commit = "x"\noracle_sha256 = "y"\n')
    expected = {
        "extra-hold": "nora is held in the database, not at the frozen tip, and is not quarantined",
        "changed-row": "cleo differs from its row at the frozen tip",
        "no-seed": "no seed is recorded",
        "other-oracle": "not the pinned x y",
    }[defect]

    result = cli("check-names", "--cutover")

    assert result.exit_code == 1
    assert "the cutover check failed" in result.output and expected in result.output


@pytest.fixture
def flipped(imported):
    """A fleet past the enabling commit, with one new session written to Dolt after it."""
    _flip_policy(imported)
    assert cli("set-name-writes", "on").exit_code == 0
    database = _database(imported, "host")
    imported.after_flip = reg.reserve_hand_chosen(
        database, "nora", _slot(), add=False, via="x", added_by="t", words=frozenset()
    )
    imported.database = database
    return imported


def test_given_dolt_writes_still_on_when_rolled_back_then_it_refuses_and_recreates_nothing(flipped):
    frozen = git(flipped.remote, "rev-parse", REF)

    result = cli("rollback-names")

    assert result.exit_code == 2
    assert "set-name-writes off" in result.output
    assert git(flipped.remote, "rev-parse", REF) == frozen


def test_given_the_old_ref_moved_from_its_frozen_tip_when_rolled_back_then_both_paths_stay_disabled(flipped):
    assert cli("set-name-writes", "off").exit_code == 0
    flipped.registry.transact(lambda s: reg.Change({"README.md": b"a late commit\n"}, "late"))
    moved = git(flipped.remote, "rev-parse", REF)

    result = cli("rollback-names")

    assert result.exit_code == 2 and "not its frozen tip" in result.output
    assert git(flipped.remote, "rev-parse", REF) == moved
    assert "nora" not in flipped.registry.snapshot().rows
    _assert_both_refuse(flipped)


def test_given_a_hold_the_old_store_cannot_hold_when_rolled_back_then_it_stops_with_both_paths_disabled(flipped):
    spare = {**reg.spare_row(name="milo", host_alias="box", machine=HOST), "state": reg.QUARANTINED}
    flipped.database.transact(lambda s: reg.Change({reg.row_path("milo"): reg.checked_row(spare)}, "quarantine"))
    assert cli("set-name-writes", "off").exit_code == 0
    frozen = git(flipped.remote, "rev-parse", REF)

    result = cli("rollback-names")

    assert result.exit_code == 2
    assert "cannot hold milo (it is cutover-quarantined)" in result.output
    assert git(flipped.remote, "rev-parse", REF) == frozen
    _assert_both_refuse(flipped)


def _assert_both_refuse(fleet) -> None:
    with pytest.raises(reg.WriteRefusedError, match="writes turned off"):
        reg.reserve_hand_chosen(fleet.database, "iris", _slot(), add=False, via="x", added_by="t", words=frozenset())
    with pytest.raises(reg.PolicyUnknownError, match="update ai-cli-utils"):
        reg.reserve_hand_chosen(fleet.registry, "iris", _slot(), add=False, via="x", added_by="t", words=frozenset())


def test_given_post_flip_holds_and_the_policy_switched_back_when_rolled_back_then_the_old_store_allocates_with_each_hold(
    flipped,
):
    assert cli("set-name-writes", "off").exit_code == 0
    pre_freeze = _database(flipped, "meta").snapshot().meta["pre_freeze_tip"]
    _flip_policy(flipped, "git")
    exported = flipped.tmp / "exported.json"

    result = cli("rollback-names", "-o", str(exported))

    assert result.exit_code == 0 and "recreated: nora" in result.output, result.output
    assert "restored policy schema 1" in result.output
    written = json.loads(exported.read_text())
    assert [row["token"] for row in written["holds"]] == ["nora"] and written["restored_policy"] is True
    assert flipped.registry.snapshot().rows["nora"] == flipped.after_flip.row
    assert flipped.file(reg.GENERATION_JSON) == flipped.file(reg.GENERATION_JSON, at=pre_freeze)
    taken = reg.reserve_hand_chosen(
        flipped.registry, "iris", _slot(), add=False, via="x", added_by="t", words=frozenset()
    )

    assert taken.name == "iris"
    with pytest.raises(reg.WriteRefusedError, match="writes turned off"):
        reg.reserve_hand_chosen(flipped.database, "jude", _slot(), add=False, via="x", added_by="t", words=frozenset())
    listed = json.loads(cli("list-names", "-j").stdout)
    assert {"nora", "iris"} <= {row["token"] for row in listed}


def test_given_the_policy_still_on_dolt_when_rolled_back_then_both_stores_refuse_until_a_rerun_after_the_switch(
    flipped,
):
    assert cli("set-name-writes", "off").exit_code == 0

    first = cli("rollback-names")

    assert first.exit_code == 0 and "recreated: nora" in first.output, first.output
    assert "the old store stays frozen" in first.output and "restored policy" not in first.output
    assert json.loads(flipped.file(reg.GENERATION_JSON))["policy"]["schema"] == 2
    _assert_both_refuse(flipped)
    recreated = git(flipped.remote, "rev-parse", REF)

    _flip_policy(flipped, "git")
    rerun = cli("rollback-names")

    assert rerun.exit_code == 0, rerun.output
    assert "nothing to recreate" in rerun.output and "restored policy schema 1" in rerun.output
    assert git(flipped.remote, "rev-parse", f"{REF}^") == recreated
    assert flipped.changed() == {reg.GENERATION_JSON}
    taken = reg.reserve_hand_chosen(
        flipped.registry, "iris", _slot(), add=False, via="x", added_by="t", words=frozenset()
    )
    assert taken.name == "iris"
    moved = git(flipped.remote, "rev-parse", REF)

    again = cli("rollback-names")

    assert again.exit_code == 2 and "not its frozen tip" in again.output
    assert git(flipped.remote, "rev-parse", REF) == moved


def test_given_the_policy_switched_back_when_rolled_back_as_a_dry_run_then_neither_store_is_written(flipped):
    assert cli("set-name-writes", "off").exit_code == 0
    _flip_policy(flipped, "git")
    tips = (git(flipped.remote, "rev-parse", REF), git(flipped.remote, "rev-parse", DOLT_REF))
    exported = flipped.tmp / "exported.json"

    result = cli("rollback-names", "-d", "-o", str(exported))

    assert result.exit_code == 0, result.output
    assert "would recreate: nora" in result.output and "would restore policy schema 1" in result.output
    assert json.loads(exported.read_text())["restored_policy"] is True
    assert (git(flipped.remote, "rev-parse", REF), git(flipped.remote, "rev-parse", DOLT_REF)) == tips
    assert json.loads(flipped.file(reg.GENERATION_JSON))["policy"]["schema"] == 2
    assert "nora" not in flipped.registry.snapshot().rows


def _outcome(attempt) -> str:
    """``accepted``, or the refusal an allocation path gave."""
    try:
        attempt()
    except reg.RegistryError as exc:
        return str(exc)
    return "accepted"


def test_given_each_cutover_checkpoint_when_every_allocation_path_is_tried_then_none_accepts_until_dolt_is_enabled(
    old_fleet,
):
    _spare(old_fleet, "dora", machine=OTHER_HOST)
    old_host = old_fleet.other_machine("old-host")
    old_host.snapshot()
    cached = reg.take_spare(old_host, _slot(OTHER_HOST), reserved_names=frozenset())
    assert cached.offline and cached.name == "dora"
    old_host_db = _database(old_fleet, "old-host-db")
    new_host_db = _database(old_fleet, "new-host-db")

    def attempts() -> dict[str, str]:
        return {
            "old online write": _outcome(
                lambda: reg.reserve_hand_chosen(
                    old_fleet.registry, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset()
                )
            ),
            "old cached activation, old store": _outcome(lambda: reg.publish_spool(old_host, OTHER_HOST)),
            "old cached activation, Dolt": _outcome(lambda: reg.publish_spool(old_host_db, OTHER_HOST)),
            "new Dolt write": _outcome(
                lambda: reg.reserve_hand_chosen(
                    new_host_db, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset()
                )
            ),
        }

    def assert_none_accepts(checkpoint: str) -> None:
        tips = (git(old_fleet.remote, "rev-parse", REF), git(old_fleet.remote, "rev-parse", DOLT_REF))
        outcomes = attempts()
        assert "update ai-cli-utils" in outcomes.pop("old online write"), checkpoint
        assert "update ai-cli-utils" in outcomes.pop("old cached activation, old store"), checkpoint
        assert all("writes turned off" in why for why in outcomes.values()), (checkpoint, outcomes)
        assert (git(old_fleet.remote, "rev-parse", REF), git(old_fleet.remote, "rev-parse", DOLT_REF)) == tips
        assert "dora" in reg.read_spool(), checkpoint

    frozen = _freeze(old_fleet)
    assert_none_accepts("frozen")
    inventory = _inventory(
        old_fleet, OTHER_HOST, extra=[reg.spare_row(name="milo", host_alias="box", machine=OTHER_HOST)]
    )
    assert cli("import-names", "-q", str(inventory)).exit_code == 0
    assert_none_accepts("imported with quarantines")
    assert cli("reconcile-names", "-q", str(inventory)).exit_code == 0
    assert_none_accepts("quarantines reconciled")
    _flip_policy(old_fleet)
    assert_none_accepts("policy switched, writes still off")

    assert cli("set-name-writes", "on").exit_code == 0
    outcomes = attempts()

    assert "update ai-cli-utils" in outcomes["old online write"]
    assert "update ai-cli-utils" in outcomes["old cached activation, old store"]
    assert outcomes["old cached activation, Dolt"] == "accepted"
    assert outcomes["new Dolt write"] == "accepted"
    assert git(old_fleet.remote, "rev-parse", REF) == frozen
    after = _database(old_fleet, "after").snapshot()
    assert after.rows["dora"] == cached.row and after.rows["cleo"]["machine"] == HOST
    assert reg.read_spool() == {}


def test_given_a_rename_recorded_after_the_flip_when_rolled_back_then_the_old_store_lists_it(flipped):
    old_title = f"{REPO}-7"
    renamed = reg.reserve_for_migration(
        flipped.database, _slot(), old_title, name="iris", max_length=None, words=frozenset()
    )
    assert reg.complete_migration(flipped.database, old_title, HOST)
    assert cli("set-name-writes", "off").exit_code == 0
    _flip_policy(flipped, "git")

    result = cli("rollback-names")

    assert result.exit_code == 0, result.output
    assert f"recreated renames: {old_title}" in result.output
    listed = json.loads(cli("list-migrations", "-j").stdout)
    [record] = [record for record in listed if record["old_title"] == old_title]
    assert record["new_title"] == renamed.title and record["status"] == "complete"
    assert flipped.registry.snapshot().rows["iris"]["title"] == renamed.title
    taken = reg.reserve_hand_chosen(
        flipped.registry, "jude", _slot(), add=False, via="x", added_by="t", words=frozenset()
    )
    assert taken.name == "jude"


def test_given_a_post_flip_rename_the_old_store_cannot_keep_when_rolled_back_then_both_paths_stay_disabled(flipped):
    record = {**reg.migration_record(f"{REPO}-7", "/abs/myrepo-box-iris", HOST, "claude-code"), "status": "intent"}
    flipped.database.transact(
        lambda s: reg.Change({reg.migration_path(f"{REPO}-7"): reg.encode_json(record)}, "a malformed rename")
    )
    assert cli("set-name-writes", "off").exit_code == 0
    frozen = git(flipped.remote, "rev-parse", REF)

    result = cli("rollback-names")

    assert result.exit_code == 2
    assert f"the rename of {REPO}-7" in result.output and "not a relative name" in result.output
    assert git(flipped.remote, "rev-parse", REF) == frozen
    _assert_both_refuse(flipped)
