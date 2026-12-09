"""Inspect and update VS Code per-folder Python interpreter selections after worktree moves or reaps.

VS Code stores per-folder interpreter selections in ``workspaceStorage/<hash>/state.vscdb``
(SQLite ``ItemTable``) under ``ms-python.python`` (``WORKSPACE_FOLDER_INTERPRETER_PATH_*``,
``userSelectedEnvPath``, ``autoSelectedWorkspacePythonInterpreter-*``),
``ms-python.vscode-python-envs`` (``*:WORKSPACE_SELECTED``, ``*:GLOBAL_SELECTED``,
``*:UV_ENVIRONMENTS``), or direct top-level ``ItemTable`` rows of the same names.

Platform storage roots are resolved per OS:
- macOS (``darwin``): ``~/Library/Application Support/<App>/User/workspaceStorage``
- Windows (``win32``): ``%APPDATA%/<App>/User/workspaceStorage``
- Linux and other POSIX: ``$XDG_CONFIG_HOME/<App>/User/workspaceStorage`` (default ``~/.config``)

Writes are refused (never forced) whenever VS Code is running or SQLite cannot acquire
an immediate write lock, reporting the exact database, key, stale path, and manual fix.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import psutil

LOGGER = logging.getLogger(__name__)

_EDITOR_APPS: tuple[str, ...] = ("Code", "Code - Insiders", "Cursor")
_EDITOR_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "code",
        "code.exe",
        "code - insiders",
        "code - insiders.exe",
        "code-insiders",
        "cursor",
        "cursor.exe",
        "code helper",
        "code helper (renderer)",
        "code helper (plugin)",
        "cursor helper",
    }
)
_PYTHON_CONTAINER_KEY = "ms-python.python"
_PYTHON_ENVS_CONTAINER_KEY = "ms-python.vscode-python-envs"
_PYTHON_INNER_PREFIXES: tuple[str, ...] = (
    "WORKSPACE_FOLDER_INTERPRETER_PATH_",
    "autoSelectedWorkspacePythonInterpreter-",
)
_PYTHON_INNER_EXACT: frozenset[str] = frozenset({"userSelectedEnvPath"})
_ENVS_INNER_SUFFIXES: tuple[str, ...] = (
    ":WORKSPACE_SELECTED",
    ":GLOBAL_SELECTED",
    ":UV_ENVIRONMENTS",
)


@dataclass(frozen=True)
class _PathMatch:
    entry_key: str
    old_path: str
    new_path: str | None
    moved_root: Path | None
    dest_root: Path | None


def workspace_storage_roots(
    *,
    home: Path | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return existing VS Code / Cursor ``workspaceStorage`` directories for this OS."""
    resolved_home = Path.home() if home is None else home
    target_platform = sys.platform if platform is None else platform
    environ = os.environ if env is None else env
    if target_platform == "darwin":
        base = resolved_home / "Library" / "Application Support"
    elif target_platform == "win32":
        appdata = environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else resolved_home / "AppData" / "Roaming"
    else:
        xdg = environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if xdg else resolved_home / ".config"
    roots: list[Path] = []
    seen: set[Path] = set()
    for app in _EDITOR_APPS:
        candidate = base / app / "User" / "workspaceStorage"
        if candidate.is_dir() and candidate not in seen:
            seen.add(candidate)
            roots.append(candidate)
    return roots


def state_dbs(roots: Sequence[Path]) -> list[Path]:
    """Return sorted ``state.vscdb`` files directly under each workspaceStorage root."""
    dbs: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            candidate = child / "state.vscdb"
            if candidate.is_file():
                dbs.append(candidate)
    return dbs


def is_vscode_running() -> bool:
    """Return True if a VS Code or Cursor process is currently running."""
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").strip().lower()
            if name in _EDITOR_PROCESS_NAMES:
                return True
            exe = (proc.info.get("exe") or "").strip().lower()
            if exe and any(
                marker in exe
                for marker in (
                    "/visual studio code.app/",
                    "/visual studio code - insiders.app/",
                    "/cursor.app/",
                    "\\microsoft vs code\\",
                    "\\cursor\\",
                )
            ):
                return True
        except (psutil.Error, OSError):
            continue
    return False


def _prefix_forms(root: Path) -> list[str]:
    forms: list[str] = []
    for candidate in (str(root), root.as_posix()):
        trimmed = candidate.rstrip("/\\")
        if trimmed and trimmed not in forms:
            forms.append(trimmed)
    return forms


def _matches_root(value: str, root: Path) -> tuple[str, str] | None:
    """Return ``(matched_prefix, remainder)`` when ``value`` equals or lies beneath ``root``."""
    for prefix in _prefix_forms(root):
        if value == prefix:
            return prefix, ""
        if value.startswith(prefix) and len(value) > len(prefix) and value[len(prefix)] in ("/", "\\"):
            return prefix, value[len(prefix) :]
    return None


def _remap_value(value: str, pairs: Sequence[tuple[Path, Path]]) -> tuple[str, Path, Path] | None:
    """Remap ``value`` from the first matching ``(old_root, new_root)`` pair, preserving separators."""
    for old_root, new_root in pairs:
        hit = _matches_root(value, old_root)
        if hit is None:
            continue
        matched_prefix, remainder = hit
        if "\\" in matched_prefix and "/" not in matched_prefix:
            replacement_prefix = str(new_root).replace("/", "\\").rstrip("\\")
        else:
            replacement_prefix = new_root.as_posix().rstrip("/")
        return replacement_prefix + remainder, old_root, new_root
    return None


def _destination_exists(old_path: str, old_root: Path, new_root: Path) -> bool:
    """Return True if the moved worktree directory corresponding to ``old_path`` exists on disk."""
    hit = _matches_root(old_path, old_root)
    if hit is None:
        return False
    _, remainder = hit
    parts = [part for part in remainder.replace("\\", "/").split("/") if part]
    if old_root.name.endswith("-agents") and parts:
        return (new_root / parts[0]).is_dir()
    return new_root.is_dir()


def _transform_nested(
    node: object,
    entry_key: str,
    pairs: Sequence[tuple[Path, Path]],
    matches: list[_PathMatch],
    *,
    rewrite: bool,
) -> tuple[object, bool]:
    if isinstance(node, str):
        remapped = _remap_value(node, pairs)
        if remapped is None:
            return node, False
        new_path, old_root, new_root = remapped
        dest_alive = _destination_exists(node, old_root, new_root)
        matches.append(
            _PathMatch(
                entry_key=entry_key,
                old_path=node,
                new_path=new_path if dest_alive else None,
                moved_root=old_root,
                dest_root=new_root,
            )
        )
        if rewrite and dest_alive:
            return new_path, True
        return node, False
    if isinstance(node, list):
        changed = False
        updated: list[object] = []
        for item in node:
            new_item, item_changed = _transform_nested(item, entry_key, pairs, matches, rewrite=rewrite)
            updated.append(new_item)
            changed = changed or item_changed
        return (updated, True) if changed else (node, False)
    if isinstance(node, dict):
        changed = False
        updated_dict: dict[object, object] = {}
        for k, v in node.items():
            new_v, v_changed = _transform_nested(v, entry_key, pairs, matches, rewrite=rewrite)
            updated_dict[k] = new_v
            changed = changed or v_changed
        return (updated_dict, True) if changed else (node, False)
    return node, False


def _is_python_inner_key(key: str) -> bool:
    return key in _PYTHON_INNER_EXACT or key.startswith(_PYTHON_INNER_PREFIXES)


def _is_envs_inner_key(key: str) -> bool:
    return key.endswith(_ENVS_INNER_SUFFIXES)


def _is_top_level_interpreter_key(key: str) -> bool:
    return key in _PYTHON_INNER_EXACT or key.startswith("WORKSPACE_FOLDER_INTERPRETER_PATH_")


def _decode_row(raw: object) -> tuple[str | None, bool]:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace"), True
    if isinstance(raw, str):
        return raw, False
    return None, False


def _encode_row(text: str, as_bytes: bool) -> bytes | str:
    return text.encode("utf-8") if as_bytes else text


def _inspect_row(
    row_key: str,
    raw_value: object,
    pairs: Sequence[tuple[Path, Path]],
    *,
    rewrite: bool,
) -> tuple[list[_PathMatch], bytes | str | None]:
    text, was_bytes = _decode_row(raw_value)
    if text is None:
        return [], None
    matches: list[_PathMatch] = []
    if row_key in (_PYTHON_CONTAINER_KEY, _PYTHON_ENVS_CONTAINER_KEY):
        try:
            payload = json.loads(text)
        except ValueError:
            return [], None
        if not isinstance(payload, dict):
            return [], None
        key_filter = _is_python_inner_key if row_key == _PYTHON_CONTAINER_KEY else _is_envs_inner_key
        changed = False
        updated_payload = dict(payload)
        for inner_key, inner_val in payload.items():
            if not isinstance(inner_key, str) or not key_filter(inner_key):
                continue
            new_val, inner_changed = _transform_nested(
                inner_val, f"{row_key}:{inner_key}", pairs, matches, rewrite=rewrite
            )
            if inner_changed:
                updated_payload[inner_key] = new_val
                changed = True
        if changed:
            return matches, _encode_row(json.dumps(updated_payload, ensure_ascii=False), was_bytes)
        return matches, None
    if _is_top_level_interpreter_key(row_key):
        try:
            payload = json.loads(text)
        except ValueError:
            new_val, changed = _transform_nested(text, row_key, pairs, matches, rewrite=rewrite)
            if changed and isinstance(new_val, str):
                return matches, _encode_row(new_val, was_bytes)
            return matches, None
        new_payload, changed = _transform_nested(payload, row_key, pairs, matches, rewrite=rewrite)
        if changed:
            return matches, _encode_row(json.dumps(new_payload, ensure_ascii=False), was_bytes)
        return matches, None
    return [], None


def _read_candidate_rows(db: Path) -> tuple[list[tuple[str, object]] | None, str | None]:
    uri = f"{db.resolve().as_uri()}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=0.0)
    except (sqlite3.Error, OSError) as exc:
        LOGGER.warning("cannot read VS Code state database %s: %s", db, exc)
        return None, str(exc)
    try:
        cursor = con.execute(
            "SELECT key, value FROM ItemTable "
            "WHERE key IN (?, ?) "
            "OR key LIKE 'WORKSPACE_FOLDER_INTERPRETER_PATH_%' "
            "OR key = 'userSelectedEnvPath'",
            (_PYTHON_CONTAINER_KEY, _PYTHON_ENVS_CONTAINER_KEY),
        )
        return cursor.fetchall(), None
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return [], None
        LOGGER.warning("cannot query ItemTable in %s: %s", db, exc)
        return None, str(exc)
    except sqlite3.Error as exc:
        LOGGER.warning("cannot query ItemTable in %s: %s", db, exc)
        return None, str(exc)
    finally:
        con.close()


def rewrite_moved_worktrees(
    moved_pairs: Sequence[tuple[Path, Path]],
    *,
    storage_roots: Sequence[Path] | None = None,
    vscode_running: Callable[[], bool] | None = None,
) -> tuple[list[str], list[str]]:
    """Rewrite VS Code per-folder interpreter selections naming moved worktrees.

    Returns ``(notes, leftovers)``. Refuses to write (reporting leftovers with exact fixes)
    when VS Code is running or SQLite cannot immediately lock ``state.vscdb``, or when the
    destination worktree no longer exists on disk.
    """
    raw_pairs: list[tuple[Path, Path]] = []
    for old, new in moved_pairs:
        if old == new:
            continue
        raw_pairs.append((old, new))
        resolved_pair = (old.resolve(), new.resolve())
        if resolved_pair != (old, new) and resolved_pair[0] != resolved_pair[1]:
            raw_pairs.append(resolved_pair)
    unique_pairs = list(dict.fromkeys(raw_pairs))
    if not unique_pairs:
        return [], []
    roots = workspace_storage_roots() if storage_roots is None else list(storage_roots)
    dbs = state_dbs(roots)
    if not dbs:
        return [], []
    notes: list[str] = []
    leftovers: list[str] = []
    running_checked: bool | None = None
    probe_running = is_vscode_running if vscode_running is None else vscode_running
    for db in dbs:
        rows, read_error = _read_candidate_rows(db)
        if read_error is not None:
            leftovers.append(
                f"VS Code state database {db} could not be inspected ({read_error}); write refused — close VS Code "
                f"and re-run `ai migrate-session --finish`, or verify the interpreter via 'Python: Select Interpreter'"
            )
            continue
        if not rows:
            continue
        db_matches: list[_PathMatch] = []
        updates: list[tuple[str, bytes | str]] = []
        for row_key, raw_val in rows:
            matches, new_raw = _inspect_row(row_key, raw_val, unique_pairs, rewrite=True)
            db_matches.extend(matches)
            if new_raw is not None:
                updates.append((row_key, new_raw))
        if not db_matches:
            continue
        dead_matches = [m for m in db_matches if m.new_path is None]
        live_matches = [m for m in db_matches if m.new_path is not None]
        for match in dead_matches:
            leftovers.append(
                f"VS Code interpreter selection in {db} ({match.entry_key}) still points at removed worktree "
                f"path {match.old_path}; re-select the folder's interpreter in VS Code via 'Python: Select Interpreter'"
            )
        if not live_matches:
            continue
        if running_checked is None:
            running_checked = probe_running()
        if running_checked:
            for match in live_matches:
                message = (
                    f"VS Code interpreter selection in {db} ({match.entry_key}) still points at {match.old_path} "
                    f"(moved to {match.new_path}); write refused while VS Code is running — close VS Code and "
                    f"re-run `ai migrate-session --finish`, or select {match.new_path} via 'Python: Select Interpreter'"
                )
                LOGGER.warning("%s", message)
                leftovers.append(message)
            continue
        try:
            con = sqlite3.connect(str(db), timeout=0.0, isolation_level=None)
            try:
                con.execute("BEGIN IMMEDIATE")
                for row_key, new_raw in updates:
                    con.execute("UPDATE ItemTable SET value = ? WHERE key = ?", (new_raw, row_key))
                con.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    con.execute("ROLLBACK")
                raise
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            for match in live_matches:
                message = (
                    f"VS Code interpreter selection in {db} ({match.entry_key}) still points at {match.old_path} "
                    f"(moved to {match.new_path}); write refused ({exc}) — close VS Code and re-run "
                    f"`ai migrate-session --finish`, or select {match.new_path} via 'Python: Select Interpreter'"
                )
                LOGGER.warning("%s", message)
                leftovers.append(message)
            continue
        summary = ", ".join(f"{m.entry_key}: {m.old_path} -> {m.new_path}" for m in live_matches)
        notes.append(f"VS Code interpreter state: rewrote {len(live_matches)} selection(s) in {db} ({summary})")
    return notes, leftovers


def find_removed_worktree_references(
    removed_roots: Sequence[Path],
    *,
    storage_roots: Sequence[Path] | None = None,
) -> list[str]:
    """Read-only scan for VS Code per-folder interpreter selections naming removed worktrees."""
    raw_roots: list[Path] = []
    for root in removed_roots:
        raw_roots.append(root)
        resolved = root.resolve()
        if resolved != root:
            raw_roots.append(resolved)
    unique_roots = list(dict.fromkeys(raw_roots))
    if not unique_roots:
        return []
    roots = workspace_storage_roots() if storage_roots is None else list(storage_roots)
    dbs = state_dbs(roots)
    if not dbs:
        return []
    pairs = [(root, root) for root in unique_roots]
    warnings: list[str] = []
    for db in dbs:
        rows, read_error = _read_candidate_rows(db)
        if read_error is not None:
            warnings.append(
                f"VS Code state database {db} could not be inspected ({read_error}); verify whether its interpreter "
                f"selection points into removed worktree(s) via 'Python: Select Interpreter'"
            )
            continue
        if not rows:
            continue
        for row_key, raw_val in rows:
            matches, _ = _inspect_row(row_key, raw_val, pairs, rewrite=False)
            for match in matches:
                message = (
                    f"VS Code interpreter selection in {db} ({match.entry_key}) still points into removed worktree "
                    f"{match.moved_root} ({match.old_path}); re-select the folder's interpreter in VS Code via "
                    f"'Python: Select Interpreter'"
                )
                LOGGER.warning("%s", message)
                warnings.append(message)
    return warnings
