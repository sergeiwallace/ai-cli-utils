"""Boot decisions and detached replay use isolated state and a fake tmux."""

import json
import subprocess
import sys
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import main, session_commands, session_script
from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli.iterm2_restore import LAUNCH_REASON_VAR
from ai_cli.session_cli import attach as cli_attach
from ai_cli.session_launch import agy_once as launch_agy_once
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_launch import identity as launch_identity
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import migration as launch_migration
from ai_cli.session_launch import remote as launch_remote
from ai_cli.session_launch import terminal as launch_terminal

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

#: The launch guard itself, captured before any fixture replaces it.
_REAL_FINISH = launch_migration._finish_recorded_migrations


@pytest.fixture
def boot_record(tmp_path, monkeypatch):
    from ai_cli import session_naming

    (tmp_path / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n')
    session_naming.alias_sources()[0].write_text('[aliases]\ntest-host = "host"\n')
    return {
        "id": "record-1",
        "name": "c-myproject-host-1",
        "kind": "local",
        "owning_host": "host-a",
        "boot_id": "previous-boot",
        "run_state": "running",
        "relaunch": "auto",
        "boot_recipe": {
            "session_name": "c-myproject-host-1",
            "owning_host": "host-a",
            "cwd": tmp_path.as_posix(),
            "project": "myproject",
            "engine": "c",
            "options": {"no_direnv": True},
            "extra_args": ["--model", "example-model"],
            "shell": "sh",
            "argv": ["ai", "c", "c-myproject-host-1", "--project-prefix", "myproject"],
        },
    }


def decide(record, **overrides):
    args = {"cfg": state.DEFAULTS | {"on_boot": True}, "host": "host-a", "boot_id": "current-boot", "alive": False}
    args.update(overrides)
    return state.boot_veto(record, **args)


def test_given_disabled_profile_when_boot_checked_then_ac_2_6_switch_is_winning_veto(boot_record):
    boot_record.update(kind="remote", relaunch="never")
    assert decide(boot_record, cfg=state.DEFAULTS) == "session_relaunch.on_boot is off"


def test_given_same_boot_reservation_when_checked_then_ac_2_7_second_attempt_is_refused(boot_record):
    boot_record["relaunched_boot_id"] = "current-boot"
    assert decide(boot_record) == "already attempted in this boot"


def test_given_running_record_when_rebooted_then_ac_2_1_hook_exit_cannot_override_reboot(boot_record):
    boot_record.update(exit={"cause": "manual_exit"}, ended_at="shutdown")
    assert state.cause(boot_record, "current-boot") == "host_reboot"
    assert decide(boot_record) is None


@pytest.mark.parametrize("cause", ["manual_exit", "unknown"])
def test_given_final_exit_when_rebooted_then_ac_2_2_cause_is_logged_veto(boot_record, cause):
    boot_record.update(run_state="exited", supervisor_exit={"cause": cause})
    assert decide(boot_record) == f"cause {cause} forbids boot relaunch"


@pytest.mark.parametrize("policy", ["auto", "never", "always"])
@pytest.mark.parametrize("cause", ["manual_exit", "unknown"])
def test_given_forbidden_cause_and_policy_when_checked_then_ac_2_8_cause_wins(boot_record, policy, cause):
    boot_record.update(run_state="exited", supervisor_exit={"cause": cause}, relaunch=policy)
    # The safety veto remains unconditional even if an unvalidated caller enables it.
    assert decide(boot_record, cfg={"on_boot": True, "causes": [cause]}) == f"cause {cause} forbids boot relaunch"


@pytest.mark.parametrize("policy", ["auto", "never", "always"])
def test_given_policy_when_checked_then_ac_2_3_profile_causes_and_vetoes_apply(boot_record, policy):
    boot_record["relaunch"] = policy
    assert decide(boot_record) == ("policy never forbids boot relaunch" if policy == "never" else None)
    assert decide(boot_record, cfg={"on_boot": True, "causes": []}) is not None
    assert decide(boot_record, alive=True) == "tmux session already exists"


def test_given_live_tmux_when_checked_then_ac_2_4_duplicate_is_refused(boot_record):
    boot_record["relaunched_boot_id"] = "current-boot"
    assert decide(boot_record, alive=True) == "tmux session already exists"
    assert decide(boot_record, alive=None) == "tmux liveness could not be established"


def test_given_remote_and_foreign_records_when_checked_then_ac_2_9_only_owner_replays(boot_record):
    boot_record["boot_recipe"]["options"]["is_remote"] = True
    assert decide(boot_record) is None
    assert decide(boot_record, host="host-b") == "foreign or remote session"
    boot_record["kind"] = "remote"
    assert decide(boot_record) == "foreign or remote session"


def test_given_safety_tombstone_when_checked_then_boot_refuses_before_liveness(boot_record):
    path = state.tombstone_path(boot_record["name"], "host-a")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    assert decide(boot_record, alive=True) == "deny-boot safety file exists"


@pytest.mark.parametrize("missing", ["cwd", "session_name", "options", "engine", "owning_host", "argv"])
def test_given_incomplete_recipe_when_checked_then_ac_2_10_replay_is_refused(boot_record, missing):
    del boot_record["boot_recipe"][missing]
    assert decide(boot_record).startswith("unsupported or incomplete boot recipe: ")


def test_given_missing_boot_identity_when_checked_then_unknown_is_refused(boot_record):
    assert decide(boot_record, boot_id=None) == "cause unknown forbids boot relaunch"
    del boot_record["boot_id"]
    assert decide(boot_record) == "cause unknown forbids boot relaunch"


@pytest.fixture
def boot_cli(boot_record, monkeypatch):
    monkeypatch.delenv("AI_HOST", raising=False)
    cfg = {"machine": {"host_id": "host-a"}, "session_relaunch": {"on_boot": True, "network_probe": ""}}
    monkeypatch.setattr(state.config, "load_config", lambda **_kwargs: cfg)
    monkeypatch.setattr(session_commands, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(registry, "current_boot_id", lambda: "current-boot")
    registry._mutate(lambda doc: doc["sessions"].append(deepcopy(boot_record)) or True)
    monkeypatch.setattr(registry, "_local_session_alive", lambda name: False)
    launches = []
    real_launch = session_commands._launch_recipe
    monkeypatch.setattr(
        session_commands, "_launch_recipe", lambda record, **_kwargs: launches.append(deepcopy(record)), raising=False
    )
    publish = Mock()
    monkeypatch.setattr(session_commands.session_state_publish, "publish", publish)
    return SimpleNamespace(
        cfg=cfg,
        launches=launches,
        real_launch=real_launch,
        publish=publish,
        invoke=lambda *args: CliRunner().invoke(main._cli_group, ["sessions", "relaunch", "--boot", *args]),
    )


def test_given_switch_off_when_cli_runs_then_ac_2_6_nothing_launches_and_off_is_logged(boot_cli):
    boot_cli.cfg["session_relaunch"]["on_boot"] = False
    result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    assert "on_boot is off" in result.output
    assert not boot_cli.launches


def test_given_reboot_when_cli_runs_twice_then_ac_2_7_reservation_precedes_only_spawn(boot_cli):
    observed = []

    def launch(record, **_kwargs):
        observed.append(registry.load_registry()["sessions"][0]["relaunched_boot_id"])

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(session_commands, "_launch_recipe", launch, raising=False)
        assert boot_cli.invoke().exit_code == 0
        result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    assert observed == ["current-boot"]
    assert "already attempted in this boot" in result.output


@pytest.mark.parametrize("failed", [False, True])
def test_given_attempt_then_reattach_when_retried_then_ac_2_11_reservation_and_policy_survive(
    boot_cli, monkeypatch, failed
):
    from ai_cli import session_launch_state

    calls = []

    def launch(record, **_kwargs):
        calls.append(record)
        if failed:
            raise RuntimeError("example launch failure")

    monkeypatch.setattr(session_commands, "_launch_recipe", launch, raising=False)
    first = boot_cli.invoke()
    assert first.exit_code == (1 if failed else 0), first.output
    session_launch_state.reattach("c-myproject-host-1")
    assert boot_cli.invoke().exit_code == 0
    assert len(calls) == 1
    registry._mutate(lambda doc: doc["sessions"][0].update(relaunch="never", relaunched_boot_id="older-boot") or True)
    session_launch_state.reattach("c-myproject-host-1")
    result = boot_cli.invoke()
    assert "policy never" in result.output
    assert len(calls) == 1


def test_given_dry_run_when_cli_runs_then_each_winning_veto_prints_without_writes(boot_cli):
    before = registry.registry_path().read_bytes()
    result = boot_cli.invoke("--dry-run")
    assert result.exit_code == 0, result.output
    assert "c-myproject-host-1" in result.output and "host_reboot" in result.output
    assert registry.registry_path().read_bytes() == before
    assert not boot_cli.launches
    boot_cli.publish.assert_not_called()


@pytest.mark.parametrize("antigravity", [None, True, False])
def test_given_family_config_when_boot_is_previewed_then_it_only_admits_eligible_families(
    boot_record, monkeypatch, antigravity
):
    monkeypatch.delenv("AI_HOST", raising=False)
    monkeypatch.setattr(session_commands, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(registry, "current_boot_id", lambda: "current-boot")
    monkeypatch.setattr(registry, "_local_session_alive", lambda _name: False)
    config_path = Path(state.config.config_file_text())
    config_path.parent.mkdir(exist_ok=True)
    override = "" if antigravity is None else f"on_boot_by_family.antigravity = {str(antigravity).lower()}\n"
    config_path.write_text(
        '[machine]\nhost_id = "host-a"\nos_type = "linux"\n[session_relaunch]\non_boot = true\n' + override,
        encoding="utf-8",
    )
    agy = deepcopy(boot_record)
    agy.update(id="record-2", name="g-myproject-host-2")
    agy["boot_recipe"].update(engine="g", session_name=agy["name"], argv=["ai", "g", agy["name"]])
    manual = deepcopy(agy)
    manual.update(
        id="record-3", name="g-myproject-host-3", run_state="exited", supervisor_exit={"cause": "manual_exit"}
    )
    manual["boot_recipe"].update(session_name=manual["name"], argv=["ai", "g", manual["name"]])
    registry._mutate(lambda doc: doc["sessions"].extend([boot_record, agy, manual]) or True)
    before = registry.registry_path().stat()

    result = CliRunner().invoke(main._cli_group, ["sessions", "relaunch", "--boot", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert f"{boot_record['name']}: would relaunch detached: host_reboot" in result.output
    assert f"{manual['name']}: cause manual_exit forbids boot relaunch" in result.output
    decision = (
        "would relaunch detached: host_reboot"
        if antigravity
        else "session_relaunch.on_boot_by_family.antigravity is off"
    )
    assert f"{agy['name']}: {decision}" in result.output
    after = registry.registry_path().stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


@pytest.fixture
def detached_launch(boot_record, monkeypatch):
    monkeypatch.chdir(boot_record["boot_recipe"]["cwd"])
    monkeypatch.setattr(state.config, "load_config", lambda **_kwargs: {"machine": {"host_id": "host-a"}})
    calls = []
    marker = [""]
    existing = [False]

    class LaunchSys:
        platform = "linux"

        def __getattr__(self, name):
            return getattr(sys, name)

    launch_sys = LaunchSys()
    for module in (
        main,
        launch_terminal,
        launch_engine_command,
        launch_remote,
        launch_agy_once,
        launch_identity,
        session_launch,
    ):
        monkeypatch.setattr(module, "sys", launch_sys)
    monkeypatch.setattr(launch_engine_command, "_is_root", lambda: False)

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        text, error, code = "", "", 0
        if argv[:2] == ["tmux", "has-session"]:
            code = 0 if existing[0] else 1
            error = "" if existing[0] else "can't find session"
        elif argv[:2] == ["tmux", "new-session"]:
            text = "$1\n"
            existing[0] = True
        elif argv[:2] == ["tmux", "set-option"] and "@ai_cli_session_generation" in argv:
            marker[0] = argv[-1]
        elif argv[:2] == ["tmux", "display-message"]:
            text = f"$1\t{boot_record['name']}\t{marker[0]}"
        return subprocess.CompletedProcess(argv, code, text, error)

    monkeypatch.setattr(main.subprocess, "run", run)
    monkeypatch.setattr(launch_terminal, "_exec_handoff", Mock(side_effect=AssertionError("must not attach or exec")))
    monkeypatch.setattr(launch_terminal, "_session_shell_or_exit", lambda: "sh")
    monkeypatch.setattr(main._tmux_setup, "tmux_runs", lambda: True)
    monkeypatch.setattr(main._tmux_setup, "formats_expand", lambda: True)
    monkeypatch.setattr(main._tmux_setup, "probe", lambda **kw: SimpleNamespace(versions_disagree=False))
    monkeypatch.setattr(main._tmux_setup, "report_lines", lambda **kw: [])
    monkeypatch.setattr(
        main._compact_transport,
        "resolve",
        lambda **kw: SimpleNamespace(must_refuse=False, platform_limited=False, detail="tmux"),
    )
    for module, names in (
        (main._session, ["cleanup_stale_sessions", "build_session_name"]),
        (launch_terminal, ["_start_session_wake_watcher"]),
        (main._iterm2, ["_emit_iterm2_profile_setup", "_configure_tmux_for_iterm2", "_rename_tmux_window"]),
    ):
        for name in names:
            monkeypatch.setattr(module, name, Mock(side_effect=AssertionError(f"unexpected boot action: {name}")))
    monkeypatch.setattr(launch_migration, "_finish_recorded_migrations", Mock())
    monkeypatch.setattr(main._iterm2, "_load_iterm2_config", dict)
    monkeypatch.setattr(main._iterm2, "_assign_iterm2_color_slot", lambda *a, **kw: None)
    monkeypatch.setattr(
        main._session_naming, "resolve_or_prompt_host_alias", Mock(side_effect=AssertionError("prompt"))
    )
    monkeypatch.setattr("ai_cli.trust.ensure_workspace_trusted", lambda *a: None)
    script = Mock(return_value="true\n")
    monkeypatch.setattr(session_script, "get_engine_script", script)
    for variable in ("ITERM_SESSION_ID", "TERM_PROGRAM", "TMUX"):
        monkeypatch.delenv(variable, raising=False)
    return calls, script


def test_given_detached_replay_when_launched_then_periodic_observer_is_scheduled(
    detached_launch, boot_record, monkeypatch
):
    start = Mock()
    monkeypatch.setattr(main._process_manager, "_start_stale_session_reaper_for_launch", start)
    session_commands._launch_recipe(boot_record)
    start.assert_called_once_with()
    assert any(argv[:2] == ["tmux", "new-session"] for argv, _kwargs in detached_launch[0])


@pytest.mark.parametrize("mode", ["ordinary", "indexed-reattach", "named-reattach", "remote", "once", "bare"])
def test_given_recipe_without_terminal_when_replayed_then_ac_2_10_exact_detached_name(
    detached_launch, boot_record, mode
):
    calls, script = detached_launch
    recipe = boot_record["boot_recipe"]
    if mode.endswith("reattach"):
        boot_record["relaunch_argv"] = ["ai", "c", "-r", "1" if mode.startswith("indexed") else "review"]
    if mode == "remote":
        recipe["options"]["is_remote"] = True
    if mode in ("once", "bare"):
        recipe["options"][mode] = True
    if mode == "bare":
        recipe["command"] = ["example-agent", "--option", "value with spaces"]
    session_commands._launch_recipe(boot_record)
    created = [argv for argv, kw in calls if argv[:2] == ["tmux", "new-session"]]
    assert len(created) == 1
    assert "-d" in created[0]
    assert created[0][created[0].index("-s") + 1] == boot_record["name"]
    assert not any("attach-session" in argv for argv, kw in calls)
    if mode == "bare":
        assert "example-agent --option 'value with spaces'" in created[0][-1]
        assert str(Path(recipe["cwd"])) in created[0][-1]
    if mode not in ("once", "bare"):
        assert script.call_args.args[1] == "myproject-host-1"
        assert Path(script.call_args.args[7]) == Path(recipe["cwd"])


def test_given_detached_boot_launch_when_attach_used_later_then_ac_2_5_existing_attach_still_works(
    detached_launch, boot_record, monkeypatch
):
    session_commands._launch_recipe(boot_record)
    handoff = Mock(side_effect=SystemExit(0))
    monkeypatch.setattr(launch_terminal, "_exec_handoff", handoff)
    with pytest.raises(SystemExit):
        cli_attach._do_attach(boot_record["name"])
    handoff.assert_called_once_with("tmux", ["tmux", "attach-session", "-t", boot_record["name"]])


def test_given_remote_origin_recipe_when_replayed_then_tmux_and_wrapper_keep_the_remote_identity(
    detached_launch, boot_record
):
    name = "c-r-myproject-host-1"
    boot_record["name"] = name
    recipe = boot_record["boot_recipe"]
    recipe["session_name"] = name
    recipe["options"]["is_remote"] = True
    recipe["argv"][2] = name
    recipe["argv"].append("--is-remote")
    session_commands._launch_recipe(boot_record)
    calls, script = detached_launch
    created = [argv for argv, _ in calls if argv[:2] == ["tmux", "new-session"]]
    assert len(created) == 1
    assert created[0][created[0].index("-s") + 1] == name
    assert script.call_args.args[2] == name
    assert script.call_args.kwargs["is_remote"] is True


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_running_shutdown_record_when_boot_cli_replays_then_ac_2_1_detached_tmux_is_created(
    boot_cli, detached_launch, monkeypatch, platform
):
    monkeypatch.setattr(session_commands, "_launch_recipe", boot_cli.real_launch)
    monkeypatch.setattr(state.config, "load_config", lambda **_kwargs: boot_cli.cfg)
    monkeypatch.setattr(session_commands.sys, "platform", platform)
    monkeypatch.setattr(main.sys, "platform", platform)
    result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    record = registry.load_registry()["sessions"][0]
    assert record["run_state"] == "relaunched"
    assert record["boot_decision"]["cause"] == "host_reboot"
    assert record["boot_decision"]["reason"] == "relaunched detached"
    calls, _ = detached_launch
    created = [argv for argv, kw in calls if argv[:2] == ["tmux", "new-session"]]
    assert len(created) == 1 and "-d" in created[0]
    assert not any("attach-session" in argv for argv, kw in calls)


def test_given_destination_and_initiator_records_when_boot_runs_then_ac_2_9_only_local_owner_spawns(boot_cli):
    def add_remote(doc):
        local = doc["sessions"][0]
        local["boot_recipe"]["options"]["is_remote"] = True
        remote = deepcopy(local)
        remote.update(id="remote-1", kind="remote")
        doc["sessions"].append(remote)
        return True

    registry._mutate(add_remote)
    result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    assert len(boot_cli.launches) == 1
    assert boot_cli.launches[0]["boot_recipe"]["options"]["is_remote"]
    assert "foreign or remote session" in result.output


@pytest.mark.parametrize("cause", ["manual_exit", "unknown"])
@pytest.mark.parametrize("policy", ["auto", "never", "always"])
def test_given_forbidden_final_exit_when_cli_runs_then_ac_2_8_winning_cause_is_logged(boot_cli, cause, policy):
    registry._mutate(
        lambda doc: (
            doc["sessions"][0].update(run_state="exited", supervisor_exit={"cause": cause}, relaunch=policy) or True
        )
    )
    result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    assert f"cause {cause} forbids boot relaunch" in result.output
    assert not boot_cli.launches


def test_given_overlapping_boot_invocation_when_reserved_then_ac_2_7_only_one_spawns(boot_cli, monkeypatch):
    nested = []

    def launch(record, **_kwargs):
        nested.append(boot_cli.invoke())

    monkeypatch.setattr(session_commands, "_launch_recipe", launch)
    assert boot_cli.invoke().exit_code == 0
    assert len(nested) == 1
    assert nested[0].exit_code == 0
    assert "already attempted in this boot" in nested[0].output


def test_given_reservation_persistence_failure_when_boot_runs_then_no_agent_starts(boot_cli, monkeypatch):
    def fail_write(*args):
        raise OSError("storage unavailable")

    monkeypatch.setattr(registry, "_write", fail_write)
    assert boot_cli.invoke().exit_code != 0
    assert not boot_cli.launches


@pytest.mark.parametrize("unavailable", ["network", "directory"])
def test_given_readiness_timeout_when_boot_runs_then_skip_is_logged_without_reservation(
    boot_cli, monkeypatch, unavailable
):
    boot_cli.cfg["session_relaunch"]["network_wait_seconds"] = 0
    boot_cli.cfg["session_relaunch"]["network_probe"] = "example.com:443"

    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(session_commands.socket, "create_connection", offline)
    if unavailable == "directory":
        registry._mutate(
            lambda doc: (
                doc["sessions"][0]["boot_recipe"].update(
                    cwd=str(session_commands.Path(doc["sessions"][0]["boot_recipe"]["cwd"]) / "missing")
                )
                or True
            )
        )
    result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    assert f"{'network probe' if unavailable == 'network' else 'session directory'} is unavailable" in result.output
    assert not boot_cli.launches
    assert "relaunched_boot_id" not in registry.load_registry()["sessions"][0]


def test_given_manual_exit_during_readiness_when_boot_reserves_then_final_exit_wins(boot_cli, monkeypatch):
    def final_exit(recipe, cfg):
        registry._mutate(
            lambda doc: doc["sessions"][0].update(run_state="exited", supervisor_exit={"cause": "manual_exit"}) or True
        )

    monkeypatch.setattr(session_commands, "_wait_for_boot_recipe", final_exit)
    result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    assert "cause manual_exit" in result.output
    assert not boot_cli.launches


def test_given_publish_target_when_boot_finishes_then_existing_publisher_is_ticked(boot_cli):
    boot_cli.cfg["session_relaunch"]["publish"] = {"repo": "example-repo"}
    assert boot_cli.invoke().exit_code == 0
    boot_cli.publish.assert_called_once_with(tick=True)


def test_given_initial_duplicate_veto_when_session_disappears_then_no_launch_skips_readiness(boot_cli, monkeypatch):
    answers = iter([True, False])
    monkeypatch.setattr(registry, "_local_session_alive", lambda name: next(answers))
    result = boot_cli.invoke()
    assert result.exit_code == 0, result.output
    assert "tmux session already exists" in result.output
    assert not boot_cli.launches


def test_given_directory_and_network_recovery_when_waiting_then_launch_can_proceed_within_deadline(
    boot_record, monkeypatch, tmp_path
):
    recipe = boot_record["boot_recipe"]
    directory = tmp_path / "later"
    recipe["cwd"] = directory.as_posix()
    clock = [0.0]
    probes = []

    def sleep(seconds):
        clock[0] += seconds
        directory.mkdir(exist_ok=True)

    def connect(endpoint, *, timeout):
        probes.append((endpoint, timeout))
        if len(probes) == 1:
            raise OSError("offline")
        return nullcontext()

    monkeypatch.setattr(session_commands, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(session_commands.socket, "create_connection", connect)
    cfg = state.DEFAULTS | {"network_wait_seconds": 3, "network_probe": "example.com:443"}
    assert session_commands._wait_for_boot_recipe(recipe, cfg) is None
    assert clock[0] == 2
    assert len(probes) == 2
    assert all(endpoint == ("example.com", 443) and 0 < timeout <= 2 for endpoint, timeout in probes)


def test_given_settled_terminal_exit_when_reserved_then_resume_receives_original_cause(boot_record, monkeypatch):
    boot_record.update(
        run_state="relaunched",
        supervisor_exit={"cause": "terminal_quit_or_crash"},
        boot_decision={"cause": "terminal_quit_or_crash"},
    )
    reasons = []
    monkeypatch.setattr(session_launch, "_do_session_launch", lambda **kwargs: reasons.append(kwargs["launch_reason"]))
    monkeypatch.setattr(state.config, "load_config", dict)
    monkeypatch.setenv(LAUNCH_REASON_VAR, "previous-reason")
    session_commands._launch_recipe(boot_record)
    assert reasons == ["terminal_quit_or_crash"]
    assert session_commands.os.environ[LAUNCH_REASON_VAR] == "previous-reason"


@pytest.fixture
def named_cli(boot_cli):
    boot_cli.invoke = lambda *args: CliRunner().invoke(main._cli_group, ["sessions", "relaunch", *args])
    return boot_cli


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_owned_dead_session_when_named_relaunch_then_ac_p_1_recipe_creates_detached_tmux(
    named_cli, detached_launch, monkeypatch, platform
):
    named_cli.cfg["session_relaunch"]["on_boot"] = False
    registry._mutate(
        lambda doc: (
            doc["sessions"][0].update(relaunch="never", run_state="exited", supervisor_exit={"cause": "manual_exit"})
            or True
        )
    )
    real_launch = named_cli.real_launch
    reasons = []

    def launch(record, **kwargs):
        reasons.append(kwargs["cause"])
        real_launch(record, **kwargs)

    monkeypatch.setattr(session_commands, "_launch_recipe", launch)
    monkeypatch.setattr(state.config, "load_config", lambda **_kwargs: named_cli.cfg)
    monkeypatch.setattr(session_commands.sys, "platform", platform)
    monkeypatch.setattr(main.sys, "platform", platform)
    result = named_cli.invoke("c-myproject-host-1")
    assert result.exit_code == 0, result.output
    calls, _ = detached_launch
    created = [argv for argv, kw in calls if argv[:2] == ["tmux", "new-session"]]
    assert len(created) == 1 and "-d" in created[0]
    assert created[0][created[0].index("-s") + 1] == "c-myproject-host-1"
    assert not any("attach-session" in argv for argv, kw in calls)
    assert reasons == ["remote_request"]
    record = registry.load_registry()["sessions"][0]
    assert record["relaunch"] == "never"
    assert record["relaunch_decision"]["cause"] == "remote_request"
    assert record["relaunch_decision"]["reason"] == "relaunched detached"


@pytest.mark.parametrize(
    ("change", "alive", "slug", "reason"),
    [
        ({}, True, "c-myproject-host-1", "tmux session already exists"),
        ({}, None, "c-myproject-host-1", "tmux liveness could not be established"),
        ({}, False, "missing-session", "unknown session"),
        ({"owning_host": "host-b"}, False, "c-myproject-host-1", "not owned by this host"),
        ({"kind": "remote"}, False, "c-myproject-host-1", "not owned by this host"),
        ({"boot_recipe": {}}, False, "c-myproject-host-1", "unsupported or incomplete boot recipe"),
    ],
)
def test_given_ineligible_session_when_named_relaunch_then_ac_p_2_refuses_without_launch_or_change(
    named_cli, monkeypatch, change, alive, slug, reason
):
    registry._mutate(lambda doc: doc["sessions"][0].update(change) or True)
    monkeypatch.setattr(registry, "_local_session_alive", lambda name: alive)
    before = registry.registry_path().read_bytes()
    result = named_cli.invoke(slug)
    assert result.exit_code != 0
    assert reason in result.output
    assert not named_cli.launches
    assert registry.registry_path().read_bytes() == before
    named_cli.publish.assert_not_called()


@pytest.mark.parametrize("slug", ["", "bad/name", "bad\n", "é"])
def test_given_invalid_slug_when_named_relaunch_then_ac_4_3_refuses_before_registry_read(named_cli, monkeypatch, slug):
    monkeypatch.setattr(registry, "load_registry", lambda: pytest.fail("invalid name read registry"))
    result = named_cli.invoke(slug)
    assert result.exit_code != 0
    assert "session name" in result.output
    assert not named_cli.launches


@pytest.mark.parametrize("arguments", [[], ["--boot", "c-myproject-host-1"]])
def test_given_invalid_relaunch_mode_when_invoked_then_ac_p_3_refuses_before_registry_read(
    named_cli, monkeypatch, arguments
):
    monkeypatch.setattr(registry, "load_registry", lambda: pytest.fail("invalid mode read registry"))
    result = named_cli.invoke(*arguments)
    assert result.exit_code != 0
    assert "--boot" in result.output
    assert not named_cli.launches


def test_given_named_dry_run_when_requested_then_no_launch_or_registry_change(named_cli):
    before = registry.registry_path().read_bytes()
    result = named_cli.invoke("c-myproject-host-1", "--dry-run")
    assert result.exit_code == 0, result.output
    assert "would relaunch detached" in result.output
    assert not named_cli.launches
    assert registry.registry_path().read_bytes() == before


def test_given_named_launch_failure_when_requested_then_failure_is_recorded_and_reported(named_cli, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("example failure")

    monkeypatch.setattr(session_commands, "_launch_recipe", fail)
    result = named_cli.invoke("c-myproject-host-1")
    assert result.exit_code != 0
    record = registry.load_registry()["sessions"][0]
    assert record["relaunch_decision"]["cause"] == "remote_request"
    assert record["relaunch_decision"]["reason"] == "launch failed (RuntimeError: example failure)"
    assert "launch failed (RuntimeError: example failure)" in result.output


def test_given_launch_recipe_raises_runtime_error_when_relaunched_then_error_text_lands_in_launch_log_and_output(
    named_cli, monkeypatch, caplog
):
    from ai_cli import launch_logging

    def boom(**kwargs):
        raise RuntimeError("slot collision: writer pid 42 alive")

    monkeypatch.setattr(session_commands, "_launch_recipe", named_cli.real_launch)
    monkeypatch.setattr(session_launch, "_do_session_launch", boom)
    with caplog.at_level("ERROR", logger=state.LOGGER.name):
        result = named_cli.invoke("c-myproject-host-1")
    assert result.exit_code != 0
    expected = "launch failed (RuntimeError: slot collision: writer pid 42 alive)"
    record = registry.load_registry()["sessions"][0]
    assert record["relaunch_decision"]["reason"] == expected
    assert expected in result.output
    assert any(expected in rec.getMessage() for rec in caplog.records)
    log_dir = state.config.get_xdg_state_home() / launch_logging._LOG_DIRECTORY
    logs = list(log_dir.glob("*.log"))
    assert logs, f"expected launch log under {log_dir}"
    assert any(expected in path.read_text(encoding="utf-8") for path in logs)


def test_given_named_reservation_write_failure_when_requested_then_no_launch(named_cli, monkeypatch):
    def fail_write(*args):
        raise OSError("storage unavailable")

    monkeypatch.setattr(registry, "_write", fail_write)
    result = named_cli.invoke("c-myproject-host-1")
    assert result.exit_code != 0
    assert not named_cli.launches


def test_given_remote_request_when_recipe_runs_then_cause_overrides_boot_and_environment_is_restored(
    boot_record, monkeypatch
):
    boot_record["boot_decision"] = {"cause": "host_reboot"}
    reasons = []
    monkeypatch.setattr(session_launch, "_do_session_launch", lambda **kwargs: reasons.append(kwargs["launch_reason"]))
    monkeypatch.setenv(LAUNCH_REASON_VAR, "previous-reason")
    session_commands._launch_recipe(boot_record, cause="remote_request")
    assert reasons == ["remote_request"]
    assert session_commands.os.environ[LAUNCH_REASON_VAR] == "previous-reason"


def test_given_default_host_identity_when_named_relaunch_then_registry_host_owns_exactly_one_launch(
    named_cli, monkeypatch
):
    named_cli.cfg["machine"] = {}
    monkeypatch.setenv("AI_HOST", "host-a")

    def use_registry_host(doc):
        record = doc["sessions"][0]
        record["owning_host"] = doc["machine"]
        record["boot_recipe"]["owning_host"] = doc["machine"]
        return True

    registry._mutate(use_registry_host)
    monkeypatch.setattr(
        session_commands, "_launch_recipe", lambda record, **kwargs: named_cli.launches.append(deepcopy(record))
    )
    result = named_cli.invoke("c-myproject-host-1")
    assert result.exit_code == 0, result.output
    assert len(named_cli.launches) == 1
    assert named_cli.launches[0]["boot_recipe"]["session_name"] == "c-myproject-host-1"


PARTIAL = "c-myproject-host-2"


@pytest.fixture
def partial_boot(boot_cli, detached_launch, boot_record, monkeypatch, tmp_path):
    """Two boot records; the ledger records a migration to the second's name whose finish cannot run.

    The recorded repo is gone, so the launch-time finish raises: the migration is partial.
    """
    from ai_cli.session_migrate import MIGRATION_FORMAT, MIGRATION_LEDGER

    monkeypatch.setattr(session_commands, "_launch_recipe", boot_cli.real_launch)
    monkeypatch.setattr(state.config, "load_config", lambda **_kwargs: boot_cli.cfg)
    monkeypatch.setattr(launch_migration, "_finish_recorded_migrations", _REAL_FINISH)
    second = deepcopy(boot_record)
    second.update(id="record-2", name=PARTIAL)
    second["boot_recipe"].update(session_name=PARTIAL, argv=["ai", "c", PARTIAL, "--project-prefix", "myproject"])
    registry._mutate(lambda doc: doc["sessions"].append(second) or True)
    repo = tmp_path / "gone"
    ledger = main._config.get_xdg_state_home() / MIGRATION_LEDGER
    ledger.parent.mkdir(parents=True, exist_ok=True)
    row = {"old": "myproject-old-2", "new": "myproject-host-2", "repo": str(repo), "format": MIGRATION_FORMAT}
    ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return SimpleNamespace(
        cli=boot_cli,
        calls=detached_launch[0],
        finish=f"ai migrate-session myproject-old-2 myproject-host-2 --finish -r {repo}",
    )


def _created(calls) -> list[str]:
    return [argv[argv.index("-s") + 1] for argv, _kw in calls if argv[:2] == ["tmux", "new-session"]]


def _reasons() -> dict[str, str]:
    return {r["name"]: r["boot_decision"]["reason"] for r in registry.load_registry()["sessions"]}


def test_given_a_partial_migration_when_boot_relaunch_runs_then_it_is_refused_and_the_others_relaunch(partial_boot):
    result = partial_boot.cli.invoke()

    assert result.exit_code == 1, result.output
    assert _created(partial_boot.calls) == ["c-myproject-host-1"], "the partial session starts nothing"
    reasons = _reasons()
    assert reasons["c-myproject-host-1"] == "relaunched detached"
    assert reasons[PARTIAL].startswith("refused: ")
    assert partial_boot.finish in reasons[PARTIAL]
    refusal = [line for line in result.output.splitlines() if "refusing to launch myproject-host-2" in line]
    assert len(refusal) == 1, result.output
    assert "parts left: migration (failed:" in refusal[0]
    assert partial_boot.finish in refusal[0]
    way_back = f"`ai sessions relaunch {PARTIAL} -P`"
    assert refusal[0].index(way_back) < refusal[0].index(partial_boot.finish), "the way back comes first"
    assert reasons[PARTIAL].index(way_back) < reasons[PARTIAL].index(partial_boot.finish)


def test_given_a_partial_migration_when_named_relaunch_runs_then_it_is_refused_with_the_finish_command(partial_boot):
    result = CliRunner().invoke(main._cli_group, ["sessions", "relaunch", PARTIAL])

    assert result.exit_code == 1, result.output
    assert _created(partial_boot.calls) == []
    assert partial_boot.finish in result.output
    way_back = f"`ai sessions relaunch {PARTIAL} -P`"
    refused = [line for line in result.output.splitlines() if f"{PARTIAL}: refused: " in line]
    assert refused, result.output
    for line in refused:
        assert line.index(way_back) < line.index(partial_boot.finish), line


@pytest.mark.parametrize("flag", ["-P", "--allow-partial-migration"])
def test_given_the_override_when_relaunch_runs_then_the_partial_session_starts_and_its_log_names_the_parts(
    partial_boot, flag
):
    result = CliRunner().invoke(main._cli_group, ["sessions", "relaunch", PARTIAL, flag])

    assert result.exit_code == 0, result.output
    assert _created(partial_boot.calls) == [PARTIAL]
    warnings = [line for line in result.output.splitlines() if "with the migration myproject-old-2" in line]
    assert len(warnings) == 1, result.output
    assert "parts left: migration (failed:" in warnings[0]
    logs = sorted((main._config.get_xdg_state_home() / "launch-logs").glob(f"{PARTIAL}-*.log"))
    assert len(logs) == 1
    assert "parts left: migration (failed:" in logs[0].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("recipe_change", "reason", "dry_run"),
    [
        ({"engine": "x"}, "engine 'x' is not one of c, g, p, cx", ["--dry-run"]),
        (
            {"session_name": "c-myproject-old-1"},
            "session_name 'c-myproject-old-1' differs from the record name 'c-myproject-host-1'",
            [],
        ),
        ({"engine": "x"}, "engine 'x' is not one of c, g, p, cx", []),
        (
            {"engine": "g", "argv": ["ai", "g", "c-myproject-host-1"]},
            "session_name 'c-myproject-host-1' does not start with the engine prefix 'g-'",
            [],
        ),
        ({"owning_host": "host-old"}, "owning_host 'host-old' differs from the record's owning_host 'host-a'", []),
        ({"cwd": "relative/dir"}, "cwd 'relative/dir' is not an absolute path", []),
        ({"project": None}, "project is not a string", []),
        ({"options": {"remote": True}}, "options.remote is set", []),
        ({"argv": ["ai", "g", "c-myproject-host-1"]}, "argv does not start with 'ai c'", []),
        ({"extra_args": "--model"}, "extra_args is not a list of strings", []),
        ({"options": {"bare": True}}, "a bare recipe needs a non-empty shell and command list", []),
    ],
)
def test_given_one_bad_recipe_field_when_named_relaunch_then_refusal_names_that_field(
    named_cli, monkeypatch, recipe_change, reason, dry_run
):
    registry._mutate(lambda doc: doc["sessions"][0]["boot_recipe"].update(recipe_change) or True)
    monkeypatch.setattr(registry, "_local_session_alive", lambda name: False)
    result = named_cli.invoke("c-myproject-host-1", *dry_run)
    assert result.exit_code != 0
    assert f"c-myproject-host-1: unsupported or incomplete boot recipe: {reason}" in result.output
    assert not named_cli.launches


def test_given_record_owned_under_another_host_id_when_named_relaunch_then_refusal_names_both_hosts(
    named_cli, monkeypatch
):
    def rehost(doc):
        doc["sessions"][0]["owning_host"] = "host-old"
        doc["sessions"][0]["boot_recipe"]["owning_host"] = "host-old"
        return True

    registry._mutate(rehost)
    monkeypatch.setattr(registry, "_local_session_alive", lambda name: False)
    result = named_cli.invoke("c-myproject-host-1")
    assert result.exit_code != 0
    assert "foreign or remote session; not owned by this host" in result.output
    assert "its owning_host is 'host-old' and this host is 'host-a'" in result.output
    assert not named_cli.launches


@pytest.mark.parametrize("missing", ["cwd", "session_name", "owning_host", "argv", "options", "engine"])
def test_given_recipe_missing_a_field_when_boot_checked_then_veto_names_it(boot_record, missing):
    del boot_record["boot_recipe"][missing]
    veto = decide(boot_record)
    assert veto.startswith("unsupported or incomplete boot recipe: ")
    assert missing in veto.removeprefix("unsupported or incomplete boot recipe: ")


# A reboot is simulated by changing the boot id and the boot time.
BOOTED_AT = 1_800_000_000.0


@pytest.fixture
def rebooted(boot_cli, monkeypatch):
    from ai_cli import session_reconcile

    monkeypatch.setattr(session_reconcile, "boot_time", lambda: BOOTED_AT)
    monkeypatch.setattr(session_reconcile, "_process_alive", lambda record: False)

    def reboot(boot_id, booted):
        monkeypatch.setattr(registry, "current_boot_id", lambda: boot_id)
        monkeypatch.setattr(session_reconcile, "boot_time", lambda: booted)

    boot_cli.reboot = reboot
    return boot_cli


def _row():
    return registry.load_registry()["sessions"][0]


def _update(**fields):
    registry._mutate(lambda doc: doc["sessions"][0].update(fields) or True)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_running_row_kept_down_by_policy_when_boot_relaunch_runs_then_the_row_is_settled_exited(
    rebooted, monkeypatch, platform
):
    monkeypatch.setattr(session_commands.sys, "platform", platform)
    _update(relaunch="never")
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert not rebooted.launches
    row = _row()
    assert state.run_state(row) == "exited"
    assert row["exit"]["cause"] == "host_reboot"
    assert row["exit"]["evidence"]["source"] == "boot_relaunch"
    assert row["boot_decision"]["reason"] == "policy never forbids boot relaunch"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_row_kept_down_at_one_boot_when_policy_turns_auto_before_the_next_boot_then_it_is_not_relaunched(
    rebooted, monkeypatch, platform
):
    monkeypatch.setattr(session_commands.sys, "platform", platform)
    _update(relaunch="never")
    assert rebooted.invoke().exit_code == 0
    _update(relaunch="auto", relaunch_set_by="default")
    rebooted.reboot("next-boot", BOOTED_AT + 86_400)
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert not rebooted.launches
    assert "not running when the host went down" in result.output


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_legacy_row_judged_by_an_earlier_boot_and_never_started_when_boot_relaunch_runs_then_it_is_not_relaunched(
    rebooted, monkeypatch, platform
):
    monkeypatch.setattr(session_commands.sys, "platform", platform)
    _update(
        boot_decision={"boot_id": "middle-boot", "cause": "host_reboot", "reason": "policy never forbids boot relaunch"}
    )
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert not rebooted.launches
    assert "not running when the host went down" in result.output
    assert _row()["exit"]["cause"] == "unknown"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_crash_exit_recorded_before_this_boot_when_boot_relaunch_runs_then_it_is_not_relaunched(
    rebooted, monkeypatch, platform
):
    monkeypatch.setattr(session_commands.sys, "platform", platform)
    _update(
        run_state="exited",
        ended_at="2027-01-14T00:00:00Z",
        supervisor_exit={"cause": "terminal_quit_or_crash", "at": "2027-01-14T00:00:00Z"},
    )
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert not rebooted.launches
    assert "not running when the host went down" in result.output


def test_given_crash_exit_recorded_in_this_boot_when_boot_relaunch_runs_then_it_is_relaunched(rebooted):
    _update(
        run_state="exited",
        ended_at="2027-01-16T00:00:00Z",
        supervisor_exit={"cause": "terminal_quit_or_crash", "at": "2027-01-16T00:00:00Z"},
    )
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert len(rebooted.launches) == 1


def test_given_wind_down_before_this_boot_when_boot_relaunch_runs_then_it_is_relaunched(rebooted):
    rebooted.cfg["session_relaunch"]["causes"] = ["host_reboot", "maintenance_wind_down"]
    _update(
        run_state="exited",
        ended_at="2027-01-14T00:00:00Z",
        supervisor_exit={"cause": "maintenance_wind_down", "at": "2027-01-14T00:00:00Z"},
    )
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert len(rebooted.launches) == 1


def test_given_reservation_from_an_earlier_boot_that_never_started_when_boot_relaunch_runs_then_it_is_not_relaunched(
    rebooted,
):
    _update(run_state="relaunched", relaunched_boot_id="previous-boot")
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert not rebooted.launches
    assert "never started" in result.output
    assert state.run_state(_row()) == "exited"


def test_given_row_replayed_and_running_in_one_boot_when_the_host_reboots_again_then_it_is_relaunched(rebooted):
    assert rebooted.invoke().exit_code == 0
    assert len(rebooted.launches) == 1
    generation = state.begin("c-myproject-host-1")
    assert state.mark_running("c-myproject-host-1", generation=generation, sequence=1)
    rebooted.reboot("next-boot", BOOTED_AT + 86_400)
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert len(rebooted.launches) == 2


def test_given_remote_row_on_the_launcher_host_when_boot_relaunch_runs_then_it_is_neither_replayed_nor_settled(
    rebooted,
):
    _update(kind="remote", name="c-r-myproject-1")
    result = rebooted.invoke()
    assert result.exit_code == 0, result.output
    assert not rebooted.launches
    assert "foreign or remote session" in result.output
    assert _row()["run_state"] == "running"


def test_given_home_taken_over_by_a_remote_session_when_boot_relaunch_runs_then_it_is_skipped(boot_cli):
    state.record_remote_takeover(["c-myproject-host-1"], "c-r-myproject-host-1")

    result = boot_cli.invoke()

    assert result.exit_code == 0, result.output
    assert not boot_cli.launches
    assert "c-myproject-host-1: home taken over by remote session c-r-myproject-host-1" in result.output


def test_given_home_taken_over_when_its_session_is_started_again_here_then_boot_relaunch_replays_it(boot_record):
    registry._mutate(lambda doc: doc["sessions"].append(deepcopy(boot_record)) or True)
    state.record_remote_takeover([boot_record["name"]], "c-r-myproject-host-1")

    state.register(boot_record["name"], recipe=boot_record["boot_recipe"], host="host-a", new_start=True)

    record = registry.load_registry()["sessions"][0]
    assert "remote_takeover" not in record
    assert decide(record) is None


def test_given_a_boot_and_a_requested_relaunch_when_both_run_then_their_launch_logs_name_different_callers(
    boot_record, monkeypatch
):
    from ai_cli import launch_logging

    monkeypatch.setattr(session_launch, "_do_session_launch", lambda **kwargs: None)
    session_commands._launch_recipe(boot_record)
    session_commands._launch_recipe(boot_record, cause="remote_request")

    log_dir = state.config.get_xdg_state_home() / launch_logging._LOG_DIRECTORY
    headers = sorted(path.read_text(encoding="utf-8").splitlines()[0] for path in log_dir.glob("*.log"))
    callers = sorted(header.split(" by ", 1)[1].split(";", 1)[0] for header in headers)
    assert callers == ["boot relaunch", "relaunch (remote_request)"]


def test_given_a_relaunch_when_its_session_starts_then_the_script_and_the_log_share_one_launch_log(partial_boot):
    """The replay hands its launch log to the launch, which names the session in it and gives it
    to the session script; without the path, a relaunched session logged nothing inside tmux."""
    result = CliRunner().invoke(main._cli_group, ["sessions", "relaunch", PARTIAL, "-P"])

    assert result.exit_code == 0, result.output
    (log,) = sorted((main._config.get_xdg_state_home() / "launch-logs").glob(f"{PARTIAL}-*.log"))
    assert f"(tmux session {PARTIAL})" in log.read_text(encoding="utf-8")


def test_given_a_relaunch_that_crashes_when_it_runs_then_the_traceback_is_in_its_launch_log(partial_boot, monkeypatch):
    def crash(*_args, **_kwargs):
        raise ValueError("example relaunch crash")

    monkeypatch.setattr(launch_migration, "_finish_recorded_migrations", crash)

    result = CliRunner().invoke(main._cli_group, ["sessions", "relaunch", PARTIAL])

    assert result.exit_code == 1, result.output
    assert "launch failed (ValueError: example relaunch crash)" in result.output
    (log,) = sorted((main._config.get_xdg_state_home() / "launch-logs").glob(f"{PARTIAL}-*.log"))
    text = log.read_text(encoding="utf-8")
    assert "[launch] crash: Traceback (most recent call last):" in text
    assert "[launch] crash: ValueError: example relaunch crash" in text
