"""Exercise name ownership through the CLI with a real, isolated name registry."""

import shlex
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import run_cli
from name_fleet import FLOW_BACKEND, HOST, HOST_ALIAS, NAMES, REPO, STEM, build_fleet

from ai_cli import name_registry, session_naming

pytestmark = [pytest.mark.usefixtures("registry_backend"), FLOW_BACKEND]
NAME = "demo"


@pytest.fixture
def launches(tmp_path, monkeypatch, register_repo):
    fleet = build_fleet(tmp_path, monkeypatch, names=[*NAMES, NAME, "mock", "stub"])
    repo = fleet.projects / REPO
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    register_repo(repo, REPO)
    monkeypatch.chdir(repo)
    session_naming.alias_sources()[0].write_text(f'[aliases]\n{HOST} = "{HOST_ALIAS}"\n', encoding="utf-8")
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    monkeypatch.setenv("AI_CLI_SKIP_AUTO_UPDATE", "1")
    monkeypatch.setattr("ai_cli.session_cli.services._ensure_dolt_server", Mock())
    monkeypatch.setattr("ai_cli.session._tmux_session_names", Mock(return_value=[]))
    monkeypatch.setattr("ai_cli.tunnel._ensure_nats_tunnel", Mock())
    monkeypatch.setattr("ai_cli.trust.ensure_workspace_trusted", Mock())
    monkeypatch.setattr("ai_cli.agy_session.subscription_refusal", Mock(return_value=None))
    monkeypatch.setattr("ai_cli.agy_session.sign_in_cache_token", Mock(return_value=None))
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda tool: tool if tool in {"agy", "codex", "ssh"} else which(tool))

    started = Mock(side_effect=SystemExit(0))
    monkeypatch.setattr("ai_cli.session.create_worktree", started)
    handoff = Mock(return_value=0)
    monkeypatch.setattr("ai_cli.transport.run_ssh_with_reconnect", handoff)
    monkeypatch.setattr("ai_cli.iterm2._assign_iterm2_color_slot", Mock(return_value=None))
    monkeypatch.setattr("ai_cli.iterm2._emit_iterm2_profile_setup", Mock())
    config = {"remote": {"host": "server.example.com", "user": "user", "transport": "ssh"}}
    run = subprocess.run

    def ssh(command, *args, **kwargs):
        if not isinstance(command, list) or command[0] != "ssh":
            return run(command, *args, **kwargs)
        wrapper = shlex.split(command[-1])[-1]
        if "ai internal allocate-session-name " in wrapper:
            argv = shlex.split(wrapper.split("; ", 1)[1])
            code, out, err = run_cli(argv, config)
            return subprocess.CompletedProcess(command, code, out, err)
        return subprocess.CompletedProcess(command, 0, "/bin/bash\n", "")

    monkeypatch.setattr(subprocess, "run", ssh)
    return SimpleNamespace(fleet=fleet, config=config, started=started, handoff=handoff)


def reserve(fleet, name, client):
    name_registry.reserve_hand_chosen(
        fleet.registry,
        name,
        name_registry.Slot(repo=REPO, repo_alias=REPO, host_alias=HOST_ALIAS, label=None, machine=HOST, client=client),
        add=False,
        via="add-name",
        added_by="test",
        words=frozenset(),
    )


@pytest.mark.parametrize(
    ("engine", "client", "owner"), [("c", "claude-code", "agy"), ("cx", "codex", "agy"), ("g", "agy", "codex")]
)
@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
def test_given_another_clients_name_when_launched_then_it_refuses_before_creating_state(
    launches, engine, client, owner, remote
):
    reserve(launches.fleet, NAME, owner)
    if engine != "g":
        reserve(launches.fleet, "mock", client)
        reserve(launches.fleet, "stub", client)
    before = launches.fleet.tip()

    code, out, err = run_cli(["ai", engine, NAME, "-p", REPO, "-b", "-D", *(["-R"] if remote else [])], launches.config)

    assert code != 0, out + err
    assert f"{NAME} is reserved for {owner}" in err
    assert (f"Names reserved for {client}: mock, stub" if engine != "g" else "No names are reserved for agy") in err
    launches.started.assert_not_called()
    launches.handoff.assert_not_called()
    assert launches.fleet.tip() == before


@pytest.mark.parametrize(("engine", "client"), [("c", "claude-code"), ("cx", "codex"), ("g", "agy")])
@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
def test_given_its_own_reserved_name_when_launched_then_it_uses_that_title(launches, engine, client, remote):
    reserve(launches.fleet, NAME, client)
    before = launches.fleet.tip()

    code, out, err = run_cli(["ai", engine, NAME, "-p", REPO, "-b", "-D", *(["-R"] if remote else [])], launches.config)

    assert code == 0, out + err
    if remote:
        assert f"{engine}-r-{STEM}-{NAME}" in launches.handoff.call_args.args[0][-1]
    else:
        assert launches.started.call_args.args[0] == f"{STEM}-{NAME}"
    assert launches.fleet.tip() == before


@pytest.mark.parametrize("use_spare", [False, True], ids=["unreserved", "spare"])
def test_given_a_free_name_or_own_spare_when_claimed_then_it_is_reserved_for_the_launch_client(launches, use_spare):
    name = NAME
    if use_spare:
        slot = name_registry.Slot(
            repo=REPO, repo_alias=REPO, host_alias=HOST_ALIAS, label=None, machine=HOST, client="codex"
        )
        name_registry.reserve_picked(launches.fleet.registry, slot, words=frozenset())
        [name] = [row["name"] for row in launches.fleet.rows().values() if row["kind"] == "spare"]

    code, out, err = run_cli(["ai", "g", "-N", name, "-p", REPO, "-b", "-D"], launches.config)

    assert code == 0, out + err
    assert launches.started.call_args.args[0] == f"{STEM}-{name}"
    assert launches.fleet.rows()[name]["client"] == "agy"
