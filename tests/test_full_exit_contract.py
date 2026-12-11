"""The versioned maintenance contract shared by checkpoint and handoff drivers."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from copy import deepcopy

import psutil
import pytest
from click.testing import CliRunner
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from process_ownership import reap, spawn_owned
from test_session_boot_relaunch import boot_cli as boot_cli
from test_session_boot_relaunch import boot_record as boot_record

from ai_cli import main, session_boot_unit, session_commands, session_exit, session_reconcile
from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli.session_registry import current_boot_id as native_boot_id

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")
NAME = "c-myproject-host-1"
REQUEST = "request-1"
CONVERSATION = "conversation-1"


def _cli(*args, **kwargs):
    return CliRunner().invoke(main._cli_group, ["sessions", *args], **kwargs)


def _full(operation, generation, payload=None):
    return _cli("wind-down", NAME, "-o", operation, "-g", generation, "-r", REQUEST, input=json.dumps(payload or {}))


def _ok(result):
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.output)


def _tmux(*args):
    binary = shutil.which("tmux")
    if binary is None:
        pytest.skip("tmux is unavailable")
    result = subprocess.run([binary, *args], capture_output=True, text=True, check=False, timeout=10)
    if "Operation not permitted" in result.stderr:
        pytest.skip("sandbox denies connections to private tmux sockets")
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def owned_run(boot_record, monkeypatch, tmp_path, request, dead_pane_has_pid):
    """Use the kernel boot ID shared by the test and its supervisor subprocess."""
    real_tmux = request.node.get_closest_marker("real_tmux") is not None
    monkeypatch.setattr(state.config, "load_config", lambda **_: {"machine": {"host_id": "host-a"}})
    monkeypatch.setattr(registry, "current_boot_id", native_boot_id)
    opened = tmp_path / "allow-native-exit"
    script = tmp_path / "supervisor.py"
    agent_file = tmp_path / "agent"
    generation_file = tmp_path / "generation"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "agent = subprocess.Popen([sys.executable, '-c', "
        "'import pathlib, sys, time; deadline = time.monotonic() + 20\\n"
        "while time.monotonic() < deadline and not pathlib.Path(sys.argv[1]).exists(): time.sleep(.02)', sys.argv[1]])\n"
        "pathlib.Path(sys.argv[2]).write_text(str(agent.pid))\n"
        "agent.wait()\n"
        "if not pathlib.Path(sys.argv[1]).exists(): sys.exit(0)\n"
        "import os\n"
        "subprocess.run([sys.executable, '-m', 'ai_cli.main', 'sessions', '_supervisor-full-exit', sys.argv[3], "
        "pathlib.Path(sys.argv[4]).read_text(), str(os.getpid())], check=True, timeout=10)\n",
        encoding="utf-8",
    )
    command = [sys.executable, str(script), str(opened), str(agent_file), NAME, str(generation_file)]
    process = None
    present = {NAME, "neighbor"}
    supervisor_log = tmp_path / "supervisor.log"
    if real_tmux:
        session_id = _tmux("new-session", "-d", "-P", "-F", "#{session_id}", "-s", NAME, *command)
        supervisor_pid = int(_tmux("display-message", "-t", session_id, "-p", "#{pane_pid}"))
        _tmux("set-option", "-t", session_id, "remain-on-exit", "on")
        _tmux("new-session", "-d", "-s", "neighbor", "sleep 30")
    else:
        with supervisor_log.open("w", encoding="utf-8") as log:
            process = spawn_owned(command, stdout=log, stderr=subprocess.STDOUT)
        supervisor_pid, session_id = process.pid, "$2"
        server = os.getpid()

        def fake_tmux(args, **_kwargs):
            verb, fmt = args[0], args[-1]
            if verb == "has-session":
                return "" if NAME in present else None
            dead = process.poll() is not None
            fields = {
                "session_id": session_id,
                "session_name": NAME,
                "@ai_cli_session_generation": "token-1",
                "pid": str(server),
                "socket_path": str(tmp_path / "socket"),
                "session_windows": "1",
                "window_linked": "0",
                "window_panes": "1",
                "pane_id": "%2",
                "pane_pid": str(supervisor_pid) if not dead or dead_pane_has_pid else "",
                "pane_dead": str(int(dead)),
                "pane_dead_time": "1700000000" if dead else "",
            }
            if verb == "if-shell":
                assert "#{pane_dead}" in args[4]
                fmt, expected = args[4].removeprefix("#{==:").removesuffix("}").rsplit(",", 1)
            proof = re.sub(r"#\{([^}]+)\}", lambda field: fields[field[1]], fmt)
            if verb == "if-shell":
                if proof != expected:
                    return "__ownership_mismatch__"
                present.remove(NAME)
                return ""
            return proof

        monkeypatch.setattr(session_exit, "_tmux", fake_tmux)
        monkeypatch.setattr(registry, "_local_session_alive", lambda name, **_: name in present)
        monkeypatch.setattr(session_reconcile, "_process_alive", lambda _row: False)
    try:
        supervisor = psutil.Process(supervisor_pid)
        deadline = time.monotonic() + 10
        while not agent_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        agent = psutil.Process(int(agent_file.read_text()))
        registry._mutate(lambda doc: doc["sessions"].append(deepcopy(boot_record)) or True)
        begin = _cli("_begin", NAME, "--supervisor-pid", str(supervisor_pid), "--full-exit-protocol")
        assert begin.exit_code == 0, begin.output
        generation = begin.output.strip()
        if real_tmux:
            _tmux("set-option", "-t", session_id, "@ai_cli_session_generation", "token-1")
        assert _cli("_bind-exit-tmux", NAME, generation, session_id, "token-1").exit_code == 0
        assert state.mark_running(NAME, generation=generation)
        assert state.record_agent(NAME, agent.pid, generation, cmdline=["claude"]) is None
        checkpoint = tmp_path / "checkpoint.json"
        checkpoint.write_text(
            json.dumps(
                {
                    "name": NAME,
                    "request_id": REQUEST,
                    "generation": generation,
                    "conversation_id": CONVERSATION,
                    "agent": {"pid": agent.pid, "started_at": agent.create_time()},
                }
            ),
            encoding="utf-8",
        )
        generation_file.write_text(generation, encoding="utf-8")
        names = (
            (lambda: set(_tmux("list-sessions", "-F", "#{session_name}").splitlines())) if real_tmux else present.copy
        )
        yield generation, supervisor, agent, opened, checkpoint, names
    finally:
        if process is not None:
            reap(process)
        if real_tmux:
            remaining = set(_tmux("list-sessions", "-F", "#{session_name}").splitlines())
            for name in remaining.intersection({NAME, "neighbor"}):
                _tmux("kill-session", "-t", f"={name}")


def test_given_durable_request_when_admission_checks_a_stale_generation_then_it_refuses():
    result = _full("admission", "old-generation")
    assert result.exit_code != 0
    assert json.loads(result.output)["allowed"] is False


def test_given_a_driver_when_it_probes_the_launcher_then_it_can_pin_the_protocol():
    assert _ok(_cli("wind-down", "-o", "contract")) == {"version": 1}


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX process sessions")
@pytest.mark.parametrize(
    ("source", "dead_pane_has_pid"),
    [
        pytest.param("maintenance", True, id="maintenance"),
        pytest.param("handoff", True, id="handoff"),
        pytest.param("maintenance", False, id="tmux-38"),
        pytest.param("maintenance", True, marks=pytest.mark.real_tmux, id="private-tmux"),
    ],
)
def test_given_owned_run_when_full_exit_is_retried_then_only_proved_teardown_is_completed(
    owned_run, monkeypatch, source
):
    generation, supervisor, agent, opened, checkpoint, names = owned_run
    reboot = source == "maintenance"
    payload = {"checkpoint": str(checkpoint), "reboot_auto_launch": reboot, "source": source, "reboot_source": "flag"}
    before = registry.registry_path().read_bytes()

    def enable_boot():
        monkeypatch.setattr(
            state.config,
            "load_config",
            lambda **_: {
                "machine": {"host_id": "host-a"},
                "session_relaunch": {"on_boot": True, "network_probe": ""},
            },
        )

    if reboot:
        blocked = _full("preflight", generation, payload)
        assert blocked.exit_code == 1
        assert "boot relaunch for maintenance exits is disabled" in json.loads(blocked.output)["error"]
        enable_boot()
        monkeypatch.setattr(session_boot_unit, "manage", lambda _action: "unit: installed and enabled")
    assert _ok(_full("preflight", generation, payload))["phase"] == "ready"
    assert _full("arm", "stale-generation", payload).exit_code != 0
    assert registry.registry_path().read_bytes() == before
    assert _full("arm", generation, payload | {"checkpoint": str(checkpoint.with_suffix(".missing"))}).exit_code != 0
    stale = checkpoint.with_name("stale-checkpoint.json")
    stale.write_text(
        json.dumps(json.loads(checkpoint.read_text()) | {"agent": {"pid": supervisor.pid, "started_at": 1.0}}),
        encoding="utf-8",
    )
    wrong_agent = _full("arm", generation, payload | {"checkpoint": str(stale)})
    assert wrong_agent.exit_code == 1
    assert "expected request, client" in json.loads(wrong_agent.output)["error"]
    with monkeypatch.context() as failed_write:

        def unavailable(*_args):
            raise OSError("test write refused")

        failed_write.setattr(registry, "_write", unavailable)
        assert _full("arm", generation, payload).exit_code != 0
    assert registry.registry_path().read_bytes() == before

    armed = _ok(_full("arm", generation, payload))
    assert armed["phase"] == "armed"
    stamp = registry.registry_path().stat()
    assert _ok(_full("arm", generation, payload)) == armed
    assert registry.registry_path().stat().st_mtime_ns == stamp.st_mtime_ns
    assert registry.registry_path().stat().st_ino == stamp.st_ino
    assert _ok(_full("admission", generation))["allowed"] is False
    assert _full("arm", generation, payload | {"reboot_source": "profile"}).exit_code != 0
    with monkeypatch.context() as later_boot:
        later_boot.setattr(registry, "current_boot_id", lambda: "boot-2")
        refused = _full("claim-quit", generation)
        assert refused.exit_code == 1
        assert "owning boot changed" in json.loads(refused.output)["error"]
    assert _ok(_full("claim-quit", generation))["quit_authorized"] is True
    assert registry.registry_path().stat().st_ino != stamp.st_ino
    assert _ok(_full("claim-quit", generation))["quit_authorized"] is False
    assert _full("complete", generation).exit_code != 0
    assert agent.is_running() and supervisor.is_running()
    assert _ok(_full("status", generation))["phase"] == "quit_claimed"
    assert _full("cancel", generation).exit_code != 0
    assert names() == {NAME, "neighbor"}

    opened.touch()
    code = supervisor.wait(timeout=12)
    assert code in (0, None), checkpoint.with_name("supervisor.log").read_text(encoding="utf-8")
    with monkeypatch.context() as later_boot:
        later_boot.setattr(registry, "current_boot_id", lambda: "boot-2")
        refused = _full("complete", generation)
        assert refused.exit_code == 1
        assert "owning boot changed" in json.loads(refused.output)["error"]
    assert names() == {NAME, "neighbor"}
    with monkeypatch.context() as failed_write:
        failed_write.setattr(registry, "_write", unavailable)
        assert _full("complete", generation).exit_code != 0
    assert _ok(_full("status", generation))["phase"] == "quit_claimed"
    completed = _ok(_full("complete", generation))
    assert completed["phase"] == "exited"
    assert completed["evidence"]["tmux_absent"] and completed["evidence"]["client_absent"]
    assert names() == {"neighbor"}
    assert _ok(_full("status", generation)) == completed == _ok(_full("complete", generation))
    assert registry.load_registry()["sessions"][0]["exited_unroutable"] is True
    assert _ok(_full("admission", generation))["allowed"] is False
    assert _cli("relaunch", NAME).exit_code == 1
    assert _cli("_begin", NAME, "--full-exit-protocol").exit_code == 1

    enable_boot()
    launches = []
    monkeypatch.setattr(session_commands, "_launch_recipe", lambda row, **_kwargs: launches.append(row["name"]))
    result = _cli("relaunch", "-b")
    assert result.exit_code == 0, result.output
    assert launches == []
    monkeypatch.setattr(registry, "current_boot_id", lambda: "boot-2")
    for _ in range(2):
        result = _cli("relaunch", "-b")
        assert result.exit_code == 0, result.output
    assert launches == ([NAME] if reboot else [])
    if reboot:
        assert registry.load_registry()["sessions"][0]["boot_decision"]["reason"] == (
            "boot launch submitted; awaiting supervisor generation"
        )
    authorization = generation if reboot else "explicit"
    monkeypatch.setenv(state.FULL_EXIT_START_ENV, authorization)
    result = _cli("_begin", NAME, "--full-exit-protocol")
    assert result.exit_code == 0, result.output
    assert result.output.strip() != generation
    assert _full("status", generation).exit_code == 1
