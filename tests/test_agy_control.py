"""A fake Antigravity client exercises the launch trampoline and its live control bridge."""

from __future__ import annotations

import hashlib
import io
import json
import os
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import portalocker
import psutil
import pytest
from process_ownership import spawn_owned

from ai_cli import agy_confined_bridge, agy_control, agy_session
from ai_cli.agy_control import contract, request

CONVERSATION = "11111111-2222-4333-8444-555555555555"

FAKE_RUNNER = (
    f"#!{sys.executable}\n"
    "import os, sys\n"
    "assert sys.argv[1] == 'interactive'\n"
    "if sys.argv[2:] == ['--help']:\n"
    "    print('usage: agy-run interactive -C WORKTREE --bridge-dir DIR'); sys.exit(0)\n"
    "assert sys.argv[2] == '-C'\n"
    "os.chdir(sys.argv[3])\n"
    "os.environ['TEST_AGY_BRIDGE_DIR'] = sys.argv[sys.argv.index('--bridge-dir') + 1]\n"
    "os.environ.pop('CLAUDE_CODE_TASK_LIST_ID', None)\n"
    "client = os.environ.pop('AGY_RUN_AGY_BIN')\n"
    "os.execvp(client, [client, *sys.argv[sys.argv.index('--') + 1:]])\n"
)

FAKE_HOOK = (
    "def confirm(payload):\n"
    "    from ai_cli.agy_confined_bridge import BRIDGE_SANDBOX_PATH\n"
    "    from ai_cli.agy_session import PLUGIN_REL_DIR\n"
    "    hooks = json.loads((Path.home() / PLUGIN_REL_DIR / 'hooks.json').read_text())['ai-cli-slot-confirm']\n"
    "    command = hooks[json.loads(payload)['hookEventName']][0]['command']\n"
    "    fd = os.open(os.environ['TEST_AGY_BRIDGE_DIR'], os.O_RDONLY | os.O_DIRECTORY)\n"
    "    try:\n"
    "        command = command.replace(BRIDGE_SANDBOX_PATH, f'/proc/self/fd/{fd}')\n"
    "        return subprocess.run(command, shell=True, input=payload, text=True, pass_fds=(fd,), capture_output=True)\n"
    "    finally:\n"
    "        os.close(fd)\n"
)


@pytest.mark.skipif(sys.platform != "linux", reason="Interactive bridge paths are Linux-only")
def test_given_volatile_runtime_state_when_bridge_is_created_then_refuses_before_creating_the_directory():
    with tempfile.TemporaryDirectory(prefix="agy-test-", dir="/tmp") as scratch:
        path = Path(scratch) / "sessions"
        with pytest.raises(ValueError, match="bridge state must be outside"):
            agy_confined_bridge.new_bridge(path / "example.agy.json")
        assert not path.exists()


@pytest.fixture
def bridge_tmp_path():
    base = Path.cwd().resolve()
    if base.is_relative_to(Path("/tmp")) or base.is_relative_to(Path("/run")):
        base = Path.home().resolve()
    if base.is_relative_to(Path("/tmp")) or base.is_relative_to(Path("/run")):
        pytest.skip("The bridge test requires a directory outside volatile runtime paths")
    with tempfile.TemporaryDirectory(prefix=".agy-test-", dir=base) as scratch:
        yield Path(scratch)


@pytest.fixture
def agy_env(bridge_tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if sys.platform != "linux":
        pytest.skip("The launch fixture exercises Linux confinement")
    tmp_path = bridge_tmp_path
    home = tmp_path / "home"
    home.mkdir()
    token_path = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text('{"access_token": "tok"}', encoding="utf-8")
    binary = tmp_path / "bin"
    binary.mkdir()
    client = binary / "agy"
    client.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\nfrom pathlib import Path\n"
        "if '--version' in sys.argv:\n"
        "    print('antigravity 1.5.14'); sys.exit(0)\n" + FAKE_HOOK + "print('started', flush=True)\n"
        "while (action := sys.stdin.readline().strip()) in ('confirm', 'invalid'):\n"
        f"    event = {{'hookEventName': 'SessionStart', 'conversationId': {CONVERSATION!r}, 'cwd': os.getcwd(), 'transcriptPath': None}}\n"
        "    if '--conversation' in sys.argv and action == 'confirm':\n"
        "        event.update(hookEventName='PreInvocation', invocationNum=0)\n"
        "    elif '--conversation' in sys.argv and action == 'invalid':\n"
        "        event.update(hookEventName='PreInvocation', invocationNum=0, conversationId='99999999-9999-4999-8999-999999999999')\n"
        "    result = confirm(json.dumps(event))\n"
        "    print('confirmed' if result.returncode == 0 else 'refused', flush=True)\n",
        encoding="utf-8",
    )
    client.chmod(0o755)
    launcher = binary / "agy-run"
    launcher.write_text(FAKE_RUNNER, encoding="utf-8")
    launcher.chmod(0o755)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    monkeypatch.setenv("TMUX_PANE", "%998")
    monkeypatch.setenv("PATH", str(binary) + os.pathsep + os.environ["PATH"])
    return home, worktree


@pytest.fixture
def register_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    log = tmp_path / "register.jsonl"
    package = tmp_path / "modules" / "ai_harness"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    tool = package / "session_registry.py"
    tool.write_text(
        "import json, os\nfrom types import SimpleNamespace\n"
        "from pathlib import Path\n"
        "from ai_cli.agy_control import request\n"
        "PeerRegistrationProof = SimpleNamespace\n"
        "class RecordRefused(ValueError):\n"
        "    reason = 'no-pane'\n"
        "def register_peer(name, proof, *, machine, name_source):\n"
        "    directory = Path(os.environ['XDG_STATE_HOME']) / 'ai-cli-utils/sessions'\n"
        "    path, = directory.glob(f'*.agy.{proof.generation}.control-v1.json')\n"
        "    metadata = json.loads(path.read_text())\n"
        "    snapshot = request(metadata['path'], {'method': 'get'})\n"
        f"    with Path({str(log)!r}).open('a', encoding='utf-8') as stream:\n"
        "        stream.write(json.dumps([name, proof.pane_id, snapshot['phase'],\n"
        "                                 snapshot['binding']['conversation_id']]) + '\\n')\n"
        "    if os.environ.get('TEST_REGISTER_EXIT') == '3':\n"
        "        raise RecordRefused()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(package.parent), prepend=os.pathsep)

    def calls():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    return calls


@pytest.fixture
def slot(agy_env, register_calls, monkeypatch):
    home, workdir = agy_env
    directory = home / "state/ai-cli-utils/sessions"
    record = directory / "test-slot.agy.json"
    monkeypatch.setenv("AI_TMUX_SESSION", "test-slot")
    process = spawn_owned(
        [
            sys.executable,
            "-m",
            "ai_cli.agy_session",
            "launch",
            str(record),
            str(workdir),
            "test-slot",
            "myproject-wt-1",
            "true",
            "local-tmux",
            "--command",
            "agy",
            "--confined",
        ],
        cwd=workdir,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def reply():
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 30)[0], "fake client did not respond"
        return process.stdout.readline().strip()

    try:
        assert reply() == "started"
        publications = list(directory.glob(contract()["record_glob"]))
        assert len(publications) == 1
        metadata = json.loads(publications[0].read_text(encoding="utf-8"))
        yield process, reply, record, metadata
    finally:
        if process.poll() is None:
            process.communicate("exit\n", timeout=10)
        deadline = time.monotonic() + 5
        while list(directory.glob(contract()["record_glob"])) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not list(directory.glob(contract()["record_glob"]))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Bubblewrap needs Linux namespaces")
def test_given_confined_peer_when_bridge_checks_ancestry_then_kernel_pid_matches_runner(tmp_path, monkeypatch):
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        pytest.skip("Bubblewrap is unavailable")
    python = shutil.which("python3", path="/usr/bin:/bin")
    if python is None:
        pytest.skip("The sandbox needs a system Python for its stand-in client")

    monkeypatch.chdir(tmp_path)
    socket_path = f"{agy_confined_bridge.BRIDGE_SANDBOX_PATH}/s"
    client_code = (
        "import os, socket; "
        f"s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect({socket_path!r}); "
        "s.sendall(str(os.getpid()).encode() + b'\\n'); assert s.recv(1) == b'+'"
    )
    client = [python, "-B", "-c", client_code]
    help_text = subprocess.run([bwrap, "--help"], capture_output=True, text=True, check=False).stdout
    disable_userns = ["--disable-userns"] if "--disable-userns" in help_text else []
    argv = [
        bwrap,
        "--die-with-parent",
        "--unshare-user",
        *disable_userns,
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--clearenv",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--bind",
        str(tmp_path),
        agy_confined_bridge.BRIDGE_SANDBOX_PATH,
        "--",
        *client,
    ]
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("s")
        listener.listen(1)
        with spawn_owned(argv, env={}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as runner:
            try:
                if not select.select([listener], [], [], 5)[0]:
                    _, stderr = runner.communicate(timeout=5)
                    pytest.fail(f"Bubblewrap client did not connect: {stderr.decode().strip()}")
                connection, _ = listener.accept()
                with connection, connection.makefile("rb") as stream:
                    connection.settimeout(5)
                    inner_pid = int(stream.readline(32))
                    pid, uid = agy_control._peer(connection)
                    expected = [
                        p.pid for p in psutil.Process(runner.pid).children(recursive=True) if p.cmdline() == client
                    ]
                    assert [pid] == expected and pid != inner_pid
                    assert uid == os.geteuid()
                    assert agy_confined_bridge._is_descendant(pid, runner.pid)
                    assert not agy_confined_bridge._is_descendant(runner.pid, pid)
                    connection.sendall(b"+")
                assert runner.wait(timeout=5) == 0
            finally:
                if runner.poll() is None:
                    runner.terminate()


@pytest.mark.skipif(
    os.name != "posix",
    reason=(
        "OS exception: the slot bridge needs Unix-domain sockets and a tmux pane, "
        "so Windows is unsupported (no bridge starts)"
    ),
)
def test_given_launched_agy_slot_when_hook_confirms_then_live_bridge_binds_only_that_launch(register_calls, slot):
    process, reply, record, metadata = slot
    assert metadata["owner"]["pid"] == process.pid
    assert request(metadata["path"], {"method": "get"})["phase"] == "unconfirmed"
    assert register_calls() == []
    process.stdin.write("confirm\n")
    process.stdin.flush()
    assert reply() == "confirmed"
    snapshot = request(metadata["path"], {"method": "get"})
    assert snapshot["binding"]["conversation_id"] == CONVERSATION
    assert snapshot["phase"] == "waiting"
    assert register_calls() == [["myproject-wt-1", "%998", "waiting", CONVERSATION]]
    token = json.loads(record.read_text(encoding="utf-8"))["in_flight"]["token"]
    assert metadata["generation"] == hashlib.sha256(token.encode()).hexdigest()
    # Same-user callers outside the client tree cannot confirm, even with its token.
    assert request(metadata["path"], {"method": "confirm", "token": token}) == {"confirmed": False}
    assert request(metadata["path"], {"method": "confirm", "token": "stale"}) == {"confirmed": False}


@pytest.mark.skipif(os.name != "posix", reason="Live bridge requires Unix-domain sockets")
@pytest.mark.parametrize("entry", ["confirm", "confirm_from_environment"])
@pytest.mark.parametrize("restore_write_fails", [False, True])
def test_given_nonancestor_agy_hook_when_bridge_refuses_then_confirmation_is_rolled_back(
    slot, monkeypatch, capsys, entry, restore_write_fails
):
    process, _, record, metadata = slot
    before = record.read_bytes()
    original = json.loads(before)
    token = original["in_flight"]["token"]
    event = {
        "hookEventName": "SessionStart",
        "conversationId": CONVERSATION,
        "cwd": original["cwd"],
        "transcriptPath": None,
    }
    notify = agy_control.notify
    lock_held = False

    def fail_write(*args, **kwargs):
        raise OSError("record writes unavailable")

    def rejecting_notify(path, current_token):
        nonlocal lock_held
        assert json.loads(path.read_text(encoding="utf-8"))["phase"] == "confirmed"
        try:
            with portalocker.Lock(str(path) + ".lock", timeout=0):
                pass
        except portalocker.LockException:
            lock_held = True
        try:
            notify(path, current_token)
        except ValueError:
            if restore_write_fails:
                patch.setattr(agy_session, "_write", fail_write)
                patch.setattr(Path, "write_bytes", fail_write)
                patch.setattr(Path, "write_text", fail_write)
            raise

    with monkeypatch.context() as patch:
        patch.setattr(agy_control, "notify", rejecting_notify)
        if entry == "confirm":
            with pytest.raises(ValueError, match=r"^live control confirmation refused$"):
                agy_session.confirm(record, token, event)
        else:
            patch.setenv(agy_session.SLOT_RECORD_ENV, str(record))
            patch.setenv(agy_session.LAUNCH_TOKEN_ENV, token)
            patch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
            assert agy_session.confirm_from_environment([]) == 1
            assert "launch confirmation refused" in capsys.readouterr().err

    after = json.loads(record.read_text(encoding="utf-8"))
    assert after["phase"] == "unconfirmed"
    assert after["conversation_id"] is None and after["result"] == "unconfirmed"
    assert after["in_flight"] == original["in_flight"]
    assert record.read_bytes() == before
    assert lock_held
    snapshot = request(metadata["path"], {"method": "get"})
    assert snapshot["binding"] is None and snapshot["phase"] == "unconfirmed"


@pytest.mark.skipif(os.name != "posix", reason="Live bridge requires Unix-domain sockets")
def test_given_bound_agy_bridge_when_record_is_rolled_back_then_get_discards_binding(slot):
    process, reply, record, metadata = slot
    before = record.read_bytes()
    process.stdin.write("confirm\n")
    process.stdin.flush()
    assert reply() == "confirmed"
    assert request(metadata["path"], {"method": "get"})["binding"]["conversation_id"] == CONVERSATION
    record.write_bytes(before)
    snapshot = request(metadata["path"], {"method": "get"})
    assert snapshot["binding"] is None and snapshot["phase"] == "unconfirmed"


@pytest.mark.skipif(os.name != "posix", reason="Live bridge requires Unix-domain sockets")
@pytest.mark.parametrize("register_exit", [0, 3])
def test_given_adopted_agy_slot_when_resumed_then_registers_only_after_first_invocation(
    agy_env, register_calls, monkeypatch, register_exit
):
    home, workdir = agy_env
    directory = home / "state/ai-cli-utils/sessions"
    record = directory / "resumed-slot.agy.json"
    # Persist the native store evidence used to adopt and resume the conversation.
    cache = home / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({str(workdir.resolve()): CONVERSATION}), encoding="utf-8")
    conv_db = home / ".gemini" / "antigravity-cli" / "conversations" / f"{CONVERSATION}.db"
    conv_db.parent.mkdir(parents=True, exist_ok=True)
    conv_db.write_bytes(b"")
    agy_session.prepare(
        record,
        workdir,
        "resumed-slot",
        fresh=False,
        route="local-tmux",
        client_version="1.5.14",
        adopt_conversation=(CONVERSATION, "resumed-slot"),
    )
    # Mark previous writer dead so the resume launch takes ownership cleanly.
    doc = json.loads(record.read_text(encoding="utf-8"))
    doc["in_flight"]["writer"]["pid"] = 99999999
    record.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.delenv("AI_TMUX_SESSION", raising=False)
    monkeypatch.setenv("TEST_REGISTER_EXIT", str(register_exit))

    process = spawn_owned(
        [
            sys.executable,
            "-m",
            "ai_cli.agy_session",
            "launch",
            str(record),
            str(workdir),
            "resumed-slot",
            "myproject-wt-1",
            "false",
            "local-tmux",
            "--command",
            "agy",
            "--confined",
        ],
        cwd=workdir,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "started"
        publications = list(directory.glob(contract()["record_glob"]))
        assert len(publications) == 1
        metadata = json.loads(publications[0].read_text(encoding="utf-8"))
        # Without re-firing SessionStart, the resumed bridge already attests the corroborated ID.
        snapshot = request(metadata["path"], {"method": "get"})
        assert snapshot["phase"] == "waiting"
        assert snapshot["binding"]["conversation_id"] == CONVERSATION
        assert register_calls() == []
        assert process.stdin is not None
        process.stdin.write("invalid\n")
        process.stdin.flush()
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "refused"
        assert register_calls() == []
        process.stdin.write("confirm\n")
        process.stdin.flush()
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == ("refused" if register_exit else "confirmed")
        assert register_calls() == [["myproject-wt-1", "%998", "waiting", CONVERSATION]]
        _, stderr = process.communicate("exit\n", timeout=10)
        assert process.returncode == 0
        warnings = [line for line in stderr.splitlines() if "Antigravity registration refused: no-pane" in line]
        assert len(warnings) == bool(register_exit)
    finally:
        if process.poll() is None:
            process.communicate("exit\n", timeout=10)
        deadline = time.monotonic() + 5
        while list(directory.glob(contract()["record_glob"])) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not list(directory.glob(contract()["record_glob"]))


def test_given_shared_slot_control_contract_when_serialized_then_matches_codex_and_agy():
    from ai_cli import codex_control

    fixture = Path(__file__).parent / "fixtures/slot_control_contract_v1.json"
    shared = json.loads(fixture.read_text(encoding="utf-8"))
    common = {k: v for k, v in shared.items() if k != "clients"}
    assert {**common, **shared["clients"]["codex"]} == codex_control.contract()
    assert {**common, **shared["clients"]["agy"]} == contract()
    assert shared["clients"]["codex"]["slot_schema_version"] == 2
    assert shared["clients"]["agy"]["slot_schema_version"] == 1


@pytest.mark.parametrize("pane", [None, "%12"], ids=["bare", "supervised"])
@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
def test_given_confined_launch_when_peer_confirms_then_registers_only_the_authenticated_slot(
    tmp_path, monkeypatch, pane, resumed
):
    runner = {"pid": 42, "procStart": "10.000000"}
    pin = {"name": "myproject-1", "pane_id": pane, "runner_pid": runner["pid"]}
    record = tmp_path / "slot.agy.json"
    token = "test-token"
    event = {
        "hookEventName": "PreInvocation" if resumed else "SessionStart",
        "invocationNum": 0,
        "conversationId": CONVERSATION,
        "cwd": str(tmp_path),
    }
    calls = []
    monkeypatch.setattr(
        agy_confined_bridge, "_is_descendant", lambda peer, owner: peer == 44 and owner == runner["pid"]
    )
    monkeypatch.setattr(agy_session, "confirm", lambda *args, **kw: calls.append(("confirm", args, kw)))
    monkeypatch.setattr(
        agy_confined_bridge, "_register_confined", lambda pin, peer: calls.append(("register", pin, peer))
    )
    request = {"method": "confirm", "token": token, "event": event}
    for invalid, peer in [
        ({**request, "token": "wrong-token"}, 44),
        ({**request, "method": "get"}, 44),
        ({**request, "pane_id": "%13"}, 44),
        (request, 45),
    ]:
        identity = {"pid": peer, "procStart": "12.000000"}
        assert agy_confined_bridge._handle_confined(record, pin, token, identity, invalid) == (
            False,
            {"confirmed": False},
        )
    assert calls == []

    assert agy_confined_bridge._handle_confined(record, pin, token, {"pid": 44, "procStart": "12.000000"}, request) == (
        True,
        {"confirmed": True},
    )
    assert calls == [
        ("confirm", (record, token, event), {"confined": True}),
        ("register", pin, {"pid": 44, "procStart": "12.000000"}),
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="Peer registration is Linux-only")
def test_given_supervised_runner_when_bridge_registers_then_only_trusted_ancestor_pane_is_used(monkeypatch):
    package = ModuleType("ai_harness")
    registry = ModuleType("ai_harness.session_registry")

    class RecordRefused(ValueError):
        reason = "no-pane"

    seen = []
    panes = {"%12": os.getpid(), "%13": os.getpid()}

    def register(name, proof, **_):
        seen.append((name, proof.pane_id))
        if proof.pane_id is None:
            return
        ancestors = psutil.Process(proof.runner_pid).parents()
        if proof.pane_id != "%12" or panes[proof.pane_id] not in [p.pid for p in ancestors]:
            raise RecordRefused()
        assert ancestors[1].pid == panes[proof.pane_id]

    registry.PeerRegistrationProof = SimpleNamespace
    registry.RecordRefused = RecordRefused
    registry.register_peer = register
    monkeypatch.setitem(sys.modules, "ai_harness", package)
    monkeypatch.setitem(sys.modules, "ai_harness.session_registry", registry)
    monkeypatch.setattr(agy_session.config, "load_config", lambda **_: {"machine": {"host_id": "test-host"}})
    supervisor_code = (
        "import subprocess,sys; "
        "runner = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()']); "
        "print(runner.pid, flush=True); sys.exit(runner.wait())"
    )
    with spawn_owned(
        [sys.executable, "-c", supervisor_code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as supervisor:
        try:
            assert supervisor.stdout is not None
            assert select.select([supervisor.stdout], [], [], 5)[0]
            runner_pid = int(supervisor.stdout.readline())
            pin = {
                "name": "example",
                "runner_pid": runner_pid,
                "runner_proc_start": agy_control.identity(runner_pid)["procStart"],
                "boot_id": "test-boot",
                "generation": "test-generation",
            }
            peer = {"pid": 44, "procStart": "12.000000"}
            agy_confined_bridge._register_confined(dict(pin, pane_id=None), peer)
            agy_confined_bridge._register_confined(dict(pin, pane_id="%12"), peer)
            with pytest.raises(ValueError, match="no-pane"):
                agy_confined_bridge._register_confined(dict(pin, pane_id="%13"), peer)
            panes["%12"] = runner_pid
            with pytest.raises(ValueError, match="no-pane"):
                agy_confined_bridge._register_confined(dict(pin, pane_id="%12"), peer)
            assert seen == [("example", None), ("example", "%12"), ("example", "%13"), ("example", "%12")]
        finally:
            assert supervisor.stdin is not None
            supervisor.stdin.close()
            supervisor.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="Peer authentication uses Linux credentials")
def test_given_private_bridge_when_same_peer_confirms_twice_then_only_one_request_registers(
    bridge_tmp_path, monkeypatch
):
    tmp_path = bridge_tmp_path
    home = tmp_path / "home"
    home.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    package = tmp_path / "ai_harness"
    package.mkdir()
    (package / "__init__.py").touch()
    marker = tmp_path / "registered"
    (package / "session_registry.py").write_text(
        "from pathlib import Path\nfrom types import SimpleNamespace as PeerRegistrationProof\n"
        "class RecordRefused(ValueError): pass\n"
        "def register_peer(name, proof, *, machine, name_source):\n"
        "    assert proof.pane_id is None\n"
        f"    with Path({str(marker)!r}).open('x') as stream:\n"
        "        stream.write(str(proof.peer_pid))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    sessions = tmp_path / "state" / "ai-cli-utils" / "sessions"
    record = sessions / "example.agy.json"
    directory, reference = agy_confined_bridge.new_bridge(record)
    other, other_ref = agy_confined_bridge.new_bridge(record)
    for candidate in (directory, other):
        assert candidate.parent == sessions
        assert stat.S_IMODE(candidate.stat().st_mode) == 0o700
        assert candidate.stat().st_uid == os.geteuid()
    assert other != directory
    assert other_ref != reference

    child = agy_confined_bridge.start_confined(directory, reference)
    try:
        assert (directory / reference).is_socket()
        _, _, token = agy_session.prepare(
            record, worktree, "example", fresh=True, route="bare", client_version="1.5.14", home=home
        )
        assert child.stdin is not None
        pin = agy_confined_bridge.publish_pin(sessions / "peer-pins", "example", None, token, child.pid)
        pin_path = sessions / "peer-pins" / "example.agy.json"
        assert stat.S_IMODE(pin_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(pin_path.parent.stat().st_mode) == 0o700
        assert pin == json.loads(pin_path.read_text(encoding="utf-8"))
        assert pin["bridge"]["procStart"] == f"{psutil.Process(child.pid).create_time():.6f}"
        child.stdin.write(json.dumps((str(record), pin, token)).encode())
        child.stdin.close()

        event = {"hookEventName": "SessionStart", "conversationId": CONVERSATION, "cwd": str(worktree)}
        query = {"method": "confirm", "token": token, "event": event}
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            address = f"/proc/self/fd/{fd}/{reference}"
            assert request(address, query) == {"confirmed": False}
            assert not marker.exists()
            script = (
                "import json, os, sys\n"
                "from ai_cli.agy_control import request\n"
                "address = sys.argv[1]\n"
                "query = json.load(sys.stdin)\n"
                "assert request(address, dict(query, token='wrong')) == {'confirmed': False}\n"
                "assert request(address, dict(query, method='get')) == {'confirmed': False}\n"
                "assert request(address, query) == {'confirmed': True}\n"
                "try:\n"
                "    assert request(address, query) != {'confirmed': True}\n"
                "except (OSError, ValueError):\n"
                "    pass\n"
                "print(os.getpid())\n"
            )
            peer = subprocess.run(
                [sys.executable, "-c", script, address],
                input=json.dumps(query),
                text=True,
                capture_output=True,
                pass_fds=(fd,),
                timeout=10,
                check=True,
            )
        finally:
            os.close(fd)
        assert peer.stdout.strip() == marker.read_text(encoding="utf-8")
        assert child.wait(timeout=5) == 0
        assert not (directory / reference).exists()
    finally:
        agy_confined_bridge.stop_confined(child)
