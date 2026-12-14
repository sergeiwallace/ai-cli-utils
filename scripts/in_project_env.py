"""Run a command in this checkout's project environment, or refuse when it has none.

``uv run --no-sync`` does not install anything, but it still creates an empty ``.venv``
when the checkout has no project environment, and then runs the command in it. A hook run
that way in a fresh linked worktree leaves a venv behind on every commit and measures an
interpreter with nothing installed. This wrapper checks for the environment first: the one
``UV_PROJECT_ENVIRONMENT`` names, else ``.venv``. With none it names the path and exits 1,
creating nothing; with one it runs ``uv run --no-sync <command>`` and returns its status.

Usage: ``python3 scripts/in_project_env.py <command> [args...]``
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def project_environment(root: Path) -> Path:
    """The environment ``uv run`` would use for the project at ``root``."""
    named = os.environ.get("UV_PROJECT_ENVIRONMENT")
    if not named:
        return root / ".venv"
    path = Path(named).expanduser()
    return path if path.is_absolute() else root / path


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: in_project_env.py <command> [args...]", file=sys.stderr)
        return 2
    environment = project_environment(Path.cwd())
    if not (environment / "pyvenv.cfg").is_file():
        print(
            f"no project environment at {environment}: run `uv sync` in this checkout, or set "
            "UV_PROJECT_ENVIRONMENT to an existing one. Nothing was created.",
            file=sys.stderr,
        )
        return 1
    uv = shutil.which("uv")
    if uv is None:
        print("uv is not on PATH", file=sys.stderr)
        return 1
    return subprocess.run([uv, "run", "--no-sync", *argv], check=False).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
