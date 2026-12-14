"""The launcher's worktree sync hands a stale ref lock to the stale-lock prover before it fetches.

On a Windows host, 2026-12-09, a relaunch's sync failed on ``refs/remotes/origin/inbox/host-a.lock``,
``inbox/host-b.lock`` and a ``wt/...`` branch lock, left by a git that
was killed in its ref update. Every later fetch downloads its pack and then fails on the same
lock, and git's own message ("reference already exists") does not name the lock. Proving a
lock may be deleted is the job of the host's ``[stale_ref_lock] command``; the sync's job is to
hand it the candidates and say what happened.
"""

from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli.config import read_stale_ref_lock_config
from ai_cli.git_repair import sync_worktree_branch

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

LOCK = Path("refs/remotes/origin/inbox/host-a.lock")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


def _session_clone(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", "--no-local", str(remote), str(seed)], check=True)
    for repo in (seed,):
        _git(repo, "config", "user.email", "user@example.com")
        _git(repo, "config", "user.name", "Test User")
    _git(seed, "checkout", "-q", "-b", "main")
    _git(seed, "commit", "-q", "--allow-empty", "-m", "initial")
    _git(seed, "push", "-q", "-u", "origin", "main", "main:inbox/host-a")
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", "--no-local", str(remote), str(local)], check=True)
    _git(local, "checkout", "-q", "--track", "-b", "wt-myproject-1", "origin/main")
    _git(seed, "commit", "-q", "--allow-empty", "-m", "advance")
    _git(seed, "push", "-q", "origin", "main", "main:inbox/host-a")
    return seed, local


def _lock(local: Path, age_s: float) -> Path:
    lock = local / ".git" / LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_bytes(b"")
    stamp = time.time() - age_s
    os.utime(lock, (stamp, stamp))
    return lock


def _prover(tmp_path: Path) -> tuple[dict, Path]:
    """A stand-in prover, configured as ``[stale_ref_lock]``, that logs its argv and deletes the paths."""
    log = tmp_path / "prover.log"
    script = tmp_path / "prover"
    script.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nshift\nfor p in "$@"; do rm -f -- "$p"; echo "deleted: $p"; done\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    config = {"stale_ref_lock": {"command": [str(script), "rm-stale-lock"]}}
    return read_stale_ref_lock_config(config), log


def test_given_a_stale_ref_lock_when_syncing_then_the_prover_clears_it_and_the_sync_succeeds(tmp_path):
    seed, local = _session_clone(tmp_path)
    lock = _lock(local, age_s=7200)
    prover, log = _prover(tmp_path)

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1", stale_ref_lock_prover=prover)

    assert log.read_text(encoding="utf-8").split() == ["rm-stale-lock", str(lock)]
    assert sync.process.returncode == 0, sync.process.stderr
    assert _git(local, "rev-parse", "HEAD").stdout == _git(seed, "rev-parse", "HEAD").stdout
    assert str(lock) in (sync.ref_locks or "")


def test_given_a_fresh_ref_lock_when_syncing_then_it_is_not_handed_to_the_prover(tmp_path):
    _, local = _session_clone(tmp_path)
    _lock(local, age_s=5)
    prover, log = _prover(tmp_path)

    sync_worktree_branch(local, expected_branch="wt-myproject-1", stale_ref_lock_prover=prover)

    assert not log.exists()


def test_given_no_prover_configured_when_a_stale_lock_blocks_the_sync_then_the_report_names_it(tmp_path):
    _, local = _session_clone(tmp_path)
    lock = _lock(local, age_s=7200)

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert lock.exists()
    assert str(lock) in (sync.ref_locks or "")
    assert "[stale_ref_lock]" in (sync.ref_locks or "")


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ({}, None),
        ({"stale_ref_lock": {"command": []}}, None),
        ({"stale_ref_lock": {"command": ["prove", "rm"]}}, {"command": ["prove", "rm"], "timeout_seconds": 180.0}),
        (
            {"stale_ref_lock": {"command": ["prove"], "timeout_seconds": 30}},
            {"command": ["prove"], "timeout_seconds": 30.0},
        ),
        ({"stale_ref_lock": {"command": "prove rm"}}, ValueError),
        ({"stale_ref_lock": {"command": ["prove", ""]}}, ValueError),
        ({"stale_ref_lock": {"command": ["prove"], "timeout_seconds": 0}}, ValueError),
        ({"stale_ref_lock": "prove"}, ValueError),
    ],
)
def test_given_a_stale_ref_lock_table_when_read_then_only_a_usable_command_is_accepted(table, expected):
    """Config contract, table-driven: a mistyped table must refuse loudly, never run a wrong argv."""
    if expected is ValueError:
        with pytest.raises(ValueError, match="stale_ref_lock"):
            read_stale_ref_lock_config(table)
    else:
        assert read_stale_ref_lock_config(table) == expected
