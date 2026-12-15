"""The commit-identity guard, driven through ``main()`` over real temporary repositories."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from check_commit_identities import DEFAULT_CONFIG, main

GOOD = "1234+user@users.noreply.github.com"
INTERNAL = "user@host-1.ec2.internal"


def _git_env(author: str = GOOD, committer: str = GOOD) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PRE_COMMIT_"))}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="user",
        GIT_AUTHOR_EMAIL=author,
        GIT_COMMITTER_NAME="user",
        GIT_COMMITTER_EMAIL=committer,
    )
    return env


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False, env=env or _git_env()
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _commit(repo: Path, name: str, *, author: str = GOOD, committer: str = GOOD, message: str | None = None) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message or f"add {name}", env=_git_env(author, committer))
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "myproject"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "commit.gpgsign", "false")
    base = _commit(repo, "base.txt")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    return repo


def _run(repo: Path, *args: str, env: dict[str, str] | None = None) -> int:
    return main(["-C", str(repo), "-c", str(DEFAULT_CONFIG), *args], env=env or {})


def test_given_allowlisted_identities_when_range_checked_then_passes(repo: Path, capsys: pytest.CaptureFixture[str]):
    _commit(repo, "a.txt", message="add a\n\nCo-authored-by: Assistant <noreply@anthropic.com>")
    _commit(repo, "b.txt", committer="noreply@github.com")

    assert _run(repo, "-r", "origin/main..HEAD") == 0
    assert capsys.readouterr().err == ""


def test_given_merge_queue_draft_committer_when_range_checked_then_passes(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    _commit(repo, "a.txt", committer="commit-signer@mergify.com")

    assert _run(repo, "-r", "origin/main..HEAD") == 0
    assert capsys.readouterr().err == ""


def test_given_internal_host_author_when_range_checked_then_refuses_naming_author(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    sha = _commit(repo, "a.txt", author=INTERNAL)

    assert _run(repo, "-r", "origin/main..HEAD") == 1
    assert f"{sha[:12]} author {INTERNAL}" in capsys.readouterr().err


def test_given_placeholder_committer_when_range_checked_then_refuses_naming_committer(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    sha = _commit(repo, "a.txt", committer="t@t.com")

    assert _run(repo, "-r", "origin/main..HEAD") == 1
    err = capsys.readouterr().err
    assert f"{sha[:12]} committer t@t.com" in err
    assert f"{sha[:12]} author" not in err


def test_given_internal_host_co_author_trailer_when_range_checked_then_refuses_naming_co_author(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    sha = _commit(
        repo,
        "a.txt",
        message=f"add a\n\nCo-authored-by: Assistant <noreply@anthropic.com>\nco-authored-by: user <{INTERNAL}>",
    )

    assert _run(repo, "-r", "origin/main..HEAD") == 1
    err = capsys.readouterr().err
    assert f"{sha[:12]} co-author {INTERNAL}" in err
    assert "noreply@anthropic.com" not in err


def test_given_a_directory_that_is_not_a_repository_when_checked_then_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    assert _run(tmp_path, "-r", "origin/main..HEAD") == 2
    assert "commit identities:" in capsys.readouterr().err


def test_given_an_unknown_range_when_checked_then_exits_2(repo: Path):
    assert _run(repo, "-r", "origin/main..no-such-ref") == 2


def test_given_a_missing_config_when_checked_then_exits_2(repo: Path, tmp_path: Path):
    assert main(["-C", str(repo), "-c", str(tmp_path / "absent.toml"), "-r", "origin/main..HEAD"], env={}) == 2


def test_given_pre_push_range_when_checked_then_only_pushed_commits_are_read(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    on_remote = _commit(repo, "old.txt", author=INTERNAL)
    _git(repo, "update-ref", "refs/remotes/origin/feature", on_remote)
    pushed = _commit(repo, "new.txt")
    env = {"PRE_COMMIT_FROM_REF": on_remote, "PRE_COMMIT_TO_REF": pushed}

    assert _run(repo, env=env) == 0

    bad = _commit(repo, "bad.txt", committer=INTERNAL)
    env["PRE_COMMIT_TO_REF"] = bad

    assert _run(repo, env=env) == 1
    err = capsys.readouterr().err
    assert f"{bad[:12]} committer {INTERNAL}" in err
    assert on_remote[:12] not in err


def test_given_new_branch_without_from_ref_when_checked_then_reads_commits_not_on_base(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    base = _git(repo, "rev-parse", "origin/main")
    first = _commit(repo, "a.txt", author="t@t.com")
    second = _commit(repo, "b.txt")

    assert _run(repo, env={"PRE_COMMIT_TO_REF": second}) == 1
    err = capsys.readouterr().err
    assert f"{first[:12]} author t@t.com" in err
    assert base[:12] not in err

    _git(repo, "update-ref", "refs/remotes/origin/main", second)

    assert _run(repo, env={"PRE_COMMIT_TO_REF": second}) == 0


def test_given_a_pushed_range_that_merged_the_base_when_checked_then_the_base_history_is_not_read(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    base = _git(repo, "rev-parse", "HEAD")
    branch_tip = _commit(repo, "feature.txt")
    _git(repo, "update-ref", "refs/remotes/origin/feature", branch_tip)
    _git(repo, "checkout", "-q", "-b", "trunk", base)
    on_base = _commit(repo, "trunk.txt", author="t@t.com")
    _git(repo, "update-ref", "refs/remotes/origin/main", on_base)
    _git(repo, "checkout", "-q", "-b", "merged", branch_tip)
    _git(repo, "merge", "-q", "--no-edit", "trunk")
    merged = _git(repo, "rev-parse", "HEAD")

    assert _run(repo, env={"PRE_COMMIT_FROM_REF": branch_tip, "PRE_COMMIT_TO_REF": merged}) == 0
    assert on_base[:12] not in capsys.readouterr().err


def test_given_a_branch_deletion_push_when_checked_then_passes(repo: Path):
    _commit(repo, "a.txt", author=INTERNAL)

    assert _run(repo, env={"PRE_COMMIT_TO_REF": "0" * 40}) == 0
