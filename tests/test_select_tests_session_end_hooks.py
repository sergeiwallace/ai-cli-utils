"""Pull request plans for root-conftest code only session-end hooks reach (D-15).

The repository's ``tests/conftest.py`` has a ``pytest_sessionfinish`` and a ``pytest_unconfigure``
that call helpers, a ``pytest_collection_modifyitems`` and an autouse fixture that share some of
them. Each test commits a change to the conftest, runs ``scripts/select_tests.py plan`` as a
subprocess and reads the JSON plan it writes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_select_tests_global_rows import commit, init, plan, selected

CONFIG = """\
symbol_hubs = []

[tree]
test_files = ["tests/**/test_*.py"]
helpers = ["tests/**/*.py"]
import_roots = ["src", "tests", "."]
fixture_dirs = []
conftest = "tests/conftest.py"

[symbols]
caller_depth = 3
reference_roots = ["src", "tests"]

[hooks]
session_end = ["pytest_sessionfinish", "pytest_unconfigure", "pytest_terminal_summary"]

[modes]
full = ["push"]
selected = ["pull_request"]

[shards.linux]
files_per_shard = 100
max_shards = 1

[[full_triggers]]
name = "root-conftest"
paths = ["tests/conftest.py"]
reason = "fixtures every test uses"

[[no_test]]
name = "config"
paths = ["config/*"]
reason = "the selection config of this fixture"
"""

CONFTEST = """\
import pytest


def count_leaks():
    return 0


def report(session):
    return count_leaks()


def shared_check():
    return 1


def fixture_and_end():
    return 2


def unconfigure_only():
    return 3


def pytest_sessionfinish(session, exitstatus):
    report(session)
    shared_check()
    fixture_and_end()


def pytest_unconfigure(config):
    unconfigure_only()


def pytest_collection_modifyitems(config, items):
    shared_check()


@pytest.fixture(autouse=True)
def _auto():
    fixture_and_end()
    yield
"""

FILES = {
    "config/test-selection.toml": CONFIG,
    "tests/conftest.py": CONFTEST,
    "tests/test_leaks.py": "from conftest import count_leaks\n\n\ndef test_leaks():\n    assert count_leaks() == 0\n",
    "tests/test_session_hook.py": (
        "from conftest import pytest_sessionfinish\n\n\ndef test_hook():\n    assert pytest_sessionfinish\n"
    ),
    "tests/test_unconfigure.py": (
        "from conftest import unconfigure_only\n\n\ndef test_unconfigure():\n    assert unconfigure_only() == 3\n"
    ),
    "tests/test_other.py": "def test_other():\n    assert True\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init(tmp_path / "myproject", FILES)


def change(old: str, new: str, conftest: str = CONFTEST) -> dict[str, str]:
    assert conftest.count(old) == 1, old
    return {"tests/conftest.py": conftest.replace(old, new)}


def test_given_a_helper_only_pytest_sessionfinish_reaches_when_it_changes_then_the_tests_naming_it_are_selected(
    repo: Path,
):
    commit(repo, change("    return 0\n", "    return 1\n"))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    assert set(selected(data)) == {"tests/test_leaks.py", "tests/test_session_hook.py"}
    for test in ("tests/test_leaks.py", "tests/test_session_hook.py"):
        assert {reason["rule"] for reason in selected(data)[test]} == {"conftest-edit"}


def test_given_a_helper_only_pytest_unconfigure_reaches_when_it_changes_then_the_tests_naming_it_are_selected(
    repo: Path,
):
    commit(repo, change("    return 3\n", "    return 4\n"))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert set(selected(data)) == {"tests/test_unconfigure.py"}


def test_given_a_change_to_the_pytest_sessionfinish_body_when_planned_then_the_tests_naming_it_are_selected(
    repo: Path,
):
    commit(repo, change("    report(session)\n", "    report(session)\n    report(session)\n"))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert set(selected(data)) == {"tests/test_session_hook.py"}


@pytest.mark.parametrize(
    ("old", "new", "unit"),
    [
        ("    return 1\n", "    return 5\n", "pytest_collection_modifyitems, a pytest hook"),
        ("    return 2\n", "    return 6\n", "_auto, an autouse fixture"),
    ],
)
def test_given_a_helper_session_end_and_an_earlier_hook_or_autouse_fixture_reach_when_it_changes_then_it_is_global(
    repo: Path, old: str, new: str, unit: str
):
    commit(repo, change(old, new))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == ["tests/conftest.py"]
    assert unit in data["global_impact"][0]["detail"]


def test_given_no_session_end_hooks_declared_when_a_sessionfinish_helper_changes_then_it_is_global(repo: Path):
    commit(
        repo,
        {"config/test-selection.toml": CONFIG.replace('session_end = ["pytest_sessionfinish", ', "session_end = [")},
    )
    commit(repo, change("    return 0\n", "    return 1\n"))

    code, data, result = plan(repo)

    assert code == 1
    assert "pytest_sessionfinish, a pytest hook" in data["global_impact"][0]["detail"]
