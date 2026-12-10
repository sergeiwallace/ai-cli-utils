"""Tests that ai update preserves editable-vs-copy posture across uv tool and extra venvs."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai_cli.main import cli
from ai_cli.self_update import _do_update_or_deploy, _install_is_editable


def _popen_from_run(fake_run):
    def fake_popen(cmd, **kwargs):
        result = fake_run(cmd, **kwargs)
        stdout = result.stdout if isinstance(result.stdout, str) else ""
        stderr = result.stderr if isinstance(result.stderr, str) else ""
        proc = MagicMock()
        proc.stdout = io.StringIO(stdout + stderr)
        proc.wait.return_value = result.returncode
        proc.__enter__.return_value = proc
        proc.__exit__.return_value = False
        return proc

    return fake_popen


def _make_site_packages(venv: Path) -> Path:
    site = venv / ("Lib/site-packages" if os.name == "nt" else "lib/python3.14/site-packages")
    site.mkdir(parents=True, exist_ok=True)
    return site


def _write_direct_url(site: Path, dist_name: str, *, editable: bool) -> None:
    dist_info = site / f"{dist_name}-0.1.0.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    payload = {"url": "file:///tmp/myproject", "dir_info": {"editable": editable}}
    (dist_info / "direct_url.json").write_text(json.dumps(payload), encoding="utf-8")


def _make_project(tmp_path: Path, name: str = "ai-cli-utils") -> Path:
    project = tmp_path / "checkout"
    project.mkdir()
    (project / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "0.1.0"\n', encoding="utf-8")
    return project


def test_given_pep610_direct_url_when_checked_with_package_scope_then_matches_only_that_package(tmp_path):
    venv = tmp_path / "venv"
    site = _make_site_packages(venv)
    _write_direct_url(site, "other_pkg", editable=True)
    _write_direct_url(site, "ai_cli_utils", editable=False)

    assert _install_is_editable(venv, package="ai-cli-utils") is False
    assert _install_is_editable(venv, package="other-pkg") is True

    _write_direct_url(site, "ai_cli_utils", editable=True)
    assert _install_is_editable(venv, package="ai-cli-utils") is True


def test_given_editable_uv_tool_venv_when_update_force_runs_externally_then_passes_editable_flag(
    tmp_path, monkeypatch, capsys
):
    project = _make_project(tmp_path)
    tool_dir = tmp_path / "uv-tools"
    tool_venv = tool_dir / "ai-cli-utils"
    site = _make_site_packages(tool_venv)
    _write_direct_url(site, "ai_cli_utils", editable=True)
    monkeypatch.setenv("UV_TOOL_DIR", str(tool_dir))

    commands: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        commands.append(list(cmd))
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("sys.argv", ["ai", "update", "--force"]),
        patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(project)}}),
        patch("ai_cli.self_update._running_uv_tool_venv", return_value=None),
        patch("ai_cli.self_update._should_use_uv_link_mode_copy", return_value=False),
        patch("subprocess.run", side_effect=fake_run),
        patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
    ):
        with pytest.raises(SystemExit) as exc:
            cli()
        assert exc.value.code == 0

    install = next((c for c in commands if "tool" in c and "install" in c), None)
    assert install is not None
    assert "--editable" in install
    assert install.index("--editable") < install.index(str(project))
    assert "--force" in install
    assert "--reinstall" in install
    assert "Preserving editable install." in capsys.readouterr().out


def test_given_copied_uv_tool_venv_when_update_force_runs_externally_then_omits_editable_flag(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    tool_dir = tmp_path / "uv-tools"
    tool_venv = tool_dir / "ai-cli-utils"
    site = _make_site_packages(tool_venv)
    _write_direct_url(site, "ai_cli_utils", editable=False)
    (tool_venv / "uv-receipt.toml").write_text('[tool]\nrequirements = [{ name = "ai-cli-utils" }]\n', encoding="utf-8")
    monkeypatch.setenv("UV_TOOL_DIR", str(tool_dir))

    commands: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        commands.append(list(cmd))
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("sys.argv", ["ai", "update", "--force"]),
        patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(project)}}),
        patch("ai_cli.self_update._running_uv_tool_venv", return_value=None),
        patch("ai_cli.self_update._should_use_uv_link_mode_copy", return_value=False),
        patch("subprocess.run", side_effect=fake_run),
        patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
    ):
        with pytest.raises(SystemExit) as exc:
            cli()
        assert exc.value.code == 0

    install = next((c for c in commands if "tool" in c and "install" in c), None)
    assert install is not None
    assert "--editable" not in install
    assert "-e" not in install


def test_given_extra_venvs_with_mixed_postures_when_update_force_runs_then_preserves_each_venv_posture(
    tmp_path, monkeypatch
):
    project = _make_project(tmp_path)
    monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "empty-tools"))

    editable_extra = tmp_path / "extra-editable"
    _write_direct_url(_make_site_packages(editable_extra), "ai_cli_utils", editable=True)

    copied_extra = tmp_path / "extra-copied"
    copied_site = _make_site_packages(copied_extra)
    _write_direct_url(copied_site, "ai_cli_utils", editable=False)
    _write_direct_url(copied_site, "unrelated_pkg", editable=True)

    pip_calls: dict[str, list[str]] = {}

    def fake_run(cmd, **kwargs):
        cmd_list = list(cmd)
        env = kwargs.get("env") or {}
        if "pip" in cmd_list and "install" in cmd_list and "VIRTUAL_ENV" in env:
            pip_calls[env["VIRTUAL_ENV"]] = cmd_list
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("ai_cli.self_update._running_uv_tool_venv", return_value=None),
        patch("ai_cli.self_update._should_use_uv_link_mode_copy", return_value=False),
        patch("subprocess.run", side_effect=fake_run),
    ):
        with pytest.raises(SystemExit) as exc:
            _do_update_or_deploy(
                force_reinstall=True,
                config={
                    "deploy": {"project_path": str(project)},
                    "update": {"extra_venvs": [str(editable_extra), str(copied_extra)]},
                },
                quiet=True,
            )
        assert exc.value.code == 0

    editable_cmd = pip_calls[str(editable_extra)]
    assert "-e" in editable_cmd
    assert editable_cmd.index("-e") < editable_cmd.index(str(project))

    copied_cmd = pip_calls[str(copied_extra)]
    assert "-e" not in copied_cmd
    assert "--editable" not in copied_cmd


@pytest.mark.unconstrained_memory
@pytest.mark.parametrize("editable_posture", [True, False], ids=["editable", "copy"])
def test_given_real_uv_tool_install_when_update_force_runs_then_posture_is_preserved(
    tmp_path, monkeypatch, editable_posture
):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH")

    pkg = tmp_path / "probepkg"
    (pkg / "src" / "probepkg").mkdir(parents=True)
    (pkg / "src" / "probepkg" / "__init__.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "probepkg"\nversion = "0.1.0"\n'
        '[project.scripts]\nprobepkg-cli = "probepkg:main"\n'
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/probepkg"]\n',
        encoding="utf-8",
    )
    tool_dir = tmp_path / "uv-tools"
    bin_dir = tmp_path / "uv-bin"
    cache_dir = tmp_path / "uv-cache"
    monkeypatch.setenv("UV_TOOL_DIR", str(tool_dir))
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(bin_dir))
    monkeypatch.setenv("UV_CACHE_DIR", str(cache_dir))

    seed_cmd = [uv, "tool", "install"]
    if editable_posture:
        seed_cmd.append("--editable")
    seed_cmd.append(str(pkg))
    subprocess.run(seed_cmd, check=True, capture_output=True, text=True)

    tool_venv = tool_dir / "probepkg"
    assert _install_is_editable(tool_venv, package="probepkg") is editable_posture

    with (
        patch("ai_cli.self_update._running_uv_tool_venv", return_value=None),
        patch(
            "ai_cli.self_update.pull_rebase_autostash",
            return_value=(MagicMock(returncode=0, stdout="", stderr=""), None),
        ),
        patch("ai_cli.self_update.unmerged_paths", return_value=set()),
    ):
        with pytest.raises(SystemExit) as exc:
            _do_update_or_deploy(force_reinstall=True, config={"deploy": {"project_path": str(pkg)}}, quiet=True)
        assert exc.value.code == 0

    assert _install_is_editable(tool_venv, package="probepkg") is editable_posture
