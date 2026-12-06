"""A launch refuses an elevated terminal, and gives back a repository git refuses for its owner."""

import subprocess
import sys
from pathlib import Path

import pytest

from ai_cli import windows_ownership

GIT_REFUSAL = """fatal: detected dubious ownership in repository at 'C:/Users/user/projects/myproject'
'C:/Users/user/projects/myproject' is owned by:
\tBUILTIN/Administrators (S-1-5-32-544)
but the current user is:
\tEXAMPLE/user (S-1-5-21-1)
To add an exception for this directory, call:

\tgit config --global --add safe.directory C:/Users/user/projects/myproject
"""


def test_given_git_refuses_for_dubious_ownership_when_parsed_then_the_named_path_is_returned():
    assert windows_ownership.refused_paths(GIT_REFUSAL) == [Path("C:/Users/user/projects/myproject")]


def test_given_another_git_error_when_parsed_then_no_path_is_returned():
    assert windows_ownership.refused_paths("fatal: not a git repository (or any of the parent directories)") == []


def test_given_an_elevated_terminal_when_a_launch_checks_then_it_is_refused_with_the_way_out(monkeypatch):
    monkeypatch.delenv("AI_CLI_ALLOW_ELEVATED", raising=False)
    monkeypatch.setattr(windows_ownership, "is_elevated", lambda: True)
    refusal = windows_ownership.elevated_launch_refusal({})
    assert refusal is not None
    assert "Administrator" in refusal
    assert "allow_elevated" in refusal


def test_given_allow_elevated_is_set_when_an_elevated_launch_checks_then_it_may_go_ahead(monkeypatch):
    monkeypatch.setattr(windows_ownership, "is_elevated", lambda: True)
    assert windows_ownership.elevated_launch_refusal({"launch": {"allow_elevated": True}}) is None


def test_given_the_ci_override_is_set_when_an_elevated_launch_checks_then_it_may_go_ahead(monkeypatch):
    monkeypatch.setenv("AI_CLI_ALLOW_ELEVATED", "1")
    monkeypatch.setattr(windows_ownership, "is_elevated", lambda: True)
    assert windows_ownership.elevated_launch_refusal({}) is None


def test_given_a_normal_terminal_when_a_launch_checks_then_it_may_go_ahead(monkeypatch):
    monkeypatch.setattr(windows_ownership, "is_elevated", lambda: False)
    assert windows_ownership.elevated_launch_refusal({}) is None


def test_given_allow_elevated_is_not_a_boolean_when_read_then_it_is_rejected(monkeypatch):
    monkeypatch.delenv("AI_CLI_ALLOW_ELEVATED", raising=False)
    with pytest.raises(ValueError, match="allow_elevated"):
        windows_ownership.allow_elevated({"launch": {"allow_elevated": "yes"}})


def test_given_a_repository_git_accepts_when_repair_runs_then_nothing_is_touched(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert windows_ownership.repair_refused_repository(tmp_path) == []
    assert windows_ownership.git_refusal(tmp_path) == ""


@pytest.mark.skipif(sys.platform != "win32", reason="the repair only exists on Windows")
def test_given_git_refuses_a_path_outside_the_profile_when_repair_runs_then_it_is_left_alone(monkeypatch, tmp_path):
    outside = "C:/ProgramData/myproject"
    refusal = GIT_REFUSAL.replace("C:/Users/user/projects/myproject", outside)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 128, "", refusal)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(windows_ownership.subprocess, "run", fake_run)
    assert windows_ownership.repair_refused_repository(tmp_path) == []
    assert not any(argv[0] == "icacls" for argv in calls)


@pytest.mark.skipif(sys.platform != "win32", reason="the repair only exists on Windows")
def test_given_a_repository_owned_by_administrators_when_repair_runs_then_git_accepts_it_again(tmp_path):
    repo = tmp_path / "myproject"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    handed = subprocess.run(
        ["icacls", str(repo), "/setowner", "*S-1-5-32-544", "/T", "/C", "/Q"],
        capture_output=True,
        text=True,
        check=False,
    )
    if handed.returncode != 0:
        pytest.skip(f"this account cannot hand the repository to Administrators: {handed.stdout}{handed.stderr}")
    if not windows_ownership.git_refusal(repo):
        pytest.skip("git here does not refuse a repository owned by Administrators")

    repaired = windows_ownership.repair_refused_repository(repo)

    assert repaired, "nothing was repaired"
    assert windows_ownership.git_refusal(repo) == ""
