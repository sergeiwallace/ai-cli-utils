"""The launcher's worktree sync hands a stale ref lock to the harness prover before it fetches.

bms-win, 2026-12-09: a relaunch's sync failed on ``refs/remotes/origin/fleet-inbox/cpp-ec2.lock``,
``fleet-inbox/sem-kg-ec2.lock`` and ``wt/aih-ec2-lou/aih-6iq1ea-p4-win.lock``, left by a git that
was killed in its ref update. Every later fetch downloads its pack and then fails on the same
lock, and git's own message ("reference already exists") does not name the lock. Proving a
lock may be deleted is ``storage-floor rm-stale-lock``'s job (ai-harness); the sync's job is to
hand it the candidates and say what happened.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli.git_repair import sync_worktree_branch

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

LOCK = Path("refs/remotes/origin/fleet-inbox/cpp-ec2.lock")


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
    _git(seed, "push", "-q", "-u", "origin", "main", "main:fleet-inbox/cpp-ec2")
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", "--no-local", str(remote), str(local)], check=True)
    _git(local, "checkout", "-q", "--track", "-b", "wt-myproject-1", "origin/main")
    _git(seed, "commit", "-q", "--allow-empty", "-m", "advance")
    _git(seed, "push", "-q", "origin", "main", "main:fleet-inbox/cpp-ec2")
    return seed, local


def _lock(local: Path, age_s: float) -> Path:
    lock = local / ".git" / LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_bytes(b"")
    stamp = time.time() - age_s
    os.utime(lock, (stamp, stamp))
    return lock


def _prover(tmp_path: Path, monkeypatch, *, deletes: bool) -> Path:
    """A stand-in ``storage-floor`` on PATH that logs its argv and, if told to, deletes them."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "prover.log"
    action = 'rm -f -- "$p"; echo "storage-floor rm-stale-lock: deleted: $p"' if deletes else 'echo "kept: $p" >&2'
    script = bindir / "storage-floor"
    script.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nshift\nfor p in "$@"; do {action}; done\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def test_given_a_stale_ref_lock_when_syncing_then_the_prover_clears_it_and_the_sync_succeeds(tmp_path, monkeypatch):
    seed, local = _session_clone(tmp_path)
    lock = _lock(local, age_s=7200)
    log = _prover(tmp_path, monkeypatch, deletes=True)

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert log.read_text(encoding="utf-8").split() == ["rm-stale-lock", str(lock)]
    assert sync.process.returncode == 0, sync.process.stderr
    assert _git(local, "rev-parse", "HEAD").stdout == _git(seed, "rev-parse", "HEAD").stdout
    assert str(lock) in (sync.ref_locks or "")


def test_given_a_fresh_ref_lock_when_syncing_then_it_is_not_handed_to_the_prover(tmp_path, monkeypatch):
    _, local = _session_clone(tmp_path)
    _lock(local, age_s=5)
    log = _prover(tmp_path, monkeypatch, deletes=True)

    sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert not log.exists()


def test_given_no_prover_installed_when_a_stale_lock_blocks_the_sync_then_the_report_names_it(tmp_path, monkeypatch):
    _, local = _session_clone(tmp_path)
    lock = _lock(local, age_s=7200)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    git_dir = Path(shutil.which("git") or "git").parent
    monkeypatch.setenv("PATH", f"{empty}{os.pathsep}{git_dir}")

    sync = sync_worktree_branch(local, expected_branch="wt-myproject-1")

    assert lock.exists()
    assert str(lock) in (sync.ref_locks or "")
    assert "storage-floor rm-stale-lock" in (sync.ref_locks or "")
