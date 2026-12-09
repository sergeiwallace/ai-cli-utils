import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import types
import warnings
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from process_ownership import owned_sleeper

from ai_cli import direnv_exec, direnv_setup
from ai_cli import session_script as _session_script
from ai_cli.main import (
    _auto_update_if_stale,
    _cmd_tunnel_start,
    _cmd_tunnel_status,
    _cmd_tunnel_stop,
    _configure_tmux_for_iterm2,
    _decode_tmux_stderr,
    _ensure_nats_tunnel,
    _install_is_editable,
    _installed_source_fingerprint,
    build_tmux_env_flags,
    cli,
    get_engine_script,
    trigger_background_update,
)
from ai_cli.session_script import resolve_session_shell
from ai_cli.tmux_ownership import TmuxSessionIdentity

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


def _venv_python(venv: Path) -> Path:
    """A venv's interpreter, matching whichever layout this platform uses."""
    win = venv / "Scripts" / "python.exe"
    return win if win.exists() else venv / "bin" / "python"


def _uv_test_environment(tmp_path: Path) -> dict[str, str]:
    """Return the minimal environment needed by real-uv integration tests."""
    environment = {"UV_CACHE_DIR": str(tmp_path / "uv-cache")}
    if sys.platform == "win32":
        for name in ("SYSTEMROOT", "TEMP", "TMP", "WINDIR"):
            if value := os.environ.get(name):
                environment[name] = value
    return environment


def test_given_ambient_sensitive_value_when_uv_test_environment_is_built_then_it_is_not_inherited(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TEST_SENSITIVE_VALUE", "must-not-be-inherited")

    environment = _uv_test_environment(tmp_path)

    assert "TEST_SENSITIVE_VALUE" not in environment


def _successful_worktree(tmp_path, ai_name):
    alias = ai_name.split("-tst-", 1)[0] if "-tst-" in ai_name else ai_name.rsplit("-", 1)[0]
    (tmp_path / "pyproject.toml").write_text(f'[tool.ai-cli]\ntask_prefix = "{alias}"\n')
    path = tmp_path / ".worktrees" / ai_name
    path.mkdir(parents=True)
    return path, False


def _worktree_with_envrc(tmp_path, ai_name):
    """A worktree that direnv has something to load, so the launch path uses it.

    ``direnv exec`` is only prefixed onto a launch when there is an ``.envrc``
    above the target *and* direnv can evaluate it — direnv is an enhancement,
    never a precondition. Tests that assert the direnv-wrapped argv therefore
    have to create that precondition rather than assume it; the ``.envrc`` here
    is a real file read by the real ``_find_envrc`` walk.
    """
    path, created = _successful_worktree(tmp_path, ai_name)
    (path / ".envrc").write_text("export AI_CLI_TEST=1\n")
    return path, created


@pytest.fixture
def tmux_available(monkeypatch):
    """Declare tmux availability for unit tests that exercise its command path.

    Availability means **runnable**, not merely on PATH: the launcher decides
    tmux-vs-bare by executing tmux, so a fixture that only faked ``which`` left
    these tests reading the host's real tmux for the version answer. On a machine
    whose tmux cannot load a shared library that made the launch degrade to bare
    and every tmux assertion below fail — a property of the machine, not of the
    code under test.

    The version answer goes through ``tmux_setup._probe_output``, the module's own
    one-command seam, rather than the global ``subprocess.run``: patching that
    global here would collide with the per-test mocks these same tests install.
    No server version is reported, which is the normal state of a host with no
    session running and is not a client/server disagreement.

    ``ai_cli.main.shutil`` is the global ``shutil`` module, so ``which`` is replaced
    through ``monkeypatch``: a test that also monkeypatches ``shutil.which`` then
    unwinds in the same LIFO stack. Under ``patch`` this fixture restored the real
    ``which`` first and the test's monkeypatch teardown then reinstated this fake,
    leaking ``/usr/bin/tmux`` into every later test on the worker.
    """
    original_which = shutil.which

    def fake_which(command, *args, **kwargs):
        if command == "tmux":
            return "/usr/bin/tmux"
        return original_which(command, *args, **kwargs)

    def fake_probe(argv, timeout):
        return "tmux 3.7c" if argv[:2] == ["tmux", "-V"] else None

    monkeypatch.setattr(shutil, "which", fake_which)
    with patch("ai_cli.tmux_setup._probe_output", side_effect=fake_probe):
        yield


def test_given_invalid_utf8_tmux_stderr_when_decoded_then_diagnostic_is_preserved_without_error():
    decoded = _decode_tmux_stderr(b"tmux failed: \x97")

    assert decoded.startswith("tmux failed:")
    assert "\ufffd" in decoded


# --- CLI dispatch tests ---


class TestCliDispatch:
    def test_cli_when_internal_notify_then_calls_notification_manager(self):
        with patch("sys.argv", ["ai", "internal", "notify", "session1", "hello"]):
            with patch("ai_cli.config.load_config", return_value={}):
                mock_mgr = MagicMock()
                with patch("ai_cli.notifications.NotificationManager", return_value=mock_mgr):
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0

    def test_cli_when_handoff_is_invoked_then_no_such_command(self, capsys):
        """The handoff command was fully removed, not just stubbed -- confirm it's gone."""
        with patch("sys.argv", ["ai", "handoff", "post", "example"]):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 1
        assert "No such command" in capsys.readouterr().err

    def test_cli_when_memory_bad_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "memory"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_quota_bad_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "quota"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_sync_push_then_calls_sync_push(self):
        with patch("sys.argv", ["ai", "sync", "push"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.sync.sync_push", return_value=0) as mock_push:
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_push.assert_called_once()

    def test_cli_when_sync_no_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "sync"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_upgrade_then_calls_execvp(self):
        # uv is resolved absolutely (shutil.which) rather than relying on PATH
        # resolution inside execvp, so pin the lookup and assert on the resolved
        # binary — pinning the bare name "uv" would only pass on a host where uv
        # happens to resolve to it.
        uv_path = "/usr/local/bin/uv"
        with patch("sys.argv", ["ai", "upgrade"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with (
                    patch("shutil.which", return_value=uv_path),
                    patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
                    patch(
                        "subprocess.run", return_value=MagicMock(returncode=1)
                    ),  # Make _should_use_uv_link_mode_copy return False
                ):
                    with pytest.raises(SystemExit):
                        cli()
                    mock_exec.assert_called_once_with(uv_path, [uv_path, "tool", "upgrade", "ai-cli-utils"])

    def test_cli_when_internal_no_action_then_exits_1(self):
        with patch("sys.argv", ["ai", "internal"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_telemetry_bad_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "telemetry"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_internal_notify_missing_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "internal", "notify"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_internal_publish_event_then_publishes_event(self):
        with patch("sys.argv", ["ai", "internal", "publish-event", "sess1", "START"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.messaging.NATSClient") as mock_nats:
                    mock_client = MagicMock()
                    mock_nats.return_value = mock_client
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_nats.assert_called_once()
                    mock_client.publish_event.assert_called_once()
                    call_args = mock_client.publish_event.call_args[0]
                    assert call_args[0] == "sess1"
                    assert call_args[1] == "START"

    def test_cli_when_internal_publish_heartbeat_then_publishes_heartbeat(self):
        with patch("sys.argv", ["ai", "internal", "publish-heartbeat", "sess1", '{"cpu": 50}']):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.messaging.NATSClient") as mock_nats:
                    mock_client = MagicMock()
                    mock_nats.return_value = mock_client
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_nats.assert_called_once()
                    mock_client.publish_heartbeat.assert_called_once()
                    call_args = mock_client.publish_heartbeat.call_args[0]
                    assert call_args[0] == "sess1"
                    assert call_args[1] == {"cpu": 50}

    def test_given_generation_marked_session_when_heartbeat_is_published_then_ledger_is_written_first(self, tmp_path):
        with patch(
            "sys.argv",
            ["ai", "internal", "publish-heartbeat", "session-1", '{"status": "WORKING"}', "token-1", "123"],
        ):
            with (
                patch("ai_cli.config.load_config", return_value={}),
                patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
                patch(
                    "ai_cli.main.subprocess.run",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, stdout="token-1\n", stderr=""),
                        subprocess.CompletedProcess([], 0, stdout="123\t0\n", stderr=""),
                    ],
                ),
                patch("ai_cli.stale_session_reaper.write_heartbeat", return_value=True) as write_heartbeat,
                patch("ai_cli.messaging.NATSClient") as mock_nats,
            ):
                mock_nats.return_value = MagicMock()
                with pytest.raises(SystemExit) as exc:
                    cli()

        assert exc.value.code == 0
        write_heartbeat.assert_called_once_with(tmp_path, "session-1", "token-1")

    def test_given_dead_or_replaced_supervisor_when_heartbeat_is_published_then_ledger_is_not_written(self, tmp_path):
        with patch(
            "sys.argv",
            ["ai", "internal", "publish-heartbeat", "session-1", '{"status": "WORKING"}', "token-1", "123"],
        ):
            with (
                patch("ai_cli.config.load_config", return_value={}),
                patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
                patch(
                    "ai_cli.main.subprocess.run",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, stdout="token-1\n", stderr=""),
                        subprocess.CompletedProcess([], 0, stdout="123\t1\n", stderr=""),
                    ],
                ),
                patch("ai_cli.stale_session_reaper.write_heartbeat", return_value=True) as write_heartbeat,
                patch("ai_cli.messaging.NATSClient", return_value=MagicMock()),
            ):
                with pytest.raises(SystemExit) as exc:
                    cli()

        assert exc.value.code == 0
        write_heartbeat.assert_not_called()

    def test_cli_when_internal_publish_heartbeat_bad_json_then_exits_1(self):
        with patch("sys.argv", ["ai", "internal", "publish-heartbeat", "sess1", "not-json"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_internal_publish_session_event_then_publishes_with_subject(self):
        with patch("sys.argv", ["ai", "internal", "publish-session-event", "sess1", "started"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.messaging.NATSClient") as mock_nats:
                    mock_client = MagicMock()
                    mock_nats.return_value = mock_client
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_nats.assert_called_once()
                    mock_client.publish.assert_called_once()
                    subject, payload = mock_client.publish.call_args[0]
                    assert subject == "session.sess1.started"
                    assert payload["session_id"] == "sess1"
                    assert payload["event"] == "started"

    def test_cli_when_internal_publish_then_publishes_to_given_subject(self):
        with patch("sys.argv", ["ai", "internal", "publish", "test.topic", '{"key": "val"}']):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.messaging.NATSClient") as mock_nats:
                    mock_client = MagicMock()
                    mock_nats.return_value = mock_client
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_nats.assert_called_once()
                    mock_client.publish.assert_called_once()
                    subject, payload = mock_client.publish.call_args[0]
                    assert subject == "test.topic"
                    assert payload == {"key": "val"}

    def test_cli_when_sync_pull_then_calls_sync_pull(self):
        with patch("sys.argv", ["ai", "sync", "pull"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.sync.sync_pull", return_value=0) as mock_pull:
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_pull.assert_called_once()

    def test_cli_when_sync_conflicts_then_calls_sync_conflicts(self):
        with patch("sys.argv", ["ai", "sync", "conflicts"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.sync.sync_conflicts", return_value=0) as mock_conflicts:
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_conflicts.assert_called_once()

    def test_cli_when_sync_watch_then_calls_sync_watch(self):
        with patch("sys.argv", ["ai", "sync", "watch"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.sync.sync_watch", return_value=0) as mock_watch:
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
                    mock_watch.assert_called_once()

    def test_cli_when_sync_unknown_action_then_exits_1(self):
        with patch("sys.argv", ["ai", "sync", "badaction"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_reconnect_with_host_then_lists_sessions(self, capsys):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu"}}
        probe_result = MagicMock()
        probe_result.returncode = 0
        probe_result.stdout = "c-r-session-1\nc-r-session-2\nother-session\n"

        with patch("sys.argv", ["ai", "reconnect"]):
            with patch("ai_cli.config.load_config", return_value=config):
                with patch("subprocess.run", return_value=probe_result):
                    with patch("ai_cli.config.get_project_aliases", return_value={}):
                        with pytest.raises(SystemExit) as exc:
                            cli()
                        assert exc.value.code == 0
        output = capsys.readouterr().out
        assert "2 remote session" in output
        assert "ai c" in output

    def test_cli_when_reconnect_no_host_then_exits_1(self):
        config = {"remote": {"host": ""}}
        with patch("sys.argv", ["ai", "reconnect"]):
            with patch("ai_cli.config.load_config", return_value=config):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_reconnect_no_sessions_then_exits_0(self, capsys):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu"}}
        probe_result = MagicMock()
        probe_result.returncode = 0
        probe_result.stdout = "other-session\n"

        with patch("sys.argv", ["ai", "reconnect"]):
            with patch("ai_cli.config.load_config", return_value=config):
                with patch("subprocess.run", return_value=probe_result):
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
        assert "No remote CC sessions" in capsys.readouterr().out

    def test_cli_when_reconnect_ssh_fails_then_exits_1(self):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu"}}
        probe_result = MagicMock()
        probe_result.returncode = 1

        with patch("sys.argv", ["ai", "reconnect"]):
            with patch("ai_cli.config.load_config", return_value=config):
                with patch("subprocess.run", return_value=probe_result):
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 1

    def test_cli_when_reconnect_filtered_no_match_then_exits_0(self, capsys):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu"}}
        probe_result = MagicMock()
        probe_result.returncode = 0
        probe_result.stdout = "c-r-session-1\n"

        with patch("sys.argv", ["ai", "reconnect", "99"]):
            with patch("ai_cli.config.load_config", return_value=config):
                with patch("subprocess.run", return_value=probe_result):
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0
        assert "No matching" in capsys.readouterr().out

    def test_cli_when_reconnect_with_alias_then_shows_project_flag(self, capsys):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu"}}
        probe_result = MagicMock()
        probe_result.returncode = 0
        probe_result.stdout = "c-r-session-1\n"

        with patch("sys.argv", ["ai", "reconnect"]):
            with patch("ai_cli.config.load_config", return_value=config):
                with patch("subprocess.run", return_value=probe_result):
                    with patch("ai_cli.config.get_project_aliases", return_value={"mp": "myproject"}):
                        probe_result.stdout = "c-r-mp-1\n"  # prefix mp matches alias key mp
                        with pytest.raises(SystemExit) as exc:
                            cli()
                        assert exc.value.code == 0
        output = capsys.readouterr().out
        assert "-p mp" in output


class TestCliDispatchBranches:
    def test_cli_when_memory_no_watch_then_exits_1(self):
        with patch("sys.argv", ["ai", "memory", "bad"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_quota_unknown_subcommand_then_exits_1(self):
        with patch("sys.argv", ["ai", "quota", "bad"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_telemetry_no_writer_then_exits_1(self):
        with patch("sys.argv", ["ai", "telemetry", "bad"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1


@pytest.mark.usefixtures("tmux_available")
class TestCliSessionSetupBranches:
    @pytest.fixture(autouse=True)
    def _agy_ready(self, monkeypatch):
        real_which = shutil.which
        monkeypatch.setattr("ai_cli.agy_session.subscription_refusal", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            "shutil.which", lambda name, *a, **kw: "/usr/bin/agy" if name == "agy" else real_which(name, *a, **kw)
        )

    def test_given_missing_engine_when_bare_agent_executes_then_exits_with_actionable_error(self, tmp_path, capsys):
        """A missing *engine* is fatal; a missing direnv is not.

        direnv only supplies the project environment, so it must never be a
        precondition for starting a session — see
        tests/test_session_launch_locality.py for that fallback behaviour.
        """
        from ai_cli.main import _exec_with_direnv

        with patch("os.execvp", side_effect=FileNotFoundError):
            with pytest.raises(SystemExit) as exc_info:
                _exec_with_direnv(tmp_path, ["claude"])

        assert exc_info.value.code == 1
        assert "claude not found" in capsys.readouterr().err

    def test_given_stale_launch_environment_when_bare_claude_starts_then_execs_under_direnv(
        self, tmp_path, monkeypatch
    ):
        """A direct Claude launch must delegate environment resolution to direnv.

        Runs in a tmp cwd with its own ``.envrc``, and stubs the direnv probe:
        against the real checkout this both created a worktree in the developer's
        own repo and *executed* that repo's ``.envrc``, which can load
        credentials — so the result depended on whether the developer had
        approved it.
        """
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".envrc").write_text("export PROJECT_ENV=1\n")

        with (
            patch("sys.argv", ["ai", "c", "--bare"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main._resolve_session_identity", return_value=("c-session-tst-1", "session-tst-1")),
            patch("ai_cli.session.is_current_project_resolved", return_value=True),
            patch("ai_cli.session.create_worktree", return_value=(tmp_path, False)),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.main._direnv_env_usable", return_value=True),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
            patch.dict(os.environ, {"STALE_PROJECT_OVERRIDE": "present"}),
            patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
            patch("ai_cli.main._pty_handoff", return_value=mock_exec),
        ):
            with pytest.raises(SystemExit):
                cli()

        executable, command = mock_exec.call_args[0]
        prefix = direnv_exec.prefix(tmp_path)
        assert executable == prefix[0]
        assert command[: len(prefix)] == prefix
        assert command[len(prefix)] == "claude"

    def test_given_project_without_envrc_when_bare_agy_starts_then_execs_engine_directly(self, tmp_path, monkeypatch):
        """With no .envrc there is nothing to load, so don't route through direnv.

        Requiring direnv here made the launch depend on a tool that has no work to
        do, and broke sessions on hosts where direnv is not installed.
        """
        monkeypatch.chdir(tmp_path)
        assert not (tmp_path / ".envrc").exists()
        # tmp_path is under /tmp, which has no .envrc above it either.
        assert not any((p / ".envrc").is_file() for p in tmp_path.parents)

        with (
            patch("sys.argv", ["ai", "g", "--bare"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main._resolve_session_identity", return_value=("g-session-tst-1", "session-tst-1")),
            patch("ai_cli.session.is_current_project_resolved", return_value=True),
            patch("ai_cli.session.create_worktree", return_value=(tmp_path, False)),
            patch("ai_cli.main.trigger_background_update"),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
            patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
            patch("ai_cli.main._pty_handoff", return_value=mock_exec),
        ):
            with pytest.raises(SystemExit):
                cli()

        executable, command = mock_exec.call_args[0]
        assert executable == sys.executable
        assert command[1:4] == ["-m", "ai_cli.agy_session", "launch"]

    def test_cli_when_no_explicit_flag_then_sandbox_false_by_default(self, tmp_path, monkeypatch):
        """Antigravity must be launched without --sandbox unless -s is passed.

        ``create_worktree`` is stubbed out: without it this test created a real
        ``.worktrees/session-tst-1`` worktree (and branch) inside the developer's own
        checkout, and it asserted nothing at all.
        """
        monkeypatch.chdir(tmp_path)
        with (
            patch("sys.argv", ["ai", "g", "--bare"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main._resolve_session_identity", return_value=("g-session-tst-1", "session-tst-1")),
            patch("ai_cli.session.is_current_project_resolved", return_value=True),
            patch("ai_cli.session.create_worktree", return_value=_successful_worktree(tmp_path, "session-tst-1")),
            patch("ai_cli.main.trigger_background_update"),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
            patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
            patch("ai_cli.main._pty_handoff", return_value=mock_exec),
        ):
            with pytest.raises(SystemExit):
                cli()

        _, command = mock_exec.call_args[0]
        assert command[1:4] == ["-m", "ai_cli.agy_session", "launch"]
        assert "--sandbox" not in command

    def test_cli_when_sandbox_flag_then_sandbox_true(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with (
            patch("sys.argv", ["ai", "g", "--sandbox", "--bare"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main._resolve_session_identity", return_value=("g-session-tst-1", "session-tst-1")),
            patch("ai_cli.session.is_current_project_resolved", return_value=True),
            patch("ai_cli.session.create_worktree", return_value=_successful_worktree(tmp_path, "session-tst-1")),
            patch("ai_cli.main.trigger_background_update"),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
            patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
            patch("ai_cli.main._pty_handoff", return_value=mock_exec),
        ):
            with pytest.raises(SystemExit):
                cli()

        _, command = mock_exec.call_args[0]
        assert command[1:4] == ["-m", "ai_cli.agy_session", "launch"]
        assert "--sandbox" in command

    def test_given_owned_session_when_sandbox_launch_runs_then_kills_and_recreates(self, tmp_path):
        killed = []

        def _run(cmd, **kwargs):
            if cmd[0] == "tmux" and cmd[1] == "has-session":
                return MagicMock(returncode=1 if killed else 0)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sys.argv", ["ai", "g", "1", "--sandbox"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with (
                    patch("ai_cli.session.get_project_prefix", return_value="session"),
                    patch("ai_cli.main._resolve_session_identity", return_value=("g-session-tst-1", "session-tst-1")),
                ):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.iterm2._emit_iterm2_profile_setup"):
                            with patch(
                                "ai_cli.session.create_worktree",
                                return_value=_successful_worktree(tmp_path, "session-tst-1"),
                            ):
                                # See _run_c_with_fake_subprocess's comment: the blanket
                                # subprocess.run mock's generic success default incidentally
                                # answers the unrelated detect_repo_root() repair-backstop
                                # call, tripping its worktree-nesting guard when run from a worktree.
                                with patch("ai_cli.session.detect_repo_root", return_value=None):
                                    with patch("subprocess.run", side_effect=_run):
                                        with patch(
                                            "ai_cli.main._tmux_ownership.capture_tmux_session_identity",
                                            return_value=TmuxSessionIdentity(
                                                "$42", "g-session-tst-1", "generation-token"
                                            ),
                                        ):
                                            with patch(
                                                "ai_cli.main._tmux_ownership.kill_owned_tmux_session",
                                                side_effect=lambda _identity: killed.append(True) or True,
                                            ):
                                                with patch("os.execvp", side_effect=SystemExit(0)):
                                                    with pytest.raises(SystemExit):
                                                        cli()
        assert len(killed) == 1

    def test_given_foreign_session_when_sandbox_launch_runs_then_refuses_without_kill(self, tmp_path, capsys):
        commands = []

        def _run(cmd, **kwargs):
            commands.append(cmd)
            if cmd[0] == "tmux" and cmd[1] == "has-session":
                return MagicMock(returncode=0)
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("sys.argv", ["ai", "g", "1", "--sandbox"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main._resolve_session_identity", return_value=("g-session-tst-1", "session-tst-1")),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
            patch("ai_cli.session.create_worktree", return_value=_successful_worktree(tmp_path, "session-tst-1")),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            patch("subprocess.run", side_effect=_run),
            patch("ai_cli.main._tmux_ownership.capture_tmux_session_identity", return_value=None),
            patch("ai_cli.main._tmux_ownership.kill_owned_tmux_session") as kill_owned,
            pytest.raises(SystemExit) as exc,
        ):
            cli()

        assert exc.value.code == 1
        kill_owned.assert_not_called()
        assert not any(cmd[0] == "tmux" and cmd[1] == "kill-session" for cmd in commands)
        assert "not owned" in capsys.readouterr().err

    def test_cli_when_no_explicit_sandbox_and_session_exists_then_attaches_without_kill(self):
        killed = []

        def _run(cmd, **kwargs):
            if cmd[0] == "tmux" and cmd[1] == "has-session":
                return MagicMock(returncode=0)
            if cmd[0] == "tmux" and cmd[1] == "show-options":
                return MagicMock(returncode=0, stdout="agy\n", stderr="")
            if cmd[0] == "tmux" and cmd[1] == "kill-session":
                killed.append(True)
                return MagicMock(returncode=0)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sys.argv", ["ai", "g", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.iterm2._emit_iterm2_profile_setup"):
                            # See _run_c_with_fake_subprocess's comment: the blanket
                            # subprocess.run mock's generic success default incidentally
                            # answers the unrelated detect_repo_root() repair-backstop
                            # call, tripping its worktree-nesting guard when run from a worktree.
                            with patch("ai_cli.session.detect_repo_root", return_value=None):
                                with patch("subprocess.run", side_effect=_run):
                                    with patch("os.execvp", side_effect=SystemExit(0)):
                                        with pytest.raises(SystemExit):
                                            cli()
        assert len(killed) == 0

    def test_cli_when_iterm2_env_set_then_passes_terminal_flags_to_tmux_new_session(self, tmp_path):
        # Env vars are passed to `new-session` (subprocess.run), not `attach-session` (execvp).
        # The generated supervisor must receive its current state directory and
        # executable path even when the tmux server predates this launch.
        # ITERM_SESSION_ID is NOT propagated because the pane is renamed by the
        # live client tty.
        run_calls = []
        state_home = tmp_path / "state"
        path = os.environ["PATH"]

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            if cmd[0] == "git":
                return MagicMock(returncode=0, stdout="", stderr="")
            if "has-session" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="")
            if "new-session" in cmd:
                return MagicMock(returncode=0, stdout="$42\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sys.argv", ["ai", "g", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with (
                    patch("ai_cli.session.get_project_prefix", return_value="session"),
                    patch("ai_cli.main._resolve_session_identity", return_value=("g-session-tst-1", "session-tst-1")),
                ):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.iterm2._emit_iterm2_profile_setup"):
                            with patch(
                                "ai_cli.session.create_worktree",
                                return_value=_successful_worktree(tmp_path, "session-tst-1"),
                            ):
                                with patch("ai_cli.session.detect_repo_root", return_value=None):
                                    with patch("subprocess.run", side_effect=fake_run):
                                        with patch.dict(
                                            os.environ,
                                            {
                                                "ITERM_SESSION_ID": "w0t1p0:abc",
                                                "LC_TERMINAL": "iTerm2",
                                                "TERM_PROGRAM": "iTerm.app",
                                                "WT_SESSION": "",
                                                "PATH": path,
                                                "XDG_STATE_HOME": str(state_home),
                                            },
                                            clear=False,
                                        ):
                                            with patch("os.execvp", side_effect=SystemExit(0)):
                                                with pytest.raises(SystemExit):
                                                    cli()

        new_session_cmd = next((c for c in run_calls if "new-session" in c), None)
        assert new_session_cmd is not None, "tmux new-session was not called"
        assert "-e" in new_session_cmd
        assert any("LC_TERMINAL=iTerm2" in a for a in new_session_cmd)
        assert any("TERM_PROGRAM=iTerm.app" in a for a in new_session_cmd)
        assert f"PATH={path}" in new_session_cmd
        assert f"XDG_STATE_HOME={state_home}" in new_session_cmd
        # ITERM_SESSION_ID must NOT be propagated (tty-based rename, no stored GUID).
        assert not any("ITERM_SESSION_ID" in a for a in new_session_cmd)

    def test_cli_when_direnv_preflight_refreshes_path_then_the_refreshed_path_reaches_the_pane(self, tmp_path):
        """The PATH collision on Windows, pinned as the behaviour it actually is.

        The launch reads PATH for ``tmux new-session`` *after* its direnv preflight,
        and on Windows that preflight may legitimately append the machine's persisted
        ``Path`` to this process -- the entire point of ``refresh_windows_path``, since
        an installer writes the registry and not the already-running process. So the
        pane must get the refreshed value: forwarding a snapshot taken earlier would
        hand it a PATH on which the just-installed direnv is still not findable.

        Its sibling above asserts exact equality against the PATH it set, and that
        held on POSIX only because the refresh is a no-op there. This test is the
        POSIX-runnable half of that Windows branch, so the next change to either side
        of the ordering fails here rather than in a randomised Windows shard.
        """
        run_calls = []
        state_home = tmp_path / "state"
        # No ``:`` in the sentinel: the code under test splits on ``os.pathsep``, so a
        # Windows-shaped value would come apart on a POSIX host running this test.
        registry_only = "/registry-only-entry"
        # The real PATH, because the launch resolves the pane's shell off it and aborts
        # before ``new-session`` if it cannot find one.
        path = os.environ["PATH"]

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            if cmd[0] == "git":
                return MagicMock(returncode=0, stdout="", stderr="")
            if "has-session" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="")
            if "new-session" in cmd:
                return MagicMock(returncode=0, stdout="$42\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        real_refresh = direnv_setup.refresh_windows_path
        # Distinct values per root, as a real machine has: only the user root holds the
        # entry this process is missing.
        fake_winreg = types.SimpleNamespace(
            HKEY_LOCAL_MACHINE=1,
            HKEY_CURRENT_USER=2,
            OpenKey=lambda root, _subkey: contextlib.nullcontext(root),
            QueryValueEx=lambda key, _name: ((registry_only if key == 2 else path), 1),
        )

        def windows_refresh():
            # The real body, with only the platform gate and the registry supplied --
            # which is all a Windows host contributes. Forcing the gate for the length
            # of one call keeps the rest of the launch on this host's own platform.
            with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {"winreg": fake_winreg}):
                return real_refresh()

        real_which = shutil.which

        def resolving_which(name, *args, **kwargs):
            return "/probe/pkgmgr" if name == "pkgmgr" else real_which(name, *args, **kwargs)

        with (
            patch("sys.argv", ["ai", "g", "1"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main._resolve_session_identity", return_value=("g-session-tst-1", "session-tst-1")),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
            patch("ai_cli.session.create_worktree", return_value=_successful_worktree(tmp_path, "session-tst-1")),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            # No direnv on the host is what sends the preflight into an install attempt,
            # which the blanket subprocess.run mock then reports as succeeding.
            patch("ai_cli.direnv_setup.direnv_available", return_value=False),
            # One rootless candidate that resolves everywhere, rather than whichever
            # manager the host happens to have: the real lists differ per platform and
            # Linux's are all root managers, which attempt_installs skips before any exit
            # status exists -- so the hook under test would never fire there.
            patch.dict(direnv_setup._INSTALLERS, {sys.platform: [("pkgmgr", ["pkgmgr", "install", "direnv"])]}),
            patch("ai_cli.native_deps.shutil.which", side_effect=resolving_which),
            patch("ai_cli.direnv_setup.refresh_windows_path", side_effect=windows_refresh),
            patch("subprocess.run", side_effect=fake_run),
            patch.dict(os.environ, {"PATH": path, "XDG_STATE_HOME": str(state_home)}, clear=False),
            patch("os.execvp", side_effect=SystemExit(0)),
            pytest.raises(SystemExit),
        ):
            cli()

        new_session_cmd = next((c for c in run_calls if "new-session" in c), None)
        assert new_session_cmd is not None, "tmux new-session was not called"
        assert f"PATH={os.pathsep.join([path, registry_only])}" in new_session_cmd

    def test_cli_when_remote_with_project_flag_then_uses_project_prefix(self):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu", "transport": "mosh"}}

        async def fake_transport_loop(*args, **kwargs):
            pass

        with (
            patch("sys.argv", ["ai", "c", "-R", "-p", "myproj"]),
            patch("ai_cli.config.load_config", return_value=config),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.config.resolve_project_prefix_by_name", return_value="mp"),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.main._request_remote_session_allocation", return_value=("c-r-mp-1", "mp-1")),
            patch("ai_cli.transport._is_vpn_active", return_value=False),
            patch("ai_cli.transport._run_transport_loop", side_effect=fake_transport_loop),
            patch("ai_cli.transport._ensure_vpn_watcher"),
            patch("ai_cli.transport._maybe_stop_vpn_watcher"),
            patch("sys.exit", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli()

    def test_cli_when_remote_mosh_non_standard_port_then_adds_ssh_flag(self):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu", "port": 2222, "transport": "mosh"}}
        captured_mosh_args = []

        async def fake_transport_loop(ssh_args, mosh_args, cleanup_cmd, session_name, config, **kwargs):
            captured_mosh_args.extend(mosh_args)

        with (
            patch("sys.argv", ["ai", "c", "-R"]),
            patch("ai_cli.config.load_config", return_value=config),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch(
                "ai_cli.main._request_remote_session_allocation", return_value=("c-r-session-tst-1", "session-tst-1")
            ),
            patch("ai_cli.transport._is_vpn_active", return_value=False),
            patch("ai_cli.transport._run_transport_loop", side_effect=fake_transport_loop),
            patch("ai_cli.transport._ensure_vpn_watcher"),
            patch("ai_cli.transport._maybe_stop_vpn_watcher"),
            patch("sys.exit", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli()
        assert "--ssh" in captured_mosh_args

    def test_cli_when_remote_mosh_with_identity_file_only_then_adds_ssh_i(self):
        config = {
            "remote": {
                "host": "1.2.3.4",
                "user": "ubuntu",
                "port": 22,
                "transport": "mosh",
                "identity_file": "~/.ssh/id_ed25519",
            }
        }
        captured_mosh_args = []

        async def fake_transport_loop(ssh_args, mosh_args, cleanup_cmd, session_name, config, **kwargs):
            captured_mosh_args.extend(mosh_args)

        with (
            patch("sys.argv", ["ai", "c", "-R"]),
            patch("ai_cli.config.load_config", return_value=config),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch(
                "ai_cli.main._request_remote_session_allocation", return_value=("c-r-session-tst-1", "session-tst-1")
            ),
            patch("ai_cli.transport._is_vpn_active", return_value=False),
            patch("ai_cli.transport._run_transport_loop", side_effect=fake_transport_loop),
            patch("ai_cli.transport._ensure_vpn_watcher"),
            patch("ai_cli.transport._maybe_stop_vpn_watcher"),
            patch("sys.exit", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli()
        assert "--ssh" in captured_mosh_args
        assert any("-i" in str(a) for a in captured_mosh_args)

    def test_cli_when_remote_vpn_host_set_then_ssh_uses_vpn_host(self):
        """When vpn_host is configured, ssh_args must use it instead of host."""
        config = {
            "remote": {
                "host": "100.0.0.1",
                "vpn_host": "1.2.3.4",
                "user": "myuser",
                "port": 22,
                "transport": "mosh",
            }
        }
        captured_ssh_args = []
        captured_mosh_args = []

        async def fake_transport_loop(ssh_args, mosh_args, cleanup_cmd, session_name, config, **kwargs):
            captured_ssh_args.extend(ssh_args)
            captured_mosh_args.extend(mosh_args)

        with (
            patch("sys.argv", ["ai", "c", "-R"]),
            patch("ai_cli.config.load_config", return_value=config),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch(
                "ai_cli.main._request_remote_session_allocation", return_value=("c-r-session-tst-1", "session-tst-1")
            ),
            patch("ai_cli.transport._is_vpn_active", return_value=True),
            patch("ai_cli.transport._run_transport_loop", side_effect=fake_transport_loop),
            patch("ai_cli.transport._ensure_vpn_watcher"),
            patch("ai_cli.transport._maybe_stop_vpn_watcher"),
            patch("sys.exit", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli()
        assert any("myuser@1.2.3.4" in str(a) for a in captured_ssh_args), "ssh_args must use vpn_host"
        assert any("myuser@100.0.0.1" in str(a) for a in captured_mosh_args), "mosh_args must use primary host"

    def test_cli_when_vpn_host_not_set_then_ssh_falls_back_to_host(self):
        """Without vpn_host, ssh_args should use the primary host."""
        config = {
            "remote": {
                "host": "100.0.0.1",
                "user": "myuser",
                "port": 22,
                "transport": "mosh",
            }
        }
        captured_ssh_args = []

        async def fake_transport_loop(ssh_args, mosh_args, cleanup_cmd, session_name, config, **kwargs):
            captured_ssh_args.extend(ssh_args)

        with (
            patch("sys.argv", ["ai", "c", "-R"]),
            patch("ai_cli.config.load_config", return_value=config),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.main.trigger_background_update"),
            patch(
                "ai_cli.main._request_remote_session_allocation", return_value=("c-r-session-tst-1", "session-tst-1")
            ),
            patch("ai_cli.transport._is_vpn_active", return_value=True),
            patch("ai_cli.transport._run_transport_loop", side_effect=fake_transport_loop),
            patch("ai_cli.transport._ensure_vpn_watcher"),
            patch("ai_cli.transport._maybe_stop_vpn_watcher"),
            patch("sys.exit", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli()
        assert any("myuser@100.0.0.1" in str(a) for a in captured_ssh_args), "ssh_args must fall back to host"


class TestCliReconnectContinueBranch:
    def test_cli_when_reconnect_session_name_too_short_then_continues(self, capsys):
        config = {"remote": {"host": "1.2.3.4", "user": "ubuntu"}}
        probe = MagicMock(returncode=0, stdout="c-r-x\nc-r-session-tst-1\n")
        with patch("sys.argv", ["ai", "reconnect"]):
            with patch("ai_cli.config.load_config", return_value=config):
                with patch("subprocess.run", return_value=probe):
                    with patch("ai_cli.config.get_project_aliases", return_value={}):
                        with pytest.raises(SystemExit) as exc:
                            cli()
                        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "2 remote session" in out


@pytest.mark.usefixtures("tmux_available")
@pytest.mark.usefixtures("interactive_terminal")
class TestCliResumePath:
    def test_cli_when_resume_and_session_found_then_attaches(self):
        with patch("sys.argv", ["ai", "c", "-r", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.resolve_session", return_value="c-session-tst-1"):
                            # Re-attaching resumes a pane Ctrl+Z left stopped;
                            # that probe drives tmux, which this unit test must not reach.
                            with patch("ai_cli.main._resume_suspended_panes") as mock_resume:
                                with patch("os.execvp", side_effect=SystemExit(0)) as mock_exec:
                                    with pytest.raises(SystemExit):
                                        cli()
                            assert mock_exec.call_args[0][0] == "tmux"
                            assert "attach-session" in mock_exec.call_args[0][1]
                            mock_resume.assert_called_once_with("c-session-tst-1")

    def test_cli_when_resume_and_no_session_then_exits_1(self, capsys):
        with patch("sys.argv", ["ai", "c", "-r", "nonexistent"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.resolve_session", return_value=None):
                            # The refusal lists this host's sessions as close matches.
                            with patch("ai_cli.session._tmux_session_names", return_value=[]):
                                with pytest.raises(SystemExit) as exc:
                                    cli()
                                assert exc.value.code == 1
        assert "Nothing was reserved or created" in capsys.readouterr().err


@pytest.mark.usefixtures("tmux_available")
@pytest.mark.usefixtures("interactive_terminal")
class TestCliOncePath:
    def test_cli_when_once_and_claude_non_root_then_execvp_with_perms(self, tmp_path):
        with patch("sys.argv", ["ai", "c", "-o", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch(
                                    "ai_cli.session.create_worktree",
                                    return_value=_worktree_with_envrc(tmp_path, "session-tst-1"),
                                ):
                                    with patch("ai_cli.session.detect_repo_root", return_value=None):
                                        with patch(
                                            "subprocess.run",
                                            return_value=MagicMock(returncode=0, stdout="", stderr=""),
                                        ):
                                            with patch("ai_cli.main._is_root", return_value=False):
                                                with patch("os.execvp", side_effect=SystemExit(0)) as mock_exec:
                                                    with pytest.raises(SystemExit):
                                                        cli()
                                                assert mock_exec.call_args[0][0] == "tmux"
                                                bash_cmd = mock_exec.call_args[0][1][-1]
                                                assert shlex.join(direnv_exec.prefix(Path("x"))[:-1]) in bash_cmd
                                                assert "--dangerously-skip-permissions" in bash_cmd

    def test_cli_when_once_and_claude_root_then_execvp_without_perms(self, tmp_path):
        with patch("sys.argv", ["ai", "c", "-o", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch(
                                    "ai_cli.session.create_worktree",
                                    return_value=_worktree_with_envrc(tmp_path, "session-tst-1"),
                                ):
                                    with patch("ai_cli.session.detect_repo_root", return_value=None):
                                        with patch(
                                            "subprocess.run",
                                            return_value=MagicMock(returncode=0, stdout="", stderr=""),
                                        ):
                                            with patch("ai_cli.main._is_root", return_value=True):
                                                with patch("os.execvp", side_effect=SystemExit(0)) as mock_exec:
                                                    with pytest.raises(SystemExit):
                                                        cli()
                                                bash_cmd = mock_exec.call_args[0][1][-1]
                                                assert shlex.join(direnv_exec.prefix(Path("x"))[:-1]) in bash_cmd
                                                assert "--dangerously-skip-permissions" not in bash_cmd

    def test_given_agy_one_shot_when_launched_then_passes_slot_record(self, tmp_path):
        from ai_cli.tmux_ownership import TmuxSessionIdentity

        real_which = shutil.which
        run_calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            if "new-session" in cmd:
                return MagicMock(returncode=0, stdout="$7\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("sys.argv", ["ai", "g", "-o", "research"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.agy_session.subscription_refusal", return_value=None),
            patch(
                "shutil.which",
                side_effect=lambda name, *a, **kw: "/usr/bin/agy" if name == "agy" else real_which(name, *a, **kw),
            ),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.main._resolve_session_identity", return_value=("g-session-research", "session-research")),
            patch("ai_cli.session.create_worktree", return_value=_worktree_with_envrc(tmp_path, "session-research")),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            patch(
                "ai_cli.main._tmux_ownership.capture_tmux_session_identity",
                side_effect=lambda sid, expected_generation=None: TmuxSessionIdentity(
                    sid, "g-session-research", expected_generation or "gen-test"
                ),
            ),
            patch("subprocess.run", side_effect=fake_run),
            patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
        ):
            with pytest.raises(SystemExit):
                cli()
        respawn_cmd = next(
            c for c in run_calls if "if-shell" in c and len(c) > 6 and c[6].startswith("respawn-pane -k -t '$7'")
        )
        bash_cmd = shlex.split(respawn_cmd[6])[-1]
        assert shlex.join(direnv_exec.prefix(Path("x"))[:-1]) in bash_cmd
        assert "ai_cli.agy_session" in bash_cmd
        assert "g-session-research.agy.json" in bash_cmd
        assert mock_exec.call_args[0][1][-1] == "$7"

    def test_given_agy_one_shot_when_launched_then_uses_default_command(self, tmp_path):
        from ai_cli.tmux_ownership import TmuxSessionIdentity

        real_which = shutil.which
        run_calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            if "new-session" in cmd:
                return MagicMock(returncode=0, stdout="$8\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("sys.argv", ["ai", "g", "-o", "research"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.agy_session.subscription_refusal", return_value=None),
            patch(
                "shutil.which",
                side_effect=lambda name, *a, **kw: "/usr/bin/agy" if name == "agy" else real_which(name, *a, **kw),
            ),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.main._resolve_session_identity", return_value=("g-session-research", "session-research")),
            patch("ai_cli.session.create_worktree", return_value=_worktree_with_envrc(tmp_path, "session-research")),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            patch(
                "ai_cli.main._tmux_ownership.capture_tmux_session_identity",
                side_effect=lambda sid, expected_generation=None: TmuxSessionIdentity(
                    sid, "g-session-research", expected_generation or "gen-test"
                ),
            ),
            patch("subprocess.run", side_effect=fake_run),
            patch("os.execvp", side_effect=SystemExit(0)) as mock_exec,
        ):
            with pytest.raises(SystemExit):
                cli()
        respawn_cmd = next(
            c for c in run_calls if "if-shell" in c and len(c) > 6 and c[6].startswith("respawn-pane -k -t '$8'")
        )
        bash_cmd = shlex.split(respawn_cmd[6])[-1]
        assert shlex.join(direnv_exec.prefix(Path("x"))[:-1]) in bash_cmd
        assert "ai_cli.agy_session" in bash_cmd
        assert "--command agy" in bash_cmd
        assert mock_exec.call_args[0][1][-1] == "$8"


class TestConfigureTmuxForIterm2:
    def test_sets_allow_passthrough(self):
        run_calls = []
        with (
            patch.dict(os.environ, {"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "", "WT_SESSION": ""}, clear=False),
            patch("subprocess.run", side_effect=lambda cmd, **kw: run_calls.append(cmd)),
        ):
            _configure_tmux_for_iterm2("c-session-tst-1")
        assert any(
            cmd == ["tmux", "set-option", "-p", "-t", "c-session-tst-1", "allow-passthrough", "all"]
            for cmd in run_calls
        )

    def test_given_non_iterm2_when_configuring_tmux_then_unsets_allow_passthrough_override(self):
        run_calls = []
        with (
            patch.dict(os.environ, {"LC_TERMINAL": "", "TERM_PROGRAM": "mintty", "WT_SESSION": ""}, clear=False),
            patch("subprocess.run", side_effect=lambda cmd, **kw: run_calls.append(cmd)),
        ):
            _configure_tmux_for_iterm2("c-session-tst-1")
        assert any(
            cmd == ["tmux", "set-option", "-p", "-u", "-t", "c-session-tst-1", "allow-passthrough"] for cmd in run_calls
        )
        assert not any(
            cmd == ["tmux", "set-option", "-p", "-t", "c-session-tst-1", "allow-passthrough", "all"]
            for cmd in run_calls
        )
        assert any(
            cmd == ["tmux", "set-window-option", "-t", "c-session-tst-1", "automatic-rename", "off"]
            for cmd in run_calls
        )

    def test_disables_automatic_rename(self):
        run_calls = []
        with patch("subprocess.run", side_effect=lambda cmd, **kw: run_calls.append(cmd)):
            _configure_tmux_for_iterm2("c-session-tst-1")
        assert any(
            cmd == ["tmux", "set-window-option", "-t", "c-session-tst-1", "automatic-rename", "off"]
            for cmd in run_calls
        )


@pytest.mark.usefixtures("tmux_available")
@pytest.mark.usefixtures("interactive_terminal")
class TestCliSessionExecvp:
    def test_cli_when_existing_session_then_attaches_with_detach(self, tmp_path):
        with patch("sys.argv", ["ai", "c", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch(
                                    "ai_cli.session.create_worktree",
                                    return_value=_successful_worktree(tmp_path, "session-tst-1"),
                                ):
                                    with patch("ai_cli.session_script.get_engine_script", return_value="script"):
                                        existing = MagicMock(returncode=0, stdout="", stderr="")
                                        # See TestCliWorktreeGitPull._run_c_with_fake_subprocess's
                                        # comment: the blanket subprocess.run mock incidentally
                                        # answers the unrelated detect_repo_root()
                                        # repair-backstop call too, tripping its worktree-nesting
                                        # guard when run from a worktree.
                                        with patch("ai_cli.session.detect_repo_root", return_value=None):
                                            with patch("subprocess.run", return_value=existing):
                                                with patch("ai_cli.iterm2._rename_tmux_window") as mock_rename:
                                                    with patch("os.execvp", side_effect=SystemExit(0)) as mock_exec:
                                                        with pytest.raises(SystemExit):
                                                            cli()
                                                assert "attach-session" in mock_exec.call_args[0][1]
                                                assert "-d" in mock_exec.call_args[0][1]
                                                mock_rename.assert_called_once_with("c-session-tst-1", "session-tst-1")

    def test_cli_when_no_existing_session_then_creates_new(self, tmp_path):
        run_calls = []

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            # has-session returns 1 (no existing session); new-session returns 0 (success)
            if "new-session" in cmd:
                return MagicMock(returncode=0, stdout="$42\n", stderr="")
            if "set-window-option" in cmd or "set-option" in cmd:
                return MagicMock(returncode=0, stdout="", stderr="")
            if "--git-common-dir" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="")
            if cmd[0] == "git":
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=1, stdout="", stderr="")

        with patch("sys.argv", ["ai", "c", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch(
                                    "ai_cli.session.create_worktree",
                                    return_value=_successful_worktree(tmp_path, "session-tst-1"),
                                ):
                                    with patch("ai_cli.session_script.get_engine_script", return_value="script"):
                                        with patch("subprocess.run", side_effect=fake_run):
                                            with patch(
                                                "ai_cli.main._tmux_ownership.capture_tmux_session_identity",
                                                return_value=TmuxSessionIdentity(
                                                    "$42", "c-session-tst-1", "test-generation"
                                                ),
                                            ):
                                                with patch("ai_cli.iterm2._rename_tmux_window") as mock_rename:
                                                    with patch("os.execvp", side_effect=SystemExit(0)) as mock_exec:
                                                        with pytest.raises(SystemExit):
                                                            cli()
                                        # New session: detached new-session via subprocess, then attach via execvp
                                        assert any("new-session" in c for c in run_calls)
                                        assert "attach-session" in mock_exec.call_args[0][1]
                                        mock_rename.assert_called_once_with("$42", "session-tst-1")

    def test_given_new_session_when_created_then_enables_mouse_and_osc52_clipboard(self, tmp_path):
        run_calls = []

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            if "has-session" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="")
            if "new-session" in cmd:
                return MagicMock(returncode=0, stdout="$42\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sys.argv", ["ai", "c", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch(
                                    "ai_cli.session.create_worktree",
                                    return_value=_successful_worktree(tmp_path, "session-tst-1"),
                                ):
                                    with patch("ai_cli.session_script.get_engine_script", return_value="script"):
                                        # See TestCliWorktreeGitPull._run_c_with_fake_subprocess's
                                        # comment: the blanket subprocess.run mock incidentally
                                        # answers the unrelated detect_repo_root()
                                        # repair-backstop call too, tripping its worktree-nesting
                                        # guard when run from a worktree.
                                        with patch("ai_cli.session.detect_repo_root", return_value=None):
                                            with patch("subprocess.run", side_effect=fake_run):
                                                with patch(
                                                    "ai_cli.main._tmux_ownership.capture_tmux_session_identity",
                                                    return_value=TmuxSessionIdentity(
                                                        "$42", "c-session-tst-1", "test-generation"
                                                    ),
                                                ):
                                                    with patch("os.execvp", side_effect=SystemExit(0)):
                                                        with pytest.raises(SystemExit):
                                                            cli()

        assert ["tmux", "set-window-option", "-t", "$42", "remain-on-exit", "on"] in run_calls
        assert ["tmux", "set-option", "-t", "$42", "mouse", "on"] in run_calls
        assert ["tmux", "set-option", "-s", "set-clipboard", "on"] in run_calls

    def test_given_new_pi_session_when_created_then_leaves_native_selection_available(self, tmp_path, monkeypatch):
        # The launcher refuses `ai p` when no `pi` binary is on PATH; CI hosts have none,
        # so resolve it here rather than depend on the machine running the test.
        resolve = shutil.which
        monkeypatch.setattr(
            shutil, "which", lambda cmd, *a, **k: "/usr/bin/pi" if cmd == "pi" else resolve(cmd, *a, **k)
        )
        run_calls = []

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            if "has-session" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="")
            if "new-session" in cmd:
                return MagicMock(returncode=0, stdout="$43\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("sys.argv", ["ai", "p", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="myapp"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch("ai_cli.main._resolve_session_identity", return_value=("p-myapp-1", "myapp-1")):
                                with patch(
                                    "ai_cli.session.create_worktree",
                                    return_value=_successful_worktree(tmp_path, "myapp-1"),
                                ):
                                    with patch("ai_cli.session_script.get_engine_script", return_value="script"):
                                        with patch("ai_cli.session.detect_repo_root", return_value=None):
                                            with patch("subprocess.run", side_effect=fake_run):
                                                with patch(
                                                    "ai_cli.main._tmux_ownership.capture_tmux_session_identity",
                                                    return_value=TmuxSessionIdentity(
                                                        "$43", "p-myapp-1", "test-generation"
                                                    ),
                                                ):
                                                    with patch("os.execvp", side_effect=SystemExit(0)):
                                                        with pytest.raises(SystemExit):
                                                            cli()

        assert ["tmux", "set-window-option", "-t", "$43", "remain-on-exit", "on"] in run_calls
        assert ["tmux", "set-option", "-t", "$43", "mouse", "off"] in run_calls
        assert ["tmux", "set-option", "-s", "set-clipboard", "on"] in run_calls


@pytest.mark.usefixtures("tmux_available")
class TestCliIsRemotePath:
    def test_cli_when_is_remote_and_project_dir_exists_then_chdirs(self, tmp_path):
        project_dir = tmp_path / "projects" / "myproj"
        project_dir.mkdir(parents=True)

        with patch("sys.argv", ["ai", "c", "--is-remote", "--project", "myproj"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.config.get_project_aliases", return_value={}):
                            with patch("ai_cli.config._find_project_dir", return_value=project_dir):
                                with patch("ai_cli.config.resolve_project_prefix_by_name", return_value="myproj"):
                                    with patch("ai_cli.session.cleanup_stale_sessions"):
                                        with patch(
                                            "ai_cli.main._resolve_session_identity",
                                            return_value=("cr-session-tst-1", "session-tst-1"),
                                        ):
                                            with patch(
                                                "ai_cli.session.create_worktree",
                                                return_value=_successful_worktree(tmp_path, "session-tst-1"),
                                            ):
                                                with patch(
                                                    "ai_cli.session_script.get_engine_script", return_value="script"
                                                ):
                                                    not_existing = MagicMock(returncode=1)
                                                    with patch("subprocess.run", return_value=not_existing):
                                                        with patch("os.chdir") as mock_chdir:
                                                            with patch("os.execvp", side_effect=SystemExit(0)):
                                                                with pytest.raises(SystemExit):
                                                                    cli()
                                                        mock_chdir.assert_called_once_with(project_dir)


@pytest.mark.usefixtures("tmux_available")
class TestCliWorktreeGitPull:
    def test_cli_when_worktree_created_then_runs_git_pull(self, tmp_path):
        worktree_path = tmp_path / ".worktrees" / "session-tst-1"
        worktree_path.mkdir(parents=True)
        (tmp_path / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "session"\n')

        git_pull_calls = []

        def fake_subprocess_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "pull" in cmd:
                git_pull_calls.append(cmd)
            return MagicMock(returncode=1)

        with patch("sys.argv", ["ai", "c", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch("ai_cli.session.create_worktree", return_value=worktree_path):
                                    with patch("ai_cli.session_script.get_engine_script", return_value="script"):
                                        with patch("subprocess.run", side_effect=fake_subprocess_run):
                                            with patch("os.execvp", side_effect=SystemExit(0)):
                                                with pytest.raises(SystemExit):
                                                    cli()

        assert any("pull" in cmd for cmd in git_pull_calls)

    def _run_c_with_fake_subprocess(self, tmp_path, subprocess_side_effect):
        """Helper: run `ai c 1` with create_worktree returning a real path and subprocess mocked."""
        worktree_path = tmp_path / ".worktrees" / "session-tst-1"
        worktree_path.mkdir(parents=True)
        (tmp_path / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "session"\n')
        with patch("sys.argv", ["ai", "c", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch("ai_cli.session.create_worktree", return_value=worktree_path):
                                    with patch("ai_cli.session_script.get_engine_script", return_value="script"):
                                        # The git-env repair backstop calls detect_repo_root() for
                                        # real (unrelated to this test's own subprocess mock, which
                                        # only cares about the worktree-index-healing calls below).
                                        # Left unmocked, the blanket subprocess.run patch's generic
                                        # "success, empty stdout" default makes detect_repo_root()
                                        # treat the real process cwd as the git-common-dir, which
                                        # trips its own worktree-nesting guard whenever the test
                                        # suite happens to run from inside a git worktree.
                                        with patch("ai_cli.session.detect_repo_root", return_value=None):
                                            with patch("subprocess.run", side_effect=subprocess_side_effect):
                                                with patch("os.execvp", side_effect=SystemExit(0)):
                                                    with pytest.raises(SystemExit):
                                                        cli()
        return worktree_path

    def test_when_worktree_conflict_predates_launch_then_resolution_is_not_discarded(self, tmp_path):
        """`ai c N` must not wipe a conflict resolution the user is part-way
        through. The pull fails (git refuses on an unmerged index), and the old
        unconditional `git rebase --abort` + `git restore --staged .` cleanup
        would clear the stages — destroying their work to "prevent corruption".

        Real git throughout: the cleanup's damage is to real index state, which a
        mocked subprocess cannot exhibit.
        """

        def git(repo, *args):
            return subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                check=False,
            )

        remote = tmp_path / "remote"
        remote.mkdir()
        git(remote, "init", "-q", "-b", "main")
        (remote / "f.txt").write_text("line1\n")
        git(remote, "add", "f.txt")
        git(remote, "commit", "-q", "-m", "init")

        worktree_path = tmp_path / ".worktrees" / "session-tst-1"
        (tmp_path / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "session"\n')
        subprocess.run(["git", "clone", "-q", str(remote), str(worktree_path)], check=True)
        # Strand it first, so the conflict genuinely predates the launch below.
        (worktree_path / "f.txt").write_text("local-change\n")
        (remote / "f.txt").write_text("remote-change\n")
        git(remote, "commit", "-q", "-am", "remote edits same line")
        git(worktree_path, "pull", "--rebase", "--autostash")
        conflict_before = git(worktree_path, "ls-files", "--unmerged").stdout
        assert conflict_before, "fixture must actually be conflicted"

        restore_calls = []
        real_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "restore" in cmd:
                restore_calls.append(list(cmd))
            # Real git only; never reach a real tmux/agent boundary.
            if isinstance(cmd, list) and cmd and cmd[0] == "git":
                return real_run(cmd, *args, **kwargs)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "c", "1"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.main._resolve_session_identity", return_value=("c-session-tst-1", "session-tst-1")),
            patch("ai_cli.session.create_worktree", return_value=worktree_path),
            patch("ai_cli.session_script.get_engine_script", return_value="script"),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            patch("subprocess.run", side_effect=spy_run),
            patch("os.execvp", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                cli()

        assert not restore_calls, "must not run git restore --staged on a pre-existing conflict"
        assert git(worktree_path, "ls-files", "--unmerged").stdout == conflict_before, (
            "the user's conflict stages must survive the launch untouched"
        )

    def test_when_worktree_index_corrupted_then_heals_before_pull(self, tmp_path):
        """When the worktree has >50 staged deletions, git read-tree HEAD runs before git pull."""
        # Simulate 55 staged deletions (corruption signature)
        corrupt_output = "\n".join(f"file_{i}" for i in range(55))
        call_log = []

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list):
                call_log.append(cmd)
            if isinstance(cmd, list) and "diff" in cmd and "--diff-filter=D" in cmd:
                return MagicMock(returncode=0, stdout=corrupt_output)
            return MagicMock(returncode=0, stdout="")

        self._run_c_with_fake_subprocess(tmp_path, fake_run)

        # read-tree must appear and must come before pull
        read_tree_indices = [i for i, c in enumerate(call_log) if isinstance(c, list) and "read-tree" in c]
        pull_indices = [i for i, c in enumerate(call_log) if isinstance(c, list) and "pull" in c]
        assert read_tree_indices, "git read-tree HEAD must be called when index is corrupt"
        assert pull_indices, "git pull must still be called after healing"
        assert read_tree_indices[0] < pull_indices[0], "read-tree must run before pull"

    def test_when_worktree_index_clean_then_no_heal(self, tmp_path):
        """When staged deletions are below threshold (<= 50), no self-healing runs."""
        # 5 staged deletions — below the 50-entry threshold
        clean_output = "\n".join(f"file_{i}" for i in range(5))
        call_log = []

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list):
                call_log.append(cmd)
            if isinstance(cmd, list) and "diff" in cmd and "--diff-filter=D" in cmd:
                return MagicMock(returncode=0, stdout=clean_output)
            return MagicMock(returncode=0, stdout="")

        self._run_c_with_fake_subprocess(tmp_path, fake_run)

        read_tree_calls = [c for c in call_log if isinstance(c, list) and "read-tree" in c]
        assert not read_tree_calls, "git read-tree must NOT be called when deletion count is below threshold"

    def test_when_index_exactly_at_threshold_then_no_heal(self, tmp_path):
        """Exactly 50 staged deletions (boundary) must not trigger healing (threshold is >50)."""
        boundary_output = "\n".join(f"file_{i}" for i in range(50))
        call_log = []

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list):
                call_log.append(cmd)
            if isinstance(cmd, list) and "diff" in cmd and "--diff-filter=D" in cmd:
                return MagicMock(returncode=0, stdout=boundary_output)
            return MagicMock(returncode=0, stdout="")

        self._run_c_with_fake_subprocess(tmp_path, fake_run)

        read_tree_calls = [c for c in call_log if isinstance(c, list) and "read-tree" in c]
        assert not read_tree_calls, "exactly 50 deletions must not trigger healing (threshold is >50)"

    def test_when_index_healed_then_update_index_also_called(self, tmp_path):
        """After git read-tree HEAD, git update-index --refresh must also be called."""
        corrupt_output = "\n".join(f"file_{i}" for i in range(55))
        call_log = []

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list):
                call_log.append(cmd)
            if isinstance(cmd, list) and "diff" in cmd and "--diff-filter=D" in cmd:
                return MagicMock(returncode=0, stdout=corrupt_output)
            return MagicMock(returncode=0, stdout="")

        self._run_c_with_fake_subprocess(tmp_path, fake_run)

        update_index_calls = [c for c in call_log if isinstance(c, list) and "update-index" in c]
        assert update_index_calls, "git update-index --refresh must be called after read-tree"
        assert any("--refresh" in c for c in update_index_calls)

    def test_when_index_corrupted_then_warning_printed_to_stderr(self, tmp_path, capsys):
        """Corruption detection prints an info message to stderr."""
        corrupt_output = "\n".join(f"file_{i}" for i in range(55))

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "diff" in cmd and "--diff-filter=D" in cmd:
                return MagicMock(returncode=0, stdout=corrupt_output)
            return MagicMock(returncode=0, stdout="")

        self._run_c_with_fake_subprocess(tmp_path, fake_run)

        stderr = capsys.readouterr().err
        assert "index corruption" in stderr.lower() or "auto-healed" in stderr.lower()


class TestCliAttachDispatch:
    """Tests for `ai attach` subcommand."""

    def test_when_no_session_name_then_exits_1_with_usage(self, capsys):
        with patch("sys.argv", ["ai", "attach"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
        assert exc.value.code == 1
        assert "Usage" in capsys.readouterr().err

    def test_when_session_does_not_exist_then_exits_1_with_message(self, capsys):
        with patch("sys.argv", ["ai", "attach", "c-session-99"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=MagicMock(returncode=1)):
                    with pytest.raises(SystemExit) as exc:
                        cli()
        assert exc.value.code == 1
        assert "c-session-99" in capsys.readouterr().err

    def test_when_session_exists_then_execs_tmux_attach(self):
        with patch("sys.argv", ["ai", "attach", "c-session-tst-1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                    with patch("os.execvp") as mock_exec:
                        mock_exec.side_effect = SystemExit(0)
                        with pytest.raises(SystemExit):
                            cli()
        mock_exec.assert_called_once_with("tmux", ["tmux", "attach-session", "-t", "c-session-tst-1"])


class TestCliLsDispatch:
    """Tests for `ai ls` subcommand."""

    def _fake_tmux_sessions(self, sessions: list[tuple[str, int]]):
        lines = "\n".join(f"{name} {ts}" for name, ts in sessions)
        return MagicMock(returncode=0, stdout=lines)

    def test_when_tmux_not_running_then_exits_0_with_stderr(self, capsys):
        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="")):
                    with pytest.raises(SystemExit) as exc:
                        cli()
        assert exc.value.code == 0
        assert "tmux" in capsys.readouterr().err.lower()

    def test_when_no_ai_sessions_then_exits_0_with_hint(self, capsys):
        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=self._fake_tmux_sessions([("random-session", 1000)])):
                    with patch("shutil.which", return_value=None):
                        with pytest.raises(SystemExit) as exc:
                            cli()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "--all" in out

    def test_when_no_sessions_with_all_flag_then_exits_0_with_no_sessions_message(self, capsys):
        with patch("sys.argv", ["ai", "ls", "--all"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="")):
                    with pytest.raises(SystemExit) as exc:
                        cli()
        assert exc.value.code == 0
        assert "tmux" in capsys.readouterr().err.lower()

    def test_when_fzf_unavailable_then_prints_numbered_list(self, capsys):
        now = int(time.time())
        sessions = [("c-session-tst-1", now - 120), ("c-session-2", now - 3600)]
        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=self._fake_tmux_sessions(sessions)):
                    with patch("shutil.which", return_value=None):
                        with pytest.raises(SystemExit) as exc:
                            cli()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "c-session-tst-1" in out
        assert "c-session-2" in out
        assert "ai attach" in out

    def test_when_fzf_available_and_selection_made_then_execs_attach(self):
        now = int(time.time())
        sessions = [("c-session-tst-1", now - 60)]
        fzf_result = MagicMock(returncode=0, stdout="c-session-tst-1\tsw\t1m\n")

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "tmux" in cmd:
                return self._fake_tmux_sessions(sessions)
            return fzf_result

        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", side_effect=fake_run):
                    with patch("shutil.which", return_value="/usr/bin/fzf"):
                        with patch("os.execvp") as mock_exec:
                            mock_exec.side_effect = SystemExit(0)
                            with pytest.raises(SystemExit):
                                cli()
        mock_exec.assert_called_once_with("tmux", ["tmux", "attach-session", "-t", "c-session-tst-1"])

    def test_when_fzf_cancelled_then_exits_0_without_attaching(self):
        now = int(time.time())
        sessions = [("c-session-tst-1", now - 60)]
        fzf_cancelled = MagicMock(returncode=130, stdout="")

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "tmux" in cmd:
                return self._fake_tmux_sessions(sessions)
            return fzf_cancelled

        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", side_effect=fake_run):
                    with patch("shutil.which", return_value="/usr/bin/fzf"):
                        with patch("os.execvp") as mock_exec:
                            with pytest.raises(SystemExit) as exc:
                                cli()
        assert exc.value.code == 0
        mock_exec.assert_not_called()

    def test_when_all_flag_set_then_shows_non_ai_sessions_too(self, capsys):
        now = int(time.time())
        sessions = [("c-session-tst-1", now - 60), ("random-session", now - 120)]
        with patch("sys.argv", ["ai", "ls", "--all"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=self._fake_tmux_sessions(sessions)):
                    with patch("shutil.which", return_value=None):
                        with pytest.raises(SystemExit) as exc:
                            cli()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "random-session" in out

    def test_when_tmux_output_has_blank_lines_then_skips_them(self, capsys):
        now = int(time.time())
        raw_output = f"c-session-tst-1 {now - 300}\n\nc-session-2 {now - 600}\n"
        tmux_result = MagicMock(returncode=0, stdout=raw_output)
        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=tmux_result):
                    with patch("shutil.which", return_value=None):
                        with pytest.raises(SystemExit):
                            cli()
        out = capsys.readouterr().out
        assert "c-session-tst-1" in out
        assert "c-session-2" in out

    def test_when_tmux_activity_is_non_integer_then_defaults_to_zero(self, capsys):
        raw_output = "c-session-tst-1 not-a-number\n"
        tmux_result = MagicMock(returncode=0, stdout=raw_output)
        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=tmux_result):
                    with patch("shutil.which", return_value=None):
                        with pytest.raises(SystemExit):
                            cli()
        assert "c-session-tst-1" in capsys.readouterr().out

    def test_when_session_age_is_seconds_then_displays_s_suffix(self, capsys):
        now = int(time.time())
        raw_output = f"c-session-tst-1 {now - 10}\n"
        tmux_result = MagicMock(returncode=0, stdout=raw_output)
        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=tmux_result):
                    with patch("shutil.which", return_value=None):
                        with pytest.raises(SystemExit):
                            cli()
        # The listing reads the clock after this test does, so a slow runner shows 11s or more.
        # What this pins is the seconds suffix, not the exact count.
        shown = re.search(r"\b(\d+)s ago\b", capsys.readouterr().out)
        assert shown and 10 <= int(shown.group(1)) < 60

    def test_when_session_age_is_days_then_displays_d_suffix(self, capsys):
        now = int(time.time())
        raw_output = f"c-session-tst-1 {now - 90000}\n"
        tmux_result = MagicMock(returncode=0, stdout=raw_output)
        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", return_value=tmux_result):
                    with patch("shutil.which", return_value=None):
                        with pytest.raises(SystemExit):
                            cli()
        assert "1d" in capsys.readouterr().out

    def test_given_fzf_absent_and_a_package_manager_present_when_ls_runs_then_no_install_is_attempted(self, capsys):
        """Listing sessions must never install software as a side effect.

        The picker is optional, so an absent ``fzf`` falls back to the plain list and
        says so on stderr. It used to shell out to a system package manager instead,
        which needs root: on an ordinary account that printed a package-manager
        permission error and then fell through to this same list, and on a root
        account it would have installed a package the user never asked a list command
        to install.
        """
        now = int(time.time())
        raw_output = f"c-session-tst-1 {now - 60}\n"
        package_manager_calls = []
        package_managers = ("apt", "apt-get", "brew", "dnf", "yum", "pacman", "winget", "choco")

        def fake_which(cmd):
            return None if cmd == "fzf" else f"/usr/bin/{cmd}"

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and any(part in package_managers for part in cmd):
                package_manager_calls.append(cmd)
            if isinstance(cmd, list) and "tmux" in cmd:
                return MagicMock(returncode=0, stdout=raw_output)
            return MagicMock(returncode=1, stdout="")

        with patch("sys.argv", ["ai", "ls"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("subprocess.run", side_effect=fake_run):
                    with patch("shutil.which", side_effect=fake_which):
                        with pytest.raises(SystemExit) as exc:
                            cli()
        assert exc.value.code == 0
        assert package_manager_calls == [], f"ls attempted a package install: {package_manager_calls}"
        captured = capsys.readouterr()
        assert "c-session-tst-1" in captured.out
        assert "ai attach" in captured.out
        assert "fzf" in captured.err


class TestCliInternalMissingArgs:
    def test_cli_when_internal_publish_event_missing_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "internal", "publish-event"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_internal_publish_heartbeat_missing_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "internal", "publish-heartbeat"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_internal_publish_session_event_missing_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "internal", "publish-session-event"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_internal_publish_missing_args_then_exits_1(self):
        with patch("sys.argv", ["ai", "internal", "publish"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 1

    def test_cli_when_internal_publish_bad_json_payload_then_uses_empty(self):
        with patch("sys.argv", ["ai", "internal", "publish", "topic", "not-json"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.messaging.NATSClient") as mock_nats:
                    mock_instance = MagicMock()
                    mock_nats.return_value = mock_instance
                    with pytest.raises(SystemExit) as exc:
                        cli()
                    assert exc.value.code == 0


class TestCliRegistryValidation:
    def test_cli_when_registry_incomplete_noninteractive_then_exits(self, tmp_path, monkeypatch):
        """A bare `ai c` (no name/project — registry discovery is skipped only for a
        *targeted* launch) from an unregistered project still validates the registry
        and exits noninteractively."""
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        projects_dir = tmp_path / "projects"
        (projects_dir / "app").mkdir(parents=True)
        (projects_dir / "unregistered").mkdir(parents=True)
        monkeypatch.chdir(projects_dir / "unregistered")

        with (
            patch("sys.argv", ["ai", "c"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="app"),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.config._get_project_registry_path", return_value=registry),
            patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
            patch("sys.stdin", MagicMock(isatty=MagicMock(return_value=False))),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 1

    def test_cli_when_named_launch_and_registry_incomplete_then_skips_validation(self, tmp_path):
        """A targeted launch (`ai c 1`) must not block on registry
        discovery for an unrelated, unregistered project — see also
        TestDoSessionLaunchRegistryDiscovery in test_main.py for the unit-level check.
        Reaching a real session-launch attempt (not registry validation) is enough
        to prove discovery was skipped; SystemExit surfaces from downstream launch
        logic, not from validate_registry_completeness."""
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        projects_dir = tmp_path / "projects"
        (projects_dir / "app").mkdir(parents=True)
        (projects_dir / "unregistered").mkdir(parents=True)

        with (
            patch("sys.argv", ["ai", "c", "1"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="app"),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.config._get_project_registry_path", return_value=registry),
            patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
            patch("ai_cli.config.validate_registry_completeness") as mock_validate,
            patch("sys.stdin", MagicMock(isatty=MagicMock(return_value=False))),
            patch("ai_cli.session.is_current_project_resolved", return_value=False),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            # is_current_project_resolved() False → the launch path's own
            # "no project resolved" guard exits 1, never reaching registry validation.
            assert exc.value.code == 1
            mock_validate.assert_not_called()


class TestCliDaemonDispatch:
    def test_given_session_reaper_start_when_invoked_then_registers_watcher(self):
        with (
            patch("sys.argv", ["ai", "session-reaper", "start"]),
            patch("ai_cli.process_manager._cmd_stale_session_reaper_start", return_value=True) as start,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        start.assert_called_once_with()

    def test_given_session_reaper_stop_failure_when_invoked_then_exits_nonzero(self):
        with (
            patch("sys.argv", ["ai", "session-reaper", "stop"]),
            patch("ai_cli.process_manager._cmd_stale_session_reaper_stop", return_value=False) as stop,
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 1
        stop.assert_called_once_with()

    def test_given_session_reaper_run_when_invoked_then_runs_the_worker(self):
        with (
            patch("sys.argv", ["ai", "session-reaper", "run"]),
            patch("ai_cli.stale_session_reaper.run_stale_session_reaper", return_value=0) as run,
            patch("ai_cli.config.load_config", return_value={}),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 0
        run.assert_called_once_with({})

    def test_cli_when_memory_watch_then_calls_memory_watch(self):
        with patch("sys.argv", ["ai", "memory", "watch"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.memory.memory_watch", return_value=0) as mock_watch:
                    with pytest.raises(SystemExit) as exc:
                        cli()
        assert exc.value.code == 0
        mock_watch.assert_called_once()

    def test_cli_when_telemetry_writer_then_calls_telemetry_writer(self):
        with patch("sys.argv", ["ai", "telemetry", "writer"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.telemetry.telemetry_writer", return_value=0) as mock_writer:
                    with pytest.raises(SystemExit) as exc:
                        cli()
        assert exc.value.code == 0
        mock_writer.assert_called_once()


# --- ai internal get-version ---


class TestVersionFlag:
    def test_given_version_flag_when_called_then_prints_version_and_exits_0(self, capsys):
        with patch("sys.argv", ["ai", "--version"]):
            with patch("importlib.metadata.version", return_value="1.2.3"):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 0
        out = capsys.readouterr().out.strip()
        assert out
        assert "." in out

    def test_given_short_version_flag_when_called_then_prints_version_and_exits_0(self, capsys):
        with patch("sys.argv", ["ai", "-V"]):
            with patch("importlib.metadata.version", return_value="1.2.3"):
                with pytest.raises(SystemExit) as exc:
                    cli()
                assert exc.value.code == 0
        out = capsys.readouterr().out.strip()
        assert out
        assert "." in out

    def test_given_version_flag_when_called_then_does_not_load_config(self):
        with patch("sys.argv", ["ai", "--version"]):
            with patch("importlib.metadata.version", return_value="1.2.3"):
                with patch("ai_cli.config.load_config") as mock_cfg:
                    with pytest.raises(SystemExit):
                        cli()
                    mock_cfg.assert_not_called()


class TestGetVersion:
    def test_get_version_when_package_installed_then_prints_version(self, capsys):
        with (
            patch("sys.argv", ["ai", "internal", "get-version"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("importlib.metadata.version", return_value="1.2.3"),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0
        out = capsys.readouterr().out.strip()
        assert out
        assert "." in out

    def test_get_version_when_package_missing_then_prints_unknown(self, capsys):
        from importlib.metadata import PackageNotFoundError

        with (
            patch("sys.argv", ["ai", "internal", "get-version"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("importlib.metadata.version", side_effect=PackageNotFoundError("ai-cli-utils")),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0
        out = capsys.readouterr().out.strip()
        assert out == "unknown"


# --- get_engine_script ---


class TestGetEngineScript:
    def test_get_engine_script_when_claude_then_contains_claude_commands(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session")
        assert "claude" in script
        assert "engine=c" in script
        assert "ai_name=session-tst-1" in script
        assert "CC_TMUX_SESSION" in script

    def test_given_agy_engine_when_script_is_generated_then_invokes_agy_launcher(self):
        script = get_engine_script("g", "session-tst-1", "g-session-tst-1", "g-session-", "session")
        assert "-m ai_cli.agy_session launch" in script
        assert "--command agy" in script
        assert '"gemini_cmd"' not in script
        assert "engine=g" in script
        assert "GG_TMUX_SESSION" in script

    def test_get_engine_script_when_worktree_then_cds(self):
        script = get_engine_script(
            "c", "session-tst-1", "c-session-tst-1", "c-session-", "session", worktree_dir="/tmp/wt"
        )
        assert "cd -- /tmp/wt" in script

    def test_given_shell_metacharacters_when_rendering_then_worktree_is_shell_quoted(self):
        marker = "/tmp/marker"
        script = get_engine_script(
            "c",
            "session-tst-1",
            "c-session-tst-1",
            "c-session-",
            "session",
            worktree_dir=f"/tmp/project; touch {marker}",
        )
        assert f"cd -- '/tmp/project; touch {marker}'" in script
        # The child body uses the quoted cd (no ending returns to a shell that needs one).
        # The value also appears in session metadata and both generation-acquisition
        # payloads, each shell-quoted as a single JSON argument.
        assert script.count(f"cd -- '/tmp/project; touch {marker}'") == 1
        assert script.count("touch /tmp/marker") == 4

    def test_get_engine_script_when_no_worktree_then_noop_cd(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session")
        assert "    :" in script

    def test_get_engine_script_when_notify_then_includes_notify_cmd(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session", notify=True)
        assert "ai internal notify" in script

    def test_get_engine_script_when_no_notify_then_no_notify_cmd(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session", notify=False)
        assert "ai internal notify" not in script

    def test_get_engine_script_when_sandbox_then_has_s_flag(self):
        script = get_engine_script("g", "session-tst-1", "g-session-tst-1", "g-session-", "session", sandbox=True)
        assert "-s" in script

    def test_get_engine_script_when_no_sandbox_then_explicit_no_sandbox_flag(self):
        script = get_engine_script("g", "session-tst-1", "g-session-tst-1", "g-session-", "session", sandbox=False)
        assert "-m ai_cli.agy_session launch" in script
        assert "--sandbox" not in script

    def test_get_engine_script_when_valid_uuid_then_includes_it(self):
        valid_uuid = "550e8400-e29b-41d4-a716-446655440000"
        script = get_engine_script(
            "c", "session-tst-1", "c-session-tst-1", "c-session-", "session", session_id_uuid=valid_uuid
        )
        assert f"uuid={valid_uuid}" in script

    def test_get_engine_script_when_invalid_uuid_then_clears_it(self):
        script = get_engine_script(
            "c", "session-tst-1", "c-session-tst-1", "c-session-", "session", session_id_uuid="../../evil; rm -rf /"
        )
        assert "uuid=''" in script

    def test_get_engine_script_uses_xdg_state_dir_not_tmp(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session")
        assert "/tmp/cc-exit" not in script
        assert "_ai_state_dir" in script
        assert 'mkdir -p "$_ai_state_dir/iterm2"' in script

    def test_get_engine_script_when_remote_then_stops_like_a_local_session(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session", is_remote=True)
        assert '"$SHELL"' not in script
        assert script.rstrip().endswith("exit 77")

    def test_get_engine_script_when_local_then_exits(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session", is_remote=False)
        assert "exit 0" in script

    def test_get_engine_script_includes_ai_session_started_guard(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session")
        assert "AI_SESSION_STARTED" in script
        assert "first_run=false" in script

    def test_get_engine_script_includes_stable_path_mtime_check(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session")
        assert "_script_stable_path" in script
        assert "_script_start_mtime" in script
        # The hot-reload exec must name an interpreter that actually exists on
        # this host: a hardcoded one that does not kills the pane on reload.
        shell = resolve_session_shell()
        assert shell is not None and os.access(shell, os.X_OK)
        if _session_script._native_windows_launcher():
            # Native Windows has no process group to hand the terminal to: a foreground child.
            assert '"$_supervisor_script" --ai-cli-child-body\n' in script
        else:
            assert '"$_supervisor_script" --ai-cli-child-body <&0 &' in script
        assert '"$_supervisor_script" --ai-cli-child-body &' not in script
        assert "exit 78" in script
        assert f'exec "{shell}" "$_script_stable_path"' not in script

    def test_get_engine_script_includes_set_environment_after_first_run(self):
        script = get_engine_script("c", "session-tst-1", "c-session-tst-1", "c-session-", "session")
        assert "tmux set-environment" in script
        assert "AI_SESSION_STARTED 1" in script


@pytest.mark.usefixtures("tmux_available")
class TestCliSessionStablePath:
    """Session script is written to a stable, deterministic path on every launch/re-attach."""

    def _run_cli(self, tmp_path, run_returncode_map):
        """Run `ai c 1` with subprocess.run returning codes per command keyword."""

        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list):
                if "--git-common-dir" in cmd:
                    return MagicMock(returncode=1, stdout="", stderr="")
                if cmd[0] == "git":
                    return MagicMock(returncode=0, stdout="", stderr="")
                for key, code in run_returncode_map.items():
                    if key in cmd:
                        stdout = "$42\n" if key == "new-session" and code == 0 else ""
                        return MagicMock(returncode=code, stdout=stdout, stderr="")
            return MagicMock(returncode=1, stdout="", stderr="")

        with patch("sys.argv", ["ai", "c", "1"]):
            with patch("ai_cli.config.load_config", return_value={}):
                with patch("ai_cli.session.get_project_prefix", return_value="session"):
                    with patch("ai_cli.main.trigger_background_update"):
                        with patch("ai_cli.session.cleanup_stale_sessions"):
                            with patch(
                                "ai_cli.main._resolve_session_identity",
                                return_value=("c-session-tst-1", "session-tst-1"),
                            ):
                                with patch(
                                    "ai_cli.session.create_worktree",
                                    return_value=_successful_worktree(tmp_path, "session-tst-1"),
                                ):
                                    with patch("ai_cli.session_script.get_engine_script", return_value="# script"):
                                        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
                                            with patch("subprocess.run", side_effect=fake_run):
                                                with patch(
                                                    "ai_cli.main._tmux_ownership.capture_tmux_session_identity",
                                                    return_value=TmuxSessionIdentity(
                                                        "$42", "c-session-tst-1", "test-generation"
                                                    ),
                                                ):
                                                    with patch("os.execvp", side_effect=SystemExit(0)):
                                                        with pytest.raises(SystemExit):
                                                            cli()

    def test_when_new_session_then_script_written_to_stable_path(self, tmp_path):
        # has-session → 1 (no session), new-session → 0 (success)
        self._run_cli(
            tmp_path,
            {"has-session": 1, "new-session": 0, "set-window-option": 0, "set-option": 0},
        )
        script_path = tmp_path / "sessions" / "c-session-tst-1.sh"
        assert script_path.exists()
        assert "# script" in script_path.read_text()

    def test_when_existing_session_then_script_written_to_stable_path(self, tmp_path):
        # has-session → 0 (session exists)
        self._run_cli(tmp_path, {"has-session": 0})
        script_path = tmp_path / "sessions" / "c-session-tst-1.sh"
        assert script_path.exists()
        assert "# script" in script_path.read_text()

    def test_stable_path_uses_session_id_as_filename(self, tmp_path):
        self._run_cli(tmp_path, {"has-session": 0})
        # File must be named after the tmux session id, not a random tempfile name
        sessions_dir = tmp_path / "sessions"
        assert sessions_dir.is_dir()
        files = list(sessions_dir.iterdir())
        assert len(files) == 1
        assert files[0].name == "c-session-tst-1.sh"


class TestGetEngineScriptSelfUpdate:
    def test_engine_script_embeds_template_version(self):
        script = get_engine_script("c", "c-session-1", "c-session-1", "c", "myapp")
        assert "_template_version=" in script

    def test_engine_script_contains_version_check_no_exec(self):
        script = get_engine_script("c", "c-session-1", "c-session-1", "c", "myapp")
        assert "ai internal get-version" in script
        assert "_current_ver" in script
        assert "exec ai" not in script


class TestEngineScriptProjectName:
    def test_get_engine_script_when_project_name_set_then_included_in_template(self):
        script = get_engine_script(
            "c", "session-1", "c-session-1", "c-session-", "session", project_name="ai-cli-utils"
        )
        assert f"project_name={shlex.quote('ai-cli-utils')}" in script

    def test_get_engine_script_exit_trap_cleans_session_metadata(self):
        script = get_engine_script("c", "session-1", "c-session-1", "c-session-", "session", project_name="app")
        assert "session-meta-$tmux_session.json" in script

    def test_given_supervisor_clean_exit_when_generating_script_then_opaque_generation_fence_controls_kill(self):
        """A renamed supervisor must not kill a replacement that inherits its old name."""
        script = get_engine_script("c", "session-1", "c-session-1", "c-session-", "session")

        assert "tmux display-message -p '#{session_id}'" in script
        assert "tmux display-message -p -t \"$tmux_session\" '#{session_id}'" not in script
        assert 'tmux if-shell -F -t "$_supervisor_tmux_session_id"' in script
        assert "kill-session -t '$_supervisor_tmux_session_id'" in script
        assert 'tmux kill-session -t "$tmux_session"' not in script

    def test_get_engine_script_when_generated_then_has_no_handoff_integration(self):
        script = get_engine_script("c", "session-1", "c-session-1", "c-session-", "session", project_name="app")
        assert "handoff" not in script


# --- Deploy / update ---


def _popen_from_run(fake_run):
    import io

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


class TestDeploy:
    def test_deploy_bumps_post_version_and_installs(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "ai-cli-utils"\nversion = "0.1.1"\n')
        all_cmds = []

        def fake_run(cmd, **kwargs):
            all_cmds.append(cmd)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "deploy"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        assert pyproject.read_text() == '[project]\nname = "ai-cli-utils"\nversion = "0.1.1"\n'
        uv_cmd = next(
            (c for c in all_cmds if c and Path(c[0]).stem == "uv" and "--force" in c and "--reinstall" not in c),
            None,
        )
        assert uv_cmd is not None

    def test_deploy_strips_existing_post_before_bumping(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.1.post20260101000000"\n')

        def fake_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "deploy"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
            patch("builtins.print") as mock_print,
        ):
            with pytest.raises(SystemExit):
                cli()

        output = " ".join(str(c) for c in mock_print.call_args_list)
        assert "0.1.1.post20260101000000.post" not in output

    def test_deploy_when_no_pyproject_then_exits_with_error(self, tmp_path):
        with (
            patch("sys.argv", ["ai", "deploy"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 1

    def test_deploy_uses_package_location_when_no_config(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "ai-cli-utils"\nversion = "0.2.0"\n')

        def fake_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "deploy"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main._find_aicli_project_path", return_value=tmp_path),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

    def test_deploy_exits_when_source_not_found(self, tmp_path, capsys):
        with (
            patch("sys.argv", ["ai", "deploy"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.main._find_aicli_project_path", return_value=None),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 1
        assert "could not locate" in capsys.readouterr().err

    def test_deploy_always_pulls_before_install(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
            patch.dict("os.environ", {"AI_HOST": "hetzner"}),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        cmds = [" ".join(c) for c in calls]
        pull_idx = next((i for i, c in enumerate(cmds) if "git" in c and "pull" in c), None)
        uv_idx = next((i for i, c in enumerate(cmds) if "uv" in c and "tool" in c and "install" in c), None)
        assert pull_idx is not None, "git pull not called"
        assert uv_idx is not None, "uv install not called"
        assert pull_idx < uv_idx, "git pull must run before uv install"

    def test_deploy_pull_uses_autostash_and_restores_pyproject_first(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        # Match on argv tokens, not on a joined string: tmp_path names contain
        # this test's own name, so a substring search for "pull" also matches
        # unrelated `git` calls whose only "pull" is inside the repo path.
        checkout_idx = next((i for i, c in enumerate(calls) if "checkout" in c and "pyproject.toml" in c), None)
        pull_idx = next((i for i, c in enumerate(calls) if c[:1] == ["git"] and "pull" in c), None)
        assert checkout_idx is not None, "git checkout -- pyproject.toml not called"
        assert pull_idx is not None, "git pull not called"
        assert checkout_idx < pull_idx, "checkout must run before pull"
        assert "--autostash" in calls[pull_idx], "pull must use --autostash"

    def test_deploy_when_cache_on_other_filesystem_then_uv_install_gets_link_mode_copy(self, tmp_path):
        """The detection must actually reach uv's argv — a correct helper wired up
        wrong still leaves the warning on screen, which is the whole defect."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
            patch("ai_cli.main._should_use_uv_link_mode_copy", return_value=True),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        install = next((c for c in calls if "tool" in c and "install" in c), None)
        assert install is not None, "uv tool install not called"
        assert "--link-mode=copy" in install, f"--link-mode=copy missing from {install}"

    def test_deploy_when_cache_on_same_filesystem_then_uv_install_omits_link_mode(self, tmp_path):
        """The fast path must be preserved: no flag when both dirs share a filesystem."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
            patch("ai_cli.main._should_use_uv_link_mode_copy", return_value=False),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        install = next((c for c in calls if "tool" in c and "install" in c), None)
        assert install is not None, "uv tool install not called"
        assert not any(a.startswith("--link-mode") for a in install), f"unexpected --link-mode in {install}"

    def test_deploy_when_autostash_pop_conflicts_then_aborts_instead_of_installing(self, tmp_path, capsys):
        """The autostash-pop-conflict shape, end to end through the real `ai update` path against
        real git. The pull exits 0 while its autostash pop conflicts; `ai update`
        must refuse rather than install from the half-applied checkout.

        Deliberately NOT mocked: the defect IS git's exit code, so a fake
        subprocess would only replay whatever the fake was told to return and
        would pass against the broken code too.
        """

        def git(repo, *args):
            return subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                check=False,
            )

        remote = tmp_path / "remote"
        remote.mkdir()
        git(remote, "init", "-q", "-b", "main")
        (remote / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.0"\n')
        (remote / "shared.txt").write_text("line1\n")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "init")

        project = tmp_path / "project"
        subprocess.run(["git", "clone", "-q", str(remote), str(project)], check=True)
        (project / "shared.txt").write_text("local-change\n")  # uncommitted
        (remote / "shared.txt").write_text("remote-change\n")
        git(remote, "commit", "-q", "-am", "remote edits same line")

        uv_called = []
        real_run = subprocess.run

        def guarded_run(cmd, **kwargs):
            # Let real git through; intercept only the install so the test never
            # mutates the developer's toolchain.
            if cmd and Path(cmd[0]).stem == "uv":
                uv_called.append(list(cmd))
                return MagicMock(returncode=0, stdout="")
            return real_run(cmd, **kwargs)

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(project)}}),
            patch("subprocess.run", side_effect=guarded_run),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()

        assert exc.value.code == 1
        assert not uv_called, "must not install from a checkout whose index carries conflict stages"
        assert "conflicted index" in capsys.readouterr().err
        # And the repo really was left in the defect's state, not merely asserted to be.
        assert git(project, "ls-files", "--unmerged").stdout.strip()

    def test_deploy_when_branch_has_no_upstream_then_pulls_origin_explicitly(self, tmp_path):
        """A source tree parked on an unpushed feature branch must still update.

        A bare ``git pull --rebase`` there aborts with "There is no tracking
        information for the current branch", and because the result was never
        inspected the update reinstalled the unchanged tree while reporting a
        successful version bump.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            joined = " ".join(cmd)
            if "@{u}" in joined:
                return MagicMock(returncode=128, stdout="", stderr="fatal: no upstream configured")
            if "--abbrev-ref HEAD" in joined:
                return MagicMock(returncode=0, stdout="fix/some-branch\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        pull = next((c for c in calls if "pull" in c), None)
        assert pull is not None, "git pull not called"
        assert pull[-2:] == ["origin", "fix/some-branch"], f"pull must name the remote and branch, got {pull!r}"
        assert "--autostash" in pull

    def test_deploy_when_pull_fails_then_warns_with_git_reason_and_still_installs(self, tmp_path, capsys):
        """A failed pull must be surfaced, not swallowed, and must not block install."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')

        def fake_run(cmd, **kwargs):
            joined = " ".join(cmd)
            if "@{u}" in joined:
                return MagicMock(returncode=0, stdout="origin/main\n", stderr="")
            if "pull" in cmd:
                return MagicMock(returncode=1, stdout="", stderr="fatal: could not read from remote repository")
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0, "a failed pull must not abort the install"

        err = capsys.readouterr().err
        assert "installing the current checkout" in err
        assert "could not read from remote repository" in err, f"git's reason must be shown; got {err!r}"

    def test_deploy_when_detached_head_then_pulls_without_guessing_a_branch(self, tmp_path):
        """In a detached HEAD there is no branch to name, so add no explicit refspec.

        Guessing one would pull the wrong branch. git's own "You are not currently on a
        branch" handling applies instead.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            joined = " ".join(cmd)
            if "@{u}" in joined:
                return MagicMock(returncode=128, stdout="", stderr="fatal: no upstream configured")
            if "--abbrev-ref HEAD" in joined:
                return MagicMock(returncode=0, stdout="HEAD\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        pull = next((c for c in calls if "pull" in c), None)
        assert pull is not None, "git pull not called"
        assert "origin" not in pull, f"must not name a branch in detached HEAD, got {pull!r}"

    def test_deploy_when_conflict_markers_in_source_then_aborts(self, tmp_path, capsys):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        src_dir = tmp_path / "src" / "ai_cli"
        src_dir.mkdir(parents=True)
        conflicted = src_dir / "main.py"
        conflicted.write_text(
            "def foo():\n    pass\n<<<<<<< Updated upstream\n    x = 1\n=======\n    x = 2\n>>>>>>> Stashed changes\n"
        )
        uv_called = []

        def fake_run(cmd, **kwargs):
            if cmd and Path(cmd[0]).stem == "uv" and "tool" in cmd:
                uv_called.append(cmd)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 1
        assert not uv_called, "uv install must not run when conflict markers are present"
        captured = capsys.readouterr()
        assert "conflict markers" in captured.err
        assert str(Path("src") / "ai_cli" / "main.py") in captured.err

    def test_deploy_when_source_contains_conflict_string_literal_then_proceeds(self, tmp_path):
        """Guard must not false-positive on string literals containing conflict marker text."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        src_dir = tmp_path / "src" / "ai_cli"
        src_dir.mkdir(parents=True)
        clean = src_dir / "main.py"
        clean.write_text('def check(text):\n    if "<<<<<<< " in text or ">>>>>>> " in text:\n        pass\n')
        uv_called = []

        def fake_run(cmd, **kwargs):
            if cmd and Path(cmd[0]).stem == "uv" and "tool" in cmd:
                uv_called.append(cmd)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 0
        assert uv_called, "uv install should run when no actual conflict markers are present"

    def test_deploy_installs_into_extra_venvs_when_configured(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        extra_venv = tmp_path / "my-tool" / ".venv"
        extra_venv.mkdir(parents=True)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch(
                "ai_cli.config.load_config",
                return_value={
                    "deploy": {"project_path": str(tmp_path)},
                    "update": {"extra_venvs": [str(extra_venv)]},
                },
            ),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        cmds = [" ".join(c) for c in calls]
        assert any("pip" in c and "install" in c for c in cmds), "extra venv install not called"

    def test_deploy_skips_extra_venvs_when_path_missing(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch(
                "ai_cli.config.load_config",
                return_value={
                    "deploy": {"project_path": str(tmp_path)},
                    "update": {"extra_venvs": [str(tmp_path / "nonexistent" / ".venv")]},
                },
            ),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        cmds = [" ".join(c) for c in calls]
        assert not any("pip" in c and "install" in c for c in cmds), "should not call pip for missing venv"


# --- trigger_background_update ---


class TestTriggerBackgroundUpdate:
    def test_trigger_update_when_stale_then_runs_upgrade(self, tmp_path):
        state_file = tmp_path / "update_check.json"
        state_file.write_text(json.dumps({"last_checked": 0}))

        # uv is resolved absolutely (shutil.which), so pin the lookup rather than
        # assuming the ambient PATH resolves it to a bare "uv".
        uv_path = "/usr/local/bin/uv"
        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
            with (
                patch("shutil.which", return_value=uv_path),
                patch("subprocess.Popen") as mock_popen,
                patch(
                    "subprocess.run", return_value=MagicMock(returncode=1)
                ),  # Make _should_use_uv_link_mode_copy return False
            ):
                trigger_background_update()
        mock_popen.assert_called_once()
        # uv is invoked by resolved absolute path, so assert the whole argv rather
        # than membership of the bare name (which is no longer a list element).
        assert mock_popen.call_args[0][0] == [uv_path, "tool", "upgrade", "ai-cli-utils"]

    def test_trigger_update_when_recent_then_skips(self, tmp_path):
        state_file = tmp_path / "update_check.json"
        state_file.write_text(json.dumps({"last_checked": time.time()}))

        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
            with patch("subprocess.Popen") as mock_popen:
                trigger_background_update()
        mock_popen.assert_not_called()

    def test_trigger_update_when_no_state_file_then_runs(self, tmp_path):
        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
            with (
                patch("subprocess.Popen") as mock_popen,
                patch(
                    "subprocess.run", return_value=MagicMock(returncode=1)
                ),  # Make _should_use_uv_link_mode_copy return False
            ):
                trigger_background_update()
        mock_popen.assert_called_once()


class TestTriggerBackgroundUpdateBadJson:
    def test_trigger_background_update_when_bad_json_in_state_then_proceeds(self, tmp_path):
        state_file = tmp_path / "update_check.json"
        state_file.write_text("not valid json {{{")

        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
            with (
                patch("subprocess.Popen") as mock_popen,
                patch(
                    "subprocess.run", return_value=MagicMock(returncode=1)
                ),  # Make _should_use_uv_link_mode_copy return False
            ):
                trigger_background_update()
        mock_popen.assert_called_once()


class TestTriggerBackgroundUpdateRecent:
    def test_trigger_background_update_when_recently_checked_then_skips(self, tmp_path):
        state_file = tmp_path / "update_check.json"
        state_file.write_text(json.dumps({"last_checked": time.time()}))

        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
            with patch("subprocess.Popen") as mock_popen:
                trigger_background_update()
        mock_popen.assert_not_called()


# --- _auto_update_if_stale ---


class TestAutoUpdateIfStale:
    def test_when_fingerprint_matches_then_skips_update(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        stamp = tmp_path / "last_install_fingerprint.txt"
        stamp.write_text(_installed_source_fingerprint(tmp_path))

        def fake_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
            patch("subprocess.run", side_effect=fake_run) as mock_run,
        ):
            _auto_update_if_stale({"deploy": {"project_path": str(tmp_path)}})

        # Not just "no update": the launch must not shell out to git either.
        assert mock_run.call_args_list == []

    def test_when_fingerprint_differs_then_runs_update(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')
        stamp = tmp_path / "last_install_fingerprint.txt"
        stamp.write_text("a" * 64)

        update_called = []

        def fake_run(cmd, **kwargs):
            if "update" in cmd:
                update_called.append(cmd)
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
            patch("subprocess.run", side_effect=fake_run),
            patch("shutil.which", return_value="/usr/bin/ai"),
        ):
            _auto_update_if_stale({"deploy": {"project_path": str(tmp_path)}})

        assert len(update_called) == 1
        assert "--force" in update_called[0]

    def test_when_no_stamp_file_then_runs_update(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')

        update_called = []

        def fake_run(cmd, **kwargs):
            if "update" in cmd:
                update_called.append(cmd)
            return MagicMock(returncode=0, stdout="abc123\n")

        with (
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
            patch("subprocess.run", side_effect=fake_run),
            patch("shutil.which", return_value="/usr/bin/ai"),
        ):
            _auto_update_if_stale({"deploy": {"project_path": str(tmp_path)}})

        assert len(update_called) == 1

    def test_when_no_pyproject_then_skips(self, tmp_path):
        with (
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
            patch("subprocess.run") as mock_run,
        ):
            _auto_update_if_stale({"deploy": {"project_path": str(tmp_path)}})

        mock_run.assert_not_called()

    def test_when_pyproject_has_no_version_field_then_exits_1(self, tmp_path, capsys):
        """lines 2488-2489: pyproject.toml exists but has no version = "..." pattern."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "ai-cli-utils"\n')  # no version field
        with (
            patch("sys.argv", ["ai", "deploy"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="")),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 1
        assert "could not find version" in capsys.readouterr().err

    def test_when_force_flag_then_adds_reinstall_to_uv_cmd(self, tmp_path):
        """line 2498: --force flag → --reinstall appended to uv install command."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.1"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "deploy", "--force"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 0
        assert any("--reinstall" in c for c in calls if isinstance(c, list))

    def test_when_force_and_extra_venvs_then_adds_force_reinstall_to_pip(self, tmp_path):
        """line 2511: --force + extra_venvs → --force-reinstall in pip install command."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.1"\n')
        extra_venv = tmp_path / "my-tool" / ".venv"
        extra_venv.mkdir(parents=True)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return MagicMock(returncode=0, stdout="")

        config = {
            "deploy": {"project_path": str(tmp_path)},
            "update": {"extra_venvs": [str(extra_venv)]},
        }
        with (
            patch("sys.argv", ["ai", "deploy", "--force"]),
            patch("ai_cli.config.load_config", return_value=config),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 0
        assert any("pip" in c and "--force-reinstall" in c for c in calls if isinstance(c, list))

    def test_deploy_writes_commit_hash_stamp_on_success(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nversion = "0.1.0"\n')

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["git", "rev-parse"]:
                return MagicMock(returncode=0, stdout="deadbeef\n")
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "update"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0

        stamp = tmp_path / "last_update_commit.txt"
        assert stamp.exists()
        assert stamp.read_text().strip() == "deadbeef"


# --- Tunnel tests ---

_TUNNEL_CONFIG = {"remote": {"host": "192.0.2.1", "user": "user"}}


class TestTunnel:
    @pytest.fixture(autouse=True)
    def _managed_process_state_writer(self):
        def write_identity(path, pid, port):
            path.write_text(json.dumps({"pid": pid, "port": port}))
            return True

        with patch("ai_cli.tunnel._write_process_identity", side_effect=write_identity):
            yield

    def test_cmd_tunnel_start_when_default_then_launches_forward_tunnel(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("shutil.which", return_value="/usr/bin/autossh"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            _cmd_tunnel_start(9222, 9222, config=_TUNNEL_CONFIG)
        args = mock_popen.call_args[0][0]
        assert "-L" in args
        assert "-R" not in args
        assert "9222:localhost:9222" in args
        assert json.loads((tmp_path / "tunnel-9222.pid").read_text()) == {"pid": 12345, "port": 9222}

    def test_cmd_tunnel_start_when_reverse_flag_then_uses_dash_R(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 99
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("shutil.which", return_value="/usr/bin/autossh"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            _cmd_tunnel_start(8080, 8080, forward=False, config=_TUNNEL_CONFIG)
        args = mock_popen.call_args[0][0]
        assert "-R" in args
        assert "-L" not in args

    def test_cmd_tunnel_start_when_already_running_then_skips(self, tmp_path):
        (tmp_path / "tunnel-9222.pid").write_text("5555")
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._registered_process", return_value=(MagicMock(pid=5555), MagicMock())),
            patch("subprocess.Popen") as mock_popen,
        ):
            _cmd_tunnel_start(9222, 9222, config=_TUNNEL_CONFIG)
        mock_popen.assert_not_called()

    def test_cmd_tunnel_start_when_stale_pid_then_starts_new(self, tmp_path):
        (tmp_path / "tunnel-9222.pid").write_text("5555")
        mock_proc = MagicMock()
        mock_proc.pid = 7777
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._pid_alive", return_value=False),
            patch("shutil.which", return_value="/usr/bin/autossh"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            _cmd_tunnel_start(9222, 9222, config=_TUNNEL_CONFIG)
        mock_popen.assert_called_once()
        assert json.loads((tmp_path / "tunnel-9222.pid").read_text()) == {"pid": 7777, "port": 9222}

    def test_cmd_tunnel_start_suppresses_autossh_output(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("shutil.which", return_value="/usr/bin/autossh"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            _cmd_tunnel_start(4222, 4222, config=_TUNNEL_CONFIG)
        kwargs = mock_popen.call_args[1]
        assert kwargs.get("stdout") == subprocess.DEVNULL
        assert kwargs.get("stderr") == subprocess.DEVNULL

    def test_cmd_tunnel_start_when_remote_port_omitted_then_defaults_to_local_port(self, tmp_path):
        mock_proc = MagicMock()
        mock_proc.pid = 1
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("shutil.which", return_value="/usr/bin/autossh"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            _cmd_tunnel_start(5000, 5000, config=_TUNNEL_CONFIG)
        args = mock_popen.call_args[0][0]
        assert "5000:localhost:5000" in args

    def test_cmd_tunnel_start_when_autossh_missing_then_exits_1(self, tmp_path):
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("shutil.which", return_value=None),
        ):
            with pytest.raises(SystemExit) as exc:
                _cmd_tunnel_start(9222, 9222, config=_TUNNEL_CONFIG)
            assert exc.value.code == 1

    def test_cmd_tunnel_stop_when_pid_file_exists_then_terminates_and_removes(self, tmp_path):
        (tmp_path / "tunnel-9222.pid").write_text("5678")
        mock_proc = MagicMock()
        identity = MagicMock(pid=5678)
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._read_process_identity", return_value=identity),
            patch("ai_cli.tunnel._matching_process", return_value=mock_proc),
        ):
            _cmd_tunnel_stop(9222)
        mock_proc.terminate.assert_called_once()
        assert not (tmp_path / "tunnel-9222.pid").exists()

    def test_cmd_tunnel_stop_when_no_pid_file_then_silent(self, tmp_path):
        with patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path):
            _cmd_tunnel_stop(9222)

    def test_given_legacy_pid_reused_when_tunnel_stop_runs_then_live_process_survives(self, tmp_path, capsys):
        with owned_sleeper() as sibling:
            (tmp_path / "tunnel-9222.pid").write_text(str(sibling.pid))
            with patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path):
                _cmd_tunnel_stop(9222)

            assert sibling.poll() is None
            assert not (tmp_path / "tunnel-9222.pid").exists()
            assert "no process was stopped" in capsys.readouterr().out

    def test_given_command_identity_mismatch_when_tunnel_stop_runs_then_live_process_survives(self, tmp_path):
        with owned_sleeper() as sibling:
            live = psutil.Process(sibling.pid)
            (tmp_path / "tunnel-9222.pid").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "pid": sibling.pid,
                        "create_time": live.create_time(),
                        "executable": live.exe(),
                        "command": ["unrelated-command"],
                        "port": 9222,
                    }
                )
            )
            with patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path):
                _cmd_tunnel_stop(9222)

            assert sibling.poll() is None

    def test_cmd_tunnel_status_lists_active_tunnels(self, tmp_path, capsys):
        (tmp_path / "tunnel-9222.pid").write_text("4242")
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._registered_process", return_value=(MagicMock(pid=4242), MagicMock())),
        ):
            _cmd_tunnel_status()
        out = capsys.readouterr().out
        assert "9222" in out
        assert "4242" in out
        assert "alive" in out

    def test_cli_tunnel_start_dispatches(self, tmp_path):
        with (
            patch("sys.argv", ["ai", "tunnel", "start", "9222"]),
            patch("ai_cli.tunnel._cmd_tunnel_start") as mock_start,
            patch("ai_cli.config.load_config", return_value=_TUNNEL_CONFIG),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 0
        mock_start.assert_called_once_with(9222, 9222, forward=False, config=_TUNNEL_CONFIG)

    def test_ensure_nats_tunnel_when_tunnel_port_configured_then_starts_tunnel(self, tmp_path):
        cfg = {**_TUNNEL_CONFIG, "messaging": {"tunnel_port": 4222}}
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("shutil.which", return_value="/usr/bin/autossh"),
            patch("subprocess.Popen", return_value=MagicMock(pid=999)) as mock_popen,
        ):
            _ensure_nats_tunnel(cfg)
        mock_popen.assert_called_once()

    def test_ensure_nats_tunnel_when_no_tunnel_port_then_skips(self, tmp_path):
        with patch("subprocess.Popen") as mock_popen:
            _ensure_nats_tunnel({"messaging": {}})
        mock_popen.assert_not_called()

    def test_ensure_nats_tunnel_when_already_running_then_skips(self, tmp_path):
        (tmp_path / "tunnel-4222.pid").write_text("9999")
        cfg = {**_TUNNEL_CONFIG, "messaging": {"tunnel_port": 4222}}
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.tunnel._registered_process", return_value=(MagicMock(pid=9999), MagicMock())),
            patch("subprocess.Popen") as mock_popen,
        ):
            _ensure_nats_tunnel(cfg)
        mock_popen.assert_not_called()

    def test_cli_tunnel_missing_args_exits_1(self):
        with (
            patch("sys.argv", ["ai", "tunnel", "start"]),
            patch("ai_cli.config.load_config", return_value=_TUNNEL_CONFIG),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
            assert exc.value.code == 1


def _argv_unreadable_for(pid):
    """psutil on macOS can raise SystemError reading another process's argv (sysctl KERN_PROCARGS2)."""
    read = psutil.Process.cmdline

    def cmdline(process):
        if process.pid == pid:
            raise SystemError("sysctl(KERN_PROCARGS2) failed")
        return read(process)

    return patch.object(psutil.Process, "cmdline", cmdline)


def test_given_recorded_tunnel_whose_argv_read_raises_systemerror_when_tunnel_stop_runs_then_process_survives(
    tmp_path, capsys
):
    with owned_sleeper() as sibling:
        live = psutil.Process(sibling.pid)
        (tmp_path / "tunnel-9222.pid").write_text(
            json.dumps(
                {
                    "version": 1,
                    "pid": sibling.pid,
                    "create_time": live.create_time(),
                    "executable": live.exe(),
                    "command": live.cmdline(),
                    "port": 9222,
                }
            )
        )
        with patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path), _argv_unreadable_for(sibling.pid):
            _cmd_tunnel_stop(9222)

        assert sibling.poll() is None
        assert not (tmp_path / "tunnel-9222.pid").exists()
        assert "no process was stopped" in capsys.readouterr().out


def test_given_new_tunnel_whose_argv_read_raises_systemerror_when_tunnel_start_runs_then_tunnel_is_stopped(tmp_path):
    with owned_sleeper() as sibling:
        started = MagicMock(pid=sibling.pid)
        with (
            patch("ai_cli.tunnel.get_xdg_state_home", return_value=tmp_path),
            patch("shutil.which", return_value="/usr/bin/autossh"),
            patch("subprocess.Popen", return_value=started),
            _argv_unreadable_for(sibling.pid),
        ):
            with pytest.raises(SystemExit) as exc:
                _cmd_tunnel_start(9222, 9222, config=_TUNNEL_CONFIG)
        assert exc.value.code == 1
        started.terminate.assert_called_once()
        assert not (tmp_path / "tunnel-9222.pid").exists()


# --- Local -p chdir ---


@pytest.mark.usefixtures("tmux_available")
class TestLocalProjectChdir:
    @pytest.fixture(autouse=True)
    def _agy_ready(self, monkeypatch):
        real_which = shutil.which
        monkeypatch.setattr("ai_cli.agy_session.subscription_refusal", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            "shutil.which", lambda name, *a, **kw: "/usr/bin/agy" if name == "agy" else real_which(name, *a, **kw)
        )

    def test_when_local_project_flag_then_chdirs_to_project_dir(self, tmp_path):
        project_dir = tmp_path / "projects" / "myproject"
        project_dir.mkdir(parents=True)
        with (
            patch("sys.argv", ["ai", "g", "1", "-p", "myproject"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.config._find_project_dir", return_value=project_dir),
            patch("ai_cli.config.resolve_project_prefix_by_name", return_value="myproject"),
            patch("ai_cli.config.validate_registry_completeness", return_value=True),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.config.get_current_project_name", return_value="myproject"),
            patch(
                "ai_cli.main._resolve_session_identity",
                return_value=("g-pytest-leak-guard-myproject-1", "pytest-leak-guard-myproject-1"),
            ),
            patch(
                "ai_cli.session.create_worktree",
                return_value=_successful_worktree(tmp_path, "pytest-leak-guard-myproject-1"),
            ),
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
            patch("os.execvp", side_effect=SystemExit(0)),
            patch("os.chdir") as mock_chdir,
        ):
            with pytest.raises(SystemExit):
                cli()
        mock_chdir.assert_called_with(project_dir)

    def test_when_no_project_flag_then_no_chdir(self, tmp_path):
        with (
            patch("sys.argv", ["ai", "g", "1"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.session.get_project_prefix", return_value="session"),
            patch("ai_cli.config.validate_registry_completeness", return_value=True),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.config.get_current_project_name", return_value="session"),
            patch(
                "ai_cli.main._resolve_session_identity",
                return_value=("g-pytest-leak-guard-session-tst-1", "pytest-leak-guard-session-tst-1"),
            ),
            patch(
                "ai_cli.session.create_worktree",
                return_value=_successful_worktree(tmp_path, "pytest-leak-guard-session-tst-1"),
            ),
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
            patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
            patch("ai_cli.session.detect_repo_root", return_value=None),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
            patch("os.execvp", side_effect=SystemExit(0)),
            patch("os.chdir") as mock_chdir,
        ):
            with pytest.raises(SystemExit):
                cli()
        mock_chdir.assert_not_called()

    def test_given_unregistered_local_project_when_project_flag_then_exits_with_registration_remedy(
        self, tmp_path, capsys
    ):
        project_dir = tmp_path / "projects" / "myapp-mobile"
        project_dir.mkdir(parents=True)

        with (
            patch("sys.argv", ["ai", "c", "1", "-p", "myapp-mobile"]),
            patch("ai_cli.config.load_config", return_value={"session": {"use_tmux": False}}),
            patch("ai_cli.config.get_project_aliases", return_value={}),
            patch("ai_cli.config._find_project_dir", return_value=project_dir),
            patch("ai_cli.main.trigger_background_update"),
            patch("ai_cli.main._auto_update_if_stale"),
            patch("os.chdir") as mock_chdir,
        ):
            with pytest.raises(SystemExit) as exc_info:
                cli()
        assert exc_info.value.code == 1
        assert f"ai register -p {project_dir} -x PREFIX" in capsys.readouterr().err
        mock_chdir.assert_not_called()


def _run_uv_retrying_one_abort(command: list[str], env: dict[str, str]) -> None:
    """Run one ``uv`` command; on a SIGABRT, record uv's own words and retry once.

    Under a parallel full run, ``uv pip install -e`` died once with SIGABRT and then passed
    5/5 alone. The cause is not known, so the abort text is kept as a warning rather than
    lost, and any other failure fails the test with uv's stderr instead of a bare exit code.
    """
    for attempt in (1, 2):
        result = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        if result.returncode == 0:
            return
        if result.returncode == -signal.SIGABRT and attempt == 1:
            warnings.warn(f"uv aborted (SIGABRT), retrying once: {result.stderr[-2000:]}", stacklevel=2)
            continue
        pytest.fail(f"{command[:3]} exited {result.returncode}: {result.stderr[-2000:]}")


class TestSelfUpdatePreservesEditableInstall:
    """Self-update must not convert an editable tool install into a copied one.

    A plain install silently drops the editable marker, and the fleet installer
    reads a missing marker as damage to repair with
    ``uv tool install --force --editable`` — which deletes and rebuilds the whole
    tool environment, taking ``~/.local/bin/ai`` with it. So the two owners
    alternate forever and every install-side repair is a window in which a fresh
    shell gets ``bash: ai: command not found``.

    Measured on a managed notebook host 2026-08-21: the live environment was editable
    (``uv-receipt.toml`` recorded ``editable = <repo>``) immediately after an
    installer run, having been a copied snapshot before it.
    """

    @staticmethod
    def _tool_venv(root, *, marker: bool, receipt: str | None) -> Path:
        venv = root / "tool-venv"
        site = venv / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True)
        if marker:
            (site / "_editable_impl_ai_cli_utils.pth").write_text("/src", encoding="utf-8")
        if receipt is not None:
            (venv / "uv-receipt.toml").write_text(receipt, encoding="utf-8")
        return venv

    # --- the predicate ----------------------------------------------------

    def test_given_editable_marker_when_checked_then_reports_editable(self, tmp_path):
        venv = self._tool_venv(tmp_path, marker=True, receipt=None)
        assert _install_is_editable(venv) is True

    def test_given_copied_install_when_checked_then_reports_not_editable(self, tmp_path):
        """Positive control: without this, the marker test above proves nothing."""
        venv = self._tool_venv(tmp_path, marker=False, receipt='[tool]\nrequirements = [{ name = "x" }]\n')
        assert _install_is_editable(venv) is False

    def test_given_receipt_records_editable_but_marker_gone_when_checked_then_reports_editable(self, tmp_path):
        """The state a previous plain self-update leaves behind, and must heal.

        ``uv pip install`` does not rewrite ``uv-receipt.toml``, so the receipt
        still records the original editable intent after the marker is clobbered.
        """
        venv = self._tool_venv(
            tmp_path, marker=False, receipt='[tool]\nrequirements = [{ name = "x", editable = "/src" }]\n'
        )
        assert _install_is_editable(venv) is True

    def test_given_no_receipt_and_no_marker_when_checked_then_reports_not_editable(self, tmp_path):
        venv = self._tool_venv(tmp_path, marker=False, receipt=None)
        assert _install_is_editable(venv) is False

    # --- the command the updater actually builds ---------------------------

    @staticmethod
    def _run_update(tmp_path, venv):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "ai-cli-utils"\nversion = "0.1.1"\n')
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout="")

        with (
            patch("sys.argv", ["ai", "deploy"]),
            patch("ai_cli.config.load_config", return_value={"deploy": {"project_path": str(tmp_path)}}),
            patch("ai_cli.main._running_uv_tool_venv", return_value=venv),
            patch("ai_cli.main._should_use_uv_link_mode_copy", return_value=False),
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=_popen_from_run(fake_run)),
        ):
            with pytest.raises(SystemExit):
                cli()
        for cmd in calls:
            if cmd and Path(cmd[0]).stem == "uv" and "pip" in cmd:
                return cmd
        return None

    def test_given_editable_install_when_self_update_runs_then_command_keeps_editable(self, tmp_path):
        venv = self._tool_venv(tmp_path, marker=True, receipt=None)

        cmd = self._run_update(tmp_path, venv)

        assert cmd is not None, "no uv pip install command was issued"
        assert "-e" in cmd
        # -e must precede the target, or uv reads the path as a plain requirement.
        assert cmd.index("-e") < cmd.index(str(tmp_path))

    def test_given_editable_install_when_self_update_runs_then_confirms_preservation(self, tmp_path, capsys):
        venv = self._tool_venv(tmp_path, marker=True, receipt=None)

        self._run_update(tmp_path, venv)

        assert "Preserving editable install" in capsys.readouterr().out

    def test_given_copied_install_when_self_update_runs_then_command_omits_editable(self, tmp_path):
        """Positive control for the test above: the flag is conditional, not constant."""
        venv = self._tool_venv(tmp_path, marker=False, receipt=None)

        cmd = self._run_update(tmp_path, venv)

        assert cmd is not None, "no uv pip install command was issued"
        assert "-e" not in cmd

    # --- the real uv behaviour the whole fix rests on ---------------------

    @pytest.mark.unconstrained_memory
    def test_given_editable_venv_when_plain_install_runs_then_marker_is_destroyed(self, tmp_path):
        """The mechanism itself, against real uv — not a mock of it.

        Everything above asserts we pass ``-e``. This asserts WHY that matters:
        a plain install over an editable one really does remove the marker the
        fleet installer looks for. If uv ever stopped doing this, the fix would
        be unnecessary and this test is how we would find out.

        ``unconstrained_memory`` because this launches a REAL external binary, the
        same reason ``TestCdpStartRealChromeBoundary`` carries it. ``RLIMIT_AS`` is
        inherited by children, so uv runs inside whatever is left of the worker's
        2 GiB address-space ceiling — and uv is a Rust binary that reserves a large
        virtual mapping, so when that remainder is too small its allocator aborts and
        uv dies with SIGABRT rather than failing cleanly. The remainder depends on how
        much address space the worker already holds, which depends on which tests
        xdist happened to give it, so this was latent: adding six unrelated tests
        elsewhere in the suite reshuffled the distribution and turned it red with no
        change to this code path. The guard exists to bound a runaway *pytest*
        process; the memory of a subprocess it shells out to was never its target.
        """
        uv = shutil.which("uv")
        if uv is None:
            pytest.skip("uv is not on PATH")

        pkg = tmp_path / "pkg"
        (pkg / "src" / "probepkg").mkdir(parents=True)
        (pkg / "src" / "probepkg" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
        (pkg / "pyproject.toml").write_text(
            '[project]\nname = "probepkg"\nversion = "0.1.0"\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
            '[tool.hatch.build.targets.wheel]\npackages = ["src/probepkg"]\n',
            encoding="utf-8",
        )
        venv = tmp_path / "venv"
        uv_env = _uv_test_environment(tmp_path)
        subprocess.run([uv, "venv", str(venv), "-q"], check=True, capture_output=True, env=uv_env)
        python = _venv_python(venv)

        def markers():
            return sorted(
                {
                    marker.name
                    for pattern in (
                        "lib/python*/site-packages/*editable*",
                        "Lib/site-packages/*editable*",
                    )
                    for marker in venv.glob(pattern)
                }
            )

        subprocess.run(
            [uv, "pip", "install", "--python", str(python), "-e", str(pkg)],
            check=True,
            capture_output=True,
            env=uv_env,
        )
        assert markers(), "editable install left no marker — fixture is wrong"

        subprocess.run(
            [uv, "pip", "install", "--python", str(python), str(pkg)],
            check=True,
            capture_output=True,
            env=uv_env,
        )

        assert markers() == [], "a plain install no longer clobbers the editable marker"

    @pytest.mark.unconstrained_memory
    def test_given_editable_venv_when_editable_install_repeats_then_marker_survives(self, tmp_path):
        """Pairs with the test above: ``-e`` is what keeps the marker alive."""
        uv = shutil.which("uv")
        if uv is None:
            pytest.skip("uv is not on PATH")

        pkg = tmp_path / "pkg"
        (pkg / "src" / "probepkg").mkdir(parents=True)
        (pkg / "src" / "probepkg" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
        (pkg / "pyproject.toml").write_text(
            '[project]\nname = "probepkg"\nversion = "0.1.0"\n'
            '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
            '[tool.hatch.build.targets.wheel]\npackages = ["src/probepkg"]\n',
            encoding="utf-8",
        )
        venv = tmp_path / "venv"
        uv_env = _uv_test_environment(tmp_path)
        subprocess.run([uv, "venv", str(venv), "-q"], check=True, capture_output=True, env=uv_env)
        python = _venv_python(venv)

        for _ in range(2):
            _run_uv_retrying_one_abort([uv, "pip", "install", "--python", str(python), "-e", str(pkg)], uv_env)

        markers = {
            marker.name
            for pattern in (
                "lib/python*/site-packages/*editable*",
                "Lib/site-packages/*editable*",
            )
            for marker in venv.glob(pattern)
        }
        assert sorted(markers)


class TestTmuxEnvForwardingNormalisesXdgStateHome:
    """A tmux pane must never receive an EMPTY ``XDG_STATE_HOME``.

    Claude Code resolves its state base as ``XDG_STATE_HOME ?? <home>/.local/state``.
    JavaScript's ``??`` falls back only on null/undefined, so an empty string
    survives and ``join("", "claude", "locks")`` stays RELATIVE — CC then writes
    its install lock under whatever directory the process is standing in. One such
    lock was swept into git and shipped to every clone of this public package,
    carrying its machine's absolute home path, and afterwards ``git pull`` refused
    to overwrite the untracked copy.

    The variable still has to be forwarded unconditionally, because that is what
    clears a stale value inherited from a pre-existing tmux server. So the fix is
    normalisation, not omission, and these tests pin both halves.
    """

    @staticmethod
    def _value_of(flags: list[str], var: str) -> str | None:
        for index, item in enumerate(flags):
            if item == "-e" and flags[index + 1].startswith(f"{var}="):
                return flags[index + 1].split("=", 1)[1]
        return None

    def test_given_an_empty_xdg_state_home_when_flags_are_built_then_an_absolute_default_is_forwarded(self):
        """The regression itself: empty in, absolute out — never ``XDG_STATE_HOME=``."""
        flags = build_tmux_env_flags({"XDG_STATE_HOME": "", "PATH": "/usr/bin"})

        value = self._value_of(flags, "XDG_STATE_HOME")
        assert value, "XDG_STATE_HOME must still be forwarded, so a stale server value is cleared"
        assert Path(value).is_absolute(), f"a relative base is the whole defect, got {value!r}"
        assert value == str(Path.home() / ".local" / "state")
        assert "XDG_STATE_HOME=" not in flags, "the bare empty assignment must never be emitted"

    def test_given_no_xdg_state_home_at_all_when_flags_are_built_then_an_absolute_default_is_forwarded(self):
        """Unset must behave like empty: still forwarded, still absolute."""
        flags = build_tmux_env_flags({"PATH": "/usr/bin"})

        value = self._value_of(flags, "XDG_STATE_HOME")
        assert value == str(Path.home() / ".local" / "state")

    def test_given_an_explicit_xdg_state_home_when_flags_are_built_then_it_is_forwarded_verbatim(self):
        """Negative control: a real value must not be rewritten by the normalisation.

        Without this, a fix that always substituted the default would pass the two
        tests above while silently discarding a user's configured state directory.
        """
        flags = build_tmux_env_flags({"XDG_STATE_HOME": "/custom/state", "PATH": "/usr/bin"})

        assert self._value_of(flags, "XDG_STATE_HOME") == "/custom/state"

    def test_given_other_empty_variables_when_flags_are_built_then_they_are_omitted(self):
        """Only XDG_STATE_HOME gets the always-forward treatment.

        An empty PATH is actively harmful, and the remaining variables have no
        meaningful empty value, so emptiness must still mean "do not forward".
        """
        flags = build_tmux_env_flags({"PATH": "", "LC_TERMINAL": "", "TERM_PROGRAM": ""})

        assert self._value_of(flags, "PATH") is None
        assert self._value_of(flags, "LC_TERMINAL") is None
        assert self._value_of(flags, "TERM_PROGRAM") is None
        assert self._value_of(flags, "XDG_STATE_HOME") == str(Path.home() / ".local" / "state")

    def test_given_populated_variables_when_flags_are_built_then_each_is_forwarded(self):
        """Positive control that the forwarding works at all for the other vars."""
        flags = build_tmux_env_flags(
            {"PATH": "/usr/bin", "LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "iTerm.app", "XDG_STATE_HOME": "/s"}
        )

        assert self._value_of(flags, "PATH") == "/usr/bin"
        assert self._value_of(flags, "LC_TERMINAL") == "iTerm2"
        assert self._value_of(flags, "TERM_PROGRAM") == "iTerm.app"

    def test_given_the_direnv_bypass_when_flags_are_built_then_the_pane_receives_it(self):
        """The session script approves .envrc before every agent start; the bypass must reach it.

        A tmux server started before the operator set it would otherwise hand the pane an
        environment without it, and the session script would approve or refuse anyway.
        """
        assert (
            self._value_of(build_tmux_env_flags({"PATH": "/usr/bin", "AI_CLI_SKIP_DIRENV": "1"}), "AI_CLI_SKIP_DIRENV")
            == "1"
        )
        assert self._value_of(build_tmux_env_flags({"PATH": "/usr/bin"}), "AI_CLI_SKIP_DIRENV") is None

    def test_given_a_relaunch_reason_when_flags_are_built_then_the_pane_receives_it(self):
        """The relaunch that owns a reason passes it; a running tmux server would not pass it on."""
        flags = build_tmux_env_flags({"PATH": "/usr/bin"}, launch_reason="host_reboot")

        assert self._value_of(flags, "AI_CLI_LAUNCH_REASON") == "host_reboot"

    def test_given_a_stale_reason_in_the_callers_environment_when_flags_are_built_then_the_pane_gets_none(self):
        """A shell inside a relaunched session still carries its reason; a new session must not inherit it."""
        flags = build_tmux_env_flags({"PATH": "/usr/bin", "AI_CLI_LAUNCH_REASON": "host_reboot"})

        assert self._value_of(flags, "AI_CLI_LAUNCH_REASON") == ""

    def test_given_no_relaunch_reason_when_flags_are_built_then_an_empty_one_clears_a_stale_server_value(self):
        """The first relaunch after a reboot starts the server, whose global env then holds the reason."""
        flags = build_tmux_env_flags({"PATH": "/usr/bin"})

        assert self._value_of(flags, "AI_CLI_LAUNCH_REASON") == ""
