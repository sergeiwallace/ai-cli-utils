"""Pull request plans for a name the root conftest uses and for the selection plugin (D-12).

Each test commits a change to a small repository whose ``tests/conftest.py`` reaches its
``src/myapp`` modules through autouse fixtures, a hook, import-time code, plain fixtures and
helpers, runs ``scripts/select_tests.py plan`` as a subprocess, and reads the JSON plan it writes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import test_select_tests_merge_queue as merge_queue
from test_select_tests_merge_queue import FakeGitHub, Queue, captured_body, records
from test_select_tests_merge_queue import plan as queue_plan

github = merge_queue.github

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "select_tests.py"

CONFIG = """\
symbol_hubs = ["src/myapp/main.py"]

[tree]
test_files = ["tests/**/test_*.py"]
helpers = ["tests/**/*.py"]
import_roots = ["src", "tests", "."]
fixture_dirs = []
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

[[full_triggers]]
name = "selection-plugin"
paths = ["pytest_select_plan.py"]
tests = ["tests/test_pytest_select_plan.py"]
reason = "the plugin's own tests drive it through pytest"

[[full_triggers]]
name = "pytest-plugins"
paths = ["pytest_*.py"]
reason = "a root pytest plugin runs for every test"

[[no_test]]
name = "config"
paths = ["config/*"]
reason = "the selection config of this fixture"
"""

MAIN = """\
PROBE_CMD = "echo probe"


def _auto_update():
    return None


def _probe_shell():
    return "sh"


def cli(argv):
    return " ".join(argv)


def unrelated():
    return 1
"""

ENGINE = """\
from myapp import deep

MARKER = "slow: slow tests"

if deep.FLAG:
    SETTING = 1


def ready():
    return True


def speak():
    return "hi"


if __name__ == "__main__":
    print(speak())
"""

DEEP = """\
FLAG = True

if FLAG:
    LEVEL = 2
"""

LAZY = """\
if True:
    LAZY = 1


def load():
    return LAZY
"""

CONFTEST = """\
from unittest.mock import patch

import pytest

from myapp import engine
from myapp.extras import *
from myapp.main import PROBE_CMD

READY = engine.ready()


def run_cli(argv):
    from myapp.main import cli

    with patch("myapp.main._auto_update"):
        return cli(argv)


def invoke_twice(argv):
    return run_cli(argv), run_cli(argv)


def lookup(name):
    from myapp import dyn

    return getattr(dyn, name)


def everything():
    from myapp import whole

    return vars(whole)


def lazy_value():
    from myapp import lazy

    return lazy.load()


@pytest.fixture
def cli_result():
    return invoke_twice(["hello"])


@pytest.fixture
def wrapped(cli_result):
    return cli_result


@pytest.fixture(autouse=True)
def _quiet_updates():
    with patch("myapp.main._auto_update"):
        yield


@pytest.fixture(autouse=True)
def _probe(monkeypatch):
    from myapp import main

    monkeypatch.setattr(main, "_probe_shell", lambda: PROBE_CMD)


def pytest_configure(config):
    config.addinivalue_line("markers", engine.MARKER)
"""

FILES = {
    "config/test-selection.toml": CONFIG,
    "pytest_select_plan.py": "def pytest_collection_modifyitems(items):\n    return None\n",
    "pytest_memory_guard.py": "def pytest_configure(config):\n    return None\n",
    "src/myapp/__init__.py": "",
    "src/myapp/main.py": MAIN,
    "src/myapp/engine.py": ENGINE,
    "src/myapp/deep.py": DEEP,
    "src/myapp/lazy.py": LAZY,
    "src/myapp/extras.py": "def extra():\n    return 1\n",
    "src/myapp/dyn.py": "def dynamic():\n    return 1\n",
    "src/myapp/whole.py": "def part():\n    return 1\n",
    "tests/conftest.py": CONFTEST,
    "tests/helpers/__init__.py": "",
    "tests/helpers/cli_helpers.py": "from conftest import run_cli\n\n\ndef run_hello():\n    return run_cli(['hello'])\n",
    "tests/test_run.py": "from conftest import run_cli\n\n\ndef test_run():\n    assert run_cli(['a']) == 'a'\n",
    "tests/test_fixture.py": "def test_fixture(cli_result):\n    assert cli_result\n",
    "tests/test_wrapped.py": "def test_wrapped(wrapped):\n    assert wrapped\n",
    "tests/test_usefixtures.py": (
        "import pytest\n\n\n@pytest.mark.usefixtures('cli_result')\ndef test_used():\n    assert True\n"
    ),
    "tests/test_via_helper.py": (
        "from helpers.cli_helpers import run_hello\n\n\ndef test_hello():\n    assert run_hello() == 'hello'\n"
    ),
    "tests/test_cli_self_parsing.py": "from myapp.main import cli\n\n\ndef test_cli():\n    assert cli(['x']) == 'x'\n",
    "tests/test_engine.py": "from myapp.engine import speak\n\n\ndef test_speak():\n    assert speak() == 'hi'\n",
    "tests/test_lazy.py": "from myapp.lazy import load\n\n\ndef test_load():\n    assert load() == 1\n",
    "tests/test_lazy_value.py": "from conftest import lazy_value\n\n\ndef test_lazy_value():\n    assert lazy_value() == 1\n",
    "tests/test_pytest_select_plan.py": "def test_plugin():\n    assert True\n",
    "tests/test_unrelated.py": "def test_unrelated():\n    assert True\n",
}

CLI_REACH = {
    "tests/test_run.py",
    "tests/test_fixture.py",
    "tests/test_wrapped.py",
    "tests/test_usefixtures.py",
    "tests/test_via_helper.py",
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


def edit(path: str, old: str, new: str) -> dict[str, str]:
    assert old in FILES[path]
    return {path: FILES[path].replace(old, new, 1)}


def init(root: Path, files: dict[str, str]) -> Path:
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "commit.gpgsign", "false")
    commit(root, files)
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init(tmp_path / "myproject", FILES)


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


def conftest_line(needle: str) -> int:
    return next(i for i, line in enumerate(CONFTEST.splitlines(), 1) if needle in line)


def test_given_a_change_to_the_body_of_cli_when_planned_then_the_conftest_helper_callers_and_its_own_tests_are_selected(
    repo: Path,
):
    commit(repo, edit("src/myapp/main.py", '    return " ".join(argv)\n', '    return ",".join(argv)\n'))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    assert data["unmapped"] == []
    chosen = selected(data)
    assert set(chosen) == CLI_REACH | {"tests/test_cli_self_parsing.py"}
    for test in CLI_REACH:
        rules = {reason["rule"] for reason in chosen[test]}
        assert rules == {"conftest-reach"}, test
    run_reason = chosen["tests/test_run.py"][0]
    assert run_reason["changed_path"] == "src/myapp/main.py"
    assert run_reason["evidence"] == "tests/test_run.py:1"
    assert "run_cli" in run_reason["detail"] and "cli" in run_reason["detail"]
    assert {reason["rule"] for reason in chosen["tests/test_cli_self_parsing.py"]} == {"symbol"}
    assert data["shards"]["linux"]["count"] == 1


@pytest.mark.parametrize(
    ("path", "old", "new", "name", "unit"),
    [
        ("src/myapp/main.py", "def _auto_update():\n", "def _auto_update_once():\n", "_auto_update", "_quiet_updates"),
        ("src/myapp/main.py", "def _probe_shell():\n", "def _probe_sh():\n", "_probe_shell", "_probe"),
        ("src/myapp/main.py", 'PROBE_CMD = "echo probe"\n', 'PROBE_CMD = "echo"\n', "PROBE_CMD", "_probe"),
        (
            "src/myapp/engine.py",
            'MARKER = "slow: slow tests"\n',
            'MARKER = "slow: slow"\n',
            "MARKER",
            "pytest_configure",
        ),
        ("src/myapp/engine.py", "    return True\n", "    return False\n", "ready", "import-time code"),
    ],
)
def test_given_a_name_an_autouse_fixture_a_hook_or_import_time_code_reaches_when_planned_then_it_fails_closed_as_global(
    repo: Path, path: str, old: str, new: str, name: str, unit: str
):
    commit(repo, edit(path, old, new))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == [path]
    impact = data["global_impact"][0]
    assert impact["rule"] == "global-impact"
    assert impact["evidence"].startswith("tests/conftest.py:")
    assert name in impact["detail"] and unit in impact["detail"]
    assert name in result.stderr
    assert all(info["count"] == 0 for info in data["shards"].values())


@pytest.mark.parametrize(
    ("path", "old", "new", "line"),
    [
        ("src/myapp/engine.py", "if deep.FLAG:\n", "if deep.FLAG or MARKER:\n", 5),
        ("src/myapp/deep.py", "if FLAG:\n", "if not FLAG:\n", 3),
    ],
)
def test_given_a_module_level_statement_change_in_a_module_the_conftest_imports_when_planned_then_it_fails_closed_as_global(
    repo: Path, path: str, old: str, new: str, line: int
):
    commit(repo, edit(path, old, new))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == [path]
    assert f"module-level statement changed at line {line}" in data["global_impact"][0]["detail"]


def test_given_an_edit_under_the_main_guard_of_a_module_the_conftest_imports_when_planned_then_it_selects_its_importers(
    repo: Path,
):
    commit(repo, edit("src/myapp/engine.py", "    print(speak())\n", "    print(ready())\n"))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["global_impact"] == []
    assert "tests/test_engine.py" in selected(data)


def test_given_a_main_guard_that_gains_an_else_branch_in_a_module_the_conftest_imports_when_planned_then_it_fails_closed(
    repo: Path,
):
    commit(repo, edit("src/myapp/engine.py", "    print(speak())\n", "    print(speak())\nelse:\n    SETTING = 2\n"))

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == ["src/myapp/engine.py"]


def test_given_a_module_level_statement_change_in_a_module_imported_only_inside_a_helper_when_planned_then_it_selects(
    repo: Path,
):
    commit(repo, edit("src/myapp/lazy.py", "if True:\n", "if 1:\n"))

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["global_impact"] == []
    assert {"tests/test_lazy.py", "tests/test_lazy_value.py"} <= set(selected(data))


@pytest.mark.parametrize(
    ("path", "construct"),
    [
        ("src/myapp/extras.py", "star import"),
        ("src/myapp/dyn.py", "computed attribute"),
        ("src/myapp/whole.py", "module object"),
    ],
)
def test_given_a_change_to_a_module_the_conftest_reaches_unresolvably_when_planned_then_it_fails_closed_as_unknown(
    repo: Path, path: str, construct: str
):
    commit(repo, {path: FILES[path].replace("return 1", "return 2")})

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["global_impact"] == []
    assert [item["path"] for item in data["unmapped"]] == [path]
    message = data["unmapped"][0]["message"]
    assert "unknown impact" in message and construct in message and "tests/conftest.py:" in message


def shipped_repo(root: Path) -> Path:
    shipped = (REPO / "config" / "test-selection.toml").read_text(encoding="utf-8")
    files = {
        "config/test-selection.toml": shipped,
        **{
            f"config/test-durations-{os_name}.json": (REPO / "config" / f"test-durations-{os_name}.json").read_text(
                encoding="utf-8"
            )
            for os_name in ("linux", "macos", "windows")
        },
        "pytest_select_plan.py": FILES["pytest_select_plan.py"],
        "pytest_memory_guard.py": FILES["pytest_memory_guard.py"],
        "pytest_terminal_group.py": "def pytest_terminal_summary(terminalreporter):\n    return None\n",
        "tests/test_pytest_select_plan.py": FILES["tests/test_pytest_select_plan.py"],
        "tests/test_pytest_memory_guard.py": "def test_guard():\n    assert True\n",
        "tests/test_pytest_ci_shard.py": "def test_shard():\n    assert True\n",
        "tests/test_pytest_terminal_group.py": "def test_group():\n    assert True\n",
        "tests/test_select_tests_run.py": "def test_run():\n    assert True\n",
        "tests/test_unrelated.py": FILES["tests/test_unrelated.py"],
    }
    return init(root, files)


def test_given_a_change_to_the_selection_plugin_under_the_shipped_config_when_planned_then_its_own_tests_are_selected(
    tmp_path: Path,
):
    repo = shipped_repo(tmp_path / "myproject")
    commit(repo, {"pytest_select_plan.py": "def pytest_collection_modifyitems(items):\n    items[:] = items\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    chosen = selected(data)
    assert "tests/test_pytest_select_plan.py" in chosen
    assert "tests/test_unrelated.py" not in chosen
    assert "bounded-trigger" in {reason["rule"] for reason in chosen["tests/test_pytest_select_plan.py"]}

    commit(repo, {"pytest_terminal_group.py": "def pytest_terminal_summary(terminalreporter):\n    return 1\n"})

    code, data, result = plan(repo)

    assert code == 1
    assert [item["changed_path"] for item in data["global_impact"]] == ["pytest_terminal_group.py"]


def test_given_a_change_to_the_shard_plugin_under_the_shipped_config_when_planned_then_its_own_tests_are_selected(
    tmp_path: Path,
):
    repo = shipped_repo(tmp_path / "myproject")
    commit(repo, {"pytest_ci_shard.py": "def pytest_collection_modifyitems(config, items):\n    items[:] = items\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    chosen = selected(data)
    assert set(chosen) == {
        "tests/test_pytest_ci_shard.py",
        "tests/test_pytest_terminal_group.py",
        "tests/test_pytest_select_plan.py",
    }
    for reasons in chosen.values():
        assert "bounded-trigger" in {reason["rule"] for reason in reasons}


def test_given_a_change_to_the_memory_guard_under_the_shipped_config_when_planned_then_the_bounded_set_is_selected(
    tmp_path: Path,
):
    repo = shipped_repo(tmp_path / "myproject")
    commit(repo, {"pytest_memory_guard.py": "def pytest_configure(config):\n    return 1\n"})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert data["global_impact"] == []
    chosen = selected(data)
    assert set(chosen) == {
        "tests/test_pytest_memory_guard.py",
        "tests/test_pytest_select_plan.py",
        "tests/test_pytest_ci_shard.py",
        "tests/test_pytest_terminal_group.py",
        "tests/test_select_tests_run.py",
    }
    for reasons in chosen.values():
        assert "bounded-trigger" in {reason["rule"] for reason in reasons}
    assert "tests/test_unrelated.py" not in chosen


def candidate(root: Path, ahead: dict[str, str], batch: dict[str, str]) -> Queue:
    repo = init(root, FILES)
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "ahead", base)
    ahead_head = commit(repo, ahead)
    _git(repo, "checkout", "-q", "-b", "batch", base)
    batch_head = commit(repo, batch)
    _git(repo, "checkout", "-q", "-b", "draft", base)
    _git(repo, "merge", "-q", "--no-ff", "-m", "ahead", ahead_head)
    checking_base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-ff", "-m", "batch", batch_head)
    draft_head = _git(repo, "rev-parse", "HEAD")
    head = _git(repo, "commit-tree", f"{draft_head}^{{tree}}", "-p", base, "-p", draft_head, "-m", "merge")
    _git(repo, "checkout", "-q", "--detach", head)
    return Queue(repo, base, base, checking_base, batch_head, ahead_head, head)


@pytest.mark.parametrize(
    ("ahead", "obligation"),
    [
        (edit("src/myapp/main.py", '    return " ".join(argv)\n', '    return ",".join(argv)\n'), CLI_REACH),
        (
            {"pytest_select_plan.py": "def pytest_collection_modifyitems(items):\n    items[:] = items\n"},
            {"tests/test_pytest_select_plan.py"},
        ),
    ],
)
def test_given_a_pr_ahead_with_a_derived_selection_when_the_candidate_behind_is_planned_then_it_keeps_that_selection(
    tmp_path: Path, github: tuple[FakeGitHub, str], ahead: dict[str, str], obligation: set[str]
):
    fake, api = github
    batch = edit("src/myapp/engine.py", '    return "hi"\n', '    return "hello"\n')
    queue = candidate(tmp_path / "myproject", ahead, batch)
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)

    code, data, result = queue_plan(queue, api, body)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert "merge_queue" not in data
    assert set(ahead) | {"src/myapp/engine.py"} <= {item["path"] for item in data["changed"]}
    assert obligation | {"tests/test_engine.py"} <= set(selected(data))
