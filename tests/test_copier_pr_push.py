"""The update PR's branch push: its timeout, what its failure says, and the environment sync before it."""

from __future__ import annotations

import os
import subprocess
from unittest.mock import patch

import pytest

from ai_cli import config as cfg
from ai_cli.copier_pr import EnvironmentSyncError, _open_update_pr, sync_locked_environment

_TIP = ("abcdef0" + "a" * 33, "abcdef0")


def _git(*args, cwd):
    env = {**os.environ, "GIT_AUTHOR_NAME": "user", "GIT_AUTHOR_EMAIL": "user@example.com"}
    env |= {"GIT_COMMITTER_NAME": "user", "GIT_COMMITTER_EMAIL": "user@example.com"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def update_worktree(tmp_path):
    origin = tmp_path / "origin.git"
    root = tmp_path / "myproject"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    _git("init", "-q", "-b", "main", str(root), cwd=tmp_path)
    _git("remote", "add", "origin", str(origin), cwd=root)
    (root / "file.txt").write_text("base\n")
    _git("add", "file.txt", cwd=root)
    _git("commit", "-q", "-m", "base", cwd=root)
    _git("push", "-q", "origin", "main", cwd=root)
    wt_dir = root / ".worktrees" / "copier-update"
    _git("worktree", "add", "-q", str(wt_dir), "-b", "copier-update-tmp", "origin/main", cwd=root)
    (wt_dir / "file.txt").write_text("updated\n")
    _git("commit", "-q", "-am", "chore: copier update from project-template", cwd=wt_dir)
    return root, wt_dir


@pytest.fixture
def forge(update_worktree):
    """Stub the GitHub CLI and the origin URL lookup; real git runs against the local bare origin."""
    root, wt_dir = update_worktree
    real_run = subprocess.run
    calls: list[tuple[list[str], float | None]] = []

    def run(cmd, *args, **kwargs):
        calls.append((list(cmd), kwargs.get("timeout")))
        if cmd[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, "hostname github.com\n", "")
        if cmd[0] == "gh":
            out = "[]" if cmd[1:3] == ["pr", "list"] else "https://github.com/example/myproject/pull/7\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if cmd[3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 0, "git@github.com:example/myproject.git\n", "")
        return real_run(cmd, *args, **kwargs)

    with (
        patch("ai_cli.copier_pr.subprocess.run", side_effect=run),
        patch("ai_cli.copier_pr._template_tip", return_value=_TIP),
        patch("ai_cli.copier_pr._config.get_worktree_marker_prefix", return_value=""),
    ):
        yield root, wt_dir, calls


def _pre_push_hook(root, body):
    hooks = root / "hooks"
    hooks.mkdir()
    (hooks / "pre-push").write_text("#!/bin/sh\n" + body)
    (hooks / "pre-push").chmod(0o755)
    _git("config", "core.hooksPath", str(hooks), cwd=root)


def test_given_a_pre_push_gate_that_fails_when_the_update_pr_opens_then_the_error_carries_the_hook_output(forge):
    root, wt_dir, _ = forge
    _pre_push_hook(root, "echo 'pyright: Failed to spawn' >&2\nexit 1\n")

    with pytest.raises(RuntimeError) as raised:
        _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    assert "PR branch push failed (exit 1)" in str(raised.value)
    assert "pyright: Failed to spawn" in str(raised.value)


def test_given_a_pre_push_gate_that_drops_key_named_variables_when_the_update_pr_opens_then_its_git_still_runs(forge):
    root, wt_dir, _ = forge
    _pre_push_hook(root, "env -u GIT_CONFIG_KEY_0 -u GIT_CONFIG_VALUE_0 git rev-parse HEAD >/dev/null || exit 1\n")

    pending = _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    assert pending.number == 7
    assert _git("ls-remote", "origin", "refs/heads/copier-update/abcdef0", cwd=root).strip()


def test_given_hook_output_with_a_credential_when_the_push_fails_then_the_error_redacts_it(forge):
    root, wt_dir, _ = forge
    _pre_push_hook(root, "echo 'GH_TOKEN=ghp_abcdefghijklmnop1234 refused' >&2\nexit 1\n")

    with pytest.raises(RuntimeError) as raised:
        _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    assert "ghp_abcdefghijklmnop1234" not in str(raised.value)
    assert "[redacted]" in str(raised.value)


def test_given_a_long_hook_output_when_the_push_fails_then_only_the_last_twenty_lines_are_kept(forge):
    root, wt_dir, _ = forge
    _pre_push_hook(root, 'i=1\nwhile [ $i -le 60 ]; do echo "line $i" >&2; i=$((i+1)); done\nexit 1\n')

    with pytest.raises(RuntimeError) as raised:
        _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    lines = str(raised.value).split("\n")
    assert "line 60" in lines
    assert "line 1" not in lines
    assert len(lines) <= 21


def test_given_a_configured_push_timeout_when_the_update_pr_opens_then_the_push_uses_it_and_other_steps_do_not(
    forge, monkeypatch
):
    root, wt_dir, calls = forge
    monkeypatch.setattr("ai_cli.copier_pr._config.get_copier_pr_push_timeout", lambda: 1234.0)

    _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    pushes = [t for cmd, t in calls if cmd[0] == "git" and "push" in cmd]
    others = [t for cmd, t in calls if not (cmd[0] == "git" and "push" in cmd)]
    assert pushes == [1234.0]
    assert set(others) == {120}


def test_given_a_push_that_outlives_its_timeout_when_the_update_pr_opens_then_the_error_names_the_timeout(
    forge, monkeypatch
):
    _, wt_dir, _ = forge
    monkeypatch.setattr("ai_cli.copier_pr._config.get_copier_pr_push_timeout", lambda: 1.0)
    delegate = subprocess.run

    def stalled_push(cmd, *args, **kwargs):
        if cmd[0] == "git" and "push" in cmd:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return delegate(cmd, *args, **kwargs)

    monkeypatch.setattr("ai_cli.copier_pr.subprocess.run", stalled_push)

    with pytest.raises(RuntimeError) as raised:
        _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    assert "PR branch push could not run (TimeoutExpired)" in str(raised.value)


def test_given_no_config_when_the_push_timeout_is_read_then_it_defaults_to_fifteen_minutes(monkeypatch):
    monkeypatch.setattr(cfg, "load_config", dict)
    assert cfg.get_copier_pr_push_timeout() == 900.0


def test_given_a_configured_timeout_when_it_is_read_at_call_time_then_the_value_follows_the_config(monkeypatch):
    current = {"copier": {"pr_push_timeout_seconds": 1800}}
    monkeypatch.setattr(cfg, "load_config", lambda: current)
    assert cfg.get_copier_pr_push_timeout() == 1800.0
    current["copier"]["pr_push_timeout_seconds"] = 60
    assert cfg.get_copier_pr_push_timeout() == 60.0


@pytest.mark.parametrize("bad", [0, -5, "soon", True, float("inf")])
def test_given_an_unusable_timeout_when_it_is_read_then_the_default_applies(monkeypatch, bad):
    monkeypatch.setattr(cfg, "load_config", lambda: {"copier": {"pr_push_timeout_seconds": bad}})
    assert cfg.get_copier_pr_push_timeout() == 900.0


def test_given_a_project_without_a_lockfile_when_the_environment_is_synced_then_nothing_runs(tmp_path):
    with patch("ai_cli.copier_pr.subprocess.run") as run:
        sync_locked_environment(tmp_path)
    run.assert_not_called()


def test_given_a_project_with_a_lockfile_when_the_environment_is_synced_then_uv_keeps_every_extra_and_the_dev_group(
    tmp_path,
):
    (tmp_path / "uv.lock").write_text("version = 1\n")
    done = subprocess.CompletedProcess([], 0, "", "")
    with patch("ai_cli.copier_pr.subprocess.run", return_value=done) as run:
        sync_locked_environment(tmp_path)
    assert run.call_args.args[0] == ["uv", "sync", "--frozen", "--all-extras", "--dev"]
    assert run.call_args.kwargs["cwd"] == tmp_path


def test_given_a_failing_sync_when_the_environment_is_synced_then_it_is_its_own_named_failure(tmp_path):
    (tmp_path / "uv.lock").write_text("version = 1\n")
    failed = subprocess.CompletedProcess([], 2, "", "error: lockfile needs to be updated")
    with patch("ai_cli.copier_pr.subprocess.run", return_value=failed):
        with pytest.raises(EnvironmentSyncError) as raised:
            sync_locked_environment(tmp_path)
    assert "environment sync failed (exit 2)" in str(raised.value)
    assert "lockfile needs to be updated" in str(raised.value)
    assert "PR branch push" not in str(raised.value)


def test_given_a_sync_that_cannot_start_when_the_environment_is_synced_then_it_is_named_not_a_push_failure(tmp_path):
    (tmp_path / "uv.lock").write_text("version = 1\n")
    with patch("ai_cli.copier_pr.subprocess.run", side_effect=FileNotFoundError("uv")):
        with pytest.raises(EnvironmentSyncError, match=r"environment sync could not run \(FileNotFoundError\)"):
            sync_locked_environment(tmp_path)


@pytest.mark.parametrize(
    "origin_url",
    [
        "gh-example-myproject:example/myproject.git",
        "git@gh-example-myproject:example/myproject.git",
        "ssh://git@gh-example-myproject/example/myproject.git",
    ],
)
def test_given_ssh_host_alias_when_opening_pr_then_gh_repo_uses_resolved_hostname(update_worktree, origin_url):
    _, wt_dir = update_worktree
    real_run = subprocess.run
    gh_repos: list[str] = []
    ssh_cmds: list[list[str]] = []

    def run(cmd, *args, **kwargs):
        if cmd[0] == "ssh":
            ssh_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "user git\nhostname github.com\nport 22\n", "")
        if cmd[0] == "gh":
            gh_repos.append(kwargs["env"]["GH_REPO"])
            out = "[]" if cmd[1:3] == ["pr", "list"] else "https://github.com/example/myproject/pull/7\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if cmd[3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 0, f"{origin_url}\n", "")
        return real_run(cmd, *args, **kwargs)

    with (
        patch("ai_cli.copier_pr.subprocess.run", side_effect=run),
        patch("ai_cli.copier_pr._template_tip", return_value=_TIP),
        patch("ai_cli.copier_pr._config.get_worktree_marker_prefix", return_value=""),
    ):
        pr = _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    assert pr.number == 7
    assert ssh_cmds and ssh_cmds[0][:3] == ["ssh", "-G", "--"]
    assert gh_repos == ["github.com/example/myproject", "github.com/example/myproject"]


def test_given_ssh_lookup_failure_when_opening_pr_then_falls_back_to_alias_hostname(update_worktree):
    _, wt_dir = update_worktree
    real_run = subprocess.run
    gh_repos: list[str] = []

    def run(cmd, *args, **kwargs):
        if cmd[0] == "ssh":
            raise FileNotFoundError("ssh")
        if cmd[0] == "gh":
            gh_repos.append(kwargs["env"]["GH_REPO"])
            out = "[]" if cmd[1:3] == ["pr", "list"] else "https://github.com/example/myproject/pull/7\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if cmd[3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 0, "gh-example-myproject:example/myproject.git\n", "")
        return real_run(cmd, *args, **kwargs)

    with (
        patch("ai_cli.copier_pr.subprocess.run", side_effect=run),
        patch("ai_cli.copier_pr._template_tip", return_value=_TIP),
        patch("ai_cli.copier_pr._config.get_worktree_marker_prefix", return_value=""),
    ):
        pr = _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    assert pr.number == 7
    assert gh_repos == ["gh-example-myproject/example/myproject", "gh-example-myproject/example/myproject"]


def test_given_https_origin_when_opening_pr_then_ssh_is_not_called(update_worktree):
    _, wt_dir = update_worktree
    real_run = subprocess.run
    ssh_cmds: list[list[str]] = []
    gh_repos: list[str] = []

    def run(cmd, *args, **kwargs):
        if cmd[0] == "ssh":
            ssh_cmds.append(list(cmd))
            raise AssertionError("ssh must not be called for https origins")
        if cmd[0] == "gh":
            gh_repos.append(kwargs["env"]["GH_REPO"])
            out = "[]" if cmd[1:3] == ["pr", "list"] else "https://github.com/example/myproject/pull/7\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if cmd[3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 0, "https://github.com/example/myproject.git\n", "")
        return real_run(cmd, *args, **kwargs)

    with (
        patch("ai_cli.copier_pr.subprocess.run", side_effect=run),
        patch("ai_cli.copier_pr._template_tip", return_value=_TIP),
        patch("ai_cli.copier_pr._config.get_worktree_marker_prefix", return_value=""),
    ):
        pr = _open_update_pr(wt_dir, "myproject", "https://example.com/project-template.git")

    assert pr.number == 7
    assert ssh_cmds == []
    assert gh_repos == ["github.com/example/myproject", "github.com/example/myproject"]
