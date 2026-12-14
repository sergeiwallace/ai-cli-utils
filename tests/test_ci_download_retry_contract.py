"""Every download a workflow runs retries a transient HTTP failure.

A release archive or installer fetched once fails the whole job on one ``504 Gateway Time-out``
from the host, before any test runs, and on a merge-queue candidate that removes the pull request
from the queue. ``curl`` retries such a response with ``--retry``, and PowerShell's
``Invoke-WebRequest`` with ``-MaximumRetryCount``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
DOWNLOADS = {"curl": "--retry", "Invoke-WebRequest": "-MaximumRetryCount"}


def unretried(text: str) -> list[str]:
    """The download command lines in a workflow's text that name no retry option."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for command, option in DOWNLOADS.items():
            if re.search(rf"(^|[\s;&|(]){re.escape(command)}\s", line) and "http" in line and option not in line:
                found.append(f"{number}: {line.strip()}")
    return found


@pytest.mark.parametrize("workflow", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda p: p.name)
def test_given_a_workflow_when_its_downloads_are_read_then_each_retries_a_transient_failure(workflow: Path):
    assert unretried(workflow.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "line",
    [
        'curl -fsSL -o "$RUNNER_TEMP/dolt.tar.gz" https://example.com/dolt.tar.gz',
        "Invoke-WebRequest -Uri https://example.com/dolt.zip -OutFile dolt.zip",
    ],
)
def test_given_a_download_with_no_retry_when_read_then_it_is_reported(line: str):
    assert unretried(f"      run: |\n          {line}\n") == [f"2: {line}"]
