"""Tests that host watchers move out of launching worktrees into a neutral directory."""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from ai_cli import config
from ai_cli.memory import memory_watch
from ai_cli.sync import _neutral_watcher_cwd, sync_watch


def test_given_sync_watch_started_in_worktree_when_running_then_cwd_is_neutral_and_worktree_removable(
    tmp_path, monkeypatch
):
    worktree = tmp_path / "repo" / ".worktrees" / "session-1"
    worktree.mkdir(parents=True)
    monkeypatch.chdir(worktree)
    expected_state = config.get_xdg_state_home().resolve()
    observed_cwds: list[Path] = []

    async def fake_subscribe(_subject, _durable, _cb):
        observed_cwds.append(Path.cwd().resolve())
        shutil.rmtree(worktree)
        assert not worktree.exists()

    mock_bus = MagicMock()
    mock_bus.name = "test-bus"
    mock_bus.connect = AsyncMock(return_value=True)
    mock_bus.subscribe_durable = fake_subscribe

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._release_pid_file"),
        patch("ai_cli.sync._holds_pid_file", return_value=True),
        patch("ai_cli.event_bus.open_bus", return_value=mock_bus),
    ):
        rc = sync_watch([])

    assert rc == 0
    assert observed_cwds == [expected_state]
    assert not worktree.exists()


def test_given_memory_watch_started_in_worktree_when_running_then_cwd_is_neutral_and_worktree_removable(
    tmp_path, monkeypatch
):
    worktree = tmp_path / "repo" / ".worktrees" / "session-2"
    worktree.mkdir(parents=True)
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    monkeypatch.chdir(worktree)
    expected_state = config.get_xdg_state_home().resolve()
    observed_cwds: list[Path] = []

    def fake_holds(_name: str) -> bool:
        observed_cwds.append(Path.cwd().resolve())
        shutil.rmtree(worktree)
        assert not worktree.exists()
        return False

    mock_bus = MagicMock()
    mock_bus.name = "test-bus"
    mock_bus.connect = AsyncMock(return_value=True)
    mock_bus.close = AsyncMock()

    mock_observer = MagicMock()

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._release_pid_file"),
        patch("ai_cli.sync._holds_pid_file", side_effect=fake_holds),
        patch("ai_cli.event_bus.open_bus", return_value=mock_bus),
        patch("ai_cli.memory._find_memory_dirs", return_value=[mem_dir]),
        patch("ai_cli.memory.Observer", return_value=mock_observer),
    ):
        rc = memory_watch()

    assert rc == 0
    assert observed_cwds == [expected_state]
    assert not worktree.exists()


def test_given_unusable_state_dir_when_entering_neutral_cwd_then_falls_back_to_home_and_restores(tmp_path, monkeypatch):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    blocker = tmp_path / "state-file"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: blocker / "nested")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    with _neutral_watcher_cwd() as chosen:
        assert chosen == fake_home
        assert Path.cwd().resolve() == fake_home.resolve()

    assert Path.cwd().resolve() == worktree.resolve()
