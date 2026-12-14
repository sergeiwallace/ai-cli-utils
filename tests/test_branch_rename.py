"""``rename_branch_anchored`` never renames a branch without a durable anchor at its tip."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ai_cli.branch_rename import recover_branch_anchored, rename_branch_anchored

ANCHOR = "refs/preserved/migrate-session/wt-session-1"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _ref(repo: Path, ref: str) -> str | None:
    res = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref], cwd=repo, capture_output=True, text=True, check=False
    )
    return res.stdout.strip() if res.returncode == 0 else None


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "myrepo"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "T", cwd=root)
    (root / "a.txt").write_text("a\n")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    _git("branch", "wt-session-1", cwd=root)
    _git("pack-refs", "--all", cwd=root)
    return root


def test_given_a_packed_branch_when_renamed_then_the_anchor_and_new_branch_hold_the_old_tip(repo):
    tip = _ref(repo, "refs/heads/wt-session-1")
    result = rename_branch_anchored(repo, "wt-session-1", "wt-session-2")
    assert result.ok, result.error
    assert _ref(repo, "refs/heads/wt-session-2") == tip
    assert _ref(repo, ANCHOR) == tip
    assert _ref(repo, "refs/heads/wt-session-1") is None


def test_given_a_dry_run_when_renamed_then_no_ref_changes(repo):
    before = _git("for-each-ref", cwd=repo)
    result = rename_branch_anchored(repo, "wt-session-1", "wt-session-2", dry_run=True)
    assert result.ok and result.tip
    assert _git("for-each-ref", cwd=repo) == before


def test_given_the_target_exists_when_renamed_then_nothing_is_written(repo):
    _git("branch", "wt-session-2", cwd=repo)
    result = rename_branch_anchored(repo, "wt-session-1", "wt-session-2")
    assert result.error == "branch wt-session-2 already exists"
    assert _ref(repo, ANCHOR) is None
    assert _ref(repo, "refs/heads/wt-session-1") is not None


def test_given_git_refuses_the_rename_when_renamed_then_stderr_is_quoted_and_the_anchor_remains(repo):
    _git("branch", "wt-session-2/child", cwd=repo)
    result = rename_branch_anchored(repo, "wt-session-1", "wt-session-2")
    assert result.error is not None and "git branch -m wt-session-1 wt-session-2 was refused:" in result.error
    assert "wt-session-2" in result.error.split("refused:", 1)[1]
    assert _ref(repo, ANCHOR) == _ref(repo, "refs/heads/wt-session-1")


def test_given_an_anchor_at_another_commit_when_renamed_then_it_is_kept_and_the_rename_refused(repo):
    _git("commit", "-q", "--allow-empty", "-m", "later", cwd=repo)
    later = _ref(repo, "HEAD")
    assert later is not None
    _git("update-ref", ANCHOR, later, cwd=repo)
    result = rename_branch_anchored(repo, "wt-session-1", "wt-session-2")
    assert result.error is not None and "already points at" in result.error
    assert _ref(repo, ANCHOR) == later
    assert _ref(repo, "refs/heads/wt-session-2") is None


@pytest.mark.parametrize("new_ahead", [False, True], ids=["same-commit", "new-ahead"])
def test_given_old_branch_is_ancestor_of_new_when_recovered_then_old_is_anchored_and_deleted(repo, new_ahead):
    old_tip = _ref(repo, "refs/heads/wt-session-1")
    assert old_tip is not None
    _git("branch", "wt-session-2", "wt-session-1", cwd=repo)
    if new_ahead:
        wt = repo / ".worktrees" / "session-2"
        _git("worktree", "add", "-q", str(wt), "wt-session-2", cwd=repo)
        (wt / "new.txt").write_text("new\n", encoding="utf-8")
        _git("add", "new.txt", cwd=wt)
        _git("commit", "-qm", "new ahead", cwd=wt)
    new_tip = _ref(repo, "refs/heads/wt-session-2")
    assert new_tip is not None

    before = _git("for-each-ref", cwd=repo)
    preview = recover_branch_anchored(repo, "wt-session-1", "wt-session-2", dry_run=True)
    assert preview.ok, preview.error
    assert _git("for-each-ref", cwd=repo) == before

    result = recover_branch_anchored(repo, "wt-session-1", "wt-session-2")
    assert result.ok, result.error
    assert _ref(repo, ANCHOR) == old_tip
    assert _ref(repo, "refs/heads/wt-session-1") is None
    assert _ref(repo, "refs/heads/wt-session-2") == new_tip


def test_given_new_branch_is_ancestor_of_old_and_worktree_is_on_old_when_recovered_then_old_moves_onto_new(repo):
    wt = repo / ".worktrees" / "session-2"
    _git("branch", "wt-session-2", "wt-session-1", cwd=repo)
    _git("worktree", "add", "-q", str(wt), "wt-session-1", cwd=repo)
    (wt / "old.txt").write_text("old\n", encoding="utf-8")
    _git("add", "old.txt", cwd=wt)
    _git("commit", "-qm", "old ahead", cwd=wt)
    old_tip = _ref(repo, "refs/heads/wt-session-1")
    assert old_tip is not None

    result = recover_branch_anchored(repo, "wt-session-1", "wt-session-2", worktree=wt)

    assert result.ok, result.error
    assert _ref(repo, ANCHOR) == old_tip
    assert _ref(repo, "refs/heads/wt-session-1") is None
    assert _ref(repo, "refs/heads/wt-session-2") == old_tip
    assert _git("symbolic-ref", "--short", "HEAD", cwd=wt) == "wt-session-2"


def test_given_new_branch_is_ancestor_of_old_and_worktree_is_cleanly_on_new_when_recovered_then_new_fast_forwards(repo):
    wt_old = repo / ".worktrees" / "tmp-old"
    _git("worktree", "add", "-q", str(wt_old), "wt-session-1", cwd=repo)
    _git("branch", "wt-session-2", "wt-session-1", cwd=repo)
    (wt_old / "ahead.txt").write_text("ahead\n", encoding="utf-8")
    _git("add", "ahead.txt", cwd=wt_old)
    _git("commit", "-qm", "old ahead", cwd=wt_old)
    old_tip = _ref(repo, "refs/heads/wt-session-1")
    assert old_tip is not None
    _git("worktree", "remove", str(wt_old), cwd=repo)

    wt_new = repo / ".worktrees" / "session-2"
    _git("worktree", "add", "-q", str(wt_new), "wt-session-2", cwd=repo)

    result = recover_branch_anchored(repo, "wt-session-1", "wt-session-2", worktree=wt_new)

    assert result.ok, result.error
    assert _ref(repo, ANCHOR) == old_tip
    assert _ref(repo, "refs/heads/wt-session-1") is None
    assert _ref(repo, "refs/heads/wt-session-2") == old_tip
    assert _git("symbolic-ref", "--short", "HEAD", cwd=wt_new) == "wt-session-2"
    assert (wt_new / "ahead.txt").read_text(encoding="utf-8") == "ahead\n"


def test_given_new_branch_is_ancestor_of_old_and_worktree_is_dirty_when_recovered_then_refused_without_changes(repo):
    wt_old = repo / ".worktrees" / "tmp-old"
    _git("worktree", "add", "-q", str(wt_old), "wt-session-1", cwd=repo)
    _git("branch", "wt-session-2", "wt-session-1", cwd=repo)
    (wt_old / "ahead.txt").write_text("ahead\n", encoding="utf-8")
    _git("add", "ahead.txt", cwd=wt_old)
    _git("commit", "-qm", "old ahead", cwd=wt_old)
    old_tip = _ref(repo, "refs/heads/wt-session-1")
    new_tip = _ref(repo, "refs/heads/wt-session-2")
    _git("worktree", "remove", str(wt_old), cwd=repo)

    wt_new = repo / ".worktrees" / "session-2"
    _git("worktree", "add", "-q", str(wt_new), "wt-session-2", cwd=repo)
    (wt_new / "a.txt").write_text("dirty\n", encoding="utf-8")

    for dry_run in (True, False):
        result = recover_branch_anchored(repo, "wt-session-1", "wt-session-2", worktree=wt_new, dry_run=dry_run)
        assert not result.ok
        assert result.error is not None and "uncommitted changes" in result.error
        assert _ref(repo, ANCHOR) is None
        assert _ref(repo, "refs/heads/wt-session-1") == old_tip
        assert _ref(repo, "refs/heads/wt-session-2") == new_tip
        assert (wt_new / "a.txt").read_text(encoding="utf-8") == "dirty\n"


def test_given_diverged_branches_when_recovered_then_refused_naming_both_tips(repo):
    wt = repo / ".worktrees" / "session-2"
    _git("branch", "wt-session-2", "wt-session-1", cwd=repo)
    _git("worktree", "add", "-q", str(wt), "wt-session-1", cwd=repo)
    (wt / "old.txt").write_text("old\n", encoding="utf-8")
    _git("add", "old.txt", cwd=wt)
    _git("commit", "-qm", "old commit", cwd=wt)
    old_tip = _ref(repo, "refs/heads/wt-session-1")
    _git("checkout", "-q", "wt-session-2", cwd=wt)
    (wt / "new.txt").write_text("new\n", encoding="utf-8")
    _git("add", "new.txt", cwd=wt)
    _git("commit", "-qm", "new commit", cwd=wt)
    new_tip = _ref(repo, "refs/heads/wt-session-2")
    assert old_tip is not None and new_tip is not None

    result = recover_branch_anchored(repo, "wt-session-1", "wt-session-2", worktree=wt)

    assert not result.ok
    assert result.error is not None
    assert old_tip in result.error
    assert new_tip in result.error
    assert _ref(repo, ANCHOR) is None
    assert _ref(repo, "refs/heads/wt-session-1") == old_tip
    assert _ref(repo, "refs/heads/wt-session-2") == new_tip
