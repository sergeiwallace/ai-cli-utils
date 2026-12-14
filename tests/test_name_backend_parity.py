"""Registry behaviours of T-1.4 that the git-tree suite pins, checked on both database registries."""

from __future__ import annotations

import json
import subprocess

import pytest
from click.testing import CliRunner
from name_fleet import HOST, NAMES, REPO, build_fleet, publish_list

from ai_cli import name_list
from ai_cli import name_registry as reg
from ai_cli.main import _cli_group

pytestmark = [pytest.mark.usefixtures("registry_backend"), pytest.mark.registry_backends("sqlite", "dolt")]


def _slot(label: str | None = None) -> reg.Slot:
    return reg.Slot(repo=REPO, repo_alias=REPO, host_alias="box", label=label, machine=HOST, client="claude-code")


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    fleet = build_fleet(tmp_path, monkeypatch)
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    return fleet


def test_given_a_label_whose_last_token_carries_digits_when_reserved_then_it_is_a_label_row_every_path_refuses(fleet):
    reservation = reg.reserve_label(fleet.registry, _slot(), "review-abc2")

    row = fleet.rows()["abc2"]
    assert row["kind"] == "label" and reservation.title == "myrepo-box-review-abc2"
    verdict, reason = reg.check_hand_chosen(fleet.registry.snapshot(), "abc2", _slot(), frozenset(), spool={})
    assert verdict == "held" and "abc2" in reason
    with pytest.raises(reg.HandChosenRefusedError, match="held"):
        reg.reserve_label(fleet.registry, _slot(), "other-abc2")


def test_given_a_label_whose_last_token_is_digits_only_when_reserved_then_it_refuses_writing_nothing(fleet):
    tip = fleet.tip()

    with pytest.raises(reg.WriteRefusedError):
        reg.reserve_label(fleet.registry, _slot(), "review-42")

    assert fleet.tip() == tip


@pytest.mark.parametrize("change", [{"schema": 3}, {"future_key": True}], ids=["schema", "key"])
def test_given_a_policy_snapshot_this_version_cannot_apply_when_allocating_then_it_refuses_to_update(fleet, change):
    policy = {**fleet.registry.snapshot().policy, **change}
    publish_list(fleet.registry, list(NAMES), policy, "newer")
    tip = fleet.tip()

    with pytest.raises(reg.PolicyUnknownError, match="update ai-cli-utils"):
        reg.reserve_picked(fleet.registry, _slot(), words=frozenset())

    assert fleet.tip() == tip


@pytest.mark.parametrize("field", ["worktree", "repo", "title"])
def test_given_a_row_holding_an_absolute_path_when_written_then_the_database_registry_refuses_it(fleet, field):
    row = reg.session_row(
        name="cleo",
        title="myrepo-box-cleo",
        repo=REPO,
        repo_alias=REPO,
        host_alias="box",
        label=None,
        machine=HOST,
        client="claude-code",
        source="picked",
        tier=None,
        worktree=".worktrees/myrepo-box-cleo",
    )
    row[field] = "/home/user/projects/myrepo"
    tip = fleet.tip()

    with pytest.raises(reg.WriteRefusedError, match="absolute path"):
        fleet.registry.transact(lambda s: reg.Change({reg.row_path("cleo"): reg.encode_json(row)}, "absolute"))

    assert fleet.tip() == tip


@pytest.mark.registry_backends("dolt")  # a local SQLite registry has no remote to lose
def test_given_the_registry_unavailable_when_known_names_are_read_then_the_shipped_seed_comes_back_offline(
    fleet, monkeypatch
):
    reg.reserve_hand_chosen(fleet.registry, "cleo", _slot(), add=False, via="x", added_by="t", words=frozenset())
    fleet.offline()
    real_run = subprocess.run
    network: list[list[str]] = []

    def run(command, *args, **kwargs):
        if isinstance(command, list) and command[:2] in (["dolt", "fetch"], ["dolt", "push"], ["dolt", "clone"]):
            network.append(command)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    known = reg.known_names(fleet.registry)

    assert set(name_list.read_names(name_list.DATA_DIR / name_list.NAMES_FILE)) <= known
    assert "cleo" in known
    assert network == []


def test_given_an_over_limit_row_when_names_are_checked_then_it_reports_it_and_exits_1(fleet):
    row = reg.session_row(
        name="hannah",
        title="myrepo-box-hannah",
        repo=REPO,
        repo_alias=REPO,
        host_alias="box",
        label=None,
        machine=HOST,
        client="claude-code",
        source="custom",
        tier=None,
        worktree=None,
    )
    fleet.registry.transact(lambda s: reg.Change({reg.row_path("hannah"): reg.checked_row(row)}, "long (fixture)"))

    result = CliRunner().invoke(_cli_group, ["check-names", "-j"])

    assert result.exit_code == 1, result.output
    report = json.loads(result.output.strip().splitlines()[-1])
    assert [held["token"] for held in report["over_limit"]] == ["hannah"]


def test_given_an_unreadable_registry_when_names_are_checked_then_it_exits_3(fleet, monkeypatch):
    def unreadable(self, *, fetch=True):
        raise reg.RegistryError("the database cannot be read")

    monkeypatch.setattr(type(fleet.registry), "snapshot", unreadable)

    result = CliRunner().invoke(_cli_group, ["check-names"])

    assert result.exit_code == 3
    assert "the over-limit check did not run" in result.output


# --- sync-names: regenerate only from a newer policy (T-1.4) ------------------------------------

REGENERATED = ["ada", "eve", "ida", "otto"]


@pytest.fixture
def generated(monkeypatch):
    """``name_list.generate`` without downloads: the decision under test is when it runs, not what it fetches."""
    calls: list[dict] = []

    def generate(policy, *, fetch=None, policy_commit=None, policy_committed_at=None):
        calls.append(policy)
        record = {
            "schema": 1,
            "policy": policy,
            "policy_digest": name_list.policy_digest(policy),
            "policy_commit": policy_commit,
            "count": len(REGENERATED),
            "generated_at": "2026-01-01T00:00:00Z",
        }
        return name_list.Generation(names=list(REGENERATED), record=record)

    monkeypatch.setattr(name_list, "generate", generate)
    return calls


def _commit_policy(repo, transform) -> str:
    from name_fleet import git

    path = repo / reg.POLICY_MARKER
    path.write_text(transform(path.read_text()))
    git(repo, "commit", "-qam", "policy change")
    git(repo, "push", "-q", "origin", "HEAD:main")
    return git(repo, "rev-parse", "HEAD")


@pytest.mark.registry_backends("dolt")  # a local registry has no policy revision; see the SQLite case below
def test_given_a_newer_policy_revision_when_syncing_then_one_commit_republishes_only_the_list_and_its_record(
    fleet, generated
):
    commit = _commit_policy(fleet.repo, lambda text: text.replace("pick_floor = 10", "pick_floor = 9"))

    result = reg.sync_names(fleet.registry, local_policy=reg.local_policy(fleet.registry))

    assert result.published and result.state == "local-newer"
    assert fleet.changed(fleet.history()[0]) == {reg.NAMES_TXT, reg.GENERATION_JSON}
    after = fleet.snapshot()
    assert after.generation["policy_commit"] == commit
    assert set(REGENERATED) <= set(after.names)


@pytest.mark.registry_backends("dolt")
def test_given_the_same_or_an_older_policy_revision_when_syncing_then_the_registry_is_unchanged(fleet, generated):
    tip = fleet.tip()
    same = reg.sync_names(fleet.registry, local_policy=reg.local_policy(fleet.registry))
    assert not same.published and same.state == "same"
    assert fleet.tip() == tip
    from name_fleet import clone, registry_for

    ahead = clone(fleet.remote, fleet.tmp / "ahead")
    commit = _commit_policy(ahead, lambda text: text.replace("pick_floor = 10", "pick_floor = 8"))
    publish_list(
        registry_for(ahead, path=fleet.tmp / "ahead.dolt"), list(NAMES), reg.local_policy(fleet.registry), commit
    )
    tip = fleet.tip()

    older = reg.sync_names(fleet.registry, local_policy=reg.local_policy(fleet.registry))

    assert not older.published and older.state == "local-older"
    assert fleet.tip() == tip
    assert generated == []


@pytest.mark.registry_backends("sqlite")
def test_given_a_local_policy_when_synced_twice_then_only_the_first_regenerates(fleet, generated):
    first = reg.sync_names(fleet.registry, local_policy=reg.local_policy(fleet.registry))
    tip = fleet.tip()

    second = reg.sync_names(fleet.registry, local_policy=reg.local_policy(fleet.registry))

    assert first.published and len(generated) == 1
    assert not second.published
    assert fleet.tip() == tip


# --- a cutover-quarantined spare ----------------------------------------------------------------


def _quarantine(fleet, token: str) -> None:
    """Hold ``token`` as a quarantined spare, as the cutover import writes it; no client path writes one."""
    import sqlite3

    from ai_cli import name_dolt
    from ai_cli import name_schema as schema

    db = schema.hold_to_db(reg.spare_row(name=token, host_alias="box", machine=HOST), f"{HOST}:cutover:import")
    db["state"] = reg.QUARANTINED
    columns = ", ".join(db)
    if fleet.backend == "sqlite":
        connection = sqlite3.connect(fleet.registry.path, isolation_level=None)
        connection.execute(f"insert into holds ({columns}) values ({', '.join('?' for _ in db)})", tuple(db.values()))
        connection.close()
        return
    writer = fleet.other_machine("cutover")
    writer.snapshot()
    values = ", ".join(name_dolt.literal(value) for value in db.values())
    writer.dolt("sql", "-q", f"insert into holds ({columns}) values ({values}); call dolt_commit('-Am', 'quarantine')")
    writer.dolt("push", "origin", "main")


def test_given_a_quarantined_spare_over_the_limits_when_reconciled_then_it_stays_held(fleet):
    _quarantine(fleet, "lola")
    policy = json.loads(json.dumps(fleet.registry.snapshot().policy))
    policy["limits"]["max_name_length"] = 3
    publish_list(fleet.registry, ["ada", "bob", "cyd"], policy, "narrowed")

    report = reg.reconcile(fleet.registry, HOST, projects_root=fleet.projects, adapters={}, host_alias="box")

    assert "lola" not in report.spares_released
    row = fleet.rows()["lola"]
    assert row["kind"] == "spare" and row["state"] == reg.QUARANTINED


OLD_TITLE = f"{REPO}-3"


def _reserve_rename(fleet, name: str) -> reg.Reservation:
    return reg.reserve_for_migration(
        fleet.registry, _slot(), OLD_TITLE, name=name, max_length=None, words=frozenset(), reserved_names=frozenset()
    )


def test_given_a_rename_reserved_when_completed_then_its_record_goes_from_intent_to_complete(fleet):
    reservation = _reserve_rename(fleet, "cleo")
    intent = fleet.registry.snapshot().migrations[OLD_TITLE]

    wrote = reg.complete_migration(fleet.registry, OLD_TITLE, HOST)

    after = fleet.registry.snapshot()
    record = after.migrations[OLD_TITLE]
    assert intent["status"] == "intent" and intent["new_title"] == reservation.title
    assert wrote and record["status"] == "complete" and record["completed_at"]
    assert after.rows["cleo"]["state"] == "active"
    assert not reg.complete_migration(fleet.registry, OLD_TITLE, HOST)


def test_given_a_rename_held_incomplete_when_completed_then_its_recovery_is_cleared_and_the_row_active(fleet):
    reservation = _reserve_rename(fleet, "cleo")
    survivors = [{"kind": "worktree", "identifier": f".worktrees/{reservation.title}"}]
    reg.mark_migration_incomplete(fleet.registry, OLD_TITLE, HOST, survivors)
    held = fleet.registry.snapshot().rows["cleo"]

    reg.complete_migration(fleet.registry, OLD_TITLE, HOST)

    row = fleet.registry.snapshot().rows["cleo"]
    assert held["state"] == "migration-incomplete" and held["recovery"] == survivors
    assert row["state"] == "active" and row["recovery"] is None


def test_given_a_failed_rename_when_released_then_its_record_and_row_are_gone(fleet):
    _reserve_rename(fleet, "cleo")

    reg.release_failed_migration(fleet.registry, OLD_TITLE, HOST)

    after = fleet.registry.snapshot()
    assert OLD_TITLE not in after.migrations
    assert "cleo" not in after.rows


@pytest.mark.registry_backends("dolt")
def test_given_the_remote_gone_when_the_registry_is_read_then_it_is_unreachable_naming_the_ref(fleet):
    """Dolt only: a local SQLite registry has no remote to fetch from."""
    fleet.offline()

    with pytest.raises(reg.RegistryUnreachableError, match="could not fetch refs/dolt/session-names"):
        fleet.registry.snapshot()
