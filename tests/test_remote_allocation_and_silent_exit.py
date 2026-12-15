"""Regression tests for remote allocation error reporting and silent remote launch failures."""

from __future__ import annotations

import asyncio
import itertools
import os
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import posix_shell
import pytest

from ai_cli import transport
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import remote as launch_remote

local_posix_shell = pytest.mark.skipif(
    sys.platform == "win32" or posix_shell.bash() is None,
    reason="runs the remote mosh wrapper under a local POSIX shell",
)

DIAGNOSTIC = ".local/state/ai-cli-utils/transport-errors/interrupted.stderr"


def _nats() -> MagicMock:
    nc = MagicMock()
    nc.nc = MagicMock()
    nc.nc.subscribe = AsyncMock()
    nc.connect = AsyncMock()
    nc.close = AsyncMock()
    return nc


def test_given_remote_allocation_with_progress_and_stderr_error_when_exiting_2_then_error_names_reason_not_progress():
    stderr = "\n".join(
        [
            "2026-12-08 04:00:00 EST [launch] session: reading the name registry",
            "2026-12-08 04:00:00 EST [launch] session: name registry read, 650 names",
            "2026-12-08 04:00:00 EST [launch] session: fetching the name registry",
            "2026-12-08 04:00:01 EST [launch] session: name registry fetched",
            "2026-12-08 04:00:01 EST [launch] session: Error: demo is not in the name database; launch with --allow-name to add it",
        ]
    )
    completed = subprocess.CompletedProcess(["ssh"], 2, stdout="", stderr=stderr)
    with patch("ai_cli.main.subprocess.run", return_value=completed):
        with pytest.raises(RuntimeError) as exc_info:
            launch_remote._request_remote_session_allocation(
                ["ssh", "-T", "user@host"], "cx", "myproject", "", "bash", ["--name", "demo", "--project", "myproject"]
            )
    message = str(exc_info.value)
    assert "exit 2" in message
    assert "demo is not in the name database" in message
    assert "reading the name registry" not in message
    assert "name registry fetched" not in message


def test_given_remote_allocation_with_stderr_progress_and_stdout_error_when_exiting_2_then_stdout_reason_is_surfaced():
    stderr = "\n".join(
        [
            "[launch] session: reading the name registry",
            "[launch] session: name registry read, 650 names",
            "[launch] session: fetching the name registry",
            "[launch] session: name registry fetched",
        ]
    )
    stdout = "Error: custom name 'alpha' is an English dictionary word\n"
    completed = subprocess.CompletedProcess(["ssh"], 2, stdout=stdout, stderr=stderr)
    with patch("ai_cli.main.subprocess.run", return_value=completed):
        with pytest.raises(RuntimeError) as exc_info:
            launch_remote._request_remote_session_allocation(
                ["ssh", "-T", "user@host"], "cx", "myproject", "", "bash", ["--name", "alpha", "--project", "myproject"]
            )
    message = str(exc_info.value)
    assert "exit 2" in message
    assert "English dictionary word" in message
    assert "reading the name registry" not in message


def test_given_non_tty_custom_word_when_choosing_by_hand_then_exits_2_with_reason_and_hint(tmp_path):
    from ai_cli import name_list, name_prompt, name_registry

    snapshot = name_registry.Snapshot(
        tip="abc123",
        rows={},
        names=["ada", "ben"],
        generation={"policy": name_list.DEFAULT_POLICY},
    )
    registry = MagicMock()
    registry.snapshot.return_value = snapshot
    slot = name_registry.Slot(
        repo="myproject",
        repo_alias="myp",
        host_alias="box",
        label=None,
        machine="host-a",
        client="codex",
        worktree=True,
    )
    io = name_prompt.PromptIO(terminal=False, ask=lambda _q: None, say=lambda _m: None)
    with pytest.raises(name_prompt.PromptExit) as exc_info:
        name_prompt.choose_by_hand(
            registry,
            slot,
            "tree",
            io=io,
            words=frozenset({"tree"}),
            added_by="cli@host-a",
            allow_name=False,
        )
    assert exc_info.value.code == 2
    assert "English dictionary word" in exc_info.value.message
    assert "--allow-name" in exc_info.value.message


def test_given_remote_update_timeout_when_proceeding_to_allocation_then_warns_about_stale_remote(capsys):
    cfg = {
        "machine": {"host_id": "host-a"},
        "remote": {"default": "server", "machines": {"server": {"host": "192.0.2.10", "user": "user"}}},
        "project_prefixes": {"myproject": "myp"},
    }
    with (
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config.resolve_project_alias", return_value="myproject"),
        patch("ai_cli.config.resolve_project_prefix_by_name", return_value="myp"),
        patch("ai_cli.session_launch.remote._resolve_remote_shell", return_value="bash"),
        patch("ai_cli.main.shutil.which", return_value="/usr/bin/codex"),
        patch("ai_cli.session_launch.remote._update_remote_ai_cli", return_value=(False, "timed out after 30s")),
        patch(
            "ai_cli.session_launch.remote._request_remote_session_allocation",
            side_effect=RuntimeError("allocation boom"),
        ),
    ):
        with pytest.raises(SystemExit) as exited:
            session_launch._do_session_launch(
                engine="cx",
                name="",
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
                dry_run=False,
            )
    assert exited.value.code == 1
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "timed out after 30s" in err
    assert "stale" in err.lower() or "older" in err.lower()


def _run_mosh_loop(tmp_path, remote_cmd: str, *, seconds: float, mosh_returncode: int | None = None) -> int:
    from ai_cli.session_launch.remote import _mosh_remote_command

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    bash = posix_shell.require_bash()
    wrapped = _mosh_remote_command(remote_cmd, DIAGNOSTIC)
    if mosh_returncode is not None:
        wrapped = f"({wrapped}); exit {mosh_returncode}"
    mosh_args = [bash, "-c", wrapped]
    clock = itertools.chain([0.0, seconds], itertools.repeat(seconds))

    async def run():
        with (
            patch.dict(os.environ, {"HOME": str(home)}),
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("ai_cli.transport._is_vpn_active", return_value=False),
            patch("ai_cli.messaging.NATSClient", return_value=_nats()),
            patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            return await transport._run_transport_loop(
                ["false"],
                mosh_args,
                ["true"],
                "cx-r-myproject-1",
                {"messaging": {"nats_servers": []}, "remote": {"reconnect_attempts": 1}},
                diagnostic_ssh_args=[bash, "-c"],
                remote_diagnostic_file=DIAGNOSTIC,
            )

    return asyncio.run(run())


@local_posix_shell
def test_given_remote_launch_killed_mid_line_over_mosh_when_transport_exits_0_then_reports_interrupted_step_and_exits_nonzero(
    tmp_path, capsys
):
    home = tmp_path / "home"
    diag = home / DIAGNOSTIC
    diag.parent.mkdir(parents=True, exist_ok=True)
    remote_cmd = 'printf "[launch] session: refreshing this host\'s id" >&2; sh -c "kill -9 \\$\\$"'

    code = _run_mosh_loop(tmp_path, remote_cmd, seconds=20.0, mosh_returncode=0)

    err = capsys.readouterr().err
    assert code != 0
    assert "refreshing this host's id" in err
    assert "interrupted" in err.lower() or "killed" in err.lower() or "exited" in err.lower()


@local_posix_shell
def test_given_mosh_dies_leaving_partial_diagnostic_without_status_file_when_loop_ends_then_reports_interrupted_and_exits_nonzero(
    tmp_path, capsys
):
    home = tmp_path / "home"
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    diag = home / DIAGNOSTIC
    diag.parent.mkdir(parents=True, exist_ok=True)
    diag.write_text("[launch] session: refreshing this host's id", encoding="utf-8")

    proc = MagicMock()
    proc.pid = 12345
    proc.returncode = 0
    proc.poll = MagicMock(side_effect=[None, 0])
    proc.wait = MagicMock(return_value=0)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()

    clock = itertools.chain([0.0, 20.0], itertools.repeat(20.0))
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd == ["true"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, *args, **kwargs)

    real_popen = subprocess.Popen

    def fake_popen(cmd, *args, **kwargs):
        if cmd == ["mosh", "user@host"]:
            return proc
        return real_popen(cmd, *args, **kwargs)

    async def run():
        with (
            patch.dict(os.environ, {"HOME": str(home)}),
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("ai_cli.transport._is_vpn_active", return_value=False),
            patch("ai_cli.messaging.NATSClient", return_value=_nats()),
            patch("subprocess.Popen", side_effect=fake_popen),
            patch("subprocess.run", side_effect=fake_run),
            patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            return await transport._run_transport_loop(
                ["false"],
                ["mosh", "user@host"],
                ["true"],
                "cx-r-myproject-1",
                {"messaging": {"nats_servers": []}, "remote": {"reconnect_attempts": 1}},
                diagnostic_ssh_args=[posix_shell.require_bash(), "-c"],
                remote_diagnostic_file=DIAGNOSTIC,
            )

    code = asyncio.run(run())
    err = capsys.readouterr().err
    assert code != 0
    assert "interrupted" in err.lower()
    assert "refreshing this host's id" in err


@pytest.mark.parametrize("vpn_active", [False, True], ids=["mosh", "ssh"])
def test_given_mosh_or_ssh_exiting_nonzero_after_15s_when_loop_ends_then_returns_nonzero_and_prints_error(
    tmp_path, capsys, vpn_active
):
    proc = MagicMock()
    proc.pid = 12345
    proc.returncode = 137
    proc.poll = MagicMock(side_effect=itertools.chain([None], itertools.repeat(137)))
    proc.wait = MagicMock(return_value=137)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    clock = itertools.chain([0.0, 65.0], itertools.repeat(65.0))

    async def run():
        with (
            patch("ai_cli.transport.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.transport._is_vpn_active", return_value=vpn_active),
            patch("ai_cli.messaging.NATSClient", return_value=_nats()),
            patch("subprocess.Popen", return_value=proc),
            patch("subprocess.run"),
            patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock)),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            return await transport._run_transport_loop(
                ["ssh", "user@host"],
                ["mosh", "user@host"],
                ["true"],
                "cx-r-myproject-1",
                {"messaging": {"nats_servers": []}, "remote": {"reconnect_attempts": 1}},
            )

    code = asyncio.run(run())
    err = capsys.readouterr().err
    assert code == 137
    assert "137" in err or "SIGKILL" in err
