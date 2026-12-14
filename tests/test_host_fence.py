"""Host-wide launch admission through the owning CLI."""

import json
import os
import stat

import pytest
from click.testing import CliRunner
from test_session_boot_relaunch import boot_cli as boot_cli
from test_session_boot_relaunch import boot_record as boot_record
from test_session_boot_relaunch import detached_launch as detached_launch

from ai_cli import main, session_commands
from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli.session_launch import identity as launch_identity
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import terminal as launch_terminal


def _sessions(*args, **kwargs):
    return CliRunner().invoke(main._cli_group, ["sessions", *args], **kwargs)


def _fence(*args):
    return _sessions("_host-fence", *args)


def _status():
    result = _fence("status", "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _take():
    result = _fence("take", "--request-id", "request-1")
    assert result.exit_code == 0, result.output
    return _status()


def test_given_fence_when_taken_retried_and_released_then_only_the_holder_can_change_it():
    assert _status()["state"] == "none"
    held = _take()
    assert held["state"] == "held"
    assert held["request_id"] == "request-1"
    assert held["boot_id"] == registry.current_boot_id()
    assert held["holder"] and held["taken_at"]
    path = registry.registry_path()
    before = path.stat()
    if os.name == "posix":
        assert stat.S_IMODE(before.st_mode) == 0o600

    assert _take() == held
    for action in ("take", "release"):
        result = _fence(action, "--request-id", "request-2")
        assert result.exit_code == 1
        assert held["holder"] in result.output and "request-1" in result.output
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    assert _fence("release", "--request-id", "request-1").exit_code == 0
    assert _status()["state"] == "none"
    after_release = path.stat()
    assert (after_release.st_ino, after_release.st_mtime_ns) != (before.st_ino, before.st_mtime_ns)
    assert _fence("release", "--request-id", "request-1").exit_code == 0


def test_given_held_fence_when_boot_changes_then_replay_can_start(boot_cli, detached_launch, monkeypatch):
    monkeypatch.setattr(state.config, "load_config", lambda **_: boot_cli.cfg)
    monkeypatch.setattr(session_commands, "_launch_recipe", boot_cli.real_launch)
    _take()
    blocked = boot_cli.invoke()
    assert blocked.exit_code == 0, blocked.output
    assert "host fence" in blocked.output
    assert not any(argv[:2] == ["tmux", "new-session"] for argv, _ in detached_launch[0])

    monkeypatch.setattr(registry, "current_boot_id", lambda: "next-boot")
    assert _status()["state"] == "stale-boot"
    assert "held, stale boot" in _fence("status").output
    replay = boot_cli.invoke()
    assert replay.exit_code == 0, replay.output
    assert any(argv[:2] == ["tmux", "new-session"] for argv, _ in detached_launch[0])


def test_given_held_fence_when_replay_uses_shared_admission_then_tmux_is_never_created(detached_launch, boot_record):
    _take()
    with pytest.raises(RuntimeError, match="host fence"):
        session_commands._launch_recipe(boot_record, cause="remote_request")
    assert not any(argv[:2] == ["tmux", "new-session"] for argv, _ in detached_launch[0])


def test_given_held_fence_when_a_local_launch_is_requested_then_tmux_receives_explicit_authorization(
    detached_launch, boot_record, monkeypatch
):
    _take()
    name = boot_record["name"]
    monkeypatch.setattr(main._session, "cleanup_stale_sessions", lambda _config: None)
    monkeypatch.setattr(
        launch_identity, "_resolve_session_identity", lambda *args, **kwargs: (name, name.removeprefix("c-"))
    )
    monkeypatch.setattr(main._session_naming, "resolve_or_prompt_host_alias", lambda *args, **kwargs: "host")
    session_launch._do_session_launch(
        engine="c",
        name=name,
        resume=False,
        once=False,
        bare=False,
        notify=False,
        sandbox=False,
        no_worktree=True,
        remote=False,
        project="",
        is_remote=False,
        project_prefix_override="myproject",
        extra_args=[],
        config={"machine": {"host_id": "host-a"}},
        no_direnv=True,
        detached=True,
    )
    created = [argv for argv, _ in detached_launch[0] if argv[:2] == ["tmux", "new-session"]]
    assert len(created) == 1
    assert f"{state.FULL_EXIT_START_ENV}=explicit" in created[0]
    assert _status()["reservations"] == []


def test_given_registered_run_when_fence_is_taken_then_only_explicit_start_continues(boot_cli, boot_record):
    name = boot_record["name"]
    initial = _sessions("_begin", name)
    assert initial.exit_code == 0, initial.output
    generation = initial.stdout.strip()
    _take()
    relaunch = _sessions("_supervisor-full-exit", name, generation, str(os.getpid()))
    assert relaunch.exit_code == 0, relaunch.output
    assert relaunch.stdout.strip() == "hold"
    assert registry.load_registry()["sessions"][0]["generation"] == generation
    refused = _sessions("_begin", name)
    assert refused.exit_code == 1 and "host fence" in refused.output
    once = _sessions("_run", name, "--", "example-agent")
    assert once.exit_code == 1 and "host fence" in once.output

    explicit = _sessions("_begin", name, env={state.FULL_EXIT_START_ENV: "explicit"})
    assert explicit.exit_code == 0, explicit.output
    generation = explicit.stdout.strip()
    first = _sessions("_supervisor-full-exit", name, generation, "--explicit-start")
    assert first.exit_code == 0 and first.stdout.strip() == "continue"
    next_run = _sessions("_supervisor-full-exit", name, generation)
    assert next_run.exit_code == 0 and next_run.stdout.strip() == "hold"


def test_given_admission_in_flight_when_fence_is_taken_then_status_lists_its_reservation(
    boot_cli, detached_launch, boot_record, monkeypatch
):
    prepare = launch_terminal._prepare_project_environment

    def take_during_launch(*args, **kwargs):
        status = _take()
        assert [row["name"] for row in status["reservations"]] == [boot_record["name"]]
        assert status["reservations"][0]["pid"] == os.getpid()
        return prepare(*args, **kwargs)

    monkeypatch.setattr(launch_terminal, "_prepare_project_environment", take_during_launch)
    boot_cli.real_launch(boot_record)
    assert _status()["reservations"] == []


def test_given_missing_boot_identity_when_taking_fence_then_it_refuses_without_writing(monkeypatch):
    monkeypatch.setattr(registry, "current_boot_id", lambda: None)
    result = _fence("take", "--request-id", "request-1")
    assert result.exit_code == 1
    assert "cannot establish the current boot ID" in result.output
    assert _status()["state"] == "none"
    assert not registry.registry_path().exists()
