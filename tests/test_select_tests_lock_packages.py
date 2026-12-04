"""Pull request plans for uv.lock packages nothing imports, declared with the tests that run them (D-16).

The repository is the one ``tests/test_select_tests_lock_pyproject.py`` builds, with a linter tool
``lintkit`` (depending on ``lintcore``) that a ``[[lock_packages]]`` row declares, a tool
``othertool`` no row declares, and a vendor SDK imported as ``from vendor import sdk``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_select_tests_lock_pyproject import (
    CONFIG,
    FILES,
    _git,
    commit,
    global_for,
    lock,
    package,
    plan,
    selected_files,
)

ROWS = """
[[import_names]]
package = "vendor-sdk"
modules = ["vendor.sdk"]

[[lock_packages]]
package = "lintkit"
tests = ["tests/test_lint_run.py"]
reason = "the lint test runs lintkit, and the lint job runs it on every pull request"

[[lock_packages]]
package = "pluggy"
tests = ["tests/test_lint_run.py"]
reason = "a row cannot take a test-runner package out of the global closure"
"""

EXTRA = {
    "lintkit": ("1.0", ("lintcore",)),
    "lintcore": ("1.0", ()),
    "othertool": ("1.0", ()),
    "vendor-sdk": ("1.0", ()),
}


def tool_lock(versions: dict[str, str]) -> str:
    extra = [package(name, versions.get(name, version), deps) for name, (version, deps) in EXTRA.items()]
    return lock(versions) + "\n" + "\n".join(extra)


TOOL_FILES = {
    **FILES,
    "config/test-selection.toml": CONFIG + ROWS,
    "uv.lock": tool_lock({}),
    "src/myapp/remote.py": "from vendor import sdk\n\n\ndef client():\n    return sdk\n",
    "tests/test_remote.py": "from myapp.remote import client\n\n\ndef test_client():\n    assert client()\n",
    "tests/test_lint_run.py": "import subprocess\n\n\ndef test_lint():\n    assert subprocess\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    commit(root, TOOL_FILES)
    return root


@pytest.mark.parametrize("name", ["lintkit", "lintcore"])
def test_given_a_declared_tool_or_its_dependency_bumped_when_planned_then_the_rows_tests_are_selected(
    repo: Path, name: str
):
    commit(repo, {"uv.lock": tool_lock({name: "2.0"})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert selected_files(data) == {"tests/test_lint_run.py"}
    reasons = [r for item in data["selected"] for r in item["reasons"]]
    assert {r["rule"] for r in reasons} == {"lock-package"}
    assert all(f"{name} 1.0 -> 2.0" in r["detail"] and "lintkit" in r["detail"] for r in reasons)


def test_given_an_undeclared_tool_nothing_imports_when_bumped_then_the_plan_fails_closed_as_unknown(repo: Path):
    commit(repo, {"uv.lock": tool_lock({"othertool": "2.0"})})

    code, data, result = plan(repo)

    assert code == 1
    assert data["global_impact"] == []
    message = data["unmapped"][0]["message"]
    assert "othertool" in message and "[[lock_packages]]" in message and "unknown impact" in message


def test_given_a_row_for_a_test_runner_package_when_it_is_bumped_then_the_plan_still_fails_closed_as_global(
    repo: Path,
):
    commit(repo, {"uv.lock": tool_lock({"pluggy": "1.7"})})

    code, data, result = plan(repo)

    assert code == 1
    assert "pluggy" in global_for(data, "uv.lock")


def test_given_a_row_whose_tests_match_no_file_when_its_package_is_bumped_then_the_plan_fails_naming_the_row(
    repo: Path,
):
    config = (CONFIG + ROWS).replace(
        'tests = ["tests/test_lint_run.py"]\nreason = "the lint', 'tests = ["tests/test_gone.py"]\nreason = "the lint'
    )
    commit(repo, {"config/test-selection.toml": config})
    commit(repo, {"uv.lock": tool_lock({"lintkit": "2.0"})})

    code, data, result = plan(repo)

    assert code == 1
    assert [item["path"] for item in data["unmapped"]] == ["uv.lock"]
    assert "lintkit" in data["unmapped"][0]["message"] and "tests/test_gone.py" in data["unmapped"][0]["message"]


def test_given_a_package_imported_as_a_submodule_from_its_parent_when_bumped_then_its_importers_are_selected(
    repo: Path,
):
    commit(repo, {"uv.lock": tool_lock({"vendor-sdk": "2.0"})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected_files(data) == {"tests/test_remote.py"}
