"""A launch test leaves the worker's environment as it found it.

A launch rewrites its own process environment just before it hands off to the engine, which
inherits it: it drops the launching agent's session identity, consumes the diagnostic-file
address its caller passed, pins the session name, and (for Antigravity) exports the slot
record, the launch token and the runner. A test that patches the hand-off keeps every one of
those writes, so a later test in the same worker read a session identity that was gone or a
session name it never set, and passed or failed on test order.

**Why this drives a real inner pytest run.** The leak only shows across two tests in one
process, in a fixed order, which an ordinary test cannot arrange for itself: the outer test
runs each writer and then the reader in one serial inner session. It seeds the agent identity
the inner session would otherwise lack, leaving out the credential-shaped names the inner
session scrubs before any test runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from test_agy_session import _launch_fresh_interactive
from test_bare_worktree import _launch_kwargs

from ai_cli import agy_session
from ai_cli.background_attach import PARENT_AGENT_IDENTITY_ENV
from ai_cli.launch_logging import AGENT_DIAGNOSTIC_ENV
from ai_cli.session_launch.launch import _do_session_launch

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

_INNER = "AI_CLI_LAUNCH_ENV_ISOLATION_INNER"
_EXPECTED = "AI_CLI_LAUNCH_ENV_ISOLATION_EXPECTED"
_inner_only = pytest.mark.skipif(not os.environ.get(_INNER), reason="only runs inside the outer test's pytest")

_WRITTEN = (
    "AI_SESSION_NAME",
    "AI_CLI_SESSION_NAME",
    "CLAUDE_CODE_TASK_LIST_ID",
    "AI_TMUX_SESSION",
    "AGY_RUN_AGY_BIN",
    agy_session.SLOT_RECORD_ENV,
    agy_session.LAUNCH_TOKEN_ENV,
    agy_session.SIGN_IN_VERIFIED_ENV,
)


@_inner_only
def test_inner_1_given_an_agent_parent_when_a_session_command_dispatches_then_it_drops_that_identity():
    from conftest import _run_cli_with_args

    _run_cli_with_args(["ai", "c", "-p", "-myproject"])
    assert not any(name in os.environ for name in PARENT_AGENT_IDENTITY_ENV)


@_inner_only
def test_inner_2_given_a_diagnostic_address_when_a_bare_launch_hands_off_then_it_consumes_it_and_pins_the_name(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    handoff = MagicMock(side_effect=SystemExit(0))
    with (
        patch("ai_cli.main.os.execvp", handoff),
        patch("ai_cli.session_launch.terminal._pty_handoff", return_value=handoff),
        patch("ai_cli.session_launch.terminal._refresh_claude_plugins"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.session_launch.terminal._prepare_project_environment"),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        pytest.raises(SystemExit),
    ):
        _do_session_launch(**_launch_kwargs(no_worktree=True, project_prefix_override="myproject"))
    assert AGENT_DIAGNOSTIC_ENV not in os.environ
    assert os.environ["CLAUDE_CODE_TASK_LIST_ID"] == os.environ["AI_SESSION_NAME"]


@_inner_only
@pytest.mark.skipif(sys.platform == "win32", reason="Antigravity's interactive launch is confined, Linux and macOS")
def test_inner_3_given_a_confined_antigravity_slot_when_it_launches_then_it_exports_the_slot_for_the_runner(
    tmp_path, monkeypatch
):
    _launch_fresh_interactive(tmp_path, monkeypatch, {}, confined=True)
    assert all(name in os.environ for name in (agy_session.LAUNCH_TOKEN_ENV, "AGY_RUN_AGY_BIN"))


@_inner_only
def test_inner_4_given_earlier_launch_tests_when_the_next_test_starts_then_the_environment_is_unchanged():
    expected = json.loads(os.environ[_EXPECTED])
    seen = {name: os.environ.get(name) for name in expected}
    assert seen == expected


_READER = "test_inner_4_given_earlier_launch_tests_when_the_next_test_starts_then_the_environment_is_unchanged"


@pytest.mark.parametrize(
    "writer",
    [
        "test_inner_1_given_an_agent_parent_when_a_session_command_dispatches_then_it_drops_that_identity",
        "test_inner_2_given_a_diagnostic_address_when_a_bare_launch_hands_off_then_it_consumes_it_and_pins_the_name",
        pytest.param(
            "test_inner_3_given_a_confined_antigravity_slot_when_it_launches_then_it_exports_the_slot_for_the_runner",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="the writer runs on Linux and macOS only"),
        ),
    ],
)
def test_given_a_launch_test_rewrote_the_environment_when_the_next_test_runs_then_it_sees_none_of_it(writer, tmp_path):
    from conftest import _credential_environment_names

    scrubbed = set(_credential_environment_names(PARENT_AGENT_IDENTITY_ENV))
    seeded = {name: "placeholder" for name in PARENT_AGENT_IDENTITY_ENV if name not in scrubbed}
    seeded[AGENT_DIAGNOSTIC_ENV] = str(tmp_path / "diagnostic.log")
    env = {name: value for name, value in os.environ.items() if name not in _WRITTEN}
    env.update(seeded)
    env[_INNER] = "1"
    env[_EXPECTED] = json.dumps({**seeded, **dict.fromkeys(_WRITTEN)})
    this_file = Path(__file__).resolve()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"{this_file}::{writer}",
            f"{this_file}::{_READER}",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            "-n",
            "0",
        ],
        cwd=this_file.parent.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-2000:]
    assert "2 passed" in result.stdout
