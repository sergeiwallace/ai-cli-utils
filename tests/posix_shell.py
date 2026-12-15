r"""Resolve the bash a test should run, by absolute path.

On Windows ``subprocess.run(["bash", ...])`` does not search PATH first:
``CreateProcess`` looks in ``System32`` before PATH, so a bare ``bash`` starts the WSL
launcher (``C:\Windows\System32\bash.exe``) even when Git Bash leads PATH. That bash
cannot see ``C:/`` paths and runs none of a test's helpers, so a test must hand
subprocess the absolute path :func:`bash` returns, or :func:`require_bash` where the test
cannot run without one. ``tests/test_no_bare_bash.py`` keeps a bare ``bash`` out.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest


def bash() -> str | None:
    """The first bash on PATH, or None when there is none or it is the WSL launcher."""
    found = shutil.which("bash")
    if found is None:
        return None
    if sys.platform == "win32" and "system32" in (part.lower() for part in Path(found).parts):
        return None
    return found


def require_bash() -> str:
    """The bash :func:`bash` resolves, skipping the calling test when there is none."""
    found = bash()
    if found is None:
        pytest.skip("requires bash on PATH (the WSL launcher does not count)")
    return found
