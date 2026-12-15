"""Exercise restart settings and explanations through the registered CLI commands."""

import json
import sys

import pytest
from click.testing import CliRunner
from test_session_restart_policy import SESSION
from test_session_restart_policy import restart_files as restart_files

from ai_cli import main
from ai_cli import session_registry as registry
from ai_cli import session_restart_policy as policy
from ai_cli.iterm2 import _PERSISTENCE_DEFAULTS


@pytest.mark.parametrize(
    ("option", "key", "machine", "argument", "session"),
    [
        ("--relaunch", "relaunch", "never", "always", "always"),
        ("--reattach", "reattach", "always", "never", "never"),
        ("--after", "if_running_after", ["machine_reboot"], "terminal_quit_or_crash", ["terminal_quit_or_crash"]),
    ],
)
def test_given_machine_setting_when_override_is_set_and_cleared_then_precedence_changes(
    restart_files, option, key, machine, argument, session
):
    cfg, record, _ = restart_files
    cfg.write_text(f"[session_restart]\n{key} = {json.dumps(machine)}\n", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(main._cli_group, ["set-restart", SESSION, option, argument])
    assert result.exit_code == 0, result.output
    assert json.loads(record.read_text(encoding="utf-8"))["sessions"][0]["restart"] == {key: session}
    assert policy.decide_restart(SESSION)["settings"][key] == {"value": session, "source": "session"}
    result = runner.invoke(main._cli_group, ["set-restart", SESSION, option, "default"])
    assert result.exit_code == 0, result.output
    assert "restart" not in json.loads(record.read_text(encoding="utf-8"))["sessions"][0]
    assert policy.decide_restart(SESSION)["settings"][key] == {"value": machine, "source": "machine"}


def test_given_an_override_when_session_record_is_replaced_then_override_survives(restart_files):
    result = CliRunner().invoke(main._cli_group, ["set-restart", SESSION, "-r", "never"])
    assert result.exit_code == 0, result.output
    registry.record_launch(
        kind="local",
        name=SESSION,
        relaunch_argv=[],
        cwd=None,
        remote=None,
        tty="",
        iterm_session_id=None,
        launcher_pid=123,
        config=_PERSISTENCE_DEFAULTS,
    )
    assert policy.decide_restart(SESSION)["settings"]["relaunch"] == {"value": "never", "source": "session"}


@pytest.mark.parametrize("options", [[], ["--reattach", "auto"], ["--after", "manual_exit"]])
def test_given_invalid_set_request_when_invoked_then_registry_is_unchanged(restart_files, options):
    _, record, _ = restart_files
    before = record.read_bytes()
    result = CliRunner().invoke(main._cli_group, ["set-restart", SESSION, *options])
    assert result.exit_code != 0
    assert record.read_bytes() == before


def test_given_unknown_session_when_set_then_cli_names_it(restart_files):
    result = CliRunner().invoke(main._cli_group, ["set-restart", "missing-session", "-r", "never"])
    assert result.exit_code != 0
    assert "unknown session: missing-session" in result.output


def test_given_session_with_history_when_explained_then_text_shows_facts_sources_and_outcomes(restart_files):
    latest = policy.decide_restart(SESSION)
    result = CliRunner().invoke(main._cli_group, ["explain-restart", SESSION, "-t", "terminal_start"])
    assert result.exit_code == 0, result.output
    assert 'trigger: "terminal_start"' in result.output
    assert "boot_match: true" in result.output
    assert "process_alive: true" in result.output
    for key in ("relaunch", "reattach"):
        assert f'"{key}": {{"value": "if_running", "source": "default"}}' in result.output
        assert f'{key}: {{"verdict": "not-implemented", "rule": "not-implemented"' in result.output
    assert (
        '"if_running_after": {"value": ["machine_reboot", "terminal_quit_or_crash"], "source": "default"}'
        in result.output
    )
    assert f"Logged decision: {json.dumps(latest)}" in result.output


def _state_snapshot(base):
    return {entry.relative_to(base): None if entry.is_dir() else entry.read_bytes() for entry in base.rglob("*")}


@pytest.mark.parametrize("legacy", [False, True])
def test_given_state_tree_when_explained_then_every_path_and_byte_is_unchanged(restart_files, legacy):
    _, record, _ = restart_files
    base = record.parent.parent
    if legacy:
        if sys.platform == "win32":
            pytest.skip("Windows does not migrate a legacy XDG state tree")
        record.parent.rename(base / "ai-cli")
    before = _state_snapshot(base)
    result = CliRunner().invoke(main._cli_group, ["explain-restart", SESSION])
    assert result.exit_code == 0, result.output
    assert _state_snapshot(base) == before


def test_given_unknown_session_when_explained_then_cli_names_it(restart_files):
    result = CliRunner().invoke(main._cli_group, ["explain-restart", "missing-session"])
    assert result.exit_code != 0
    assert "unknown session: missing-session" in result.output


def test_given_stale_configuration_when_explained_then_keys_and_replacements_are_listed(restart_files):
    cfg, _, _ = restart_files
    cfg.write_text(
        '[session_relaunch]\non_boot = true\ncauses = ["stale"]\n'
        "[iterm2.persistence.restore]\nenabled = true\non_startup = true\non_demand = false\n"
        "[iterm2.persistence.restore.relaunch]\non_terminal_reopen = true\n"
        "[iterm2.persistence.restore.relaunch.scenarios]\nhost_reboot = true\n"
        "[launch_resume]\nmode = 'legacy'\n[launch_resume.scenarios]\nmanual_exit = true\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(main._cli_group, ["explain-restart", "-j"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["stale_keys"] == {
        "session_relaunch.on_boot": "session_restart.relaunch",
        "session_relaunch.causes": "session_restart.relaunch",
        "iterm2.persistence.restore.enabled": "session_restart.reattach",
        "iterm2.persistence.restore.on_startup": "session_restart.reattach",
        "iterm2.persistence.restore.on_demand": "session_restart.reattach",
        "iterm2.persistence.restore.relaunch.on_terminal_reopen": "session_restart.relaunch and session_restart.reattach",
        "iterm2.persistence.restore.relaunch.scenarios.host_reboot": "session_restart.relaunch and session_restart.reattach",
        "launch_resume.mode": "launch_resume.resume_prompt",
        "launch_resume.scenarios.manual_exit": "launch_resume.resume_prompt",
    }
