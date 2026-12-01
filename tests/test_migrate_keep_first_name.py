"""Migrating a session whose host alias changed while its first name stays the same.

The live case: a host's alias changed from ``kgw`` to ``bmsw``, so the stopped session
``ai-cli-kgw-lana`` must become ``ai-cli-bmsw-lana``. The registry row ``lana`` is held
by OLD itself, so the migration re-titles that row and moves every artifact; it makes
no fresh reservation. Both spellings of the request were refused before: the
positional NEW by the suffix rule, ``--to-name lana`` as "held by" OLD.

Here the fixture slot is moved to ``myrepo-kgw-cleo`` with its row ``cleo``, and this
host's stem is ``myrepo-box``.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from name_fleet import HOST, git
from test_migrate_to_name import STEM, fleet, migrate  # noqa: F401  (fleet is a fixture)
from test_session_migrate import OLD, run_cli, slot  # noqa: F401  (slot is a fixture)

from ai_cli import name_registry as reg

OLD_TITLE = "myrepo-kgw-cleo"
NEW_TITLE = f"{STEM}-cleo"

pytestmark = pytest.mark.usefixtures("registry_backend")


def _row(title: str, host_alias: str) -> dict:
    return reg.session_row(
        name="cleo",
        title=title,
        repo="myrepo",
        repo_alias="myrepo",
        host_alias=host_alias,
        label=None,
        machine=HOST,
        client="claude-code",
        source="custom",
        tier=None,
        worktree=f".worktrees/{title}",
    )


def _write_row(names, row: dict) -> None:
    names.registry.transact(lambda s: reg.Change({reg.row_path("cleo"): reg.checked_row(row)}, "row (fixture)"))


@pytest.fixture
def renamed_host(fleet):  # noqa: F811
    """The slot as ``myrepo-kgw-cleo``, holding ``cleo`` under the host's former alias."""
    repo = fleet.slot["repo"]
    assert repo.name == "myrepo"
    with patch("ai_cli.config._get_projects_dir", return_value=fleet.projects):
        assert run_cli(["ai", "migrate-session", OLD, "myrepo-8", "-r", str(repo), "-y"])[0] == 0
    git(repo, "worktree", "move", str(repo / ".worktrees" / "myrepo-8"), str(repo / ".worktrees" / OLD_TITLE))
    row = _row(OLD_TITLE, "kgw")
    _write_row(fleet, row)
    fleet.old_row = row
    return fleet


def _assert_retitled(names, before_rows: dict) -> None:
    worktrees = names.slot["repo"] / ".worktrees"
    assert (worktrees / NEW_TITLE).is_dir()
    assert not (worktrees / OLD_TITLE).exists()
    rows = names.rows()
    assert set(rows) == set(before_rows), "a migration that keeps the first name reserves nothing new"
    row = rows["cleo"]
    assert row["title"] == NEW_TITLE
    assert row["host_alias"] == "box"
    assert row["worktree"] == f".worktrees/{NEW_TITLE}"
    assert row["state"] == "active"
    assert row["reserved_at"] == names.old_row["reserved_at"]
    record = json.loads(names.file(f"migrations/{OLD_TITLE}.json"))
    assert record["status"] == "complete" and record["new_title"] == NEW_TITLE


@pytest.mark.parametrize("request_args", [("--to-name", "cleo"), (NEW_TITLE,)], ids=["to-name", "positional-new"])
def test_given_a_session_holding_its_first_name_when_migrated_to_the_same_name_under_a_new_alias_then_its_row_is_retitled(
    renamed_host, request_args
):
    before_rows = renamed_host.rows()

    code, out, err = migrate(renamed_host, OLD_TITLE, *request_args)

    assert code == 0, out + err
    _assert_retitled(renamed_host, before_rows)


@pytest.mark.parametrize("request_args", [("--to-name", "cleo"), (NEW_TITLE,)], ids=["to-name", "positional-new"])
def test_given_a_session_holding_its_first_name_when_the_same_name_migration_dry_runs_then_it_plans_and_writes_nothing(
    renamed_host, request_args
):
    tip = renamed_host.tip()

    code, out, err = migrate(renamed_host, OLD_TITLE, *request_args, "--dry-run")

    assert code == 0, out + err
    assert NEW_TITLE in out + err
    assert renamed_host.tip() == tip
    assert (renamed_host.slot["repo"] / ".worktrees" / OLD_TITLE).is_dir()


def test_given_the_name_held_by_another_session_on_this_machine_when_migrated_to_it_then_it_is_refused(fleet):  # noqa: F811
    _write_row(fleet, _row("myrepo-zzz-cleo", "zzz"))
    tip = fleet.tip()

    code, out, err = migrate(fleet, OLD, "--to-name", "cleo")

    assert code != 0
    assert "held by myrepo-zzz-cleo" in out + err
    assert fleet.tip() == tip


def test_given_a_positional_new_with_another_first_name_when_migrated_then_the_suffix_rule_still_refuses(
    renamed_host,
):
    tip = renamed_host.tip()

    code, out, err = migrate(renamed_host, OLD_TITLE, f"{STEM}-dora")

    assert code != 0
    assert "use --to-name instead" in out + err
    assert renamed_host.tip() == tip


def test_given_a_retitled_row_when_its_rename_fails_and_is_released_then_the_old_row_is_restored(renamed_host):
    host_slot = reg.Slot(
        repo="myrepo", repo_alias="myrepo", host_alias="box", label=None, machine=HOST, client="claude-code"
    )
    assert host_slot.title_for("cleo") == NEW_TITLE

    reservation = reg.reserve_for_migration(
        renamed_host.registry, host_slot, OLD_TITLE, name="cleo", max_length=None, words=frozenset()
    )
    assert reservation.title == NEW_TITLE
    assert renamed_host.rows()["cleo"]["title"] == NEW_TITLE

    assert reservation.retitled_from == renamed_host.old_row
    with pytest.raises(reg.WriteRefusedError, match="never released"):
        reg.release_failed_migration(renamed_host.registry, OLD_TITLE, HOST)

    reg.release_failed_migration(renamed_host.registry, OLD_TITLE, HOST, retitled_from=reservation.retitled_from)

    assert renamed_host.rows()["cleo"] == renamed_host.old_row
    assert renamed_host.file(f"migrations/{OLD_TITLE}.json") is None
