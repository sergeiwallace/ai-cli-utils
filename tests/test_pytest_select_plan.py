"""The selection-plan plugin, driven the way CI drives it: a real pytest run in a subprocess.

The synthetic suite has its own empty ``pytest.ini``, so this repository's addopts stay out.
One test plans with ``scripts/select_tests.py`` itself, so the plugin is proved against a
plan the planner wrote rather than one shaped by hand.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from process_wait import scaled

import pytest_select_plan
from scripts import select_tests

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PLANNER = REPOSITORY_ROOT / "scripts" / "select_tests.py"
CASES = 10

PLANNER_CONFIG = """\
symbol_hubs = []

[tree]
test_files = ["tests/**/test_*.py"]
helpers = ["tests/**/*.py"]
import_roots = ["tests", "."]
fixture_dirs = []

[modes]
full = ["push"]
selected = ["pull_request"]

[shards.linux]
files_per_shard = 100
max_shards = 1

[[no_test]]
name = "setup"
paths = ["config/*", "pytest.ini"]
reason = "the synthetic suite's own setup"
"""


def _cases(body: str = "pass") -> str:
    return f"import pytest\n\n\n@pytest.mark.parametrize('n', range({CASES}))\ndef test_case(n):\n    {body}\n"


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    files = {
        "pytest.ini": "[pytest]\n",
        "config/test-selection.toml": PLANNER_CONFIG,
        "tests/test_alpha.py": _cases(),
        "tests/test_beta.py": _cases(),
        "tests/test_gamma.py": "def test_gamma():\n    pass\n",
        "tests/test_empty.py": "VALUE = 1\n",
        "tests/test_skipped.py": (
            "import pytest\n\npytest.skip('not on this platform', allow_module_level=True)\n\n\n"
            "def test_skipped():\n    pass\n"
        ),
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _write_plan(suite: Path, mode: str, files: list[str], **fields: object) -> Path:
    plan = {
        "schema_version": pytest_select_plan.SCHEMA_VERSION,
        "mode": mode,
        "selected": [
            {"file": file, "reasons": [{"rule": "changed-test", "changed_path": file, "evidence": file}]}
            for file in files
        ],
        "unmapped": [],
    }
    plan.update(fields)
    path = suite.parent / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return path


def _run_pytest(suite: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPOSITORY_ROOT), env.get("PYTHONPATH")]))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:randomly", *args],
        cwd=suite,
        env=env,
        capture_output=True,
        text=True,
        timeout=scaled(60),
        check=False,
    )


def _collected(suite: Path, *args: str) -> set[str]:
    result = _run_pytest(suite, "--collect-only", "-q", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return {line for line in result.stdout.splitlines() if line.startswith("tests/")}


def test_given_a_plan_when_pytest_runs_then_only_selected_files_are_collected(suite: Path):
    _git(suite, "init", "-q")
    _git(suite, "config", "commit.gpgsign", "false")
    _git(suite, "add", "-A")
    _git(suite, "commit", "-q", "--no-verify", "-m", "initial")
    (suite / "tests" / "test_alpha.py").write_text(_cases("assert n >= 0"), encoding="utf-8")
    _git(suite, "commit", "-q", "--no-verify", "-am", "change alpha")
    plan_path = suite.parent / "plan.json"
    planned = subprocess.run(
        [sys.executable, str(PLANNER), "plan", "-r", str(suite), "-j", str(plan_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert planned.returncode == 0, planned.stderr
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["schema_version"] == select_tests.SCHEMA_VERSION
    assert (plan["mode"], [item["file"] for item in plan["selected"]]) == ("selected", ["tests/test_alpha.py"])

    everything = _collected(suite)
    chosen = _collected(suite, "-p", "pytest_select_plan", f"--select-plan={plan_path}")

    assert any(node.startswith("tests/test_gamma.py::") for node in everything)
    assert len(chosen) == CASES
    assert all(node.startswith("tests/test_alpha.py::") for node in chosen)


def test_given_a_selected_file_that_collects_nothing_when_pytest_runs_then_the_run_fails_naming_it(suite: Path):
    plan_path = _write_plan(suite, "selected", ["tests/test_alpha.py", "tests/test_empty.py"])

    result = _run_pytest(suite, "-p", "pytest_select_plan", f"--select-plan={plan_path}")

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "--select-plan chose tests/test_empty.py, which collected no tests" in result.stderr


def test_given_a_failed_plan_when_pytest_runs_then_it_stops_with_a_usage_error(suite: Path):
    message = "notes/ideas.txt: no rule maps this path to a test file"
    plan_path = _write_plan(suite, "failed", [], unmapped=[{"path": "notes/ideas.txt", "message": message}])

    result = _run_pytest(suite, "-p", "pytest_select_plan", f"--select-plan={plan_path}")

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "failed plan" in result.stderr
    assert message in result.stderr
    assert "collected" not in result.stdout


def test_given_a_plan_of_another_schema_version_when_pytest_runs_then_it_stops_naming_both_versions(suite: Path):
    assert pytest_select_plan.SCHEMA_VERSION == select_tests.SCHEMA_VERSION
    plan_path = _write_plan(suite, "selected", ["tests/test_alpha.py"], schema_version=99)

    result = _run_pytest(suite, "-p", "pytest_select_plan", f"--select-plan={plan_path}")

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "schema version 99" in result.stderr
    assert f"reads version {pytest_select_plan.SCHEMA_VERSION}" in result.stderr
    assert "collected" not in result.stdout


def test_given_a_plan_and_two_shards_when_pytest_runs_then_the_shards_partition_the_selected_items(suite: Path):
    plan_path = _write_plan(suite, "selected", ["tests/test_alpha.py", "tests/test_beta.py"])
    plugins = ("-p", "pytest_select_plan", f"--select-plan={plan_path}", "-p", "pytest_ci_shard")

    selected = _collected(suite, "-p", "pytest_select_plan", f"--select-plan={plan_path}")
    first = _collected(suite, *plugins, "--ci-shard=1/2")
    second = _collected(suite, *plugins, "--ci-shard=2/2")

    assert len(selected) == 2 * CASES
    assert not any(node.startswith("tests/test_gamma.py::") for node in selected)
    assert first, "shard 1/2 selected nothing, so the split is not a split"
    assert second, "shard 2/2 selected nothing, so the split is not a split"
    assert first.isdisjoint(second)
    assert first | second == selected


def test_given_a_selected_file_skipped_at_module_level_when_xdist_runs_then_the_run_passes(suite: Path):
    plan_path = _write_plan(suite, "selected", ["tests/test_alpha.py", "tests/test_skipped.py"])

    result = _run_pytest(suite, "-n", "2", "-p", "pytest_select_plan", f"--select-plan={plan_path}")

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.OK, output
    assert f"{CASES} passed, 1 skipped" in output
    assert "INTERNALERROR" not in output


def test_given_a_selected_file_that_collects_nothing_when_xdist_runs_then_the_run_fails_naming_it(suite: Path):
    plan_path = _write_plan(suite, "selected", ["tests/test_alpha.py", "tests/test_empty.py"])

    result = _run_pytest(suite, "-n", "2", "-p", "pytest_select_plan", f"--select-plan={plan_path}")

    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, output
    assert "--select-plan chose tests/test_empty.py, which collected no tests" in output
    assert "INTERNALERROR" not in output
