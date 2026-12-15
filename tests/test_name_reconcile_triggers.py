"""Names freed with no manual release (D-5): ``retire-session`` and each launch reconcile.

``retire-session`` ends with this host's reconcile for its title, and each ``ai c`` launch
starts a background ``reconcile-names`` at most once an hour; neither waits on, nor raises,
a failure.
"""

from __future__ import annotations

import shutil
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from conftest import run_cli
from name_fleet import FLOW_BACKEND, REPO, git
from session_delete_world import TITLE, TOKEN, world
from test_launch_reserved_client import NAME, launches, reserve

from ai_cli import name_reconcile_trigger as trigger
from ai_cli.config import get_xdg_state_home
from ai_cli.main import _cli_group

REAL_SPAWN = trigger._spawn
__all__ = ["launches", "world"]


@pytest.mark.usefixtures("registry_backend")
def test_given_a_retired_session_whose_transcript_is_gone_when_retire_session_ends_then_its_name_is_released(world):
    shutil.rmtree(world["project"])

    result = CliRunner().invoke(_cli_group, ["retire-session", TITLE, "-r", str(world["repo"]), "-y"])

    assert result.exit_code == 0, result.output
    assert not world["wt"].exists()
    assert f"name released: {TOKEN}" in result.output
    assert TOKEN not in world["fleet"].rows()


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_retired_session_whose_transcript_stays_when_retire_session_ends_then_the_name_is_held_with_why(world):
    result = CliRunner().invoke(_cli_group, ["retire-session", TITLE, "-r", str(world["repo"]), "-y"])

    assert result.exit_code == 0, result.output
    assert f"name held: {TOKEN}: transcript present" in result.output
    assert TOKEN in world["fleet"].rows()


class Spawned:
    """The launch trigger's real spawn, with each process start handed to ``popen`` instead of run."""

    def __init__(self, monkeypatch) -> None:
        self.argv: list[list[str]] = []
        self.popen = self._record
        monkeypatch.setattr(trigger, "_spawn", self._spawn)

    def _record(self, argv, **kwargs):
        self.argv.append(list(argv))

    def _spawn(self, argv, log):
        with patch.object(trigger.subprocess, "Popen", self.popen):
            REAL_SPAWN(argv, log)


@pytest.fixture
def spawned(monkeypatch):
    return Spawned(monkeypatch)


@pytest.mark.usefixtures("registry_backend")
def test_given_a_name_whose_worktree_and_transcript_are_gone_when_the_next_launch_runs_then_its_reconcile_frees_it(
    world, spawned
):
    git(world["repo"], "worktree", "remove", str(world["wt"]))
    shutil.rmtree(world["project"])

    assert trigger.start_background_reconcile() is True

    (argv,) = spawned.argv
    assert argv[-1] == "reconcile-names"
    result = CliRunner().invoke(_cli_group, argv[argv.index("ai_cli.main") + 1 :])
    assert result.exit_code == 0, result.output
    assert TOKEN not in world["fleet"].rows()


def test_given_a_reconcile_started_within_the_hour_when_another_launch_runs_then_none_is_started(spawned):
    assert trigger.start_background_reconcile(now=1_000_000.0) is True
    assert trigger.start_background_reconcile(now=1_000_000.0 + 60) is False
    assert trigger.start_background_reconcile(now=1_000_000.0 + trigger.INTERVAL_SECONDS + 1) is True
    assert len(spawned.argv) == 2


def test_given_the_reconcile_cannot_start_when_a_launch_runs_then_the_failure_is_logged_and_not_raised(spawned):
    def refuse(argv, **kwargs):
        raise OSError("no such interpreter")

    spawned.popen = refuse

    assert trigger.start_background_reconcile() is False
    log = (get_xdg_state_home() / trigger.LOG_FILENAME).read_text(encoding="utf-8")
    assert "no such interpreter" in log


@FLOW_BACKEND
@pytest.mark.usefixtures("registry_backend")
@pytest.mark.parametrize(("flags", "started"), [((), 1), (("--dry-run",), 0)])
def test_given_a_launch_when_it_runs_then_it_starts_the_background_reconcile_unless_it_is_a_dry_run(
    launches, flags, started
):
    reserve(launches.fleet, NAME, "claude-code")
    code, out, err = run_cli(["ai", "c", NAME, "-p", REPO, "-b", "-D", *flags], launches.config)
    assert code == 0, out + err
    assert launches.reconcile.call_count == started
