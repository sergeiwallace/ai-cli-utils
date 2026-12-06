"""`ai notifications send`, driven through the CLI with every channel captured at its library boundary.

The Notifier runs for real. The Discord webhook is captured at `urllib.request.Request`, the
POSIX desktop alert at `subprocess.run`, and the Windows toast through a stand-in
`windows_toasts` module, so the same tests run on Linux, macOS and Windows.
"""

from __future__ import annotations

import json
import re
import types
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ai_cli.main import _cli_group

TAGGED = re.compile(r"^\[[a-z0-9_-]+\] ")
_WEBHOOK = "https://discord.com/api/webhooks/1/x"
_LINK = "https://example.com"


class _FakeWindowsToasts(types.ModuleType):
    """Stands in for the ``windows_toasts`` module and records every toast it is asked to show."""

    def __init__(self) -> None:
        super().__init__("windows_toasts")
        self.shown: list = []
        self.error: Exception | None = None
        fake = self

        class Toast:
            def __init__(self, text_fields=None, **kwargs):
                self.text_fields = list(text_fields or [])
                self.launch_action = kwargs.get("launch_action")

        class WindowsToaster:
            def __init__(self, application_text: str, notifier_aumid: str | None = None) -> None:
                pass

            def show_toast(self, toast) -> None:
                if fake.error is not None:
                    raise fake.error
                fake.shown.append(toast)

        self.Toast = Toast
        self.WindowsToaster = WindowsToaster
        self.InteractableWindowsToaster = WindowsToaster


class _Wire:
    """What one CLI run put on the wire: webhook bodies, desktop-alert argv and toasts."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.argv: list[list[str]] = []
        self.toasts = _FakeWindowsToasts()
        self.webhook_error: Exception | None = None

    @property
    def sent_anything(self) -> bool:
        return bool(self.posts or self.argv or self.toasts.shown)


@pytest.fixture
def wire(tmp_path, monkeypatch):
    """An isolated config home, no webhook in the environment, and every channel captured."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setattr("ai_cli.config.get_xdg_config_home", lambda: config_home)
    monkeypatch.delenv("DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL", raising=False)
    captured = _Wire()

    def fake_request(url, data, headers, method):
        captured.posts.append(json.loads(data))
        return MagicMock()

    def fake_open(request, timeout):
        if captured.webhook_error is not None:
            raise captured.webhook_error
        return MagicMock(status=204)

    def fake_run(argv, **kwargs):
        captured.argv.append(argv)
        return MagicMock(returncode=0)

    with (
        patch("urllib.request.Request", side_effect=fake_request),
        patch("ai_cli.notifications._open_no_redirect", side_effect=fake_open),
        patch("ai_cli.notifications.subprocess.run", side_effect=fake_run),
        patch.dict("sys.modules", {"windows_toasts": captured.toasts}),
    ):
        yield captured


def _send(args: list[str], *, platform: str = "linux", webhook: bool = False):
    env = {"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": _WEBHOOK} if webhook else {}
    with patch("ai_cli.notifications.sys.platform", platform):
        return CliRunner().invoke(_cli_group, ["notifications", "send", *args], env=env)


def _log_rows(source: str) -> list[str]:
    result = CliRunner().invoke(_cli_group, ["notifications", "log", "-S", source])
    return [line for line in result.output.splitlines() if f" {source} " in line]


def test_given_a_webhook_when_sending_title_body_and_url_then_discord_posts_them_and_the_command_exits_0(wire):
    result = _send(["-t", "T", "-b", "B", "-u", _LINK], webhook=True)

    assert result.exit_code == 0, result.output
    [post] = wire.posts
    assert post["content"].splitlines() == ["ℹ️ **T**", "B", _LINK]
    assert not wire.toasts.shown and not wire.argv


def test_given_no_channel_on_windows_when_sending_with_a_url_then_the_toast_opens_it_and_the_command_exits_0(wire):
    result = _send(["-t", "T", "-b", "B", "-u", _LINK], platform="win32")

    assert result.exit_code == 0, result.output
    assert [(t.text_fields, t.launch_action) for t in wire.toasts.shown] == [(["T", "B"], _LINK)]


def test_given_long_option_names_when_sending_then_priority_and_source_reach_the_notification(wire):
    result = _send(
        ["--title", "T", "--body", "B", "--url", _LINK, "--priority", "urgent", "--source", "nightly-job"],
        webhook=True,
    )

    assert result.exit_code == 0, result.output
    assert wire.posts[0]["content"].startswith("\U0001f6a8 **T**")
    [row] = _log_rows("nightly-job")
    assert _LINK in row


def test_given_the_webhook_and_the_toast_both_fail_when_sending_then_it_exits_1_with_one_line_per_failed_channel(
    wire,
):
    wire.webhook_error = OSError("network down")
    wire.toasts.error = RuntimeError("no notification platform")

    result = _send(["-t", "T", "-b", "B"], platform="win32", webhook=True)

    assert result.exit_code == 1, result.output
    failed = [line for line in result.output.splitlines() if "failed" in line]
    assert len(failed) == 2
    assert any("discord" in line and "network down" in line for line in failed)
    assert any("os" in line and "no notification platform" in line for line in failed)


def test_given_no_channel_and_the_os_fallback_off_when_sending_then_it_exits_1_naming_that_nothing_was_attempted(
    wire, tmp_path
):
    (tmp_path / "config" / "config.toml").write_text("[notifications]\nos_fallback = false\n", encoding="utf-8")

    result = _send(["-t", "T", "-b", "B"])

    assert result.exit_code == 1, result.output
    assert "no channel" in result.output
    assert not wire.sent_anything


@pytest.mark.parametrize("args", [["-b", "B"], ["-t", "T"], []], ids=["no-title", "no-body", "neither"])
def test_given_a_missing_title_or_body_when_sending_then_it_exits_2_with_a_usage_error_and_sends_nothing(wire, args):
    result = _send([*args, "-S", "usage-check"], webhook=True)

    assert result.exit_code == 2, result.output
    assert "Missing option" in result.output
    assert not wire.sent_anything
    assert _log_rows("usage-check") == []


def test_given_channel_discord_when_discord_succeeds_then_only_discord_is_attempted(wire):
    result = _send(["-t", "T", "-b", "B", "-c", "discord"], webhook=True)

    assert result.exit_code == 0, result.output
    assert len(wire.posts) == 1
    assert not wire.argv and not wire.toasts.shown


def test_given_channel_discord_when_discord_fails_then_the_os_fallback_fires(wire):
    wire.webhook_error = OSError("network down")

    result = _send(["-t", "T", "-b", "B", "--channel", "discord"], webhook=True)

    assert result.exit_code == 0, result.output
    assert len(wire.posts) == 1
    assert [argv[0] for argv in wire.argv] == ["notify-send"]


def test_given_channel_os_when_a_webhook_is_configured_then_discord_is_not_attempted(wire):
    result = _send(["-t", "T", "-b", "B", "-c", "os"], webhook=True)

    assert result.exit_code == 0, result.output
    assert wire.posts == []
    assert [argv[0] for argv in wire.argv] == ["notify-send"]


def test_given_an_unknown_channel_when_sending_then_it_exits_2_and_sends_nothing(wire):
    result = _send(["-t", "T", "-b", "B", "-c", "carrier-pigeon"], webhook=True)

    assert result.exit_code == 2, result.output
    assert not wire.sent_anything


@pytest.mark.parametrize(
    ("args", "webhook_error", "exit_code"),
    [
        (["-t", "T", "-b", "B", "-u", _LINK], None, 0),
        (["-t", "T", "-b", "B", "-u", "ftp://example.com/file"], None, 0),
        (["-t", "T", "-b", "B", "-c", "discord"], OSError("network down"), 0),
    ],
    ids=["sent", "link-refused", "fallback"],
)
def test_given_a_send_when_it_runs_then_every_output_line_is_tagged(wire, args, webhook_error, exit_code):
    wire.webhook_error = webhook_error

    result = _send(args, webhook=True)

    assert result.exit_code == exit_code, result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert lines
    assert [line for line in lines if not TAGGED.match(line)] == []


def test_given_every_channel_fails_when_sending_then_every_output_line_is_tagged(wire):
    wire.webhook_error = OSError("network down")
    wire.toasts.error = RuntimeError("no notification platform")

    result = _send(["-t", "T", "-b", "B"], platform="win32", webhook=True)

    assert result.exit_code == 1, result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert [line for line in lines if not TAGGED.match(line)] == []


def test_given_a_refused_url_scheme_when_sending_then_the_output_names_the_scheme(wire):
    result = _send(["-t", "T", "-b", "B", "-u", "ftp://example.com/file"], webhook=True)

    assert result.exit_code == 0, result.output
    assert "'ftp'" in result.output
    assert "example.com" not in wire.posts[0]["content"]
