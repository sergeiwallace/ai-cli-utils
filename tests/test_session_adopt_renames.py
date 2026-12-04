"""``ai adopt-session`` carries what ``ai migrate-session`` re-keys when an adoption retitles.

A retitling adoption renames the session, so the three name-keyed parts migrate-session
moves must follow it too: the Beads issues assigned to the old title, the old title's agent
worktrees and branches, and the held items (the ``migrate-session.d/`` hooks plus the
held-output replay files). A part the adoption cannot finish is named with the exact
command that finishes it, and the run exits 1.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import test_session_adopt
import test_session_migrate_hooks
from conftest import run_cli
from test_session_adopt import UUID, _add_worktree
from test_session_migrate import _FAKE_BD

from ai_cli.cc_migrate import cc_project_dir
from ai_cli.session_migrate_status import command_line

world = test_session_adopt.world
existing_worktree = test_session_adopt.existing_worktree
cli_world = test_session_adopt.cli_world
hooks = test_session_migrate_hooks.hooks

OLD, NEW = "myrepo-tst-2", "myrepo-tst-4"
RETITLE = ["ai", "adopt-session", OLD, "-c", "retitle", "-I", "4"]


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def adoption(cli_world, hooks, tmp_path, monkeypatch):
    """A retitling adoption whose old title holds an issue, an agent worktree and held items."""
    repo = cli_world["repo"]
    _add_worktree(repo, NEW)
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: repo.parent)

    (repo / ".beads").mkdir()
    fake = tmp_path / "fakebd"
    fake.mkdir()
    script = fake / "bd"
    script.write_text(_FAKE_BD, encoding="utf-8")
    db = fake / "db.json"
    issues = [
        {"id": "TST-1", "status": "in_progress", "assignee": OLD},
        {"id": "TST-2", "status": "open", "assignee": "other-1"},
    ]
    db.write_text(json.dumps({"stores": {str(repo): issues}, "fail": {}}), encoding="utf-8")
    monkeypatch.setenv("FAKE_BD_DB", str(db))
    monkeypatch.setenv("FAKE_BD_LOG", str(fake / "calls.jsonl"))
    monkeypatch.setattr("ai_cli.session_migrate.BD_COMMAND", (sys.executable, str(script)))

    leaf = repo / ".worktrees" / f"{OLD}-agents" / "leaf-a"
    _git("worktree", "add", "-q", str(leaf), "-b", f"wt/{OLD}/leaf-a", cwd=repo)

    hooks("10-held", "held")
    memory = cli_world["src_dir"] / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    (memory / f".held-output-{OLD}-01-reply.md").write_text("held reply\n", encoding="utf-8")
    return {**cli_world, "db": db, "leaf": leaf, "hooks": hooks}


def _assignees(adoption) -> dict[str, str]:
    data = json.loads(adoption["db"].read_text(encoding="utf-8"))
    return {i["id"]: i["assignee"] for store in data["stores"].values() for i in store}


def _branches(repo: Path) -> list[str]:
    return _git("for-each-ref", "--format=%(refname:short)", "refs/heads/wt/", cwd=repo).split()


def test_given_a_retitling_adoption_when_applied_then_issues_agent_worktrees_and_held_items_follow_the_new_title(
    adoption,
):
    repo = adoption["repo"]

    code, out, err = run_cli([*RETITLE, "-y"])

    assert code == 0, out + err
    held = _assignees(adoption)
    assert (held["TST-1"], held["TST-2"]) == (NEW, "other-1")
    assert f"beads issue: TST-1 [{OLD}] ({repo}) -> {NEW}" in out

    moved = repo / ".worktrees" / f"{NEW}-agents" / "leaf-a"
    assert moved.is_dir() and not adoption["leaf"].exists()
    assert not (repo / ".worktrees" / f"{OLD}-agents").exists()
    assert _branches(repo) == [f"wt/{NEW}/leaf-a"]
    assert f"agent worktree: {adoption['leaf']} -> {moved}" in out

    live = [c["args"] for c in adoption["hooks"].calls() if "--dry-run" not in c["args"]]
    assert live == [["--old", OLD, "--new", NEW]]
    dest_memory = cc_project_dir(repo / ".worktrees" / NEW, adoption["home"]) / "memory"
    assert (dest_memory / f".held-output-{NEW}-01-reply.md").read_text(encoding="utf-8") == "held reply\n"
    assert not (dest_memory / f".held-output-{OLD}-01-reply.md").exists()
    assert not (adoption["src_dir"] / "memory" / f".held-output-{OLD}-01-reply.md").exists()


def test_given_a_retitling_adoption_when_dry_run_then_each_rename_is_listed_and_nothing_changes(adoption):
    repo = adoption["repo"]

    code, out, err = run_cli([*RETITLE, "-n"])

    assert code == 0, out + err
    assert f"beads issue: TST-1 [{OLD}] ({repo}) -> {NEW}" in out
    assert f"agent worktree: {adoption['leaf']} -> {repo / '.worktrees' / f'{NEW}-agents' / 'leaf-a'}" in out
    assert "held output: " in out
    assert _assignees(adoption)["TST-1"] == OLD
    assert adoption["leaf"].is_dir() and _branches(repo) == [f"wt/{OLD}/leaf-a"]
    assert (adoption["src_dir"] / "memory" / f".held-output-{OLD}-01-reply.md").exists()
    assert (adoption["src_dir"] / f"{UUID}.jsonl").exists()


def test_given_an_unreadable_beads_store_when_adopting_then_it_prints_the_bd_commands_that_finish_it(adoption):
    repo = adoption["repo"]
    data = json.loads(adoption["db"].read_text(encoding="utf-8"))
    data["fail"][str(repo)] = "error"
    adoption["db"].write_text(json.dumps(data), encoding="utf-8")

    code, out, err = run_cli([*RETITLE, "-y"])

    assert code == 1, out + err
    assert f"beads store {repo} FAILED to read" in err
    assert f"bd list --assignee {OLD} --all" in err
    assert f"bd update ID --assignee {NEW} --if-assignee {OLD}" in err
    assert (repo / ".worktrees" / f"{NEW}-agents" / "leaf-a").is_dir(), "the other parts still ran"


def test_given_an_agent_worktree_a_live_process_holds_when_adopting_then_it_stays_and_the_printed_commands_move_it(
    adoption,
):
    repo, leaf = adoption["repo"], adoption["leaf"]
    test_session_adopt._mark_live(adoption, os.getpid(), "other-session-1", leaf)

    code, out, err = run_cli([*RETITLE, "-y"])

    assert code == 1, out + err
    assert leaf.is_dir() and _branches(repo) == [f"wt/{OLD}/leaf-a"]
    assert _assignees(adoption)["TST-1"] == NEW, "the other parts still ran"
    dest = repo / ".worktrees" / f"{NEW}-agents" / "leaf-a"
    commands = [
        ["git", "-C", str(repo), "worktree", "move", str(leaf), str(dest)],
        ["git", "-C", str(repo), "branch", "-m", f"wt/{OLD}/leaf-a", f"wt/{NEW}/leaf-a"],
    ]
    assert f"pid {os.getpid()} works in it" in err
    for command in commands:
        assert f"`{command_line(command)}`" in err, err

    for command in commands:
        ran = subprocess.run(command, capture_output=True, text=True, check=False)
        assert ran.returncode == 0, ran.stderr
    assert dest.is_dir() and _branches(repo) == [f"wt/{NEW}/leaf-a"]


def test_given_a_held_hook_that_fails_when_adopting_then_it_prints_the_hook_command_that_finishes_it(adoption):
    script = adoption["hooks"]("10-held", "held", fail="live")

    code, out, err = run_cli([*RETITLE, "-y"])

    assert code == 1, out + err
    assert "hook held" in err and "FAILED (exit 3)" in err
    assert f"{script} --old {OLD} --new {NEW}" in err
    assert "re-run the same migrate-session command" not in err


def test_given_a_host_without_bd_when_adopting_then_the_beads_step_is_an_info_line_and_the_adoption_succeeds(
    adoption, monkeypatch
):
    repo = adoption["repo"]
    monkeypatch.setattr("ai_cli.session_migrate.BD_COMMAND", ("bd-not-installed-here",))

    code, out, err = run_cli([*RETITLE, "-y"])

    assert code == 0, out + err
    assert f"beads store: {repo} (not read: bd-not-installed-here is not installed on this host" in out, out
    assert f"bd update ID --assignee {NEW} --if-assignee {OLD}" in out
    assert "FAILED" not in err and "beads" not in err
    assert _assignees(adoption)["TST-1"] == OLD
    assert (repo / ".worktrees" / f"{NEW}-agents" / "leaf-a").is_dir(), "the other parts still ran"
