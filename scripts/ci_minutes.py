#!/usr/bin/env python3
"""Job-minutes of the CI workflows per operating system, for pull request and push runs separately.

Usage::

    python3 scripts/ci_minutes.py -R owner/repo -s 2026-11-24T02:49:00Z -u 2026-11-28T13:05:00Z
    python3 scripts/ci_minutes.py -d recorded/ -j minutes.json

The method is the one the selective-testing plan's baseline used. Every run of the named
workflows created inside the window is read, then every job of every attempt of each run
(``jobs?filter=all``). A job's minutes are ``completed_at - started_at``, and its operating
system comes from its runner labels. The totals are reported per event (``pull_request``,
``push`` and any other) and per operating system.

The per-commit medians take only complete, successful first attempts: a commit counts for an
event when every named workflow has a first-attempt run for it that concluded ``success``, and
its minutes are those runs' jobs summed per operating system.

Live data is read with ``gh api``. ``--recorded DIR`` reads the same data from files instead:
``runs.json`` holds ``{"workflow_runs": [...]}`` and ``jobs-<run id>.json`` holds
``{"jobs": [...]}``, each in the shape the REST API returns. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

WORKFLOWS = ("CI", "CI (macOS)", "CI (Windows)")
SYSTEMS = ("linux", "macos", "windows")


class MinutesError(Exception):
    """The runs or jobs could not be read."""


def moment(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise MinutesError(f"timestamp {value!r} has no time zone; give one, for example 2026-11-24T00:00:00Z")
    return parsed


def query_time(value: datetime | None) -> str:
    """A bound of the `created` qualifier, in UTC with a `Z`, the form GitHub documents.

    An `isoformat()` offset carries a `+`, which GitHub reads as a space unless it is encoded,
    and then matches no run at all and reports no error.
    """
    if value is None:
        return "*"
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def system_of(labels: list[str]) -> str:
    for label in labels:
        lower = label.lower()
        if lower.startswith("windows"):
            return "windows"
        if lower.startswith("macos"):
            return "macos"
        if lower.startswith(("ubuntu", "linux")):
            return "linux"
    return "other"


def job_minutes(job: dict) -> float:
    started, completed = moment(job.get("started_at")), moment(job.get("completed_at"))
    if started is None or completed is None or completed < started:
        return 0.0
    return (completed - started).total_seconds() / 60


def gh_lines(repository: str, path: str, query: dict[str, str], field: str) -> list[dict]:
    """Rows of ``field`` from ``gh api``, with the query sent as fields so gh encodes each value.

    A query written into the path would put a raw ``&`` in an argument, which ``cmd.exe`` splits
    on when ``gh`` is a ``.cmd`` or ``.bat`` shim on Windows.
    """
    gh = shutil.which("gh") or "gh"
    fields = [arg for key, value in query.items() for arg in ("-f", f"{key}={value}")]
    command = [gh, "api", "--paginate", "-X", "GET", f"repos/{repository}/{path}", *fields, "--jq", f".{field}[]"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise MinutesError(f"gh api {path} failed: {result.stderr.strip()}")
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


class Source:
    """Runs and jobs, read live through ``gh api`` or from recorded files."""

    def __init__(self, repository: str | None, recorded: Path | None) -> None:
        if recorded is None and not repository:
            raise MinutesError("give --repository OWNER/REPO for live data, or --recorded DIR")
        self.repository = repository or ""
        self.recorded = recorded

    def runs(self, since: datetime | None, until: datetime | None) -> list[dict]:
        if self.recorded is not None:
            return self._read("runs.json")["workflow_runs"]
        window = f"{query_time(since)}..{query_time(until)}"
        return gh_lines(self.repository, "actions/runs", {"per_page": "100", "created": window}, "workflow_runs")

    def jobs(self, run_id: int) -> list[dict]:
        if self.recorded is not None:
            return self._read(f"jobs-{run_id}.json")["jobs"]
        return gh_lines(self.repository, f"actions/runs/{run_id}/jobs", {"filter": "all", "per_page": "100"}, "jobs")

    def _read(self, name: str) -> dict:
        path = (self.recorded or Path()) / name
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MinutesError(f"cannot read {path}: {exc}") from exc


def summarise(source: Source, since: datetime | None, until: datetime | None, workflows: tuple[str, ...]) -> dict:
    """Totals per event and system, and the per-commit medians of complete, successful first attempts."""
    totals: dict[str, dict[str, float]] = {}
    run_counts: dict[str, int] = {}
    first_attempts: dict[tuple[str, str], dict[str, dict]] = {}
    for run in source.runs(since, until):
        created = moment(run.get("created_at"))
        if run.get("name") not in workflows or created is None:
            continue
        if (since is not None and created < since) or (until is not None and created >= until):
            continue
        event = run.get("event", "")
        run_counts[event] = run_counts.get(event, 0) + 1
        per_system = totals.setdefault(event, dict.fromkeys(SYSTEMS, 0.0))
        first: dict[str, float] = dict.fromkeys(SYSTEMS, 0.0)
        for job in source.jobs(run["id"]):
            minutes = job_minutes(job)
            system = system_of(job.get("labels", []))
            per_system[system] = per_system.get(system, 0.0) + minutes
            if job.get("run_attempt", 1) == 1:
                first[system] = first.get(system, 0.0) + minutes
        if run.get("run_attempt", 1) == 1 and run.get("conclusion") == "success":
            first_attempts.setdefault((event, run["head_sha"]), {})[run["name"]] = first
    medians: dict[str, dict] = {}
    for event in totals:
        commits = [
            runs for (kind, _sha), runs in first_attempts.items() if kind == event and set(runs) == set(workflows)
        ]
        per_commit = []
        for runs in commits:
            summed = dict.fromkeys(SYSTEMS, 0.0)
            for minutes in runs.values():
                for system, value in minutes.items():
                    summed[system] = summed.get(system, 0.0) + value
            per_commit.append(summed)
        median: dict = {"commits": len(per_commit)}
        for system in SYSTEMS:
            median[system] = round(statistics.median(c[system] for c in per_commit), 1) if per_commit else None
        median["total"] = round(statistics.median(sum(c.values()) for c in per_commit), 1) if per_commit else None
        medians[event] = median
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "workflows": list(workflows),
        "runs": run_counts,
        "minutes": {
            event: {**{k: round(v, 1) for k, v in values.items()}, "total": round(sum(values.values()), 1)}
            for event, values in totals.items()
        },
        "median_per_commit": medians,
    }


def table(summary: dict) -> str:
    systems = [s for s in (*SYSTEMS, "other") if any(s in v for v in summary["minutes"].values())]
    header = ["Measure", *systems, "total"]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for event, values in sorted(summary["minutes"].items()):
        cells = [f"{values.get(s, 0.0):.1f}" for s in systems] + [f"{values['total']:.1f}"]
        lines.append(f"| Job-minutes, {event} runs ({summary['runs'][event]}) | " + " | ".join(cells) + " |")
    for event, values in sorted(summary["median_per_commit"].items()):
        cells = ["-" if values.get(s) is None else f"{values[s]:.1f}" for s in systems]
        cells.append("-" if values["total"] is None else f"{values['total']:.1f}")
        lines.append(f"| Median per {event} commit ({values['commits']} complete) | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="ci_minutes.py", description=(__doc__ or "").split("\n\n")[0])
    root.add_argument(
        "-s", "--since", help="count runs created at or after this time, for example 2026-11-24T00:00:00Z"
    )
    root.add_argument("-u", "--until", help="count runs created before this time")
    root.add_argument("-R", "--repository", help="OWNER/REPO to read live through gh api")
    root.add_argument("-d", "--recorded", help="read runs.json and jobs-<id>.json from this directory instead")
    root.add_argument(
        "-w", "--workflow", action="append", help="a workflow name to count; default the three CI workflows"
    )
    root.add_argument("-j", "--json", help="also write the summary as JSON to this file")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        since, until = moment(args.since), moment(args.until)
        source = Source(args.repository, Path(args.recorded) if args.recorded else None)
        summary = summarise(source, since, until, tuple(args.workflow or WORKFLOWS))
    except MinutesError as exc:
        print(f"ci_minutes: {exc}", file=sys.stderr)
        return 2
    if args.json:
        Path(args.json).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(table(summary), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
