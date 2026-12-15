"""Retiring a session home that survived a rename nested inside the new home's directory."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import run_cli

from ai_cli.canonical_worktrees import register_canonical_worktree

OLD = "myrepo-3"
NEW = "myrepo-4"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def nested(tmp_path):
    """A repository whose old session home is a registered worktree nested under the new home."""
    origin = tmp_path / "origin.git"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    repo = tmp_path / "myrepo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("config", "user.email", "t@example.com", cwd=repo)
    _git("config", "user.name", "T", cwd=repo)
    _git("config", "maintenance.auto", "false", cwd=repo)
    _git("config", "gc.auto", "0", cwd=repo)
    (repo / "README.md").write_text("hi\n")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "init", cwd=repo)
    _git("remote", "add", "origin", str(origin), cwd=repo)
    _git("push", "-q", "origin", "main", cwd=repo)
    _git("fetch", "-q", "origin", cwd=repo)
    repo = repo.resolve()
    new_home = repo / ".worktrees" / NEW
    _git("worktree", "add", "-q", "--no-track", str(new_home), "-b", f"wt-{NEW}", "origin/main", cwd=repo)
    old_home = new_home / OLD
    _git("worktree", "add", "-q", "--no-track", str(old_home), "-b", f"wt-{OLD}", "origin/main", cwd=repo)
    register_canonical_worktree(old_home, engine="c", session_name=f"c-{OLD}")
    return {"repo": repo, "old_home": old_home}


def _retire(repo: Path, *flags: str):
    with patch("ai_cli.session._tmux_session_names", return_value=[]):
        return run_cli(["ai", "retire-session", OLD, "-r", str(repo), *flags])


def test_given_a_home_nested_under_the_new_home_when_dry_run_then_the_plan_names_its_path(nested):
    code, out, err = _retire(nested["repo"], "-n")

    assert code == 0, out + err
    assert str(nested["old_home"]) in out + err
    assert nested["old_home"].exists()


def test_given_a_home_nested_under_the_new_home_when_retired_then_it_is_removed(nested):
    code, out, err = _retire(nested["repo"], "-y")

    assert code == 0, out + err
    assert not nested["old_home"].exists()
    assert f"wt-{OLD}" not in _git("branch", "--list", cwd=nested["repo"]) or "refs/preserved" in _git(
        "for-each-ref", cwd=nested["repo"]
    )


def test_given_two_nested_homes_of_the_same_name_when_retiring_then_it_is_refused(nested):
    other = nested["repo"] / ".worktrees" / "myrepo-5" / OLD
    _git("worktree", "add", "-q", "--no-track", str(other), "-b", "wt-other", "origin/main", cwd=nested["repo"])

    code, _out, err = _retire(nested["repo"], "-y")

    assert code == 1
    assert "more than one worktree" in err
