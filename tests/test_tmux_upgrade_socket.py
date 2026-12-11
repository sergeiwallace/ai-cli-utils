import json
import os
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from launch_naming import human_names  # noqa: F401

from ai_cli import main, session, tmux_binary, tmux_setup
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import terminal as launch_terminal
from tests.test_session_launch_integration import _STANDARD_LAUNCH_PATCHES, _base_launch_kwargs

pytestmark = [
    pytest.mark.skipif(os.name != "posix", reason="needs POSIX tmux socket names and executable scripts"),
    pytest.mark.usefixtures("human_names", "refuse_the_hosts_naming_registry"),
]

OLD_CLIENT = "3.7c"
NEW_CLIENT = "3.8"
UPGRADE_SOCKET = f"ai-cli-{NEW_CLIENT}"

FAKE_TMUX = """
import json
import os
import socket
import sys
from pathlib import Path

version, state_file, *args = sys.argv[1:]
state_file = Path(state_file)
state = json.loads(state_file.read_text())
if args == ["-V"]:
    print("tmux", version)
    sys.exit(0)
name = "default"
if args[0] == "-L":
    name, args = args[1], args[2:]
command = args[0]
servers = state["servers"]
server = servers.get(name)
if command == "new-session" and server is None:
    if state["fail_start"] and name != "default":
        sys.exit("test server startup denied")
    sockets = Path(os.environ["TMUX_TMPDIR"]) / f"tmux-{os.getuid()}"
    sockets.mkdir(mode=0o700, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(sockets / name))
    server = servers[name] = {"version": version, "sessions": {}}
if server is None:
    sys.exit("no server running")
sessions = server["sessions"]
if command == "list-sessions":
    for session in sessions:
        print(args[-1].replace("#{session_name}", session).replace("#{session_activity}", "1"))
    sys.exit(0)
if command == "new-session":
    session = args[args.index("-s") + 1]
    if session in sessions:
        sys.exit("duplicate session")
    sessions[session] = {"id": f"${len(sessions)}"}
    state_file.write_text(json.dumps(state))
    if "-P" in args:
        print(sessions[session]["id"])
    sys.exit(0)
if command == "display-message" and args[-1] == "#{version}":
    print(server["version"])
    sys.exit(0)
if "-t" not in args:
    sys.exit(0)
target = args[args.index("-t") + 1].removeprefix("=").split(":", 1)[0]
match = next(((label, data) for label, data in sessions.items() if target in (label, data["id"], "%0")), None)
if match is None:
    sys.exit("can't find session: " + target)
session, data = match
if command == "attach-session":
    if version != server["version"]:
        sys.exit("open terminal failed: not a terminal")
    print("attached " + session)
elif command == "set-option":
    data[args[-2]] = args[-1]
    state_file.write_text(json.dumps(state))
elif command == "display-message":
    print(args[-1].replace("#{session_id}", data["id"]).replace("#{session_name}", session)
          .replace("#{@ai_cli_session_generation}", data.get("@ai_cli_session_generation", ""))
          .replace("#{pane_id}", "%0"))
elif command == "if-shell" and args[-2].startswith("set-option"):
    *_, option, value = args[-2].split()
    data[option.strip("'")] = value.strip("'")
    state_file.write_text(json.dumps(state))
elif command == "show-options":
    print(data.get(args[-1], ""))
"""


@pytest.fixture
def tmux_world(tmp_path, monkeypatch):
    state = tmp_path / "tmux-state.json"
    state.write_text(json.dumps({"servers": {}, "fail_start": False}), encoding="utf-8")
    program = tmp_path / "multiplexer.py"
    program.write_text(FAKE_TMUX, encoding="utf-8")
    binaries = {}
    for version in (OLD_CLIENT, NEW_CLIENT):
        binary = tmp_path / f"multiplexer-{version}"
        argv = shlex.join([sys.executable, str(program), version, str(state)])
        binary.write_text(f'#!/bin/sh\nexec {argv} "$@"\n', encoding="utf-8")
        binary.chmod(0o700)
        binaries[version] = str(binary)
    config = tmp_path / "config.toml"
    config.write_text(f"[tmux]\nbinary = {json.dumps(binaries[NEW_CLIENT])}\n", encoding="utf-8")
    monkeypatch.setattr("ai_cli.tmux_binary._config.config_file_text", lambda: str(config))
    monkeypatch.setattr(main, "get_xdg_state_home", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    original_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **kw: (
            None if name == "fzf" else ("/usr/bin/agy" if name == "agy" else original_which(name, *a, **kw))
        ),
    )

    def seed(version, session, socket_name="default"):
        socket_args = [] if socket_name == "default" else ["-L", socket_name]
        subprocess.run([binaries[version], *socket_args, "new-session", "-d", "-s", session], check=True)

    def read():
        return json.loads(state.read_text(encoding="utf-8"))

    def fail_start():
        data = read()
        data["fail_start"] = True
        state.write_text(json.dumps(data), encoding="utf-8")

    def handoff(_binary, args):
        result = subprocess.run(args, capture_output=True, text=True, check=False)
        if result.stdout:
            print(result.stdout, end="")
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)
        sys.exit(result.returncode)

    def set_client(version):
        config.write_text(f"[tmux]\nbinary = {json.dumps(binaries[version])}\n", encoding="utf-8")

    monkeypatch.setattr(launch_terminal, "_exec_handoff", handoff)
    return SimpleNamespace(seed=seed, read=read, fail_start=fail_start, set_client=set_client)


@pytest.fixture
def launch(monkeypatch, tmux_world):
    for target, options in _STANDARD_LAUNCH_PATCHES:
        monkeypatch.setattr(target, Mock(**options))
    monkeypatch.setattr(session_launch, "_track_launch", Mock())
    monkeypatch.setattr("ai_cli.agy_session.subscription_refusal", lambda **_: None)
    monkeypatch.setattr("ai_cli.agy_session.sign_in_cache_token", lambda *_: None)

    def run():
        kwargs = _base_launch_kwargs()
        kwargs.update(engine="g")
        with pytest.raises(SystemExit) as exited:
            session_launch._do_session_launch(**kwargs)
        return exited.value.code

    return run


def test_given_newer_client_when_launching_then_session_is_attachable_on_version_socket(tmux_world, launch, capsys):
    tmux_world.seed(OLD_CLIENT, "session-1")
    before = tmux_world.read()["servers"]["default"]
    assert launch() == 0, capsys.readouterr().err
    servers = tmux_world.read()["servers"]
    assert servers["default"] == before
    (session,) = servers[UPGRADE_SOCKET]["sessions"]
    result = CliRunner().invoke(main._cli_group, ["attach", session])
    assert result.exit_code == 0, result.output
    assert f"attached {session}" in result.output


def test_given_sessions_on_both_sockets_when_listing_then_each_name_appears_once(tmux_world):
    tmux_world.seed(OLD_CLIENT, "session-1")
    tmux_world.seed(NEW_CLIENT, "session-2", UPGRADE_SOCKET)
    result = CliRunner().invoke(main._cli_group, ["ls", "-a"])
    assert result.exit_code == 0, result.output
    assert result.output.count("session-1") == 1
    assert result.output.count("session-2") == 1
    assert UPGRADE_SOCKET not in result.output


def test_given_duplicate_name_when_attaching_then_both_sockets_are_named(tmux_world):
    tmux_world.seed(OLD_CLIENT, "session-1")
    tmux_world.seed(NEW_CLIENT, "session-1", UPGRADE_SOCKET)
    result = CliRunner().invoke(main._cli_group, ["attach", "session-1"])
    assert result.exit_code == 1
    assert "default" in result.output and UPGRADE_SOCKET in result.output
    assert "attached session-1" not in result.output


@pytest.mark.parametrize("running", [True, False], ids=["matching", "no-server"])
def test_given_no_older_server_when_launching_then_only_default_socket_is_used(tmux_world, launch, capsys, running):
    if running:
        tmux_world.seed(NEW_CLIENT, "session-1")
    assert launch() == 0, capsys.readouterr().err
    assert tmux_world.read()["servers"].keys() == {"default"}


def test_given_version_socket_start_failure_when_launching_then_tmux_stderr_is_reported(tmux_world, launch, capsys):
    tmux_world.seed(OLD_CLIENT, "session-1")
    before = tmux_world.read()["servers"]
    tmux_world.fail_start()
    assert launch() == 1
    assert "test server startup denied" in capsys.readouterr().err
    assert tmux_world.read()["servers"] == before


def test_given_older_client_than_running_server_when_launching_then_launch_refuses_without_second_socket(
    tmux_world, launch, capsys
):
    tmux_world.seed(NEW_CLIENT, "session-1")
    tmux_world.set_client(OLD_CLIENT)
    before = tmux_world.read()["servers"]
    assert launch() == 1
    err = capsys.readouterr().err
    assert OLD_CLIENT in err and NEW_CLIENT in err
    assert "open terminal failed" in err
    assert tmux_world.read()["servers"] == before


def test_given_sessions_on_both_sockets_when_reading_session_names_then_all_unique_names_are_returned(tmux_world):
    tmux_world.seed(OLD_CLIENT, "session-1")
    tmux_world.seed(NEW_CLIENT, "session-1", UPGRADE_SOCKET)
    tmux_world.seed(NEW_CLIENT, "session-2", UPGRADE_SOCKET)
    assert session._tmux_session_names() == ["session-1", "session-2"]


def test_given_matching_default_server_session_when_attaching_then_default_socket_attaches(tmux_world):
    tmux_world.seed(NEW_CLIENT, "session-1")
    result = CliRunner().invoke(main._cli_group, ["attach", "session-1"])
    assert result.exit_code == 0, result.output
    assert "attached session-1" in result.output


@pytest.mark.parametrize(
    ("client", "server", "expected_newer"),
    [
        ("3.8", "3.7c", True),
        ("3.7d", "3.7c", True),
        ("3.10", "3.8", True),
        ("3.5.1", "3.5", True),
        ("3.8", "3.8-rc2", True),
        ("3.8-rc2", "3.8-rc1", True),
        ("next-3.8", "3.7c", True),
        ("3.7c", "3.8", False),
        ("3.7c", "3.7d", False),
        ("3.4.0", "3.4", False),
        ("3.8", "#version", False),
        ("unknown", "3.7c", False),
    ],
)
def test_given_client_and_server_versions_when_evaluating_upgrade_socket_then_only_strictly_newer_uses_fallback(
    client, server, expected_newer
):
    report = tmux_setup.TmuxReport(present=True, path="/usr/bin/tmux", client_version=client, server_version=server)
    assert report.client_is_newer is expected_newer
    expected_socket = tmux_binary.upgrade_socket_name(client) if expected_newer else None
    assert report.upgrade_socket == expected_socket


def test_given_non_posix_os_when_checking_socket_helpers_then_no_upgrade_socket_is_used(monkeypatch):
    monkeypatch.setattr(tmux_setup.os, "name", "nt")
    monkeypatch.setattr(tmux_binary.os, "name", "nt")
    report = tmux_setup.TmuxReport(present=True, path="tmux.exe", client_version="3.8", server_version="3.7c")
    assert report.upgrade_socket is None
    assert tmux_binary.socket_dir() is None
    assert tmux_binary.discover_sockets() == [tmux_binary.DEFAULT_SOCKET]


def test_given_tmux_env_on_upgrade_socket_when_building_socket_args_then_default_is_explicit(monkeypatch, tmp_path):
    monkeypatch.delenv("TMUX", raising=False)
    assert tmux_binary.active_socket_name() is None
    assert tmux_binary.socket_args(None) == ()
    assert tmux_binary.socket_args(tmux_binary.DEFAULT_SOCKET) == ()
    assert tmux_binary.socket_args(UPGRADE_SOCKET) == ("-L", UPGRADE_SOCKET)
    assert tmux_binary.argv("list-sessions", socket=UPGRADE_SOCKET)[-3:] == ["-L", UPGRADE_SOCKET, "list-sessions"]
    assert tmux_binary.command(socket=UPGRADE_SOCKET)[-2:] == ("-L", UPGRADE_SOCKET)

    monkeypatch.setenv("TMUX", f"/tmp/tmux-1000/{UPGRADE_SOCKET},1234,0")
    assert tmux_binary.active_socket_name() == UPGRADE_SOCKET
    assert tmux_binary.socket_args(tmux_binary.DEFAULT_SOCKET) == ("-L", tmux_binary.DEFAULT_SOCKET)

    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    sock_dir = tmux_binary.socket_dir()
    assert sock_dir is not None
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    (sock_dir / "ai-cli-not-a-socket").write_text("plain file", encoding="utf-8")
    assert tmux_binary.discover_sockets() == [tmux_binary.DEFAULT_SOCKET]


@pytest.mark.parametrize(
    ("seeded", "expected"),
    [
        ({UPGRADE_SOCKET: "session-2"}, True),
        ({"default": "session-1", UPGRADE_SOCKET: "session-2"}, True),
        ({"default": "session-1", UPGRADE_SOCKET: "session-3"}, False),
    ],
)
def test_given_session_on_version_socket_when_probing_liveness_then_every_socket_is_asked(tmux_world, seeded, expected):
    from ai_cli import session_registry

    for socket_name, name in seeded.items():
        tmux_world.seed(NEW_CLIENT if socket_name == UPGRADE_SOCKET else OLD_CLIENT, name, socket_name)
    assert session_registry._local_session_alive("session-2") is expected
