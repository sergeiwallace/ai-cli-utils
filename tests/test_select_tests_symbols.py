"""Symbol hubs in the test-selection planner, driven through its command line.

The temporary repository declares ``src/myapp/cli.py`` a symbol hub, so a change to it
selects by the top-level definitions the diff touches rather than by every importer.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_tests.py"

CONFIG = """\
symbol_hubs = ["src/myapp/cli.py"]

[tree]
test_files = ["tests/**/test_*.py"]
helpers = ["tests/**/*.py"]
import_roots = ["src", "tests", "."]
fixture_dirs = ["tests/fixtures"]
conftest = "tests/conftest.py"

[symbols]
caller_depth = 3
reference_roots = ["src", "tests"]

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

HUB = """\
import click
import typing

from myapp import engine
from myapp.engine import LEGACY
from myapp.engine import OLD_NAME
from myapp.engine import Shape
from myapp.engine import Kind
from myapp.engine import DROPPED, UNTESTED

PROBE = "probe"
LIMIT = 3
RETIRED_TABLE = {"a": 1}

if engine.READY:
    MODE = "ready"


def helper():
    return LIMIT


def orphan():
    return 1


def uses_orphan():
    return orphan()


def lonely_helper():
    return 2


def untested_caller():
    return lonely_helper()


def boot():
    return PROBE


@click.group()
def cli():
    pass


@cli.command("close-window")
def shut():
    return helper()


def deep_helper():
    return 7


def middle():
    return deep_helper()


def tested_top():
    return middle()


def obsolete():
    return 5


def retired():
    return 6


def level_two():
    return untested_caller()


def level_three():
    return level_two()


def tested_level_four():
    return level_three()


def typed(value: "Shape") -> int:
    return 1


def typed_again(value: Shape) -> Shape:
    return value


def make_kind(value: Kind) -> Kind:
    return Kind()
"""

FILES = {
    "config/test-selection.toml": CONFIG,
    "src/myapp/__init__.py": "",
    "src/myapp/engine.py": (
        "READY = True\nLEGACY = 1\nOLD_NAME = 3\nDROPPED = 4\nUNTESTED = 5\n\n\nclass Shape:\n    pass\n\n\nclass Kind:\n    pass\n"
    ),
    "src/myapp/cli.py": HUB,
    "src/myapp/models.py": "class Shape:\n    pass\n\n\nclass Kind:\n    pass\n",
    "src/myapp/extra.py": "from myapp.cli import OLD_NAME, retired\n\n\ndef use():\n    return retired() + OLD_NAME\n",
    "tests/conftest.py": (
        "from unittest.mock import patch\n\nfrom myapp.cli import PROBE\n\n\n"
        'def pytest_configure(config):\n    patch("myapp.cli.boot", return_value=PROBE)\n'
    ),
    "tests/test_helper.py": "from myapp.cli import helper\n\n\ndef test_helper():\n    assert helper() == 3\n",
    "tests/test_commands.py": (
        "from myapp import cli as app\n\n\ndef test_close(runner):\n"
        '    assert runner.invoke(app.cli, ["close-window"])\n'
    ),
    "tests/test_limit.py": "import myapp.cli\n\n\ndef test_limit():\n    assert myapp.cli.LIMIT == 3\n",
    "tests/test_uses_orphan.py": "from myapp.cli import uses_orphan\n\n\ndef test_orphan():\n    assert uses_orphan()\n",
    "tests/test_plain_importer.py": "import myapp.cli\n\n\ndef test_imported():\n    assert myapp.cli\n",
    "tests/test_top.py": "from myapp.cli import tested_top\n\n\ndef test_top():\n    assert tested_top()\n",
    "tests/test_level_four.py": (
        "from myapp.cli import tested_level_four\n\n\ndef test_four():\n    assert tested_level_four()\n"
    ),
    "tests/test_make_kind.py": "from myapp.cli import make_kind\n\n\ndef test_make_kind():\n    assert make_kind(None)\n",
    "tests/test_unrelated.py": "def helper():\n    return 1\n\n\ndef test_helper():\n    assert helper()\n",
}

HUB_IMPORTERS = {
    "tests/test_helper.py",
    "tests/test_commands.py",
    "tests/test_limit.py",
    "tests/test_uses_orphan.py",
    "tests/test_plain_importer.py",
    "tests/test_top.py",
    "tests/test_level_four.py",
    "tests/test_make_kind.py",
}


def line_of(needle: str) -> int:
    return next(i for i, line in enumerate(HUB.splitlines(), 1) if needle in line)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def commit(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", "change")


def change_hub(repo: Path, old: str, new: str) -> None:
    assert old in HUB
    commit(repo, {"src/myapp/cli.py": HUB.replace(old, new, 1)})


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    commit(root, FILES)
    return root


def plan(repo: Path) -> tuple[int, dict, subprocess.CompletedProcess[str]]:
    out = repo.parent / "plan.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(repo), "-j", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, json.loads(out.read_text(encoding="utf-8")), result


def selected(data: dict) -> dict[str, list[dict]]:
    return {item["file"]: item["reasons"] for item in data["selected"]}


def test_given_a_changed_function_in_a_symbol_hub_when_planned_then_only_tests_naming_it_are_selected(repo: Path):
    change_hub(repo, "    return LIMIT\n", "    return LIMIT + 1\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    line = line_of("return LIMIT")
    assert selected(data) == {
        "tests/test_helper.py": [
            {
                "rule": "symbol",
                "changed_path": "src/myapp/cli.py",
                "evidence": "tests/test_helper.py:1",
                "detail": f"symbol helper changed (line {line})",
            }
        ]
    }


def test_given_a_changed_click_command_when_planned_then_tests_passing_its_command_name_are_selected(repo: Path):
    change_hub(repo, "    return helper()\n", "    return helper() + 1\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    line = line_of("return helper()")
    assert selected(data) == {
        "tests/test_commands.py": [
            {
                "rule": "command-name",
                "changed_path": "src/myapp/cli.py",
                "evidence": "tests/test_commands.py:5",
                "detail": f"command close-window changed; symbol shut changed (line {line})",
            }
        ]
    }


def test_given_a_changed_module_constant_when_planned_then_tests_naming_its_users_are_selected(repo: Path):
    change_hub(repo, "LIMIT = 3\n", "LIMIT = 4\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    line = line_of("LIMIT = 3")
    chosen = selected(data)
    assert set(chosen) == {"tests/test_limit.py", "tests/test_helper.py"}
    assert chosen["tests/test_limit.py"][0]["detail"] == f"name LIMIT changed (line {line})"
    assert chosen["tests/test_helper.py"][0]["detail"] == f"name LIMIT changed (line {line}); used by helper"


def test_given_a_changed_def_no_test_names_when_planned_then_tests_naming_its_callers_are_selected(repo: Path):
    change_hub(repo, "    return 1\n", "    return 10\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    line = line_of("    return 1")
    assert selected(data) == {
        "tests/test_uses_orphan.py": [
            {
                "rule": "symbol",
                "changed_path": "src/myapp/cli.py",
                "evidence": "tests/test_uses_orphan.py:1",
                "detail": f"symbol orphan changed (line {line}); caller chain orphan <- uses_orphan named",
            }
        ]
    }


def test_given_a_changed_def_with_no_tested_caller_when_planned_then_it_fails_naming_the_symbol(repo: Path):
    change_hub(repo, "    return 2\n", "    return 20\n")

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    line = line_of("    return 2")
    assert [(item["path"], item["symbol"]) for item in data["unmapped"]] == [("src/myapp/cli.py", "lonely_helper")]
    message = data["unmapped"][0]["message"]
    assert f"symbol lonely_helper changed (line {line})" in message
    assert "lonely_helper" in result.stderr


def test_given_a_module_level_if_statement_change_in_a_hub_when_planned_then_every_hub_importer_is_selected(
    repo: Path,
):
    commit(repo, {"tests/conftest.py": "def pytest_configure(config):\n    return None\n"})
    change_hub(repo, "if engine.READY:\n", "if engine.READY and LIMIT:\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    line = line_of("if engine.READY")
    chosen = selected(data)
    assert set(chosen) == HUB_IMPORTERS
    for reasons in chosen.values():
        assert {r["detail"] for r in reasons} == {f"module-level statement changed at line {line}"}


def test_given_a_name_the_root_conftest_imports_when_it_changes_then_the_pull_request_plan_fails_closed(repo: Path):
    change_hub(repo, 'PROBE = "probe"\n', 'PROBE = "probe-2"\n')

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [{k: v for k, v in item.items() if k != "message"} for item in data["global_impact"]] == [
        {
            "rule": "global-impact",
            "changed_path": "src/myapp/cli.py",
            "evidence": "tests/conftest.py:7",
            "detail": (
                f"tests/conftest.py pytest_configure, a pytest hook, reaches PROBE, changed (line {line_of('PROBE =')})"
            ),
        }
    ]

    probe_changed = HUB.replace('PROBE = "probe"\n', 'PROBE = "probe-2"\n')
    commit(repo, {"src/myapp/cli.py": probe_changed.replace("    return PROBE\n", "    return PROBE * 2\n")})

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["global_impact"] == []
    assert [(item["path"], item.get("symbol")) for item in data["unmapped"]] == [("src/myapp/cli.py", "boot")]


def test_given_a_comment_only_change_in_a_hub_when_planned_then_nothing_is_selected_for_it(repo: Path):
    change_hub(repo, "def helper():\n    return LIMIT\n", "def helper():\n    # the limit\n\n    return LIMIT\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["selected"] == []
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["symbol"], 0)
    ]


def test_given_a_deleted_def_nothing_names_when_planned_then_it_maps_with_a_deleted_unreferenced_reason(repo: Path):
    change_hub(repo, "def obsolete():\n    return 5\n\n\n", "")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["selected"] == []
    assert data["unmapped"] == []
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["deleted-unreferenced"], 0)
    ]


def test_given_a_deleted_binding_nothing_names_when_planned_then_it_maps_with_a_deleted_unreferenced_reason(
    repo: Path,
):
    change_hub(repo, 'RETIRED_TABLE = {"a": 1}\n', "")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert (data["selected"], data["unmapped"]) == ([], [])
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["deleted-unreferenced"], 0)
    ]


def test_given_a_deleted_binding_still_named_at_head_when_planned_then_it_fails_naming_it(repo: Path):
    change_hub(repo, "LIMIT = 3\n", "")

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [(item["path"], item["symbol"]) for item in data["unmapped"]] == [("src/myapp/cli.py", "LIMIT")]
    assert "still names it" in data["unmapped"][0]["message"]


def test_given_a_deleted_def_still_named_at_head_when_planned_then_it_fails_naming_the_symbol(repo: Path):
    change_hub(repo, "def retired():\n    return 6\n\n\n", "")

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [(item["path"], item["symbol"]) for item in data["unmapped"]] == [("src/myapp/cli.py", "retired")]
    assert "src/myapp/extra.py:1 still names it" in data["unmapped"][0]["message"]
    assert "retired" in result.stderr


def test_given_a_def_moved_out_and_called_qualified_when_planned_then_it_maps_with_a_deleted_unreferenced_reason(
    repo: Path,
):
    moved = HUB.replace("def obsolete():\n    return 5\n\n\n", "", 1)
    moved = moved.replace("def orphan():\n    return 1\n", "def orphan():\n    return engine.obsolete()\n", 1)
    commit(repo, {"src/myapp/cli.py": moved})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["unmapped"] == []
    assert list(selected(data)) == ["tests/test_uses_orphan.py"]
    rules = {rule for item in data["changed"] if item["path"] == "src/myapp/cli.py" for rule in item["rules"]}
    assert "deleted-unreferenced" in rules


def test_given_a_deleted_constant_nothing_names_when_planned_then_it_maps_with_a_deleted_unreferenced_reason(
    repo: Path,
):
    commit(repo, {"src/myapp/cli.py": HUB.replace('PROBE = "probe"\n', 'PROBE = "probe"\nSPARE = 9\n', 1)})
    commit(repo, {"src/myapp/cli.py": HUB})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert (data["selected"], data["unmapped"]) == ([], [])
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["deleted-unreferenced"], 0)
    ]


def test_given_a_deleted_constant_still_named_in_the_hub_when_planned_then_it_fails_naming_it(repo: Path):
    change_hub(repo, "LIMIT = 3\n", "")

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert ("src/myapp/cli.py", "LIMIT") in [(item["path"], item["symbol"]) for item in data["unmapped"]]
    assert "still names it" in next(item["message"] for item in data["unmapped"] if item["symbol"] == "LIMIT")


def test_given_an_untested_helper_whose_caller_is_untested_when_planned_then_tests_of_the_first_tested_ancestor_are_selected_with_the_chain(
    repo: Path,
):
    change_hub(repo, "    return 7\n", "    return 70\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    line = line_of("    return 7")
    assert selected(data) == {
        "tests/test_top.py": [
            {
                "rule": "symbol",
                "changed_path": "src/myapp/cli.py",
                "evidence": "tests/test_top.py:1",
                "detail": f"symbol deep_helper changed (line {line}); caller chain deep_helper <- middle <- tested_top named",
            }
        ]
    }


def test_given_no_tested_ancestor_within_the_depth_cap_when_planned_then_it_fails_naming_the_symbol(repo: Path):
    change_hub(repo, "    return 2\n", "    return 20\n")

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["selected"] == []
    assert [(item["path"], item["symbol"]) for item in data["unmapped"]] == [("src/myapp/cli.py", "lonely_helper")]
    assert "a caller within 3 calls of it" in data["unmapped"][0]["message"]

    commit(repo, {"config/test-selection.toml": CONFIG.replace("caller_depth = 3", "caller_depth = 4")})
    change_hub(repo, "    return 2\n", "    return 21\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert list(selected(data)) == ["tests/test_level_four.py"]


def test_given_a_removed_import_name_nothing_names_when_planned_then_it_maps_with_a_deleted_unreferenced_reason(
    repo: Path,
):
    change_hub(repo, "from myapp.engine import LEGACY\n", "")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert (data["selected"], data["unmapped"]) == ([], [])
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["deleted-unreferenced"], 0)
    ]


def test_given_a_removed_import_name_still_named_when_planned_then_it_fails_naming_it(repo: Path):
    change_hub(repo, "from myapp.engine import OLD_NAME\n", "")

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [(item["path"], item["symbol"]) for item in data["unmapped"]] == [("src/myapp/cli.py", "OLD_NAME")]
    assert "src/myapp/extra.py:1 still names it" in data["unmapped"][0]["message"]
    assert "OLD_NAME" in result.stderr


def test_given_an_import_used_only_in_annotations_when_it_changes_then_it_maps_with_an_annotation_only_reason(
    repo: Path,
):
    change_hub(repo, "from myapp.engine import Shape\n", "from myapp.models import Shape\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert (data["selected"], data["unmapped"]) == ([], [])
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["annotation-only"], 0)
    ]


def test_given_an_import_used_at_runtime_and_in_annotations_when_it_changes_then_its_users_are_walked(repo: Path):
    change_hub(repo, "from myapp.engine import Kind\n", "from myapp.models import Kind\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    line = line_of("from myapp.engine import Kind")
    assert data["unmapped"] == []
    assert selected(data) == {
        "tests/test_make_kind.py": [
            {
                "rule": "symbol",
                "changed_path": "src/myapp/cli.py",
                "evidence": "tests/test_make_kind.py:1",
                "detail": f"name Kind changed (line {line}); used by make_kind",
            }
        ]
    }


def test_given_a_failing_symbol_listed_in_a_map_row_when_planned_then_the_row_maps_it(repo: Path):
    declared = CONFIG + (
        '\n[[map]]\nname = "lonely"\npaths = ["src/myapp/cli.py"]\ntests = ["tests/test_top.py"]\n'
        'symbols = ["lonely_helper"]\nreason = "the top-level test exercises it"\n'
    )
    commit(repo, {"config/test-selection.toml": declared})
    change_hub(repo, "    return 2\n", "    return 20\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["unmapped"] == []
    reasons = selected(data)["tests/test_top.py"]
    assert [(r["rule"], r["evidence"]) for r in reasons] == [
        ("map", "config/test-selection.toml [[map]] lonely: lonely_helper")
    ]
    assert reasons[0]["detail"].endswith("; the top-level test exercises it")


def test_given_a_symbols_map_row_without_a_reason_when_loaded_then_the_plan_fails_naming_the_row(repo: Path):
    unreasoned = CONFIG + (
        '\n[[map]]\nname = "lonely"\npaths = ["src/myapp/cli.py"]\ntests = ["tests/test_top.py"]\n'
        'symbols = ["lonely_helper"]\nreason = ""\n'
    )
    commit(repo, {"config/test-selection.toml": unreasoned})
    change_hub(repo, "    return 2\n", "    return 20\n")
    out = repo.parent / "plan.json"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(repo), "-j", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "[[map]] row 1 (lonely) needs a name and a reason" in result.stderr
    assert not out.exists()


def test_given_a_multi_name_import_that_loses_one_name_when_planned_then_its_unchanged_names_are_not_reported_changed(
    repo: Path,
):
    change_hub(repo, "from myapp.engine import DROPPED, UNTESTED\n", "from myapp.engine import UNTESTED\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["unmapped"] == []
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["deleted-unreferenced"], 0)
    ]


def test_given_an_import_restated_without_changing_what_it_binds_when_planned_then_nothing_is_selected_for_it(
    repo: Path,
):
    change_hub(repo, "from myapp.engine import Shape\n", "from myapp.engine import Shape as Shape\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert (data["mode"], data["selected"], data["unmapped"]) == ("selected", [], [])
    assert [(item["path"], item["rules"], item["selects"]) for item in data["changed"]] == [
        ("src/myapp/cli.py", ["symbol"], 0)
    ]


def test_given_a_hub_import_moved_into_type_checking_while_used_at_runtime_when_planned_then_it_is_reported_changed(
    repo: Path,
):
    change_hub(repo, "from myapp.engine import Kind\n", "if typing.TYPE_CHECKING:\n    from myapp.engine import Kind\n")

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    reasons = selected(data).get("tests/test_make_kind.py", [])
    assert [r["rule"] for r in reasons] == ["symbol"]
    assert reasons[0]["detail"].startswith("name Kind changed (")
    assert reasons[0]["detail"].endswith("; used by make_kind")
