"""Tests for memory watch daemon."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from watchdog.events import FileCreatedEvent, FileModifiedEvent

from ai_cli.memory import MemoryFileHandler, _find_memory_dirs

_MEMORY_MD = "/home/user/.claude/projects/abc/memory/MEMORY.md"


def _handler(started: list, settled: list) -> MemoryFileHandler:
    return MemoryFileHandler(on_write_start=started.append, on_write_settle=lambda: settled.append(True))


class TestMemoryFileHandler:
    def test_given_file_events_when_handled_then_only_a_modified_memory_md_starts_a_dream(self):
        rows = [
            (FileModifiedEvent(_MEMORY_MD), True),
            (FileModifiedEvent("/home/user/.claude/projects/abc/config.json"), False),
            (FileCreatedEvent(_MEMORY_MD), False),
        ]
        got = []
        for event, _ in rows:
            started: list = []
            handler = _handler(started, [])
            handler.on_modified(event)
            got.append((event, handler.dreaming and started == [event.src_path]))
        assert got == rows

    def test_given_repeated_writes_when_checking_settle_then_one_dream_starts_and_ends_after_the_debounce(self):
        started: list = []
        settled: list = []
        handler = _handler(started, settled)
        handler._debounce_s = 999.0
        handler.check_settle()  # not dreaming: nothing to settle
        assert settled == []
        for _ in range(3):
            handler.on_modified(FileModifiedEvent(_MEMORY_MD))
        assert started == [_MEMORY_MD]
        handler.check_settle()  # still inside the debounce window
        assert (handler.dreaming, settled) == (True, [])
        handler._debounce_s = 0.0
        handler.check_settle()
        assert (handler.dreaming, settled) == (False, [True])


def test_given_a_projects_tree_when_finding_memory_dirs_then_memory_subdirs_win_and_bare_memory_md_falls_back(
    tmp_path,
):
    with patch.object(Path, "home", return_value=tmp_path):
        assert _find_memory_dirs() == []
    cc_projects = tmp_path / ".claude" / "projects"
    with_subdir = cc_projects / "with-subdir"
    (with_subdir / "memory").mkdir(parents=True)
    (with_subdir / "memory" / "MEMORY.md").write_text("test")
    bare = cc_projects / "bare"
    bare.mkdir()
    (bare / "MEMORY.md").write_text("# Memory")
    (cc_projects / "neither").mkdir()
    (cc_projects / "some-file.txt").write_text("not a dir")
    with patch.object(Path, "home", return_value=tmp_path):
        assert sorted(_find_memory_dirs()) == sorted([with_subdir / "memory", bare])


class TestMemoryWatch:
    def test_memory_watch_when_already_running_then_returns_2(self):
        with patch("ai_cli.sync._acquire_pid_file", return_value=False):
            from ai_cli.memory import memory_watch

            result = memory_watch()
        assert result == 2

    def test_memory_watch_when_nats_unavailable_then_returns_1(self):
        mock_client = MagicMock()
        mock_client.nc = None

        async def fake_connect():
            pass  # nc stays None

        mock_client.connect = fake_connect

        with (
            patch("ai_cli.sync._acquire_pid_file", return_value=True),
            patch("ai_cli.sync._holds_pid_file", return_value=True),
            patch("ai_cli.sync._release_pid_file"),
            patch("ai_cli.messaging.NATSClient", return_value=mock_client),
        ):
            from ai_cli.memory import memory_watch

            result = memory_watch()
        assert result == 1

    def test_memory_watch_when_no_memory_dirs_then_returns_1(self):
        mock_client = MagicMock()
        mock_client.nc = None

        async def fake_connect():
            mock_client.nc = MagicMock()

        async def fake_close():
            pass

        mock_client.connect = fake_connect
        mock_client.close = MagicMock(side_effect=fake_close)

        with (
            patch("ai_cli.sync._acquire_pid_file", return_value=True),
            patch("ai_cli.sync._holds_pid_file", return_value=True),
            patch("ai_cli.sync._release_pid_file") as mock_release,
            patch("ai_cli.messaging.NATSClient", return_value=mock_client),
            patch("ai_cli.memory._find_memory_dirs", return_value=[]),
        ):
            from ai_cli.memory import memory_watch

            result = memory_watch()
        assert result == 1
        mock_release.assert_called_with("memory-watch")

    def test_memory_watch_when_interrupt_then_returns_0(self, tmp_path):
        mock_client = MagicMock()
        mock_client.nc = None

        async def fake_connect():
            mock_client.nc = MagicMock()

        async def fake_close():
            pass

        mock_client.connect = fake_connect
        mock_client.close = MagicMock(side_effect=fake_close)

        mock_observer = MagicMock()

        def fake_sleep(_interval):
            raise KeyboardInterrupt

        with (
            patch("ai_cli.sync._acquire_pid_file", return_value=True),
            patch("ai_cli.sync._holds_pid_file", return_value=True),
            patch("ai_cli.sync._release_pid_file") as mock_release,
            patch("ai_cli.messaging.NATSClient", return_value=mock_client),
            patch("ai_cli.memory._find_memory_dirs", return_value=[tmp_path]),
            patch("ai_cli.memory.Observer", return_value=mock_observer),
            patch("time.sleep", fake_sleep),
        ):
            from ai_cli.memory import memory_watch

            result = memory_watch()
        assert result == 0
        mock_observer.start.assert_called_once()
        mock_observer.stop.assert_called_once()
        mock_observer.join.assert_called_once()
        mock_release.assert_called_with("memory-watch")

    def test_given_publish_working_or_failing_when_a_dream_starts_and_settles_then_both_events_go_out_or_are_logged(
        self, tmp_path, capsys
    ):
        rows = [False, True]
        original_init = MemoryFileHandler.__init__
        wrong = []
        for raises in rows:
            mock_client = MagicMock()
            mock_client.nc = None

            async def fake_connect(mock_client=mock_client):
                mock_client.nc = MagicMock()

            async def fake_publish(*args, raises=raises, **kwargs):
                if raises:
                    raise Exception("publish error")

            async def fake_close():
                pass

            mock_client.connect = fake_connect
            mock_client.publish = MagicMock(side_effect=fake_publish)
            mock_client.close = MagicMock(side_effect=fake_close)

            captured_callbacks = []

            def capturing_init(self, on_write_start, on_write_settle, _captured=captured_callbacks):
                _captured.append((on_write_start, on_write_settle))
                original_init(self, on_write_start, on_write_settle)

            sleeps = {"n": 0}

            def fake_sleep(_, _captured=captured_callbacks, _sleeps=sleeps):
                _sleeps["n"] += 1
                if _sleeps["n"] == 1 and _captured:
                    on_start, on_settle = _captured[0]
                    on_start("/path/to/MEMORY.md")
                    on_settle()
                raise KeyboardInterrupt

            with (
                patch("ai_cli.sync._acquire_pid_file", return_value=True),
                patch("ai_cli.sync._holds_pid_file", return_value=True),
                patch("ai_cli.sync._release_pid_file"),
                patch("ai_cli.messaging.NATSClient", return_value=mock_client),
                patch("ai_cli.memory._find_memory_dirs", return_value=[tmp_path]),
                patch("ai_cli.memory.Observer", return_value=MagicMock()),
                patch("ai_cli.memory.MemoryFileHandler.__init__", capturing_init),
                patch("time.sleep", fake_sleep),
            ):
                from ai_cli.memory import memory_watch

                memory_watch()

            subjects = [call.args[0] for call in mock_client.publish.call_args_list]
            err = capsys.readouterr().err
            attempted = {"memory.dream.started", "memory.dream.completed"} <= set(subjects)
            if not attempted or ("failed to publish" in err) is not raises:
                wrong.append((raises, subjects, err))
        assert wrong == []
