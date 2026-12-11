"""CLI dispatch tests for main.py Click commands and internal handler edges.

Covers previously-uncovered lines in ``ai_cli.main``:
- ``refresh-template`` internal handler (316-356) + unknown action (449-450)
- ``_cli_group`` no-subcommand (1397-1398)
- ``cmd_quota_statusline_part`` / ``cmd_quota_sync`` (1554-1563)
- ``cmd_cc_usage_push`` + ``cmd_cc_usage_status`` (1629-1653)
- ``cmd_watch_vpn`` / ``cmd_ps`` (1793-1796, 1806-1808)
- ``sync repair-worktree`` / ``cleanup`` / unknown (1846-1887)
- ``cli()`` error paths (1936, 1946, 1952)
- reconnect transport JSON error (875-876)
- ``_auto_update_if_stale`` lockfile early-return + stamp-match after-lock (216-217, 221)
- ``_deploy_cc_config_files`` copy path (185-194)
- session launch positional-name promotion (1101-1102)
"""

import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from conftest import hold_file_lock, is_update_child, run_cli

import ai_cli.main
import ai_cli.self_update
from ai_cli.copier_update import CopierUpdateInspection, DeliveredUpdate
from ai_cli.main import cli, main
from ai_cli.self_update import _auto_update_if_stale, _deploy_cc_config_files, _installed_source_fingerprint


class TestCmdCopierUpdate:
    def test_given_no_inspection_output_when_invoked_then_preserves_existing_dispatch(self):
        with patch("ai_cli.copier_update.run_copier_update", return_value=0) as run_update:
            exit_code, _, _ = run_cli(["ai", "copier-update"])

        assert exit_code == 0
        run_update.assert_called_once_with(dry_run=False, project_filter=None, isolate=True, push=True)

    def test_given_inspection_output_when_invoked_then_writes_json_and_returns_inspection_exit_code(self, tmp_path):
        output = tmp_path / "inspection.json"
        inspection = CopierUpdateInspection(
            exit_code=0,
            delivered_updates=(DeliveredUpdate(tmp_path / "myproject", "a" * 40, {"message.txt": b"updated\n"}),),
        )
        with patch("ai_cli.copier_update.run_copier_update", return_value=inspection) as run_update:
            exit_code, _, _ = run_cli(["ai", "copier-update", "-i", str(output), "--no-push"])

        assert exit_code == 0
        run_update.assert_called_once_with(dry_run=False, project_filter=None, isolate=True, push=False, inspect=True)
        assert json.loads(output.read_text())["delivered_updates"][0]["changed_files"] == {
            "message.txt": {"encoding": "utf-8", "content": "updated\n"}
        }

    def test_given_inspection_output_with_push_when_invoked_then_rejects_combination(self, tmp_path):
        exit_code, _, stderr = run_cli(["ai", "copier-update", "-i", str(tmp_path / "inspection.json")])

        assert exit_code == 1
        assert "--inspect-output requires --no-push" in stderr

    def test_given_inspection_output_with_no_isolate_when_invoked_then_rejects_combination(self, tmp_path):
        exit_code, _, stderr = run_cli(
            ["ai", "copier-update", "--inspect-output", str(tmp_path / "inspection.json"), "--no-push", "--no-isolate"]
        )

        assert exit_code == 1
        assert "--inspect-output requires isolated mode" in stderr

    def test_given_every_option_when_listed_then_each_has_a_short_and_long_form(self):
        """CLI convention: no long-only flags (CLAUDE.md)."""
        import click

        from ai_cli.main import cmd_copier_update

        for param in cmd_copier_update.params:
            if not isinstance(param, click.Option):
                continue
            shorts = [o for o in param.opts if len(o) == 2 and o.startswith("-") and not o.startswith("--")]
            longs = [o for o in param.opts if o.startswith("--")]
            assert shorts and longs, f"{param.name} needs both a short and a long form, has {param.opts}"

    def test_given_short_direct_and_no_push_flags_when_invoked_then_dispatches_like_long_forms(self):
        with patch("ai_cli.copier_update.run_copier_update", return_value=0) as run_update:
            exit_code, _, _ = run_cli(["ai", "copier-update", "-n", "-N"])

        assert exit_code == 0
        run_update.assert_called_once_with(dry_run=False, project_filter=None, isolate=False, push=False)


# --- `ai internal refresh-template` ---


@pytest.mark.parametrize(
    ("action", "args"),
    [
        ("get-latest-gemini-id", ["session-1"]),
        ("update-session-map", ["g", "session-1", "example-uuid"]),
    ],
)
def test_given_retired_gemini_action_when_invoked_then_reports_unknown_action(action, args):
    exit_code, _, stderr = run_cli(["ai", "internal", action, *args])

    assert exit_code == 1
    assert f"unknown action: {action}" in stderr


class TestInternalRefreshTemplate:
    @staticmethod
    def _meta(session: str = "c-myproject-tst-1") -> dict:
        return {
            "engine": "c",
            "ai_name": "myproject-tst-1",
            "session": session,
            "prefix": "c-myproject-",
            "project_prefix": "myproject",
            "session_id_uuid": "",
            "sandbox": False,
            "worktree_dir": "",
            "notify": False,
            "is_remote": False,
            "project_name": "myproject",
            "iterm2_slot": "",
            "iterm2_cfg": {},
        }

    def test_given_no_session_arg_when_refresh_template_then_exits_1(self):
        exit_code, _, stderr = run_cli(["ai", "internal", "refresh-template"])
        assert exit_code == 1
        assert "Usage: ai internal refresh-template" in stderr

    def test_given_missing_meta_file_when_refresh_template_then_exits_1(self, tmp_path):
        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
            exit_code, _, stderr = run_cli(["ai", "internal", "refresh-template", "nosuch"])
        assert exit_code == 1
        assert "No session metadata" in stderr

    def test_given_corrupt_meta_file_when_refresh_template_then_exits_1(self, tmp_path):
        (tmp_path / "session-meta-badjson.json").write_text("{not-json")
        with patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path):
            exit_code, _, stderr = run_cli(["ai", "internal", "refresh-template", "badjson"])
        assert exit_code == 1
        assert "Failed to read session metadata" in stderr

    def test_given_valid_meta_when_refresh_template_then_writes_script_and_exits_0(self, tmp_path, monkeypatch):
        meta_path = tmp_path / "session-meta-c-myproject-tst-1.json"
        meta_path.write_text(json.dumps(self._meta("c-myproject-tst-1")))
        isolated_tmp = tmp_path / "tmpdir"
        isolated_tmp.mkdir()
        monkeypatch.setenv("TMPDIR", str(isolated_tmp))
        monkeypatch.setenv("TEMP", str(isolated_tmp))
        monkeypatch.setenv("TMP", str(isolated_tmp))
        with (
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path),
            patch(
                "ai_cli.session_script.get_engine_script", return_value="#!/usr/bin/env bash\necho hello\n"
            ) as mock_get,
        ):
            exit_code, stdout, _ = run_cli(["ai", "internal", "refresh-template", "c-myproject-tst-1"])
        assert exit_code == 0
        assert mock_get.called
        expected_stable = tmp_path / "sessions" / "c-myproject-tst-1.sh"
        printed = stdout.strip()
        assert Path(printed) == expected_stable
        assert expected_stable.is_file()
        contents = expected_stable.read_text(encoding="utf-8")
        assert contents == "#!/usr/bin/env bash\necho hello\n"
        assert "rm -f" not in contents
        assert list(isolated_tmp.glob("ai-refresh-*")) == []


# --- unknown `ai internal` action ---


class TestInternalUnknownAction:
    def test_given_unknown_action_when_internal_then_exits_1(self):
        exit_code, _, stderr = run_cli(["ai", "internal", "bogus-action"])
        assert exit_code == 1
        assert "unknown action" in stderr


# --- `_cli_group` no subcommand ---


class TestCliGroupNoSubcommand:
    def test_given_no_subcommand_when_ai_then_prints_help_and_exits_0(self):
        exit_code, stdout, _ = run_cli(["ai"])
        assert exit_code == 0
        assert "Usage:" in stdout or "Commands" in stdout

    def test_given_pi_help_when_requested_then_matches_session_command_options(self):
        exit_code, stdout, _ = run_cli(["ai", "p", "--help"])

        assert exit_code == 0
        assert "Launch a Pi session" in stdout
        assert "-r, --resume" in stdout
        assert "-b, --bare" in stdout

    def test_given_codex_help_when_requested_then_matches_session_command_options(self):
        exit_code, stdout, _ = run_cli(["ai", "cx", "--help"])

        assert exit_code == 0
        assert "Launch a Codex session" in stdout
        assert "-r, --resume" in stdout
        assert "-b, --bare" in stdout


class TestClaudeSessionReaperAutoStart:
    @pytest.mark.parametrize("engine", ["c", "g", "p", "cx"])
    def test_given_local_session_launch_when_dispatched_then_reaper_start_is_scheduled(self, engine):
        with (
            patch("ai_cli.session_cli.services._ensure_dolt_server"),
            patch("ai_cli.session_cli.install.trigger_background_update"),
            patch("ai_cli.self_update._auto_update_if_stale", return_value=False),
            patch("ai_cli.main._tunnel._ensure_nats_tunnel"),
            patch("ai_cli.session_launch.launch._do_session_launch"),
            patch("ai_cli.process_manager._start_stale_session_reaper_for_launch") as start_reaper,
        ):
            exit_code, _, _ = run_cli(["ai", engine, "session-1"])

        assert exit_code == 0
        start_reaper.assert_called_once_with()


# --- `ai quota statusline-part` / `ai quota sync` ---


class TestCmdQuotaMiscDispatch:
    def test_given_quota_statusline_part_when_invoked_then_dispatches(self):
        with patch("ai_cli.quota.quota_statusline_part", return_value=0) as mock_fn:
            exit_code, _, _ = run_cli(["ai", "quota", "statusline-part"])
        assert exit_code == 0
        mock_fn.assert_called_once()

    def test_given_quota_sync_when_invoked_then_dispatches(self):
        with patch("ai_cli.quota.quota_sync_from_remote", return_value=0) as mock_fn:
            exit_code, _, _ = run_cli(["ai", "quota", "sync"])
        assert exit_code == 0
        mock_fn.assert_called_once()


class TestRetiredSpend:
    @pytest.mark.parametrize("args", [["spend"], ["spend", "gemini"]])
    def test_given_retired_spend_command_when_invoked_then_reports_unknown_command(self, args):
        exit_code, _, stderr = run_cli(["ai", *args])

        assert exit_code != 0
        assert "No such command 'spend'" in stderr

    def test_given_cli_help_when_requested_then_omits_retired_spend_group(self):
        exit_code, stdout, _ = run_cli(["ai", "--help"])

        assert exit_code == 0
        assert "spend" not in stdout


# --- `ai cc-usage push` / `status` ---


class TestCmdCcUsage:
    def test_given_cc_usage_push_when_success_then_prints_pushed(self):
        result = MagicMock()
        result.error = None
        result.inserted = 5
        result.skipped = 2
        result.scanned_sessions = 3
        result.new_events = 7
        with patch("ai_cli.cc_usage.scan_and_push", return_value=result):
            exit_code, stdout, _ = run_cli(["ai", "cc-usage", "push"])
        assert exit_code == 0
        assert "Pushed" in stdout
        assert "5" in stdout

    def test_given_cc_usage_push_when_dry_run_then_prints_dry_run(self):
        result = MagicMock()
        result.error = None
        result.new_events = 4
        result.scanned_sessions = 2
        result.inserted = 0
        result.skipped = 0
        with patch("ai_cli.cc_usage.scan_and_push", return_value=result):
            exit_code, stdout, _ = run_cli(["ai", "cc-usage", "push", "--dry-run"])
        assert exit_code == 0
        assert "Dry run" in stdout
        assert "4" in stdout

    def test_given_cc_usage_push_when_error_then_exits_1(self):
        result = MagicMock()
        result.error = "boom"
        with patch("ai_cli.cc_usage.scan_and_push", return_value=result):
            exit_code, _, stderr = run_cli(["ai", "cc-usage", "push"])
        assert exit_code == 1
        assert "boom" in stderr

    def test_given_cc_usage_status_when_invoked_then_prints_summary(self):
        with patch(
            "ai_cli.cc_usage.get_cursor_summary",
            return_value={"sessions_tracked": 3, "last_push": "2026-01-01"},
        ):
            exit_code, stdout, _ = run_cli(["ai", "cc-usage", "status"])
        assert exit_code == 0
        assert "Sessions tracked: 3" in stdout
        assert "2026-01-01" in stdout

    def test_given_cc_usage_status_when_last_push_none_then_prints_never(self):
        with patch(
            "ai_cli.cc_usage.get_cursor_summary",
            return_value={"sessions_tracked": 0, "last_push": None},
        ):
            exit_code, stdout, _ = run_cli(["ai", "cc-usage", "status"])
        assert exit_code == 0
        assert "never" in stdout


# --- `ai watch-vpn` / `ai ps` ---


class TestCmdVpnWatchAndPs:
    def test_given_vpn_watch_when_invoked_then_dispatches(self):
        with patch("ai_cli.vpn_watch.run_vpn_watch") as mock_fn:
            exit_code, _, _ = run_cli(["ai", "watch-vpn"])
        assert exit_code == 0
        mock_fn.assert_called_once()

    def test_given_ps_when_invoked_then_dispatches(self):
        with patch("ai_cli.process_hygiene.cmd_ps", return_value=0) as mock_fn:
            exit_code, _, _ = run_cli(["ai", "ps"])
        assert exit_code == 0
        mock_fn.assert_called_once()


# --- `ai sync` subcommands ---


class TestCmdSync:
    def test_given_repair_worktree_no_positional_when_invoked_then_exits_1(self):
        exit_code, _, stderr = run_cli(["ai", "sync", "repair-worktree"])
        assert exit_code == 1
        assert "Usage" in stderr

    def test_given_repair_worktree_with_positional_when_invoked_then_dispatches(self):
        with (
            patch("ai_cli.sync.repair_worktree_cc_dir", return_value=2) as mock_repair,
            patch("ai_cli.sync._cc_projects_dir", return_value=Path("/tmp/projects")),
            patch("ai_cli.sync.get_local_prefix", return_value="mac"),
        ):
            exit_code, _, _ = run_cli(["ai", "sync", "repair-worktree", "myproject", "wt-1"])
        assert exit_code == 0
        mock_repair.assert_called_once()

    def test_given_repair_worktree_when_fails_then_exits_1(self):
        with (
            patch("ai_cli.sync.repair_worktree_cc_dir", return_value=-1),
            patch("ai_cli.sync._cc_projects_dir", return_value=Path("/tmp/projects")),
            patch("ai_cli.sync.get_local_prefix", return_value="mac"),
        ):
            exit_code, _, _ = run_cli(["ai", "sync", "repair-worktree", "myproject", "wt-1"])
        assert exit_code == 1

    def test_given_cleanup_when_invoked_then_prints_counts(self):
        with (
            patch("ai_cli.sync.clean_worktree_cc_dirs", return_value=(3, 1)) as mock_clean,
            patch("ai_cli.sync._cc_projects_dir", return_value=Path("/tmp/projects")),
            patch("ai_cli.sync.get_local_prefix", return_value="mac"),
        ):
            exit_code, stdout, _ = run_cli(["ai", "sync", "cleanup"])
        assert exit_code == 0
        assert "3" in stdout
        assert "Removed" in stdout
        mock_clean.assert_called_once()

    def test_given_cleanup_dry_run_when_invoked_then_prints_would_remove(self):
        with (
            patch("ai_cli.sync.clean_worktree_cc_dirs", return_value=(2, 0)),
            patch("ai_cli.sync._cc_projects_dir", return_value=Path("/tmp/projects")),
            patch("ai_cli.sync.get_local_prefix", return_value="mac"),
        ):
            exit_code, stdout, _ = run_cli(["ai", "sync", "cleanup", "-n"])
        assert exit_code == 0
        assert "Would remove" in stdout

    def test_given_unknown_action_when_sync_then_exits_1(self):
        with (
            patch("ai_cli.sync._cc_projects_dir", return_value=Path("/tmp/projects")),
            patch("ai_cli.sync.get_local_prefix", return_value="mac"),
        ):
            exit_code, _, stderr = run_cli(["ai", "sync", "badaction"])
        assert exit_code == 1
        assert "No such command 'badaction'" in stderr


# --- `cli()` error paths ---


class TestCliErrorPaths:
    def test_given_internal_get_version_when_cli_then_returns_normally(self, capsys):
        """`ai internal` fast-path takes the ``return`` branch (line 1936)."""
        with (
            patch("sys.argv", ["ai", "internal", "get-version"]),
            patch("ai_cli.config.load_config", return_value={}),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        # handle_internal always sys.exit() internally
        assert exc.value.code == 0

    def test_given_click_abort_when_cli_then_exits_1(self):
        """Line 1946: Click ``Abort`` → exit code 1."""
        with (
            patch("sys.argv", ["ai", "c"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session_cli.install.trigger_background_update"),
            patch("ai_cli.main._cli_group", side_effect=click.exceptions.Abort()),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 1

    def test_given_click_exception_when_cli_then_uses_exit_code(self, capsys):
        """Lines 1943-1944: ``ClickException`` prints and uses its exit code."""

        class ExitThree(click.exceptions.ClickException):
            exit_code = 3

        exc_obj = ExitThree("boom")
        with (
            patch("sys.argv", ["ai", "c"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session_cli.install.trigger_background_update"),
            patch("ai_cli.main._cli_group", side_effect=exc_obj),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 3

    def test_given_main_when_invoked_then_delegates_to_cli(self):
        """Line 1952: ``main()`` delegates to ``cli()``."""
        with patch("ai_cli.main.cli") as mock_cli:
            main()
        mock_cli.assert_called_once()


# --- reconnect transport JSON error (875-876) ---


class TestReconnectTransportError:
    def test_given_corrupt_transport_file_when_reconnect_then_suppresses_and_continues(self, tmp_path, capsys):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "transport-c-r-session-1.json").write_text("{not-json}")
        probe = MagicMock()
        probe.returncode = 0
        probe.stdout = "c-r-myproject-1\n"

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ssh":
                return probe
            return MagicMock(returncode=0, stdout="")

        config = {"remote": {"host": "example.com", "user": "user"}}
        with (
            patch("sys.argv", ["ai", "reconnect"]),
            patch("ai_cli.config.load_config", return_value=config),
            patch("ai_cli.session_cli.install.trigger_background_update"),
            patch("ai_cli.config.get_xdg_state_home", return_value=state_dir),
            patch("subprocess.run", side_effect=fake_run),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 0
        # Corrupt file should not have killed execution — output should list the session
        out = capsys.readouterr().out
        assert "ai c 1" in out or "remote session" in out.lower()


# --- _auto_update_if_stale lockfile early-return + post-lock re-check ---


class TestAutoUpdateLockfile:
    def test_given_lockfile_exists_when_auto_update_then_waits_for_peer_without_updating(self, tmp_path, capsys):
        """A pre-existing lock belongs to a peer, so wait briefly without updating."""
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "ai-cli-utils"\nversion = "0.1.0"\n')
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        def fake_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            # A live peer holds the update lock for the whole call.
            hold_file_lock(state_dir / "last_install_fingerprint.lock"),
            patch("ai_cli.self_update._find_aicli_project_path", return_value=tmp_path),
            patch("ai_cli.config.get_xdg_state_home", return_value=state_dir),
            patch("subprocess.run", side_effect=fake_run) as mock_run,
            patch("shutil.which", return_value="/usr/bin/ai"),
            patch("ai_cli.self_update._PEER_UPDATE_WAIT_SECONDS", 0.05),
            patch("ai_cli.self_update._PEER_UPDATE_POLL_SECONDS", 0.01),
        ):
            updated = _auto_update_if_stale({"deploy": {"project_path": str(tmp_path)}})
        # The source is unstamped (so stale), but this worker must not run the
        # update while a peer owns the lock.
        calls = [c.args[0] for c in mock_run.call_args_list]
        update_calls = [c for c in calls if is_update_child(c)]
        assert updated is False
        assert not update_calls
        assert "Warning" in capsys.readouterr().err

    def test_given_stamp_matches_after_lock_when_auto_update_then_skips_update(self, tmp_path):
        """After acquiring the lock, a now-matching stamp returns before the update."""
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "ai-cli-utils"\nversion = "0.1.0"\n')
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        # Initially the stamp is absent — so we pass the pre-lock check. To exercise
        # the POST-lock check we write the current fingerprint at the moment the
        # lockfile is created, standing in for a concurrent worker that just finished.
        fingerprint = _installed_source_fingerprint(tmp_path)

        def fake_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout="", stderr="")

        real_try_lock = ai_cli.self_update._try_lock

        def fake_try_lock(lock_file):
            acquired = real_try_lock(lock_file)
            if acquired:
                (state_dir / "last_install_fingerprint.txt").write_text(fingerprint)
            return acquired

        with (
            patch("ai_cli.self_update._find_aicli_project_path", return_value=tmp_path),
            patch("ai_cli.config.get_xdg_state_home", return_value=state_dir),
            patch("subprocess.run", side_effect=fake_run) as mock_run,
            patch("shutil.which", return_value="/usr/bin/ai"),
            patch("ai_cli.self_update._try_lock", side_effect=fake_try_lock),
        ):
            _auto_update_if_stale({"deploy": {"project_path": str(tmp_path)}})

        calls = [c.args[0] for c in mock_run.call_args_list]
        update_calls = [c for c in calls if is_update_child(c)]
        assert not update_calls  # must skip update due to post-lock re-check
        # the lock is released, so the next launcher can take it
        with hold_file_lock(state_dir / "last_install_fingerprint.lock"):
            pass

    def test_given_successful_update_when_auto_update_then_records_stamp_and_requests_restart(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "ai-cli-utils"\nversion = "0.1.0"\n')
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        head = MagicMock(returncode=0, stdout="abc123\n")
        update = MagicMock(returncode=0)

        def fake_run(cmd, **kwargs):
            return head if "rev-parse" in cmd else update

        with (
            patch("ai_cli.self_update._find_aicli_project_path", return_value=tmp_path),
            patch("ai_cli.config.get_xdg_state_home", return_value=state_dir),
            patch("subprocess.run", side_effect=fake_run),
            patch("shutil.which", return_value="/usr/bin/ai"),
        ):
            updated = _auto_update_if_stale({"deploy": {"project_path": str(tmp_path)}})

        assert updated is True
        # The recorded stamp is the packaged-source fingerprint, not HEAD:
        # a commit pointer moved for commits that ship nothing and stood still for
        # uncommitted edits under src/, so it was wrong in both directions.
        assert (state_dir / "last_install_fingerprint.txt").read_text() == _installed_source_fingerprint(tmp_path)


class TestSessionAutoUpdateRestart:
    def test_given_successful_auto_update_when_launching_session_then_reexecs_current_entrypoint(self):
        with (
            patch("sys.argv", ["ai", "c", "session-1"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.session_cli.install.trigger_background_update"),
            patch("ai_cli.self_update._auto_update_if_stale", return_value=True),
            patch("shutil.which", return_value="/usr/bin/ai"),
            patch("os.execvp", side_effect=SystemExit(0)) as execvp,
        ):
            with pytest.raises(SystemExit):
                cli()

        execvp.assert_called_once_with("/usr/bin/ai", ["/usr/bin/ai", "c", "session-1"])


# --- _deploy_cc_config_files copy path (185-194) ---


class TestDeployCcConfigFiles:
    def test_given_statusline_src_exists_when_deploy_then_copied_with_exec_bits(self, tmp_path):
        project = tmp_path / "project"
        (project / "src" / "ai_cli" / "data").mkdir(parents=True)
        src = project / "src" / "ai_cli" / "data" / "statusline-command.sh"
        src.write_text("#!/bin/bash\necho hi\n")

        fake_home = tmp_path / "home"
        fake_home.mkdir()

        with patch("ai_cli.main.Path.home", return_value=fake_home):
            _deploy_cc_config_files(project)

        dst = fake_home / ".claude" / "statusline-command.sh"
        assert dst.exists()
        assert dst.read_text() == "#!/bin/bash\necho hi\n"
        # Windows does not expose POSIX executable mode bits. The copy itself is
        # the portable contract; assert the mode only where it is meaningful.
        if sys.platform != "win32":
            mode = dst.stat().st_mode
            assert mode & stat.S_IXUSR
            assert mode & stat.S_IXGRP
            assert mode & stat.S_IXOTH

    def test_given_existing_symlink_at_dst_when_deploy_then_symlink_preserved(self, tmp_path):
        # An externally managed symlink must be preserved by ai update.
        project = tmp_path / "project"
        (project / "src" / "ai_cli" / "data").mkdir(parents=True)
        src = project / "src" / "ai_cli" / "data" / "statusline-command.sh"
        src.write_text("#!/bin/bash\necho new\n")

        fake_home = tmp_path / "home"
        (fake_home / ".claude").mkdir(parents=True)
        other = tmp_path / "other.sh"
        other.write_text("harness content")
        dst = fake_home / ".claude" / "statusline-command.sh"
        dst.symlink_to(other)

        with patch("ai_cli.main.Path.home", return_value=fake_home):
            _deploy_cc_config_files(project)

        # Symlink must survive — its target content is unchanged
        assert dst.is_symlink()
        assert dst.read_text() == "harness content"

    def test_given_src_missing_when_deploy_then_no_op(self, tmp_path):
        project = tmp_path / "project"
        (project / "src" / "ai_cli" / "data").mkdir(parents=True)
        # No statusline-command.sh at the source
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        with patch("ai_cli.main.Path.home", return_value=fake_home):
            _deploy_cc_config_files(project)
        assert not (fake_home / ".claude" / "statusline-command.sh").exists()


# --- session launch positional-name promotion (1101-1102) ---


class TestSessionLaunchExtraArgsName:
    def test_given_empty_name_and_extra_arg_when_session_launch_then_extra_arg_becomes_name(self):
        """Lines 1101-1102: if ``name`` is empty and ``extra_args`` is non-empty,
        the first extra_arg is promoted to ``name``.

        We trigger with ``-R`` (remote) so the function exits early (no [remote] host) —
        just enough to hit the name-promotion branch without exec'ing anything.
        """
        with (
            patch("sys.argv", ["ai", "c", "-R", "--", "myname"]),
            patch("ai_cli.config.load_config", return_value={"remote": {}}),
            patch("ai_cli.session.get_project_prefix", return_value="test-project"),
            patch("ai_cli.session_cli.install.trigger_background_update"),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        # Exits 1 because [remote] host not set — but the name-promotion line ran first
        assert exc.value.code == 1


class TestRemoteLaunchWithNoRemoteHost:
    def test_given_no_remote_host_when_ai_c_dash_r_then_the_error_names_this_host_and_both_remedies(self, capsys):
        """Running ``ai c 1 -R`` on a machine with no ``[remote] host`` is most often the
        command typed on the wrong machine, so the error says where it ran and what to do."""
        with (
            patch("sys.argv", ["ai", "c", "1", "-R"]),
            patch("ai_cli.config.load_config", return_value={"remote": {}}),
            patch("ai_cli.session.get_project_prefix", return_value="test-project"),
            patch("ai_cli.session_cli.install.trigger_background_update"),
            patch.dict(os.environ, {"AI_HOST": "build-host-a"}),
        ):
            with pytest.raises(SystemExit) as exc:
                cli()
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "[remote] host not set" in err
        assert "build-host-a" in err
        assert "drop -R" in err
        assert "client machine" in err


class TestRegisterCommand:
    def test_given_repository_and_prefix_when_register_then_persists_registry_entry(self, tmp_path):
        repo = tmp_path / "myproject"
        repo.mkdir()
        with patch("ai_cli.config.get_xdg_config_home", return_value=tmp_path / "config"):
            exit_code, stdout, _ = run_cli(["ai", "register", "-p", str(repo), "-x", "proj", "-t", "tool"])
        assert exit_code == 0
        assert "Registered" in stdout

    @pytest.mark.parametrize(
        "nested",
        [
            # The incident's shape: a scratch dir inside a linked worktree, which the
            # worktree-segment strip mapped straight to the main checkout.
            Path(".worktrees") / "session-1" / ".scratch" / "bt" / "myproject",
            # A plain subdirectory, which the ancestor walk mapped to the checkout.
            Path("scratch") / "myproject",
        ],
        ids=["inside-a-worktree", "inside-the-checkout"],
    )
    def test_given_a_directory_nested_in_a_checkout_when_register_then_refuses_and_leaves_its_beads_prefix(
        self, tmp_path, nested
    ):
        checkout = tmp_path / "myrepo"
        (checkout / ".git").mkdir(parents=True)
        (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        worktree = checkout / ".worktrees" / "session-1"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text(f"gitdir: {checkout / '.git' / 'worktrees' / 'session-1'}\n")
        beads_config = checkout / ".beads" / "config.yaml"
        beads_config.parent.mkdir()
        beads_config.write_text('issue-prefix: "myrepo"\n')
        target = checkout / nested
        target.mkdir(parents=True)
        config_dir = tmp_path / "config"

        with patch("ai_cli.config.get_xdg_config_home", return_value=config_dir):
            exit_code, _, stderr = run_cli(["ai", "register", "-p", str(target), "-x", "proj", "-t", "tool"])

        assert beads_config.read_text() == 'issue-prefix: "myrepo"\n'
        assert exit_code != 0
        assert "not a repository root" in stderr
        assert str(checkout.resolve()) in stderr
        assert not (config_dir / "config.toml").exists() or "proj" not in (config_dir / "config.toml").read_text()

    def test_given_a_linked_worktree_root_when_register_then_registers_its_main_checkout(self, tmp_path):
        checkout = tmp_path / "myrepo"
        (checkout / ".git").mkdir(parents=True)
        (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        worktree = checkout / ".worktrees" / "session-1"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text(f"gitdir: {checkout / '.git' / 'worktrees' / 'session-1'}\n")
        beads_config = checkout / ".beads" / "config.yaml"
        beads_config.parent.mkdir()
        beads_config.write_text('issue-prefix: "old"\n')

        with patch("ai_cli.config.get_xdg_config_home", return_value=tmp_path / "config"):
            exit_code, stdout, _ = run_cli(["ai", "register", "-p", str(worktree), "-x", "proj", "-t", "tool"])

        assert exit_code == 0
        assert f"Registered {checkout.resolve()}" in stdout
        assert beads_config.read_text() == 'issue-prefix: "proj"\n'
