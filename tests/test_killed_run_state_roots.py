"""A run killed before its teardown leaves its circusd running; the next run cleans it up."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import MagicMock

import psutil
import pytest
from process_ownership import exited_pid, reap, spawn_owned
from test_agy_control import bridge_tmp_path as bridge_tmp_path

from tests import conftest as suite_conftest

_FAKE_CIRCUSD = (
    "import subprocess, sys, time\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(kid.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def _pid_is_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = monotonic() + timeout
    while True:
        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if monotonic() >= deadline:
            return False
        sleep(0.05)


def _state_root(parent: Path, name: str, *, owner: dict | None) -> Path:
    root = parent / f"ai-state-{name}"
    (root / "state" / "ai-cli-utils").mkdir(parents=True)
    if owner is not None:
        (root / suite_conftest._RUN_OWNER_RECORD).write_text(json.dumps(owner) + "\n", encoding="utf-8")
    return root


def _start_fake_circusd(tmp_path: Path, root: Path, run_id: str) -> tuple[subprocess.Popen, int]:
    script = tmp_path / "bin" / "circusd"
    script.parent.mkdir(exist_ok=True)
    script.write_text(_FAKE_CIRCUSD, encoding="utf-8")
    env = {**os.environ, suite_conftest._PYTEST_RUN_MARKER_ENV: run_id}
    pidfile = root / "state" / "ai-cli-utils" / "circusd.pid"
    daemon = spawn_owned(
        [sys.executable, str(script), f"--pidfile={pidfile}"], env=env, stdout=subprocess.PIPE, text=True
    )
    assert daemon.stdout is not None
    child_pid = int(daemon.stdout.readline().strip())
    daemon.stdout.close()
    return daemon, child_pid


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in daemon is matched by its POSIX script name")
def test_given_root_of_killed_run_with_live_circusd_when_swept_then_daemon_child_and_root_are_gone(tmp_path):
    run_id = f"aipt-killed-{os.getpid()}"
    parent = tmp_path / "tmp"
    root = _state_root(parent, "killed", owner={"pid": exited_pid(), "create_time": 1.0, "run_id": run_id})
    daemon, child_pid = _start_fake_circusd(tmp_path, root, run_id)
    try:
        removed = suite_conftest.sweep_dead_run_roots(parent)

        assert removed == [root]
        assert not root.exists()
        daemon.wait(timeout=10)
        assert _pid_is_gone(child_pid)
    finally:
        reap(daemon)


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in daemon is matched by its POSIX script name")
def test_given_root_of_live_run_when_swept_then_root_and_daemon_are_kept(tmp_path):
    run_id = f"aipt-live-{os.getpid()}"
    parent = tmp_path / "tmp"
    owner = {"pid": os.getpid(), "create_time": psutil.Process().create_time(), "run_id": run_id}
    root = _state_root(parent, "live", owner=owner)
    daemon, _child_pid = _start_fake_circusd(tmp_path, root, run_id)
    try:
        assert suite_conftest.sweep_dead_run_roots(parent) == []

        assert root.is_dir()
        assert daemon.poll() is None
    finally:
        reap(daemon)


def test_given_root_without_owner_record_when_swept_then_it_is_kept(tmp_path):
    parent = tmp_path / "tmp"
    root = _state_root(parent, "unknown", owner=None)

    assert suite_conftest.sweep_dead_run_roots(parent) == []
    assert root.is_dir()


def test_given_reused_pid_when_swept_then_root_is_treated_as_dead(tmp_path):
    parent = tmp_path / "tmp"
    owner = {"pid": os.getpid(), "create_time": psutil.Process().create_time() - 3600.0, "run_id": "aipt-reused"}
    root = _state_root(parent, "reused", owner=owner)

    assert suite_conftest.sweep_dead_run_roots(parent) == [root]
    assert not root.exists()


def test_given_kept_root_when_swept_then_it_is_left_even_with_a_dead_owner(tmp_path):
    parent = tmp_path / "tmp"
    root = _state_root(parent, "own", owner={"pid": exited_pid(), "create_time": 1.0, "run_id": "aipt-own"})

    assert suite_conftest.sweep_dead_run_roots(parent, keep=(suite_conftest._normalize_guard_path(root),)) == []
    assert root.is_dir()


def test_given_this_run_when_it_started_then_its_state_root_names_this_process_as_owner():
    record = json.loads((suite_conftest._SESSION_STATE_ROOT / suite_conftest._RUN_OWNER_RECORD).read_text("utf-8"))

    assert record["pid"] == os.getpid()
    assert record["run_id"] == os.environ[suite_conftest._PYTEST_RUN_MARKER_ENV]
    assert abs(record["create_time"] - psutil.Process().create_time()) < 1.0


def test_given_controller_session_when_it_starts_then_it_sweeps_beside_its_own_root(monkeypatch):
    calls: list[tuple[Path, tuple[str, ...]]] = []
    monkeypatch.setattr(
        suite_conftest, "sweep_dead_run_roots", lambda parent, *, keep: calls.append((parent, keep)) or [Path("x")]
    )
    monkeypatch.setattr(suite_conftest, "agy_scratch_base", lambda: None)
    reporter = MagicMock()
    pluginmanager = MagicMock()
    pluginmanager.get_plugin.return_value = reporter
    session = SimpleNamespace(config=SimpleNamespace(pluginmanager=pluginmanager))

    suite_conftest.pytest_sessionstart(session)

    assert calls == [(suite_conftest._SESSION_STATE_ROOT.parent, suite_conftest._session_circusd_roots(session.config))]
    reporter.write_line.assert_called_once()


def test_given_xdist_worker_session_when_it_starts_then_it_sweeps_nothing(monkeypatch):
    monkeypatch.setattr(suite_conftest, "sweep_dead_run_roots", lambda *_a, **_k: pytest.fail("worker swept"))
    session = SimpleNamespace(config=SimpleNamespace(workerinput={}, pluginmanager=MagicMock()))

    suite_conftest.pytest_sessionstart(session)


@pytest.mark.parametrize(
    ("owner", "swept"),
    [
        pytest.param({"pid": exited_pid(), "create_time": 1.0, "run_id": "aipt-killed"}, True, id="killed-run"),
        pytest.param({"pid": os.getpid(), "create_time": psutil.Process().create_time(), "run_id": "aipt-live"}, False,
                     id="live-run"),
        pytest.param(None, False, id="no-record"),
    ],
)  # fmt: skip
def test_given_agy_bridge_scratch_left_in_a_checkout_when_the_next_run_starts_then_only_a_killed_runs_is_removed(
    tmp_path, monkeypatch, owner, swept
):
    checkout = tmp_path / "checkout"
    scratch = checkout / f"{suite_conftest.agy_scratch_prefix()}left"
    (scratch / "home").mkdir(parents=True)
    if owner is not None:
        (scratch / suite_conftest._RUN_OWNER_RECORD).write_text(json.dumps(owner) + "\n", encoding="utf-8")
    monkeypatch.setattr(suite_conftest, "agy_scratch_base", lambda: checkout)
    session = SimpleNamespace(config=SimpleNamespace(pluginmanager=MagicMock()))

    suite_conftest.pytest_sessionstart(session)

    assert scratch.exists() is not swept


def test_given_an_agy_bridge_test_when_it_runs_then_its_scratch_names_this_process_as_owner(bridge_tmp_path):
    record = json.loads((bridge_tmp_path / suite_conftest._RUN_OWNER_RECORD).read_text("utf-8"))

    assert record["pid"] == os.getpid()
    assert bridge_tmp_path.name.startswith(suite_conftest.agy_scratch_prefix())
