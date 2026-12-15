"""ai pr-sweep: list every open organization PR older than a threshold and route each to its repo's owner."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import output as _out
from .atomic_file import write_private
from .output import Tag

EXIT_UNOWNED = 3
DEFAULT_OWNER = "iconosys"
DEFAULT_MIN_AGE_HOURS = 24
DEFAULT_RENOTIFY_HOURS = 24
_STATE_PATH = Path.home() / ".local" / "state" / "ai-cli-utils" / "pr-sweep.json"


@dataclass(frozen=True)
class OpenPullRequest:
    repo: str
    number: int
    title: str
    url: str
    created_at: datetime
    is_draft: bool

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class SweepRow:
    pull_request: OpenPullRequest
    age_hours: int
    owner: str | None


def list_open_pull_requests(owner: str = DEFAULT_OWNER) -> list[OpenPullRequest]:
    """Every open PR in ``owner``'s repositories, from ``gh search prs``."""
    result = subprocess.run(
        [
            "gh",
            "search",
            "prs",
            "--owner",
            owner,
            "--state",
            "open",
            "--limit",
            "500",
            "--json",
            "repository,number,title,createdAt,url,isDraft",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh search prs failed (exit {result.returncode}): {result.stderr.strip()[:300]}")
    rows = json.loads(result.stdout)
    return [
        OpenPullRequest(
            repo=str(row["repository"]["name"]),
            number=int(row["number"]),
            title=str(row["title"]),
            url=str(row["url"]),
            created_at=datetime.fromisoformat(str(row["createdAt"]).replace("Z", "+00:00")),
            is_draft=bool(row.get("isDraft")),
        )
        for row in rows
    ]


def route_repo(repo: str) -> str | None:
    """``session@host`` that ``fleet-liveness route --repo`` names for ``repo``, or ``None`` when it names none."""
    try:
        routed = subprocess.run(
            ["fleet-liveness", "route", "--repo", repo],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if routed.returncode != 0:
        return None
    match = re.search(r"^route-to:\s*(\S+@\S+)", routed.stdout, re.MULTILINE)
    return match.group(1) if match else None


def sweep(
    pull_requests: list[OpenPullRequest],
    *,
    now: datetime,
    min_age_hours: int = DEFAULT_MIN_AGE_HOURS,
    route=None,
) -> list[SweepRow]:
    """The PRs open for at least ``min_age_hours``, oldest first, each with its repo's owner."""
    route = route or route_repo
    cutoff = now - timedelta(hours=min_age_hours)
    owners: dict[str, str | None] = {}
    rows = []
    for pull_request in sorted(pull_requests, key=lambda item: item.created_at):
        if pull_request.created_at > cutoff:
            continue
        if pull_request.repo not in owners:
            owners[pull_request.repo] = route(pull_request.repo)
        rows.append(
            SweepRow(
                pull_request, int((now - pull_request.created_at).total_seconds() // 3600), owners[pull_request.repo]
            )
        )
    return rows


def _load_state(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(key): str(value) for key, value in data.items()} if isinstance(data, dict) else {}


def due_for_notice(
    rows: list[SweepRow], state: dict[str, str], *, now: datetime, renotify_hours: int
) -> list[SweepRow]:
    """The rows not already announced within ``renotify_hours``."""
    due = []
    for row in rows:
        last = state.get(row.pull_request.key)
        if last is not None:
            try:
                if now - datetime.fromisoformat(last) < timedelta(hours=renotify_hours):
                    continue
            except ValueError:
                pass
        due.append(row)
    return due


def _send(target: str, subject: str, body: str) -> None:
    subprocess.run(
        ["git-inbox", "send", "--to", target, "--re", subject, "--body", body],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _describe(row: SweepRow) -> str:
    pull_request = row.pull_request
    draft = " (draft)" if pull_request.is_draft else ""
    return f"{pull_request.url} {pull_request.title}{draft}, open {row.age_hours}h"


def notify(
    rows: list[SweepRow],
    *,
    alert_target: str | None,
    state_path: Path = _STATE_PATH,
    now: datetime,
    renotify_hours: int = DEFAULT_RENOTIFY_HOURS,
    send=_send,
) -> tuple[int, int]:
    """Message each repo's owner its PRs, and ``alert_target`` every PR that has no owner.

    Returns ``(routed, unowned)`` counts of the rows announced. A PR announced inside ``renotify_hours`` is skipped.
    """
    state = _load_state(state_path)
    due = due_for_notice(rows, state, now=now, renotify_hours=renotify_hours)
    by_owner: dict[str, list[SweepRow]] = {}
    unowned = []
    for row in due:
        if row.owner is None:
            unowned.append(row)
        else:
            by_owner.setdefault(row.owner, []).append(row)
    for owner, owned in by_owner.items():
        lines = "\n".join(_describe(row) for row in owned)
        send(owner, f"{len(owned)} open PR(s) in your repos past 24h", f"Open PRs past 24h, routed to you:\n{lines}")
    if unowned and alert_target:
        lines = "\n".join(_describe(row) for row in unowned)
        send(alert_target, f"{len(unowned)} open PR(s) with no owning session", f"No session owns these:\n{lines}")
    for row in due:
        state[row.pull_request.key] = now.isoformat()
    live = {row.pull_request.key for row in rows}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    kept = {key: value for key, value in state.items() if key in live}
    write_private(state_path, json.dumps(kept, indent=2).encode("utf-8"))
    return sum(len(owned) for owned in by_owner.values()), len(unowned)


def render(rows: list[SweepRow]) -> str:
    if not rows:
        return "no open PR is past the age threshold"
    return "\n".join(f"{row.owner or 'NO OWNER'}\t{_describe(row)}" for row in rows)


def run_sweep(
    *, owner: str, min_age_hours: int, alert_target: str | None, send_notices: bool, now: datetime | None = None
) -> int:
    """Print the sweep; exit 0 when every PR has an owner, EXIT_UNOWNED when some have none."""
    moment = now or datetime.now(UTC)
    rows = sweep(list_open_pull_requests(owner), now=moment, min_age_hours=min_age_hours)
    for line in render(rows).splitlines():
        _out.emit(Tag.SYNC, "report", line)
    if send_notices:
        notify(rows, alert_target=alert_target, now=moment)
    return EXIT_UNOWNED if any(row.owner is None for row in rows) else 0
