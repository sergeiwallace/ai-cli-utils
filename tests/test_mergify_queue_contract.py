"""The merge queue merges only on the checks the workflows actually report.

A queue condition naming a check that no job reports never passes, so every queued pull
request would wait forever. These tests read the real `.mergify.yml` and the real
workflow files, so renaming a required job, or reintroducing an opt-in label, fails here first.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
MERGIFY = REPO / ".mergify.yml"
WORKFLOWS = REPO / ".github" / "workflows"
REQUIRED_CHECKS = {"lint", "test", "test-macos", "test-windows"}
HOLD_LABEL = "-label = do-not-merge"


def _config() -> dict:
    return yaml.safe_load(MERGIFY.read_text(encoding="utf-8"))


def _default_queue() -> dict:
    return next(rule for rule in _config()["queue_rules"] if rule["name"] == "default")


def _reported_check_names() -> set[str]:
    names: set[str] = set()
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        jobs = yaml.safe_load(workflow.read_text(encoding="utf-8")).get("jobs", {})
        for job_id, job in jobs.items():
            names.add(job.get("name", job_id) if isinstance(job, dict) else job_id)
    return names


def test_given_the_default_queue_when_its_merge_conditions_are_read_then_they_are_the_four_required_checks() -> None:
    conditions = _default_queue()["merge_conditions"]

    assert {condition.removeprefix("check-success = ") for condition in conditions} == REQUIRED_CHECKS
    assert all(condition.startswith("check-success = ") for condition in conditions)


def test_given_the_workflows_when_their_jobs_are_read_then_every_required_check_is_reported_by_a_job() -> None:
    assert REQUIRED_CHECKS.issubset(_reported_check_names())


def test_given_the_queue_and_its_admission_rule_when_read_then_both_admit_without_an_opt_in_label() -> None:
    queue = _default_queue()["queue_conditions"]
    admission = next(
        rule
        for rule in _config()["pull_request_rules"]
        if rule.get("actions", {}).get("queue", {}).get("name") == "default"
    )

    for conditions in (queue, admission["conditions"]):
        assert not [condition for condition in conditions if condition.startswith("label")]
        assert {HOLD_LABEL, "base = main", "-draft", "-conflict", "-from-fork"} <= set(conditions)
        assert {f"check-success = {check}" for check in REQUIRED_CHECKS} <= set(conditions)
    assert "disabled" not in admission


def test_given_the_queue_settings_when_read_then_it_squashes_two_candidates_in_parallel() -> None:
    queue = _default_queue()

    assert queue["merge_method"] == "squash"
    assert _config()["merge_queue"]["max_parallel_checks"] == 2


def test_given_the_squash_message_when_read_then_it_is_the_pull_request_text_with_no_commit_author_trailers() -> None:
    message = _default_queue()["commit_message_format"]

    assert message["title"] == "pr-title"
    assert message["body"] == "pr-body"
    assert "co-authored-by" not in message.get("trailers", [])
