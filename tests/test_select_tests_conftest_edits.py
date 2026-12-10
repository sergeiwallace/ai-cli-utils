"""Pull request plans for a patched-out autouse target and for edits to the root conftest (D-13).

The repository is the one ``tests/test_select_tests_global_rows.py`` builds, with a few more
conftest units: an autouse fixture that patches with ``autospec``, one that reads the name it
replaces, and one that calls a plain helper. Each test commits a change, runs
``scripts/select_tests.py plan`` as a subprocess and reads the JSON plan it writes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_select_tests_global_rows import CONFTEST, FILES, MAIN, commit, init, plan, selected

EXTRA_MAIN = """

def probe_path():
    return "p"


def spec_target(value):
    return value
"""

EXTRA_CONFTEST = """

def shell_name():
    return "sh"


def is_child(command):
    return command == ["child"]


@pytest.fixture(autouse=True)
def _spec_patch():
    with patch("myapp.main.spec_target", autospec=True):
        yield


@pytest.fixture(autouse=True)
def _hermetic_probe(monkeypatch):
    from myapp import main

    real = main.probe_path
    monkeypatch.setattr(main, "probe_path", lambda: real())


@pytest.fixture(autouse=True)
def _shell(monkeypatch):
    monkeypatch.setenv("SHELL", shell_name())
"""

EDIT_FILES = {
    **FILES,
    "src/myapp/main.py": MAIN + EXTRA_MAIN,
    "tests/conftest.py": CONFTEST + EXTRA_CONFTEST,
    "tests/test_child.py": "from conftest import is_child\n\n\ndef test_child():\n    assert is_child(['child'])\n",
    "tests/test_auto_update.py": (
        "from myapp.main import _auto_update, _probe_shell\n\n\ndef test_both():\n    assert _auto_update() is None\n"
    ),
}
CONFTEST_TEXT = EDIT_FILES["tests/conftest.py"]
INVOKE_REACH = {"tests/test_fixture.py", "tests/test_wrapped.py", "tests/test_usefixtures.py"}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init(tmp_path / "myproject", EDIT_FILES)


def change(path: str, old: str, new: str) -> dict[str, str]:
    text = EDIT_FILES[path]
    assert text.count(old) == 1, old
    return {path: text.replace(old, new)}


def conftest_change(old: str, new: str) -> dict[str, str]:
    return change("tests/conftest.py", old, new)


def global_detail(data: dict, path: str) -> str:
    assert [item["changed_path"] for item in data["global_impact"]] == [path]
    return data["global_impact"][0]["detail"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("def _auto_update():\n    return None\n", "def _auto_update():\n    return 1\n"),
        ('def _probe_shell():\n    return "sh"\n', 'def _probe_shell():\n    return "bash"\n'),
    ],
)
def test_given_a_body_change_to_a_name_an_autouse_fixture_only_patches_out_when_planned_then_it_is_selected(
    repo: Path, old: str, new: str
):
    commit(repo, change("src/myapp/main.py", old, new))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    assert set(selected(data)) == {"tests/test_auto_update.py"}


@pytest.mark.parametrize(
    ("old", "new", "name", "unit"),
    [
        (
            "def spec_target(value):\n    return value\n",
            "def spec_target(value):\n    return 1\n",
            "spec_target",
            "_spec_patch",
        ),
        ('def probe_path():\n    return "p"\n', 'def probe_path():\n    return "q"\n', "probe_path", "_hermetic_probe"),
    ],
)
def test_given_a_name_an_autouse_fixture_reads_or_specs_when_its_body_changes_then_it_fails_closed_as_global(
    repo: Path, old: str, new: str, name: str, unit: str
):
    commit(repo, change("src/myapp/main.py", old, new))

    code, data, result = plan(repo)

    assert code == 1
    detail = global_detail(data, "src/myapp/main.py")
    assert name in detail and unit in detail


def test_given_a_body_change_to_a_conftest_helper_when_planned_then_the_tests_reaching_it_are_selected(repo: Path):
    commit(repo, conftest_change("    return run_cli(argv), run_cli(argv)\n", "    return [run_cli(argv)] * 2\n"))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    chosen = selected(data)
    assert set(chosen) == INVOKE_REACH
    for test in INVOKE_REACH:
        assert {reason["rule"] for reason in chosen[test]} == {"conftest-edit"}, test
    assert all("invoke_twice" in reason["detail"] for reasons in chosen.values() for reason in reasons)
    assert {item["path"]: item["rules"] for item in data["changed"]} == {"tests/conftest.py": ["conftest-edit"]}


def test_given_a_new_conftest_helper_when_planned_then_the_tests_naming_it_are_selected(repo: Path):
    commit(repo, {"tests/test_grand.py": "from conftest import is_grandchild\n"})
    helper = "\n\ndef is_grandchild(command):\n    return is_child(command[1:])\n"
    commit(repo, {"tests/conftest.py": CONFTEST_TEXT + helper})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert set(selected(data)) == {"tests/test_grand.py"}
    assert selected(data)["tests/test_grand.py"][0]["evidence"] == "tests/test_grand.py:1"


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (
            "@pytest.fixture(autouse=True)\ndef _quiet_updates",
            "@pytest.fixture\ndef _quiet_updates",
            "_quiet_updates, an autouse fixture",
        ),
        (
            'def pytest_configure(config):\n    config.addinivalue_line("markers", engine.MARKER)\n',
            "",
            "pytest_configure, a pytest hook",
        ),
        (
            "        yield\n\n\n@pytest.fixture(autouse=True)\ndef _probe",
            "        yield None\n\n\n@pytest.fixture(autouse=True)\ndef _probe",
            "_quiet_updates, an autouse fixture",
        ),
        (
            '    config.addinivalue_line("markers", engine.MARKER)\n',
            '    config.addinivalue_line("markers", "slow")\n',
            "pytest_configure, a pytest hook",
        ),
        (
            'def shell_name():\n    return "sh"\n',
            'def shell_name():\n    return "bash"\n',
            "_shell, an autouse fixture",
        ),
        (
            "@pytest.fixture\ndef cli_result():\n",
            "@pytest.fixture(autouse=True)\ndef cli_result():\n",
            "cli_result, an autouse fixture",
        ),
        ("READY = engine.ready()\n", "READY = engine.ready() and True\n", "import-time code"),
        ("from myapp import engine\n", "from myapp import engine, deep\n", "import-time code"),
        ("READY = engine.ready()\n", "READY = engine.ready()\nif READY:\n    pass\n", "import-time code"),
    ],
)
def test_given_a_conftest_edit_every_test_runs_when_planned_then_it_fails_closed_as_global(
    repo: Path, old: str, new: str, expected: str
):
    commit(repo, conftest_change(old, new))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert expected in global_detail(data, "tests/conftest.py")
    assert all(info["count"] == 0 for info in data["shards"].values())


def test_given_a_conftest_helper_reached_by_an_autouse_fixture_when_it_changes_then_the_unit_and_line_are_named(
    repo: Path,
):
    commit(repo, conftest_change('def shell_name():\n    return "sh"\n', 'def shell_name():\n    return "zsh"\n'))

    code, data, result = plan(repo)

    impact = data["global_impact"][0]
    line = next(
        i for i, text in enumerate(CONFTEST_TEXT.splitlines(), 1) if "shell_name()" in text and "setenv" in text
    )
    assert impact["evidence"] == f"tests/conftest.py:{line}"
    assert "shell_name" in impact["detail"]


@pytest.mark.parametrize(
    ("setup", "construct"),
    [
        ({"tests/conftest.py": CONFTEST_TEXT + '\n\ndef dynamic():\n    exec("x = 1")\n'}, "exec()"),
        ({"tests/sub/conftest.py": "def nested(cli_result):\n    return cli_result\n"}, "tests/sub/conftest.py"),
    ],
)
def test_given_a_conftest_edit_the_planner_cannot_follow_when_planned_then_it_fails_closed_as_unknown(
    repo: Path, setup: dict[str, str], construct: str
):
    commit(repo, setup)
    text = setup.get("tests/conftest.py", CONFTEST_TEXT)
    commit(repo, {"tests/conftest.py": text.replace("run_cli(argv), run_cli(argv)", "[run_cli(argv)] * 2")})

    code, data, result = plan(repo)

    assert code == 1
    assert data["global_impact"] == []
    assert [item["path"] for item in data["unmapped"]] == ["tests/conftest.py"]
    message = data["unmapped"][0]["message"]
    assert "unknown impact" in message and construct in message


def test_given_the_root_conftest_deleted_when_planned_then_the_root_conftest_row_still_fails_it(repo: Path):
    (repo / "tests" / "conftest.py").unlink()
    commit(repo, {})

    code, data, result = plan(repo)

    assert code == 1
    impact = data["global_impact"][0]
    assert impact["changed_path"] == "tests/conftest.py"
    assert "[[full_triggers]] root-conftest" in impact["evidence"]


QUIET = (
    '@pytest.fixture(autouse=True)\ndef _quiet_updates():\n    with patch("myapp.main._auto_update"):\n        yield\n'
)


def quiet_updates(doc: str, message: str, comment: str = "") -> dict[str, str]:
    body = f'    """{doc}"""\n    assert patch, "{message}"\n    with patch("myapp.main._auto_update"):{comment}\n        yield\n'
    return conftest_change(QUIET, f"@pytest.fixture(autouse=True)\ndef _quiet_updates():\n{body}")


def test_given_an_autouse_fixture_whose_docstring_and_a_comment_change_when_planned_then_nothing_global_is_selected(
    repo: Path,
):
    commit(repo, quiet_updates("Keep updates quiet.", "updates stay quiet"))
    commit(repo, quiet_updates("Silence the update check.", "updates stay quiet", "  # every test"))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    assert data["unmapped"] == []


def test_given_an_autouse_fixture_whose_non_docstring_string_changes_when_planned_then_it_fails_closed_as_global(
    repo: Path,
):
    commit(repo, quiet_updates("Keep updates quiet.", "updates stay quiet"))
    commit(repo, quiet_updates("Keep updates quiet.", "updates must stay quiet"))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert "_quiet_updates, an autouse fixture" in global_detail(data, "tests/conftest.py")


FLAG_HELPER = "\n\ndef flag_value():\n    return FLAG\n"
LOCAL_FLAG_HELPER = "\n\ndef flag_value():\n    from myapp.deep import FLAG\n\n    return FLAG\n"
PART_HELPER = "\n\ndef part_value():\n    return part()\n"
LOCAL_PART_HELPER = "\n\ndef part_value():\n    from myapp.whole import part\n\n    return part()\n"
TOP_IMPORT_ANCHOR = "from myapp.main import PROBE_CMD\n"


def with_top_import(line: str, helper: str) -> str:
    return CONFTEST_TEXT.replace(TOP_IMPORT_ANCHOR, TOP_IMPORT_ANCHOR + line, 1) + helper


@pytest.fixture
def imports_repo(tmp_path: Path) -> Path:
    conftest = with_top_import("from myapp.deep import FLAG\nfrom myapp.whole import part\n", FLAG_HELPER + PART_HELPER)
    files = {
        **EDIT_FILES,
        "tests/conftest.py": conftest,
        "tests/test_flag.py": "from conftest import flag_value\n\n\ndef test_flag():\n    assert flag_value()\n",
        "tests/test_part.py": "from conftest import part_value\n\n\ndef test_part():\n    assert part_value() == 1\n",
    }
    return init(tmp_path / "myproject", files)


def test_given_a_deleted_conftest_import_whose_module_stays_loaded_when_planned_then_the_tests_naming_it_are_selected(
    imports_repo: Path,
):
    conftest = with_top_import("from myapp.whole import part\n", LOCAL_FLAG_HELPER + PART_HELPER)
    commit(imports_repo, {"tests/conftest.py": conftest})

    code, data, result = plan(imports_repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    assert "tests/test_flag.py" in selected(data)
    assert "tests/test_part.py" not in selected(data)


def test_given_a_deleted_conftest_import_whose_module_drops_out_when_planned_then_it_fails_closed_as_global(
    imports_repo: Path,
):
    conftest = with_top_import("from myapp.deep import FLAG\n", FLAG_HELPER + LOCAL_PART_HELPER)
    commit(imports_repo, {"tests/conftest.py": conftest})

    code, data, result = plan(imports_repo)

    assert code == 1, result.stderr
    assert data["mode"] == "failed"
    assert "import-time code changed" in global_detail(data, "tests/conftest.py")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (TOP_IMPORT_ANCHOR, TOP_IMPORT_ANCHOR + "from myapp.deep import FLAG\n"),
        ("from unittest.mock import patch\n", ""),
    ],
    ids=["added-import", "deleted-import-outside-the-repository"],
)
def test_given_an_added_or_unresolvable_conftest_import_when_planned_then_it_fails_closed_as_global(
    repo: Path, old: str, new: str
):
    commit(repo, conftest_change(old, new))

    code, data, result = plan(repo)

    assert code == 1, result.stderr
    assert data["mode"] == "failed"
    assert "import-time code changed" in global_detail(data, "tests/conftest.py")
