"""Keep an elevated Windows process from leaving files a normal shell cannot use.

A process run as Administrator creates files owned by ``BUILTIN\\Administrators``. Git then
refuses those repositories ("detected dubious ownership"), so a later launch from a normal
terminal cannot create its worktree. Two parts close this: a launch from an elevated
terminal is refused unless ``[launch] allow_elevated`` is set, and a repository inside the
user's profile that git refuses for its owner is given back to the user before the
worktree is made. Everything here is a no-op off Windows.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from .git_repair import _git_env

_DUBIOUS = "detected dubious ownership"
_OWNED_PATH = re.compile(r"^'(?P<path>[^']+)' is owned by:", re.MULTILINE)


def is_elevated() -> bool:
    """Whether this process runs with an elevated (Administrator) token on Windows."""
    if sys.platform != "win32":
        return False
    import ctypes

    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def allow_elevated(config: dict) -> bool:
    """``[launch] allow_elevated``, read from the configuration loaded for this launch.

    ``AI_CLI_ALLOW_ELEVATED=1`` also allows it, for hosted CI runners, which run elevated.
    """
    if os.environ.get("AI_CLI_ALLOW_ELEVATED") == "1":
        return True
    section = config.get("launch", {})
    value = section.get("allow_elevated", False) if isinstance(section, dict) else False
    if not isinstance(value, bool):
        raise ValueError("launch.allow_elevated must be true or false")
    return value


def elevated_launch_refusal(config: dict) -> str | None:
    """The refusal for a launch from an elevated terminal, or ``None`` when it may go ahead."""
    if not is_elevated() or allow_elevated(config):
        return None
    return (
        "this terminal runs as Administrator. Files a session creates from it are owned by "
        "Administrators, and git then refuses those repositories from a normal terminal "
        "(dubious ownership), so later launches fail. Start a terminal that is not elevated "
        "and launch from there, or set [launch] allow_elevated = true in config.toml."
    )


def _current_user() -> str:
    completed = subprocess.run(
        ["whoami"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False
    )
    return completed.stdout.strip()


def refused_paths(stderr: str) -> list[Path]:
    """The paths git named as owned by someone else in a dubious-ownership refusal."""
    if _DUBIOUS not in stderr:
        return []
    return [Path(match.group("path")) for match in _OWNED_PATH.finditer(stderr)]


def _inside_profile(path: Path) -> bool:
    try:
        path.resolve().relative_to(Path.home().resolve())
    except ValueError:
        return False
    return True


def repair_refused_repository(directory: Path) -> list[Path]:
    """Give back to the user each repository in their profile that git refuses for its owner.

    Runs ``git rev-parse`` in ``directory``; when git refuses with dubious ownership, each
    named path inside the user's profile gets the user as owner (``icacls /setowner /T``),
    which a member of Administrators may do without elevation. Paths outside the profile
    are never touched. Returns the repaired paths; an empty list means nothing was refused.
    """
    if sys.platform != "win32":
        return []
    probe = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=directory,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        env=_git_env(),
        check=False,
    )
    if probe.returncode == 0:
        return []
    targets = [path for path in refused_paths(probe.stderr) if _inside_profile(path)]
    if not targets:
        return []
    user = _current_user()
    repaired = []
    for path in targets:
        root = path.parent if path.name == ".git" else path
        fixed = subprocess.run(
            ["icacls", str(root), "/setowner", user, "/T", "/C", "/Q"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if fixed.returncode == 0:
            repaired.append(root)
    return repaired


def git_refusal(directory: Path) -> str:
    """git's own stderr for ``rev-parse`` in ``directory``, so a refusal can be shown."""
    probe = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=directory,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        env=_git_env(),
        check=False,
    )
    return "" if probe.returncode == 0 else probe.stderr.strip()
