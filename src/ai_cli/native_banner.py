"""The operating system's own desktop banner, used when no notification command is configured.

- macOS: osascript
- Windows: a Windows-Toasts toast, raised in-process. ``url`` becomes the toast's
  ``launch_action``, which Windows opens on click after this process has exited. A
  non-empty ``app_id`` (a registered AUMID) selects ``InteractableWindowsToaster``.
- Linux/other: notify-send
"""

from __future__ import annotations

import subprocess
import sys

_MACOS_SCRIPT = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"


def post_native_banner(title: str, body: str, url: str | None = None, app_id: str = "") -> str | None:
    """Show one banner; return ``None`` once it is handed off, or the reason it could not be.

    ``body`` is shown as given; a spawn error propagates to the caller.
    """
    if sys.platform == "darwin":
        subprocess.run(["osascript", "-e", _MACOS_SCRIPT, title, body], capture_output=True, timeout=5, check=False)
    elif sys.platform == "win32":
        try:
            from windows_toasts import InteractableWindowsToaster, Toast, WindowsToaster
        except ImportError as exc:
            return f"windows-toasts is not installed: {exc}"
        toaster = InteractableWindowsToaster("ai-cli-utils", app_id) if app_id else WindowsToaster("ai-cli-utils")
        toast = Toast(text_fields=[title, body], launch_action=url) if url else Toast(text_fields=[title, body])
        toaster.show_toast(toast)
    else:
        subprocess.run(["notify-send", title, body], capture_output=True, timeout=5, check=False)
    return None
