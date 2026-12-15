"""Save issue intent before changing its assignee; verify comments from the store on retry."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

JOURNAL = "session-migration-issues.jsonl"
_ANY_NOTE = re.compile(r"Re-keyed from \S+ to \S+ by `ai migrate-session`\.")


def _rows(state: Path, old: str, new: str) -> list[dict]:
    """The pair's journal rows that name a store, in the order they were written."""
    rows: list[dict] = []
    path = state / JOURNAL
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (
                isinstance(row, dict)
                and row.get("old") == old
                and row.get("new") == new
                and isinstance(row.get("store"), str)
            ):
                rows.append(row)
    return rows


def intents(state: Path, old: str, new: str) -> dict[Path, set[str]]:
    found: dict[Path, set[str]] = {}
    for row in _rows(state, old, new):
        if isinstance(row.get("issues"), list):
            found.setdefault(Path(row["store"]), set()).update(i for i in row["issues"] if isinstance(i, str))
    return found


def unpublished(state: Path, old: str, new: str) -> set[Path]:
    """Each store whose last re-key intent has no later publish resolution."""
    pending: dict[Path, bool] = {}
    for row in _rows(state, old, new):
        if isinstance(row.get("issues"), list):
            pending[Path(row["store"])] = True
        elif row.get("published") is True or row.get("publish_skipped") in ("no changes", "remote read-only"):
            pending[Path(row["store"])] = False
    return {store for store, waiting in pending.items() if waiting}


def _append(state: Path, row: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    with (state / JOURNAL).open("a", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")
        out.flush()
        os.fsync(out.fileno())


def remember(state: Path, store: Path, old: str, new: str, issues: list[str], *, pending: bool) -> None:
    missing = set(issues)
    if pending:
        missing -= intents(state, old, new).get(store, set())
    if missing:
        _append(state, {"old": old, "new": new, "store": str(store), "issues": sorted(missing)})


def remember_publish_result(state: Path, store: Path, old: str, new: str, *, skipped: str = "") -> None:
    outcome = {"publish_skipped": skipped} if skipped else {"published": True}
    _append(state, {"old": old, "new": new, "store": str(store), **outcome})


def note(old: str, new: str) -> str:
    return f"Re-keyed from {old} to {new} by `ai migrate-session`."


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _migrated_at(state: Path, old: str, new: str) -> datetime | None:
    """When the ledger first recorded the pair's migration, or ``None`` if it records none."""
    from .session_migrate import _ledger_rows, bookkeeping_row

    times = [
        moment
        for row in _ledger_rows(state)
        if (row.get("old"), row.get("new")) == (old, new) and not bookkeeping_row(row)
        if (moment := _moment(row.get("time"))) is not None
    ]
    return min(times, default=None)


def _noted(value: dict, old: str, new: str, since: datetime | None) -> bool:
    """Whether a comment is this migration's re-key note.

    A store-text scrub can rewrite the note's session names, so a note in the same form with
    other names also counts, but only when the store dates it at or after the pair's first
    ledger row: an earlier migration's note is older than that.
    """
    text = value.get("text")
    if text == note(old, new):
        return True
    if since is None or not isinstance(text, str) or not _ANY_NOTE.fullmatch(text):
        return False
    created = _moment(value.get("created_at"))
    return created is not None and created >= since


def inspect_comments(store, old: str, new: str, intended: set[str]) -> None:
    """Only a recorded issue still held by NEW may have its missing comment finished.

    A recorded issue held by neither OLD nor NEW was handed on to another session and is done.
    """
    from .session_migrate import _bd

    missing = intended - set(store.issues)
    if not missing:
        return
    listed = _bd(store.path, "list", "--assignee", new, "--all", "--brief", "--json", "--limit", "0")
    if listed.returncode:
        raise ValueError(listed.stderr or "cannot verify migrated issue assignees")
    rows = json.loads(listed.stdout)
    if not isinstance(rows, list):
        raise ValueError("bd list printed no issue list")
    held = {str(row["id"]) for row in rows if isinstance(row, dict) and row.get("assignee") == new and row.get("id")}
    since = _migrated_at(store.state, old, new) if store.state is not None else None
    for issue in sorted(missing):
        if issue not in held:
            store.completed.append(issue)
            continue
        comments = _bd(store.path, "comments", issue, "--json")
        if comments.returncode:
            raise ValueError(comments.stderr or f"cannot verify comments for {issue}")
        values = json.loads(comments.stdout)
        if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
            raise ValueError(f"bd comments printed no comment list for {issue}")
        if any(_noted(value, old, new, since) for value in values):
            store.completed.append(issue)
        else:
            store.comments.append(issue)
