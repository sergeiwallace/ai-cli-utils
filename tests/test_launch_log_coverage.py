"""Every launch attempt lands in a launch log the session can find and read itself.

Each test drives the real entry point (``ai c``, ``ai sessions relaunch`` or
``ai show-launch-logs``) and reads the log file back: a refusal before tmux, a crash's
traceback, a relaunched session's script, and the lookup by session name. The session
script's own stderr inside tmux is covered with the real script in
``tests/test_worktree_envrc_approval.py``; the agent's early exit with its last lines in
``tests/test_session_script_sinks.py``; the remote side of ``-R`` in
``tests/test_remote_refusal_visible.py``.
"""

from __future__ import annotations

import os
import shutil
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
import test_session_migrate
import test_session_migrate_hooks
import test_session_migrate_on_launch
from click.testing import CliRunner
from test_session_migrate import NEW
from test_session_migrate_on_launch import _launch

from ai_cli import main

slot = test_session_migrate.slot
stores = test_session_migrate.stores
hooks = test_session_migrate_hooks.hooks
migrated = test_session_migrate_on_launch.migrated


def _logs(state: Path) -> list[Path]:
    directory = state / "launch-logs"
    return sorted(directory.glob("*.log")) if directory.is_dir() else []


def _new_log(state: Path, before: list[Path]) -> str:
    """The log this launch wrote: its header names what it was given (``3``), whatever the file is renamed to."""
    texts = [path.read_text(encoding="utf-8") for path in set(_logs(state)) - set(before)]
    (text,) = [text for text in texts if "launch log started for session 3 by " in text.partition("\n")[0]]
    return text


def _ai(slot, engine: str = "c", *, worktree=None, which=None) -> tuple[int, str, str]:
    """``ai ENGINE 3 -b`` resolving to NEW in ``slot``; ``worktree`` replaces the worktree step."""
    with ExitStack() as stack:
        for target, kwargs in (
            ("ai_cli.session.create_worktree", {"side_effect": worktree or SystemExit(0)}),
            ("ai_cli.session.build_session_name", {"return_value": (f"{engine}-{NEW}", NEW)}),
            ("ai_cli.session.detect_repo_root", {"return_value": slot["repo"]}),
            ("ai_cli.session.is_current_project_resolved", {"return_value": True}),
            ("ai_cli.session._resolve_is_remote", {"return_value": False}),
            ("ai_cli.session._tmux_session_names", {"return_value": []}),
            ("ai_cli.config._get_projects_dir", {"return_value": slot["repo"].parent}),
            ("ai_cli.trust.ensure_workspace_trusted", {}),
            ("ai_cli.session_cli.services._ensure_dolt_server", {}),
            ("ai_cli.tunnel._ensure_nats_tunnel", {}),
        ):
            stack.enter_context(patch(target, **kwargs))
        if which is not None:
            stack.enter_context(patch("ai_cli.session_launch.launch.shutil.which", side_effect=which))
        stack.enter_context(patch.dict(os.environ))
        os.environ.pop("TMUX", None)
        return test_session_migrate.run_cli(["ai", engine, "3", "-b", "-D", "--project-prefix", "myrepo"])


def test_given_a_partial_migration_when_new_is_launched_then_the_refusal_and_identity_are_in_its_launch_log(
    migrated, hooks
):
    hooks("10-notes", "notes", fail="plan")
    before = _logs(migrated["state"])

    code, out, err, launched = _launch(migrated)

    assert code == 1, out + err
    assert launched == []
    text = _new_log(migrated["state"], before)
    assert f"refusing to launch {NEW}" in text
    assert f"`ai c {NEW} -P`" in text
    assert f"launch log for session {NEW} (tmux session c-{NEW})" in text


def test_given_a_locked_worktree_when_new_is_launched_then_the_refusal_and_git_error_are_in_its_launch_log(slot):
    locked = RuntimeError("fatal: Unable to create '/home/user/myrepo/.git/index.lock': File exists.")
    before = _logs(slot["state"])

    code, out, err = _ai(slot, worktree=locked)

    assert code == 1, out + err
    text = _new_log(slot["state"], before)
    assert "could not create or reuse the isolated session worktree" in text
    assert "index.lock': File exists." in text


def test_given_a_missing_engine_when_launched_then_the_preflight_refusal_is_in_its_launch_log(slot):
    real_which = shutil.which
    before = _logs(slot["state"])

    code, out, err = _ai(slot, "p", which=lambda name, *a, **k: None if name == "pi" else real_which(name, *a, **k))

    assert code == 1, out + err
    text = _new_log(slot["state"], before)
    assert "pi executable not found on PATH" in text


def test_given_a_launch_that_crashes_when_launched_then_its_traceback_is_in_its_launch_log(slot):
    before = _logs(slot["state"])

    with pytest.raises(ValueError, match="example crash"):
        _ai(slot, worktree=ValueError("example crash"))

    text = _new_log(slot["state"], before)
    assert "[launch] crash: Traceback (most recent call last):" in text
    assert "[launch] crash: ValueError: example crash" in text


def test_given_logs_for_a_session_when_show_launch_logs_runs_inside_it_then_the_newest_is_printed(migrated, hooks):
    hooks("10-notes", "notes", fail="plan")
    _launch(migrated)
    hooks("10-notes", "notes", fail="live")
    _launch(migrated)

    with patch.dict(os.environ, {"AI_SESSION_NAME": NEW}):
        shown = CliRunner().invoke(main._cli_group, ["show-launch-logs"])
        listed = CliRunner().invoke(main._cli_group, ["show-launch-logs", "-l"])
        both = CliRunner().invoke(main._cli_group, ["show-launch-logs", "--number", "2"])

    assert shown.exit_code == 0, shown.output
    assert shown.output.count("==> ") == 1
    assert "refusing to launch" in shown.output
    assert "hook notes (failed: " in shown.output, "the newest launch, whose live hook failed"
    rows = [line for line in listed.output.splitlines() if "list: " in line]
    paths = [row.split("list: ", 1)[1].split(" (", 1)[0] for row in rows]
    assert [Path(path).name.startswith(f"c-{NEW}-") for path in paths[:2]] == [True, True], listed.output
    assert all("1 error(s)" in row for row in rows[:2]), listed.output
    assert both.output.count("==> ") == 2
    assert both.output.index(paths[0]) < both.output.index(paths[1]), "newest first"


def test_given_a_launch_given_an_index_when_show_launch_logs_names_it_then_that_log_is_found(slot):
    _ai(slot, worktree=RuntimeError("example worktree failure"))

    by_index = CliRunner().invoke(main._cli_group, ["show-launch-logs", "3"])
    by_name = CliRunner().invoke(main._cli_group, ["show-launch-logs", NEW])
    by_tmux = CliRunner().invoke(main._cli_group, ["show-launch-logs", f"c-{NEW}"])

    for result in (by_index, by_name, by_tmux):
        assert result.exit_code == 0, result.output
        assert "example worktree failure" in result.output


def test_given_no_log_names_the_session_when_show_launch_logs_runs_then_it_exits_1_naming_the_directory(slot):
    result = CliRunner().invoke(main._cli_group, ["show-launch-logs", f"{NEW}-other"])

    assert result.exit_code == 1
    assert f"no launch log names {NEW}-other in {slot['state'] / 'launch-logs'}" in result.output


def test_given_no_session_and_no_session_environment_when_show_launch_logs_runs_then_it_is_a_usage_error():
    with patch.dict(os.environ):
        os.environ.pop("AI_SESSION_NAME", None)
        result = CliRunner().invoke(main._cli_group, ["show-launch-logs"])

    assert result.exit_code != 0
    assert "AI_SESSION_NAME" in result.output
