"""Which ``ai_cli`` modules this platform can import, and what a failed import tells the operator.

Depends on: nothing inside the package, so it stays importable while the rest of it is not.

``POSIX_ONLY_MODULES`` names every module that imports a POSIX-only stdlib module (``fcntl``,
``termios``, ``tty``, ``pty``, ...) at import time. A caller asks :func:`supported` before it
imports one, so on Windows nothing imports or calls them and the Windows path is taken instead.
``tests/test_launch_imports.py`` keeps the list honest in both directions: every other module must
import on the current platform, and a source scan rejects a new unguarded POSIX-only import from
any POSIX host, where the failure could not otherwise be seen.

:func:`install_changed_message` turns the other way an ``ai_cli`` import fails into one line. The
CLI imports most of its modules lazily, so when the tool is reinstalled while a command runs (an
``ai update`` in another terminal, say) a later import meets a half-written package and raises
``ModuleNotFoundError`` or ``ImportError`` from the middle of a launch. The entry point catches
that once, for every lazy import, and reports it with a retry hint instead of a traceback.
"""

from __future__ import annotations

import os

PACKAGE = "ai_cli"

POSIX_ONLY_MODULES = frozenset({"pty_host"})

INSTALL_CHANGED_EXIT = 1


def supported(module: str, *, os_name: str | None = None) -> bool:
    """Whether ``ai_cli.<module>`` can be imported on this platform (or on ``os_name``)."""
    return module not in POSIX_ONLY_MODULES or (os_name or os.name) == "posix"


def install_changed_message(exc: ImportError) -> str | None:
    """The one-line report for an ``ai_cli`` import that failed mid-command, or None for any other.

    An import failure outside the package (a third-party or stdlib module) is not this case and
    returns None, so it keeps its traceback.
    """
    name = exc.name or ""
    if name != PACKAGE and not name.startswith(f"{PACKAGE}."):
        return None
    return (
        f"could not load {name} ({exc}). The ai-cli-utils install probably changed while this "
        "command was running; re-run the command once the install finishes."
    )
