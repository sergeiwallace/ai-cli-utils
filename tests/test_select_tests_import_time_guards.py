"""Pull request plans for an edit to a declared helper the root conftest calls at import time (D-20).

The repository is the one ``tests/test_select_tests_global_rows.py`` builds, with an environment
scrub in its root conftest: two helpers its import-time code calls, declared in a
``[[conftest_guards]]`` row with the test that drives them, and one undeclared helper it also
calls. Each test commits a change, runs ``scripts/select_tests.py plan`` as a subprocess and
reads the JSON plan it writes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_select_tests_global_rows import CONFIG, CONFTEST, FILES, commit, init, plan, selected

SCRUB = """

_SECRET_WORDS = ("TOKEN",)


def _secret_names(environ):
    return sorted(name for name in environ if any(word in name for word in _SECRET_WORDS))


def _scrub(environ):
    for name in _secret_names(environ):
        environ.pop(name, None)


def _undeclared_helper():
    return 1


_scrub({})
_UNDECLARED = _undeclared_helper()
"""

SCRUB_ROW = """
[[conftest_guards]]
name = "environment-scrub"
units = ["_scrub", "_secret_names"]
tests = ["tests/test_scrub.py"]
reason = "removes secret-named variables before any test runs and changes no test body; its own test drives it"
"""

SCRUB_FILES = {
    **FILES,
    "config/test-selection.toml": CONFIG + SCRUB_ROW,
    "tests/conftest.py": CONFTEST + SCRUB,
    "tests/test_scrub.py": "def test_scrub():\n    assert True\n",
}
CONFTEST_TEXT = SCRUB_FILES["tests/conftest.py"]
HELPER_EDIT = ("    return sorted(name for name in environ", "    return sorted(set(name for name in environ")
HELPER_EDIT_END = ("for word in _SECRET_WORDS))\n", "for word in _SECRET_WORDS)))\n")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init(tmp_path / "myproject", SCRUB_FILES)


def edited(*pairs: tuple[str, str]) -> dict[str, str]:
    text = CONFTEST_TEXT
    for old, new in pairs:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return {"tests/conftest.py": text}


def test_given_an_edit_to_a_declared_helper_import_time_code_calls_when_planned_then_its_guard_tests_are_selected(
    repo: Path,
):
    commit(repo, edited(HELPER_EDIT, HELPER_EDIT_END))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    chosen = selected(data)
    guard = [reason for reason in chosen["tests/test_scrub.py"] if reason["rule"] == "bounded-guard"]
    assert guard
    assert "[[conftest_guards]] environment-scrub" in guard[0]["evidence"]
    assert "tests/test_unrelated.py" not in chosen


def test_given_the_same_helper_edit_without_a_guard_row_when_planned_then_it_fails_closed(tmp_path: Path):
    repo = init(tmp_path / "myproject", {**SCRUB_FILES, "config/test-selection.toml": CONFIG})
    commit(repo, edited(HELPER_EDIT, HELPER_EDIT_END))

    code, data, result = plan(repo)

    assert code == 1, result.stderr
    assert data["mode"] == "failed"
    assert "import-time code" in data["global_impact"][0]["detail"]


@pytest.mark.parametrize(
    "pairs",
    [
        [("_scrub({})\n", '_scrub({"TOKEN": "1"})\n')],
        [("    return 1\n", "    return 2\n")],
        [HELPER_EDIT, HELPER_EDIT_END, ("    return 1\n", "    return 2\n")],
    ],
    ids=["import-time-call", "undeclared-helper", "declared-and-undeclared-helpers"],
)
def test_given_an_edit_import_time_code_reaches_outside_the_declared_units_when_planned_then_it_fails_closed(
    repo: Path, pairs: list[tuple[str, str]]
):
    commit(repo, edited(*pairs))

    code, data, result = plan(repo)

    assert code == 1, result.stderr
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == ["tests/conftest.py"]
