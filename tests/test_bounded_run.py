"""A timed-out command run through ``bounded_run`` leaves no git lock behind."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from ai_cli import bounded_run

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="git removes its locks on a POSIX signal")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    _git(
        path, "-c", "user.name=user", "-c", "user.email=user@example.com", "commit", "-q", "--allow-empty", "-m", "base"
    )
    return path


def test_given_git_holding_a_ref_lock_when_its_bound_expires_then_the_kill_leaves_no_lock(repo: Path):
    head = _git(repo, "rev-parse", "HEAD")
    lock = repo / ".git" / "refs" / "remotes" / "origin" / "registry.lock"
    transaction = f"start\\nupdate refs/remotes/origin/registry {head}\\nprepare\\n"
    command = ["sh", "-c", f'{{ printf "{transaction}"; sleep 60; }} | git -C "{repo}" update-ref --stdin; :']

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        bounded_run.run(command, timeout=3)

    assert time.monotonic() - started < 15
    assert not lock.exists()
    assert not list((repo / ".git").rglob("*.lock"))
