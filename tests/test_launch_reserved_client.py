"""Exercise name ownership through the CLI with a real, isolated name registry."""

import shlex
import shutil
import subprocess
import sys
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import run_cli
from name_fleet import FLOW_BACKEND, HOST, HOST_ALIAS, NAMES, OTHER_HOST, REPO, STEM, build_fleet

from ai_cli import name_registry, session_naming, session_registry, session_run_state

pytestmark = [pytest.mark.usefixtures("registry_backend"), FLOW_BACKEND]
NAME = "demo"
CLIENTS = {"c": "claude-code", "cx": "codex", "g": "agy", "p": "pi"}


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
    monkeypatch.setattr(
        shutil, "which", lambda tool: tool if tool in {"agy", "codex", "pi", "ssh", "mosh"} else which(tool)
    )

    started = Mock(side_effect=SystemExit(0))
    monkeypatch.setattr("ai_cli.session.create_worktree", started)
    handoff = Mock(return_value=0)
    mosh_handoff = AsyncMock(return_value=0)
    process = Mock(side_effect=AssertionError("client process started"))
    monkeypatch.setattr("ai_cli.session_launch.terminal._exec_handoff", process)
    reconcile = Mock()
    monkeypatch.setattr("ai_cli.name_reconcile_trigger._spawn", reconcile)
    tmux_create = Mock(side_effect=AssertionError("tmux session created"))
    monkeypatch.setattr("ai_cli.transport.run_ssh_with_reconnect", handoff)
    monkeypatch.setattr("ai_cli.transport._run_transport_loop", mosh_handoff)
    monkeypatch.setattr("ai_cli.iterm2._assign_iterm2_color_slot", Mock(return_value=None))
    monkeypatch.setattr("ai_cli.iterm2._emit_iterm2_profile_setup", Mock())
    config = {
        "remote": {"host": "server.example.com", "user": "user", "transport": "ssh"},
        "session": {"use_tmux": False},
    }
    run = subprocess.run

    def ssh(command, *args, **kwargs):
        if isinstance(command, list) and Path(command[0]).name == "tmux":
            if "new-session" in command:
                return tmux_create(command)
            if "-V" in command:
                return subprocess.CompletedProcess(command, 0, "tmux 3.5\n", "")
            return subprocess.CompletedProcess(command, 1, "", "no server running")
        if not isinstance(command, list) or command[0] != "ssh":
            return run(command, *args, **kwargs)
        wrapper = shlex.split(command[-1])[-1]
        if "ai internal allocate-session-name " in wrapper or "ai internal resolve-chief-session " in wrapper:
            argv = shlex.split(wrapper.split("; ", 1)[1])
            code, out, err = run_cli(argv, config)
            return subprocess.CompletedProcess(command, code, out, err)
        return subprocess.CompletedProcess(command, 0, "/bin/bash\n", "")

    monkeypatch.setattr(subprocess, "run", ssh)
    return SimpleNamespace(
        fleet=fleet,
        config=config,
        started=started,
        handoff=handoff,
        mosh_handoff=mosh_handoff,
        process=process,
        reconcile=reconcile,
        repo=repo,
        tmux_create=tmux_create,
    )


def reserve(fleet, name, client, *, machine=HOST, alias=REPO):
    name_registry.reserve_hand_chosen(
        fleet.registry,
        name,
        name_registry.Slot(
            repo=REPO, repo_alias=alias, host_alias=HOST_ALIAS, label=None, machine=machine, client=client
        ),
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


@pytest.mark.parametrize(("engine", "client"), CLIENTS.items())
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


def assert_refusal(launches, argv, *messages):
    before = launches.fleet.tip(), name_registry.read_spool(), session_registry.load_registry()
    worktrees = set(launches.repo.glob(".worktrees/*"))
    code, out, err = run_cli(argv, launches.config)
    assert code != 0, out + err
    for message in messages:
        assert message in err
    launches.started.assert_not_called()
    launches.process.assert_not_called()
    launches.reconcile.assert_not_called()
    launches.handoff.assert_not_called()
    launches.mosh_handoff.assert_not_called()
    launches.tmux_create.assert_not_called()
    assert set(launches.repo.glob(".worktrees/*")) == worktrees
    assert (launches.fleet.tip(), name_registry.read_spool(), session_registry.load_registry()) == before


@pytest.mark.parametrize(("engine", "owner"), list(permutations(CLIENTS, 2)))
@pytest.mark.parametrize(("machine", "alias"), [(HOST, REPO), (OTHER_HOST, REPO), (HOST, "otherrepo")])
def test_given_a_fleet_owner_when_another_client_reattaches_then_it_refuses(launches, engine, owner, machine, alias):
    reserve(launches.fleet, NAME, CLIENTS[owner], machine=machine, alias=alias)
    assert_refusal(
        launches, ["ai", engine, NAME, "-p", REPO, "-b", "-D"], f"reserved for {CLIENTS[owner]}", CLIENTS[engine]
    )


@pytest.mark.parametrize(
    "args", [["-N", NAME], [NAME, "-r"], [f"cx-r-{STEM}-{NAME}", "--is-remote"], [NAME, "-r", "-R"]]
)
def test_given_another_clients_session_when_named_then_it_refuses(launches, args):
    reserve(launches.fleet, NAME, "agy")
    (launches.repo / ".worktrees" / f"{STEM}-{NAME}").mkdir(parents=True)
    assert_refusal(launches, ["ai", "cx", *args, "-p", REPO, "-b", "-D"], "reserved for agy", "codex")


@pytest.mark.parametrize("full_title", [False, True])
def test_given_another_clients_label_when_reattached_then_it_refuses(launches, full_title):
    label = "review-queue"
    slot = name_registry.Slot(
        repo=REPO, repo_alias=REPO, host_alias=HOST_ALIAS, label=label, machine=HOST, client="agy"
    )
    name_registry.reserve_label(launches.fleet.registry, slot, label)
    args = [f"{STEM}-{label}"] if full_title else [label, "--no-name"]
    assert_refusal(launches, ["ai", "cx", *args, "-p", REPO, "-b", "-D"], "reserved for agy", "codex")


def test_given_a_cached_owner_elsewhere_when_offline_then_reattach_refuses(launches):
    reserve(launches.fleet, NAME, "codex", machine=OTHER_HOST)
    launches.fleet.offline()
    assert_refusal(launches, ["ai", "cx", NAME, "-p", REPO, "-b", "-D"], "unreachable")


def test_given_a_cached_local_owner_when_offline_then_resume_keeps_its_name(launches):
    reserve(launches.fleet, NAME, "codex")
    title = f"{STEM}-{NAME}"
    (launches.repo / ".worktrees" / title).mkdir(parents=True)
    launches.fleet.offline()
    code, out, err = run_cli(["ai", "cx", NAME, "-r", "-p", REPO, "-b", "-D"], launches.config)
    assert code == 0, out + err
    assert launches.started.call_args.args[0] == title


def test_given_an_own_spare_when_offline_then_the_named_launch_activates_it(launches):
    slot = name_registry.Slot(
        repo=REPO, repo_alias=REPO, host_alias=HOST_ALIAS, label=None, machine=HOST, client="codex"
    )
    name_registry.reserve_picked(launches.fleet.registry, slot, words=frozenset())
    [spare] = [row["name"] for row in launches.fleet.rows().values() if row["kind"] == "spare"]
    before = launches.fleet.tip()
    launches.fleet.offline()
    code, out, err = run_cli(["ai", "cx", "-N", spare, "-p", REPO, "-b", "-D"], launches.config)
    assert code == 0, out + err
    assert launches.started.call_args.args[0] == f"{STEM}-{spare}"
    assert name_registry.read_spool()[spare]["client"] == "codex"
    assert launches.fleet.tip() == before


def test_given_a_malformed_owner_when_reattached_then_it_refuses(launches):
    reserve(launches.fleet, NAME, "codex")
    registry = launches.fleet.registry
    snapshot = registry.snapshot()
    change = name_registry.Change(
        {name_registry.row_path(NAME): name_registry.encode_json({**snapshot.rows[NAME], "client": None})},
        "test: publish a legacy row without an owner",
    )
    registry._push(registry._commit(snapshot.tip, change))
    assert_refusal(launches, ["ai", "cx", NAME, "-p", REPO, "-b", "-D"], "invalid registry row")


def test_given_a_missing_registry_when_resuming_a_worktree_then_it_refuses(launches):
    policy = launches.fleet.repo / name_registry.POLICY_MARKER
    assert policy.is_file()
    parked = policy.with_suffix(".unused")
    assert not parked.exists()
    policy.rename(parked)
    marker = launches.fleet.repo / name_registry.FLEET_PROJECTS_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open("x", encoding="utf-8") as handle:
        handle.write(f'[[projects]]\nname = "{REPO}"\ntask_prefix = "{REPO}"\n')
    (launches.repo / ".worktrees" / f"{STEM}-{NAME}").mkdir(parents=True)
    assert_refusal(launches, ["ai", "cx", NAME, "-r", "-p", REPO, "-b", "-D"], "predates human session names")


@pytest.mark.parametrize("remote", [False, True])
def test_given_another_clients_name_when_firstmate_is_requested_then_it_refuses(launches, remote):
    reserve(launches.fleet, NAME, "agy")
    home = launches.fleet.tmp / "chief-home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "message-transports.json").write_text(
        '{"schema_version":1,"primary":"native","fallbacks":[]}', encoding="utf-8"
    )
    launches.config["firstmate"] = {"project": REPO, "session_name": "chief", "instance_key_prefix": "test"}
    assert_refusal(
        launches,
        ["ai", "cx", "-F", "-H", str(home), "-N", NAME, "-b", "-D", *(["-R"] if remote else [])],
        "reserved for agy",
        "codex",
    )
    assert not (home / "registry.json").exists()


@pytest.mark.parametrize("transport", ["ssh", "mosh"])
def test_given_its_own_registered_name_when_resumed_remotely_then_it_uses_the_same_title(launches, transport):
    reserve(launches.fleet, NAME, "pi")
    title = f"{STEM}-{NAME}"
    (launches.repo / ".worktrees" / title).mkdir(parents=True)
    launches.config["remote"]["transport"] = transport
    before = launches.fleet.tip()
    code, out, err = run_cli(["ai", "p", NAME, "-r", "-R", "-p", REPO, "-D"], launches.config)
    assert code == 0, out + err
    if transport == "mosh":
        launches.mosh_handoff.assert_awaited_once()
        ssh_args, mosh_args = launches.mosh_handoff.call_args.args[:2]
        assert f"p-r-{title}" in mosh_args[-1]
    else:
        ssh_args = launches.handoff.call_args.args[0]
    assert f"p-r-{title}" in ssh_args[-1]
    assert "--resume" in ssh_args[-1]
    assert launches.fleet.tip() == before


@pytest.mark.skipif(sys.platform == "win32", reason="boot relaunch is supported on macOS and Linux")
def test_given_another_clients_name_when_replayed_then_it_refuses(launches, monkeypatch):
    reserve(launches.fleet, NAME, "agy")
    session = f"cx-{STEM}-{NAME}"
    launches.config["machine"] = {"host_id": HOST}
    session_run_state.register(
        session,
        recipe={
            "engine": "cx",
            "session_name": session,
            "owning_host": HOST,
            "project": REPO,
            "cwd": str(launches.repo),
            "argv": ["ai", "cx", session, "--project-prefix", REPO],
            "options": {"bare": True},
            "extra_args": [],
            "shell": "/bin/sh",
            "command": ["codex"],
        },
        host=HOST,
    )
    monkeypatch.setattr("ai_cli.tmux_binary.discover_sockets", lambda: ())
    before = launches.fleet.tip(), name_registry.read_spool()
    code, out, err = run_cli(["ai", "sessions", "relaunch", session], launches.config)
    assert code != 0, out + err
    assert "reserved for agy" in err and "codex" in err
    launches.process.assert_not_called()
    launches.tmux_create.assert_not_called()
    assert (launches.fleet.tip(), name_registry.read_spool()) == before
    assert [row["name"] for row in session_registry.load_registry()["sessions"]] == [session]


def test_given_two_clients_claiming_a_name_when_the_first_push_loses_then_only_the_winner_owns_it(
    launches, monkeypatch
):
    other = launches.fleet.other_machine()
    slot = name_registry.Slot(
        repo=REPO, repo_alias=REPO, host_alias=HOST_ALIAS, label=None, machine=OTHER_HOST, client="agy"
    )
    run = name_registry.bounded_run.run
    winning_row = None

    def publish_competing_claim_before_push(command, **kwargs):
        nonlocal winning_row
        if command[:3] == ["git", "-C", str(launches.fleet.repo)] and "push" in command and winning_row is None:
            winning_row = name_registry.reserve_hand_chosen(
                other, NAME, slot, add=False, via="test", added_by="test", words=frozenset()
            ).row
        return run(command, **kwargs)

    monkeypatch.setattr(name_registry.bounded_run, "run", publish_competing_claim_before_push)
    code, out, err = run_cli(["ai", "cx", "-N", NAME, "-p", REPO, "-b", "-D"], launches.config)
    assert code != 0, out + err
    assert "reserved for agy" in err and "codex" in err
    assert winning_row is not None and launches.fleet.rows()[NAME] == winning_row
    launches.started.assert_not_called()
    launches.process.assert_not_called()
    launches.tmux_create.assert_not_called()


@pytest.mark.parametrize(("engine", "client"), CLIENTS.items())
@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
@pytest.mark.parametrize("value", [f"{REPO}-zed", f"zed-{REPO}", REPO])
@pytest.mark.parametrize("flag", [False, True], ids=["positional", "name-flag"])
def test_given_a_name_carrying_a_repo_alias_when_launched_then_it_refuses_with_the_p_command(
    launches, engine, client, remote, value, flag
):
    before = launches.fleet.tip()
    argv = ["ai", engine, "-N", value] if flag else ["ai", engine, value]

    code, out, err = run_cli([*argv, "-p", REPO, "-b", "-D", *(["-R"] if remote else [])], launches.config)

    assert code == 2, out + err
    assert f"contains the repo alias '{REPO}'" in err
    assert f"ai {engine} -p {REPO}" in err
    launches.started.assert_not_called()
    launches.handoff.assert_not_called()
    launches.process.assert_not_called()
    assert launches.fleet.tip() == before


@pytest.mark.parametrize(("engine", "client"), CLIENTS.items())
def test_given_a_name_carrying_a_repo_alias_when_resumed_then_it_refuses_with_the_p_command(launches, engine, client):
    code, out, err = run_cli(["ai", engine, "-r", f"zed-{REPO}", "-p", REPO, "-b", "-D"], launches.config)

    assert code == 2, out + err
    assert f"ai {engine} -p {REPO}" in err
    launches.started.assert_not_called()
    launches.process.assert_not_called()


@pytest.mark.parametrize("engine", ["c", "cx", "g", "p"])
def test_given_a_name_carrying_a_repo_alias_when_a_chief_launch_forwards_it_then_it_refuses(launches, engine):
    from ai_cli.session_launch import identity

    with pytest.raises(SystemExit) as raised:
        identity._chief_name([engine, "--name", f"{REPO}-zed"])

    assert raised.value.code == 2
