"""Tests for notifications module — Notifier, channel drivers, NotificationManager."""

import json
import logging
import os
import sys
import types
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai_cli.notifications import (
    NotificationManager,
    NotificationResult,
    Notifier,
    _send_discord,
    _send_os_notification,
)

_ENV_KEYS = ("DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL",)


def _clear_env(base: dict | None = None) -> dict:
    import os

    env = {k: v for k, v in os.environ.items() if k not in _ENV_KEYS}
    if base:
        env.update(base)
    return env


class TestNotificationResult:
    def test_when_created_then_fields_set(self):
        r = NotificationResult(channel="discord", success=True, status_code=200)
        assert r.channel == "discord"
        assert r.success is True
        assert r.status_code == 200
        assert r.error is None

    def test_when_failure_then_error_field_set(self):
        r = NotificationResult(channel="discord", success=False, error="timeout")
        assert r.success is False
        assert r.error == "timeout"


class TestNotifierResolveChannels:
    def test_when_no_env_vars_then_no_channels(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={})
            assert n._resolve_channels(None) == []

    def test_when_discord_url_env_set_then_discord_available(self):
        env = _clear_env({"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": "https://discord.com/api/webhooks/1/x"})
        with patch.dict("os.environ", env, clear=True):
            n = Notifier(channels_config={})
            assert "discord" in n._resolve_channels(None)

    def test_when_discord_disabled_in_config_then_excluded(self):
        env = _clear_env({"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": "https://discord.com/api/webhooks/1/x"})
        with patch.dict("os.environ", env, clear=True):
            n = Notifier(channels_config={"discord": {"enabled": False}})
            assert "discord" not in n._resolve_channels(None)

    def test_given_discord_configured_when_requested_channels_exclude_it_then_none_resolved(self):
        env = _clear_env({"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": "https://discord.com/api/webhooks/1/x"})
        with patch.dict("os.environ", env, clear=True):
            n = Notifier(channels_config={})
            assert n._resolve_channels(["os"]) == []
            assert n._resolve_channels(["discord"]) == ["discord"]


class TestNotifierSend:
    def test_when_no_channels_then_os_fallback_fires(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={"os_fallback": True})
            with patch("ai_cli.notifications._send_os_notification") as mock_os:
                mock_os.return_value = NotificationResult(channel="os", success=True)
                results = n.send("Test", "Body")
        mock_os.assert_called_once()
        assert any(r.channel == "os" for r in results)

    def test_when_os_fallback_disabled_and_no_channels_then_no_results(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={"os_fallback": False})
            results = n.send("Test", "Body")
        assert results == []

    def test_when_discord_succeeds_then_no_os_fallback(self):
        env = _clear_env({"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": "https://discord.com/api/webhooks/1/x"})
        with patch.dict("os.environ", env, clear=True):
            n = Notifier(channels_config={"os_fallback": True})
            with (
                patch("ai_cli.notifications._send_discord") as mock_discord,
                patch("ai_cli.notifications._send_os_notification") as mock_os,
            ):
                mock_discord.return_value = NotificationResult(channel="discord", success=True)
                results = n.send("Test", "Body")
        mock_os.assert_not_called()
        assert any(r.channel == "discord" and r.success for r in results)

    def test_when_all_primaries_fail_then_os_fallback_fires(self):
        env = _clear_env({"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": "https://discord.com/api/webhooks/1/x"})
        with patch.dict("os.environ", env, clear=True):
            n = Notifier(channels_config={"os_fallback": True})
            with (
                patch("ai_cli.notifications._send_discord") as mock_discord,
                patch("ai_cli.notifications._send_os_notification") as mock_os,
            ):
                mock_discord.return_value = NotificationResult(channel="discord", success=False, error="fail")
                mock_os.return_value = NotificationResult(channel="os", success=True)
                n.send("Test", "Body")
        mock_os.assert_called_once()

    def test_when_send_called_then_logs_to_db(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={"os_fallback": True})
            with (
                patch("ai_cli.notifications._send_os_notification") as mock_os,
                patch("ai_cli.notifications.Notifier._log") as mock_log,
            ):
                mock_os.return_value = NotificationResult(channel="os", success=True)
                n.send("Test", "Body", source="test-source")
        mock_log.assert_called_once()
        call_args = mock_log.call_args
        assert call_args[0][5] == "test-source"  # source arg (positional index 5)

    def test_when_log_db_raises_then_send_does_not_crash(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={"os_fallback": True})
            with (
                patch("ai_cli.notifications._send_os_notification") as mock_os,
                patch("ai_cli.quota_db.log_notification", side_effect=RuntimeError("db error")),
            ):
                mock_os.return_value = NotificationResult(channel="os", success=True)
                results = n.send("Test", "Body")
        assert len(results) > 0  # delivery still happened


class TestNotifierListChannels:
    def test_when_discord_url_set_then_discord_shows_enabled(self):
        env = _clear_env({"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": "https://discord.com/api/webhooks/1/x"})
        with patch.dict("os.environ", env, clear=True):
            n = Notifier(channels_config={})
            channels = n.list_channels()
        discord = next(c for c in channels if c["name"] == "discord")
        assert discord["enabled"] is True
        assert discord["credentials"]["webhook_url"] == "set"

    def test_when_no_credentials_then_shows_missing(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={})
            channels = n.list_channels()
        discord = next(c for c in channels if c["name"] == "discord")
        assert discord["enabled"] is False
        assert discord["credentials"]["webhook_url"] == "missing"

    def test_given_any_config_when_listing_channels_then_only_discord_and_os_are_listed(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={})
            channels = n.list_channels()
        assert [c["name"] for c in channels] == ["discord", "os"]

    def test_os_channel_has_no_credentials(self):
        with patch.dict("os.environ", _clear_env(), clear=True):
            n = Notifier(channels_config={})
            channels = n.list_channels()
        os_ch = next(c for c in channels if c["name"] == "os")
        assert os_ch["credentials"] == {}


class TestSendDiscord:
    def _make_request_capture(self):
        captured = []

        class FakeReq:
            def __init__(self, url, data, headers, method):
                captured.append({"url": url, "payload": json.loads(data.decode()), "headers": headers})

        return captured, FakeReq

    def test_when_discord_url_then_posts_content_field(self):
        captured, FakeReq = self._make_request_capture()
        with (
            patch("urllib.request.Request", side_effect=FakeReq),
            patch("ai_cli.notifications._open_no_redirect"),
        ):
            _send_discord("https://discord.com/api/webhooks/1/x", "Title", "Body", "default")
        assert captured and "content" in captured[0]["payload"]
        assert "text" not in captured[0]["payload"]

    def test_when_discordapp_url_then_posts_content_field(self):
        captured, FakeReq = self._make_request_capture()
        with (
            patch("urllib.request.Request", side_effect=FakeReq),
            patch("ai_cli.notifications._open_no_redirect"),
        ):
            _send_discord("https://discordapp.com/api/webhooks/1/x", "Title", "Body", "default")
        assert captured and "content" in captured[0]["payload"]
        assert "text" not in captured[0]["payload"]

    def test_when_slack_url_then_posts_text_field(self):
        captured, FakeReq = self._make_request_capture()
        with (
            patch("urllib.request.Request", side_effect=FakeReq),
            patch("ai_cli.notifications._open_no_redirect"),
        ):
            _send_discord("https://hooks.slack.com/test", "Title", "Body", "default")
        assert captured and "text" in captured[0]["payload"]

    def test_when_urlopen_succeeds_then_returns_success(self):
        mock_resp = MagicMock()
        mock_resp.status = 200
        with (
            patch("urllib.request.Request"),
            patch("ai_cli.notifications._open_no_redirect", return_value=mock_resp),
        ):
            r = _send_discord("https://discord.com/api/webhooks/1/x", "Title", "Body", "default")
        assert r.success is True
        assert r.status_code == 200

    def test_when_urlopen_raises_http_error_then_returns_failure_with_status(self):
        err = urllib.error.HTTPError("url", 403, "Forbidden", Message(), None)
        with (
            patch("urllib.request.Request"),
            patch("ai_cli.notifications._open_no_redirect", side_effect=err),
        ):
            r = _send_discord("https://discord.com/api/webhooks/1/x", "Title", "Body", "default")
        assert r.success is False
        assert r.status_code == 403

    def test_when_network_error_then_returns_failure(self):
        with (
            patch("urllib.request.Request"),
            patch("ai_cli.notifications._open_no_redirect", side_effect=OSError("network")),
        ):
            r = _send_discord("https://discord.com/api/webhooks/1/x", "Title", "Body", "default")
        assert r.success is False
        assert r.channel == "discord"

    def test_when_user_agent_header_set(self):
        captured, FakeReq = self._make_request_capture()
        with (
            patch("urllib.request.Request", side_effect=FakeReq),
            patch("ai_cli.notifications._open_no_redirect"),
        ):
            _send_discord("https://discord.com/api/webhooks/1/x", "Title", "Body", "default")
        assert captured[0]["headers"].get("User-Agent") == "ai-cli-utils/1.0"


class TestSendOsNotification:
    def test_when_darwin_then_calls_osascript(self):
        with (
            patch("sys.platform", "darwin"),
            patch("subprocess.run") as mock_run,
        ):
            r = _send_os_notification("Title", "Body")
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0][0] == "osascript"
        assert r.success is True

    def test_given_applescript_expression_when_darwin_then_data_is_only_argv(self):
        body = 'x" & (do shell script "touch marker") & "'
        with patch("sys.platform", "darwin"), patch("subprocess.run") as mock_run:
            _send_os_notification("Title", body)
        command = mock_run.call_args.args[0]
        assert command[2] == "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
        assert command[-2:] == ["Title", body]
        assert body not in command[2]

    def test_when_linux_then_calls_notify_send(self):
        with (
            patch("sys.platform", "linux"),
            patch("subprocess.run") as mock_run,
        ):
            r = _send_os_notification("Title", "Body")
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0][0] == "notify-send"
        assert r.success is True

    def test_when_subprocess_raises_then_returns_failure(self):
        with (
            patch("sys.platform", "linux"),
            patch("subprocess.run", side_effect=FileNotFoundError("not found")),
        ):
            r = _send_os_notification("Title", "Body")
        assert r.success is False
        assert r.channel == "os"

    def test_given_darwin_when_notifying_then_osascript_gets_the_same_arguments_as_before(self):
        with patch("sys.platform", "darwin"), patch("subprocess.run") as mock_run:
            _send_os_notification("Title", "Body")
        mock_run.assert_called_once_with(
            [
                "osascript",
                "-e",
                "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                "Title",
                "Body",
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )

    def test_given_linux_when_notifying_then_notify_send_gets_the_same_arguments_as_before(self):
        with patch("sys.platform", "linux"), patch("subprocess.run") as mock_run:
            _send_os_notification("Title", "Body")
        mock_run.assert_called_once_with(["notify-send", "Title", "Body"], capture_output=True, timeout=5, check=False)

    def test_given_win32_when_notifying_then_one_toast_carries_title_and_body(self):
        fake = _FakeWindowsToasts()
        with patch("sys.platform", "win32"), patch.dict("sys.modules", {"windows_toasts": fake}):
            r = _send_os_notification("Alert", "Details")
        assert r == NotificationResult(channel="os", success=True)
        assert [t.text_fields for t in fake.shown] == [["Alert", "Details"]]
        assert fake.toaster_names == ["ai-cli-utils"]

    def test_given_win32_without_windows_toasts_when_notifying_then_failure_names_the_package(self):
        with patch("sys.platform", "win32"), patch.dict("sys.modules", {"windows_toasts": None}):
            r = _send_os_notification("Alert", "Details")
        assert r.channel == "os"
        assert r.success is False
        assert r.error is not None
        assert "windows-toasts" in r.error

    def test_given_win32_without_windows_toasts_when_notifier_sends_then_os_channel_is_logged_failed(self):
        with (
            patch.dict("os.environ", _clear_env(), clear=True),
            patch("sys.platform", "win32"),
            patch.dict("sys.modules", {"windows_toasts": None}),
            patch("ai_cli.quota_db.log_notification") as log,
        ):
            results = Notifier(channels_config={"os_fallback": True}).send("Alert", "Details")
        assert [(r.channel, r.success) for r in results] == [("os", False)]
        assert log.call_args.kwargs["channels_failed"] == ["os"]
        assert log.call_args.kwargs["channels_succeeded"] == []

    def test_given_win32_when_show_toast_raises_then_failure_carries_the_exception_text(self):
        fake = _FakeWindowsToasts(error=OSError("toast platform unavailable"))
        with patch("sys.platform", "win32"), patch.dict("sys.modules", {"windows_toasts": fake}):
            r = _send_os_notification("Alert", "Details")
        assert r.channel == "os"
        assert r.success is False
        assert r.error is not None
        assert "toast platform unavailable" in r.error

    def test_given_win32_when_notifying_then_no_subprocess_is_run(self):
        fake = _FakeWindowsToasts()
        with (
            patch("sys.platform", "win32"),
            patch.dict("sys.modules", {"windows_toasts": fake}),
            patch("subprocess.run") as mock_run,
        ):
            _send_os_notification("Alert", "Body")
        mock_run.assert_not_called()

    @pytest.mark.skipif(
        sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true",
        reason="raises a real toast, so only on the Windows CI job, where no operator's desktop is reached",
    )
    def test_given_the_windows_ci_job_when_the_real_library_shows_a_toast_then_the_result_is_clean(self):
        with patch.dict("sys.modules"):
            del sys.modules["windows_toasts"]
            r = _send_os_notification("ai-cli-utils CI", "Windows-Toasts smoke test")
        print(f"real toast result: success={r.success} error={r.error!r}")
        assert r.channel == "os"
        assert r.success is True or (r.error and "windows-toasts is not installed" not in r.error)


def test_given_plaintext_or_userinfo_endpoint_when_sending_then_request_is_not_constructed():
    for endpoint in ("http://example.com/hook", "https://token@example.com/hook", "https://éxample.com/hook"):
        with patch("urllib.request.Request") as request:
            result = _send_discord(endpoint, "Title", "Body", "default")
        assert result.success is False
        request.assert_not_called()


class TestRetiredNtfySection:
    def test_given_config_with_ntfy_section_when_sending_then_nothing_reaches_ntfy_and_nothing_is_logged(self, caplog):
        leftover = {
            "notifications": {
                "os_fallback": True,
                "ntfy": {"enabled": True, "base_url": "https://ntfy.example.com", "topic": "alerts", "token": "tk"},
            }
        }
        env = _clear_env({"NTFY_BASE_URL": "https://ntfy.example.com", "NTFY_TOPIC": "alerts"})
        caplog.set_level(logging.DEBUG)
        with (
            patch.dict("os.environ", env, clear=True),
            patch("ai_cli.config.load_config", return_value=leftover),
            patch("urllib.request.Request") as request,
            patch("ai_cli.notifications._send_os_notification") as mock_os,
            patch("ai_cli.notifications.Notifier._log"),
        ):
            mock_os.return_value = NotificationResult(channel="os", success=True)
            n = Notifier()
            results = n.send("Title", "Body", channels=["ntfy"])
            listed = [c["name"] for c in n.list_channels()]
        request.assert_not_called()
        assert [r.channel for r in results] == ["os"]
        assert "ntfy" not in listed
        assert "ntfy" not in caplog.text.lower()


class _FakeWindowsToasts(types.ModuleType):
    """Stands in for the ``windows_toasts`` module and records every toast it is asked to show."""

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__("windows_toasts")
        self.shown: list = []
        self.toaster_names: list[str] = []
        self.toasters: list[tuple] = []
        fake = self

        class Toast:
            def __init__(self, text_fields=None, **kwargs):
                self.kwargs = {"text_fields": text_fields, **kwargs}
                self.text_fields = list(text_fields or [])
                self.launch_action = kwargs.get("launch_action")

        class WindowsToaster:
            def __init__(self, application_text: str) -> None:
                fake.toaster_names.append(application_text)
                fake.toasters.append(("WindowsToaster", application_text))

            def show_toast(self, toast) -> None:
                if error is not None:
                    raise error
                fake.shown.append(toast)

        class InteractableWindowsToaster(WindowsToaster):
            def __init__(self, application_text: str, notifier_aumid: str | None = None) -> None:
                fake.toaster_names.append(application_text)
                fake.toasters.append(("InteractableWindowsToaster", application_text, notifier_aumid))

        self.Toast = Toast
        self.WindowsToaster = WindowsToaster
        self.InteractableWindowsToaster = InteractableWindowsToaster


_WEBHOOK = "https://discord.com/api/webhooks/1/x"
_LINK = "https://example.com/pr/1"
_OSASCRIPT = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"


class _Wire:
    """Everything the channels put on the wire for one ``Notifier.send``: webhook bytes, argv, toasts."""

    def __init__(self) -> None:
        self.posts: list[bytes] = []
        self.argv: list[list[str]] = []
        self.toasts = _FakeWindowsToasts()


@pytest.fixture
def wire():
    """Capture every channel's output at the library boundary; the Notifier code runs for real."""
    captured = _Wire()

    def fake_request(url, data, headers, method):
        captured.posts.append(data)
        return MagicMock()

    def fake_run(argv, **kwargs):
        captured.argv.append(argv)
        return MagicMock(returncode=0)

    with (
        patch("urllib.request.Request", side_effect=fake_request),
        patch("ai_cli.notifications._open_no_redirect", return_value=MagicMock(status=204)),
        patch("subprocess.run", side_effect=fake_run),
        patch.dict("sys.modules", {"windows_toasts": captured.toasts}),
    ):
        yield captured


def _send(platform: str, cfg: dict, *, webhook: str = "", **kwargs) -> list[NotificationResult]:
    env = _clear_env({"DISCORD_AI_NOTIFICATIONS_BOT_WEB_HOOK_URL": webhook} if webhook else None)
    with patch.dict("os.environ", env, clear=True), patch("sys.platform", platform):
        return Notifier(channels_config=cfg).send("Title", "Body", **kwargs)


class TestUrlDeepLinks:
    def test_given_win32_when_sending_with_a_url_then_the_toast_launch_action_is_the_url(self, wire):
        results = _send("win32", {}, url=_LINK)

        assert [t.launch_action for t in wire.toasts.shown] == [_LINK]
        assert [t.text_fields for t in wire.toasts.shown] == [["Title", "Body"]]
        assert results == [NotificationResult(channel="os", success=True)]

    @pytest.mark.parametrize(("platform", "program"), [("darwin", "osascript"), ("linux", "notify-send")])
    def test_given_a_posix_desktop_when_sending_with_a_url_then_the_body_ends_with_a_line_holding_only_the_url(
        self, wire, platform, program
    ):
        _send(platform, {}, url=_LINK)

        [argv] = wire.argv
        assert argv[0] == program
        assert argv[-2] == "Title"
        assert argv[-1].splitlines()[-1] == _LINK
        assert argv[-1].startswith("Body")

    def test_given_the_discord_channel_when_sending_with_a_url_then_the_posted_text_ends_with_the_url(self, wire):
        results = _send("linux", {}, webhook=_WEBHOOK, url=_LINK)

        [post] = wire.posts
        assert json.loads(post)["content"].endswith(f"\n{_LINK}")
        assert [(r.channel, r.success) for r in results] == [("discord", True)]

    def test_given_a_scheme_outside_url_schemes_when_sending_then_no_channel_gets_the_link_and_each_error_names_it(
        self, wire
    ):
        with patch("ai_cli.notifications._open_no_redirect", side_effect=OSError("network down")):
            results = _send("win32", {"url_schemes": ["https"]}, webhook=_WEBHOOK, url="ftp://example.com/file")

        assert [t.launch_action for t in wire.toasts.shown] == [None]
        assert all("example.com" not in post.decode() for post in wire.posts)
        assert [r.channel for r in results] == ["discord", "os"]
        assert all(r.error and "'ftp'" in r.error for r in results)
        assert "network down" in (results[0].error or "")
        assert results[1].success is True

    @pytest.mark.parametrize(
        "link", ["https://example.com/a", "http://example.com/a", "file:///tmp/a.log", "vscode://file/a"]
    )
    def test_given_no_url_schemes_key_when_sending_a_default_scheme_then_the_toast_opens_it(self, wire, link):
        results = _send("win32", {}, url=link)

        assert [t.launch_action for t in wire.toasts.shown] == [link]
        assert results[0].error is None

    @pytest.mark.parametrize("link", ["ftp://example.com/a", "javascript:alert(1)", "example.com/no-scheme"])
    def test_given_no_url_schemes_key_when_sending_any_other_scheme_then_the_link_is_refused(self, wire, link):
        results = _send("win32", {}, url=link)

        assert [t.launch_action for t in wire.toasts.shown] == [None]
        assert results[0].success is True
        assert results[0].error and "url_schemes" in results[0].error

    def test_given_a_windows_app_id_when_sending_then_the_interactable_toaster_uses_that_aumid(self, wire):
        _send("win32", {"windows": {"app_id": "Example.App"}}, url=_LINK)

        assert wire.toasts.toasters == [("InteractableWindowsToaster", "ai-cli-utils", "Example.App")]
        assert [t.launch_action for t in wire.toasts.shown] == [_LINK]

    def test_given_an_empty_windows_app_id_when_sending_then_the_plain_toaster_is_used(self, wire):
        _send("win32", {"windows": {"app_id": ""}}, url=_LINK)

        assert wire.toasts.toasters == [("WindowsToaster", "ai-cli-utils")]

    @pytest.mark.parametrize(
        ("webhook", "expected"),
        [
            (_WEBHOOK, b'{"content": "\\u2139\\ufe0f **Title**\\nBody"}'),
            ("https://hooks.slack.com/services/x", b'{"text": "\\u2139\\ufe0f **Title**\\nBody"}'),
        ],
    )
    def test_given_no_url_when_a_webhook_sends_then_its_bytes_match_the_pre_url_output(self, wire, webhook, expected):
        results = _send("linux", {}, webhook=webhook)

        assert wire.posts == [expected]
        assert results == [NotificationResult(channel="discord", success=True, status_code=204)]

    @pytest.mark.parametrize(
        ("platform", "expected"),
        [
            ("darwin", [["osascript", "-e", _OSASCRIPT, "Title", "Body"]]),
            ("linux", [["notify-send", "Title", "Body"]]),
        ],
    )
    def test_given_no_url_when_a_posix_desktop_alert_fires_then_its_argv_matches_the_pre_url_output(
        self, wire, platform, expected
    ):
        results = _send(platform, {})

        assert wire.argv == expected
        assert results == [NotificationResult(channel="os", success=True)]

    def test_given_no_url_when_a_windows_toast_fires_then_it_matches_the_pre_url_output(self, wire):
        results = _send("win32", {})

        assert [t.kwargs for t in wire.toasts.shown] == [{"text_fields": ["Title", "Body"]}]
        assert wire.toasts.toasters == [("WindowsToaster", "ai-cli-utils")]
        assert results == [NotificationResult(channel="os", success=True)]

    def test_given_a_notification_sent_with_a_url_when_listing_the_log_then_its_row_shows_the_url(self, wire):
        from click.testing import CliRunner

        from ai_cli.main import _cli_group

        _send("linux", {}, url=_LINK, source="ci")
        _send("linux", {}, source="ci")

        result = CliRunner().invoke(_cli_group, ["notifications", "log"])

        assert result.exit_code == 0, result.output
        rows = [line for line in result.output.splitlines() if " ci " in line]
        assert len(rows) == 2
        assert sum(_LINK in row for row in rows) == 1

    def test_given_a_log_db_from_before_the_url_column_when_logging_a_url_then_the_column_is_added_and_holds_it(self):
        import sqlite3

        import ai_cli.quota_db as quota_db

        conn = sqlite3.connect(str(quota_db._get_quota_db_path()))
        conn.execute(
            """CREATE TABLE notification_log (
                id INTEGER PRIMARY KEY, fired_at TEXT NOT NULL, source TEXT NOT NULL, title TEXT NOT NULL,
                body TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'default', tags TEXT,
                channels_attempted TEXT NOT NULL, channels_succeeded TEXT NOT NULL, channels_failed TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO notification_log (fired_at, source, title, body, channels_attempted, channels_succeeded,"
            " channels_failed) VALUES ('2026-01-01T00:00:00Z', 'old', 'Old', 'Body', '[]', '[]', '[]')"
        )
        conn.commit()
        conn.close()

        with (
            patch.dict("os.environ", _clear_env(), clear=True),
            patch("sys.platform", "linux"),
            patch("subprocess.run"),
        ):
            Notifier(channels_config={}).send("New", "Body", url=_LINK, source="new")

        rows = {r["source"]: r for r in quota_db.query_notification_log()}
        assert rows["new"]["url"] == _LINK
        assert rows["old"]["url"] is None


class TestNotifierLog:
    def test_when_quota_db_raises_then_no_crash(self):
        n = Notifier(channels_config={})
        with patch("ai_cli.quota_db.log_notification", side_effect=RuntimeError("db error")):
            n._log("Title", "Body", "default", [], [], "test")  # must not raise


class TestNotificationManager:
    def test_is_suppressed_when_lock_exists_then_true(self, tmp_path):
        mgr = NotificationManager("test-session")
        mgr.lock_file = tmp_path / "test.lock"
        mgr.lock_file.touch()
        assert mgr._is_suppressed() is True

    def test_is_suppressed_when_no_lock_then_false(self, tmp_path):
        mgr = NotificationManager("test-session")
        mgr.lock_file = tmp_path / "nonexistent.lock"
        assert mgr._is_suppressed() is False

    def test_emit_badge_when_session_num_set_then_writes_escape(self, monkeypatch, capfd):
        monkeypatch.setenv("ITERM2_SESSION_NUM", "1")
        monkeypatch.setenv("LC_TERMINAL", "iTerm2")
        monkeypatch.delenv("TERM_PROGRAM", raising=False)
        monkeypatch.delenv("WT_SESSION", raising=False)
        mgr = NotificationManager("test-session")
        mgr.lock_file = Path("/tmp/nonexistent-lock-file-xyz.lock")
        mgr.emit_badge("done")
        captured = capfd.readouterr()
        assert "\033]1337;SetBadgeFormat=" in captured.err
        assert "\007" in captured.err

    def test_given_non_iterm2_terminal_when_emit_badge_runs_then_writes_nothing(self, monkeypatch, capfd):
        monkeypatch.setenv("ITERM2_SESSION_NUM", "1")
        monkeypatch.delenv("LC_TERMINAL", raising=False)
        monkeypatch.delenv("TERM_PROGRAM", raising=False)
        monkeypatch.delenv("WT_SESSION", raising=False)
        mgr = NotificationManager("test-session")
        mgr.lock_file = Path("/tmp/nonexistent-lock-file-xyz.lock")
        mgr.emit_badge("done")
        captured = capfd.readouterr()
        assert captured.err == ""

    def test_emit_badge_when_no_session_num_then_silent(self, monkeypatch, capfd):
        monkeypatch.delenv("ITERM2_SESSION_NUM", raising=False)
        mgr = NotificationManager("test-session")
        mgr.lock_file = Path("/tmp/nonexistent-lock-file-xyz.lock")
        mgr.emit_badge("done")
        captured = capfd.readouterr()
        assert captured.err == ""

    def test_emit_badge_when_suppressed_then_silent(self, monkeypatch, tmp_path, capfd):
        monkeypatch.setenv("ITERM2_SESSION_NUM", "1")
        mgr = NotificationManager("test-session")
        mgr.lock_file = tmp_path / "test.lock"
        mgr.lock_file.touch()
        mgr.emit_badge("done")
        captured = capfd.readouterr()
        assert captured.err == ""

    def test_emit_badge_encodes_message_as_base64(self, monkeypatch, capfd):
        import base64

        monkeypatch.setenv("ITERM2_SESSION_NUM", "1")
        monkeypatch.setenv("LC_TERMINAL", "iTerm2")
        monkeypatch.delenv("TERM_PROGRAM", raising=False)
        monkeypatch.delenv("WT_SESSION", raising=False)
        mgr = NotificationManager("test-session")
        mgr.lock_file = Path("/tmp/nonexistent-lock-file-xyz.lock")
        mgr.emit_badge("hello")
        captured = capfd.readouterr()
        expected = base64.b64encode("✓ hello".encode()).decode()
        assert expected in captured.err

    def test_notify_when_called_then_delegates_to_emit_badge(self, monkeypatch):
        monkeypatch.setenv("ITERM2_SESSION_NUM", "1")
        mgr = NotificationManager("test-session")
        mgr.lock_file = Path("/tmp/nonexistent-lock-file-xyz.lock")
        with patch.object(mgr, "emit_badge") as mock_badge:
            mgr.notify("task complete")
        mock_badge.assert_called_once_with("task complete")

    def test_notify_when_suppressed_then_emits_nothing(self, tmp_path, capfd):
        mgr = NotificationManager("test-session")
        mgr.lock_file = tmp_path / "test.lock"
        mgr.lock_file.touch()
        mgr.notify("task complete")
        captured = capfd.readouterr()
        assert captured.err == ""
