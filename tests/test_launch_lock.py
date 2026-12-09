"""The per-session launch lock on every platform, Windows included.

The launch-path tests in test_session_launch_integration.py drive a real tmux server and
are skipped on Windows, where the duplicate launch was seen. These hold the lock in a
real child process, so the kernel's release on process death is what is measured.
"""

import pytest
from launch_lock_holder import launch_lock_held_by_child

from ai_cli import launch_lock


@pytest.fixture(autouse=True)
def _release_after():
    yield
    launch_lock.release()


def test_given_a_launch_holding_the_lock_when_it_is_killed_then_the_next_launch_takes_the_lock_at_once():
    with launch_lock_held_by_child("test-session") as child:
        with pytest.raises(launch_lock.LaunchLockTimeout):
            launch_lock.acquire("test-session", timeout=0.2)
        child.kill()
        child.wait()

    waited = []
    launch_lock.acquire("test-session", timeout=0, on_wait=waited.append)

    assert waited == []


def test_given_a_live_holder_when_the_wait_runs_out_then_the_refusal_names_the_session_and_the_holder_pid():
    with launch_lock_held_by_child("test-session") as child:
        waited = []
        with pytest.raises(launch_lock.LaunchLockTimeout) as refused:
            launch_lock.acquire("test-session", timeout=0.2, on_wait=waited.append)

    assert "test-session" in str(refused.value)
    assert f"pid {child.pid}" in str(refused.value)
    assert len(waited) == 1 and f"pid {child.pid}" in waited[0]
