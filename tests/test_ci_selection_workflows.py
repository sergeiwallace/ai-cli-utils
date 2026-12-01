"""The three CI workflows as the selection plan wires them, read from the YAML that ships.

Each workflow has a ``plan`` job, shard jobs sized by its outputs, and the required check as
an aggregator that always runs and judges both. ``push``, ``schedule`` and
``workflow_dispatch`` plan the full suite at today's shard layout.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from scripts import select_tests

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
REQUIRED = [
    ("ci.yml", "test", "test-linux-shard", "linux", 1),
    ("ci-windows.yml", "test-windows", "test-windows-shard", "windows", 12),
    ("ci-macos.yml", "test-macos", "test-macos-shard", "macos", 2),
]
FULL_EVENTS = ["push", "schedule", "workflow_dispatch"]


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def run_text(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", []))


@pytest.mark.parametrize(("name", "check", "shards", "os_key", "count"), REQUIRED)
def test_given_each_ci_workflow_when_parsed_then_its_required_check_job_runs_always_and_needs_plan_and_shards(
    name: str, check: str, shards: str, os_key: str, count: int
):
    jobs = workflow(name)["jobs"]
    plan_step = next(step for step in jobs["plan"]["steps"] if step.get("id") == "plan")

    assert jobs[check]["if"] == "always()"
    assert jobs[check]["needs"] == ["plan", shards]
    assert "select_tests.py verdict" in run_text(jobs[check])
    assert jobs[shards]["needs"] == "plan"
    assert jobs[shards]["if"] == "needs.plan.outputs.shard_count != '0'"
    assert jobs[shards]["strategy"]["matrix"]["shard"] == "${{ fromJSON(needs.plan.outputs.shards) }}"
    assert jobs["plan"]["outputs"] == {
        "mode": "${{ steps.plan.outputs.mode }}",
        "shard_count": "${{ steps.plan.outputs.shard_count }}",
        "shards": "${{ steps.plan.outputs.shards }}",
    }
    assert f'-e "${{{{ github.event_name }}}}" -o {os_key} -g "$GITHUB_OUTPUT"' in plan_step["run"]
    assert '-R "${{ github.repository }}"' in plan_step["run"]
    assert '-H "$HEAD_REF" -A "$PR_AUTHOR" -P "$PR_HEAD_REPO" -F "$RUNNER_TEMP/pr-body.md"' in plan_step["run"]
    assert plan_step["run"].startswith('printf \'%s\' "$PR_BODY" > "$RUNNER_TEMP/pr-body.md"\n')
    assert plan_step["env"] == {
        "GITHUB_TOKEN": "${{ github.token }}",
        "HEAD_REF": "${{ github.head_ref }}",
        "PR_AUTHOR": "${{ github.event.pull_request.user.login }}",
        "PR_HEAD_REPO": "${{ github.event.pull_request.head.repo.full_name }}",
        "PR_BODY": "${{ github.event.pull_request.body }}",
    }
    assert jobs["plan"]["permissions"] == {"contents": "read", "actions": "read", "pull-requests": "read"}


def test_given_the_shipped_config_when_read_then_dispatch_evidence_names_every_ci_workflow():
    config = select_tests.load_config(REPO / select_tests.DEFAULT_CONFIG, select_tests.DEFAULT_CONFIG)

    assert sorted(config.dispatch_workflows) == sorted(name for name, *_ in REQUIRED)


@pytest.mark.parametrize("event", FULL_EVENTS)
def test_given_each_ci_workflow_when_parsed_then_push_schedule_and_dispatch_run_full_mode(event: str, tmp_path: Path):
    config = select_tests.load_config(REPO / select_tests.DEFAULT_CONFIG, select_tests.DEFAULT_CONFIG)
    for name, *_ in REQUIRED:
        triggers = workflow(name).get("on", workflow(name).get(True))
        assert event in triggers, f"{name} does not run on {event}"
    assert sorted(config.full_events) == sorted(FULL_EVENTS)
    assert list(config.selected_events) == ["pull_request"]

    for name, _check, _shards, os_key, count in REQUIRED:
        output = tmp_path / f"{name}.out"
        code = select_tests.main(
            ["plan", "-e", event, "-r", str(REPO), "-o", os_key, "-g", str(output), "-j", str(tmp_path / "plan.json")]
        )
        values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())

        assert code == 0
        assert values["mode"] == "full", name
        assert values["shard_count"] == str(count), name
        assert values["shards"] == "[" + ",".join(f'"{i}/{count}"' for i in range(1, count + 1)) + "]"


def test_given_each_ci_workflow_when_parsed_then_coverage_uploads_only_in_full_mode():
    uploads = []
    for name, *_ in REQUIRED:
        for job_name, job in workflow(name)["jobs"].items():
            for step in job.get("steps", []):
                if "codecov/codecov-action" in step.get("uses", ""):
                    uploads.append((name, job_name, step.get("if")))
                if job_name != "test-linux-shard":
                    assert "--cov" not in step.get("run", ""), f"{name}:{job_name} measures coverage"

    assert uploads == [("ci.yml", "test-linux-shard", "needs.plan.outputs.mode == 'full'")]


@pytest.mark.parametrize("name", [entry[0] for entry in REQUIRED])
def test_given_each_ci_workflow_when_parsed_then_no_plan_run_script_expands_pull_request_text(name: str):
    steps = workflow(name)["jobs"]["plan"]["steps"]
    expansions = [expr for step in steps for expr in re.findall(r"\$\{\{(.*?)\}\}", step.get("run", ""), re.DOTALL)]

    assert expansions
    for expr in expansions:
        for name_part in ("github.event.pull_request.body", ".user.login", "head_ref"):
            assert name_part not in expr, f"{name}: {expr!r} expands {name_part} inside a run script"
