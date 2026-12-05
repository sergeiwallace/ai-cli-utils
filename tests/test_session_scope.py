"""A Linux session's agent starts in its own systemd scope, under a slice of its own.

Each test runs the session script's real ``run_agent`` under bash. ``systemd-run`` is a fake
on PATH that records its argv and pid, then execs the command after ``--`` the way the real
one does for ``--scope``, or fails before running it. The user manager's socket is a socket
in a temporary directory, so nothing here reaches the host's systemd.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from process_ownership import reap, spawn_owned

from ai_cli import session_script
from ai_cli.session_script import get_engine_script

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd scopes are Linux-only")

_TOOLS = ("sh", "date", "cat", "rm", "tty", "mkdir", "sleep")


def _executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o700)


@pytest.fixture(params=["bash", "zsh"])
def shell(request) -> str:
    path = shutil.which(request.param)
    if path is None:
        pytest.skip(f"{request.param} is unavailable")
    return path


@pytest.fixture
def runtime_dir():
    with tempfile.TemporaryDirectory(prefix="scope-") as root:
        (Path(root) / "systemd").mkdir()
        manager = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        manager.bind(str(Path(root) / "systemd" / "private"))
        try:
            yield Path(root)
        finally:
            manager.close()


@pytest.fixture
def tools(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in _TOOLS:
        (bin_dir / tool).symlink_to(shutil.which(tool))
    return bin_dir


def _fake_systemd_run(bin_dir: Path, log: Path, mode: str = "exec") -> None:
    _executable(
        bin_dir / "systemd-run",
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "argv = sys.argv[1:]\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as out:\n"
        "    out.write(json.dumps({'pid': os.getpid(), 'argv': argv}) + '\\n')\n"
        f"if {mode!r} == 'fail':\n"
        "    sys.exit(1)\n"
        f"if {mode!r} == 'record':\n"
        "    sys.exit(0)\n"
        "rest = argv[argv.index('--') + 1:]\n"
        "os.execvp(rest[0], rest)\n",
    )


def _run(
    tmp_path: Path,
    script: str,
    session: str,
    path: Path,
    runtime: Path,
    extra: str = "",
    launches: int = 1,
    shell: str | None = None,
):
    start = script.index("    run_agent() {")
    end = script.index("    first_run=true", start)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True, exist_ok=True)
    log = tmp_path / "calls.log"
    runs = "".join(f"run_agent sh -c 'echo $$ > {tmp_path}/agent-{n}.pid'\n" for n in range(1, launches + 1))
    harness = tmp_path / "run_agent.sh"
    harness.write_text(
        f"""
tmux_session={session}
_ai_state_dir={state}
agent_attempted=false
agent_direnv_initialized=true
_child_int_exit_file={tmp_path}/no-int
_child_int_escape_file={tmp_path}/no-escape
_reset_agent_terminal() {{ :; }}
_ai_emit() {{ printf 'EMIT %s\\n' "$*" >> {log}; }}
ai() {{ printf 'AI %s\\n' "$*" >> {log}; }}
{extra}
{script[start:end]}
{runs}wait
""",
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if key != "DBUS_SESSION_BUS_ADDRESS"}
    env.update(PATH=str(path), XDG_RUNTIME_DIR=str(runtime))
    child = spawn_owned(
        [shell or shutil.which("bash"), str(harness)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _out, err = child.communicate(timeout=60)
    finally:
        reap(child)
    assert child.returncode == 0, err
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    recorded = [line.split()[4] for line in lines if line.startswith("AI internal record-agent-identity")]
    emitted = [line for line in lines if line.startswith("EMIT ")]
    files = [tmp_path / f"agent-{n}.pid" for n in range(1, launches + 1)]
    pids = [path.read_text().strip() for path in files if path.exists()]
    return pids, recorded, emitted


def _scope_calls(tmp_path: Path) -> list[dict]:
    path = tmp_path / "systemd-run.log"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _slice(argv: list[str]) -> str:
    return next(arg.removeprefix("--slice=") for arg in argv if arg.startswith("--slice="))


def _script(session: str) -> str:
    return get_engine_script(
        engine="c", ai_name="session-1", session=session, prefix="c-myproject-", project_prefix="myproject"
    )


def test_given_two_sessions_when_each_starts_its_agent_then_each_runs_in_its_own_slice(
    tmp_path, tools, runtime_dir, shell
):
    slices = []
    for session in ("c-session-1", "c-session-2"):
        root = tmp_path / session
        root.mkdir()
        bin_dir = root / "bin"
        shutil.copytree(tools, bin_dir, symlinks=True)
        _fake_systemd_run(bin_dir, root / "systemd-run.log")
        _run(root, _script(session), session, bin_dir, runtime_dir, shell=shell)
        (call,) = _scope_calls(root)
        assert call["argv"][:4] == ["--user", "--scope", "--quiet", "--collect"]
        slices.append(_slice(call["argv"]))

    assert slices == ["ai_cli-c\\x2dsession\\x2d1.slice", "ai_cli-c\\x2dsession\\x2d2.slice"]
    escape = shutil.which("systemd-escape")
    if escape:
        shown = subprocess.run([escape, "c-session-1"], capture_output=True, text=True, check=True, timeout=10)
        assert slices[0] == f"ai_cli-{shown.stdout.strip()}.slice"


def test_given_a_scoped_launch_when_the_agent_starts_then_the_pid_the_script_records_is_the_agents_own(
    tmp_path, tools, runtime_dir, shell
):
    _fake_systemd_run(tools, tmp_path / "systemd-run.log")
    pids, recorded, emitted = _run(
        tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir, launches=2, shell=shell
    )

    calls = _scope_calls(tmp_path)
    assert [str(call["pid"]) for call in calls] == pids
    assert sorted(recorded) == sorted(pids)
    assert pids[0] != pids[1]
    assert emitted == []
    assert not list((tmp_path / "state" / "sessions").iterdir())


def test_given_systemd_run_fails_before_the_command_when_the_agent_starts_then_it_starts_without_a_scope(
    tmp_path, tools, runtime_dir, shell
):
    _fake_systemd_run(tools, tmp_path / "systemd-run.log", mode="fail")
    pids, recorded, emitted = _run(
        tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir, launches=2, shell=shell
    )

    (call,) = _scope_calls(tmp_path)
    assert recorded[0] == str(call["pid"])
    assert sorted(recorded[1:]) == sorted(pids)
    assert len(pids) == 2
    assert len(emitted) == 1
    assert "could not start the session scope (status 1)" in emitted[0]


@pytest.mark.parametrize("missing", ["systemd-run", "user-manager"])
def test_given_no_reachable_user_manager_when_the_agent_starts_then_it_starts_exactly_as_without_scopes(
    tmp_path, tools, runtime_dir, missing
):
    if missing == "user-manager":
        _fake_systemd_run(tools, tmp_path / "systemd-run.log")
        (runtime_dir / "systemd" / "private").unlink()
    pids, recorded, emitted = _run(tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir)

    assert _scope_calls(tmp_path) == []
    assert recorded == pids
    assert emitted == []


def test_given_a_pinned_restart_when_the_agent_starts_then_the_scope_wraps_the_restart_exec(
    tmp_path, tools, runtime_dir
):
    _fake_systemd_run(tools, tmp_path / "systemd-run.log", mode="record")
    _run(tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir, extra="_restart_event_completion=true")

    (call,) = _scope_calls(tmp_path)
    command = call["argv"][call["argv"].index("--") + 1 :]
    assert command[:2] == ["sh", "-c"]
    assert command[4:9] == [sys.executable, "-m", "ai_cli.main", "internal", "restart-exec"]
    assert command[-3:] == ["sh", "-c", f"echo $$ > {tmp_path}/agent-1.pid"]


def test_given_per_session_scope_false_when_the_script_is_written_then_it_never_calls_systemd_run(
    tmp_path, tools, runtime_dir
):
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-cli-utils" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("[session]\nper_session_scope = false\n", encoding="utf-8")
    _fake_systemd_run(tools, tmp_path / "systemd-run.log")

    script = _script("c-session-1")
    pids, recorded, _ = _run(tmp_path, script, "c-session-1", tools, runtime_dir)

    assert "systemd-run" not in script
    assert _scope_calls(tmp_path) == []
    assert recorded == pids


def test_given_a_session_name_too_long_for_a_unit_when_the_script_is_written_then_it_has_no_scope():
    assert "systemd-run" in _script("c-session-1")
    assert "systemd-run" not in _script("c-" + "s" * 250)


def test_given_macos_when_the_script_is_written_then_it_has_no_scope(monkeypatch):
    linux = _script("c-session-1")
    monkeypatch.setattr(session_script.sys, "platform", "darwin")
    monkeypatch.setattr(session_script, "_native_windows_launcher", lambda: False)
    other = _script("c-session-1")

    assert "systemd-run" in linux
    assert "systemd-run" not in other
    assert "SESSION SCOPE" not in other


def _fake_systemctl(bin_dir: Path, log: Path, *readings: str) -> None:
    _executable(
        bin_dir / "systemctl",
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "argv = sys.argv[1:]\n"
        f"log = {str(log)!r}\n"
        "with open(log, 'a', encoding='utf-8') as out:\n"
        "    out.write(json.dumps(argv) + '\\n')\n"
        "if 'show' in argv:\n"
        "    with open(log, encoding='utf-8') as recorded:\n"
        "        shown = sum('show' in json.loads(line) for line in recorded)\n"
        f"    readings = {list(readings)!r}\n"
        "    print(readings[min(shown, len(readings)) - 1])\n",
    )


def _calls(log: Path) -> list[list]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _calls_once(log: Path, done, seconds: float = 30) -> list[list]:
    deadline = time.monotonic() + seconds
    while not done(_calls(log)) and time.monotonic() < deadline:
        time.sleep(0.1)
    return _calls(log)


def _exit_supervisor(tmp_path: Path, script: str, session: str, path: Path, runtime: Path, shell: str) -> list[list]:
    start = script.index("      _supervisor_cleanup() {")
    end = script.index("\n      }\n", start) + len("\n      }\n")
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "supervisor_exit.sh"
    harness.write_text(
        f"""
tmux_session={session}
_ai_state_dir={state}
ai_name=session-1
generation_token=token-1
_heartbeat_pid=""
_supervisor_tmux_ownership_established=false
_ai_reload_reason_file={tmp_path}/no-reason
_ai_persist_exit() {{ :; }}
_ai_close_progress() {{ :; }}
_ai_emit() {{ :; }}
ai() {{ :; }}
{script[start:end]}
trap _supervisor_cleanup EXIT
exit 0
""",
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if key != "DBUS_SESSION_BUS_ADDRESS"}
    env.update(PATH=str(path), XDG_RUNTIME_DIR=str(runtime))
    child = spawn_owned(
        [shell, str(harness)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _out, err = child.communicate(timeout=60)
    finally:
        reap(child)
    assert child.returncode == 0, err
    return _calls(tmp_path / "systemctl.log")


_SLICE = "ai_cli-c\\x2dsession\\x2d1.slice"
_STOP = ["--user", "stop", "--", _SLICE]


def test_given_an_empty_session_slice_when_the_session_script_exits_then_it_stops_that_slice(
    tmp_path, tools, runtime_dir, shell
):
    _fake_systemctl(tools, tmp_path / "systemctl.log", "0")
    calls = _exit_supervisor(tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir, shell)

    assert _STOP in calls


def test_given_a_session_slice_whose_last_process_is_still_exiting_when_the_session_script_exits_then_it_stops_that_slice_once_empty(
    tmp_path, tools, runtime_dir, shell
):
    log = tmp_path / "systemctl.log"
    _fake_systemctl(tools, log, "1", "1", "0")
    _exit_supervisor(tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir, shell)
    calls = _calls_once(log, lambda calls: _STOP in calls)

    assert _STOP in calls, calls
    assert sum("show" in call for call in calls) == 3, calls


def test_given_a_session_slice_with_processes_when_the_session_script_exits_then_it_leaves_that_slice_running(
    tmp_path, tools, runtime_dir, shell
):
    log = tmp_path / "systemctl.log"
    _fake_systemctl(tools, log, "2", "2", "[not set]")
    _exit_supervisor(tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir, shell)
    calls = _calls_once(log, lambda calls: sum("show" in call for call in calls) >= 3)

    assert sum("show" in call and _SLICE in call for call in calls) == 3, calls
    assert not any("stop" in call for call in calls), calls


def test_given_no_reachable_user_manager_when_the_session_script_exits_then_it_never_calls_systemctl(
    tmp_path, tools, runtime_dir, shell
):
    _fake_systemctl(tools, tmp_path / "systemctl.log", "0")
    (runtime_dir / "systemd" / "private").unlink()
    calls = _exit_supervisor(tmp_path, _script("c-session-1"), "c-session-1", tools, runtime_dir, shell)

    assert calls == []
