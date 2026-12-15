"""OS-scoped scanner selection in ``scripts/select_tests.py`` and ``config/test-selection.toml``.

Docs-only and changelog-only pull requests only touch OS-independent hygiene, wiki and
CLI-doc scanners; scoping those scanner rows to Linux lets macOS and Windows plan zero
shards and pass through their always-running verdict jobs without spinning up runners,
while every source change and direct test edit still runs on every OS.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from scripts import select_tests

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "select_tests.py"
REAL_CONFIG = REPO / select_tests.DEFAULT_CONFIG
DURATION_TABLES = {
    f"config/test-durations-{os_name}.json": (REPO / "config" / f"test-durations-{os_name}.json").read_text(
        encoding="utf-8"
    )
    for os_name in ("linux", "macos", "windows")
}

BASE_FILES = {
    "config/test-selection.toml": REAL_CONFIG.read_text(encoding="utf-8"),
    **DURATION_TABLES,
    "README.md": "# myapp\n",
    "CONTRIBUTING.md": "# Contributing\n",
    "LICENSE": "MIT\n",
    "docs/guides/getting-started.md": "# Getting Started\n",
    "docs/tools/example.md": "# Example Tool\n",
    "docs/procedures/example.md": "# Example Procedure\n",
    "docs/designs/example.md": "# Example Design\n",
    "scripts/wiki_build.py": "def build():\n    return True\n",
    "src/ai_cli/__init__.py": "",
    "src/ai_cli/sample.py": "def value():\n    return 1\n",
    "tests/conftest.py": "",
    "tests/test_sample.py": "from ai_cli.sample import value\n\n\ndef test_value():\n    assert value() == 1\n",
    "tests/test_public_repo_hygiene.py": "def test_hygiene():\n    assert True\n",
    "tests/test_cli_docs.py": "def test_cli_docs():\n    assert True\n",
    "tests/test_wiki_build.py": "from scripts.wiki_build import build\n\n\ndef test_wiki():\n    assert build()\n",
    "tests/test_cli_self_parsing.py": "def test_self_parsing():\n    assert True\n",
    "tests/test_config_template.py": "def test_config_template():\n    assert True\n",
    "tests/test_no_syntax_warnings.py": "def test_no_syntax_warnings():\n    assert True\n",
    "tests/test_output_enforcement.py": "def test_output_enforcement():\n    assert True\n",
    "tests/test_tmux_binary.py": "def test_tmux_binary():\n    assert True\n",
    "tests/test_windows_hidden_console.py": "def test_windows_hidden_console():\n    assert True\n",
    "tests/test_xdg_base_resolution.py": "def test_xdg_base_resolution():\n    assert True\n",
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


def _commit(repo: Path, files: dict[str, str], message: str = "change") -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "myapp"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "commit.gpgsign", "false")
    _commit(repo, BASE_FILES, "initial")
    return repo


def _plan_for_os(
    repo: Path,
    tmp_path: Path,
    os_name: str,
    *,
    event: str = "pull_request",
    config_path: Path | None = None,
) -> tuple[int, dict, dict[str, str], str]:
    plan_file = tmp_path / f"plan-{os_name}.json"
    gh_out = tmp_path / f"gh-{os_name}.out"
    cmd = [
        sys.executable,
        str(SCRIPT),
        "plan",
        "-e",
        event,
        "-r",
        str(repo),
        "-o",
        os_name,
        "-g",
        str(gh_out),
        "-j",
        str(plan_file),
    ]
    if config_path is not None:
        cmd.extend(["-c", str(config_path)])
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    plan = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.exists() else {}
    outputs = (
        dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
        if gh_out.exists()
        else {}
    )
    return result.returncode, plan, outputs, result.stdout + result.stderr


def _verdict_for_os(tmp_path: Path, os_name: str, outputs: dict[str, str], shards_result: str) -> tuple[int, str]:
    plan_file = tmp_path / f"plan-{os_name}.json"
    summary = tmp_path / f"summary-{os_name}.md"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "verdict",
            "-p",
            "success",
            "-m",
            outputs["mode"],
            "-n",
            outputs["shard_count"],
            "-s",
            shards_result,
            "-o",
            os_name,
            "-j",
            str(plan_file),
            "-S",
            str(summary),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout


@pytest.mark.parametrize(
    ("doc_path", "expected_linux_tests"),
    [
        (
            "docs/guides/getting-started.md",
            {"tests/test_cli_docs.py", "tests/test_public_repo_hygiene.py", "tests/test_wiki_build.py"},
        ),
        (
            "docs/tools/example.md",
            {"tests/test_cli_docs.py", "tests/test_public_repo_hygiene.py", "tests/test_wiki_build.py"},
        ),
        (
            "docs/procedures/example.md",
            {"tests/test_public_repo_hygiene.py", "tests/test_wiki_build.py"},
        ),
        (
            "docs/designs/example.md",
            {"tests/test_public_repo_hygiene.py", "tests/test_wiki_build.py"},
        ),
        (
            "changelog.d/example-change.fixed.md",
            {"tests/test_public_repo_hygiene.py"},
        ),
    ],
)
def test_given_docs_or_changelog_only_change_when_planned_then_macos_and_windows_plan_zero_shards_and_verdict_passes(
    sample_repo: Path,
    tmp_path: Path,
    doc_path: str,
    expected_linux_tests: set[str],
) -> None:
    _commit(sample_repo, {doc_path: "# Updated\n"}, "docs update")

    linux_code, linux_plan, linux_out, _ = _plan_for_os(sample_repo, tmp_path, "linux")
    assert linux_code == 0
    assert linux_out["mode"] == "selected"
    assert linux_out["shard_count"] == "1"
    assert {item["file"] for item in linux_plan["selected"]} == expected_linux_tests

    for skipped_os in ("macos", "windows"):
        code, plan, outputs, text = _plan_for_os(sample_repo, tmp_path, skipped_os)
        assert code == 0, text
        assert outputs["mode"] == "selected"
        assert outputs["shard_count"] == "0"
        assert outputs["shards"] == "[]"
        assert plan["selected"] == []
        assert {item["file"] for item in plan["other_os_selected"]} == expected_linux_tests

        verdict_code, verdict_out = _verdict_for_os(tmp_path, skipped_os, outputs, "skipped")
        assert verdict_code == 0, verdict_out
        assert "the plan selected no test files for this OS, so no shard ran" in verdict_out
        assert f"0 of {plan['test_file_count']} test files selected for {skipped_os}" in verdict_out


def test_given_source_change_when_planned_then_every_os_plans_shards_and_non_linux_skips_linux_only_scanners(
    sample_repo: Path,
    tmp_path: Path,
) -> None:
    _commit(sample_repo, {"src/ai_cli/sample.py": "def value():\n    return 2\n"}, "source change")

    for os_name in ("linux", "macos", "windows"):
        code, plan, outputs, text = _plan_for_os(sample_repo, tmp_path, os_name)
        assert code == 0, text
        assert outputs["mode"] == "selected"
        assert int(outputs["shard_count"]) >= 1
        selected_files = {item["file"] for item in plan["selected"]}
        assert "tests/test_sample.py" in selected_files
        if os_name == "linux":
            assert "tests/test_public_repo_hygiene.py" in selected_files
        else:
            assert "tests/test_public_repo_hygiene.py" not in selected_files


def test_given_mixed_source_and_docs_change_when_planned_then_macos_and_windows_run_only_source_tests(
    sample_repo: Path,
    tmp_path: Path,
) -> None:
    _commit(
        sample_repo,
        {
            "src/ai_cli/sample.py": "def value():\n    return 3\n",
            "docs/tools/example.md": "# Updated Tool\n",
        },
        "source and docs",
    )

    _, linux_plan, _, _ = _plan_for_os(sample_repo, tmp_path, "linux")
    linux_files = {item["file"] for item in linux_plan["selected"]}
    assert {"tests/test_sample.py", "tests/test_cli_docs.py", "tests/test_wiki_build.py"} <= linux_files

    for other_os in ("macos", "windows"):
        code, plan, outputs, text = _plan_for_os(sample_repo, tmp_path, other_os)
        assert code == 0, text
        assert int(outputs["shard_count"]) >= 1
        selected_files = {item["file"] for item in plan["selected"]}
        assert "tests/test_sample.py" in selected_files
        assert "tests/test_cli_docs.py" not in selected_files
        assert "tests/test_wiki_build.py" not in selected_files
        assert "tests/test_public_repo_hygiene.py" not in selected_files


def test_given_direct_edit_to_linux_scoped_scanner_test_when_planned_then_every_os_runs_it(
    sample_repo: Path,
    tmp_path: Path,
) -> None:
    _commit(
        sample_repo,
        {
            "docs/tools/example.md": "# Updated Tool\n",
            "tests/test_wiki_build.py": "from scripts.wiki_build import build\n\n\ndef test_wiki():\n    assert build() is True\n",
        },
        "edit wiki test directly",
    )

    for os_name in ("linux", "macos", "windows"):
        code, plan, outputs, text = _plan_for_os(sample_repo, tmp_path, os_name)
        assert code == 0, text
        assert int(outputs["shard_count"]) >= 1
        assert "tests/test_wiki_build.py" in {item["file"] for item in plan["selected"]}


def test_given_script_imported_by_linux_scoped_scanner_when_planned_then_every_os_runs_it(
    sample_repo: Path,
    tmp_path: Path,
) -> None:
    _commit(sample_repo, {"scripts/wiki_build.py": "def build():\n    return 1 == 1\n"}, "edit wiki builder")

    for os_name in ("linux", "macos", "windows"):
        code, plan, outputs, text = _plan_for_os(sample_repo, tmp_path, os_name)
        assert code == 0, text
        assert int(outputs["shard_count"]) >= 1
        assert "tests/test_wiki_build.py" in {item["file"] for item in plan["selected"]}


def test_given_full_mode_event_when_planned_then_platform_scoping_does_not_reduce_shards(
    sample_repo: Path,
    tmp_path: Path,
) -> None:
    _commit(sample_repo, {"docs/guides/getting-started.md": "# Updated\n"}, "docs update")

    expected_shards = {"linux": "2", "macos": "5", "windows": "20"}
    for os_name, count in expected_shards.items():
        code, _plan, outputs, text = _plan_for_os(sample_repo, tmp_path, os_name, event="push")
        assert code == 0, text
        assert outputs["mode"] == "full"
        assert outputs["shard_count"] == count


def test_given_heavy_macos_files_under_one_shards_file_count_when_planned_then_macos_gets_two_shards(
    sample_repo: Path,
    tmp_path: Path,
) -> None:
    layout = tomllib.loads(REAL_CONFIG.read_text(encoding="utf-8"))["shards"]["macos"]
    assert "durations" in layout, "[shards.macos] weighs no measured durations"
    table = json.loads((REPO / layout["durations"]).read_text(encoding="utf-8"))
    heavy: list[str] = []
    for name, _seconds in sorted(table.items(), key=lambda item: -item[1]):
        heavy.append(name)
        if sum(table[file] for file in heavy) > layout["seconds_per_shard"]:
            break
    assert len(heavy) <= layout["files_per_shard"]
    body = "from ai_cli.registry import value\n\n\ndef test_value():\n    assert value() == 1\n"
    _commit(
        sample_repo,
        {"src/ai_cli/registry.py": "def value():\n    return 1\n", **dict.fromkeys(heavy, body)},
        "add registry tests",
    )
    _commit(sample_repo, {"src/ai_cli/registry.py": "def value():\n    return 2 - 1\n"})

    code, plan, outputs, text = _plan_for_os(sample_repo, tmp_path, "macos")

    assert code == 0, text
    assert set(heavy) <= {item["file"] for item in plan["selected"]}
    assert outputs["shard_count"] == "2"
    assert layout["max_shards"] > 2


@pytest.mark.parametrize(
    ("extra_toml", "expected_error"),
    [
        (
            '\n[[scanners]]\nname = "bad-os"\ntests = ["tests/test_sample.py"]\npaths = ["docs/**"]\nplatforms = ["plan9"]\nreason = "bad"\n',
            "unknown platforms plan9",
        ),
        (
            '\n[[scanners]]\nname = "empty-os"\ntests = ["tests/test_sample.py"]\npaths = ["docs/**"]\nplatforms = []\nreason = "empty"\n',
            "platforms must name at least one OS when set",
        ),
        (
            '\n[[no_test]]\nname = "scoped-no-test"\npaths = ["notes/**"]\nplatforms = ["linux"]\nreason = "invalid"\n',
            "platforms is not supported on [[no_test]] rows",
        ),
    ],
)
def test_given_invalid_platforms_in_config_when_loaded_then_plan_fails_closed(
    tmp_path: Path,
    extra_toml: str,
    expected_error: str,
) -> None:
    cfg_path = tmp_path / "test-selection.toml"
    cfg_path.write_text(REAL_CONFIG.read_text(encoding="utf-8") + extra_toml, encoding="utf-8")

    with pytest.raises(select_tests.PlanError, match=re.escape(expected_error)):
        select_tests.load_config(cfg_path, str(cfg_path), REPO)
