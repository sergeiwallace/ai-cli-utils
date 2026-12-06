"""The CI minutes summary, run through its command line on recorded API JSON.

``tests/fixtures/ci_minutes`` holds a small synthetic recording: one pull request commit and
one push commit, each with the three CI workflows, plus a run of another workflow and a run
outside the window, which must both be left out. The push commit's Windows run was re-run.
"""

from __future__ import annotations

import json
import os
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


FAKE_GH = """
import json, os, sys
from pathlib import Path

recorded = Path(os.environ["FAKE_GH_RECORDED"])
argv = sys.argv[1:]
path = next(arg for arg in argv if arg.startswith("repos/"))
fields = dict(argv[i + 1].split("=", 1) for i, arg in enumerate(argv) if arg == "-f")
Path(os.environ["FAKE_GH_LOG"]).open("a", encoding="utf-8").write(
    path + "?" + "&".join(f"{key}={value}" for key, value in fields.items()) + "\\n"
)
if "?" in path:
    sys.exit("fake gh: the query belongs in -f fields, not in the path")
if path.endswith("/jobs"):
    run_id = path.split("/runs/")[1].split("/")[0]
    rows = json.loads((recorded / f"jobs-{run_id}.json").read_text(encoding="utf-8"))["jobs"]
else:
    rows = json.loads((recorded / "runs.json").read_text(encoding="utf-8"))["workflow_runs"]
for row in rows:
    print(json.dumps(row))
"""


def install_fake_gh(bin_dir: Path) -> None:
    """Put a `gh` on PATH that answers `gh api` from the recording the way GitHub does."""
    bin_dir.mkdir()
    script = bin_dir / "fake_gh.py"
    script.write_text(FAKE_GH, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "gh.bat").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        launcher = bin_dir / "gh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)


def test_given_a_live_repository_when_summarised_then_the_window_reaches_github_in_a_form_it_matches(
    tmp_path: Path,
):
    install_fake_gh(tmp_path / "bin")
    log = tmp_path / "gh.log"
    out = tmp_path / "minutes.json"
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_GH_RECORDED": str(RECORDED),
        "FAKE_GH_LOG": str(log),
    }

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "-R", "owner/repo", *WINDOW, "-j", str(out)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "created=2026-11-24T00:00:00Z..2026-11-28T00:00:00Z" in log.read_text(encoding="utf-8")
    assert json.loads(out.read_text(encoding="utf-8"))["runs"] == {"pull_request": 3, "push": 3}


def test_given_a_rerun_attempt_when_summarised_then_every_attempts_minutes_count(tmp_path: Path):
    summary, table = summarise(tmp_path)

    assert summary["minutes"]["push"] == {"linux": 12.0, "macos": 25.0, "windows": 34.0, "total": 71.0}
    assert summary["median_per_commit"]["push"]["commits"] == 0
    assert "| Job-minutes, push runs (3) | 12.0 | 25.0 | 34.0 | 71.0 |" in table
    assert "| Median per push commit (0 complete) | - | - | - | - |" in table
