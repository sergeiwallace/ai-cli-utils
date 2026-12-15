"""Pull request plans for a uv.lock change inside the test runner's closure, with a declared smoke set (D-18).

The repository is the one ``tests/test_select_tests_lock_pyproject.py`` builds, whose runner closure is
``pytest`` and its dependency ``pluggy``, with ``[lock] runner_tests`` naming one smoke test. A source
module that imports ``pluggy`` stands for application code reaching a runner package, and a test helper
that imports ``pytest`` for the suite's own helpers.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_select_tests_lock_pyproject import CONFIG, FILES, _git, commit, global_for, lock, plan, selected_files

SMOKE = (
    'runner = ["pytest"]\nrunner_tests = ["tests/test_runner_smoke.py"]\nrunner_reason = "starts real pytest sessions"'
)

RUNNER_FILES = {
    **FILES,
    "config/test-selection.toml": CONFIG.replace('runner = ["pytest"]', SMOKE),
    "src/myapp/hooks.py": "import pluggy\n\n\ndef manager():\n    return pluggy\n",
    "tests/test_hooks.py": "from myapp.hooks import manager\n\n\ndef test_manager():\n    assert manager()\n",
    "tests/test_runner_smoke.py": "import subprocess\n\n\ndef test_session():\n    assert subprocess\n",
    "tests/marks.py": "import pytest\n\nslow = pytest.mark.slow\n",
    "tests/test_marked.py": "from marks import slow\n\n\n@slow\ndef test_marked():\n    assert slow\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    commit(root, RUNNER_FILES)
    return root


def test_given_a_runner_package_bump_when_planned_then_the_smoke_set_is_selected_not_every_test_importing_it(
    repo: Path,
):
    commit(repo, {"uv.lock": lock({"pytest": "9.0"})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert selected_files(data) == {"tests/test_runner_smoke.py"}
    reasons = [r for item in data["selected"] for r in item["reasons"]]
    assert {r["rule"] for r in reasons} == {"lock-runner"}
    assert all("pytest 8.4 -> 9.0" in r["detail"] and "starts real pytest sessions" in r["detail"] for r in reasons)


def test_given_a_runner_dependency_a_source_module_imports_when_bumped_then_its_tests_join_the_smoke_set(repo: Path):
    commit(repo, {"uv.lock": lock({"pluggy": "1.7"})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected_files(data) == {"tests/test_runner_smoke.py", "tests/test_hooks.py"}


def test_given_a_runner_bump_beside_a_package_the_conftest_imports_when_planned_then_it_still_fails_closed(
    repo: Path,
):
    commit(repo, {"uv.lock": lock({"pytest": "9.0", "confpkg": "2.0"})})

    code, data, result = plan(repo)

    assert code == 1
    assert "confpkg" in global_for(data, "uv.lock")


def test_given_runner_tests_that_match_no_file_when_a_runner_package_is_bumped_then_the_plan_fails_naming_them(
    repo: Path,
):
    config = RUNNER_FILES["config/test-selection.toml"].replace("tests/test_runner_smoke.py", "tests/test_gone.py")
    commit(repo, {"config/test-selection.toml": config})
    commit(repo, {"uv.lock": lock({"pytest": "9.0"})})

    code, data, result = plan(repo)

    assert code == 1
    assert [item["path"] for item in data["unmapped"]] == ["uv.lock"]
    assert "runner_tests" in data["unmapped"][0]["message"] and "tests/test_gone.py" in data["unmapped"][0]["message"]
