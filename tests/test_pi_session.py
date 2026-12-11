"""Regression tests for Pi CLI --provider/--model compatibility and validation."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import run_cli

from ai_cli import config, pi_session
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_script import get_engine_script

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script stub")


def _write_fake_pi(bin_dir: Path, help_text: str, *, counter_file: Path | None = None) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    pi_bin = bin_dir / "pi"
    counter_snippet = f'printf x >> "{counter_file}"\n' if counter_file is not None else ""
    pi_bin.write_text(f"#!/bin/sh\n{counter_snippet}cat <<'HELP'\n{help_text}\nHELP\n", encoding="utf-8")
    pi_bin.chmod(0o755)
    return pi_bin


@posix_only
def test_given_pi_help_requiring_model_when_probed_then_detects_and_caches(tmp_path, monkeypatch):
    counter = tmp_path / "count"
    _write_fake_pi(
        tmp_path / "bin",
        "Options:\n  --provider <name>  Provider to search for --model (requires --model)\n",
        counter_file=counter,
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}")
    cache_dir = tmp_path / "cache"

    assert pi_session.provider_requires_model(cache_dir=cache_dir) is True
    assert pi_session.provider_requires_model(cache_dir=cache_dir) is True
    assert counter.read_text(encoding="utf-8") == "x"


@posix_only
def test_given_legacy_pi_help_without_model_requirement_when_probed_then_returns_false(tmp_path, monkeypatch):
    _write_fake_pi(
        tmp_path / "bin",
        "Options:\n  --provider <name>  Provider name (default: google)\n",
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}")

    assert pi_session.provider_requires_model(cache_dir=tmp_path / "cache") is False


def test_given_pi_requiring_model_and_no_model_configured_when_building_flags_then_omits_provider():
    assert pi_session.launch_flags("openai-codex", None, requires_model=True) == []


def test_given_pi_requiring_model_and_model_configured_when_building_flags_then_passes_provider_and_model():
    assert pi_session.launch_flags("openai-codex", "gpt-5.3-codex", requires_model=True) == [
        "--provider",
        "openai-codex",
        "--model",
        "gpt-5.3-codex",
    ]


def test_given_pi_requiring_model_and_provider_slash_model_when_building_flags_then_omits_provider():
    assert pi_session.launch_flags("openai-codex", "anthropic/claude-sonnet-4", requires_model=True) == [
        "--model",
        "anthropic/claude-sonnet-4",
    ]


def test_given_pi_requiring_model_and_explicit_model_arg_when_building_flags_then_adds_provider_only_for_unqualified():
    assert pi_session.launch_flags(
        "openai-codex", None, extra_args=["--model", "gpt-5.3-codex"], requires_model=True
    ) == ["--provider", "openai-codex"]
    assert (
        pi_session.launch_flags(
            "openai-codex", None, extra_args=["--model", "anthropic/claude-sonnet-4"], requires_model=True
        )
        == []
    )


def test_given_pi_requiring_model_when_generating_bare_and_tmux_commands_then_matches_policy():
    with patch("ai_cli.pi_session.provider_requires_model", return_value=True):
        bare_default = launch_engine_command._bare_engine_command(
            "p", "myproject-1", Path.cwd(), None, "--no-sandbox", []
        )
        bare_with_model = launch_engine_command._bare_engine_command(
            "p",
            "myproject-1",
            Path.cwd(),
            None,
            "--no-sandbox",
            [],
            pi_provider="anthropic",
            pi_model="claude-sonnet-4",
        )
        script_default = get_engine_script(
            engine="p",
            ai_name="myproject-1",
            session="p-myproject-1",
            prefix="p-myproject-",
            project_prefix="myproject",
        )
        script_with_model = get_engine_script(
            engine="p",
            ai_name="myproject-1",
            session="p-myproject-1",
            prefix="p-myproject-",
            project_prefix="myproject",
            pi_provider="anthropic",
            pi_model="claude-sonnet-4",
            pi_args=["--thinking", "high"],
        )

    assert bare_default == ["pi", "--continue", "--name", "myproject-1"]
    assert bare_with_model == [
        "pi",
        "--continue",
        "--provider",
        "anthropic",
        "--model",
        "claude-sonnet-4",
        "--name",
        "myproject-1",
    ]
    assert 'if true; then run_agent pi --continue --name "$ai_name"; else' in script_default
    assert (
        'if true; then run_agent pi --continue --provider anthropic --model claude-sonnet-4 --name "$ai_name" --thinking high; else'
        in script_with_model
    )


def test_given_pi_meta_with_model_and_args_when_regenerated_then_preserves_model_and_args(tmp_path, register_repo):
    repo = tmp_path / "myproject"
    repo.mkdir()
    register_repo(repo, "myrepo")
    with patch("ai_cli.pi_session.provider_requires_model", return_value=True):
        script = launch_engine_command._engine_script_from_meta(
            {
                "engine": "p",
                "ai_name": "myrepo-tst-1",
                "session": "p-myrepo-tst-1",
                "prefix": "p-myrepo-tst-",
                "project_prefix": "myrepo",
                "worktree_dir": str(repo),
                "pi_provider": "openai-codex",
                "pi_model": "gpt-5.3-codex",
                "pi_args": ["--thinking", "medium"],
            }
        )

    assert (
        'run_agent pi --continue --provider openai-codex --model gpt-5.3-codex --name "$ai_name" --thinking medium'
        in script
    )


def test_given_explicit_provider_without_model_on_strict_pi_when_launching_then_refuses_in_output_and_log(
    tmp_path, monkeypatch, register_repo
):
    repo = tmp_path / "myrepo"
    repo.mkdir()
    register_repo(repo, "myrepo")
    monkeypatch.chdir(repo)
    log_dir = config.get_xdg_state_home() / "launch-logs"
    real_which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda cmd, *a, **kw: "/usr/bin/pi" if cmd == "pi" else real_which(cmd, *a, **kw)
    )

    with (
        patch("ai_cli.pi_session.provider_requires_model", return_value=True),
        patch("ai_cli.session_cli.services._ensure_dolt_server"),
        patch("ai_cli.session_cli.services._ensure_wake_sidecar"),
        patch("ai_cli.session_cli.install._launch_install_origin"),
        patch("ai_cli.session_cli.install._sync_launch_client", return_value=None),
        patch("ai_cli.main._tunnel._ensure_nats_tunnel"),
    ):
        code, _out, err = run_cli(
            ["ai", "p", "mywork", "--project-prefix", "myrepo", "-b", "-D", "--", "--provider", "anthropic"]
        )

    logs = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(log_dir.glob("*.log")))
    assert code == 1
    for text in (err, logs):
        assert "requires --model whenever --provider is given" in text
        assert "--provider anthropic --model <pattern>" in text
        assert "[pi] model" in text


def test_given_configured_pi_provider_without_model_on_strict_pi_when_checked_then_returns_actionable_warning():
    warning = pi_session.omitted_provider_warning(
        configured_provider="anthropic",
        pi_model=None,
        requires_model=True,
    )

    assert warning is not None
    assert "anthropic" in warning
    assert "[pi] model" in warning
    assert (
        pi_session.omitted_provider_warning(
            configured_provider="anthropic",
            pi_model="claude-sonnet-4",
            requires_model=True,
        )
        is None
    )
    assert (
        pi_session.omitted_provider_warning(
            configured_provider=None,
            pi_model=None,
            requires_model=True,
        )
        is None
    )
