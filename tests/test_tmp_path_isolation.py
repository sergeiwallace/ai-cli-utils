"""A test's ``tmp_path`` is its own, even when an earlier test shares its name's first 30 characters.

pytest names a test's directory after the first 30 characters of the test name plus the
next free number, and ``tmp_path_retention_policy = "failed"`` deletes a passing test's
directory at teardown. Several tests can share those 30 characters (every case of a
parametrized test does), so once the first one passed and its directory was gone, pytest
handed the next one the same path again. Anything still writing under the path the first
test was given then wrote into the second test's directory: on a macOS CI worker a fixture's
``(tmp_path / "fleet").mkdir()`` raised ``FileExistsError`` on a directory it had just been
handed.

**Why this drives a real inner pytest run.** The reuse only shows across two tests in one
process, in a fixed order, with the repository's own retention policy and conftest, which
an ordinary test cannot arrange for itself.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_INNER = "AI_CLI_TMP_PATH_ISOLATION_INNER"
_inner_only = pytest.mark.skipif(not os.environ.get(_INNER), reason="only runs inside the outer test's pytest")

_HELD: list[Path] = []


@_inner_only
def test_inner_given_a_shared_tmp_prefix_when_the_first_test_passes_then_its_path_is_held(tmp_path):
    _HELD.append(tmp_path)


@_inner_only
def test_inner_given_a_shared_tmp_prefix_when_a_late_write_lands_then_the_next_test_makes_its_own_dirs(tmp_path):
    (_HELD[0] / "fleet").mkdir(parents=True)

    (tmp_path / "fleet").mkdir()


def test_given_a_passed_test_whose_path_is_still_written_when_a_same_prefix_test_runs_then_its_tmp_path_is_its_own():
    first, second = (
        "test_inner_given_a_shared_tmp_prefix_when_the_first_test_passes_then_its_path_is_held",
        "test_inner_given_a_shared_tmp_prefix_when_a_late_write_lands_then_the_next_test_makes_its_own_dirs",
    )
    assert first[:30] == second[:30]
    this_file = Path(__file__).resolve()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"{this_file}::{first}",
            f"{this_file}::{second}",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            "-n",
            "0",
        ],
        cwd=this_file.parent.parent,
        env={**os.environ, _INNER: "1"},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-2000:]
    assert "2 passed" in result.stdout
