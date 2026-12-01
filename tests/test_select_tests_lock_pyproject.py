"""Pull request plans for uv.lock and pyproject.toml, driven through the planner's command line (D-14).

Each test commits a change to a small repository with its own ``uv.lock`` and ``pyproject.toml``,
runs ``scripts/select_tests.py plan`` as a subprocess and reads the JSON plan it writes.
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
fixture_dirs = []
conftest = "tests/conftest.py"

[symbols]
caller_depth = 3
reference_roots = ["src", "tests"]

[modes]
full = ["push"]
selected = ["pull_request"]

[lock]
path = "uv.lock"
runner = ["pytest"]

[pyproject]
path = "pyproject.toml"

[shards.linux]
files_per_shard = 100
max_shards = 1

[[import_names]]
package = "pyyaml"
modules = ["yaml"]

[[pyproject_tables]]
tables = ["project.dependencies", "dependency-groups", "project.name", "project.version"]
effect = "readers"
reason = "read by the tests that read the file; installed versions come from uv.lock"

[[pyproject_tables]]
tables = ["build-system", "tool.pytest.ini_options"]
effect = "global"
reason = "the package build and pytest's own options apply to every test"

[[pyproject_tables]]
tables = ["tool.pytest.ini_options.markers"]
effect = "markers"
reason = "a marker registration matters only to the tests using the marker"

[[full_triggers]]
name = "root-conftest"
paths = ["tests/conftest.py"]
reason = "fixtures every test uses"

[[full_triggers]]
name = "pytest-plugins"
paths = ["pytest_*.py"]
reason = "a root pytest plugin runs for every test"

[[full_triggers]]
name = "dependencies"
paths = ["uv.lock", ".python-version"]
reason = "the locked dependencies and the interpreter change how every test runs"

[[full_triggers]]
name = "project"
paths = ["pyproject.toml"]
reason = "pytest options, dependencies and the package build are read from it"

[[lint_only_tables]]
path = "pyproject.toml"
tables = ["tool.ruff"]

[[no_test]]
name = "config"
paths = ["config/*"]
reason = "the selection config of this fixture"
"""

PYPROJECT = """\
[project]
name = "myapp"
version = "1.0"
dependencies = ["rich>=15", "pyyaml>=6"]

[dependency-groups]
dev = ["pytest>=8"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.pytest.ini_options]
addopts = "-q"
markers = ["slow: a slow test", "network: needs the network"]

[tool.ruff]
line-length = 100
"""


def package(
    name: str, version: str, deps: tuple[str, ...] = (), source: str = 'registry = "https://example.com/simple"'
) -> str:
    lines = ["[[package]]", f'name = "{name}"', f'version = "{version}"', f"source = {{ {source} }}"]
    if deps:
        lines.append("dependencies = [")
        lines += [f'    {{ name = "{dep}" }},' for dep in deps]
        lines.append("]")
    return "\n".join(lines) + "\n"


def lock(versions: dict[str, str], revision: int = 3, python: str = ">=3.11") -> str:
    packages = [
        package("myapp", versions.get("myapp", "1.0"), ("rich", "pyyaml"), 'editable = "."'),
        package("rich", versions.get("rich", "15.0"), ("pygments",)),
        package("pygments", versions.get("pygments", "2.19")),
        package("pyyaml", versions.get("pyyaml", "6.0")),
        package("pytest", versions.get("pytest", "8.4"), ("pluggy",)),
        package("pluggy", versions.get("pluggy", "1.6")),
        package("confpkg", versions.get("confpkg", "1.0")),
        package("guardpkg", versions.get("guardpkg", "1.0")),
        package("orphan", versions.get("orphan", "1.0")),
    ]
    return f'version = 1\nrevision = {revision}\nrequires-python = "{python}"\n\n' + "\n".join(packages)


FILES = {
    "config/test-selection.toml": CONFIG,
    "uv.lock": lock({}),
    "pyproject.toml": PYPROJECT,
    ".python-version": "3.13\n",
    "pytest_guard.py": "import guardpkg\n\n\ndef pytest_configure(config):\n    return guardpkg\n",
    "src/myapp/__init__.py": "",
    "src/myapp/render.py": "import rich\n\n\ndef show():\n    return rich\n",
    "src/myapp/settings.py": "import yaml\n\n\ndef load():\n    return yaml\n",
    "src/myapp/cli.py": "from rich import box\n\n\ndef boxed():\n    return box\n\n\ndef plain():\n    return 1\n",
    "tests/conftest.py": "import confpkg\n\n\ndef pytest_configure(config):\n    return confpkg\n",
    "tests/test_render.py": "from myapp.render import show\n\n\ndef test_show():\n    assert show()\n",
    "tests/test_settings.py": "from myapp.settings import load\n\n\ndef test_load():\n    assert load()\n",
    "tests/test_yaml_direct.py": "import yaml\n\n\ndef test_yaml():\n    assert yaml\n",
    "tests/test_boxed.py": "from myapp.cli import boxed\n\n\ndef test_boxed():\n    assert boxed()\n",
    "tests/test_plain.py": "from myapp.cli import plain\n\n\ndef test_plain():\n    assert plain() == 1\n",
    "tests/test_slow.py": "import pytest\n\n\n@pytest.mark.slow\ndef test_slow():\n    assert True\n",
    "tests/test_project_file.py": (
        "from pathlib import Path\n\n\ndef test_name():\n"
        '    assert "myapp" in (Path(__file__).parents[1] / "pyproject.toml").read_text()\n'
    ),
    "tests/test_other.py": "def test_other():\n    assert True\n",
}


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def commit(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", "change")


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
    if out.exists():
        out.unlink()
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(repo), "-j", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    return result.returncode, data, result


def selected_files(data: dict) -> set[str]:
    return {item["file"] for item in data["selected"]}


def rules_of(data: dict, path: str) -> list[str]:
    return next(item["rules"] for item in data["changed"] if item["path"] == path)


def global_for(data: dict, path: str) -> str:
    assert [item["changed_path"] for item in data["global_impact"]] == [path]
    return data["global_impact"][0]["detail"]


def test_given_a_lock_change_with_no_package_change_when_planned_then_nothing_is_selected_with_a_reason(repo: Path):
    commit(repo, {"uv.lock": lock({}, revision=4)})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["selected"] == []
    assert rules_of(data, "uv.lock") == ["lock-unchanged"]


def test_given_a_direct_dependency_bump_when_planned_then_tests_reaching_its_importers_are_selected(repo: Path):
    commit(repo, {"uv.lock": lock({"pyyaml": "6.1"})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert selected_files(data) == {"tests/test_settings.py", "tests/test_yaml_direct.py"}
    for item in data["selected"]:
        assert {r["rule"] for r in item["reasons"]} == {"locked-package"}
        assert any("pyyaml 6.0 -> 6.1" in r["detail"] for r in item["reasons"])


def test_given_a_transitive_dependency_bump_when_planned_then_it_walks_up_to_the_importers_of_its_dependents(
    repo: Path,
):
    commit(repo, {"uv.lock": lock({"pygments": "2.20"})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected_files(data) == {"tests/test_render.py", "tests/test_boxed.py"}
    details = [r["detail"] for item in data["selected"] for r in item["reasons"]]
    assert all("pygments 2.19 -> 2.20" in d and "rich" in d for d in details)


@pytest.mark.parametrize("name", ["pluggy", "pytest"])
def test_given_a_test_runner_package_bump_when_planned_then_the_plan_fails_closed_as_global(repo: Path, name: str):
    commit(repo, {"uv.lock": lock({name: "9.9"})})

    code, data, result = plan(repo)

    assert code == 1
    assert data["mode"] == "failed"
    assert name in global_for(data, "uv.lock")
    assert all(info["count"] == 0 for info in data["shards"].values())


@pytest.mark.parametrize(("name", "importer"), [("confpkg", "tests/conftest.py"), ("guardpkg", "pytest_guard.py")])
def test_given_a_package_the_conftest_or_a_root_plugin_imports_when_bumped_then_the_plan_fails_closed_as_global(
    repo: Path, name: str, importer: str
):
    commit(repo, {"uv.lock": lock({name: "2.0"})})

    code, data, result = plan(repo)

    assert code == 1
    detail = global_for(data, "uv.lock")
    assert name in detail and importer in detail


def test_given_a_lock_change_outside_the_packages_when_planned_then_the_plan_fails_closed_as_global(repo: Path):
    commit(repo, {"uv.lock": lock({}, python=">=3.12")})

    code, data, result = plan(repo)

    assert code == 1
    assert "requires-python" in global_for(data, "uv.lock")


def test_given_a_package_nothing_imports_when_planned_then_the_plan_fails_closed_as_unknown_naming_it(repo: Path):
    commit(repo, {"uv.lock": lock({"orphan": "2.0"})})

    code, data, result = plan(repo)

    assert code == 1
    assert data["global_impact"] == []
    assert [item["path"] for item in data["unmapped"]] == ["uv.lock"]
    for text in (result.stderr, data["unmapped"][0]["message"]):
        assert "orphan" in text and "[[import_names]]" in text and "unknown impact" in text


def test_given_only_the_projects_own_lock_entry_changes_when_planned_then_it_selects_nothing(repo: Path):
    commit(repo, {"uv.lock": lock({"myapp": "1.1"})})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["selected"] == []
    assert rules_of(data, "uv.lock") == ["lock-project"]


@pytest.mark.parametrize(("path", "text"), [("uv.lock", None), (".python-version", "3.14\n"), ("pyproject.toml", None)])
def test_given_an_interpreter_pin_change_or_a_deleted_lock_or_project_file_when_planned_then_it_stays_global(
    repo: Path, path: str, text: str | None
):
    if text is None:
        (repo / path).unlink()
        commit(repo, {})
    else:
        commit(repo, {path: text})

    code, data, result = plan(repo)

    assert code == 1
    assert [item["changed_path"] for item in data["global_impact"]] == [path]
    assert "[[full_triggers]]" in data["global_impact"][0]["evidence"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"rich>=15"', '"rich>=15.0"'),
        ('version = "1.0"', 'version = "1.1"'),
        ("line-length = 100", "line-length = 120"),
    ],
)
def test_given_a_readers_or_lint_table_change_when_planned_then_only_the_tests_reading_the_file_are_selected(
    repo: Path, old: str, new: str
):
    commit(repo, {"pyproject.toml": PYPROJECT.replace(old, new)})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert selected_files(data) == {"tests/test_project_file.py"}


def test_given_a_pytest_marker_change_when_planned_then_tests_using_the_marker_are_selected(repo: Path):
    commit(repo, {"pyproject.toml": PYPROJECT.replace("slow: a slow test", "slow: a test over a minute")})

    code, data, result = plan(repo)

    assert code == 0, result.stderr
    assert selected_files(data) == {"tests/test_slow.py", "tests/test_project_file.py"}
    marker = [r for item in data["selected"] for r in item["reasons"] if r["rule"] == "pyproject-marker"]
    assert [r["detail"] for r in marker] and all("slow" in r["detail"] for r in marker)


@pytest.mark.parametrize(
    ("old", "new", "table"),
    [
        ('addopts = "-q"', 'addopts = "-q -x"', "tool.pytest.ini_options"),
        ('requires = ["hatchling"]', 'requires = ["hatchling>=1"]', "build-system"),
    ],
)
def test_given_a_pytest_option_or_build_change_when_planned_then_the_plan_fails_closed_as_global(
    repo: Path, old: str, new: str, table: str
):
    commit(repo, {"pyproject.toml": PYPROJECT.replace(old, new)})

    code, data, result = plan(repo)

    assert code == 1
    assert table in global_for(data, "pyproject.toml")


def test_given_an_undeclared_table_change_when_planned_then_the_plan_fails_closed_as_unknown_naming_it(repo: Path):
    commit(repo, {"pyproject.toml": PYPROJECT + '\n[tool.mystery]\nkey = "value"\n'})

    code, data, result = plan(repo)

    assert code == 1
    assert data["global_impact"] == []
    assert [item["path"] for item in data["unmapped"]] == ["pyproject.toml"]
    message = data["unmapped"][0]["message"]
    assert "tool.mystery" in message and "unknown impact" in message and "[[pyproject_tables]]" in message
