"""Tests for sync_watch PID file guard and deduplication."""

import os
import sys
from unittest.mock import patch

from ai_cli.sync import _acquire_pid_file, _pid_file_path, _release_pid_file


class TestPidFileGuard:
    def test_given_no_stale_or_live_pid_files_when_acquiring_then_only_a_live_holder_blocks(self, tmp_path):
        rows = [
            (None, True),
            ("99999999", True),  # a PID that does not exist
            (str(os.getpid()), False),  # our own PID is alive
        ]
        wrong = []
        for i, (existing, acquired) in enumerate(rows):
            pid_path = tmp_path / f"test-{i}.pid"
            if existing is not None:
                pid_path.write_text(existing)
            with patch("ai_cli.sync._pid_file_path", return_value=pid_path):
                got = _acquire_pid_file("test")
            content = pid_path.read_text().strip()
            if got is not acquired or content != (str(os.getpid()) if acquired else existing):
                wrong.append((existing, got, content))
        assert wrong == []

    def test_given_own_taken_over_or_absent_pid_files_when_releasing_then_only_our_own_is_removed(self, tmp_path):
        own = tmp_path / "own.pid"
        own.write_text(str(os.getpid()))
        other = tmp_path / "other.pid"
        other.write_text(str(os.getpid() + 1))
        absent = tmp_path / "nonexistent.pid"
        for pid_path in (own, other, absent):
            with patch("ai_cli.sync._pid_file_path", return_value=pid_path):
                _release_pid_file("test")  # an absent file must not raise
        assert not own.exists()
        assert other.read_text() == str(os.getpid() + 1)
        assert not absent.exists()

    def test_pid_file_path_returns_expected_location(self, monkeypatch, tmp_path):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        if sys.platform == "win32":
            monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        path = _pid_file_path("sync-watch")
        assert path == tmp_path / "ai-cli-utils" / "sync-watch.pid"
