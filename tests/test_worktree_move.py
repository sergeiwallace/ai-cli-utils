"""``move_worktree`` refuses an existing destination instead of nesting the source inside it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ai_cli.worktree_move import move_worktree


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _registered(repo: Path) -> list[Path]:
    out = _git("worktree", "list", "--porcelain", cwd=repo)
    return [Path(line[len("worktree ") :]).resolve() for line in out.splitlines() if line.startswith("worktree ")]


@pytest.fixture
def worktree_repo(tmp_path):
    repo = tmp_path / "myproject"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("config", "user.email", "t@example.com", cwd=repo)
    _git("config", "user.name", "T", cwd=repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "init", cwd=repo)
    repo = repo.resolve()
    source = repo / ".worktrees" / "session-1"
    _git("worktree", "add", "-q", str(source), "-b", "wt-session-1", cwd=repo)
    return repo, source.resolve()


@pytest.mark.parametrize("dest_kind", ["empty-dir", "worktree", "file"])
def test_given_an_existing_destination_when_moving_a_worktree_then_it_refuses_without_nesting(worktree_repo, dest_kind):
    repo, source = worktree_repo
    dest = repo / ".worktrees" / "session-2"
    if dest_kind == "empty-dir":
        dest.mkdir(parents=True)
    elif dest_kind == "worktree":
        _git("worktree", "add", "-q", str(dest), "-b", "wt-session-2", cwd=repo)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("occupied\n", encoding="utf-8")

    moved, reason = move_worktree(repo, source, dest)

    assert not moved
    assert "already exists" in reason
    assert str(dest) in reason
    assert source.is_dir()
    assert not (dest / source.name).exists()
    registered = _registered(repo)
    assert source in registered
    assert (dest / source.name).resolve(strict=False) not in registered


def test_given_a_free_destination_when_moving_a_worktree_then_move_succeeds(worktree_repo):
    repo, source = worktree_repo
    dest = repo / ".worktrees" / "session-2"

    moved, reason = move_worktree(repo, source, dest)

    assert moved, reason
    assert not source.exists()
    assert dest.is_dir()
    assert dest.resolve() in _registered(repo)
