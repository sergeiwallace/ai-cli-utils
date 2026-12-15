"""The configurable desktop-notification command, through Notifier, the CLI and the sync conflict path."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ai_cli import sync
from ai_cli.main import _cli_group
from ai_cli.notifications import NotificationResult, Notifier

_COMMAND = ["my-notifier", "--feature", "{feature}"]
_SRC = Path(__file__).resolve().parent.parent / "src" / "ai_cli"


class _Spawns:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.argv: list[list[str]] = []
        self.returncode = returncode
        self.stdout = stdout

    def __call__(self, argv, **kwargs):
        self.argv.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


@pytest.fixture(autouse=True)
def _no_host_webhook(monkeypatch):
    monkeypatch.delenv("DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL", raising=False)


@pytest.fixture
def spawns():
    recorder = _Spawns()
    with (
        patch("subprocess.run", side_effect=recorder),
        patch("shutil.which", side_effect=lambda name: f"/usr/local/bin/{name}"),
    ):
        yield recorder


def _notify(platform: str, cfg: dict, **kwargs) -> list[NotificationResult]:
    with patch.dict("os.environ", {}, clear=True), patch("sys.platform", platform):
        return Notifier(channels_config={"os_fallback": True, **cfg}).send("Title", "Body", **kwargs)


class TestConfiguredCommand:
    @pytest.mark.parametrize("platform", ["darwin", "linux"])
    def test_given_a_configured_command_when_notifying_then_it_runs_with_the_feature_title_and_body(
        self, spawns, platform
    ):
        results = _notify(platform, {"command": _COMMAND}, feature="quota")

        assert spawns.argv == [["my-notifier", "--feature", "quota", "Title", "Body"]]
        assert results == [NotificationResult(channel="os", success=True)]

    def test_given_a_configured_command_and_no_feature_when_notifying_then_the_feature_is_general(self, spawns):
        _notify("darwin", {"command": _COMMAND})

        assert spawns.argv == [["my-notifier", "--feature", "general", "Title", "Body"]]

    def test_given_a_configured_command_and_a_url_when_notifying_then_the_body_ends_with_the_url(self, spawns):
        _notify("darwin", {"command": _COMMAND}, url="https://example.com/a")

        assert spawns.argv[0][-1] == "Body\nhttps://example.com/a"

    def test_given_a_configured_command_that_is_not_installed_when_notifying_then_nothing_posts_and_it_says_so(
        self, spawns
    ):
        with patch("shutil.which", return_value=None):
            results = _notify("darwin", {"command": _COMMAND})

        assert spawns.argv == []
        assert [(r.channel, r.success) for r in results] == [("os", False)]
        assert "my-notifier" in (results[0].error or "")
        assert "not found" in (results[0].error or "")

    def test_given_a_command_that_exits_non_zero_when_notifying_then_the_failure_carries_its_code_and_line(self):
        recorder = _Spawns(returncode=1, stdout="verdict=skipped reason=muted\n")
        with patch("subprocess.run", side_effect=recorder), patch("shutil.which", return_value="/bin/my-notifier"):
            results = _notify("linux", {"command": _COMMAND})

        assert results[0].success is False
        assert results[0].error == "my-notifier exited 1: verdict=skipped reason=muted"

    def test_given_windows_and_a_configured_command_when_notifying_then_the_command_runs_and_no_toast_fires(
        self, spawns
    ):
        toasts = MagicMock()
        with patch.dict("sys.modules", {"windows_toasts": toasts}):
            results = _notify("win32", {"command": _COMMAND}, url="https://example.com/a")

        assert spawns.argv == [["my-notifier", "--feature", "general", "Title", "Body\nhttps://example.com/a"]]
        toasts.WindowsToaster.assert_not_called()
        assert results == [NotificationResult(channel="os", success=True)]

    def test_given_a_command_whose_program_starts_with_a_tilde_when_notifying_then_it_runs_from_the_home_dir(
        self, spawns
    ):
        with patch("os.path.expanduser", side_effect=lambda path: path.replace("~", "/home/user", 1)):
            _notify("linux", {"command": ["~/bin/my-notifier", "{feature}"]})

        assert spawns.argv == [[str(Path("/home/user/bin/my-notifier")), "general", "Title", "Body"]]

    @pytest.mark.parametrize(("platform", "program"), [("darwin", "osascript"), ("linux", "notify-send")])
    def test_given_no_command_when_notifying_then_the_native_banner_fires_as_before(self, spawns, platform, program):
        _notify(platform, {"command": []})

        assert [argv[0] for argv in spawns.argv] == [program]


class TestNotificationsSendCommand:
    def test_given_a_feature_option_when_sending_then_the_configured_command_gets_that_feature(self, spawns):
        config = {"notifications": {"command": _COMMAND}}
        with patch("ai_cli.config.load_config", return_value=config), patch("sys.platform", "linux"):
            result = CliRunner().invoke(_cli_group, ["notifications", "send", "-t", "T", "-b", "B", "-f", "quota"])

        assert result.exit_code == 0, result.output
        assert spawns.argv == [["my-notifier", "--feature", "quota", "T", "B"]]

    def test_given_a_configured_command_that_is_missing_when_sending_then_it_fails_naming_the_command(self, spawns):
        config = {"notifications": {"command": _COMMAND}}
        with (
            patch("ai_cli.config.load_config", return_value=config),
            patch("sys.platform", "darwin"),
            patch("shutil.which", return_value=None),
        ):
            result = CliRunner().invoke(_cli_group, ["notifications", "send", "-t", "T", "-b", "B"])

        assert result.exit_code == 1
        assert "my-notifier" in result.output
        assert spawns.argv == []


class TestSyncConflictNotification:
    def _conflict(self, tmp_path, platform: str, cfg: dict) -> None:
        with (
            patch("ai_cli.config.load_config", return_value={"notifications": cfg}),
            patch.object(sync, "CONFLICT_LOG", tmp_path / "conflicts.log"),
            patch("sys.platform", platform),
        ):
            sync.notify_conflicts(["memory/MEMORY.md"])

    @pytest.mark.parametrize("platform", ["darwin", "linux"])
    def test_given_a_configured_command_when_a_conflict_is_found_then_it_runs_with_the_build_feature(
        self, spawns, tmp_path, platform
    ):
        self._conflict(tmp_path, platform, {"command": _COMMAND})

        [argv] = spawns.argv
        assert argv[:4] == ["my-notifier", "--feature", "build", "ai sync: conflict detected"]
        assert argv[4].splitlines()[0] == "memory/MEMORY.md"
        assert argv[4].endswith(str(tmp_path / "conflicts.log"))

    def test_given_macos_and_no_command_when_a_conflict_is_found_then_the_shared_banner_carries_title_and_body(
        self, spawns, tmp_path
    ):
        self._conflict(tmp_path, "darwin", {})

        [argv] = spawns.argv
        assert argv[0] == "osascript"
        assert argv[-2] == "ai sync: conflict detected"
        assert argv[-1].startswith("memory/MEMORY.md\nReview .conflict files or check ")

    @pytest.mark.parametrize("platform", ["linux", "win32"])
    def test_given_no_command_off_macos_when_a_conflict_is_found_then_nothing_posts(self, spawns, tmp_path, platform):
        toasts = MagicMock()
        with patch.dict("sys.modules", {"windows_toasts": toasts}):
            self._conflict(tmp_path, platform, {})

        assert spawns.argv == []
        toasts.WindowsToaster.assert_not_called()

    def test_given_windows_and_a_configured_command_when_a_conflict_is_found_then_the_command_runs(
        self, spawns, tmp_path
    ):
        toasts = MagicMock()
        with patch.dict("sys.modules", {"windows_toasts": toasts}):
            self._conflict(tmp_path, "win32", {"command": _COMMAND})

        assert [argv[:4] for argv in spawns.argv] == [
            ["my-notifier", "--feature", "build", "ai sync: conflict detected"]
        ]
        toasts.WindowsToaster.assert_not_called()

    def test_given_a_configured_command_that_is_missing_when_a_conflict_is_found_then_it_warns_and_posts_nothing(
        self, spawns, tmp_path, capsys
    ):
        with patch("shutil.which", return_value=None):
            self._conflict(tmp_path, "darwin", {"command": _COMMAND})

        assert spawns.argv == []
        assert "my-notifier" in capsys.readouterr().err


@pytest.mark.parametrize("module", ["notifications.py", "sync.py"])
@pytest.mark.parametrize("text", ["osascript", "display notification"])
def test_given_the_notifier_and_sync_sources_when_read_then_neither_posts_a_banner_itself(module, text):
    assert text not in (_SRC / module).read_text(encoding="utf-8")
