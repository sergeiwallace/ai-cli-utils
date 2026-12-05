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
        fake = self

        class Toast:
            def __init__(self, text_fields=None, **kwargs):
                self.text_fields = list(text_fields or [])
                self.launch_action = kwargs.get("launch_action")

        class WindowsToaster:
            def __init__(self, application_text: str) -> None:
                fake.toaster_names.append(application_text)

            def show_toast(self, toast) -> None:
                if error is not None:
                    raise error
                fake.shown.append(toast)

        self.Toast = Toast
        self.WindowsToaster = WindowsToaster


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
