"""Adopt a stopped thread from Codex's local session store."""

from __future__ import annotations

import json
import os
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import portalocker
import psutil

from . import codex_session, config
from .session_adopt import AdoptionError
from .session_migrate import _write_migration_file

if TYPE_CHECKING:
    from .adopt_migrate import Destination, Transfer


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _require_stopped(home: Path, thread: str) -> None:
    """Check the native lock and legacy writers that can keep a rollout closed while live."""
    writer_lock = home / "thread-writer-locks" / f"{thread}.lock"
    try:
        with writer_lock.open("r+b") as handle:
            portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
    except FileNotFoundError:
        pass
    except portalocker.exceptions.AlreadyLocked as exc:
        raise AdoptionError(f"Codex thread {thread} is still live; writer lock is held at {writer_lock}") from exc
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise AdoptionError(f"cannot verify Codex writer lock {writer_lock}") from exc

    try:
        user = psutil.Process().username()
        for process in psutil.process_iter(["name", "username", "status"]):
            info = process.info
            if info["status"] in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD} or info["username"] not in {None, user}:
                continue
            name = (info["name"] or "").lower().removesuffix(".exe")
            if not name and info["username"] == user:
                raise AdoptionError(f"cannot inspect possible Codex writer PID {process.pid}")
            if name in {"codex", "codex-app-server", "codex desktop", "chatgpt"} or name.startswith("codex-"):
                raise AdoptionError(f"Codex writer PID {process.pid} is still live; quit Codex and its app-server")
    except (psutil.Error, OSError, SystemError) as exc:
        raise AdoptionError("cannot inspect local processes to prove the Codex thread is stopped") from exc


def _database(home: Path) -> Path:
    settings = _read_optional(home / "config.toml")
    configured = tomllib.loads(settings.decode()).get("sqlite_home") if settings is not None else None
    root = configured or os.environ.get("CODEX_SQLITE_HOME")
    return (Path(root).expanduser().resolve() if root else home) / "state_5.sqlite"


def _read_database(path: Path, selector: str) -> tuple[str, dict[str, tuple[str, str, str]]]:
    if not path.exists():
        return "name", {}
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            columns = {column[1] for column in db.execute("PRAGMA table_info(threads)")}
            name = "name" if "name" in columns else "title"
            rows = db.execute(
                f"SELECT id, rollout_path, cwd, COALESCE(NULLIF({name}, ''), title) FROM threads "
                f"WHERE id = ? OR COALESCE(NULLIF({name}, ''), title) = ?",
                (selector, selector),
            )
            return name, {thread: (rollout, cwd, title) for thread, rollout, cwd, title in rows}
    except sqlite3.Error as exc:
        raise AdoptionError(f"cannot read Codex thread metadata in {path}") from exc


def _update_database(path: Path, column: str, thread: str, row: tuple[str, str, str], destination: Destination) -> None:
    rollout, cwd, name = row
    target = str(destination.worktree)
    if (cwd, name) == (target, destination.title):
        return
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)) as db, db:
            result = db.execute(
                f"UPDATE threads SET cwd = ?, {column} = ? WHERE id = ? AND rollout_path = ? AND cwd = ? "
                f"AND COALESCE(NULLIF({column}, ''), title) = ?",
                (target, destination.title, thread, rollout, cwd, name),
            )
            if result.rowcount != 1:
                raise AdoptionError(f"Codex thread {thread} changed in {path} during adoption")
    except sqlite3.Error as exc:
        raise AdoptionError(f"cannot update Codex thread {thread} in {path}") from exc


def _rollout(home: Path, thread: str) -> Path:
    root = home / "sessions"
    plain = list(root.glob(f"*/*/*/rollout-*-{thread}.jsonl"))
    compressed = list(root.glob(f"*/*/*/rollout-*-{thread}.jsonl.zst"))
    if len(plain) + len(compressed) > 1:
        raise AdoptionError(f"ambiguous Codex rollouts for {thread} under {root}")
    if compressed:
        raise AdoptionError(f"Codex rollout {compressed[0]} must be materialized as JSONL before adoption")
    if not plain or not plain[0].is_file():
        raise AdoptionError(f"missing Codex rollout for {thread} under {root}")
    if plain[0].resolve() != plain[0]:
        raise AdoptionError(f"Codex rollout {plain[0]} is redirected; expected a local file")
    return plain[0]


def _repoint_rollout(data: bytes, thread: str, rollout: Path, target: Path) -> tuple[Path, bytes]:
    lines = data.splitlines(keepends=True)
    try:
        first = json.loads(lines[0])
        payload = first["payload"]
        if first["type"] != "session_meta" or payload["id"] != thread:
            raise ValueError
        cwd = Path(payload["cwd"])
        if not cwd.is_absolute():
            raise ValueError
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise AdoptionError(f"missing valid session_meta id and cwd in Codex rollout {rollout}") from exc
    if cwd == target:
        return cwd, data

    for index, line in enumerate(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or (index and entry.get("type") != "turn_context"):
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("cwd"), str):
            continue
        relative = Path(payload["cwd"])
        if relative.is_relative_to(cwd):
            payload["cwd"] = str(target / relative.relative_to(cwd))
            ending = line[len(line.rstrip(b"\r\n")) :]
            lines[index] = json.dumps(entry, ensure_ascii=False).encode() + ending
    return cwd.resolve(), b"".join(lines)


@dataclass(frozen=True)
class _Snapshot:
    thread: str
    origin: Path
    rollout: Path
    before: bytes
    after: bytes
    index_bytes: bytes | None
    indexed_name: str | None
    db: Path
    name_column: str
    db_row: tuple[str, str, str] | None
    intent_bytes: bytes | None


def _inspect(home: Path, intent: Path, selector: str, source: Path | None, destination: Destination) -> _Snapshot:
    intent_bytes = _read_optional(intent)
    recorded = json.loads(intent_bytes) if intent_bytes is not None else None
    if intent_bytes is not None and (
        not isinstance(recorded, dict)
        or not codex_session._thread_id(recorded.get("thread"))
        or not isinstance(recorded.get("origin"), str)
        or recorded.get("home") != str(home)
        or recorded.get("worktree") != str(destination.worktree)
        or selector not in {recorded.get("selector"), recorded.get("thread"), destination.title}
    ):
        raise AdoptionError(f"conflicting Codex adoption intent {intent}")

    index = home / codex_session.INDEX_FILE
    index_bytes = _read_optional(index)
    names = {
        entry["id"]: entry["thread_name"].strip()
        for entry in codex_session._parse_index((index_bytes or b"").decode(errors="replace"))
        if codex_session._thread_id(entry["id"]) and entry["thread_name"].strip()
    }
    db = _database(home)
    explicit = recorded["thread"] if recorded is not None else selector
    column, rows = _read_database(db, explicit)
    if codex_session._thread_id(explicit):
        thread = explicit
    else:
        matches = {key for key, name in names.items() if name == selector}
        matches.update(key for key, row in rows.items() if key not in names and row[2] == selector)
        if len(matches) > 1:
            raise AdoptionError(
                f"ambiguous Codex name {selector!r}; use an exact thread ID ({', '.join(sorted(matches))})"
            )
        if not matches:
            raise AdoptionError(f"missing Codex name {selector!r} in {index} and {db}; use an exact thread ID")
        thread = matches.pop()
        if not codex_session._thread_id(thread):
            raise AdoptionError(f"missing valid thread ID for Codex name {selector!r} in {db}")
        column, rows = _read_database(db, thread)

    conflicts = {key for key, name in names.items() if name == destination.title and key != thread}
    _, target_rows = _read_database(db, destination.title)
    conflicts.update(key for key in target_rows if key != thread and key not in names)
    if conflicts:
        raise AdoptionError(
            f"Codex destination name {destination.title!r} already belongs to {', '.join(sorted(conflicts))}"
        )

    rollout = _rollout(home, thread)
    before = rollout.read_bytes()
    cwd, after = _repoint_rollout(before, thread, rollout, destination.worktree)
    origin = Path(recorded["origin"]) if recorded is not None else cwd
    if recorded is not None and (recorded["rollout"] != str(rollout) or cwd not in {origin, destination.worktree}):
        raise AdoptionError(f"Codex rollout no longer matches adoption intent {intent}")
    if source is not None and source != origin:
        raise AdoptionError(f"Codex rollout {rollout} records workspace {origin}; expected --source {source}")
    db_row = rows.get(thread)
    if db_row is not None:
        db_rollout, db_cwd, _ = db_row
        if (
            not isinstance(db_rollout, str)
            or not isinstance(db_cwd, str)
            or Path(db_rollout).resolve() != rollout
            or Path(db_cwd).resolve() not in {origin, destination.worktree}
        ):
            raise AdoptionError(f"Codex thread {thread} has conflicting rollout or cwd metadata in {db}")
    _require_stopped(home, thread)
    return _Snapshot(
        thread, origin, rollout, before, after, index_bytes, names.get(thread), db, column, db_row, intent_bytes
    )


class CodexAdapter:
    client = "codex"
    engine = "cx"

    def plan(self, selector: str, source: Path | None, destination: Destination) -> Transfer:
        from .adopt_migrate import Transfer

        home = codex_session.codex_home().resolve()
        clean_selector = selector.strip()
        if codex_session._thread_id(clean_selector.lower()):
            clean_selector = clean_selector.lower()
        intent = config.get_xdg_state_home() / "session-adoptions" / f"{destination.title}.codex.json"
        planned = _inspect(home, intent, clean_selector, source, destination)
        index = home / codex_session.INDEX_FILE
        binding = (planned.thread, planned.origin, planned.rollout)

        def apply() -> None:
            """Hold native locks and journal the original selector before updating client records."""
            writers = home / "thread-writer-locks"
            writers.mkdir(exist_ok=True)
            with (
                portalocker.Lock(str(writers / ".coordination.lock"), mode="a", timeout=5),
                portalocker.Lock(str(index) + ".lock", mode="a", timeout=5),
            ):
                current = _inspect(home, intent, clean_selector, source, destination)
                if (current.thread, current.origin, current.rollout) != binding:
                    raise AdoptionError("Codex thread selection changed during adoption")
                if current.intent_bytes is None:
                    data = {
                        "selector": clean_selector,
                        "thread": current.thread,
                        "origin": str(current.origin),
                        "rollout": str(current.rollout),
                        "home": str(home),
                        "worktree": str(destination.worktree),
                    }
                    _write_migration_file(intent, (json.dumps(data) + "\n").encode())
                if current.before != current.after:
                    _write_migration_file(current.rollout, current.after, expected=current.before)
                if current.db_row is not None:
                    _update_database(current.db, current.name_column, current.thread, current.db_row, destination)
                if current.indexed_name != destination.title:
                    entry = {
                        "id": current.thread,
                        "thread_name": destination.title,
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                    prefix = current.index_bytes or b""
                    if prefix and not prefix.endswith(b"\n"):
                        prefix += b"\n"
                    _write_migration_file(
                        index, prefix + (json.dumps(entry) + "\n").encode(), expected=current.index_bytes
                    )

        moves = (
            f"repoint Codex rollout {planned.rollout} to {destination.worktree}",
            f"record {destination.title} in {index}",
        )
        if planned.db_row is not None:
            moves += (f"update Codex thread metadata in {planned.db}",)
        return Transfer(planned.thread, planned.origin, moves, apply)
