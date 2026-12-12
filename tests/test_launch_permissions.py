"""Behavior tests for default-unlocked launch permissions and per-machine agy options."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ai_cli import codex_session, main
from ai_cli.launch_permissions import (
    AgyLaunchOverrides,
    LaunchPermissionError,
    codex_permission_flags,
    remote_permission_args,
    resolve_launch_permissions,
)
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import terminal as launch_terminal
from ai_cli.session_script import get_engine_script


def test_given_empty_config_when_resolving_permissions_then_every_engine_defaults_to_unlocked():
    for engine in ("c", "cx", "g"):
        perms = resolve_launch_permissions(engine, {})
        assert perms.mode == "unlocked"
        assert perms.source == "built-in default"
        assert not perms.is_sandboxed

    agy_perms = resolve_launch_permissions("g", {})
    by_name = {opt.name: opt for opt in agy_perms.agy_options}
    assert by_name["skip_permissions"].passed is True
    assert by_name["skip_permissions"].source == "built-in default"
    assert by_name["sandbox"].passed is False
    assert by_name["mode"].value == "auto"
    assert by_name["mode"].passed is True
    assert by_name["remote_control"].passed is False
    assert agy_perms.agy_extra_args() == ["--dangerously-skip-permissions", "--mode", "auto"]


def test_given_machine_and_engine_profiles_when_resolving_then_option_beats_profile_beats_default():
    cfg = {
        "machine": {
            "host_id": "host-a",
            "permission_mode": "sandboxed",
            "hosts": {"host-a": {"permission_mode": "sandboxed"}},
        },
        "codex": {
            "permission_mode": "unlocked",
            "hosts": {"host-a": {"permission_mode": "sandboxed"}},
        },
    }

    from_host_engine = resolve_launch_permissions("cx", cfg)
    assert from_host_engine.mode == "sandboxed"
    assert from_host_engine.source == "[codex.hosts.host-a] permission_mode"

    from_engine = resolve_launch_permissions(
        "cx", {**cfg, "machine": {"host_id": "host-b", "permission_mode": "sandboxed"}}
    )
    assert from_engine.mode == "unlocked"
    assert from_engine.source == "[codex] permission_mode"

    from_machine = resolve_launch_permissions("c", cfg)
    assert from_machine.mode == "sandboxed"
    assert from_machine.source == "[machine.hosts.host-a] permission_mode"

    cli_unlocked = resolve_launch_permissions("cx", cfg, unlocked=True)
    assert cli_unlocked.mode == "unlocked"
    assert cli_unlocked.source == "-U/--unlocked"

    cli_sandbox = resolve_launch_permissions("cx", {}, sandbox=True)
    assert cli_sandbox.mode == "sandboxed"
    assert cli_sandbox.source == "-s/--sandbox"


def test_given_agy_profile_and_cli_overrides_when_resolving_then_each_option_tracks_precedence_and_source():
    cfg = {
        "machine": {"host_id": "host-a", "permission_mode": "unlocked"},
        "agy": {
            "mode": "accept-edits",
            "remote_control": True,
            "effort": "high",
            "model": "model-base",
            "hosts": {
                "host-a": {
                    "effort": "max",
                    "model": "model-host",
                }
            },
        },
    }
    perms = resolve_launch_permissions("g", cfg)
    by_name = {opt.name: opt for opt in perms.agy_options}
    assert by_name["skip_permissions"].value is True
    assert by_name["skip_permissions"].source == "[machine] permission_mode"
    assert by_name["mode"].value == "accept-edits"
    assert by_name["mode"].source == "[agy] mode"
    assert by_name["remote_control"].value is True
    assert by_name["remote_control"].source == "[agy] remote_control"
    assert by_name["effort"].value == "max"
    assert by_name["effort"].source == "[agy.hosts.host-a] effort"
    assert by_name["model"].value == "model-host"
    assert by_name["model"].source == "[agy.hosts.host-a] model"

    overrides = AgyLaunchOverrides.from_cli(
        skip_permissions="off",
        agent_mode="plan",
        remote_control="off",
        effort="default",
        model="model-cli",
    )
    overridden = resolve_launch_permissions("g", cfg, agy_overrides=overrides)
    ov_by_name = {opt.name: opt for opt in overridden.agy_options}
    assert ov_by_name["skip_permissions"].passed is False
    assert ov_by_name["skip_permissions"].source == "-I/--skip-permissions"
    assert ov_by_name["mode"].value == "plan"
    assert ov_by_name["mode"].source == "-M/--agent-mode"
    assert ov_by_name["remote_control"].passed is False
    assert ov_by_name["remote_control"].source == "-C/--remote-control"
    assert ov_by_name["effort"].passed is False
    assert ov_by_name["effort"].source == "-E/--effort"
    assert ov_by_name["model"].value == "model-cli"
    assert ov_by_name["model"].source == "-L/--model"
    assert overridden.agy_extra_args() == ["--mode", "plan", "--model", "model-cli"]


def test_given_sandbox_and_unlocked_together_when_resolving_then_refuses():
    with pytest.raises(LaunchPermissionError, match="cannot combine"):
        resolve_launch_permissions("g", {}, sandbox=True, unlocked=True)

    runner = CliRunner()
    result = runner.invoke(main._cli_group, ["g", "-s", "-U", "--dry-run"])
    assert result.exit_code != 0
    assert "cannot combine -s/--sandbox and -U/--unlocked" in result.output


def test_given_invalid_config_permission_values_when_resolving_then_raises():
    with pytest.raises(LaunchPermissionError, match="permission_mode"):
        resolve_launch_permissions("cx", {"machine": {"permission_mode": "strict"}})
    with pytest.raises(LaunchPermissionError, match="skip_permissions"):
        resolve_launch_permissions("g", {"agy": {"skip_permissions": "yes"}})
    with pytest.raises(LaunchPermissionError, match="effort"):
        resolve_launch_permissions("g", {"agy": {"effort": "turbo"}})


def test_given_agy_print_mode_when_resolving_then_never_injects_skip_permissions_or_auto_mode():
    perms = resolve_launch_permissions("g", {}, print_mode=True)
    assert perms.agy_extra_args(print_mode=True) == []
    by_name = {opt.name: opt for opt in perms.agy_options}
    assert by_name["skip_permissions"].passed is False
    assert by_name["mode"].passed is False


def test_given_codex_permission_flags_when_unlocked_sandboxed_or_user_overridden_then_returns_expected_flags():
    assert codex_permission_flags(sandbox=False) == ["--dangerously-bypass-approvals-and-sandbox"]
    assert codex_permission_flags(sandbox=True) == ["--sandbox", "workspace-write"]
    assert codex_permission_flags(sandbox=False, extra_args=["--sandbox", "read-only"]) == []
    assert codex_permission_flags(sandbox=True, extra_args=["--dangerously-bypass-approvals-and-sandbox"]) == []


@pytest.fixture
def restore_process_environment():
    with patch.dict(os.environ):
        yield


@pytest.mark.usefixtures("restore_process_environment")
def test_given_bare_engine_command_when_unlocked_vs_sandboxed_then_sets_claude_and_codex_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(launch_engine_command, "_is_root", lambda: False)
    monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])
    monkeypatch.setattr(codex_session, "find_thread", lambda _name: None)

    cc_unlocked = launch_engine_command._bare_engine_command(
        "c", "myproject-1", tmp_path, None, "--no-sandbox", [], sandbox=False
    )
    cc_sandboxed = launch_engine_command._bare_engine_command(
        "c", "myproject-1", tmp_path, None, "-s", [], sandbox=True
    )
    assert "--dangerously-skip-permissions" in cc_unlocked
    assert "--dangerously-skip-permissions" not in cc_sandboxed
    assert "--settings" not in cc_sandboxed

    cx_unlocked = launch_engine_command._bare_engine_command(
        "cx", "myproject-1", tmp_path, None, "--no-sandbox", [], sandbox=False
    )
    cx_sandboxed = launch_engine_command._bare_engine_command(
        "cx", "myproject-1", tmp_path, None, "-s", [], sandbox=True
    )
    assert cx_unlocked == ["codex", "--dangerously-bypass-approvals-and-sandbox", "--no-daemon"]
    assert cx_sandboxed == ["codex", "--sandbox", "workspace-write", "--no-daemon"]


@pytest.mark.skipif(os.name != "posix", reason="Codex exec identity launch is POSIX-only")
@pytest.mark.usefixtures("restore_process_environment")
def test_given_codex_session_launch_when_unlocked_vs_sandboxed_then_passes_mode_on_fresh_and_resume(
    tmp_path, monkeypatch
):
    captured: list[list[str]] = []

    def fake_exec(_file: str, args: list[str], **_kwargs) -> None:
        captured.append(list(args))
        raise SystemExit(0)

    monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])
    monkeypatch.setattr(
        codex_session.subprocess,
        "run",
        lambda *_a, **_kw: type("R", (), {"returncode": 0, "stdout": "codex-cli 0.172.0\n"})(),
    )
    monkeypatch.setattr("ai_cli.codex_control.start", lambda _record: True)
    monkeypatch.setattr(launch_terminal, "_exec_handoff", fake_exec)

    record = tmp_path / "cx-myproject-1.codex.json"
    with patch.object(
        codex_session, "prepare", return_value=("new", codex_session.HOOK_DECLARATION, str(record), "tok")
    ):
        with pytest.raises(SystemExit):
            codex_session.main(["launch", str(record), str(tmp_path), "cx-myproject-1", "true", "local-tmux"])
        with pytest.raises(SystemExit):
            codex_session.main(
                ["launch", str(record), str(tmp_path), "cx-myproject-1", "true", "local-tmux", "--sandbox"]
            )

    thread = "11111111-2222-3333-4444-555555555555"
    with patch.object(
        codex_session, "prepare", return_value=(thread, codex_session.HOOK_DECLARATION, str(record), "tok")
    ):
        with pytest.raises(SystemExit):
            codex_session.main(["launch", str(record), str(tmp_path), "cx-myproject-1", "false", "local-tmux"])
        with pytest.raises(SystemExit):
            codex_session.main(
                ["launch", str(record), str(tmp_path), "cx-myproject-1", "false", "local-tmux", "--sandbox"]
            )

    assert "--dangerously-bypass-approvals-and-sandbox" in captured[0]
    assert captured[1][captured[1].index("--sandbox") : captured[1].index("--sandbox") + 2] == [
        "--sandbox",
        "workspace-write",
    ]
    assert captured[2][captured[2].index("resume") - 1 : captured[2].index("resume") + 1] == [
        "--dangerously-bypass-approvals-and-sandbox",
        "resume",
    ]
    assert captured[3][captured[3].index("resume") - 2 : captured[3].index("resume") + 1] == [
        "--sandbox",
        "workspace-write",
        "resume",
    ]


def test_given_generated_session_script_when_refreshed_from_meta_then_keeps_permission_mode_and_agy_options(tmp_path):
    cx_sandbox_script = get_engine_script(
        "cx", "myproject-1", "cx-myproject-1", "cx-myproject-", "myproject", sandbox=True, worktree_dir=str(tmp_path)
    )
    assert (
        'ai_cli.codex_session launch "$_ai_state_dir/sessions/$tmux_session.codex.json" "$PWD" "$tmux_session" "$first_run" local-tmux --sandbox'
        in cx_sandbox_script
    )

    cx_unlocked_script = get_engine_script(
        "cx", "myproject-1", "cx-myproject-1", "cx-myproject-", "myproject", sandbox=False, worktree_dir=str(tmp_path)
    )
    assert "local-tmux --sandbox" not in cx_unlocked_script

    cc_sandbox_script = get_engine_script(
        "c", "myproject-1", "c-myproject-1", "c-myproject-", "myproject", sandbox=True, worktree_dir=str(tmp_path)
    )
    assert "if [[ $(id -u) -eq 0 ]] || true; then" in cc_sandbox_script
    assert 'claude_perms_flag="--dangerously-skip-permissions"' in cc_sandbox_script

    agy_script = get_engine_script(
        "g",
        "myproject-1",
        "g-myproject-1",
        "g-myproject-",
        "myproject",
        sandbox=False,
        worktree_dir=str(tmp_path),
        agy_args=["--dangerously-skip-permissions", "--mode", "auto", "--effort", "high"],
    )
    assert "--dangerously-skip-permissions --mode auto --effort high" in agy_script
    meta_line = next(line for line in agy_script.splitlines() if "printf '%s'" in line and "session-meta-" in line)
    assert "--dangerously-skip-permissions" in meta_line
    meta = {
        "engine": "g",
        "ai_name": "myproject-1",
        "session": "g-myproject-1",
        "prefix": "g-myproject-",
        "project_prefix": "myproject",
        "sandbox": False,
        "worktree_dir": "",
        "agy_cmd": "agy",
        "agy_args": ["--dangerously-skip-permissions", "--mode", "auto", "--effort", "high"],
    }
    refreshed = launch_engine_command._engine_script_from_meta(meta, expected_session="g-myproject-1")
    assert "--dangerously-skip-permissions --mode auto --effort high" in refreshed


def test_given_agy_dry_run_when_printing_plan_then_lists_mode_every_agy_option_and_sources(capsys):
    cfg = {
        "machine": {"host_id": "host-a", "permission_mode": "unlocked"},
        "agy": {"effort": "high"},
    }
    overrides = AgyLaunchOverrides.from_cli(agent_mode="accept-edits")
    with (
        patch("ai_cli.tmux_setup.tmux_runs", return_value=True),
        patch("ai_cli.tmux_setup.formats_expand", return_value=True),
        patch(
            "ai_cli.tmux_setup.probe",
            return_value=main._tmux_setup.TmuxReport(
                present=True, path="/usr/bin/tmux", client_version="3.5a", server_version="3.5a"
            ),
        ),
        patch("ai_cli.session.detect_repo_root", return_value="/tmp/repo"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.get_project_prefix", return_value="test"),
        patch("ai_cli.session.is_current_project_resolved", return_value=True),
        patch("ai_cli.session_launch.identity._resolve_session_identity", return_value=("g-test-1", "test-1")),
        patch("ai_cli.tmux_setup.tmux_present", return_value=True),
    ):
        session_launch._do_session_launch(
            engine="g",
            name="1",
            resume=False,
            once=False,
            bare=False,
            notify=False,
            sandbox=False,
            no_worktree=False,
            no_direnv=True,
            remote=False,
            project="",
            is_remote=False,
            project_prefix_override="test",
            extra_args=[],
            config=cfg,
            dry_run=True,
            agy_overrides=overrides,
        )

    captured = capsys.readouterr()
    assert "permissions unlocked ([machine] permission_mode)" in captured.out
    assert "--dangerously-skip-permissions ([machine] permission_mode)" in captured.out
    assert "--sandbox off ([machine] permission_mode)" in captured.out
    assert "--mode accept-edits (-M/--agent-mode)" in captured.out
    assert "--remote-control off (built-in default)" in captured.out
    assert "--effort high ([agy] effort)" in captured.out
    assert "--model unset (built-in default)" in captured.out
    assert "permissions unlocked ([machine] permission_mode)" in captured.err


def test_given_remote_launch_when_no_override_vs_explicit_override_then_forwards_only_explicit_flags(capsys):
    assert remote_permission_args(engine="cx") == []
    assert remote_permission_args(engine="cx", sandbox=True) == ["--sandbox"]
    assert remote_permission_args(engine="cx", unlocked=True) == ["--unlocked"]
    assert remote_permission_args(
        engine="g",
        unlocked=True,
        agy_overrides=AgyLaunchOverrides.from_cli(agent_mode="auto", effort="max"),
    ) == ["--unlocked", "--agent-mode", "auto", "--effort", "max"]

    cfg = {
        "machine": {"host_id": "host-local", "permission_mode": "sandboxed"},
        "remote": {"default_machine": "server", "machines": {"server": {"host": "192.0.2.10", "user": "user"}}},
        "project_prefixes": {"myproject": "myp"},
    }
    with (
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config.resolve_project_alias", return_value="myproject"),
        patch("ai_cli.config.resolve_project_prefix_by_name", return_value="myp"),
    ):
        session_launch._do_session_launch(
            engine="g",
            name="1",
            resume=False,
            once=False,
            bare=False,
            notify=False,
            sandbox=False,
            no_worktree=False,
            no_direnv=True,
            remote=True,
            project="myproject",
            is_remote=False,
            project_prefix_override="myp",
            extra_args=[],
            config=cfg,
            dry_run=True,
        )
    out_default = capsys.readouterr().out
    assert "remote machine profile default" in out_default
    assert "--sandbox" not in out_default
    assert "--unlocked" not in out_default

    with (
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config.resolve_project_alias", return_value="myproject"),
        patch("ai_cli.config.resolve_project_prefix_by_name", return_value="myp"),
    ):
        session_launch._do_session_launch(
            engine="g",
            name="1",
            resume=False,
            once=False,
            bare=False,
            notify=False,
            sandbox=False,
            unlocked=True,
            no_worktree=False,
            no_direnv=True,
            remote=True,
            project="myproject",
            is_remote=False,
            project_prefix_override="myp",
            extra_args=[],
            config=cfg,
            dry_run=True,
            agy_overrides=AgyLaunchOverrides.from_cli(effort="high"),
        )
    out_override = capsys.readouterr().out
    assert "--unlocked --effort high (overrides remote machine profile)" in out_override
    assert "--unlocked --effort high 1" in out_override


def test_given_codex_permission_config_when_unlocked_sandboxed_or_user_overridden_then_returns_server_overrides():
    from ai_cli.launch_permissions import codex_permission_config

    assert codex_permission_config(sandbox=False) == [
        "-c",
        'approval_policy="never"',
        "-c",
        'sandbox_mode="danger-full-access"',
    ]
    assert codex_permission_config(sandbox=True) == ["-c", 'sandbox_mode="workspace-write"']
    assert codex_permission_config(sandbox=False, extra_args=["--sandbox", "read-only"]) == []
