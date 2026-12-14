"""Regression tests for worktree git sync resilience on detached HEAD and non-branch states."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import launch_logging, output
from ai_cli.git_repair import operation_in_progress, sync_worktree_branch
from ai_cli.session_launch import launch as session_launch

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _make_remote_and_clone(tmp_path: Path) -> tuple[Path, Path, Path]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", "--no-local", str(remote), str(seed)], check=True)
    _git(seed, "config", "user.email", "user@example.com")
    _git(seed, "config", "user.name", "Test User")
    _git(seed, "checkout", "-q", "-b", "main")
    (seed / "base.txt").write_text("base\n", encoding="utf-8")
    _git(seed, "add", "base.txt")
    _git(seed, "commit", "-q", "-m", "initial commit")
    _git(seed, "push", "-q", "-u", "origin", "main")
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")

    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", "--no-local", str(remote), str(local)], check=True)
    _git(local, "config", "user.email", "user@example.com")
    _git(local, "config", "user.name", "Test User")
    return remote, seed, local


def test_given_clean_detached_head_matching_expected_branch_when_syncing_then_reattaches_and_syncs(tmp_path):
    _, seed, local = _make_remote_and_clone(tmp_path)
    _git(local, "checkout", "-q", "--track", "-b", "wt-myproject-1", "origin/main")
    _git(local, "checkout", "-q", "--detach", "HEAD")

    (seed / "upstream.txt").write_text("from main\n", encoding="utf-8")
    _git(seed, "add", "upstream.txt")
    _git(seed, "commit", "-q", "-m", "advance main")
    _git(seed, "push", "-q", "origin", "main")
    new_main = _git(seed, "rev-parse", "HEAD").stdout.strip()

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert sync.process.returncode == 0
    assert sync.stranded is None
    assert _git(local, "symbolic-ref", "--short", "HEAD").stdout.strip() == "wt-myproject-1"
    assert _git(local, "rev-parse", "HEAD").stdout.strip() == new_main
    assert "reattached detached HEAD" in sync.summary


def test_given_detached_head_with_uncommitted_changes_when_syncing_then_skips_without_discarding(tmp_path):
    _, _, local = _make_remote_and_clone(tmp_path)
    _git(local, "checkout", "-q", "--track", "-b", "wt-myproject-1", "origin/main")
    _git(local, "checkout", "-q", "--detach", "HEAD")
    (local / "base.txt").write_text("dirty uncommitted edit\n", encoding="utf-8")
    head_before = _git(local, "rev-parse", "HEAD").stdout.strip()

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert sync.arm == "detached-head-skipped"
    assert sync.process.returncode == 0
    assert sync.stranded is None
    assert _git(local, "rev-parse", "HEAD").stdout.strip() == head_before
    assert (local / "base.txt").read_text(encoding="utf-8") == "dirty uncommitted edit\n"
    assert "detached HEAD" in sync.summary
    assert "git checkout wt-myproject-1" in sync.summary


def test_given_detached_head_with_unmerged_commit_when_syncing_then_preserves_commit_and_skips_pull(tmp_path):
    _, _, local = _make_remote_and_clone(tmp_path)
    _git(local, "checkout", "-q", "--track", "-b", "wt-myproject-1", "origin/main")
    _git(local, "checkout", "-q", "--detach", "HEAD")
    (local / "orphan-commit.txt").write_text("important work\n", encoding="utf-8")
    _git(local, "add", "orphan-commit.txt")
    _git(local, "commit", "-q", "-m", "detached commit")
    detached_tip = _git(local, "rev-parse", "HEAD").stdout.strip()

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert sync.arm == "detached-head-skipped"
    assert sync.process.returncode == 0
    assert sync.stranded is None
    assert _git(local, "rev-parse", "HEAD").stdout.strip() == detached_tip
    assert (local / "orphan-commit.txt").read_text(encoding="utf-8") == "important work\n"
    assert "detached HEAD" in sync.summary
    assert "git switch -c" in sync.summary


def test_given_worktree_mid_rebase_when_syncing_then_skips_pull_and_preserves_rebase(tmp_path):
    _, seed, local = _make_remote_and_clone(tmp_path)
    _git(local, "checkout", "-q", "--track", "-b", "wt-myproject-1", "origin/main")
    (local / "base.txt").write_text("local line\n", encoding="utf-8")
    _git(local, "commit", "-q", "-am", "local change")

    (seed / "base.txt").write_text("remote line\n", encoding="utf-8")
    _git(seed, "commit", "-q", "-am", "remote change")
    _git(seed, "push", "-q", "origin", "main")
    _git(local, "fetch", "-q", "origin")
    rebase = _git(local, "rebase", "origin/main")
    assert rebase.returncode != 0
    assert operation_in_progress(local) == "rebase-merge"

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert sync.arm == "operation-in-progress"
    assert sync.process.returncode == 0
    assert sync.stranded is None
    assert operation_in_progress(local) == "rebase-merge"
    assert "rebase-merge" in sync.summary
    assert "git status" in sync.summary


def test_given_local_branch_without_upstream_when_syncing_then_skips_pull_with_next_step(tmp_path):
    _, _, local = _make_remote_and_clone(tmp_path)
    _git(local, "checkout", "-q", "-b", "local-only-feature")
    (local / "local.txt").write_text("local only\n", encoding="utf-8")
    _git(local, "add", "local.txt")
    _git(local, "commit", "-q", "-m", "local commit")
    tip = _git(local, "rev-parse", "HEAD").stdout.strip()

    sync = sync_worktree_branch(local, expected_branch="local-only-feature")

    assert sync.arm == "no-upstream-skipped"
    assert sync.process.returncode == 0
    assert sync.stranded is None
    assert _git(local, "rev-parse", "HEAD").stdout.strip() == tip
    assert "no upstream" in sync.summary
    assert "git branch --set-upstream-to" in sync.summary


def test_given_detached_head_worktree_when_session_launches_then_no_pull_warning_and_logs_status(
    tmp_path, monkeypatch, capsys
):
    _, _, worktree = _make_remote_and_clone(tmp_path)
    _git(worktree, "checkout", "-q", "--detach", "HEAD")
    (worktree / "note.txt").write_text("detached work\n", encoding="utf-8")
    _git(worktree, "add", "note.txt")
    _git(worktree, "commit", "-q", "-m", "detached commit")
    detached_tip = _git(worktree, "rev-parse", "HEAD").stdout.strip()

    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: state_dir)

    log = launch_logging.create_launch_log("myproject-1")
    assert log.path is not None
    previous_sink = output.attach_file_sink(log.write_line)
    try:
        with (
            patch("ai_cli.main._direnv_setup.ensure_direnv", return_value=MagicMock(installed=True, detail="")),
            patch("ai_cli.session._resolve_is_remote", return_value=False),
            patch("ai_cli.trust.ensure_workspace_trusted"),
            patch(
                "ai_cli.session_launch.identity._resolve_session_identity",
                return_value=("c-myproject-1", "myproject-1"),
            ),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            patch("ai_cli.session.create_worktree", return_value=(worktree, False)),
            patch("ai_cli.config.get_current_project_name", return_value="myproject"),
            patch("ai_cli.session_launch.terminal._exec_with_direnv", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit) as exc_info:
                session_launch._do_session_launch(
                    engine="c",
                    name="1",
                    resume=False,
                    once=False,
                    bare=True,
                    notify=False,
                    sandbox=False,
                    no_worktree=False,
                    remote=False,
                    project="",
                    is_remote=False,
                    project_prefix_override="myproject",
                    extra_args=[],
                    config={"worktree": {"enabled": True}},
                )
    finally:
        output.attach_file_sink(previous_sink)
        log.close()

    assert exc_info.value.code == 0
    assert _git(worktree, "rev-parse", "HEAD").stdout.strip() == detached_tip
    err = capsys.readouterr().err
    log_text = log.path.read_text(encoding="utf-8")
    assert "git pull --rebase failed" not in err
    assert "You are not currently on a branch" not in err
    assert "detached HEAD" in err
    assert "detached HEAD" in log_text
