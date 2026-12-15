"""Workflow contract for the CI session deadline: every test shard loads it, and it ends before the job's cap."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
TABLE = "config/ci-session-deadlines.toml"
GITHUB_DEFAULT_TIMEOUT_MINUTES = 360
SETUP_ALLOWANCE_SECONDS = 300
SHARD_JOBS = [
    ("ci.yml", "test-linux-shard", "linux"),
    ("ci-macos.yml", "test-macos-shard", "macos"),
    ("ci-windows.yml", "test-windows-shard", "windows"),
]


def _job(workflow: str, job: str) -> dict[str, Any]:
    document = yaml.safe_load((REPO / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    return document["jobs"][job]


def _table() -> dict[str, Any]:
    return tomllib.loads((REPO / TABLE).read_text(encoding="utf-8"))


@pytest.mark.parametrize(("workflow", "job", "lane"), SHARD_JOBS)
def test_given_a_test_shard_when_its_pytest_step_runs_then_it_loads_the_session_deadline_table(workflow, job, lane):
    pytest_steps = [step["run"] for step in _job(workflow, job)["steps"] if "pytest" in step.get("run", "")]

    assert len(pytest_steps) == 1, pytest_steps
    assert f"-p pytest_session_deadline --session-deadlines={TABLE}" in pytest_steps[0]


@pytest.mark.parametrize(("workflow", "job", "lane"), SHARD_JOBS)
def test_given_a_lane_deadline_when_it_and_its_grace_pass_then_the_job_still_has_setup_time_left(workflow, job, lane):
    table = _table()
    cap_seconds = _job(workflow, job).get("timeout-minutes", GITHUB_DEFAULT_TIMEOUT_MINUTES) * 60

    assert table["deadline_seconds"][lane] + table["grace_seconds"] + SETUP_ALLOWANCE_SECONDS <= cap_seconds
