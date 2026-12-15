"""Workflow contract for the read-only Mergify Test Engine OIDC JUnit upload job.

Verifies that the Linux JUnit upload job runs in an isolated job without checking out
pull-request code, requests OIDC permissions only on that job with zero static secrets,
skips cleanly on fork pull requests and missing OIDC environments, stays non-blocking
and out of the required merge-queue checks, and pins the ``mergify-cli`` package version
without piping curl into a shell.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import posix_shell
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
MERGIFY_CONFIG = REPO / ".mergify.yml"
UPLOAD_JOB = "mergify-test-engine-upload"
LINUX_TEST_JOB = "test-linux-shard"
PINNED_MERGIFY_CLI = "mergify-cli==2026.12.2"


def _ci_workflow() -> dict[str, Any]:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))


def _upload_job() -> dict[str, Any]:
    return _ci_workflow()["jobs"][UPLOAD_JOB]


def _upload_step() -> dict[str, Any]:
    return next(step for step in _upload_job()["steps"] if "mergify ci junit-process" in step.get("run", ""))


def _uses_actions(job: dict[str, Any]) -> list[str]:
    return [step["uses"].split("@")[0] for step in job.get("steps", []) if "uses" in step]


def test_given_ci_workflow_when_read_then_upload_job_depends_on_linux_tests_and_always_runs() -> None:
    job = _upload_job()
    needs = job.get("needs")
    needs_list = [needs] if isinstance(needs, str) else list(needs or [])
    condition = str(job.get("if", ""))

    assert needs_list == [LINUX_TEST_JOB]
    assert "always()" in condition
    assert "github.event_name != 'pull_request'" in condition
    assert "github.event.pull_request.head.repo.full_name == github.repository" in condition


def test_given_upload_job_when_read_then_it_never_checks_out_code_and_only_downloads_linux_junit() -> None:
    job = _upload_job()
    actions = _uses_actions(job)
    downloads = [step for step in job.get("steps", []) if step.get("uses", "").startswith("actions/download-artifact@")]

    assert "actions/checkout" not in actions
    assert len(downloads) == 1
    assert downloads[0].get("with", {}).get("pattern") == "junit-linux-*"
    assert downloads[0].get("with", {}).get("path") == "junit"


def test_given_ci_workflow_when_permissions_are_read_then_only_upload_job_gets_id_token_and_no_secret_is_used() -> None:
    raw_text = CI_WORKFLOW.read_text(encoding="utf-8")
    workflow = _ci_workflow()
    jobs = workflow["jobs"]

    assert "MERGIFY_TOKEN" not in raw_text
    assert workflow.get("permissions") == {"contents": "read"}
    assert jobs[UPLOAD_JOB].get("permissions") == {"id-token": "write", "actions": "read"}
    for job_name, spec in jobs.items():
        if job_name == UPLOAD_JOB:
            continue
        perms = spec.get("permissions") or {}
        assert "id-token" not in perms, f"{job_name} unexpectedly grants id-token permission: {perms}"


def test_given_ci_workflow_when_triggers_and_failure_policy_are_read_then_upload_is_safe_and_non_blocking() -> None:
    workflow = _ci_workflow()
    triggers = workflow.get("on", workflow.get(True))
    job = _upload_job()
    step = _upload_step()

    assert "pull_request_target" not in triggers
    assert job.get("continue-on-error") is True
    assert step.get("continue-on-error") is True
    assert "ACTIONS_ID_TOKEN_REQUEST_URL" in step["run"]
    assert "ACTIONS_ID_TOKEN_REQUEST_TOKEN" in step["run"]


def test_given_upload_job_when_cli_invocation_is_read_then_mergify_cli_is_pinned_without_curl_pipe_sh() -> None:
    job = _upload_job()
    step = _upload_step()
    all_runs = "\n".join(item.get("run", "") for item in job.get("steps", []))

    assert not re.search(r"curl[^\n]*\|\s*(?:ba)?sh\b", all_runs)
    assert f"uv tool run --from {PINNED_MERGIFY_CLI} mergify ci junit-process" in step["run"]
    assert "--test-framework pytest" in step["run"]
    assert "--test-language python" in step["run"]


def test_given_upload_job_when_setup_uv_is_read_then_its_cache_is_off() -> None:
    setup = [step for step in _upload_job()["steps"] if step.get("uses", "").startswith("astral-sh/setup-uv@")]

    assert len(setup) == 1
    assert setup[0].get("with", {}).get("enable-cache") is False


def test_given_mergify_config_when_read_then_upload_job_is_not_a_required_check() -> None:
    config = yaml.safe_load(MERGIFY_CONFIG.read_text(encoding="utf-8"))
    all_conditions: list[str] = []
    for rule in config.get("queue_rules", []):
        all_conditions.extend(rule.get("queue_conditions", []))
        all_conditions.extend(rule.get("merge_conditions", []))
    for rule in config.get("pull_request_rules", []):
        all_conditions.extend(rule.get("conditions", []))

    assert all(UPLOAD_JOB not in condition for condition in all_conditions)


def _write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.mark.skipif(sys.platform == "win32" or posix_shell.bash() is None, reason="runs step under bash")
def test_given_upload_step_when_oidc_is_absent_then_it_skips_cleanly_with_exit_zero(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    _write_stub(bin_dir, "uv", f'echo "uv $*" >> "{log}"')
    report = tmp_path / "junit" / "junit-linux-0" / "junit.xml"
    report.parent.mkdir(parents=True)
    report.write_text("<testsuite tests='1'/>", encoding="utf-8")

    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GITHUB_REPOSITORY": "owner/myproject",
        "SHARD_RESULT": "success",
    }
    result = subprocess.run(
        [posix_shell.require_bash(), "-c", _upload_step()["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "skipping" in result.stdout.lower()
    assert not log.exists()


@pytest.mark.skipif(sys.platform == "win32" or posix_shell.bash() is None, reason="runs step under bash")
def test_given_upload_step_when_no_junit_reports_exist_then_it_skips_cleanly_with_exit_zero(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    _write_stub(bin_dir, "uv", f'echo "uv $*" >> "{log}"')

    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GITHUB_REPOSITORY": "owner/myproject",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.invalid/oidc",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "token",
        "SHARD_RESULT": "success",
    }
    result = subprocess.run(
        [posix_shell.require_bash(), "-c", _upload_step()["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "no linux junit xml artifacts" in result.stdout.lower()
    assert not log.exists()


@pytest.mark.skipif(sys.platform == "win32" or posix_shell.bash() is None, reason="runs step under bash")
@pytest.mark.parametrize(("shard_result", "expected_exit_code"), [("success", "0"), ("failure", "1")])
@pytest.mark.parametrize("report_path", ["junit/junit.xml", "junit/junit-linux-0/junit.xml"])
def test_given_upload_step_when_oidc_and_junit_exist_then_pinned_mergify_runs_and_nonzero_exit_still_passes(
    tmp_path: Path, shard_result: str, expected_exit_code: str, report_path: str
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    _write_stub(bin_dir, "uv", f'echo "uv $*" >> "{log}"\nexit 1')
    report = tmp_path / report_path
    report.parent.mkdir(parents=True)
    report.write_text("<testsuite tests='1'/>", encoding="utf-8")

    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GITHUB_REPOSITORY": "owner/myproject",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.invalid/oidc",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "token",
        "SHARD_RESULT": shard_result,
    }
    result = subprocess.run(
        [posix_shell.require_bash(), "-c", _upload_step()["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    calls = log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1
    assert f"tool run --from {PINNED_MERGIFY_CLI} mergify ci junit-process" in calls[0]
    assert f"--test-exit-code {expected_exit_code}" in calls[0]
    assert calls[0].endswith(f" {report_path}")
