"""Tests for schema-1 session model policy loading and launch flag wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli import agy_session, codex_session, firstmate, session_model, session_script
from ai_cli.session_launch import claude_resume as launch_claude_resume
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_launch import terminal as launch_terminal


@pytest.fixture(autouse=True)
def _restore_process_environ():
    with patch.dict(os.environ, {}, clear=False):
        yield


PERSONAL_POLICY = {
    "schema_version": 1,
    "machine": "personal-host",
    "claude": {
        "family": "sonnet",
        "context": "1m",
        "model": "sonnet[1m]",
        "effort": "medium",
        "firstmate_family": "opus",
        "firstmate_model": "opus[1m]",
        "firstmate_effort": "medium",
        "subagent_family": "sonnet",
    },
    "codex": {
        "family": "terra",
        "effort": "medium",
        "firstmate_family": "sol",
        "firstmate_effort": "medium",
    },
    "agy": {
        "family": "neon",
        "effort": "medium",
        "model": "gemini-4-neon-medium",
    },
}

API_POLICY = {
    "schema_version": 1,
    "machine": "api-host",
    "claude": {
        "family": "opus",
        "context": "1m",
        "model": "opus[1m]",
        "effort": "medium",
        "firstmate_family": "opus",
        "firstmate_model": "opus[1m]",
        "firstmate_effort": "medium",
        "subagent_family": "",
    },
    "codex": {
        "family": "sol",
        "effort": "medium",
        "firstmate_family": "sol",
        "firstmate_effort": "medium",
    },
    "agy": {
        "family": "neon",
        "effort": "medium",
        "model": "gemini-4-neon-medium",
    },
}

CODEX_MODELS_CACHE = {
    "models": [
        {"slug": "gpt-6.2-sol", "visibility": "list", "priority": 1},
        {"slug": "gpt-6.2-astra", "visibility": "list", "priority": 2},
        {"slug": "gpt-6.1-terra", "visibility": "list", "priority": 3},
        {"slug": "gpt-6.1-sol", "visibility": "list", "priority": 5},
        {"slug": "gpt-6-sol", "visibility": "list", "priority": 7},
        {"slug": "gpt-6-luna", "visibility": "list", "priority": 8},
        {"slug": "gpt-5.6-sol", "visibility": "hide", "priority": 9},
        {"slug": "gpt-5.6-terra", "visibility": "hide", "priority": 10},
        {"slug": "gpt-5.6-luna", "visibility": "list", "priority": 11},
    ]
}


def _write_policy(config_home: Path, payload: object) -> Path:
    path = config_home / "ai-fleet" / "session-model.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_codex_cache(codex_home: Path, payload: object = CODEX_MODELS_CACHE) -> Path:
    path = codex_home / "models_cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_given_missing_policy_file_when_loaded_then_returns_none_and_empty_flags(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    policy = session_model.load_policy()
    assert policy is None
    assert session_model.claude_launch_flags(policy, is_firstmate=False) == []
    assert session_model.codex_launch_flags(policy, is_firstmate=False) == []
    assert session_model.agy_launch_flags(policy) == []


@pytest.mark.parametrize(
    "bad_payload",
    [
        "{not valid json",
        ["not", "a", "dict"],
        {"schema_version": 2, "machine": "box"},
        {"schema_version": 0, "machine": "box"},
        {"schema_version": True, "machine": "box"},
        {"schema_version": "1", "machine": "box"},
        {"schema_version": 1, "machine": "box", "claude": "bad"},
        {"schema_version": 1, "machine": "box", "codex": []},
        {"schema_version": 1, "machine": "box", "agy": 42},
    ],
)
def test_given_malformed_or_unsupported_policy_when_loaded_then_fails_open_to_none(tmp_path, monkeypatch, bad_payload):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, bad_payload)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    assert session_model.load_policy() is None


def test_given_relative_xdg_config_home_when_resolving_path_then_falls_back_to_home_config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")
    expected = Path.home() / ".config" / "ai-fleet" / "session-model.json"
    assert session_model.policy_path() == expected


def test_given_personal_policy_when_building_claude_flags_then_selects_ordinary_and_firstmate_models(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    policy = session_model.load_policy()
    assert policy is not None
    assert session_model.claude_launch_flags(policy, is_firstmate=False) == [
        "--model",
        "sonnet[1m]",
        "--effort",
        "medium",
    ]
    assert session_model.claude_launch_flags(policy, is_firstmate=True) == [
        "--model",
        "opus[1m]",
        "--effort",
        "medium",
    ]


def test_given_api_policy_when_building_claude_flags_then_uses_opus_and_medium(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, API_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    policy = session_model.load_policy()
    assert policy is not None
    assert policy.claude.subagent_family == ""
    assert session_model.claude_launch_flags(policy, is_firstmate=False) == [
        "--model",
        "opus[1m]",
        "--effort",
        "medium",
    ]


@pytest.mark.parametrize(
    ("existing_args", "expected"),
    [
        (["--model", "haiku"], ["--effort", "medium"]),
        (["--model=haiku"], ["--effort", "medium"]),
        (["--effort", "low"], ["--model", "sonnet[1m]"]),
        (["--effort=high"], ["--model", "sonnet[1m]"]),
        (["--model", "haiku", "--effort", "low"], []),
        (["--", "--model", "haiku"], ["--model", "sonnet[1m]", "--effort", "medium"]),
    ],
)
def test_given_explicit_claude_overrides_when_building_flags_then_user_flags_win(
    tmp_path, monkeypatch, existing_args, expected
):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    policy = session_model.load_policy()
    assert session_model.claude_launch_flags(policy, is_firstmate=False, existing_args=existing_args) == expected


def test_given_codex_cache_when_resolving_families_then_picks_highest_priority_visible_slug(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    _write_codex_cache(codex_home)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    assert session_model.resolve_codex_model("terra") == "gpt-6.1-terra"
    assert session_model.resolve_codex_model("sol") == "gpt-6.2-sol"
    assert session_model.resolve_codex_model("luna") == "gpt-6-luna"
    assert session_model.resolve_codex_model("gpt-6.1-sol") == "gpt-6.1-sol"
    assert session_model.resolve_codex_model("nonexistent") is None


def test_given_missing_codex_cache_when_building_flags_then_omits_model_and_keeps_effort(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    policy = session_model.load_policy()
    assert session_model.codex_launch_flags(policy, is_firstmate=False) == [
        "-c",
        'model_reasoning_effort="medium"',
    ]


def test_given_personal_policy_and_codex_cache_when_building_codex_flags_then_resolves_ordinary_and_firstmate(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    codex_home = tmp_path / "codex"
    _write_policy(cfg, PERSONAL_POLICY)
    _write_codex_cache(codex_home)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    policy = session_model.load_policy()
    assert session_model.codex_launch_flags(policy, is_firstmate=False) == [
        "-m",
        "gpt-6.1-terra",
        "-c",
        'model_reasoning_effort="medium"',
    ]
    assert session_model.codex_launch_flags(policy, is_firstmate=True) == [
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="medium"',
    ]
    assert session_model.codex_launch_flags(
        policy,
        is_firstmate=False,
        model_resolver=lambda family: f"custom-{family}",
    ) == ["-m", "custom-terra", "-c", 'model_reasoning_effort="medium"']


@pytest.mark.parametrize(
    ("existing_args", "expected"),
    [
        (["-m", "gpt-6.2-sol"], ["-c", 'model_reasoning_effort="medium"']),
        (["--model", "gpt-6.2-sol"], ["-c", 'model_reasoning_effort="medium"']),
        (["--model=gpt-6.2-sol"], ["-c", 'model_reasoning_effort="medium"']),
        (["-c", 'model="gpt-6.2-sol"'], ["-c", 'model_reasoning_effort="medium"']),
        (["-c", 'model_reasoning_effort="high"'], ["-m", "gpt-6.1-terra"]),
        (["--config=model_reasoning_effort=low"], ["-m", "gpt-6.1-terra"]),
        (["-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="high"'], []),
    ],
)
def test_given_explicit_codex_overrides_when_building_flags_then_user_flags_win(
    tmp_path, monkeypatch, existing_args, expected
):
    cfg = tmp_path / "cfg"
    codex_home = tmp_path / "codex"
    _write_policy(cfg, PERSONAL_POLICY)
    _write_codex_cache(codex_home)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    policy = session_model.load_policy()
    assert session_model.codex_launch_flags(policy, is_firstmate=False, existing_args=existing_args) == expected


@pytest.mark.parametrize(
    ("existing_args", "expected"),
    [
        ([], ["-m", "gemini-4-neon-medium"]),
        (["-m", "gemini-4-carbon-high"], []),
        (["--model", "gemini-4-carbon-high"], []),
        (["--model=gemini-4-carbon-high"], []),
        (["--", "-m", "not-a-flag"], ["-m", "gemini-4-neon-medium"]),
    ],
)
def test_given_agy_policy_and_overrides_when_building_flags_then_respects_user_override(
    tmp_path, monkeypatch, existing_args, expected
):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    policy = session_model.load_policy()
    assert session_model.agy_launch_flags(policy, existing_args=existing_args) == expected


def test_given_role_env_or_chief_name_when_checking_firstmate_then_identifies_chief_sessions():
    assert session_model.is_firstmate_session("myproject-agent", environ={firstmate.ROLE_ENV: firstmate.ROLE}) is True
    assert session_model.is_firstmate_session("myproject-chief-1", environ={}, chief_session_name="chief") is True
    assert session_model.is_firstmate_session("chief", environ={}, chief_session_name="chief") is True
    assert session_model.is_firstmate_session("myproject-agent", environ={}, chief_session_name="chief") is False


def _write_firstmate_config(cfg_base: Path, session_name: str = "chief") -> Path:
    path = cfg_base / "ai-cli-utils" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'[firstmate]\nsession_name = "{session_name}"\n', encoding="utf-8")
    return path


def _set_config_home(monkeypatch: pytest.MonkeyPatch, cfg_base: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_base))
    monkeypatch.setenv("APPDATA", str(cfg_base))


def test_given_personal_policy_when_building_bare_claude_command_then_injects_default_or_firstmate_flags(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    _write_firstmate_config(cfg)
    _set_config_home(monkeypatch, cfg)
    monkeypatch.delenv(firstmate.ROLE_ENV, raising=False)
    monkeypatch.setattr(launch_engine_command, "_is_root", lambda: False)
    monkeypatch.setattr(launch_claude_resume, "_pick_with_archive_restore", lambda *_a, **_kw: (None, None))

    ordinary = launch_engine_command._bare_engine_command("c", "myproject-agent", tmp_path, None, "", [])
    assert ordinary == [
        "claude",
        "--dangerously-skip-permissions",
        "--settings",
        '{"permissions":{"defaultMode":"bypassPermissions"}}',
        "--model",
        "sonnet[1m]",
        "--effort",
        "medium",
        "--name",
        "myproject-agent",
    ]

    override = launch_engine_command._bare_engine_command(
        "c", "myproject-agent", tmp_path, None, "", ["--model", "haiku"]
    )
    assert override == [
        "claude",
        "--dangerously-skip-permissions",
        "--settings",
        '{"permissions":{"defaultMode":"bypassPermissions"}}',
        "--effort",
        "medium",
        "--name",
        "myproject-agent",
        "--model",
        "haiku",
    ]

    monkeypatch.setenv(firstmate.ROLE_ENV, firstmate.ROLE)
    chief = launch_engine_command._bare_engine_command("c", "myproject-chief-1", tmp_path, None, "", [])
    assert chief == [
        "claude",
        "--dangerously-skip-permissions",
        "--settings",
        '{"permissions":{"defaultMode":"bypassPermissions"}}',
        "--model",
        "opus[1m]",
        "--effort",
        "medium",
        "--name",
        "myproject-chief-1",
    ]


def test_given_api_policy_when_building_bare_claude_command_then_uses_opus(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, API_POLICY)
    _set_config_home(monkeypatch, cfg)
    monkeypatch.delenv(firstmate.ROLE_ENV, raising=False)
    monkeypatch.setattr(launch_engine_command, "_is_root", lambda: False)
    monkeypatch.setattr(launch_claude_resume, "_pick_with_archive_restore", lambda *_a, **_kw: (None, None))

    cmd = launch_engine_command._bare_engine_command("c", "myproject-agent", tmp_path, None, "", [])
    assert cmd == [
        "claude",
        "--dangerously-skip-permissions",
        "--settings",
        '{"permissions":{"defaultMode":"bypassPermissions"}}',
        "--model",
        "opus[1m]",
        "--effort",
        "medium",
        "--name",
        "myproject-agent",
    ]


def test_given_personal_policy_when_generating_claude_session_script_then_adds_model_flags_and_preserves_attach(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    _write_firstmate_config(cfg)
    _set_config_home(monkeypatch, cfg)
    monkeypatch.delenv(firstmate.ROLE_ENV, raising=False)

    ordinary = session_script.get_engine_script(
        "c", "myproject-agent", "c-myproject-agent", "c-myproject-", "myproject"
    )
    assert (
        "run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings --model 'sonnet[1m]' --effort medium "
        '--resume "$session_id" --name "$ai_name"'
    ) in ordinary
    assert (
        "run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings --model 'sonnet[1m]' --effort medium --name \"$ai_name\""
        in ordinary
    )
    assert 'run_agent claude attach "$bg_target"' in ordinary

    chief_by_name = session_script.get_engine_script(
        "c", "myproject-chief-1", "c-myproject-chief-1", "c-myproject-", "myproject"
    )
    assert (
        "run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings --model 'opus[1m]' --effort medium --name \"$ai_name\""
        in chief_by_name
    )

    overridden = session_script.get_engine_script(
        "c",
        "myproject-agent",
        "c-myproject-agent",
        "c-myproject-",
        "myproject",
        claude_args=["--model", "haiku"],
    )
    assert (
        'run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings --effort medium --model haiku --name "$ai_name"'
        in overridden
    )
    assert "sonnet[1m]" not in overridden


def test_given_missing_policy_when_generating_claude_session_script_then_lines_are_unchanged(tmp_path, monkeypatch):
    _set_config_home(monkeypatch, tmp_path / "empty")
    monkeypatch.delenv(firstmate.ROLE_ENV, raising=False)
    script = session_script.get_engine_script("c", "myproject-agent", "c-myproject-agent", "c-myproject-", "myproject")
    assert (
        'run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings --resume "$session_id" --name "$ai_name"'
        in script
    )
    assert (
        'run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings --name "$ai_name"'
        in script
    )


def test_given_personal_policy_when_building_bare_codex_command_then_injects_resolved_model_and_effort(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    codex_home = tmp_path / "codex"
    _write_policy(cfg, PERSONAL_POLICY)
    _write_codex_cache(codex_home)
    _set_config_home(monkeypatch, cfg)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv(firstmate.ROLE_ENV, raising=False)
    monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])
    _write_firstmate_config(cfg)

    monkeypatch.setattr(codex_session, "find_thread", lambda _name: None)
    fresh = launch_engine_command._bare_engine_command("cx", "myproject-agent", tmp_path, None, "", [])
    assert fresh == [
        "codex",
        "--dangerously-bypass-approvals-and-sandbox",
        "--no-daemon",
        "-m",
        "gpt-6.1-terra",
        "-c",
        'model_reasoning_effort="medium"',
    ]

    monkeypatch.setattr(codex_session, "find_thread", lambda _name: "11111111-1111-1111-1111-111111111111")
    resumed = launch_engine_command._bare_engine_command("cx", "myproject-agent", tmp_path, None, "", [])
    assert resumed == [
        "codex",
        "--dangerously-bypass-approvals-and-sandbox",
        "resume",
        "--no-daemon",
        "-m",
        "gpt-6.1-terra",
        "-c",
        'model_reasoning_effort="medium"',
        "11111111-1111-1111-1111-111111111111",
    ]
    assert resumed[:3] == ["codex", "--dangerously-bypass-approvals-and-sandbox", "resume"]

    monkeypatch.setenv(firstmate.ROLE_ENV, firstmate.ROLE)
    chief = launch_engine_command._bare_engine_command("cx", "myproject-chief-1", tmp_path, None, "", [])
    assert chief == [
        "codex",
        "--dangerously-bypass-approvals-and-sandbox",
        "resume",
        "--no-daemon",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="medium"',
        "11111111-1111-1111-1111-111111111111",
    ]

    override = launch_engine_command._bare_engine_command(
        "cx", "myproject-chief-1", tmp_path, None, "", ["-m", "gpt-6-luna"]
    )
    assert override == [
        "codex",
        "--dangerously-bypass-approvals-and-sandbox",
        "resume",
        "--no-daemon",
        "-c",
        'model_reasoning_effort="medium"',
        "11111111-1111-1111-1111-111111111111",
        "-m",
        "gpt-6-luna",
    ]


@pytest.mark.skipif(codex_session.os.name != "posix", reason="codex_session launch exec requires POSIX")
def test_given_personal_policy_when_codex_trampoline_launches_then_passes_resolved_flags_and_respects_overrides(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    codex_home = tmp_path / "codex"
    _write_policy(cfg, PERSONAL_POLICY)
    _write_codex_cache(codex_home)
    _set_config_home(monkeypatch, cfg)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv(codex_session.SESSION_NAME_ENV, "myproject-agent")
    monkeypatch.delenv(firstmate.ROLE_ENV, raising=False)
    _write_firstmate_config(cfg)
    monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])
    monkeypatch.setattr(
        codex_session,
        "prepare",
        lambda *_a, **_kw: ("new", "hooks.SessionStart=[]", str(tmp_path / "slot.json"), "tok-1"),
    )
    monkeypatch.setattr(
        codex_session.subprocess,
        "run",
        lambda *_a, **_kw: type("R", (), {"returncode": 0, "stdout": "codex-cli 0.172.0\n"})(),
    )

    execs: list[list[str]] = []
    with (
        patch("ai_cli.codex_control.start"),
        patch.object(launch_terminal, "_exec_handoff", side_effect=lambda _bin, argv: execs.append(list(argv))),
    ):
        assert (
            codex_session.main(
                ["launch", str(tmp_path / "slot.json"), str(tmp_path), "cx-myproject-agent", "true", "local-tmux"]
            )
            == 0
        )
        monkeypatch.setenv(firstmate.ROLE_ENV, firstmate.ROLE)
        monkeypatch.setenv(codex_session.SESSION_NAME_ENV, "myproject-chief-1")
        assert (
            codex_session.main(
                ["launch", str(tmp_path / "slot.json"), str(tmp_path), "cx-myproject-chief-1", "true", "local-tmux"]
            )
            == 0
        )
        assert (
            codex_session.main(
                [
                    "launch",
                    str(tmp_path / "slot.json"),
                    str(tmp_path),
                    "cx-myproject-chief-1",
                    "true",
                    "local-tmux",
                    "--",
                    "-m",
                    "gpt-6-luna",
                ]
            )
            == 0
        )

    assert execs[0] == [
        "codex",
        "-c",
        "hooks.SessionStart=[]",
        "-c",
        "check_for_update_on_startup=false",
        "--dangerously-bypass-approvals-and-sandbox",
        "-m",
        "gpt-6.1-terra",
        "-c",
        'model_reasoning_effort="medium"',
        "--no-daemon",
    ]
    assert execs[1] == [
        "codex",
        "-c",
        "hooks.SessionStart=[]",
        "-c",
        "check_for_update_on_startup=false",
        "--dangerously-bypass-approvals-and-sandbox",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="medium"',
        "--no-daemon",
    ]
    assert execs[2] == [
        "codex",
        "-c",
        "hooks.SessionStart=[]",
        "-c",
        "check_for_update_on_startup=false",
        "--dangerously-bypass-approvals-and-sandbox",
        "-c",
        'model_reasoning_effort="medium"',
        "--no-daemon",
        "-m",
        "gpt-6-luna",
    ]


def test_given_personal_policy_when_building_agy_interactive_argv_then_injects_default_unless_overridden(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    cwd = tmp_path / "repo"
    bridge = tmp_path / "bridge"

    default_argv = agy_session._interactive_argv("agy-run", cwd, bridge, ["--conversation", "conv-1"])
    assert default_argv == [
        "agy-run",
        "interactive",
        "-C",
        str(cwd),
        "--bridge-dir",
        str(bridge),
        "-m",
        "gemini-4-neon-medium",
        "--",
        "--conversation",
        "conv-1",
    ]

    explicit_short = agy_session._interactive_argv("agy-run", cwd, bridge, ["-m", "gemini-4-carbon-high"])
    assert explicit_short == [
        "agy-run",
        "interactive",
        "-C",
        str(cwd),
        "--bridge-dir",
        str(bridge),
        "-m",
        "gemini-4-carbon-high",
        "--",
    ]

    explicit_eq = agy_session._interactive_argv("agy-run", cwd, bridge, ["--model=gemini-4-carbon-high"])
    assert explicit_eq == [
        "agy-run",
        "interactive",
        "-C",
        str(cwd),
        "--bridge-dir",
        str(bridge),
        "-m",
        "gemini-4-carbon-high",
        "--",
    ]

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "missing"))
    fail_open = agy_session._interactive_argv("agy-run", cwd, bridge, [])
    assert fail_open == ["agy-run", "interactive", "-C", str(cwd), "--bridge-dir", str(bridge), "--"]


def test_given_personal_policy_when_unconfined_agy_main_launches_then_passes_model_unless_overridden(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "cfg"
    _write_policy(cfg, PERSONAL_POLICY)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setattr(agy_session, "subscription_refusal", lambda **_kw: None)
    monkeypatch.setattr(agy_session, "_confined_requested", lambda _flag: False)
    monkeypatch.setattr(agy_session, "_detect_version", lambda _exe: "1.0.0")
    monkeypatch.setattr(
        agy_session,
        "prepare",
        lambda *_a, **_kw: ("new", str(tmp_path / "slot.agy.json"), "tok-1"),
    )
    monkeypatch.setattr(agy_session, "ensure_confirm_plugin", lambda: None)

    execs: list[list[str]] = []
    with (
        patch("ai_cli.trust.ensure_agy_workspace_trusted"),
        patch.object(launch_terminal, "_exec_handoff", side_effect=lambda _bin, argv: execs.append(list(argv))),
    ):
        assert (
            agy_session.main(
                [
                    "launch",
                    str(tmp_path / "slot.agy.json"),
                    str(tmp_path),
                    "g-myproject-agent",
                    "myproject-agent",
                    "true",
                    "bare",
                ]
            )
            == 0
        )
        assert (
            agy_session.main(
                [
                    "launch",
                    str(tmp_path / "slot.agy.json"),
                    str(tmp_path),
                    "g-myproject-agent",
                    "myproject-agent",
                    "true",
                    "bare",
                    "--",
                    "--model",
                    "gemini-4-carbon-high",
                ]
            )
            == 0
        )

    assert execs[0] == ["agy", "--model", "gemini-4-neon-medium"]
    assert execs[1] == ["agy", "--model", "gemini-4-carbon-high"]
