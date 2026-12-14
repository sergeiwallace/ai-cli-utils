"""A hook run through ``scripts/in_project_env.py`` never creates a venv in a checkout that has none."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "in_project_env.py"

_FAKE_UV = """\
import json, pathlib, sys
pathlib.Path(sys.argv[0]).with_name("uv-calls.json").write_text(json.dumps(sys.argv[1:]))
sys.exit(7)
"""


@pytest.fixture
def fake_uv(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fake_uv.py").write_text(_FAKE_UV, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "uv.cmd").write_text(f'@"{sys.executable}" "%~dp0fake_uv.py" %*\r\n', encoding="utf-8")
    else:
        script = bin_dir / "uv"
        script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/fake_uv.py" "$@"\n', encoding="utf-8")
        script.chmod(0o755)
    return bin_dir


def _run(checkout: Path, fake_uv: Path, *, project_environment: str | None = None) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != "UV_PROJECT_ENVIRONMENT"}
    env["PATH"] = f"{fake_uv}{os.pathsep}{env['PATH']}"
    if project_environment is not None:
        env["UV_PROJECT_ENVIRONMENT"] = project_environment
    return subprocess.run(
        [sys.executable, str(WRAPPER), "python", "scripts/check.py"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _venv(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    return path


def _uv_calls(fake_uv: Path) -> list[str] | None:
    calls = fake_uv / "uv-calls.json"
    return json.loads(calls.read_text()) if calls.exists() else None


def test_given_a_checkout_with_no_project_environment_when_a_hook_runs_then_it_refuses_and_creates_none(
    tmp_path, fake_uv
):
    checkout = tmp_path / "worktree"
    checkout.mkdir()

    result = _run(checkout, fake_uv)

    assert result.returncode == 1
    assert str(checkout / ".venv") in result.stderr
    assert not (checkout / ".venv").exists()
    assert _uv_calls(fake_uv) is None


@pytest.mark.parametrize("where", ["dot-venv", "named-absolute", "named-relative"])
def test_given_a_project_environment_when_a_hook_runs_then_uv_runs_it_there_and_its_status_is_returned(
    tmp_path, fake_uv, where
):
    checkout = tmp_path / "worktree"
    checkout.mkdir()
    named = {
        "dot-venv": (checkout / ".venv", None),
        "named-absolute": (tmp_path / "shared-venv", str(tmp_path / "shared-venv")),
        "named-relative": (checkout / "env", "env"),
    }
    environment, variable = named[where]
    _venv(environment)

    result = _run(checkout, fake_uv, project_environment=variable)

    assert result.returncode == 7, result.stderr
    assert _uv_calls(fake_uv) == ["run", "--no-sync", "python", "scripts/check.py"]


def test_given_the_shipped_hooks_when_read_then_none_calls_uv_run_without_the_environment_check():
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    entries = [hook["entry"] for repo in config["repos"] for hook in repo["hooks"] if "entry" in hook]

    assert not [entry for entry in entries if entry.startswith("uv run")]
    assert any(entry.startswith("python3 scripts/in_project_env.py ") for entry in entries)
