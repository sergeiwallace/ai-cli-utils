"""Split one test run across several CI jobs: ``pytest -p pytest_ci_shard --ci-shard=1/2``.

With ``--ci-shard-durations=TABLE``, a JSON file of ``{"default_seconds": S, "tests": {node id:
seconds}}``, the split weighs each test by its measured seconds. A test the table does not name
goes to the shard picked by a CRC-32 of its node id, and adds ``default_seconds`` to that shard's
load. Then the timed tests are placed longest first, each on the least-loaded shard, ties broken
by node id and then by the lower shard. Without a table every test takes the hash shard. Either
way the layout depends only on the set of collected node ids, so every job running the same tree
computes the same layout without coordinating, and every test lands in exactly one shard. The
hash alone balanced test counts, not seconds: a few slow tests drawing the same shard made it run
three times as long as the lightest one, and adding shards could not split them. The option
exists only when this plugin is loaded, so a workflow that names the option but forgets the
plugin fails at startup instead of quietly running everything.

Why not pytest-split or pytest-test-groups: without a stored durations file both split
the items by their position in the collected order. pytest-randomly, a dev dependency
here, shuffles that order before any other plugin's hook runs, and each CI job draws its
own seed, so position-based shards would overlap and drop tests from job to job. A layout
computed from sorted node ids does not depend on the order. pytest-shard does hash, but has
had no release since 2020.
"""

from __future__ import annotations

import json
import re
import zlib
from pathlib import Path
from typing import Any

import pytest

_SHARD_PATTERN = re.compile(r"^(\d+)/(\d+)$")


def pytest_addoption(parser: Any) -> None:
    parser.addoption(
        "--ci-shard",
        action="store",
        default=None,
        metavar="INDEX/COUNT",
        help="Run only shard INDEX of COUNT (1-based), selected by a stable hash of each test's node id.",
    )
    parser.addoption(
        "--ci-shard-durations",
        action="store",
        default=None,
        metavar="TABLE",
        help="Balance the shards by the per-test seconds in this JSON table.",
    )


def _parse_shard(value: str) -> tuple[int, int]:
    match = _SHARD_PATTERN.match(value)
    if match is None:
        raise pytest.UsageError(f"--ci-shard must look like INDEX/COUNT, for example 1/2; got {value!r}")
    index, count = int(match.group(1)), int(match.group(2))
    if count < 1 or not 1 <= index <= count:
        raise pytest.UsageError(f"--ci-shard index must be between 1 and the count; got {value!r}")
    return index, count


def shard_of(nodeid: str, count: int) -> int:
    """The 1-based shard a node id belongs to when the run is split ``count`` ways."""
    return zlib.crc32(nodeid.encode("utf-8")) % count + 1


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value >= 0


def _read_durations(path: str) -> tuple[dict[str, float], float]:
    try:
        table = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise pytest.UsageError(f"--ci-shard-durations cannot read {path}: {exc}") from exc
    tests = table.get("tests") if isinstance(table, dict) else None
    default = table.get("default_seconds") if isinstance(table, dict) else None
    if not isinstance(tests, dict) or not _number(default) or not all(map(_number, tests.values())):
        raise pytest.UsageError(
            f"--ci-shard-durations {path} must hold default_seconds and tests mapping node ids to seconds, 0 or more"
        )
    return {nodeid: float(seconds) for nodeid, seconds in tests.items()}, float(default)


def shard_layout(nodeids: list[str], count: int, seconds: dict[str, float], default_seconds: float) -> dict[str, int]:
    """The 1-based shard of each node id: untimed tests by hash, then timed ones longest first onto the lightest shard."""
    loads = [0.0] * count
    layout = {}
    unique = sorted(set(nodeids))
    for nodeid in unique:
        if nodeid not in seconds:
            layout[nodeid] = shard_of(nodeid, count)
            loads[layout[nodeid] - 1] += default_seconds
    for nodeid in sorted((n for n in unique if n in seconds), key=lambda n: (-seconds[n], n)):
        lightest = min(range(count), key=lambda shard: (loads[shard], shard))
        layout[nodeid] = lightest + 1
        loads[lightest] += seconds[nodeid]
    return layout


def pytest_configure(config: Any) -> None:
    value = config.getoption("--ci-shard")
    if value is not None:
        _parse_shard(value)
        table = config.getoption("--ci-shard-durations")
        if table is not None:
            _read_durations(table)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    # Select by the original node ID before xdist appends its worker group.
    value = config.getoption("--ci-shard")
    if value is None:
        return
    index, count = _parse_shard(value)
    table = config.getoption("--ci-shard-durations")
    seconds, default_seconds = _read_durations(table) if table is not None else ({}, 0.0)
    layout = shard_layout([item.nodeid for item in items], count, seconds, default_seconds)
    selected = [item for item in items if layout[item.nodeid] == index]
    deselected = [item for item in items if layout[item.nodeid] != index]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected
