"""The selection miss report, driven through the planner's command line against a temporary repository.

Each test commits a change, writes the JUnit XML a red full run would leave, runs
``scripts/select_tests.py miss-report`` and reads the JSON report it writes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_tests.py"

CONFIG = """\
symbol_hubs = []

[tree]
test_files = ["tests/**/test_*.py"]
helpers = ["tests/**/*.py"]
import_roots = ["src", "tests", "."]
fixture_dirs = []

[modes]
full = ["push", "schedule"]
selected = ["pull_request"]

[shards.linux]
files_per_shard = 100
max_shards = 1

[[full_triggers]]
name = "dependencies"
paths = ["deps.lock"]
reason = "the locked dependencies change how every test runs"

[[no_test]]
name = "config"
paths = ["config/*"]
reason = "the selection config of this fixture"
"""

FILES = {
    "config/test-selection.toml": CONFIG,
    "src/myapp/__init__.py": "",
    "src/myapp/core.py": "def greet():\n    return 'hello'\n",
    "tests/test_core.py": "from myapp.core import greet\n\n\ndef test_greet():\n    assert greet()\n",
    "tests/test_other.py": "def test_other():\n    assert True\n",
}


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def commit(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    commit(root, FILES)
    commit(root, {"src/myapp/core.py": "def greet():\n    return 'hi'\n"})
    return root


def junit(repo: Path, *classnames: str) -> Path:
    cases = "".join(
        f'<testcase classname="{name}" name="test_case"><failure message="assert False"/></testcase>'
        for name in classnames
    )
    passing = '<testcase classname="tests.test_core" name="test_passes"/>'
    path = repo.parent / "junit.xml"
    path.write_text(
        f'<?xml version="1.0"?><testsuites><testsuite>{passing}{cases}</testsuite></testsuites>', encoding="utf-8"
    )
    return path


def miss_report(repo: Path, report: Path, *args: str) -> tuple[dict, subprocess.CompletedProcess[str]]:
    out = repo.parent / "miss.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "miss-report", "-r", str(repo), "-j", str(out), "-x", str(report), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(out.read_text(encoding="utf-8")), result


def test_given_a_failing_test_the_merge_selected_when_reported_then_it_is_classified_selected(repo: Path):
    report, result = miss_report(repo, junit(repo, "tests.test_core"))

    assert [(item["file"], item["class"]) for item in report["files"]] == [("tests/test_core.py", "selected on the PR")]
    assert "import: src/myapp/core.py at tests/test_core.py:1" in report["files"][0]["detail"]
    assert "| tests/test_core.py | selected on the PR |" in result.stdout


def test_given_a_failing_test_the_merge_did_not_select_when_reported_then_it_is_classified_missed_with_the_changed_paths(
    repo: Path,
):
    report, result = miss_report(repo, junit(repo, "tests.test_other"))

    assert [(item["file"], item["class"]) for item in report["files"]] == [("tests/test_other.py", "not selected")]
    assert report["files"][0]["changed_paths"] == ["src/myapp/core.py"]
    assert 'paths = ["src/myapp/core.py"] and tests = ["tests/test_other.py"]' in report["files"][0]["detail"]
    assert "| tests/test_other.py | not selected |" in result.stdout


def test_given_a_scheduled_failure_with_no_change_since_green_when_reported_then_it_is_classified_environment_drift(
    repo: Path,
):
    report, result = miss_report(repo, junit(repo, "tests.test_other"), "-e", "schedule", "-g", "HEAD")

    assert [(item["file"], item["class"]) for item in report["files"]] == [("tests/test_other.py", "environment drift")]
    assert "| tests/test_other.py | environment drift |" in result.stdout

    report, _ = miss_report(repo, junit(repo, "tests.test_other"), "-e", "schedule", "-g", "HEAD^1")

    assert [item["class"] for item in report["files"]] == ["not selected"]


def test_given_a_failing_test_after_a_global_impact_merge_when_reported_then_it_is_classified_global_impact(
    repo: Path,
):
    commit(repo, {"deps.lock": "locked\n"})

    report, result = miss_report(repo, junit(repo, "tests.test_other"))

    assert [(item["file"], item["class"]) for item in report["files"]] == [("tests/test_other.py", "global impact")]
    assert "deps.lock" in report["files"][0]["detail"]
    assert "| tests/test_other.py | global impact |" in result.stdout


@pytest.mark.parametrize("layout", ["junit.xml", "junit-linux-0/junit.xml"])
def test_given_the_downloaded_artifact_directory_when_reported_then_its_report_is_read_in_either_layout(
    repo: Path, layout: str
):
    artifacts = repo.parent / "junit"
    (artifacts / layout).parent.mkdir(parents=True, exist_ok=True)
    junit(repo, "tests.test_core").replace(artifacts / layout)

    report, _ = miss_report(repo, artifacts)

    assert [(item["file"], item["class"]) for item in report["files"]] == [("tests/test_core.py", "selected on the PR")]


def test_given_an_artifact_directory_with_no_report_when_reported_then_it_fails_naming_the_directory(repo: Path):
    artifacts = repo.parent / "junit"
    artifacts.mkdir()

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "miss-report",
            "-r",
            str(repo),
            "-j",
            str(repo.parent / "m.json"),
            "-x",
            str(artifacts),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert f"no JUnit report under {artifacts}" in result.stderr
