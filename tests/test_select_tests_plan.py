"""The test-selection planner, driven through its command line against a temporary repository.

Each test commits a change to a small ``src/`` and ``tests/`` tree, runs
``scripts/select_tests.py plan`` as a subprocess and reads the JSON plan it writes.
"""

from __future__ import annotations

import ast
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
fixture_dirs = ["tests/fixtures"]

[modes]
full = ["push", "schedule", "workflow_dispatch"]
selected = ["pull_request"]

[shards.linux]
files_per_shard = 100
max_shards = 1

[shards.windows]
files_per_shard = 2
max_shards = 3

[[full_triggers]]
name = "selector"
paths = ["tools/chooser.py"]
tests = ["tests/test_selection_*.py"]
reason = "the selector's own contract tests cover it"

[[full_triggers]]
name = "root-conftest"
paths = ["tests/conftest.py"]
reason = "fixtures every test uses"

[[full_triggers]]
name = "project"
paths = ["pyproject.toml"]
reason = "pytest options and dependencies"

[[lint_only_tables]]
path = "pyproject.toml"
tables = ["tool.ruff", "tool.pyright", "project.urls"]

[[no_test]]
name = "documentation"
paths = ["docs/**", "*.md"]
reason = "documentation no test reads"

[[no_test]]
name = "changelog-fragments"
paths = ["changelog.d/*"]
reason = "checked by the fold hook"

[[no_test]]
name = "config"
paths = ["config/*"]
reason = "the selection config of this fixture"

[[scanners]]
name = "rules"
tests = ["tests/test_rules_scan.py"]
paths = ["rules/*.txt"]
reason = "reads every rule file"
"""

FILES = {
    "config/test-selection.toml": CONFIG,
    "pyproject.toml": '[project]\nname = "myapp"\nversion = "1.0"\n\n[tool.ruff]\nline-length = 100\n',
    "README.md": "# myapp\n",
    "docs/guide.md": "# Guide\n",
    "rules/base.txt": "rule\n",
    "tools/chooser.py": "def choose():\n    return []\n",
    "data/schema.yml": "key: value\n",
    "src/myapp/__init__.py": "",
    "src/myapp/core.py": "from myapp import util\n\n\ndef greet():\n    return util.word()\n",
    "src/myapp/util.py": "def word():\n    return 'hello'\n",
    "src/myapp/deferred.py": "VALUE = 1\n",
    "src/myapp/patched.py": "def clock():\n    return 0\n",
    "src/myapp/helped.py": "def assist():\n    return 1\n",
    "src/myapp/old.py": "def legacy():\n    return 1\n",
    "tests/conftest.py": "",
    "tests/fixtures/sample.json": "{}\n",
    "tests/support.py": "from myapp.helped import assist\n\n\ndef make():\n    return assist()\n",
    "tests/test_core.py": "from myapp.core import greet\n\n\ndef test_greet():\n    assert greet()\n",
    "tests/test_app.py": '"""App."""\n\nimport myapp.core\n\n\ndef test_app():\n    assert myapp.core\n',
    "tests/test_other.py": "def test_other():\n    assert True\n",
    "tests/test_later.py": "def test_later():\n    from myapp import deferred\n\n    assert deferred.VALUE\n",
    "tests/test_patching.py": (
        "from unittest.mock import patch\n\n\ndef test_clock():\n"
        '    with patch("myapp.patched.clock", return_value=1):\n        pass\n'
    ),
    "tests/test_uses_support.py": "from support import make\n\n\ndef test_make():\n    assert make()\n",
    "tests/test_reads_data.py": (
        "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        'def test_schema():\n    assert (ROOT / "data" / "schema.yml").read_text()\n'
    ),
    "tests/test_fixture_reader.py": 'def load(name):\n    return name\n\n\ndef test_reads():\n    assert load("sample.json")\n',
    "tests/test_rules_scan.py": "def test_rules():\n    assert True\n",
    "tests/test_selection_contract.py": "def test_contract():\n    assert True\n",
    "tests/test_legacy.py": "from myapp.old import legacy\n\n\ndef test_legacy():\n    assert legacy()\n",
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _write(repo: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def commit(repo: Path, files: dict[str, str | None], message: str = "change") -> None:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    commit(root, FILES, "initial")
    return root


def plan(repo: Path, *args: str) -> tuple[int, dict, subprocess.CompletedProcess[str]]:
    out = repo.parent / "plan.json"
    if out.exists():
        out.unlink()
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(repo), "-j", str(out), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    return result.returncode, data, result


def selected(data: dict) -> dict[str, list[dict]]:
    return {item["file"]: item["reasons"] for item in data["selected"]}


def rules_of(reasons: list[dict]) -> set[str]:
    return {r["rule"] for r in reasons}


def assert_every_reason_is_complete(data: dict) -> None:
    for item in data["selected"]:
        assert item["reasons"], item
        for reason in item["reasons"]:
            assert reason["rule"] and reason["changed_path"] and reason["evidence"], reason


def test_given_a_changed_test_file_when_planned_then_it_is_selected_with_the_changed_test_reason(repo: Path):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert selected(data) == {
        "tests/test_other.py": [
            {"rule": "changed-test", "changed_path": "tests/test_other.py", "evidence": "tests/test_other.py"}
        ]
    }


def test_given_a_changed_module_when_planned_then_each_importing_test_is_selected_with_its_import_line(repo: Path):
    commit(repo, {"src/myapp/core.py": "from myapp import util\n\n\ndef greet():\n    return util.word() + '!'\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    chosen = selected(data)
    assert {"rule": "import", "changed_path": "src/myapp/core.py", "evidence": "tests/test_core.py:1"} | {
        "detail": "from myapp.core import greet"
    } in chosen["tests/test_core.py"]
    assert {"rule": "import", "changed_path": "src/myapp/core.py", "evidence": "tests/test_app.py:3"} | {
        "detail": "import myapp.core"
    } in chosen["tests/test_app.py"]
    assert "tests/test_other.py" not in chosen
    assert_every_reason_is_complete(data)


def test_given_an_import_inside_a_test_function_when_its_module_changes_then_the_test_is_selected(repo: Path):
    commit(repo, {"src/myapp/deferred.py": "VALUE = 2\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected(data) == {
        "tests/test_later.py": [
            {
                "rule": "import",
                "changed_path": "src/myapp/deferred.py",
                "evidence": "tests/test_later.py:2",
                "detail": "from myapp import deferred",
            }
        ]
    }


def test_given_a_patch_target_string_when_its_module_changes_then_the_test_is_selected(repo: Path):
    commit(repo, {"src/myapp/patched.py": "def clock():\n    return 1\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    reasons = selected(data)["tests/test_patching.py"]
    assert rules_of(reasons) == {"patch-target"}
    assert reasons[0]["evidence"] == "tests/test_patching.py:5"
    assert list(selected(data)) == ["tests/test_patching.py"]


def test_given_a_module_no_test_imports_when_planned_then_tests_of_its_nearest_importer_are_selected_with_the_chain(
    repo: Path,
):
    commit(repo, {"src/myapp/util.py": "def word():\n    return 'hi'\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    chosen = selected(data)
    assert set(chosen) == {"tests/test_core.py", "tests/test_app.py"}
    for reasons in chosen.values():
        assert rules_of(reasons) == {"nearest-importer"}
        assert reasons[0]["detail"] == "myapp.util <- myapp.core"
        assert reasons[0]["changed_path"] == "src/myapp/util.py"


def test_given_a_changed_test_helper_when_planned_then_tests_importing_it_are_selected(repo: Path):
    commit(repo, {"tests/support.py": "from myapp.helped import assist\n\n\ndef make():\n    return assist() + 1\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected(data) == {
        "tests/test_uses_support.py": [
            {
                "rule": "test-helper",
                "changed_path": "tests/support.py",
                "evidence": "tests/test_uses_support.py:1",
                "detail": "from support import make",
            }
        ]
    }

    commit(repo, {"src/myapp/helped.py": "def assist():\n    return 2\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    reasons = selected(data)["tests/test_uses_support.py"]
    assert reasons[0]["rule"] == "import"
    assert reasons[0]["evidence"] == "tests/support.py:1"
    assert "tests/test_uses_support.py:1" in reasons[0]["detail"]


def test_given_a_path_joined_with_slash_operators_when_its_file_changes_then_the_reading_test_is_selected(repo: Path):
    commit(repo, {"data/schema.yml": "key: other\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected(data) == {
        "tests/test_reads_data.py": [
            {
                "rule": "joined-path",
                "changed_path": "data/schema.yml",
                "evidence": "tests/test_reads_data.py:7",
                "detail": "data/schema.yml",
            }
        ]
    }


def test_given_a_changed_fixture_file_when_planned_then_tests_naming_it_are_selected(repo: Path):
    commit(repo, {"tests/fixtures/sample.json": '{"a": 1}\n'})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    reasons = selected(data)["tests/test_fixture_reader.py"]
    assert reasons == [
        {
            "rule": "fixture-name",
            "changed_path": "tests/fixtures/sample.json",
            "evidence": "tests/test_fixture_reader.py:6",
            "detail": 'assert load("sample.json")',
        }
    ]


def test_given_a_changed_path_matching_a_scanner_row_when_planned_then_the_scanner_test_is_selected(repo: Path):
    commit(repo, {"rules/added.txt": "another rule\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected(data) == {
        "tests/test_rules_scan.py": [
            {
                "rule": "scanner",
                "changed_path": "rules/added.txt",
                "evidence": "config/test-selection.toml [[scanners]] rules: rules/*.txt",
                "detail": "reads every rule file",
            }
        ]
    }


def test_given_an_undeclared_unmapped_path_when_planned_then_it_exits_one_naming_the_path_and_the_remedy(repo: Path):
    commit(repo, {"notes/ideas.txt": "an idea\n", "tests/test_other.py": "def test_other():\n    assert 2\n"})

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["path"] for item in data["unmapped"]] == ["notes/ideas.txt"]
    for text in (result.stderr, result.stdout, data["unmapped"][0]["message"]):
        assert "notes/ideas.txt" in text
        assert "Add a test that reads it" in text
        assert "[[no_test]]" in text
        assert "[[map]]" in text
    assert all(info["count"] == 0 for info in data["shards"].values())


def test_given_only_no_test_paths_when_planned_then_zero_files_are_selected_with_each_declared_reason(repo: Path):
    commit(repo, {"docs/guide.md": "# Guide, revised\n", "changelog.d/thing.fixed.md": "- Fixed a thing.\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["selected"] == []
    assert {item["path"]: (item["rules"], item["note"]) for item in data["changed"]} == {
        "docs/guide.md": (["no_test"], "documentation no test reads"),
        "changelog.d/thing.fixed.md": (["no_test"], "checked by the fold hook"),
    }
    assert f"0 of {data['test_file_count']} test files selected" in result.stdout
    assert "docs/guide.md is no_test (documentation no test reads)" in result.stdout
    assert "changelog.d/thing.fixed.md is no_test (checked by the fold hook)" in result.stdout
    assert all(info["count"] == 0 for info in data["shards"].values())


def test_given_a_global_trigger_path_when_planned_for_a_pull_request_then_the_plan_fails_closed_naming_the_route(
    repo: Path,
):
    commit(repo, {"tests/conftest.py": "import os\n"})

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["full_reasons"] == []
    assert data["unmapped"] == []
    assert [{k: v for k, v in item.items() if k != "message"} for item in data["global_impact"]] == [
        {
            "rule": "global-impact",
            "changed_path": "tests/conftest.py",
            "evidence": "config/test-selection.toml [[full_triggers]] root-conftest: tests/conftest.py",
            "detail": "fixtures every test uses",
        }
    ]
    for text in (result.stderr, result.stdout, data["global_impact"][0]["message"]):
        assert "tests/conftest.py" in text
        assert "never runs the whole suite" in text
        assert "Split the change" in text
        assert "workflow_dispatch" not in text
    assert [(item["path"], item["rules"]) for item in data["changed"]] == [("tests/conftest.py", ["global-impact"])]
    assert all(info["count"] == 0 for info in data["shards"].values())


def test_given_a_global_trigger_path_when_planned_for_a_push_then_mode_is_still_full(repo: Path):
    commit(repo, {"tests/conftest.py": "import os\n"})

    code, data, result = plan(repo, "-e", "push")

    assert code == 0, result.stderr
    assert data["mode"] == "full"
    assert data["global_impact"] == []
    assert data["shards"]["windows"]["count"] == 3
    assert data["shards"]["linux"]["count"] == 1


def test_given_a_bounded_trigger_path_when_planned_for_a_pull_request_then_only_its_declared_tests_are_selected(
    repo: Path,
):
    commit(repo, {"tools/chooser.py": "def choose():\n    return [1]\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["full_reasons"] == []
    assert data["global_impact"] == []
    assert selected(data) == {
        "tests/test_selection_contract.py": [
            {
                "rule": "bounded-trigger",
                "changed_path": "tools/chooser.py",
                "evidence": "config/test-selection.toml [[full_triggers]] selector: tools/chooser.py",
                "detail": "the selector's own contract tests cover it",
            }
        ]
    }
    assert data["shards"]["windows"]["count"] == 1


def test_given_a_bounded_trigger_whose_tests_match_no_file_when_planned_then_the_plan_fails_naming_the_row(
    repo: Path,
):
    unmatched = CONFIG.replace('tests = ["tests/test_selection_*.py"]', 'tests = ["tests/test_missing_*.py"]')
    commit(repo, {"tools/chooser.py": "def choose():\n    return [1]\n", "config/test-selection.toml": unmatched})

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["path"] for item in data["unmapped"]] == ["tools/chooser.py"]
    assert "[[full_triggers]] row selector" in data["unmapped"][0]["message"]
    assert "tools/chooser.py" in result.stderr


def test_given_a_pyproject_change_only_in_tool_ruff_when_planned_then_it_is_not_a_full_trigger(repo: Path):
    commit(repo, {"pyproject.toml": FILES["pyproject.toml"].replace("line-length = 100", "line-length = 120")})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["full_reasons"] == []
    assert [(item["path"], item["rules"]) for item in data["changed"]] == [("pyproject.toml", ["lint-only"])]

    commit(repo, {"pyproject.toml": FILES["pyproject.toml"].replace('version = "1.0"', 'version = "1.1"')})

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [r["changed_path"] for r in data["global_impact"]] == ["pyproject.toml"]


def test_given_a_deleted_module_when_planned_then_tests_importing_it_at_the_base_are_selected(repo: Path):
    commit(repo, {"src/myapp/old.py": None})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert [(item["path"], item["status"]) for item in data["changed"]] == [("src/myapp/old.py", "D")]
    assert selected(data) == {
        "tests/test_legacy.py": [
            {
                "rule": "import",
                "changed_path": "src/myapp/old.py",
                "evidence": "tests/test_legacy.py:1",
                "detail": "from myapp.old import legacy",
            }
        ]
    }


def test_given_a_push_event_when_planned_then_mode_is_full_without_reading_a_diff(repo: Path):
    code, data, result = plan(repo)
    assert code == 2, "a pull request plan of a root commit has no parent to diff against"
    assert "git" in result.stderr

    code, data, result = plan(repo, "-e", "push")

    assert code == 0, result.stderr
    assert data["mode"] == "full"
    assert data["base"] is None
    assert data["changed"] == []
    assert data["full_reasons"][0]["detail"] == "push"
    assert data["shards"]["windows"] == {"count": 3, "shards": ["1/3", "2/3", "3/3"]}


def test_given_a_selection_when_planned_then_the_shard_count_follows_files_per_shard_and_the_cap(repo: Path):
    bulk = {f"tests/test_bulk_{i}.py": f"def test_bulk_{i}():\n    assert True\n" for i in range(7)}
    commit(repo, bulk, "add bulk tests")
    commit(repo, {name: text.replace("True", "1") for name, text in list(bulk.items())[:3]})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert len(data["selected"]) == 3
    assert data["shards"]["windows"] == {"count": 2, "shards": ["1/2", "2/2"]}
    assert data["shards"]["linux"] == {"count": 1, "shards": ["1/1"]}

    commit(repo, {name: text.replace("True", "2") for name, text in bulk.items()})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert len(data["selected"]) == 7
    assert data["shards"]["windows"]["count"] == 3
    assert "Shards: linux 1, windows 3." in result.stdout


def test_given_the_planner_source_when_its_imports_are_read_then_each_is_in_the_standard_library():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])

    assert imported
    assert sorted(imported - set(sys.stdlib_module_names) - {"__future__"}) == []


WEIGHTED_WINDOWS = """\
[shards.windows]
files_per_shard = 2
max_shards = 6
seconds_per_shard = 100
durations = "config/durations-windows.json"
"""


def weighted(repo: Path, table: dict[str, float]) -> None:
    config = CONFIG.replace("[shards.windows]\nfiles_per_shard = 2\nmax_shards = 3\n", WEIGHTED_WINDOWS)
    commit(
        repo,
        {"config/test-selection.toml": config, "config/durations-windows.json": json.dumps(table)},
        "weigh the windows shards",
    )


def test_given_heavy_selected_files_when_planned_then_windows_gets_shards_for_their_measured_seconds(repo: Path):
    weighted(repo, {"tests/test_core.py": 150, "tests/test_app.py": 150, "tests/test_other.py": 1})
    commit(repo, {"src/myapp/core.py": FILES["src/myapp/core.py"] + "\n\ndef extra():\n    return 1\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert set(selected(data)) == {"tests/test_core.py", "tests/test_app.py"}
    assert data["shards"]["windows"] == {"count": 3, "shards": ["1/3", "2/3", "3/3"], "estimated_seconds": 300}
    assert data["shards"]["linux"] == {"count": 1, "shards": ["1/1"]}


def test_given_light_selected_files_when_planned_then_the_file_count_still_sets_the_floor(repo: Path):
    bulk = {f"tests/test_bulk_{i}.py": f"def test_bulk_{i}():\n    assert True\n" for i in range(5)}
    commit(repo, bulk, "add bulk tests")
    weighted(repo, dict.fromkeys(bulk, 1))
    commit(repo, {name: text.replace("True", "1") for name, text in bulk.items()})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert len(data["selected"]) == 5
    assert data["shards"]["windows"]["count"] == 3


def test_given_a_selected_file_missing_from_the_table_when_planned_then_it_weighs_the_table_mean(repo: Path):
    weighted(repo, {"tests/test_core.py": 50, "tests/test_app.py": 250})
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert set(selected(data)) == {"tests/test_other.py"}
    assert data["shards"]["windows"]["estimated_seconds"] == 150
    assert data["shards"]["windows"]["count"] == 2


def test_given_a_duration_table_when_a_push_is_planned_then_full_mode_keeps_the_cap(repo: Path):
    weighted(repo, {"tests/test_core.py": 5000})

    code, data, result = plan(repo, "-e", "push")

    assert code == 0, result.stderr
    assert data["mode"] == "full"
    assert data["shards"]["windows"] == {"count": 6, "shards": [f"{i}/6" for i in range(1, 7)]}


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("seconds_per_shard = 100\n", "", "seconds_per_shard"),
        ("durations-windows.json", "missing.json", "missing.json"),
    ],
    ids=["no-budget", "no-table"],
)
def test_given_a_broken_duration_setting_when_planned_then_the_config_is_refused(
    repo: Path, old: str, new: str, message: str
):
    weighted(repo, {"tests/test_core.py": 1})
    config = repo / "config" / "test-selection.toml"
    config.write_text(config.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")

    code, _, result = plan(repo)

    assert code == 2
    assert message in result.stderr


def test_given_junit_reports_when_durations_are_recorded_then_the_plan_weighs_each_file_by_them(repo: Path):
    weighted(repo, {"tests/test_core.py": 1})
    reports = []
    runs = [
        [("tests.test_core", 120.25), ("tests.test_app", 30.0), ("", 0.0)],
        [("tests.test_core", 60.0), ("tests.test_app.TestApp", 10.0), ("tests.test_gone", 4.0)],
    ]
    for index, cases in enumerate(runs):
        body = "".join(f'<testcase classname="{name}" name="case" time="{seconds}"/>' for name, seconds in cases)
        report = repo.parent / f"junit-{index}.xml"
        report.write_text(f'<testsuites><testsuite name="pytest">{body}</testsuite></testsuites>', encoding="utf-8")
        reports.append(str(report))

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "record-durations", "-r", str(repo), "-o", "windows", "-x", *reports],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    table = json.loads((repo / "config" / "durations-windows.json").read_text(encoding="utf-8"))
    assert table == {"tests/test_app.py": 40.0, "tests/test_core.py": 180.2}
    assert "tests.test_gone" in result.stderr

    commit(repo, {"src/myapp/core.py": FILES["src/myapp/core.py"] + "\n\ndef extra():\n    return 1\n"})
    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["shards"]["windows"]["count"] == 3


def test_given_junit_reports_when_durations_are_recorded_then_the_per_test_table_holds_the_slow_tests_by_node_id(
    repo: Path,
):
    per_test = 'test_durations = "config/test-seconds-windows.json"\nmin_test_seconds = 1.0\n'
    config = CONFIG.replace("[shards.windows]\nfiles_per_shard = 2\nmax_shards = 3\n", WEIGHTED_WINDOWS + per_test)
    commit(
        repo,
        {"config/test-selection.toml": config, "config/durations-windows.json": json.dumps({"tests/test_core.py": 1})},
        "weigh the windows shards by test",
    )
    cases = [
        ("tests.test_core", "test_slow[x]", 120.0),
        ("tests.test_app.TestApp", "test_class", 10.0),
        ("tests.test_core", "test_quick", 0.25),
        ("tests.test_app", "test_quicker", 0.75),
        ("", "tests.test_core", 0.0),
    ]
    body = "".join(f'<testcase classname="{c}" name="{n}" time="{s}"/>' for c, n, s in cases)
    report = repo.parent / "junit.xml"
    report.write_text(f'<testsuites><testsuite name="pytest">{body}</testsuite></testsuites>', encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "record-durations", "-r", str(repo), "-o", "windows", "-x", str(report)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    table = json.loads((repo / "config" / "test-seconds-windows.json").read_text(encoding="utf-8"))
    assert table == {
        "default_seconds": 0.5,
        "tests": {"tests/test_app.py::TestApp::test_class": 10.0, "tests/test_core.py::test_slow[x]": 120.0},
    }
    files = json.loads((repo / "config" / "durations-windows.json").read_text(encoding="utf-8"))
    assert files == {"tests/test_app.py": 10.8, "tests/test_core.py": 120.2}


@pytest.mark.parametrize("value", ["-1", '"one"'], ids=["negative", "not-a-number"])
def test_given_a_broken_per_test_floor_when_planned_then_the_config_is_refused(repo: Path, value: str):
    per_test = f'test_durations = "config/test-seconds-windows.json"\nmin_test_seconds = {value}\n'
    config = CONFIG.replace("[shards.windows]\nfiles_per_shard = 2\nmax_shards = 3\n", WEIGHTED_WINDOWS + per_test)
    commit(
        repo,
        {"config/test-selection.toml": config, "config/durations-windows.json": json.dumps({"tests/test_core.py": 1})},
        "weigh the windows shards by test",
    )

    code, _, result = plan(repo)

    assert code == 2
    assert "min_test_seconds" in result.stderr
