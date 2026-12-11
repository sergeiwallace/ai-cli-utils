"""The frozen pre-feature supervisor must load the pinned child on its first restart.

The shell fixture was rendered from the pre-feature program at b0e1d9d6. All
executables it calls for session services are fixture programs. No tmux server,
agent client, registry or messaging service outside this test is used.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import posix_shell
import psutil
import pytest
from conftest import run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from process_ownership import bounded_supervisor, spawn_owned
from process_wait import process_wait_seconds

from ai_cli import config, session_restart, session_run_state, session_script
from ai_cli.session_launch import engine_command as launch_engine_command

SESSION_ID = "11111111-1111-4111-8111-111111111111"
OTHER_ID = "22222222-2222-4222-8222-222222222222"
SESSION = "c-myproject-box-1"
TITLE = "myproject-box-1"
_REAL_SOCKET = socket.socket
# Every exec in these fixtures can cost a second or more on a loaded host, and one restart
# starts dozens of them, so fixed 5 s and 60 s bounds let a fixture agent's start, its
# shutdown or a replacement's verification time out before it had a chance to finish.
# Scaled with host load; each wait still returns as soon as its condition holds.
_PROCESS_WAIT_SECONDS = process_wait_seconds()
# The suite's default 300 s bound (pyproject) is for a test that waits on nothing. These tests
# chain several real-process waits of up to _PROCESS_WAIT_SECONDS each, which reaches 240 s on a
# loaded runner, so their bound is derived from the same load scale.
_TEST_TIMEOUT = 300 + 4 * _PROCESS_WAIT_SECONDS
pytestmark = [
    pytest.mark.usefixtures("refuse_the_hosts_naming_registry"),
    pytest.mark.timeout(_TEST_TIMEOUT),
]


class _ModuleView:
    """A module as one importer sees it, with a few attributes replaced."""

    def __init__(self, module, **overrides):
        self._module = module
        self._overrides = overrides

    def __getattr__(self, name):
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._module, name)


@pytest.fixture
def restart_ipc():
    try:
        with _REAL_SOCKET(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.bind(("127.0.0.1", 0))
    except PermissionError:
        pytest.skip("sandbox prohibits local sockets required for the exec acknowledgement")


def _launch_records(path):
    """Every complete record the fixture agent appended to ``path``, oldest first.

    The agent opens the file for append before it writes, so a reader can find it
    existing and empty, or holding a line still being written. Only a line ended by
    its newline is a whole record.
    """
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.split("\n")[:-1] if line]


def _wait_for(check, process):
    deadline = time.monotonic() + _PROCESS_WAIT_SECONDS
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        assert process.poll() is None, "fixture supervisor exited before its agent started"
        time.sleep(0.02)
    pytest.fail("fixture agent did not start before the deadline")


@pytest.fixture
def supervisor_fixture(tmp_path_factory, monkeypatch, request, register_repo):
    root = tmp_path_factory.mktemp("restart")
    home = root / "home"
    cwd = root / "myproject"
    binaries = root / "bin"
    for directory in (home / ".claude", cwd / ".claude", binaries):
        directory.mkdir(parents=True)
    register_repo(cwd, "myproject")
    # Expose only checked OS utilities and the fixture service programs below.
    # Optional host tools such as direnv must not change the child environment.
    for name in (
        "bash",
        "base64",
        "cat",
        "date",
        "id",
        "mkdir",
        "mktemp",
        "ps",
        "rm",
        "sed",
        "sleep",
        "stat",
        "tr",
        "wc",
    ):
        executable = shutil.which(name)
        assert executable is not None, f"supervisor fixture requires {name}"
        (binaries / name).symlink_to(executable)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("PATH", str(binaries))
    python_path = [str(Path(__file__).resolve().parents[1] / "src")]
    if getattr(request, "param", None) == "slow-disk":
        # Every fsync in the session's processes takes longer than the engine gives an
        # accepted connection to send its receipt, as on a shared CI runner's disk.
        slow_disk = root / "slow-disk"
        slow_disk.mkdir()
        (slow_disk / "sitecustomize.py").write_text(
            f"""import os, time
real_fsync = os.fsync
def fsync(fd):
    time.sleep({session_restart.START_RECEIPT_READ_TIMEOUT_SECONDS * 2})
    real_fsync(fd)
os.fsync = fsync
""",
            encoding="utf-8",
        )
        python_path.insert(0, str(slow_disk))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(python_path))
    monkeypatch.setenv("RESTART_FIXTURE_ROOT", str(root))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.delenv("BASH_ENV", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(session_restart.socket, "socket", lambda *args: MagicMock())
    session_run_state.register(
        SESSION,
        recipe={
            "engine": "c",
            "session_name": SESSION,
            "owning_host": "host-a",
            "argv": ["ai", "c", "1"],
            "extra_args": [],
            "options": {},
            "cwd": str(cwd),
            "project": "myproject",
        },
        host="host-a",
    )
    guarded_run = subprocess.run

    def fixture_run(argv, **kwargs):
        if argv[0] == "claude":
            assert argv == ["claude", "agents", "--json"]
            return guarded_run([sys.executable, str(binaries / "claude"), *argv[1:]], **kwargs)
        return guarded_run(argv, **kwargs)

    monkeypatch.setattr(session_script, "resolve_session_shell", lambda: posix_shell.bash())
    (home / ".claude" / "settings.json").write_text('{"remoteControlAtStartup":true}', encoding="utf-8")
    transcript_dir = home / ".claude" / "projects" / "myproject"
    transcript_dir.mkdir(parents=True)
    transcript = transcript_dir / f"{SESSION_ID}.jsonl"
    transcript.write_text(json.dumps({"type": "custom-title", "customTitle": TITLE}) + "\n", encoding="utf-8")
    (root / "target").write_text(str(transcript), encoding="utf-8")
    preamble = (
        f"#!{sys.executable}\n"
        + """import json, os, sys, time
from pathlib import Path
root = Path(os.environ['RESTART_FIXTURE_ROOT'])
"""
    )
    (binaries / "tmux").write_text(
        preamble
        + """args = sys.argv[1:]
with (root / 'tmux-calls').open('a', encoding='utf-8') as out: out.write(json.dumps(args) + '\\n')
if args[0] == 'set-option' and '@ai_cli_session_generation' in args:
    (root / 'generation').write_text(args[-1], encoding='utf-8')
elif args[0] == 'display-message':
    if args[-1] == '#{session_id}': print('$1')
    elif 'pane_pid' in args[-1]:
        fields = ['c-myproject-box-1', '%1', (root / 'supervisor-pid').read_text(encoding="utf-8"), (root / 'generation').read_text(encoding="utf-8")]
        if 'pane_start_command' in args[-1]:
            fields.append('bash ' + str(root / 'state/ai-cli-utils/sessions/c-myproject-box-1.sh'))
        print('\\t'.join(fields))
elif args[0] == 'show-environment':
    # Real tmux's global scope is the server's environment, and the launcher's
    # `new-session -e PATH=...` keeps the pane's PATH in it.
    for line in ([f'{k}={v}' for k, v in os.environ.items()] if args[1:] == ['-g'] else ['AI_SESSION_STARTED=1']):
        print(line)
""",
        encoding="utf-8",
    )
    (binaries / "ai").write_text(
        preamble
        + """args = sys.argv[1:]
if args[:2] == ['internal', 'get-version']: print('unknown')
elif args[:2] == ['internal', 'acquire-generation-lease']: sys.exit(1)
elif args[:2] == ['internal', 'resolve-continue-target']:
    with (root / 'resolver-calls').open('a', encoding='utf-8') as out: out.write('query\\n')
    print((root / 'target').read_text(encoding="utf-8"))
elif args[:2] == ['internal', 'restart-remedy']:
    from ai_cli.session_restart import fenced_remedy
    print(fenced_remedy(args[2]))
elif args[:2] == ['internal', 'restart-pin']:
    if args[2:] == ['--probe']:
        print('restart-pin-v1')
        sys.exit(0)
    from ai_cli.session_restart import child_pin
    # Model cold helper startup beyond the former two-second verification budget.
    time.sleep(3)
    status, transcript = child_pin(args[2], args[3])
    if transcript: print(transcript)
    sys.exit(status)
elif args[:1] == ['sessions'] and args[1:2] and args[1] in ('_begin', '_sequence', 'mark'):
    # The supervisor persists run state through its own pinned installation, so the
    # fixture's registry is the only state both sides can agree on.
    os.execv(sys.executable, [sys.executable, '-m', 'ai_cli.main', *args])
""",
        encoding="utf-8",
    )
    (binaries / "claude").write_text(
        preamble
        + """import signal
from ai_cli.process_probe import probe_for
sessions = Path.home() / '.claude/sessions'
sessions.mkdir(parents=True, exist_ok=True)
if sys.argv[1:] == ['agents', '--json']:
    print(json.dumps([json.loads(p.read_text(encoding="utf-8")) for p in sessions.glob('*.json')]))
    sys.exit(0)
pid = os.getpid()
with (root / 'launches').open('a', encoding='utf-8') as out:
    out.write(json.dumps({'pid': pid, 'ppid': os.getppid(), 'argv': sys.argv[1:]}) + '\\n')
if (root / 'fail-resume').exists(): sys.exit(1)
sid = sys.argv[sys.argv.index('--resume') + 1]
sockpath = str(root / f'{pid}.sock')
record = {'pid': pid, 'procStart': probe_for().capture_identity(pid).marker, 'sessionId': sid,
          'name': 'myproject-box-1', 'nameSource': 'user', 'status': 'idle',
          'statusUpdatedAt': (time.time() - 1000) * 1000, 'cwd': str(root / 'myproject'),
          'tmux': 'c-myproject-box-1:@1.%1', 'bridgeSessionId': 'bridge-1',
          'messagingSocketPath': sockpath, 'version': '2.1.1'}
registry = sessions / f'{pid}.json'
pending = registry.with_suffix('.json.tmp')
pending.write_text(json.dumps(record), encoding='utf-8')
os.replace(pending, registry)
transcript = Path.home() / '.claude/projects/myproject' / f'{sid}.jsonl'
with transcript.open('a', encoding='utf-8') as out:
    out.write(json.dumps({'type': 'assistant', 'message': {'model': 'claude-sonnet-4-6', 'usage': {
        'input_tokens': 1000, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0}}}) + '\\n')
    out.write(json.dumps({'type': 'system', 'subtype': 'turn_duration', 'pendingBackgroundAgentCount': 0}) + '\\n')
running = True
def stop(*args):
    global running
    running = False
signal.signal(signal.SIGTERM, stop)
try:
    while running:
        time.sleep(0.1)
finally:
    registry.unlink(missing_ok=True)
    Path(sockpath).unlink(missing_ok=True)
""",
        encoding="utf-8",
    )
    (binaries / "observer").write_text(
        preamble
        + """sessions = Path.home() / '.claude/sessions'
rows = [json.loads(p.read_text(encoding="utf-8")) for p in sessions.glob('*.json')]
print(json.dumps({'status': 'seen', 'complete': True, 'observed_at': time.time(), 'rows': [
    {'session_id': r['sessionId'], 'title': r['name'], 'bridge_session_id': r['bridgeSessionId']} for r in rows]}))
""",
        encoding="utf-8",
    )
    (binaries / "python3").symlink_to(sys.executable)
    for program in binaries.iterdir():
        if not program.is_symlink():
            program.chmod(0o700)
    commands = config.get_xdg_config_home() / "restart-session.d"
    commands.mkdir(parents=True)
    (commands / "observer.toml").write_text('[observer]\nargv = ["observer"]\n', encoding="utf-8")
    state = config.get_xdg_state_home()
    script = state / "sessions" / f"{SESSION}.sh"
    legacy = (
        (Path(__file__).parent / "fixtures" / "session_restart_legacy.txt")
        .read_text(encoding="utf-8")
        .replace("__PROJECT_DIR__", str(cwd))
    )
    # "current" runs the program session_script.py generates today; the fenced
    # variants run it with a failed restart request already recorded.
    if getattr(request, "param", None) in ("current", "fenced", "dead-fenced"):
        shell = binaries / "session-shell"
        shell.write_text(
            preamble
            + f"""if '--ai-cli-child-body' in sys.argv:
    with (root / 'child-launches').open('a', encoding='utf-8') as out: out.write(str(os.getpid()) + '\\n')
os.execv({str(binaries / "bash")!r}, ['bash', *sys.argv[1:]])
""",
            encoding="utf-8",
        )
        shell.chmod(0o700)
        monkeypatch.setattr(session_script, "resolve_session_shell", lambda: str(shell))
        launch_log = root / "launch.log"
        source = launch_engine_command._engine_script_from_meta(
            {
                "engine": "c",
                "ai_name": TITLE,
                "session": SESSION,
                "prefix": "c-myproject-box-",
                "project_prefix": "myproject-box",
                "worktree_dir": str(cwd),
                "launch_log_path": str(launch_log),
            }
        )
        fenced: dict = {"status": "failed"}
        if request.param == "dead-fenced":
            target = spawn_owned([sys.executable, "-c", "pass"])
            target.wait(timeout=_PROCESS_WAIT_SECONDS)
            fenced.update(
                version=1,
                request_id=OTHER_ID,
                tmux=f"{SESSION}:@1.%1",
                old_agent_pid=target.pid,
                old_agent_identity={"backend": "procfs", "marker": 1},
                launch_log_path=str(launch_log),
            )
        if request.param != "current":
            session_restart._atomic_json(session_restart.state_paths(SESSION)[2], fenced)
    else:
        source = legacy
    launch_engine_command._write_launch_script_if_changed(script, source)
    # Freeze the old child's shell selection independently of the current preference.
    # The fixture uses bash, so the refreshed program must use the same shell here.
    monkeypatch.setattr(session_script, "resolve_session_shell", lambda: "bash")
    # Without a terminal or a reaper lease, the supervisor and all its
    # descendants stay in the group the launcher creates.
    with (
        (root / "supervisor.log").open("w", encoding="utf-8") as diagnostics,
        bounded_supervisor(script, diagnostics, default_lifetime=_TEST_TIMEOUT + 60) as process,
    ):
        (root / "supervisor-pid").write_text(str(process.pid), encoding="utf-8")
        # This shared-module patch must unwind before the conftest spawn guard.
        with patch.object(session_restart.subprocess, "run", fixture_run):
            yield root, script, process


@pytest.fixture
def fenced_supervisor(supervisor_fixture):
    root, script, supervisor = supervisor_fixture
    log = root / "supervisor.log"
    _wait_for(lambda: "Restart request fenced;" in log.read_text(encoding="utf-8"), supervisor)
    return root, supervisor


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize("supervisor_fixture", ["fenced"], indirect=True)
def test_given_failed_request_when_waiting_then_ac_a_1_no_child_relaunch(fenced_supervisor):
    root, supervisor = fenced_supervisor
    observed = time.monotonic()
    _wait_for(lambda: time.monotonic() - observed >= 7, supervisor)
    assert len((root / "child-launches").read_text(encoding="utf-8").splitlines()) == 1
    assert (root / "supervisor.log").read_text(encoding="utf-8").count("Restart request fenced;") == 1
    assert not (root / "launches").exists()
    assert not (root / "resolver-calls").exists()
    assert session_restart._object(session_restart.state_paths(SESSION)[2]) == {"status": "failed"}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize("supervisor_fixture", ["current"], indirect=True)
def test_given_full_exit_claim_when_the_client_quits_then_the_generated_supervisor_acknowledges_and_stops(
    supervisor_fixture,
):
    root, _script, supervisor = supervisor_fixture
    launches = root / "launches"
    agent = psutil.Process(_wait_for(lambda: _launch_records(launches), supervisor)[0]["pid"])
    registry = session_run_state.registry

    def claim(doc):
        row = session_run_state._find(doc, SESSION)
        row["wind_down"] = {
            "version": 1,
            "request_id": "request-1",
            "generation": row["generation"],
            "boot_id": row["boot_id"],
            "phase": "quit_claimed",
            "targets": {
                "supervisor": {"pid": supervisor.pid, "started_at": psutil.Process(supervisor.pid).create_time()},
                "agent": {"pid": agent.pid, "started_at": agent.create_time()},
                "descendants": [],
            },
        }
        return True

    registry._mutate(claim)
    agent.terminate()
    assert supervisor.wait(timeout=_PROCESS_WAIT_SECONDS) == 0

    row = session_run_state._find(registry.load_registry(), SESSION)
    assert row["wind_down"]["supervisor_acknowledged_at"]
    assert len(_launch_records(launches)) == 1
    assert len((root / "child-launches").read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize("supervisor_fixture", ["fenced"], indirect=True)
def test_given_failed_request_when_warned_then_ac_a_2_exact_recovery_command(fenced_supervisor):
    root, supervisor = fenced_supervisor
    assert f"ai --restart-session {SESSION}" in (root / "supervisor.log").read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize("supervisor_fixture", ["fenced"], indirect=True)
@pytest.mark.parametrize("recovery", ["cleared", "complete"])
def test_given_failed_request_when_recovered_then_ac_a_3_same_child_resumes(fenced_supervisor, recovery):
    root, supervisor = fenced_supervisor
    children = (root / "child-launches").read_text(encoding="utf-8")
    request_path = session_restart.state_paths(SESSION)[2]
    assert session_restart._object(request_path) == {"status": "failed"}
    if recovery == "cleared":
        request_path.unlink()
    else:
        session_restart._atomic_json(
            request_path,
            {
                "version": 1,
                "status": "complete",
                "result": "restarted",
                "title": TITLE,
                "tmux": f"{SESSION}:@1.%1",
                "session_id": SESSION_ID,
            },
        )
    launches = root / "launches"
    replacement = _wait_for(lambda: _launch_records(launches), supervisor)[0]
    assert (root / "child-launches").read_text(encoding="utf-8") == children
    assert replacement["argv"][replacement["argv"].index("--resume") + 1] == SESSION_ID
    assert supervisor.poll() is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize("supervisor_fixture", ["dead-fenced"], indirect=True)
def test_given_dead_fenced_target_when_command_clears_then_remedy_named_and_same_child_resumes(fenced_supervisor):
    root, supervisor = fenced_supervisor
    children = (root / "child-launches").read_text(encoding="utf-8")
    log = (root / "supervisor.log").read_text(encoding="utf-8")
    assert f"ai clear-restart-request {OTHER_ID} --reason 'explain recovery'" in log
    assert f"ai --restart-session {SESSION}" not in log
    code, out, err = run_cli(["ai", "clear-restart-request", OTHER_ID, "--reason", "target exited"])
    assert code == 0, (out, err)
    assert not session_restart.state_paths(SESSION)[2].exists()
    audit = json.loads((root / "launch.log").read_text(encoding="utf-8").splitlines()[-1])
    assert audit["request_id"] == OTHER_ID
    assert audit["reason"] == "target exited"
    assert audit["actor"]["pid"] == os.getpid()
    assert audit["proof"]["state"] == "gone"
    launches = root / "launches"
    _wait_for(lambda: _launch_records(launches), supervisor)
    assert (root / "child-launches").read_text(encoding="utf-8") == children
    assert supervisor.poll() is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux  # Allow the fixture executable named tmux; no tmux server is used.
@pytest.mark.parametrize("prompt", [False, True])
@pytest.mark.parametrize("failed_resume", [False, True])
def test_given_old_supervisor_when_restart_then_pinned_conversation(
    supervisor_fixture, monkeypatch, prompt, failed_resume
):
    root, script, supervisor = supervisor_fixture
    launches_path = root / "launches"

    def launches():
        return _launch_records(launches_path)

    initial = _wait_for(launches, supervisor)[0]
    old_child = initial["ppid"]
    old_script = script.stat().st_ino
    # The real pre-feature child has the existing three-second quick-exit gate.
    # Process birth can precede the launch timer (for example, during exec
    # startup). Measure a full window after observing the running agent instead.
    observed = time.monotonic()
    _wait_for(lambda: time.monotonic() - observed >= 4, supervisor)
    original_kill = os.kill
    sent = []

    def signal_owned(pid, sig):
        assert pid == initial["pid"] and sig == signal.SIGTERM
        sent.append((pid, sig))
        # Introduce the same-title competitor after the act path's last check.
        competitor = root / "home/.claude/projects/myproject" / f"{OTHER_ID}.jsonl"
        competitor.write_text(json.dumps({"type": "custom-title", "customTitle": TITLE}) + "\n", encoding="utf-8")
        (root / "target").write_text(str(competitor), encoding="utf-8")
        if failed_resume:
            (root / "fail-resume").touch()
        original_kill(pid, sig)

    settings = {
        "restart_session": {
            "min_uptime_seconds": 4,
            "settle_seconds": 0,
            "term_grace_seconds": _PROCESS_WAIT_SECONDS,
            "relaunch_timeout_seconds": _PROCESS_WAIT_SECONDS,
            "cooldown_seconds": 0,
        }
    }
    if prompt:
        (config.get_xdg_state_home() / f"cc-resume-prompt-{SESSION}").write_text(
            "Continue the saved work.", encoding="utf-8"
        )
    with monkeypatch.context() as patcher:
        patcher.setattr(session_restart.os, "kill", signal_owned)
        code, out, err = run_cli(["ai", "-X", SESSION_ID, "-j"], config=settings)
    report = json.loads(out)
    assert (code, report["reason"]) == ((1, "verification-failed") if failed_resume else (0, "restarted")), (
        report,
        err,
        (root / "supervisor.log").read_text(encoding="utf-8"),
    )
    replacement = _wait_for(lambda: launches() if len(launches()) == 2 else None, supervisor)[1]
    assert replacement["argv"][replacement["argv"].index("--resume") + 1] == SESSION_ID
    assert replacement["argv"][replacement["argv"].index("--name") + 1] == TITLE
    assert ("Continue the saved work." in replacement["argv"]) is prompt
    assert supervisor.poll() is None
    if not failed_resume:
        assert psutil.Process(replacement["ppid"]).ppid() == supervisor.pid
    else:
        request = session_restart._object(session_restart.state_paths(SESSION)[2])
        assert request["status"] == "failed"
        assert session_restart.child_pin(SESSION, TITLE)[0] == 1
    assert replacement["ppid"] != old_child
    assert script.stat().st_ino != old_script
    assert sent == [(initial["pid"], signal.SIGTERM)]
    assert (root / "resolver-calls").read_text(encoding="utf-8").splitlines() == ["query"]
    calls = [json.loads(line) for line in (root / "tmux-calls").read_text(encoding="utf-8").splitlines()]
    assert not any("respawn-pane" in call for call in calls)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize(
    ("missing_executable", "supervisor_fixture"),
    [
        pytest.param(False, None, id="False"),
        pytest.param(True, None, id="True"),
        pytest.param(False, "slow-disk", id="slow-disk"),
    ],
    indirect=["supervisor_fixture"],
)
def test_given_old_supervisor_when_event_restart_then_exec_receipt_without_polling(
    restart_ipc, supervisor_fixture, monkeypatch, missing_executable
):
    root, script, supervisor = supervisor_fixture
    launches = root / "launches"
    initial = _wait_for(lambda: _launch_records(launches), supervisor)[0]
    observed = time.monotonic()
    _wait_for(lambda: time.monotonic() - observed >= 4, supervisor)
    original_kill = os.kill

    def signal_owned(pid, sig):
        assert pid == initial["pid"] and sig == signal.SIGTERM
        if missing_executable:
            executable = root / "bin" / "claude"
            assert executable.is_file()
            executable.rename(executable.with_name("unavailable-claude"))
        original_kill(pid, sig)

    def forbidden(*args):
        raise AssertionError("event completion must not sleep or scan session records")

    original_resolve = session_restart.resolve_target

    def resolve(target):
        result = original_resolve(target)
        monkeypatch.setattr(session_restart, "records", forbidden)
        return result

    settings = {
        "restart_session": {
            "min_uptime_seconds": 0,
            "settle_seconds": 0,
            "term_grace_seconds": _PROCESS_WAIT_SECONDS,
            "relaunch_timeout_seconds": _PROCESS_WAIT_SECONDS,
            "cooldown_seconds": 0,
        }
    }
    fixture_socket = session_restart.socket.socket
    with monkeypatch.context() as patcher:
        # Override these only as seen from session_restart. Patching the shared os, time or
        # socket modules would also hit the standard library (subprocess polls with sleep and
        # kills with os.kill, socket.accept rebuilds sockets), which is not what is under test.
        # The fixture mocks socket.socket for every test; accept() needs the real class again.
        patcher.setattr(socket, "socket", _REAL_SOCKET)
        patcher.setattr(session_restart, "os", _ModuleView(os, kill=signal_owned))
        patcher.setattr(session_restart, "time", _ModuleView(time, sleep=forbidden))
        patcher.setattr(
            session_restart,
            "socket",
            _ModuleView(
                socket,
                socket=lambda family, *args, **kwargs: (
                    _REAL_SOCKET(family, *args, **kwargs)
                    if family == socket.AF_INET
                    else fixture_socket(family, *args, **kwargs)
                ),
            ),
        )
        patcher.setattr(session_restart, "resolve_target", resolve)
        code, out, err = run_cli(["ai", "-X", SESSION_ID, "--event-completion"], config=settings)
    report = json.loads(out)
    assert (code, report["reason"]) == ((1, "verification-failed") if missing_executable else (0, "started")), (
        report,
        err,
        (root / "supervisor.log").read_text(encoding="utf-8"),
    )
    if not missing_executable:
        assert report["session_id"] == report["restart_session_id"] == SESSION_ID
        replacement = psutil.Process(report["replacement_pid"])
        assert replacement.create_time() == report["replacement_start_time"]
        assert report["engine_pid"] == os.getpid()
        assert report["engine_start_time"] == psutil.Process().create_time()
        assert report["launch_id"] is None
        assert supervisor.pid in [parent.pid for parent in replacement.parents()]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize(
    ("event_completion", "fault"),
    [
        pytest.param(False, "fail-resume", id="registry-fail-resume"),
        pytest.param(False, "missing-executable", id="registry-missing-executable"),
        pytest.param(True, "missing-executable", id="event-missing-executable"),
    ],
)
def test_given_replacement_that_cannot_start_when_restart_then_verification_fails_before_the_relaunch_timeout(
    request, supervisor_fixture, monkeypatch, event_completion, fault
):
    if event_completion:
        request.getfixturevalue("restart_ipc")
    root, script, supervisor = supervisor_fixture
    initial = _wait_for(lambda: _launch_records(root / "launches"), supervisor)[0]
    observed = time.monotonic()
    _wait_for(lambda: time.monotonic() - observed >= 4, supervisor)
    original_kill = os.kill

    def signal_owned(pid, sig):
        assert pid == initial["pid"] and sig == signal.SIGTERM
        if fault == "fail-resume":
            (root / "fail-resume").touch()
        else:
            executable = root / "bin" / "claude"
            executable.rename(executable.with_name("unavailable-claude"))
        original_kill(pid, sig)

    relaunch_timeout = 2 * _PROCESS_WAIT_SECONDS
    settings = {
        "restart_session": {
            "min_uptime_seconds": 4,
            "settle_seconds": 0,
            "term_grace_seconds": _PROCESS_WAIT_SECONDS,
            "relaunch_timeout_seconds": relaunch_timeout,
            "cooldown_seconds": 0,
        }
    }
    fixture_socket = session_restart.socket.socket
    with monkeypatch.context() as patcher:
        patcher.setattr(socket, "socket", _REAL_SOCKET)
        patcher.setattr(session_restart, "os", _ModuleView(os, kill=signal_owned))
        patcher.setattr(
            session_restart,
            "socket",
            _ModuleView(
                socket,
                socket=lambda family, *args, **kwargs: (
                    _REAL_SOCKET(family, *args, **kwargs)
                    if family == socket.AF_INET
                    else fixture_socket(family, *args, **kwargs)
                ),
            ),
        )
        started = time.monotonic()
        code, out, err = run_cli(
            ["ai", "-X", SESSION_ID, "--event-completion" if event_completion else "-j"], config=settings
        )
        elapsed = time.monotonic() - started
    report = json.loads(out)
    log = (root / "supervisor.log").read_text(encoding="utf-8")
    assert (code, report["reason"]) == (1, "verification-failed"), (report, err, log)
    assert elapsed < _PROCESS_WAIT_SECONDS, (elapsed, relaunch_timeout, report, log)
    assert session_restart._object(session_restart.state_paths(SESSION)[2])["status"] == "failed"
    assert session_restart.child_pin(SESSION, TITLE)[0] == 1
    assert supervisor.poll() is None
