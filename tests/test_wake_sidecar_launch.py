"""Launcher coverage for the optional machine wake sidecar, run through ``agent-wake service ensure``."""

import subprocess
import sys
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import fake_agent_wake
import pytest
from conftest import run_cli

from ai_cli import retry
from ai_cli.session_launch import terminal as launch_terminal

AGENT_WAKE = "/opt/tools/bin/agent-wake"


@pytest.fixture
def local_launch():
    with ExitStack() as stack:
        stack.enter_context(patch("ai_cli.session_cli.services._ensure_dolt_server"))
        stack.enter_context(patch("ai_cli.main._tunnel._ensure_nats_tunnel"))
        launch = stack.enter_context(patch("ai_cli.session_launch.launch._do_session_launch"))
        stack.enter_context(patch("ai_cli.process_manager._start_stale_session_reaper_for_launch"))
        yield launch


def _answer(name: str):
    return SimpleNamespace(
        returncode=fake_agent_wake.exit_code(name), stdout=fake_agent_wake.shape_text(name), stderr=""
    )


def test_given_stopped_sidecar_when_two_local_launches_then_starts_exactly_once(local_launch):
    actions = iter([_answer("ensure-unit-started"), _answer("ensure-already-active")])

    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
        patch("ai_cli.main.subprocess.run", side_effect=lambda *_args, **_kwargs: next(actions)) as run,
    ):
        first = run_cli(["ai", "c", "session-1"])
        second = run_cli(["ai", "c", "session-2"])

    assert first[0] == second[0] == 0
    assert run.call_count == 2
    assert run.call_args.args[0] == [AGENT_WAKE, "service", "ensure", "--json"]
    assert run.call_args.kwargs["timeout"] == retry.shipped_table()["wake_sidecar"]["timeout_seconds"]
    assert (first[2] + second[2]).count("wake sidecar started") == 1
    assert local_launch.call_count == 2


def _ensure_notice(shape: str) -> str | None:
    answer = fake_agent_wake.shape(shape)
    if answer["reason"] == "unit-not-installed":
        return "wake service mode unavailable; launch continues"
    if answer["action"] == "started":
        return "wake sidecar started"
    if answer["action"] == "failed":
        return f"wake sidecar failed: {answer['reason']}; launch continues"
    return None


_ENSURE_SHAPES = fake_agent_wake.case_ids("ensure")


def test_given_the_manifest_when_read_then_every_frozen_ensure_state_has_a_case():
    reasons = {fake_agent_wake.shape(case_id)["reason"].split(":")[0] for case_id in _ENSURE_SHAPES}
    assert {"wake-sidecar-disabled", "unknown-key", "unsupported-platform", "unit-not-installed"} <= reasons
    assert {"already-active", "unit-started", "unit-manager-refused"} <= reasons


@pytest.mark.parametrize("shape", _ENSURE_SHAPES)
def test_given_each_frozen_ensure_answer_when_local_launch_then_launch_continues(local_launch, shape):
    notice = _ensure_notice(shape)
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
        patch("ai_cli.main.subprocess.run", return_value=_answer(shape)),
    ):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0
    if notice is None:
        assert "wake sidecar" not in stderr
    else:
        assert notice in stderr
    local_launch.assert_called_once()


@pytest.mark.parametrize(("mode", "warns"), [("machine", True), ("both", True), ("session", False)])
def test_given_missing_machine_unit_when_launching_then_warns_only_if_mode_needs_it(local_launch, mode, warns):
    answers = [
        _answer("ensure-unit-not-installed"),
        SimpleNamespace(returncode=0, stdout=f'{{"enabled": true, "mode": "{mode}"}}', stderr=""),
    ]
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
        patch("ai_cli.main.subprocess.run", side_effect=answers),
    ):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0
    assert ("wake machine service is not installed" in stderr) is warns
    local_launch.assert_called_once()


@pytest.mark.parametrize(
    "show", [SimpleNamespace(returncode=1, stdout="{}"), SimpleNamespace(returncode=0, stdout="{}")]
)
def test_given_unreadable_wake_mode_when_unit_missing_then_warns_and_launches(local_launch, show):
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
        patch("ai_cli.main.subprocess.run", side_effect=[_answer("ensure-unit-not-installed"), show]),
    ):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0
    assert "wake service mode unavailable; launch continues" in stderr
    local_launch.assert_called_once()


@pytest.mark.parametrize("stdout", ["not json", '{"action": "started"}', "[]", ""])
def test_given_ensure_output_outside_the_frozen_shapes_when_local_launch_then_logs_invalid_and_continues(
    local_launch, stdout
):
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
        patch("ai_cli.main.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=stdout, stderr="")),
    ):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0
    assert "wake sidecar failed: invalid ensure response; launch continues" in stderr
    local_launch.assert_called_once()


@pytest.mark.parametrize(
    "stdout",
    [
        '{"action": "started", "reason": "unit-started"}',
        '{"action": "restarted", "reason": "unit-started", "unit": "agent-wake.service"}',
        '{"action": "started", "reason": 7, "unit": "agent-wake.service"}',
        '{"action": "started", "reason": "unit-started", "unit": null}',
        '{"action": "started", "extra": 1, "reason": "unit-started", "unit": "agent-wake.service"}',
    ],
)
def test_given_json_ensure_answer_with_a_wrong_key_or_value_when_local_launch_then_logs_invalid_and_continues(
    local_launch, stdout
):
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
        patch("ai_cli.main.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=stdout, stderr="")),
    ):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0
    assert "wake sidecar failed: invalid ensure response; launch continues" in stderr
    assert "wake sidecar started" not in stderr
    local_launch.assert_called_once()


def test_given_sidecar_timeout_when_local_launch_then_launch_succeeds(local_launch, tmp_path, monkeypatch):
    config = tmp_path / "user-config" / "ai-cli-utils" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[retry.wake_sidecar]\ndelay_seconds = 0\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "user-config"))
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
        patch(
            "ai_cli.main.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["agent-wake", "service", "ensure"], timeout=3),
        ),
    ):
        code, _stdout, stderr = run_cli(["ai", "p", "session-1"])

    assert code == 0
    assert "wake sidecar failed: ensure did not finish within" in stderr
    local_launch.assert_called_once()


def test_given_remote_launch_when_dispatched_then_does_not_call_sidecar(local_launch):
    with (
        patch("ai_cli.session_cli.install._sync_launch_client", return_value=None),
        patch("ai_cli.session_cli.services._ensure_wake_sidecar") as ensure,
    ):
        code, _stdout, _stderr = run_cli(["ai", "cx", "session-1", "-R"])

    assert code == 0
    ensure.assert_not_called()
    local_launch.assert_called_once()


def test_given_unsupported_platform_when_local_launch_then_does_not_call_sidecar(local_launch):
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=AGENT_WAKE),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=False),
        patch("ai_cli.main.subprocess.run") as run,
    ):
        code, _stdout, _stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0
    run.assert_not_called()


def test_given_enabled_local_sidecar_without_agent_wake_when_launching_then_names_the_install_once(local_launch):
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=None),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
    ):
        code, _stdout, stderr = run_cli(
            ["ai", "c", "session-1"],
            config={"sidecar": {"enabled": True, "mode": "machine", "boot": False}},
        )

    assert code == 0
    assert stderr.count("wake sidecar unavailable: agent-wake is not on PATH") == 1
    assert "uv tool install 'agent-wake @ git+https://github.com/" in stderr
    local_launch.assert_called_once()


def test_given_disabled_local_sidecar_without_agent_wake_when_launching_then_says_nothing(local_launch):
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=None),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
    ):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0
    assert "wake sidecar" not in stderr


@pytest.mark.skipif(sys.platform == "win32", reason="a local launch never runs agent-wake on Windows (no unit manager)")
def test_given_agent_wake_on_path_when_local_launch_then_runs_service_ensure_from_path(
    local_launch, tmp_path, monkeypatch
):
    tools = tmp_path / "tools"
    fake_agent_wake.install(tools, fake_agent_wake.answering("ensure-unit-started", record=tools / "argv"))
    fake_agent_wake.prepend_to_path(monkeypatch, tools)

    assert launch_terminal._agent_wake() == str(tools / "agent-wake")
    with patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"])

    assert code == 0, stderr
    assert (tools / "argv").read_text().splitlines() == ["service ensure --json"]
    assert "wake sidecar started" in stderr
    assert "not on PATH" not in stderr
    local_launch.assert_called_once()


def test_given_no_repository_url_in_the_metadata_when_agent_wake_is_missing_then_names_the_plain_install(local_launch):
    with (
        patch("ai_cli.session_launch.terminal._agent_wake", return_value=None),
        patch("ai_cli.session_launch.terminal._cli_help.repository_url", return_value=None),
        patch("ai_cli.session_cli.services._sidecar_unit_manager_available", return_value=True),
    ):
        code, _stdout, stderr = run_cli(["ai", "c", "session-1"], config={"sidecar": {"enabled": True}})

    assert code == 0
    assert "install it with uv tool install agent-wake; launch continues" in stderr
