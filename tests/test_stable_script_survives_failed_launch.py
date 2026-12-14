"""A failed launch never deletes a stable session script a tmux session may still run.

On a Windows host, 2026-12-09, a relaunch of ``c-myrepo-tst-1`` looped 13 times on
``bash ...\\sessions\\c-myrepo-tst-1.sh: No such file or directory`` while the other
sessions' scripts survived. The launcher writes ``sessions/<session>.sh``, asks tmux for a
session whose pane runs it, and on several failures after that deleted the script while
leaving the session alive (it deliberately does not kill a session it cannot fence), so the
pane started on a deleted file. When ``new-session`` itself fails, the session of that name
may belong to a launcher that raced this one, and its pane runs the same path.

The same day ``ai internal write-stable-script c-myrepo-tst-1`` exited 1 and printed
nothing, so nobody could tell why the script could not be rewritten.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import main
from ai_cli.tmux_ownership import TmuxSessionIdentity

SESSION = "c-session-tst-1"
SCRIPT = "#!/bin/bash\necho stable\n"


def _worktree(tmp_path: Path) -> tuple[Path, bool]:
    (tmp_path / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "session"\n')
    path = tmp_path / ".worktrees" / "session-tst-1"
    path.mkdir(parents=True)
    return path, False


def _fake_run(failure: str):
    def run(cmd, *args, **kwargs):
        if "has-session" in cmd:
            return MagicMock(returncode=1, stdout="", stderr="")
        if "new-session" in cmd:
            if failure == "new-session":
                return MagicMock(returncode=1, stdout="", stderr="duplicate session: c-session-tst-1")
            if failure == "format-not-expanded":
                return MagicMock(returncode=0, stdout="#{session_id}\n", stderr="")
            return MagicMock(returncode=0, stdout="$42\n", stderr="")
        if "set-option" in cmd and "@ai_cli_session_generation" in cmd and failure == "generation":
            return MagicMock(returncode=1, stdout="", stderr="set-option failed")
        if "--git-common-dir" in cmd:
            return MagicMock(returncode=1, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    return run


@pytest.mark.parametrize("failure", ["new-session", "format-not-expanded", "generation", "identity"])
def test_given_a_launch_that_fails_after_writing_the_script_then_the_script_survives(tmp_path, failure):
    state = tmp_path / "state"
    identity = None if failure == "identity" else TmuxSessionIdentity("$42", SESSION, "gen")
    with (
        patch("sys.argv", ["ai", "c", "1"]),
        patch("ai_cli.config.load_config", return_value={}),
        patch("ai_cli.config.get_xdg_state_home", return_value=state),
        patch("ai_cli.tmux_setup.tmux_runs", return_value=True),
        patch("ai_cli.session.get_project_prefix", return_value="session"),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.session_launch.identity._resolve_session_identity", return_value=(SESSION, "session-tst-1")),
        patch("ai_cli.session.create_worktree", return_value=_worktree(tmp_path)),
        patch("ai_cli.session.detect_repo_root", return_value=None),
        patch("ai_cli.session_script.get_engine_script", return_value=SCRIPT),
        patch("subprocess.run", side_effect=_fake_run(failure)),
        patch("ai_cli.tmux_ownership.capture_tmux_session_identity", return_value=identity),
        patch("os.execvp", side_effect=SystemExit(0)) as attached,
    ):
        with pytest.raises(SystemExit) as exc:
            main.cli()

    assert exc.value.code == 1
    attached.assert_not_called()
    script = state / "sessions" / f"{SESSION}.sh"
    assert script.is_file(), f"{failure}: the launch deleted the script a tmux pane may run"
    assert script.read_text(encoding="utf-8") == SCRIPT


def test_given_no_session_metadata_when_write_stable_script_runs_then_it_says_why(tmp_path, capsys):
    state = tmp_path / "state"
    state.mkdir()
    with (
        patch("sys.argv", ["ai", "internal", "write-stable-script", "c-myrepo-tst-1"]),
        patch("ai_cli.config.get_xdg_state_home", return_value=state),
    ):
        with pytest.raises(SystemExit) as exc:
            main.cli()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "c-myrepo-tst-1" in err
    assert "session-meta-c-myrepo-tst-1.json" in err
