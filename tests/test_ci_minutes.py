"""The CI minutes summary, run through its command line on recorded API JSON.

``tests/fixtures/ci_minutes`` holds a small synthetic recording: one pull request commit and
one push commit, each with the three CI workflows, plus a run of another workflow and a run
outside the window, which must both be left out. The push commit's Windows run was re-run.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_minutes.py"
RECORDED = Path(__file__).resolve().parent / "fixtures" / "ci_minutes"
WINDOW = ("-s", "2026-11-24T00:00:00Z", "-u", "2026-11-28T00:00:00Z")


def summarise(tmp_path: Path) -> tuple[dict, str]:
    out = tmp_path / "minutes.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "-d", str(RECORDED), *WINDOW, "-j", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(out.read_text(encoding="utf-8")), result.stdout


def test_given_recorded_runs_and_jobs_when_summarised_then_minutes_per_os_and_event_match(tmp_path: Path):
    summary, table = summarise(tmp_path)

    assert summary["runs"] == {"pull_request": 3, "push": 3}
    assert summary["minutes"]["pull_request"] == {"linux": 10.5, "macos": 40.0, "windows": 30.0, "total": 80.5}
    assert summary["median_per_commit"]["pull_request"] == {
        "commits": 1,
        "linux": 10.5,
        "macos": 40.0,
        "windows": 30.0,
        "total": 80.5,
    }
    assert "| Job-minutes, pull_request runs (3) | 10.5 | 40.0 | 30.0 | 80.5 |" in table
    assert "| Median per pull_request commit (1 complete) | 10.5 | 40.0 | 30.0 | 80.5 |" in table


def test_given_a_rerun_attempt_when_summarised_then_every_attempts_minutes_count(tmp_path: Path):
    summary, table = summarise(tmp_path)

    assert summary["minutes"]["push"] == {"linux": 12.0, "macos": 25.0, "windows": 34.0, "total": 71.0}
    assert summary["median_per_commit"]["push"]["commits"] == 0
    assert "| Job-minutes, push runs (3) | 12.0 | 25.0 | 34.0 | 71.0 |" in table
    assert "| Median per push commit (0 complete) | - | - | - | - |" in table
