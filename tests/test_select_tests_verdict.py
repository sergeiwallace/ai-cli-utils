"""The required-check verdict, ``select_tests.py verdict``, driven through its command line.

Each aggregator job passes the plan job's result and outputs and the shard jobs' result; the
verdict decides the check and writes the plan table to the job summary.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_tests.py"
UNMAPPED = "notes/ideas.txt: no rule maps this path to a test file. Add a test that reads it."


def write_plan(tmp_path: Path, mode: str, selected: list[str], changed: list[dict], unmapped: list[dict]) -> Path:
    plan = {
        "schema_version": 1,
        "event": "pull_request",
        "mode": mode,
        "base": "a" * 40,
        "head": "b" * 40,
        "test_file_count": 334,
        "full_reasons": [],
        "changed": changed,
        "selected": [
            {"file": file, "reasons": [{"rule": "changed-test", "changed_path": file, "evidence": file}]}
            for file in selected
        ],
        "unmapped": unmapped,
        "shards": {"linux": {"count": 1 if selected else 0, "shards": ["1/1"] if selected else []}},
    }
    path = tmp_path / "select-plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return path


def verdict(tmp_path: Path, plan: Path | None, *args: str) -> tuple[int, str, str]:
    summary = tmp_path / "summary.md"
    extra = ["-j", str(plan)] if plan is not None else []
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "verdict", "-o", "linux", "-S", str(summary), *extra, *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout, summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_given_a_failed_plan_when_the_verdict_runs_then_the_check_fails_with_the_plan_message(tmp_path: Path):
    changed = [{"path": "notes/ideas.txt", "status": "A", "rules": [], "selects": 0}]
    plan = write_plan(tmp_path, "failed", [], changed, [{"path": "notes/ideas.txt", "message": UNMAPPED}])

    code, out, summary = verdict(tmp_path, plan, "-p", "failure", "-m", "failed", "-n", "0", "-s", "skipped")

    assert code == 1
    assert "the plan job did not succeed (result: failure)" in out
    assert UNMAPPED in out
    assert UNMAPPED in summary

    code, out, _ = verdict(tmp_path, plan, "-p", "success", "-m", "failed", "-n", "0", "-s", "skipped")

    assert code == 1
    assert "the plan failed" in out


def test_given_zero_selected_for_an_os_when_the_verdict_runs_then_it_passes_and_names_the_reasons(tmp_path: Path):
    changed = [
        {"path": "docs/x.md", "status": "M", "rules": ["no_test"], "selects": 0, "note": "documentation no test reads"}
    ]
    plan = write_plan(tmp_path, "selected", [], changed, [])

    code, out, summary = verdict(tmp_path, plan, "-p", "success", "-m", "selected", "-n", "0", "-s", "skipped")

    assert code == 0, out
    assert "the plan selected no test files for this OS, so no shard ran" in out
    assert "0 of 334 test files selected: docs/x.md is no_test (documentation no test reads)." in out
    assert "docs/x.md is no_test" in summary


def test_given_skipped_shards_with_a_nonzero_selection_when_the_verdict_runs_then_it_fails(tmp_path: Path):
    plan = write_plan(tmp_path, "selected", ["tests/test_core.py"], [], [])

    code, out, _ = verdict(tmp_path, plan, "-p", "success", "-m", "selected", "-n", "1", "-s", "skipped")

    assert code == 1
    assert "the shards were skipped" in out


def test_given_one_failed_shard_when_the_verdict_runs_then_it_fails(tmp_path: Path):
    plan = write_plan(tmp_path, "selected", ["tests/test_core.py"], [], [])

    code, out, _ = verdict(tmp_path, plan, "-p", "success", "-m", "selected", "-n", "2", "-s", "failure")

    assert code == 1
    assert "a shard did not pass (result: failure)" in out

    code, out, _ = verdict(tmp_path, plan, "-p", "success", "-m", "selected", "-n", "2", "-s", "success")

    assert code == 0, out
    assert "all 2 shard(s) passed" in out
