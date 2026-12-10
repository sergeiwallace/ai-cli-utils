"""Exit a session by its canonical name when another registration shares that name."""

import psutil
import pytest
from click.testing import CliRunner
from process_ownership import reap, spawn_owned_sleeper

from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli.main import _cli_group as cli


@pytest.fixture
def two_registrations(tmp_path, monkeypatch):
    """A running local launch and a remote launch of the same canonical name, both on this host."""
    monkeypatch.setattr(psutil.Process, "parents", lambda self: [])
    proc = spawn_owned_sleeper()
    try:
        host = (
            state.config.load_config(read_only=True).get("machine", {}).get("host_id")
            or registry.load_registry()["machine"]
        )
        live, other = "c-session-1", "c-r-session-1"
        for name in (other, live):
            state.register(name, recipe={"argv": ["ai", "c"], "cwd": str(tmp_path)}, host=host)
            state.mark_running(name, generation=state.begin(name))
        generation = state._find(registry.load_registry(), live)["generation"]

        def bind(doc):
            state._find(doc, live)["supervisor_identity"] = {
                "pid": proc.pid,
                "started_at": psutil.Process(proc.pid).create_time(),
                "generation": generation,
            }
            return True

        registry._mutate(bind)
        yield proc, live, other
    finally:
        reap(proc)


def test_given_an_exited_registration_of_the_name_when_exited_by_canonical_name_then_the_running_one_exits(
    two_registrations,
):
    proc, live, other = two_registrations
    other_generation = state._find(registry.load_registry(), other)["generation"]
    assert state.mark(other, "exited", cause="manual_exit", generation=other_generation)
    other_before = state._find(registry.load_registry(), other)

    result = CliRunner().invoke(cli, ["exit-session", "session-1", "-t", "0.1"])

    assert result.exit_code == 0, result.output
    proc.wait(timeout=3)
    assert state.run_state(state._find(registry.load_registry(), live)) == "exited"
    assert state._find(registry.load_registry(), other) == other_before


def test_given_two_running_registrations_of_the_name_when_exited_by_canonical_name_then_it_refuses(
    two_registrations,
):
    proc, live, other = two_registrations
    before = registry.registry_path().read_bytes()

    result = CliRunner().invoke(cli, ["exit-session", "session-1", "-t", "0.1"])

    assert result.exit_code != 0
    assert f"names several registered sessions ({other}, {live})" in result.output
    assert registry.registry_path().read_bytes() == before
    assert proc.poll() is None
