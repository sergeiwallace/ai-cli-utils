"""Regression tests for self-update detection of interrupted-pull checkout state.

When a launch's self-update ``git pull`` is interrupted mid fast-forward, the
checkout can be left with ``.git/HEAD.lock``, ``.git/refs/heads/main.lock``,
``.git/MERGE_AUTOSTASH``, and/or staged changes in the index. Every later
``git pull`` exits 128, and ``_do_update_or_deploy`` previously treated that
like an offline network failure and silently installed the stale HEAD.

These tests drive ``_do_update_or_deploy`` against real git repositories
(only mocking the final ``uv`` install step) so every detection path is
exercised end to end.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai_cli.self_update import _do_update_or_deploy

PYPROJECT_V1 = b'[project]\nname = "myproject"\nversion = "0.1.0"\n'

PYPROJECT_V2 = b'[project]\nname = "myproject"\nversion = "0.2.0"\n'


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin and a local clone where origin is one commit ahead."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))

    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(origin), str(seed))
    _git(seed, "config", "user.name", "Test User")
    _git(seed, "config", "user.email", "user@example.com")
    (seed / "pyproject.toml").write_bytes(PYPROJECT_V1)
    (seed / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(seed, "add", "pyproject.toml", "app.txt")
    _git(seed, "commit", "-m", "initial commit")
    _git(seed, "push", "-u", "origin", "main")

    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", str(origin), str(checkout))
    _git(checkout, "config", "user.name", "Test User")
    _git(checkout, "config", "user.email", "user@example.com")

    (seed / "pyproject.toml").write_bytes(PYPROJECT_V2)
    (seed / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(seed, "add", "pyproject.toml", "app.txt")
    _git(seed, "commit", "-m", "upstream advance")
    _git(seed, "push", "origin", "main")

    return origin, checkout


def _run_update_with_fake_uv(checkout: Path) -> tuple[int, list[list[str]]]:
    """Run ``_do_update_or_deploy`` with real git commands and a mocked uv install."""
    real_run = subprocess.run
    real_popen = subprocess.Popen
    uv_calls: list[list[str]] = []

    def dispatch_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and "uv" in Path(cmd[0]).name:
            uv_calls.append(list(cmd))
            return MagicMock(returncode=0, stdout="", stderr="")
        return real_run(cmd, *args, **kwargs)

    def dispatch_popen(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and "uv" in Path(cmd[0]).name:
            uv_calls.append(list(cmd))
            proc = MagicMock()
            proc.stdout = iter([])
            proc.wait.return_value = 0
            proc.__enter__.return_value = proc
            proc.__exit__.return_value = False
            return proc
        return real_popen(cmd, *args, **kwargs)

    config = {"deploy": {"project_path": str(checkout)}}
    with (
        patch("subprocess.run", side_effect=dispatch_run),
        patch("subprocess.Popen", side_effect=dispatch_popen),
        patch("ai_cli.config.get_xdg_state_home", return_value=checkout.parent / "state"),
        patch("ai_cli.self_update._deploy_cc_config_files"),
        patch("ai_cli.self_update._refresh_live_session_scripts", return_value=0),
    ):
        try:
            _do_update_or_deploy(force_reinstall=False, config=config, quiet=False)
        except SystemExit as exc:
            return int(exc.code or 0), uv_calls
    return 0, uv_calls


def test_given_interrupted_fast_forward_locks_autostash_and_staged_when_update_runs_then_refuses_loudly_without_installing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reproduce the full interrupted fast-forward state: HEAD.lock, refs/heads/main.lock,
    MERGE_AUTOSTASH, and staged changes in the index."""
    _origin, checkout = _init_repo_with_origin(tmp_path)
    git_dir = checkout / ".git"
    (git_dir / "HEAD.lock").write_text("", encoding="utf-8")
    (git_dir / "refs" / "heads" / "main.lock").write_text("", encoding="utf-8")
    (git_dir / "MERGE_AUTOSTASH").write_text("0" * 40 + "\n", encoding="utf-8")
    (checkout / "staged_note.txt").write_text("leftover autostash\n", encoding="utf-8")
    _git(checkout, "add", "staged_note.txt")

    code, uv_calls = _run_update_with_fake_uv(checkout)
    captured = capsys.readouterr()

    assert code == 1
    assert uv_calls == [], "must not install stale HEAD when checkout has interrupted-pull state"
    assert "HEAD.lock" in captured.err
    assert "refs/heads/main.lock" in captured.err
    assert "MERGE_AUTOSTASH" in captured.err
    assert "staged_note.txt" in captured.err


def test_given_stale_ref_lock_only_when_update_runs_then_refuses_naming_the_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _origin, checkout = _init_repo_with_origin(tmp_path)
    (checkout / ".git" / "refs" / "heads" / "main.lock").write_text("", encoding="utf-8")

    code, uv_calls = _run_update_with_fake_uv(checkout)
    captured = capsys.readouterr()

    assert code == 1
    assert uv_calls == []
    assert "refs/heads/main.lock" in captured.err


def test_given_leftover_merge_autostash_only_when_update_runs_then_refuses_naming_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _origin, checkout = _init_repo_with_origin(tmp_path)
    (checkout / ".git" / "MERGE_AUTOSTASH").write_text("0" * 40 + "\n", encoding="utf-8")

    code, uv_calls = _run_update_with_fake_uv(checkout)
    captured = capsys.readouterr()

    assert code == 1
    assert uv_calls == []
    assert "MERGE_AUTOSTASH" in captured.err


def test_given_staged_changes_in_checkout_when_update_runs_then_refuses_without_installing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _origin, checkout = _init_repo_with_origin(tmp_path)
    (checkout / "staged_change.txt").write_text("staged\n", encoding="utf-8")
    _git(checkout, "add", "staged_change.txt")

    code, uv_calls = _run_update_with_fake_uv(checkout)
    captured = capsys.readouterr()

    assert code == 1
    assert uv_calls == []
    assert "staged_change.txt" in captured.err


def test_given_pull_interrupted_mid_run_leaving_locks_and_autostash_when_update_runs_then_refuses_without_installing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When the checkout starts clean and the pull itself is interrupted mid fast-forward,
    the post-pull check detects the leftover lock and MERGE_AUTOSTASH and refuses."""
    _origin, checkout = _init_repo_with_origin(tmp_path)

    def interrupted_pull(repo_root: Path, **kwargs):
        git_dir = repo_root / ".git"
        (git_dir / "HEAD.lock").write_text("", encoding="utf-8")
        (git_dir / "MERGE_AUTOSTASH").write_text("0" * 40 + "\n", encoding="utf-8")
        return subprocess.CompletedProcess(
            ["git", "pull", "--rebase", "--autostash"],
            returncode=128,
            stdout="",
            stderr="fatal: interrupted mid fast-forward\n",
        ), None

    with patch("ai_cli.self_update.pull_rebase_autostash", side_effect=interrupted_pull):
        code, uv_calls = _run_update_with_fake_uv(checkout)
    captured = capsys.readouterr()

    assert code == 1
    assert uv_calls == []
    assert "HEAD.lock" in captured.err
    assert "MERGE_AUTOSTASH" in captured.err


def test_given_clean_checkout_with_unreachable_origin_when_update_runs_then_warns_and_installs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Control: a clean checkout whose pull fails due to an unreachable remote still
    warns and installs the current checkout."""
    _origin, checkout = _init_repo_with_origin(tmp_path)
    _git(checkout, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))

    code, uv_calls = _run_update_with_fake_uv(checkout)
    captured = capsys.readouterr()

    assert code == 0
    assert len(uv_calls) >= 1
    assert "installing the current checkout" in captured.err
