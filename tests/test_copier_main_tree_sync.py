"""After a direct push, copier-update brings the shared main tree forward without rewriting it."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ai_cli.copier_update import fast_forward_main_tree


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(f"{name}\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _origin_and_two_clones(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _commit(seed, "base")
    _git(seed, "push", "-q", "origin", "HEAD:main")
    root = tmp_path / "root"
    _git(tmp_path, "clone", "-q", str(origin), str(root))
    _commit(seed, "shipped")
    _git(seed, "push", "-q", "origin", "HEAD:main")
    return root, seed


def test_given_a_main_tree_behind_origin_when_synced_after_a_push_then_it_fast_forwards(tmp_path: Path) -> None:
    root, seed = _origin_and_two_clones(tmp_path)

    assert fast_forward_main_tree(root) is True
    assert _git(root, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")


def test_given_a_main_tree_with_its_own_commit_when_synced_after_a_push_then_its_commits_are_not_rewritten(
    tmp_path: Path,
) -> None:
    root, _ = _origin_and_two_clones(tmp_path)
    local = _commit(root, "local-only")

    assert fast_forward_main_tree(root) is False
    assert _git(root, "rev-parse", "HEAD") == local
    assert _git(root, "status", "--porcelain") == ""
