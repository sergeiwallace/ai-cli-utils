"""An issue update and its audit comment form one resumable migration part."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest
import test_session_migrate
from test_session_migrate import NEW, OLD, _assignees, _migrate, run_cli

from ai_cli import session_migrate as migration

slot = test_session_migrate.slot
stores = test_session_migrate.stores


@pytest.mark.parametrize("boundary", ["before comment", "after comment"])
def test_given_an_issue_updated_before_comment_completion_when_retried_then_exactly_one_comment_finishes(
    stores, monkeypatch, boundary
):
    real = migration._bd
    stopped = False

    def interrupt(store, *args):
        nonlocal stopped
        if args[:2] == ("comments", "add") and not stopped:
            stopped = True
            if boundary == "before comment":
                return subprocess.CompletedProcess([], 1, "", "temporary comment lock")
            real(store, *args)
            raise KeyboardInterrupt("comment already committed")
        return real(store, *args)

    with monkeypatch.context() as changes:
        changes.setattr(migration, "_bd", interrupt)
        code, out, err = _migrate(stores["repo"], "-y")
        assert code == 1, out + err
    code, out, err = _migrate(stores["repo"], "-y")
    assert code == 0, out + err
    data = json.loads(stores["db"].read_text())
    for issues in data["stores"].values():
        for issue in issues:
            if issue["id"] in {"TST-1", "TST-2", "WS-1"}:
                assert issue["comments"] == [f"Re-keyed from {OLD} to {NEW} by `ai migrate-session`."]
    before = stores["db"].read_text()
    assert _migrate(stores["repo"], "-y")[0] == 0
    assert stores["db"].read_text() == before
    assert _assignees(stores)["TST-5"] == "other-1"


def _rewrite_notes(stores, created_at: str) -> None:
    """Every re-key note rewritten into placeholder names, as a store-text scrub leaves it."""
    data = json.loads(stores["db"].read_text())
    for issues in data["stores"].values():
        for issue in issues:
            if issue.get("comments"):
                issue["comments"] = [
                    {"text": "Re-keyed from session-1 to session-2 by `ai migrate-session`.", "created_at": created_at}
                ]
    stores["db"].write_text(json.dumps(data))


@pytest.mark.parametrize(
    ("created_at", "state"),
    [("2999-01-01T00:00:00Z", "complete"), ("2000-01-01T00:00:00Z", "partial")],
)
def test_given_a_finished_migration_whose_notes_were_rewritten_when_status_all_replans_then_only_a_note_from_after_the_migration_counts(
    stores, created_at, state
):
    code, out, err = _migrate(stores["repo"], "-y")
    assert code == 0, out + err
    _rewrite_notes(stores, created_at)

    with (
        patch("ai_cli.session._tmux_session_names", return_value=[]),
        patch("ai_cli.config._get_projects_dir", return_value=stores["repo"].parent),
    ):
        code, out, err = run_cli(["ai", "migrate-session", "--status", "--all"])

    row = next(line.partition("migrate: ")[2] for line in out.splitlines() if f"{OLD} | {NEW} | " in line)
    assert row.split(" | ")[3] == state, out + err
    assert ("beads issue" in row) is (state == "partial"), row
