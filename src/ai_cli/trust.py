"""Workspace trust registration for Claude Code, plus Antigravity (``agy``) at launch.

Claude Code 2.1.x (GitHub #72896, a side-effect of the CVE-2026-33068 trust
hardening) splits workspace trust into two checks that use incompatible key
matching:

* ``checkHasTrustDialogAccepted`` walks *ancestor* directories in
  ``~/.claude.json`` ``projects`` and suppresses the interactive trust dialog
  if any ancestor is trusted.
* ``isWorkspacePersistedTrusted`` gates loading of ``permissions.allow`` rules
  on an *exact* match of the workspace key (``gitRoot(cwd)``) — no ancestor
  walk.

With ``~/projects`` trusted as an ancestor, the dialog is suppressed for every
subfolder, so each workspace's exact key never gets registered. A
non-interactive ``claude`` launched there then drops its ``.claude/settings.json``
permissions and prints::

    Ignoring N permissions.allow entries from .claude/settings.json:
    this workspace has not been trusted.

Registering ``projects[<gitRoot>].hasTrustDialogAccepted = true`` is the
official remedy (per Claude Code's error docs). We do it at session/worktree
creation — before ``claude`` launches — so the key is present when Claude Code
reads it, and provide a backfill for pre-existing repos.

All functions are best-effort: they never raise into the launch path. If
``~/.claude.json`` is missing, unparseable, or unwritable, they no-op.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path

import portalocker

from .atomic_file import replace_file
from .git_repair import _git_env


def _claude_json_path() -> Path:
    # The warning itself points at ~/.claude.json, and Claude Code reads workspace
    # trust from there (not from $CLAUDE_CONFIG_DIR/settings.json).
    return Path.home() / ".claude.json"


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write ``data`` as 2-space JSON to ``path`` via a same-dir temp + rename.

    Matches Claude Code's own formatting (2-space indent, trailing newline) so
    an external edit doesn't reflow the whole 140 KB file.
    """
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".claude.json.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        replace_file(tmp, path)
    except BaseException:
        # Suppress OSError, not just FileNotFoundError: cleanup must never mask
        # the original failure being re-raised below.
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _git_root(path: Path) -> str | None:
    """Return the workspace key Claude Code uses for ``path``: its git toplevel,
    or the resolved path itself when not in a git repo. ``None`` if unresolvable."""
    try:
        res = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return str(Path(res.stdout.strip()).resolve())
    except (OSError, ValueError):
        pass
    try:
        return str(Path(path).resolve())
    except (OSError, RuntimeError):
        return None


def ensure_workspace_trusted(paths: Iterable[os.PathLike | str]) -> list[str]:
    """Idempotently mark each path's workspace key trusted in ``~/.claude.json``.

    Each path is resolved to its ``gitRoot`` (the key Claude Code exact-matches)
    and given ``{"hasTrustDialogAccepted": true}`` if not already set. Returns
    the list of keys newly added/changed. Best-effort: returns ``[]`` and never
    raises on any I/O or parse error.
    """
    keys: list[str] = []
    for p in paths:
        if not p:
            continue
        key = _git_root(Path(p))
        if key and key not in keys:
            keys.append(key)
    if not keys:
        return []

    cfg = _claude_json_path()
    # Only ever update an existing config — Claude Code owns creation of
    # ~/.claude.json; fabricating it here could interfere with CC's own
    # first-run initialization. If it's absent, CC hasn't run yet anyway.
    if not cfg.exists():
        return []
    try:
        data = json.loads(cfg.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []

    projects = data.get("projects")
    if not isinstance(projects, dict):
        projects = {}
        data["projects"] = projects

    changed: list[str] = []
    for key in keys:
        entry = projects.get(key)
        if not isinstance(entry, dict):
            entry = {}
            projects[key] = entry
        if entry.get("hasTrustDialogAccepted") is not True:
            entry["hasTrustDialogAccepted"] = True
            changed.append(key)

    if changed:
        try:
            _atomic_write_json(cfg, data)
        except OSError:
            return []
    return changed


def _agy_settings_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".gemini" / "antigravity-cli" / "settings.json"


def agy_fleet_roots() -> list[Path]:
    """Directories whose descendants ``agy`` may be told to trust, read at call time.

    ``[project] projects_dir`` (default ``~/projects``) holds every repository and its linked
    worktrees; the state directory's ``probe-worktrees`` holds the throwaway probe worktrees.
    A directory outside both, such as a fresh clone under ``/tmp``, keeps ``agy``'s own dialog.
    A configured root that is not absolute once ``~`` is expanded is skipped: a relative
    ``projects_dir = "."`` would otherwise make every launch directory trusted.
    """
    from .config import _get_projects_dir, get_xdg_state_home

    roots: list[Path] = []
    for root in (_get_projects_dir(), get_xdg_state_home() / "probe-worktrees"):
        try:
            expanded = Path(root).expanduser()
            if not expanded.is_absolute():
                continue
            resolved = expanded.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _under_any(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _read_agy_settings(cfg: Path) -> tuple[dict, list] | None:
    """The parsed settings and its ``trustedWorkspaces`` list, or None when not editable."""
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    trusted = data.get("trustedWorkspaces")
    if trusted is None:
        trusted = []
    if not isinstance(trusted, list):
        return None
    return data, trusted


def ensure_agy_workspace_trusted(
    path: os.PathLike | str, home: Path | None = None, roots: list[Path] | None = None
) -> bool:
    """Idempotently add ``path`` to Antigravity's ``trustedWorkspaces`` so ``agy`` opens it
    without its folder-trust dialog.

    ``agy`` matches the workspace by exact path, so an ancestor entry such as the home
    directory does not cover a fresh worktree, and a session launched headless in a tmux pane
    would sit at the dialog until someone presses a key. Folder trust is also ``agy``'s guard
    against running a repository's own configuration unseen, so it is granted only to a path
    inside the fleet roots (:func:`agy_fleet_roots`); anywhere else the dialog stays.

    Only an existing settings file is edited (``agy`` owns its creation), nothing is written
    when the entry is already there, every other key is preserved, and the read-modify-write
    holds a lock so two launches cannot drop each other's entry. On a write, entries under the
    fleet roots whose directory is gone are dropped. Returns True only when an entry was added.
    Best-effort: returns False and never raises on any I/O, lock or parse error.
    """
    try:
        key_path = Path(path).resolve()
        fleet = agy_fleet_roots() if roots is None else [Path(r).resolve() for r in roots]
    except (OSError, RuntimeError, ValueError):
        return False
    if not _under_any(key_path, fleet):
        return False
    key = str(key_path)
    cfg = _agy_settings_path(home)
    current = _read_agy_settings(cfg)
    if current is None or key in current[1]:
        return False
    try:
        lock_path = cfg.with_name(f".{cfg.name}.lock")
        with portalocker.Lock(str(lock_path), timeout=5):
            current = _read_agy_settings(cfg)
            if current is None or key in current[1]:
                return False
            data, trusted = current
            kept = [
                entry
                for entry in trusted
                if not (isinstance(entry, str) and _under_any(Path(entry), fleet) and not Path(entry).exists())
            ]
            data["trustedWorkspaces"] = [*kept, key]
            mode = cfg.stat().st_mode & 0o777
            fd, tmp_name = tempfile.mkstemp(dir=str(cfg.parent), prefix=".settings.json.", suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, ensure_ascii=False)
                    fh.write("\n")
                tmp.chmod(mode)
                replace_file(tmp, cfg)
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp.unlink()
                raise
    except (OSError, ValueError, portalocker.LockException):
        return False
    return True


def backfill_projects_trust(root: os.PathLike | str) -> list[str]:
    """Register trust for every git repo (and its linked worktrees) under ``root``.

    One-shot remediation for the existing fleet: walks the top-level children of
    ``root``, and for each git repo registers its main gitRoot plus every linked
    worktree path. Returns the list of keys newly added.
    """
    base = Path(root).expanduser()
    if not base.is_dir():
        return []

    targets: list[str] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        top = subprocess.run(
            ["git", "-C", str(child), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        if top.returncode != 0 or not top.stdout.strip():
            continue
        targets.append(top.stdout.strip())
        # Include linked worktrees (belt-and-suspenders: some CC versions key a
        # worktree by its own path rather than the main gitRoot).
        wts = subprocess.run(
            ["git", "-C", str(child), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        for line in wts.stdout.splitlines():
            if line.startswith("worktree "):
                targets.append(line.split(" ", 1)[1])

    return ensure_workspace_trusted(targets)
