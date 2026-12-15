"""Migrating sessions to human names (T-3.8).

The migration runs for real on the migrate suite's ``slot`` fixture, a registered
``.worktrees/myrepo-3`` carrying every artifact a rename moves, against a bare-remote
name registry.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from name_fleet import FLOW_BACKEND, HOST, OTHER_HOST, build_fleet, git
from test_session_auto_migrate import _launch
from test_session_migrate import NEW, OLD, run_cli, slot, stores  # noqa: F401  (slot and stores are fixtures)

from ai_cli import main, session_migrate_cli
from ai_cli import name_registry as reg

STEM = "myrepo-box"  # the legacy slot myrepo-3 predates the host alias in names

pytestmark = [pytest.mark.usefixtures("registry_backend"), FLOW_BACKEND]


@pytest.fixture
def fleet(tmp_path, monkeypatch, slot):  # noqa: F811
    (tmp_path / "fleet").mkdir()
    fleet = build_fleet(tmp_path / "fleet", monkeypatch)
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    monkeypatch.setattr("ai_cli.session_migrate_cli._migration_stem", lambda repo_root: STEM)
    monkeypatch.setattr("ai_cli.session_naming.resolve_host_alias", lambda: "box")
    fleet.slot = slot
    return fleet


def migrate(fleet, *args):
    with patch("ai_cli.config._get_projects_dir", return_value=fleet.projects):
        return run_cli(["ai", "migrate-session", *args, "-r", str(fleet.slot["repo"]), "-y"])


@pytest.mark.registry_backends("git", "sqlite")
@pytest.mark.parametrize("refusal", ["held", "unknown", "word", "destination", "live"])
def test_given_a_refused_target_when_migration_dry_runs_then_real_refusal_is_reported(fleet, monkeypatch, refusal):
    """Git and SQLite: a dry run reads a local SQLite registry without creating it, a fleet registry without fetching."""
    candidate = "cleo"
    monkeypatch.setattr(reg, "common_words", lambda policy: frozenset({"cleo"}) if refusal == "word" else frozenset())
    if refusal == "held":
        row = reg.spare_row(name=candidate, host_alias="two", machine=OTHER_HOST)
        fleet.registry.transact(lambda snapshot: reg.Change({reg.row_path(candidate): reg.checked_row(row)}, "fixture"))
    elif refusal == "unknown":
        candidate = "zzzz"
    elif refusal == "destination":
        (fleet.slot["repo"] / ".worktrees" / f"{STEM}-{candidate}").mkdir()
    elif refusal == "live":
        monkeypatch.setattr("ai_cli.session._tmux_session_names", lambda: [f"c-{OLD}"])
    tip = fleet.tip()

    code, out, err = migrate(fleet, OLD, "--to-name", candidate, "--dry-run")

    assert code != 0, f"dry run accepted {refusal}: {out}{err}"
    expected = {
        "held": "held",
        "unknown": "name database",
        "word": "English dictionary word",
        "destination": "already exists",
        "live": "still hosts",
    }
    assert expected[refusal] in out + err
    assert fleet.tip() == tip
    assert fleet.slot["wt"].is_dir()


def test_given_a_stopped_session_when_migrated_to_a_chosen_name_then_the_reserving_commit_carries_the_intent(fleet):
    code, out, err = migrate(fleet, OLD, "--to-name", "cleo")

    assert code == 0, out + err
    new = f"{STEM}-cleo"
    assert (fleet.slot["repo"] / ".worktrees" / new).is_dir()
    record = json.loads(fleet.file(f"migrations/{OLD}.json"))
    assert record["status"] == "complete" and record["new_title"] == new
    history = fleet.history()
    reserving = next(commit for commit in history if "names/cleo.json" in fleet.changed(commit))
    assert f"migrations/{OLD}.json" in fleet.changed(reserving)
    assert json.loads(fleet.file(f"migrations/{OLD}.json", at=reserving))["status"] == "intent"
    assert fleet.rows()["cleo"]["source"] == "migrated"


def test_given_a_refusal_check_failing_when_migrated_to_a_name_then_nothing_is_reserved(fleet):
    (fleet.slot["repo"] / ".worktrees" / f"{STEM}-cleo").mkdir()
    before = fleet.tip()

    code, _out, err = migrate(fleet, OLD, "--to-name", "cleo")

    assert code != 0
    assert fleet.tip() == before


def test_given_no_name_when_migrated_then_the_shortest_free_name_is_picked(fleet):
    code, out, err = migrate(fleet, OLD, "--to-name")

    assert code == 0, out + err
    [token] = [t for t, row in fleet.rows().items() if row.get("source") == "migrated"]
    assert len(token) == 3


def test_given_a_migrated_integer_slot_when_requested_again_then_it_launches_the_renamed_slot(fleet):
    code, out, err = migrate(fleet, OLD, NEW)
    assert code == 0, out + err
    code, out, err = migrate(fleet, NEW, "--to-name")
    assert code == 0, out + err
    title = json.loads(fleet.file(f"migrations/{NEW}.json"))["new_title"]
    previous_slot = fleet.slot["repo"] / ".worktrees" / NEW
    assert not previous_slot.exists()

    code, out, err, launched = _launch(fleet.slot, NEW)

    assert code == 0, out + err
    assert [item["ai_name"] for item in launched] == [title]
    assert not previous_slot.exists()

    code, out, err, launched = _launch(fleet.slot, OLD)

    assert code == 0, out + err
    assert [item["ai_name"] for item in launched] == [title]

    with patch("ai_cli.config._get_projects_dir", return_value=fleet.slot["repo"].parent):
        code, out, err = run_cli(
            [
                "ai",
                "internal",
                "allocate-session-name",
                "c",
                "myrepo",
                NEW,
                "--project",
                "myrepo",
            ]
        )
    assert code == 0, out + err
    allocated = json.loads(out)
    assert allocated == {"session_id": f"c-r-{title}", "ai_name": title}

    code, out, err, launched = _launch(fleet.slot, allocated["session_id"], remote=True)

    assert code == 0, out + err
    assert [item["ai_name"] for item in launched] == [title]
    assert not previous_slot.exists()


def test_given_slot_one_has_migrated_when_a_new_session_launches_then_it_takes_a_first_name_not_an_index(
    fleet, monkeypatch
):
    retired = f"{STEM}-1"
    code, out, err = migrate(fleet, OLD, retired)
    assert code == 0, out + err
    code, out, err = migrate(fleet, retired, "--to-name")
    assert code == 0, out + err
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")

    code, out, err, launched = _launch(fleet.slot, "")

    assert code == 0, out + err
    [ai_name] = [item["ai_name"] for item in launched]
    assert ai_name.startswith(f"{STEM}-") and not ai_name.rsplit("-", 1)[-1].isdigit()
    assert not (fleet.slot["repo"] / ".worktrees" / retired).exists()


def test_given_names_off_and_slot_one_migrated_when_a_new_session_launches_then_it_refuses_creating_nothing(fleet):
    retired = f"{STEM}-1"
    code, out, err = migrate(fleet, OLD, retired)
    assert code == 0, out + err

    code, out, err, launched = _launch(fleet.slot, "")

    assert code == 2
    assert "environment AI_CLI_SESSION_NAMES" in out + err
    assert launched == []


@pytest.mark.parametrize("bound", ["2", "5"])
def test_given_a_max_length_outside_the_limits_when_migrated_then_it_exits_two_before_anything(fleet, bound):
    before = fleet.tip()

    code, out, err = migrate(fleet, OLD, "--to-name", "--max-length", bound)

    assert code == 2
    assert bound in out + err and "3 to 4 letters" in out + err
    assert fleet.tip() == before


def test_given_a_max_length_inside_the_limits_when_migrated_then_the_name_is_no_longer(tmp_path, monkeypatch, slot):  # noqa: F811
    (tmp_path / "fleet").mkdir()
    fleet = build_fleet(tmp_path / "fleet", monkeypatch, names=["bert", "cleo", "dora"])
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    monkeypatch.setattr("ai_cli.session_migrate_cli._migration_stem", lambda repo_root: STEM)
    fleet.slot = slot

    code, out, err = migrate(fleet, OLD, "--to-name", "--max-length", "3")

    assert code != 0
    assert "no free session name" in out + err or "no approved session name is free" in out + err


def test_given_the_rename_failing_with_nothing_left_when_migrated_then_the_row_and_intent_are_released(
    fleet, monkeypatch
):
    real = session_migrate_cli._migrate_session_for_names

    def fail_before_writing(repo_root, old, new, **kwargs):
        if not kwargs.get("dry_run"):
            raise RuntimeError("simulated failure before the first write")
        return real(repo_root, old, new, **kwargs)

    monkeypatch.setattr(session_migrate_cli, "_migrate_session_for_names", fail_before_writing)

    code, out, err = migrate(fleet, OLD, "--to-name", "cleo")

    assert code != 0
    assert "was released" in out + err
    assert "cleo" not in fleet.rows()
    assert fleet.file(f"migrations/{OLD}.json") is None


def test_given_the_rename_failing_half_way_when_migrated_then_the_row_is_held_incomplete_and_a_rerun_resumes(
    fleet, monkeypatch
):
    real = session_migrate_cli._migrate_session_for_names
    calls = {"n": 0}

    def fail_after_moving(repo_root, old, new, **kwargs):
        if kwargs.get("dry_run"):
            return real(repo_root, old, new, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            git(repo_root, "worktree", "move", str(repo_root / ".worktrees" / old), str(repo_root / ".worktrees" / new))
            raise RuntimeError("simulated failure after the worktree moved")
        return real(repo_root, old, new, **kwargs)

    monkeypatch.setattr(session_migrate_cli, "_migrate_session_for_names", fail_after_moving)

    code, out, err = migrate(fleet, OLD, "--to-name", "cleo")

    assert code != 0
    row = fleet.rows()["cleo"]
    assert row["state"] == "migration-incomplete"
    assert any(item["kind"] == "worktree" for item in row["recovery"])
    assert json.loads(fleet.file(f"migrations/{OLD}.json"))["status"] == "intent"
    release = CliRunner().invoke(main._cli_group, ["release-name", "cleo"])
    assert release.exit_code == 2

    code, out, err = migrate(fleet, OLD, "--to-name", "cleo")

    assert code == 0, out + err
    assert fleet.rows()["cleo"]["state"] == "active"
    assert json.loads(fleet.file(f"migrations/{OLD}.json"))["status"] == "complete"


def test_given_an_intent_whose_rename_finished_when_reconciled_then_it_completes_once(fleet, monkeypatch):
    real = session_migrate_cli._complete_migration_for_names
    monkeypatch.setattr(
        session_migrate_cli,
        "_complete_migration_for_names",
        lambda *a, **k: (_ for _ in ()).throw(reg.RegistryContendedError("simulated")),
    )
    code, _out, _err = migrate(fleet, OLD, "--to-name", "cleo")
    assert code != 0
    monkeypatch.setattr(session_migrate_cli, "_complete_migration_for_names", real)

    first = CliRunner().invoke(main._cli_group, ["reconcile-names"])
    tip = fleet.tip()
    second = CliRunner().invoke(main._cli_group, ["reconcile-names"])

    assert first.exit_code == 0, first.output
    assert json.loads(fleet.file(f"migrations/{OLD}.json"))["status"] == "complete"
    assert second.exit_code == 0
    assert fleet.tip() == tip


def test_given_an_integer_new_name_when_migrated_then_it_behaves_as_before(fleet):
    before = fleet.tip()

    code, out, err = migrate(fleet, OLD, "myrepo-7")

    assert code == 0, out + err
    assert (fleet.slot["repo"] / ".worktrees" / "myrepo-7").is_dir()
    assert fleet.tip() == before


def test_given_a_human_new_name_without_to_name_when_migrated_then_it_is_refused(fleet):
    code, out, err = migrate(fleet, OLD, f"{STEM}-cleo")

    assert code != 0
    assert "--to-name" in out + err


def test_given_the_host_sweep_without_yes_when_run_then_it_lists_every_index_named_session_and_writes_nothing(fleet):

    before = fleet.tip()
    with patch("ai_cli.config._get_projects_dir", return_value=fleet.projects):
        code, out, err = run_cli(["ai", "migrate-session", "--all", "--to-names", "-r", str(fleet.slot["repo"])])

    assert code == 0, out + err
    assert OLD in out
    assert "stopped" in out
    assert fleet.tip() == before


def sweep(fleet, *flags):

    with patch("ai_cli.config._get_projects_dir", return_value=fleet.projects):
        return run_cli(["ai", "migrate-session", "--all", "--to-names", "-r", str(fleet.slot["repo"]), *flags])


def test_given_the_host_sweep_with_yes_when_one_session_runs_then_the_stopped_one_migrates_and_it_exits_non_zero(
    fleet, monkeypatch
):
    repo = fleet.slot["repo"]
    git(repo, "worktree", "add", "-q", str(repo / ".worktrees" / "myrepo-4"), "-b", "wt-myrepo-4")
    monkeypatch.setattr("ai_cli.session._tmux_session_names", lambda: ["c-myrepo-4"])

    code, out, err = sweep(fleet, "-y")

    assert code == 1
    assert "myrepo-4 is running" in out + err
    assert not (repo / ".worktrees" / OLD).exists()
    assert any(row.get("source") == "migrated" for row in fleet.rows().values())


def test_given_a_session_whose_worktree_is_gone_when_swept_then_its_transcript_is_retitled_and_no_worktree_is_made(
    fleet, monkeypatch
):
    import shutil

    from ai_cli.cc_migrate import cc_project_dir

    repo = fleet.slot["repo"]
    gone = repo / ".worktrees" / "myrepo-5"
    project = cc_project_dir(gone, fleet.slot["claude"])
    project.mkdir(parents=True)
    transcript = project / "55555555-0000-4000-8000-000000000005.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "cwd": str(gone), "sessionId": "keep-me"})
        + "\n"
        + json.dumps({"type": "custom-title", "customTitle": "myrepo-5", "sessionId": "keep-me"})
        + "\n"
        + json.dumps({"type": "agent-name", "agentName": "myrepo-5", "sessionId": "keep-me"})
        + "\n"
    )
    shutil.rmtree(repo / ".worktrees" / OLD, ignore_errors=True)
    git(repo, "worktree", "prune")

    code, out, err = sweep(fleet, "-y")

    assert code == 0, out + err
    records = [json.loads(line) for line in transcript.read_text().splitlines()]
    [row] = [row for row in fleet.rows().values() if row.get("title") == records[1]["customTitle"]]
    assert row["source"] == "migrated"
    assert records[2]["agentName"] == row["title"]
    assert row["worktree"] is None
    assert not gone.exists()
    assert not (repo / ".worktrees" / row["title"]).exists()
    assert all(record["sessionId"] == "keep-me" for record in records)


def test_given_an_unreadable_client_record_when_swept_then_it_exits_non_zero_naming_the_record(fleet):
    from pathlib import Path

    bad = Path.home() / ".codex" / "sessions" / "2026" / "10" / "23" / "rollout-2026-10-23T00-00-00-bad.jsonl"
    bad.parent.mkdir(parents=True)
    bad.write_text("not json\n")

    code, out, err = sweep(fleet)

    assert code == 1
    assert str(bad) in out + err


def test_given_a_human_named_session_over_the_limit_when_swept_over_limit_then_it_gets_an_in_limit_name_and_the_old_row_goes(
    fleet, monkeypatch
):

    repo = fleet.slot["repo"]
    long_title = f"{STEM}-rebecca"
    with patch("ai_cli.config._get_projects_dir", return_value=fleet.projects):
        assert run_cli(["ai", "migrate-session", OLD, "myrepo-8", "-r", str(repo), "-y"])[0] == 0
    row = reg.session_row(
        name="rebecca",
        title=long_title,
        repo=repo.name,
        repo_alias="myrepo",
        host_alias="box",
        label=None,
        machine=HOST,
        client="claude-code",
        source="custom",
        tier=None,
        worktree=f".worktrees/{long_title}",
    )
    fleet.registry.transact(lambda s: reg.Change({reg.row_path("rebecca"): reg.checked_row(row)}, "row (fixture)"))
    with patch("ai_cli.config._get_projects_dir", return_value=fleet.projects):
        assert (
            run_cli(["ai", "migrate-session", "myrepo-8", long_title, "-r", str(repo), "-y"])[0] != 0
        )  # a hand-typed human name is refused
    git(repo, "worktree", "move", str(repo / ".worktrees" / "myrepo-8"), str(repo / ".worktrees" / long_title))

    listed = CliRunner().invoke(main._cli_group, ["check-names", "-j"])
    over = {item["title"] for item in json.loads(listed.output.strip().splitlines()[-1])["over_limit"]}

    code, out, err = sweep(fleet, "--over-limit")
    assert code == 0, out + err
    assert over == {long_title}
    assert long_title in out

    code, out, err = sweep(fleet, "--over-limit", "-y")

    assert code == 0, out + err
    rows = fleet.rows()
    assert "rebecca" not in rows
    [renamed] = [r for r in rows.values() if r.get("source") == "migrated"]
    assert len(renamed["token"]) <= 4


def test_given_an_intent_with_every_artifact_still_under_the_old_title_when_reconciled_then_nothing_changes(fleet):
    record = reg.migration_record(OLD, f"{STEM}-cleo", HOST, "claude-code")
    row = reg.session_row(
        name="cleo",
        title=f"{STEM}-cleo",
        repo=fleet.slot["repo"].name,
        repo_alias="myrepo",
        host_alias="box",
        label=None,
        machine=HOST,
        client="claude-code",
        source="migrated",
        tier=None,
        worktree=f".worktrees/{STEM}-cleo",
    )
    fleet.registry.transact(
        lambda s: reg.Change(
            {reg.row_path("cleo"): reg.checked_row(row), reg.migration_path(OLD): reg.encode_json(record)},
            "intent (fixture)",
        )
    )

    with patch("ai_cli.name_commands._projects_root", return_value=fleet.slot["repo"].parent):
        result = CliRunner().invoke(main._cli_group, ["reconcile-names"])

    assert result.exit_code == 0, result.output
    assert json.loads(fleet.file(f"migrations/{OLD}.json")) == record
    assert fleet.rows()["cleo"] == row
    check = CliRunner().invoke(main._cli_group, ["check-names"])
    assert check.exit_code == 0


def test_given_an_intent_with_artifacts_under_both_titles_when_reconciled_then_the_row_is_held_incomplete(fleet):
    repo = fleet.slot["repo"]
    git(repo, "worktree", "add", "-q", str(repo / ".worktrees" / f"{STEM}-cleo"), "-b", f"wt-{STEM}-cleo")
    record = reg.migration_record(OLD, f"{STEM}-cleo", HOST, "claude-code")
    row = reg.session_row(
        name="cleo",
        title=f"{STEM}-cleo",
        repo=repo.name,
        repo_alias="myrepo",
        host_alias="box",
        label=None,
        machine=HOST,
        client="claude-code",
        source="migrated",
        tier=None,
        worktree=f".worktrees/{STEM}-cleo",
    )
    fleet.registry.transact(
        lambda s: reg.Change(
            {reg.row_path("cleo"): reg.checked_row(row), reg.migration_path(OLD): reg.encode_json(record)},
            "intent (fixture)",
        )
    )

    with patch("ai_cli.name_commands._projects_root", return_value=repo.parent):
        result = CliRunner().invoke(main._cli_group, ["reconcile-names"])

    assert result.exit_code == 0, result.output
    assert fleet.rows()["cleo"]["state"] == "migration-incomplete"
    assert json.loads(fleet.file(f"migrations/{OLD}.json"))["status"] == "intent"


@pytest.mark.registry_backends("git", "sqlite")
def test_given_a_session_adopted_with_a_name_when_adopted_then_the_name_is_reserved_and_index_adoption_is_unchanged(
    fleet, tmp_path
):
    """Git and SQLite: the adoption plan reads a local SQLite registry without creating it, a fleet registry without fetching."""

    from ai_cli.cc_migrate import cc_project_dir

    repo = fleet.slot["repo"]
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    project = cc_project_dir(repo, fleet.slot["claude"])
    project.mkdir(parents=True, exist_ok=True)
    (project / "66666666-0000-4000-8000-000000000006.jsonl").write_text(
        json.dumps({"type": "user", "cwd": str(repo)})
        + "\n"
        + json.dumps({"type": "custom-title", "customTitle": "myrepo-9"})
        + "\n"
    )

    with patch("ai_cli.config._get_projects_dir", return_value=fleet.projects):
        code, out, err = run_cli(["ai", "adopt-session", "myrepo-9", "-r", str(repo), "-m", "dora", "-y"])

    assert code == 0, out + err
    assert fleet.rows()["dora"]["title"] == f"{STEM}-dora"
    assert (repo / ".worktrees" / f"{STEM}-dora").is_dir()


@pytest.fixture
def unpublished(tmp_path, monkeypatch, slot):  # noqa: F811
    (tmp_path / "fleet").mkdir()
    fleet = build_fleet(tmp_path / "fleet", monkeypatch, publish=False)
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    monkeypatch.setattr("ai_cli.session_migrate_cli._migration_stem", lambda repo_root: STEM)
    monkeypatch.setattr("ai_cli.session_naming.resolve_host_alias", lambda: "box")
    fleet.slot = slot
    return fleet


def _registry_refs(fleet) -> tuple[str, str]:
    return (
        git(fleet.remote, "for-each-ref", "--format=%(refname) %(objectname)"),
        git(fleet.repo, "for-each-ref", "--format=%(refname) %(objectname)"),
    )


@pytest.mark.registry_backends("git", "dolt")  # a local registry is seeded on first open
def test_given_no_published_generation_when_the_host_sweep_dry_runs_then_it_plans_from_the_shipped_list(
    unpublished,
):
    before = _registry_refs(unpublished)

    code, out, err = sweep(unpublished, "-n")

    assert code == 0, out + err
    assert OLD in out
    assert "shipped" in out and "`ai sync-names`" in out
    assert _registry_refs(unpublished) == before


@pytest.mark.registry_backends("git", "dolt")  # a local registry is seeded on first open
def test_given_no_published_generation_when_one_session_dry_runs_to_a_name_then_a_shipped_name_is_planned(
    unpublished,
):
    from ai_cli import name_list

    shipped = set(name_list.read_names(name_list.DATA_DIR / name_list.NAMES_FILE))
    before = _registry_refs(unpublished)

    code, out, err = migrate(unpublished, OLD, "--to-name", "-n")

    assert code == 0, out + err
    planned = out.split(f"would become {STEM}-", 1)[1].split(";", 1)[0]
    assert planned in shipped
    assert "shipped" in out and "`ai sync-names`" in out
    assert _registry_refs(unpublished) == before
    assert (unpublished.slot["repo"] / ".worktrees" / OLD).is_dir()


@pytest.mark.registry_backends("git", "dolt")  # a local registry is seeded on first open
@pytest.mark.parametrize("args", [("--to-name",), ("--all", "--to-names")])
def test_given_no_published_generation_when_migrated_for_real_then_it_refuses_naming_sync_names(unpublished, args):
    before = _registry_refs(unpublished)

    if args[0] == "--all":
        code, out, err = sweep(unpublished, "-y")
    else:
        code, out, err = migrate(unpublished, OLD, *args)

    assert code == (2 if args[0] == "--to-name" else 1)
    assert "no available/generation.json; run `ai sync-names` to publish one" in out + err
    assert _registry_refs(unpublished) == before
    assert (unpublished.slot["repo"] / ".worktrees" / OLD).is_dir()


def test_given_a_migration_incomplete_hold_when_a_clean_failure_release_is_asked_then_it_refuses_keeping_it(fleet):
    named = reg.Slot(
        repo="myrepo", repo_alias="myrepo", host_alias="box", label=None, machine=HOST, client="claude-code"
    )
    reservation = reg.reserve_for_migration(fleet.registry, named, OLD, name="cleo", max_length=None, words=frozenset())
    survivors = [{"kind": "worktree", "identifier": f".worktrees/{reservation.title}"}]
    reg.mark_migration_incomplete(fleet.registry, OLD, HOST, survivors)
    tip = fleet.tip()

    with pytest.raises(reg.WriteRefusedError, match="migration-incomplete"):
        reg.release_failed_migration(fleet.registry, OLD, HOST)

    assert fleet.tip() == tip
    row = fleet.rows()["cleo"]
    assert row["state"] == "migration-incomplete" and row["recovery"] == survivors
    assert json.loads(fleet.file(f"migrations/{OLD}.json"))["status"] == "intent"


class _Killed(BaseException):
    """The process dying at a durable boundary: no ``except Exception`` handler sees it."""


@pytest.mark.parametrize("boundary", ["intent-committed", "between-artifact-moves", "rename-finished"])
def test_given_a_migration_killed_at_a_durable_boundary_when_run_again_then_it_reaches_the_completed_rows(
    fleet, monkeypatch, boundary
):
    killed: list[str] = []
    if boundary == "between-artifact-moves":
        import shutil

        real_move = shutil.move
        moved: list[str] = []

        def die_between_moves(source, dest, *args, **kwargs):
            # One of the session's own artifacts has moved; the process dies before the next.
            if not killed and OLD in str(source):
                if moved:
                    killed.append(boundary)
                    raise _Killed
                moved.append(str(source))
            return real_move(source, dest, *args, **kwargs)

        monkeypatch.setattr(shutil, "move", die_between_moves)
    else:
        seam = "_migrate_session_for_names" if boundary == "intent-committed" else "_complete_migration_for_names"
        real = getattr(session_migrate_cli, seam)

        def die_once(*args, **kwargs):
            if not killed and not kwargs.get("dry_run"):
                killed.append(boundary)
                raise _Killed
            return real(*args, **kwargs)

        monkeypatch.setattr(session_migrate_cli, seam, die_once)
    with pytest.raises(_Killed):
        migrate(fleet, OLD, "--to-name", "cleo")
    assert killed == [boundary]
    assert json.loads(fleet.file(f"migrations/{OLD}.json"))["status"] == "intent"
    assert fleet.rows()["cleo"]["state"] == "active"

    code, out, err = migrate(fleet, OLD, "--to-name", "cleo")

    assert code == 0, out + err
    assert killed == [boundary]
    assert json.loads(fleet.file(f"migrations/{OLD}.json"))["status"] == "complete"
    row = fleet.rows()["cleo"]
    assert row["state"] == "active" and row["recovery"] is None and row["title"] == f"{STEM}-cleo"
    assert (fleet.slot["repo"] / ".worktrees" / f"{STEM}-cleo").is_dir()
    tip = fleet.tip()
    assert migrate(fleet, OLD, "--to-name", "cleo")[0] == 0
    assert fleet.tip() == tip  # a third identical run changes nothing


NEW_STEM = "myrepo-new"


def _named_then_host_alias_changed(fleet, monkeypatch) -> str:
    """Migrate OLD to the name cleo, then change the host alias from box to new; returns the session's title."""
    code, out, err = migrate(fleet, OLD, "--to-name", "cleo")
    assert code == 0, out + err
    monkeypatch.setattr("ai_cli.session_migrate_cli._migration_stem", lambda repo_root: NEW_STEM)
    monkeypatch.setattr("ai_cli.session_naming.resolve_host_alias", lambda: "new")
    return f"{STEM}-cleo"


def test_given_a_host_alias_change_when_a_session_migrates_to_its_own_name_then_it_keeps_the_one_row(
    fleet, monkeypatch
):
    titled = _named_then_host_alias_changed(fleet, monkeypatch)
    before = fleet.rows()["cleo"]
    start = fleet.tip()
    commits_before = len(fleet.history())

    dry = migrate(fleet, titled, "--to-name", "cleo", "--dry-run")
    assert dry[0] == 0, dry[1] + dry[2]
    assert f"would become {NEW_STEM}-cleo" in dry[1] + dry[2]
    assert fleet.tip() == start

    code, out, err = migrate(fleet, titled, "--to-name", "cleo")

    assert code == 0, out + err
    new = f"{NEW_STEM}-cleo"
    assert (fleet.slot["repo"] / ".worktrees" / new).is_dir()
    assert not (fleet.slot["repo"] / ".worktrees" / titled).exists()
    assert json.loads(fleet.file(f"migrations/{titled}.json"))["status"] == "complete"
    rows = fleet.rows()
    assert rows["cleo"]["title"] == new and rows["cleo"]["state"] == "active"
    assert rows["cleo"]["host_alias"] == "new" and rows["cleo"]["reserved_at"] == before["reserved_at"]
    assert [row["token"] for row in rows.values() if row.get("title") in (titled, new)] == ["cleo"]
    history = fleet.history()
    since = history[: len(history) - commits_before]
    assert since, "the rename wrote no registry commit"
    for commit in since:
        assert fleet.rows_at(commit)["cleo"]["title"] in (titled, new), f"cleo was freed at {commit}"


def test_given_a_host_alias_change_when_the_own_name_rename_fails_with_nothing_left_then_the_old_row_is_restored(
    fleet, monkeypatch
):
    titled = _named_then_host_alias_changed(fleet, monkeypatch)
    before = fleet.rows()["cleo"]
    real = session_migrate_cli._migrate_session_for_names

    def fail_before_writing(repo_root, old, new, **kwargs):
        if not kwargs.get("dry_run"):
            raise RuntimeError("simulated failure before the first write")
        return real(repo_root, old, new, **kwargs)

    monkeypatch.setattr(session_migrate_cli, "_migrate_session_for_names", fail_before_writing)

    code, out, err = migrate(fleet, titled, "--to-name", "cleo")

    assert code != 0
    assert f"cleo stays held by {titled}" in out + err
    assert fleet.rows()["cleo"] == before
    assert fleet.file(f"migrations/{titled}.json") is None


@pytest.mark.parametrize("holder", ["another-session-here", "same-title-other-machine"])
def test_given_a_name_held_by_another_holder_when_a_session_migrates_to_it_then_it_is_refused_as_held(
    fleet, monkeypatch, holder
):
    titled = _named_then_host_alias_changed(fleet, monkeypatch)
    session = "myrepo-9" if holder == "another-session-here" else titled
    if holder == "same-title-other-machine":
        row = {**fleet.rows()["cleo"], "machine": OTHER_HOST}
        fleet.registry.transact(lambda s: reg.Change({reg.row_path("cleo"): reg.checked_row(row)}, "row (fixture)"))
    tip = fleet.tip()

    code, out, err = migrate(fleet, session, "--to-name", "cleo", "--dry-run")

    assert code != 0
    assert "cleo is held by" in out + err
    assert fleet.tip() == tip


def test_given_a_first_named_session_when_migrated_to_a_new_label_with_the_same_name_then_name_chief_and_beads_follow(
    fleet,
    stores,  # noqa: F811
):
    """A chief whose label changed (``firstmate`` to ``fm``) keeps its first name, its registration and its issues."""
    from test_session_migrate import _seed_chief

    repo = fleet.slot["repo"]
    labelled, old, new = f"{STEM}-firstmate-3", f"{STEM}-firstmate-ada", f"{STEM}-fm-ada"
    assert migrate(fleet, OLD, labelled)[0] == 0
    code, out, err = migrate(fleet, labelled, "--to-name", "ada")
    assert code == 0, out + err
    assert (repo / ".worktrees" / old).is_dir()
    chief = _seed_chief(name=old)

    code, out, err = migrate(fleet, old, new)

    assert code == 0, out + err
    assert (repo / ".worktrees" / new / "uncommitted.txt").read_text(encoding="utf-8") == "work in progress\n"
    assert not (repo / ".worktrees" / old).exists()
    row = fleet.rows()["ada"]
    assert (row["title"], row["label"]) == (new, "fm")
    registration = json.loads(chief["registration"].read_text(encoding="utf-8"))
    assert (registration["native_agent_name"], registration["tmux_target"]) == (new, f"c-r-{new}")
    registry = json.loads(chief["registry"].read_text(encoding="utf-8"))
    assert registry["firstmate_session"] == f"{new}@host"
    assignees = {i["id"]: i["assignee"] for s in json.loads(stores["db"].read_text())["stores"].values() for i in s}
    assert (assignees["TST-1"], assignees["TST-2"]) == (new, new)


def test_given_a_first_named_session_when_migrated_to_another_first_name_by_hand_then_it_is_still_refused(fleet):
    repo = fleet.slot["repo"]
    assert migrate(fleet, OLD, f"{STEM}-firstmate-3")[0] == 0
    assert migrate(fleet, f"{STEM}-firstmate-3", "--to-name", "ada")[0] == 0

    code, out, err = migrate(fleet, f"{STEM}-firstmate-ada", f"{STEM}-fm-cleo")

    assert code != 0
    assert "--to-name" in out + err
    assert (repo / ".worktrees" / f"{STEM}-firstmate-ada").is_dir()
