"""Every pytest plugin the test environment autoloads is in the test runner's closure (D-14, D-18).

A distribution with a ``pytest11`` entry point loads into every pytest session, so a lock change to
it reaches every test. The planner treats a package as the runner's only when it is in
``[lock] runner`` or a dependency of one: the change is global, or selects the declared
``[lock] runner_tests`` smoke set when that key is set. A plugin package left out would be planned
by its importers and under-select. The test reads the plugins from ``importlib.metadata``, bumps
each one's version in a copy of the shipped ``uv.lock`` under the shipped config, and plans the
change.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from importlib.metadata import distributions
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "select_tests.py"


def normalised(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_given_each_pytest_plugin_the_environment_autoloads_when_its_lock_entry_changes_then_the_runner_plans_it(
    tmp_path: Path,
):
    plugins = sorted(
        {
            normalised(dist.metadata["Name"])
            for dist in distributions()
            if any(entry.group == "pytest11" for entry in dist.entry_points)
        }
    )
    assert plugins, "no distribution in the test environment registers a pytest11 entry point"
    repo = tmp_path / "myproject"
    (repo / "config").mkdir(parents=True)
    for name in (
        "test-selection.toml",
        "test-durations-linux.json",
        "test-durations-macos.json",
        "test-durations-windows.json",
    ):
        (repo / "config" / name).write_text((REPO / "config" / name).read_text(encoding="utf-8"), encoding="utf-8")
    config = tomllib.loads((REPO / "config" / "test-selection.toml").read_text(encoding="utf-8"))
    for smoke in config["lock"].get("runner_tests", []):
        (repo / smoke).parent.mkdir(parents=True, exist_ok=True)
        (repo / smoke).write_text("def test_smoke():\n    assert True\n", encoding="utf-8")
    lock = (REPO / "uv.lock").read_text(encoding="utf-8")
    (repo / "uv.lock").write_text(lock, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    under_selected = []
    for plugin in plugins:
        entry = re.compile(r'(\[\[package\]\]\nname = "([^"]+)"\nversion = ")([^"]+)(")')
        matches = [m for m in entry.finditer(lock) if normalised(m.group(2)) == plugin]
        assert len(matches) == 1, f"{plugin} autoloads a pytest plugin but has no single entry in uv.lock"
        match = matches[0]
        bumped = lock[: match.start(3)] + match.group(3) + ".post999" + lock[match.end(3) :]
        (repo / "uv.lock").write_text(bumped, encoding="utf-8")
        _git(repo, "commit", "-q", "--no-verify", "-am", f"bump {plugin}")
        out = tmp_path / f"{plugin}.json"
        subprocess.run(
            [sys.executable, str(SCRIPT), "plan", "-r", str(repo), "-b", base, "-j", str(out)],
            capture_output=True,
            check=False,
        )
        data = json.loads(out.read_text(encoding="utf-8"))
        runner_rules = {r["rule"] for item in data["selected"] for r in item["reasons"]} & {"lock-runner"}
        if [item["changed_path"] for item in data["global_impact"]] != ["uv.lock"] and not runner_rules:
            under_selected.append(plugin)
        _git(repo, "reset", "-q", "--hard", base)

    assert under_selected == [], (
        "these packages autoload a pytest plugin into every test session, but a uv.lock change to them is "
        f"not planned as the test runner's; add them to [lock] runner in config/test-selection.toml: {', '.join(under_selected)}"
    )
