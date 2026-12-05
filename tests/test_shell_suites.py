"""Every tracked shell test suite, run under bash as one pytest test each.

The suites under ``tests/`` named ``test-*.sh`` are found with ``git ls-files``, so a new one
is run without being listed anywhere. Each runs in a process group of its own, reaped
whatever the outcome, and its exit status is the test's result. On Windows the bash on
``PATH`` must be MSYS2's, which CI's MSYS2 shell puts first; the WSL launcher under
``System32`` is refused rather than run, since it would test a different system.
"""

from __future__ import annotations

import fnmatch
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest
from process_ownership import reap, spawn_owned
from process_wait import scaled

from scripts import select_tests

REPO = Path(__file__).resolve().parents[1]
RUNNER = "tests/test_shell_suites.py"
SUITE_PATTERN = "test-*.sh"
SUITE_SECONDS = 300


def tracked_suites() -> list[str]:
    listing = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "tests"], capture_output=True, check=True)
    paths = [path for path in listing.stdout.decode("utf-8").split("\0") if path]
    return sorted(path for path in paths if fnmatch.fnmatch(PurePosixPath(path).name, SUITE_PATTERN))


def bash() -> str:
    found = shutil.which("bash")
    if found is None:
        pytest.fail("no bash on PATH; the shell suites need one (MSYS2's on Windows)")
    if sys.platform == "win32" and "system32" in (part.lower() for part in Path(found).parts):
        pytest.fail(f"bash resolves to {found}, the WSL launcher; put MSYS2's bash first on PATH")
    return found


@pytest.mark.parametrize("suite", tracked_suites())
def test_given_each_tracked_shell_suite_when_run_under_bash_then_it_exits_zero(suite: str):
    proc = spawn_owned([bash(), suite], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        output, _ = proc.communicate(timeout=scaled(SUITE_SECONDS))
    except subprocess.TimeoutExpired:
        pytest.fail(f"{suite} did not finish within {scaled(SUITE_SECONDS)} s")
    finally:
        reap(proc)

    assert proc.returncode == 0, f"{suite} exited {proc.returncode}:\n{output}"


def test_given_the_tracked_shell_suites_when_inventoried_then_each_is_reached_by_the_runner():
    suites = tracked_suites()
    config = select_tests.load_config(REPO / select_tests.DEFAULT_CONFIG, select_tests.DEFAULT_CONFIG, REPO)
    rows = [row for row in config.scanners if select_tests.first_match(RUNNER, row.tests)]

    assert suites, "no tracked shell suite was found, so the runner covers nothing"
    unreached = [suite for suite in suites if not any(select_tests.first_match(suite, row.paths) for row in rows)]
    assert unreached == [], (
        f"no [[scanners]] row maps these suites to {RUNNER}, so a change to them selects nothing: {unreached}"
    )
