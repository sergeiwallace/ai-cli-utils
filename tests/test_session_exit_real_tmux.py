"""exit-session against a real tmux server: a session that already ended is cleaned up, not refused.

tmux 3.7c expands ``display-message -t '$N'`` and ``if-shell -F -t '$N'`` with empty fields and
exits 0 when no session ``$N`` exists, so the fences must not read that answer as a changed owner.
These cases run a real tmux server on the per-test socket directory that ``conftest`` isolates.
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from ai_cli import session_exit as exit_lib
from ai_cli import session_run_state as state

pytestmark = [
    pytest.mark.real_tmux,
    pytest.mark.skipif(os.name != "posix" or shutil.which("tmux") is None, reason="needs a real POSIX tmux"),
]

TOKEN = "token-1"


def _tmux(*args: str) -> str:
    return subprocess.run([shutil.which("tmux"), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def server():
    _tmux("new-session", "-d", "-s", "keeper", "sleep 300")
    try:
        yield
    finally:
        subprocess.run([shutil.which("tmux"), "kill-server"], check=False, capture_output=True)


@pytest.fixture
def running(tmp_path):
    state.register("c-session-1", recipe={"argv": ["ai", "c"], "cwd": str(tmp_path)}, host="host-a")
    generation = state.begin("c-session-1")
    assert state.mark_running("c-session-1", generation=generation, sequence=1)
    return generation


def _session(generation: str) -> str:
    session_id = _tmux("new-session", "-d", "-P", "-F", "#{session_id}", "-s", "session-1", "sleep 300")
    _tmux("set-option", "-t", session_id, "@ai_cli_session_generation", generation)
    return session_id


def _exit(generation: str, session_id: str) -> exit_lib.ExitResult:
    return exit_lib.exit_session(
        "c-session-1",
        host="host-a",
        generation=generation,
        timeout=2,
        tmux=exit_lib.TmuxIdentity(session_id, TOKEN),
    )


def _sessions() -> set[str]:
    return set(_tmux("list-sessions", "-F", "#{session_id}").split())


def test_given_the_recorded_tmux_session_already_ended_when_exit_session_runs_then_cleanup_completes(server, running):
    session_id = _session(TOKEN)
    _tmux("kill-session", "-t", session_id)

    result = _exit(running, session_id)

    assert result.complete, result.errors
    assert _exit(running, session_id).complete


def test_given_the_recorded_tmux_session_is_live_and_owned_when_exit_session_runs_then_only_it_is_removed(
    server, running
):
    session_id = _session(TOKEN)
    keeper = _sessions() - {session_id}

    result = _exit(running, session_id)

    assert result.complete, result.errors
    assert _sessions() == keeper


def test_given_the_recorded_tmux_session_now_carries_another_generation_when_exit_session_runs_then_it_is_refused_and_kept(
    server, running
):
    session_id = _session("replacement")

    result = _exit(running, session_id)

    assert not result.complete
    assert result.errors == ("tmux session identity mismatch",)
    assert session_id in _sessions()
