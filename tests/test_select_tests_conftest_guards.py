"""Pull request plans for an edit to a declared conftest guard (D-17).

The repository is the one ``tests/test_select_tests_global_rows.py`` builds, with a toast guard
in its root conftest: a binding naming the shadowed module, a refusing stand-in class and an
autouse fixture installing it, declared in a ``[[conftest_guards]]`` row together with the
tests that drive it. Each test commits a change, runs ``scripts/select_tests.py plan`` as a
subprocess and reads the JSON plan it writes.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from test_select_tests_global_rows import CONFIG, CONFTEST, FILES, SCRIPT, commit, init, plan, selected

GUARD = '''

_SHADOWED = "toastlib"


class _RefusingToaster:
    """Stands in for the toast library."""

    def show(self):
        raise RuntimeError(_SHADOWED)


@pytest.fixture(autouse=True)
def _refuse_toasts():
    saved = _SHADOWED
    yield _RefusingToaster
    del saved
'''

GUARD_ROW = """
[[conftest_guards]]
name = "toast-guard"
units = ["_refuse_toasts", "_RefusingToaster", "_SHADOWED"]
tests = ["tests/test_toast_guard.py", "tests/test_toasts.py"]
reason = "shadows one module so a test cannot raise a real toast and changes no test body; its own tests drive it"
"""

GUARD_FILES = {
    **FILES,
    "config/test-selection.toml": CONFIG + GUARD_ROW,
    "tests/conftest.py": CONFTEST + GUARD,
    "tests/test_toast_guard.py": "def test_guard():\n    assert True\n",
    "tests/test_toasts.py": "def test_toasts():\n    assert True\n",
}
CONFTEST_TEXT = GUARD_FILES["tests/conftest.py"]
GUARD_TESTS = {"tests/test_toast_guard.py", "tests/test_toasts.py"}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init(tmp_path / "myproject", GUARD_FILES)


def conftest_change(old: str, new: str, text: str = CONFTEST_TEXT) -> dict[str, str]:
    assert text.count(old) == 1, old
    return {"tests/conftest.py": text.replace(old, new)}


def config_with(row: str) -> dict[str, str]:
    return {"config/test-selection.toml": CONFIG + row}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("    del saved\n", "    del saved\n    saved = None\n"),
        ('_SHADOWED = "toastlib"\n', '_SHADOWED = "newtoastlib"\n'),
        ("        raise RuntimeError(_SHADOWED)\n", "        raise RuntimeError(f'refused {_SHADOWED}')\n"),
        ("def _refuse_toasts():\n", "def _refuse_new_toasts():\n"),
    ],
)
def test_given_an_edit_to_a_declared_guard_unit_when_planned_then_the_guard_tests_are_selected(
    repo: Path, old: str, new: str
):
    renamed = GUARD_ROW.replace('"_refuse_toasts",', '"_refuse_toasts", "_refuse_new_toasts",')
    commit(repo, {**conftest_change(old, new), **(config_with(renamed) if "_refuse_new_toasts" in new else {})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    chosen = selected(data)
    assert set(chosen) >= GUARD_TESTS
    for test in GUARD_TESTS:
        guard = [reason for reason in chosen[test] if reason["rule"] == "bounded-guard"]
        assert guard, test
        assert "[[conftest_guards]] toast-guard" in guard[0]["evidence"]
    assert "tests/test_unrelated.py" not in chosen
    assert {item["path"]: item["rules"] for item in data["changed"]}["tests/conftest.py"][0] == "bounded-guard"


def test_given_an_edit_to_an_undeclared_autouse_fixture_beside_a_guard_row_when_planned_then_it_fails_closed(
    repo: Path,
):
    commit(
        repo,
        conftest_change(
            "        yield\n\n\n@pytest.fixture(autouse=True)\ndef _probe",
            "        yield None\n\n\n@pytest.fixture(autouse=True)\ndef _probe",
        ),
    )

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == ["tests/conftest.py"]
    assert "_quiet_updates, an autouse fixture" in data["global_impact"][0]["detail"]


def test_given_a_binding_a_declared_guard_and_an_undeclared_autouse_fixture_both_read_when_it_changes_then_it_fails_closed(
    tmp_path: Path,
):
    other = "\n\n@pytest.fixture(autouse=True)\ndef _also_reads():\n    return _SHADOWED\n"
    repo = init(tmp_path / "myproject", {**GUARD_FILES, "tests/conftest.py": CONFTEST_TEXT + other})
    commit(repo, conftest_change('_SHADOWED = "toastlib"\n', '_SHADOWED = "other"\n', CONFTEST_TEXT + other))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    detail = data["global_impact"][0]["detail"]
    assert "_also_reads, an autouse fixture" in detail and "_SHADOWED" in detail


def test_given_a_guard_row_naming_a_unit_on_neither_side_when_its_guard_changes_then_the_plan_is_refused(repo: Path):
    commit(repo, config_with(GUARD_ROW.replace('"_SHADOWED"]', '"_SHADOWED", "_refuse_ghosts"]')))
    commit(repo, conftest_change("    del saved\n", "    del saved\n    saved = None\n"))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["path"] for item in data["unmapped"]] == ["tests/conftest.py"]
    message = data["unmapped"][0]["message"]
    assert "toast-guard" in message and "_refuse_ghosts" in message


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (GUARD_ROW.replace('tests = ["tests/test_toast_guard.py", "tests/test_toasts.py"]\n', ""), "tests"),
        (
            GUARD_ROW.replace('units = ["_refuse_toasts", "_RefusingToaster", "_SHADOWED"]\n', ""),
            "units",
        ),
    ],
)
def test_given_a_guard_row_without_tests_or_units_when_planned_then_the_config_is_refused(
    repo: Path, row: str, expected: str
):
    commit(repo, config_with(row))
    commit(repo, conftest_change("    del saved\n", "    del saved\n    saved = None\n"))

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(repo)], capture_output=True, text=True, check=False
    )

    assert result.returncode == 2
    assert "[[conftest_guards]]" in result.stderr and "toast-guard" in result.stderr and expected in result.stderr
