"""A supervised `ai cx` session drives the notification publisher through its phases.

Design: docs/designs/codex-notification-publisher.md.

The session script's Codex dispatch runs for real under bash: the real
``python -m ai_cli.codex_session launch`` trampoline asks the publisher to begin, starts the
app-server and proves it, then execs the TUI; the real ``ai internal codex-publisher monitor``
runs beside it. A fake publisher executable answers each phase from a scenario file, and a fake
``codex`` plays both the app-server (it listens on the Unix socket it is given) and the TUI (it
stays up for a set time).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import posix_shell
import pytest
from process_ownership import spawn_owned
from process_wait import process_wait_seconds

from ai_cli.codex_session import HOOK_DECLARATION, UPDATE_CHECK_OFF
from ai_cli.session_launch.engine_command import _bare_engine_command
from ai_cli.session_script import _CODEX_PUBLISHER_END, _CODEX_PUBLISHER_START, get_engine_script

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the session script and Unix sockets are POSIX-only")

REPO = Path(__file__).resolve().parents[1]
NAME = "myproject-1"
SESSION = f"cx-{NAME}"
RECORD = "0b9e7d64-2f43-4c2a-9d64-1f1d6f0a5c11"
NOTICE = "Codex notifications are unavailable for this session"
PUBLISHER_ENV = "AI_CLI_CODEX_PUBLISHER"
ATTACHED_ENV = "AI_CLI_CODEX_ATTACHED"
TUI_THREAD = "11111111-2222-4333-8444-555555555555"
OTHER_THREAD = "66666666-7777-4888-8999-000000000000"
PHASE_TIMEOUT_MS = 10_000
"""Far above a cold start of the fake publisher on a loaded host, and below every sleep meant to outlast it."""
_OBSERVE_SECONDS = process_wait_seconds()
_REFRESH_WAIT_SECONDS = min(180.0, max(90.0, _OBSERVE_SECONDS * 3))
_LAUNCH_TIMEOUT_SECONDS = min(270.0, max(120.0, _OBSERVE_SECONDS * 4))

FAKE_PUBLISHER = r"""
import json, os, subprocess, sys, time

scenario_path, phase = sys.argv[1], sys.argv[2]
with open(scenario_path, encoding="utf-8") as handle:
    scenario = json.load(handle)
counts_path = scenario_path + ".counts"
try:
    with open(counts_path, encoding="utf-8") as handle:
        counts = json.load(handle)
except OSError:
    counts = {}
seen = counts.get(phase, 0)
counts[phase] = seen + 1
with open(counts_path, "w", encoding="utf-8") as handle:
    json.dump(counts, handle)
raw = sys.stdin.buffer.read()


def note(**fields):
    with open(scenario["log"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"t": time.time(), **fields}) + "\n")


def spawned_at():
    if sys.platform == "linux":
        with open("/proc/self/stat", encoding="utf-8") as handle:
            ticks_since_boot = int(handle.read().rsplit(")", 1)[1].split()[19])
        booted_at = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        return booted_at + ticks_since_boot / os.sysconf("SC_CLK_TCK")
    import psutil

    return psutil.Process().create_time()


note(phase=phase, request=json.loads(raw), size=len(raw), pid=os.getpid(), pgid=os.getpgrp(), spawned=spawned_at())
answers = scenario["phases"].get(phase, [{}])
answer = answers[min(seen, len(answers) - 1)]
if answer.get("grandchild"):
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    note(grandchild=grandchild.pid)
time.sleep(answer.get("sleep", 0))
code = answer.get("exit", 0)
if "stdout" in answer:
    sys.stdout.write(answer["stdout"])
else:
    sys.stdout.write(json.dumps({
        "schemaVersion": 1,
        "phase": phase,
        "status": answer.get("status", "accepted" if code == 0 else "unavailable"),
        "reason": answer.get("reason", "ok"),
        "possiblyPersisted": answer.get("possiblyPersisted", False),
        "recordId": answer.get("recordId"),
        "socketPath": answer.get("socketPath"),
    }))
note(exited=phase)
sys.exit(code)
"""

FAKE_CODEX = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path

HELPER_TIMEOUT_SECONDS = float(os.environ.get("FAKE_HELPER_TIMEOUT_SECONDS", "60"))
REFRESH_WAIT_SECONDS = float(os.environ.get("FAKE_REFRESH_WAIT_SECONDS", "90"))

def note(**fields):
    with open(os.environ["FAKE_CODEX_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"t": time.time(), **fields}) + "\n")

def hook(thread, source):
    record = Path(os.environ["AI_CLI_CODEX_SLOT_RECORD"])
    before = record.read_bytes()
    event = {"hook_event_name": "SessionStart", "session_id": thread, "source": source,
             "cwd": os.getcwd(), "transcript_path": None}
    done = subprocess.run([sys.executable, "-m", "ai_cli.main", "internal", "codex-session-confirm"],
                          input=json.dumps(event), text=True, capture_output=True,
                          timeout=HELPER_TIMEOUT_SECONDS)
    after = record.read_bytes()
    note(hook=thread, source=source, status=done.returncode, unchanged=before == after,
         confirmed=json.loads(after)["thread_id"])
    return done.returncode

def serve_thread_protocol(connection):
    for raw in connection:
        request = json.loads(raw)
        method = request["method"]
        params = request.get("params", {})
        if method == "initialize":
            result = {"userAgent": "fake-codex"}
        elif method == "initialized":
            continue
        elif method == "thread/loaded/list":
            threads = list(loaded)
            note(loaded_count=len(threads))
            result = {"data": threads, "nextCursor": None}
        elif method == "thread/start":
            thread = params["threadId"]
            loaded.add(thread)
            result = {"thread": {"id": thread}}
        elif method == "turn/start":
            result = {"hookStatus": hook(params["threadId"], "startup")}
        else:
            raise AssertionError(method)
        connection.send(json.dumps({"id": request["id"], "result": result}))

def rpc(connection, method, **params):
    connection.send(json.dumps({"id": 1, "method": method, "params": params}))
    return json.loads(connection.recv(timeout=HELPER_TIMEOUT_SECONDS))["result"]

def start_thread(connection, thread):
    rpc(connection, "initialize", clientInfo={"name": "test-client", "version": "1"})
    connection.send(json.dumps({"method": "initialized"}))
    rpc(connection, "thread/start", threadId=thread)

def wait_for_refresh(count=1, seconds=None):
    log = Path(os.environ["FAKE_CODEX_LOG"]).with_name("publisher.log")
    step_budget = REFRESH_WAIT_SECONDS if seconds is None else float(seconds)
    total_budget = min(240.0, max(step_budget, step_budget * max(1, count)))
    started = time.monotonic()
    deadline = started + step_budget
    last_lines = -1
    while True:
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        seen = text.count('"phase": "refresh"')
        if seen >= count:
            return
        now = time.monotonic()
        line_count = text.count("\n")
        if line_count > last_lines:
            last_lines = line_count
            deadline = min(started + total_budget, now + step_budget)
        if now >= deadline or now - started >= total_budget:
            elapsed = now - started
            raise TimeoutError(
                f"publisher did not reach {count} refresh(es) within {elapsed:.1f}s "
                f"(step_budget={step_budget:.1f}s, total_budget={total_budget:.1f}s, saw={seen})"
            )
        time.sleep(0.02)

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.169.0")
    sys.exit(0)
if args == ["--help"]:
    print("Options:\n  --no-daemon  run without the shared daemon")
    sys.exit(0)
env = {key: bool(os.environ.get(key)) for key in ("AI_CLI_CODEX_SLOT_RECORD", "AI_CLI_CODEX_LAUNCH_TOKEN")}
attached = "AI_CLI_CODEX_ATTACHED" in os.environ
if "app-server" in args:
    from websockets.sync.server import unix_serve

    listen = args[args.index("--listen") + 1]
    loaded = set()
    with unix_serve(serve_thread_protocol, path=listen.removeprefix("unix://")) as server:
        signal.signal(signal.SIGTERM, lambda *_: (note(engine_end=os.getpid()), os._exit(0)))
        note(engine=os.getpid(), argv=args, ppid=os.getppid(), env=env, attached=attached)
        server.serve_forever()
    sys.exit(0)
note(tui=args, pid=os.getpid(), env=env, keys=sorted(set(os.environ) - {"_"}), attached=attached)
scenario = os.environ.get("FAKE_THREAD_SCENARIO", "")
tui_id, second_id, resumed_id = json.loads(os.environ.get("FAKE_THREAD_IDS", "[null, null, null]"))
if "--remote" in args:
    from websockets.sync.client import unix_connect

    path = args[args.index("--remote") + 1].removeprefix("unix://")
    with unix_connect(path, close_timeout=1) as tui:
        if scenario != "empty":
            start_thread(tui, tui_id)
        if scenario in {"before", "after", "ambiguous"}:
            with unix_connect(path, close_timeout=1) as second:
                if scenario == "ambiguous":
                    start_thread(second, second_id)
                else:
                    wait_for_refresh()
                    start_thread(second, second_id)
                    turns = [(second, second_id), (tui, tui_id)]
                    for connection, thread in reversed(turns) if scenario == "after" else turns:
                        rpc(connection, "turn/start", threadId=thread)
        refreshes = {"one-refresh": 1, "two-refreshes": 2, "three-refreshes": 3, "nine-refreshes": 9}
        if scenario in refreshes:
            wait_for_refresh(refreshes[scenario])
        if scenario in {"exit-during-retry", "wrapper-exit-during-retry"}:
            wait_for_refresh(2)
            if scenario == "wrapper-exit-during-retry":
                wrapper = int(Path(os.environ["FAKE_CODEX_LOG"]).with_name("wrapper.pid").read_text())
                assert wrapper > 1 and wrapper == os.getppid()
                os.kill(wrapper, signal.SIGKILL)
        time.sleep(float(os.environ.get("FAKE_TUI_SECONDS", "0")))
elif "--no-daemon" in args and scenario == "switch":
    for thread, source in [(tui_id, "startup"), (second_id, "new"), (resumed_id, "resume")]:
        hook(thread, source)
else:
    time.sleep(float(os.environ.get("FAKE_TUI_SECONDS", "0")))
note(tui_end=True)
"""


@dataclass
class Launch:
    returncode: int
    stderr: str
    publisher: list[dict]
    codex: list[dict]
    wrapper_pid: int

    @property
    def phases(self) -> list[str]:
        return [entry["phase"] for entry in self.publisher if "phase" in entry]

    def requests(self, phase: str) -> list[dict]:
        return [entry["request"] for entry in self.publisher if entry.get("phase") == phase]

    def tuis(self) -> list[dict]:
        return [entry for entry in self.codex if "tui" in entry]

    def tui_args(self) -> list[list[str]]:
        return [entry["tui"] for entry in self.tuis()]

    def engines(self) -> list[dict]:
        return [entry for entry in self.codex if "engine" in entry]

    def notices(self) -> int:
        return self.stderr.count(NOTICE)


@pytest.fixture
def world(tmp_path):
    """A short socket directory (a Unix socket path is limited to about 100 bytes) and a fake bin."""
    short = Path(tempfile.mkdtemp(prefix="cxp-", dir="/tmp" if sys.platform != "win32" else None))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    codex = bin_dir / "codex"
    codex.write_text(f"#!{sys.executable}\n" + FAKE_CODEX, encoding="utf-8")
    codex.chmod(0o755)
    publisher = tmp_path / "fake_publisher.py"
    publisher.write_text(FAKE_PUBLISHER, encoding="utf-8")
    project = tmp_path / "myproject"
    project.mkdir()
    yield {"tmp": tmp_path, "short": short, "bin": bin_dir, "publisher": publisher, "project": project}
    shutil.rmtree(short, ignore_errors=True)


def _scenario(world, phases: dict) -> Path:
    scenario = world["tmp"] / "scenario.json"
    scenario.write_text(json.dumps({"log": str(world["tmp"] / "publisher.log"), "phases": phases}), encoding="utf-8")
    return scenario


def _socket(world) -> str:
    return str(world["short"] / "s")


def _accepted_begin(world) -> dict:
    return {"exit": 0, "recordId": RECORD, "socketPath": _socket(world)}


def _write_config(world, settings: dict | None) -> None:
    config_dir = world["tmp"] / "config" / "ai-cli-utils"
    config_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    if settings is not None:
        lines.append("[codex.publisher]")
        for key, value in settings.items():
            lines.append(f"{key} = {json.dumps(value)}")
    (config_dir / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _publisher_settings(world, phases: dict, **overrides) -> dict:
    scenario = _scenario(world, phases)
    return {
        "command": [sys.executable, str(world["publisher"]), str(scenario)],
        "timeout_ms": PHASE_TIMEOUT_MS,
        "refresh_seconds": 1,
        "enroll_window_seconds": 60,
    } | overrides


def _read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _world_config(world) -> dict:
    path = world["tmp"] / "config" / "ai-cli-utils" / "config.toml"
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _script(config: dict, engine: str = "cx") -> str:
    with patch("ai_cli.config.load_config", return_value=config):
        return get_engine_script(engine, NAME, f"{engine}-{NAME}", f"{engine}-myproject-", "myproject")


def _codex_thread_block(config: dict) -> str:
    return _script(config).split("# BEGIN CODEX THREAD", 1)[1].split("# END CODEX THREAD", 1)[0]


BASH_DROPS = ("OLDPWD",)
"""bash resets an inherited OLDPWD at startup, so a launch through it never passes one on."""
MACOS_BASH_ADDS = {"__CF_USER_TEXT_ENCODING": f"0x{os.getuid():X}:0x0:0x0"} if sys.platform == "darwin" else {}
"""macOS bash gives every command it runs this CoreFoundation variable when its parent had none."""


def _environment(world, generation: str, tui_seconds: float, tmux: tuple[str, str] | None, scenario: str = "") -> dict:
    tmp = world["tmp"]
    dropped = ("TMUX", "TMUX_PANE", PUBLISHER_ENV, *BASH_DROPS)
    env = MACOS_BASH_ADDS | {key: value for key, value in os.environ.items() if key not in dropped}
    env |= {
        "_": sys.executable,
        "PWD": str(world["project"]),
        "SHLVL": "1",
        "PATH": f"{world['bin']}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(REPO / "src"),
        "HOME": str(tmp / "home"),
        "XDG_CONFIG_HOME": str(tmp / "config"),
        "XDG_STATE_HOME": str(tmp / "state"),
        "CODEX_HOME": str(tmp / "codex-home"),
        "AI_CLI_RUN_GENERATION": generation,
        "AI_SESSION_NAME": NAME,
        "FAKE_CODEX_LOG": str(tmp / "codex.log"),
        "FAKE_TUI_SECONDS": str(tui_seconds),
        "FAKE_THREAD_IDS": json.dumps([TUI_THREAD, OTHER_THREAD, RECORD]),
        "FAKE_THREAD_SCENARIO": scenario,
        "FAKE_HELPER_TIMEOUT_SECONDS": str(max(60.0, _OBSERVE_SECONDS)),
        "FAKE_REFRESH_WAIT_SECONDS": str(_REFRESH_WAIT_SECONDS),
    }
    if tmux:
        env |= {"TMUX": tmux[0], "TMUX_PANE": tmux[1]}
    return env


def _reset_logs(world) -> None:
    (world["tmp"] / "codex.log").write_text("", encoding="utf-8")
    records = world["tmp"] / "state" / "ai-cli-utils" / "sessions"
    for record in records.glob(f"{SESSION}.codex.json*") if records.is_dir() else []:
        record.unlink()


def _launch(
    world,
    *,
    tui_seconds: float = 0.0,
    generation: str = "gen-1",
    tmux: tuple[str, str] | None = None,
    built_with: dict | None = None,
    scenario: str = "",
) -> Launch:
    tmp = world["tmp"]
    block = _codex_thread_block(_world_config(world) if built_with is None else built_with)
    _reset_logs(world)
    wrapper_file = tmp / "wrapper.pid"
    state_dir = tmp / "state" / "ai-cli-utils"
    harness = tmp / "dispatch.sh"
    harness.write_text(
        f"""
engine=cx
ai_name={shlex.quote(NAME)}
tmux_session={SESSION}
first_run=true
agent_direnv_initialized=true
_ai_state_dir={shlex.quote(str(state_dir))}
prompt_file={shlex.quote(str(tmp / "no-prompt"))}
_ai_launch_log=""
printf '%s' "$$" > {shlex.quote(str(wrapper_file))}
run_agent() {{ "$@"; agent_exit_code=$?; return 0; }}
_ai_emit() {{ printf '%s\\n' "$*" >&2; }}
ai() {{
  if [[ "$1 $2" == "internal codex-publisher" ]]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi
  return 0
}}
tmux() {{ :; }}
{block}
_run_codex
wait
""",
        encoding="utf-8",
    )
    done = subprocess.run(
        [posix_shell.require_bash(), str(harness)],
        capture_output=True,
        text=True,
        timeout=_LAUNCH_TIMEOUT_SECONDS,
        check=False,
        env=_environment(world, generation, tui_seconds, tmux, scenario),
        cwd=world["project"],
    )
    return Launch(
        done.returncode,
        done.stderr,
        _read_log(tmp / "publisher.log"),
        _read_log(tmp / "codex.log"),
        int(wrapper_file.read_text(encoding="utf-8")),
    )


def _launch_without_publisher_handoff(world) -> list[dict]:
    """Today's launch: the trampoline run with no publisher handoff in its environment."""
    tmp = world["tmp"]
    _reset_logs(world)
    record = tmp / "state" / "ai-cli-utils" / "sessions" / f"{SESSION}.codex.json"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "ai_cli.codex_session",
            "launch",
            str(record),
            str(world["project"]),
            SESSION,
            *TODAY_ROUTE,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=_environment(world, "gen-1", 0.0, None),
        cwd=world["project"],
    )
    return _read_log(tmp / "codex.log")


def _gone(pid: int, within: float = 5.0) -> bool:
    import psutil

    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


def _attached(world) -> list[str]:
    return [
        "-c",
        HOOK_DECLARATION,
        *UPDATE_CHECK_OFF,
        "--remote",
        f"unix://{_socket(world)}",
    ]


TODAY = [
    "-c",
    HOOK_DECLARATION,
    *UPDATE_CHECK_OFF,
    "--dangerously-bypass-approvals-and-sandbox",
    "--no-daemon",
]
TODAY_ROUTE = ("true", "local-tmux")


def _slot_binding(world) -> tuple[str, str | None, str | None]:
    record = world["tmp"] / "state" / "ai-cli-utils" / "sessions" / f"{SESSION}.codex.json"
    doc = json.loads(record.read_bytes())
    return doc["phase"], doc["thread_id"], doc["in_flight"].get("attached_thread_id")


@posix_only
@pytest.mark.parametrize("order", ["before", "after"])
def test_given_two_clients_when_they_run_first_turns_then_only_the_tui_confirms_the_slot(world, order):
    _write_config(world, _publisher_settings(world, {"begin": [_accepted_begin(world)]}))

    launch = _launch(world, scenario=order)

    hooks = [(entry["hook"], entry["status"], entry["unchanged"]) for entry in launch.codex if "hook" in entry]
    other, tui = (OTHER_THREAD, 1, True), (TUI_THREAD, 0, False)
    assert hooks == ([other, tui] if order == "before" else [tui, other]), launch.stderr
    assert _slot_binding(world) == ("confirmed", TUI_THREAD, TUI_THREAD)
    assert launch.engines()[0]["attached"] is True
    assert launch.tuis()[0]["attached"] is False


@posix_only
@pytest.mark.parametrize(("scenario", "loaded_count"), [("empty", 0), ("ambiguous", 2)])
def test_given_no_unique_loaded_thread_when_enrolling_then_the_slot_stays_unconfirmed(world, scenario, loaded_count):
    _write_config(world, _publisher_settings(world, {"begin": [_accepted_begin(world)]}))

    launch = _launch(world, scenario=scenario, tui_seconds=4)

    assert loaded_count in [entry["loaded_count"] for entry in launch.codex if "loaded_count" in entry]
    assert _slot_binding(world) == ("unconfirmed", None, None)


@posix_only
def test_given_a_no_daemon_tui_when_starting_new_or_resuming_then_each_thread_confirms_under_the_same_launch(world):
    launch = _launch(world, scenario="switch")

    assert launch.tui_args() == [TODAY]
    assert ATTACHED_ENV not in launch.tuis()[0]["keys"]
    hooks = [(entry["source"], entry["status"], entry["confirmed"]) for entry in launch.codex if "hook" in entry]
    assert hooks == [("startup", 0, TUI_THREAD), ("new", 0, OTHER_THREAD), ("resume", 0, RECORD)]
    assert _slot_binding(world) == ("confirmed", RECORD, None)


@posix_only
def test_given_a_fresh_start_whose_first_two_enrolls_see_no_thread_when_the_third_sees_one_then_it_enrolls_and_refreshes(
    world,
):
    pending = {"exit": 3, "status": "pending", "reason": "thread-not-loaded"}
    _write_config(
        world,
        _publisher_settings(
            world,
            {"begin": [_accepted_begin(world)], "enroll": [pending, pending, {"exit": 0}], "refresh": [{"exit": 0}]},
        ),
    )

    launch = _launch(world, scenario="one-refresh")

    assert launch.returncode == 0, launch.stderr
    phases = launch.phases
    assert phases[:5] == ["begin", "running", "enroll", "enroll", "enroll"], phases
    assert "refresh" in phases[5:] and phases[-1] == "finish" and phases.count("finish") == 1, phases
    assert set(phases[5:-1]) == {"refresh"}, phases
    project = str(world["project"].resolve())
    assert launch.requests("begin")[0] == {
        "schemaVersion": 1,
        "sessionName": NAME,
        "launcherRunGeneration": "gen-1",
        "wrapperPid": launch.wrapper_pid,
        "worktreeRoot": project,
        "cwd": project,
        "repoRoot": project,
        "tmuxSession": "",
        "paneId": "",
    }
    [engine] = launch.engines()
    [tui] = launch.tuis()
    assert engine["argv"] == [
        "-c",
        HOOK_DECLARATION,
        "-c",
        'approval_policy="never"',
        "-c",
        'sandbox_mode="danger-full-access"',
        "app-server",
        "--listen",
        f"unix://{_socket(world)}",
    ]
    assert engine["ppid"] == tui["pid"]
    assert engine["env"] == tui["env"] and all(engine["env"].values())
    assert launch.requests("running") == [{"schemaVersion": 1, "recordId": RECORD, "enginePid": engine["engine"]}]
    assert launch.requests("enroll")[0] == {"schemaVersion": 1, "recordId": RECORD, "enginePid": engine["engine"]}
    assert launch.requests("finish") == [{"schemaVersion": 1, "recordId": RECORD}]
    assert launch.tui_args() == [_attached(world)]
    assert launch.notices() == 0, launch.stderr
    assert _gone(engine["engine"])
    assert (world["short"] / "s").exists()


@posix_only
def test_given_no_thread_through_the_whole_enroll_window_when_it_expires_then_finish_runs_once_with_one_notice(world):
    pending = {"exit": 3, "status": "pending", "reason": "thread-not-loaded"}
    _write_config(
        world,
        _publisher_settings(world, {"begin": [_accepted_begin(world)], "enroll": [pending]}, enroll_window_seconds=3),
    )

    launch = _launch(world, tui_seconds=8)

    assert launch.returncode == 0, launch.stderr
    phases = launch.phases
    assert phases[:3] == ["begin", "running", "enroll"], phases
    assert "refresh" not in phases and phases.count("finish") == 1 and phases[-1] == "finish", phases
    finish_at = next(entry["t"] for entry in launch.publisher if entry.get("phase") == "finish")
    tui_end_at = next(entry["t"] for entry in launch.codex if "tui_end" in entry)
    assert finish_at < tui_end_at, "the window expiry, not the session end, must call finish"
    assert launch.notices() == 1, launch.stderr
    assert launch.tui_args() == [_attached(world)]


@posix_only
def test_given_an_enrolled_session_when_a_refresh_is_refused_then_refreshing_stops_and_finish_runs(world):
    _write_config(
        world,
        _publisher_settings(
            world,
            {
                "begin": [_accepted_begin(world)],
                "enroll": [{"exit": 0}],
                "refresh": [{"exit": 3, "status": "unavailable", "reason": "thread-changed"}],
            },
        ),
    )

    launch = _launch(world, tui_seconds=7)

    assert launch.returncode == 0, launch.stderr
    assert launch.phases == ["begin", "running", "enroll", "refresh", "finish"], launch.phases
    finish_at = next(entry["t"] for entry in launch.publisher if entry.get("phase") == "finish")
    tui_end_at = next(entry["t"] for entry in launch.codex if "tui_end" in entry)
    assert finish_at < tui_end_at
    assert launch.notices() == 1, launch.stderr


@pytest.mark.parametrize(
    ("refresh", "timeout", "lease", "expected"),
    [
        (60, 15000, 35, (10, 15000)),
        (86400, 600000, 35, (10, 600000)),
        (2, 500, 35, (2, 500)),
        (60, 15000, None, (60, 15000)),
    ],
)
def test_given_lease_configuration_when_settings_load_then_refresh_fits_lease(refresh, timeout, lease, expected):
    """The settings boundary protects the publisher's externally supplied lease contract."""
    from ai_cli import codex_publisher

    config = {"codex": {"publisher": {"command": ["publisher"], "refresh_seconds": refresh, "timeout_ms": timeout}}}
    if lease is not None:
        config["codex"]["publisher"]["lease_seconds"] = lease
    with patch("ai_cli.config.load_config", return_value=config):
        settings = codex_publisher.load_settings(report=True)
    assert settings is not None
    assert (settings.refresh_seconds, settings.timeout_ms) == expected


@pytest.mark.parametrize("lease", [True, 0, 2, 86401, "35"])
def test_given_invalid_lease_when_settings_load_then_notifications_are_disabled(lease):
    from ai_cli import codex_publisher

    config = {"codex": {"publisher": {"command": ["publisher"], "lease_seconds": lease}}}
    with patch("ai_cli.config.load_config", return_value=config):
        assert codex_publisher.load_settings(report=False) is None


def test_given_slot_probe_timeout_when_enrolling_then_it_fails_closed():
    from ai_cli import codex_publisher

    async def timed_out(*_args):
        raise TimeoutError("probe timed out")

    with patch.object(codex_publisher, "_loaded_thread", timed_out):
        assert not codex_publisher._enroll_slot({"socketPath": "/tmp/not-used"}, 1000)


@posix_only
def test_given_a_lease_when_enrollment_succeeds_then_refresh_occurs_without_an_extra_interval(world):
    _write_config(
        world, _publisher_settings(world, {"begin": [_accepted_begin(world)]}, refresh_seconds=10, lease_seconds=6)
    )
    launch = _launch(world, scenario="one-refresh")
    assert launch.returncode == 0, launch.stderr
    assert launch.phases[:4] == ["begin", "running", "enroll", "refresh"]


@posix_only
def test_given_a_lease_when_refresh_is_pending_then_the_monitor_retries(world):
    pending = {"exit": 3, "status": "pending", "reason": "thread-not-loaded"}
    _write_config(
        world,
        _publisher_settings(world, {"begin": [_accepted_begin(world)], "refresh": [pending, {}]}, lease_seconds=6),
    )
    launch = _launch(world, scenario="two-refreshes")
    assert launch.returncode == 0, launch.stderr
    assert launch.phases[:5] == ["begin", "running", "enroll", "refresh", "refresh"]
    assert launch.phases[-1] == "finish"


@posix_only
def test_given_short_lease_when_begin_is_slow_then_begin_keeps_its_configured_timeout(world):
    _write_config(
        world,
        _publisher_settings(world, {"begin": [_accepted_begin(world) | {"sleep": 1.5}]}, lease_seconds=3),
    )
    launch = _launch(world, scenario="one-refresh")
    assert launch.returncode == 0, launch.stderr
    assert launch.phases[:4] == ["begin", "running", "enroll", "refresh"]


@posix_only
def test_given_short_lease_when_refresh_hangs_then_it_times_out_and_retries(world):
    _write_config(
        world,
        _publisher_settings(world, {"begin": [_accepted_begin(world)], "refresh": [{"sleep": 3}, {}]}, lease_seconds=3),
    )
    launch = _launch(world, scenario="two-refreshes")
    assert launch.returncode == 0, launch.stderr
    entries = launch.publisher
    starts = [entry["spawned"] for entry in entries if entry.get("phase") == "refresh"]
    assert len(starts) >= 2
    assert 1.5 < starts[1] - starts[0] < 3


@posix_only
def test_given_a_lease_when_refresh_response_is_delayed_then_cadence_starts_at_request(world):
    _write_config(
        world,
        _publisher_settings(
            world,
            {"begin": [_accepted_begin(world)], "refresh": [{"sleep": 1.1}, {}]},
            refresh_seconds=10,
            lease_seconds=6,
        ),
    )
    launch = _launch(world, scenario="two-refreshes")
    assert launch.returncode == 0, launch.stderr
    starts = [entry["spawned"] for entry in launch.publisher if entry.get("phase") == "refresh"]
    assert len(starts) >= 2
    assert starts[1] - starts[0] < 2.9


@posix_only
@pytest.mark.parametrize(
    "failure",
    [
        {"sleep": 30},
        {"exit": 4, "reason": "partial-write"},
        {"exit": 3, "stdout": "unreadable\n"},
        {"status": []},
        {"exit": 2},
    ],
    ids=["timeout", "exit-4", "unreadable-exit-3", "invalid-status", "exit-2"],
)
def test_given_a_refresh_failure_when_the_publisher_recovers_then_the_lease_keeps_refreshing(world, failure):
    _write_config(
        world,
        _publisher_settings(world, {"begin": [_accepted_begin(world)], "refresh": [failure, {}]}),
    )

    launch = _launch(world, scenario="three-refreshes")

    assert launch.returncode == 0, launch.stderr
    assert launch.phases[:6] == ["begin", "running", "enroll", "refresh", "refresh", "refresh"], launch.phases
    assert launch.phases[-1] == "finish" and launch.phases.count("finish") == 1
    finish_at = next(entry["t"] for entry in launch.publisher if entry.get("phase") == "finish")
    tui_end_at = next(entry["t"] for entry in launch.codex if "tui_end" in entry)
    assert finish_at >= tui_end_at
    assert launch.notices() == 0, launch.stderr


@posix_only
def test_given_repeated_refresh_failures_when_refresh_recovers_then_the_monitor_resets_its_backoff(world):
    unloaded = {"exit": 3, "status": "pending", "reason": "thread-not-loaded"}
    busy = {"exit": 3, "status": "pending", "reason": "registry-busy"}
    unreadable = {"exit": 3, "stdout": "unreadable\n"}
    _write_config(
        world,
        _publisher_settings(
            world,
            {
                "begin": [_accepted_begin(world)],
                "refresh": [unloaded, busy, unreadable, unloaded, busy, {}, {}, unreadable, {}],
            },
            refresh_seconds=2,
        ),
    )

    launch = _launch(world, scenario="nine-refreshes")

    assert launch.returncode == 0, launch.stderr
    assert launch.phases[:12] == ["begin", "running", "enroll"] + ["refresh"] * 9, launch.phases
    assert launch.phases[-1] == "finish" and launch.phases.count("finish") == 1
    spawned = [entry["spawned"] for entry in launch.publisher if entry.get("phase") == "refresh"]
    exited = [entry["t"] for entry in launch.publisher if entry.get("exited") == "refresh"]
    for previous_exit, next_spawn, delay in zip(exited[:8], spawned[1:9], (1, 2, 4, 4, 4, 2, 2, 1), strict=True):
        assert delay - 0.1 <= next_spawn - previous_exit < delay + 0.9
    finish_at = next(entry["t"] for entry in launch.publisher if entry.get("phase") == "finish")
    tui_end_at = next(entry["t"] for entry in launch.codex if "tui_end" in entry)
    assert finish_at >= tui_end_at
    assert launch.notices() == 0, launch.stderr


@posix_only
@pytest.mark.parametrize(
    ("exit_code", "reason", "outcome"),
    [
        (3, "thread-not-loaded", "pending"),
        (3, "registry-busy", "pending"),
        (3, "unexpected", "uncertain"),
        (2, "registry-busy", "uncertain"),
    ],
)
def test_given_a_pending_refresh_reply_when_decoded_then_only_the_listed_exit_and_reasons_are_pending(
    world, exit_code, reason, outcome
):
    """Check the wire outcome because the monitor retries pending and uncertain replies identically."""
    from ai_cli import codex_publisher

    phases = {"refresh": [{"exit": exit_code, "status": "pending", "reason": reason}]}
    _write_config(world, _publisher_settings(world, {"begin": [_accepted_begin(world)], **phases}))
    launch = _launch(world, scenario="two-refreshes")
    assert launch.returncode == 0, launch.stderr
    assert launch.phases[:5] == ["begin", "running", "enroll", "refresh", "refresh"], launch.phases
    assert launch.phases[-1] == "finish" and launch.notices() == 0

    settings = codex_publisher.Settings(tuple(_world_config(world)["codex"]["publisher"]["command"]), 5000, 1, 60, "")
    result = codex_publisher.run_phase(settings, "refresh", launch.requests("refresh")[0])

    assert result.outcome == outcome


@posix_only
@pytest.mark.parametrize("scenario", ["exit-during-retry", "wrapper-exit-during-retry"])
def test_given_an_in_flight_refresh_retry_when_the_session_ends_then_the_monitor_stops_promptly(world, scenario):
    _write_config(
        world,
        _publisher_settings(
            world,
            {"begin": [_accepted_begin(world)], "refresh": [{"exit": 4, "reason": "registry-busy"}, {"sleep": 30}]},
            timeout_ms=15000,
        ),
    )

    launch = _launch(world, scenario=scenario)

    wrapper_exited = scenario == "wrapper-exit-during-retry"
    assert launch.returncode == (-signal.SIGKILL if wrapper_exited else 0), launch.stderr
    phases = ["begin", "running", "enroll", "refresh", "refresh"]
    assert launch.phases == (phases if wrapper_exited else [*phases, "finish"]), launch.phases
    retry = next(entry for entry in reversed(launch.publisher) if entry.get("phase") == "refresh")
    [engine_end_at] = [entry["t"] for entry in launch.codex if "engine_end" in entry]
    assert engine_end_at - retry["t"] < 5
    assert _gone(retry["pid"])
    assert _gone(launch.engines()[0]["engine"])
    assert launch.notices() == int(wrapper_exited), launch.stderr


@posix_only
def test_given_running_is_refused_when_launching_then_finish_runs_the_engine_stops_and_codex_launches_as_today(world):
    _write_config(
        world,
        _publisher_settings(
            world,
            {
                "begin": [_accepted_begin(world)],
                "running": [{"exit": 3, "status": "unavailable", "reason": "endpoint-unverified"}],
            },
        ),
    )

    launch = _launch(world)

    assert launch.returncode == 0, launch.stderr
    assert launch.phases == ["begin", "running", "finish"], launch.phases
    [engine] = launch.engines()
    assert _gone(engine["engine"])
    assert launch.tui_args() == [TODAY]
    assert launch.notices() == 1, launch.stderr


@posix_only
def test_given_begin_times_out_when_launching_then_its_process_group_is_killed_reconcile_runs_once_and_codex_still_launches(
    world,
):
    _write_config(
        world,
        _publisher_settings(world, {"begin": [{"sleep": 30, "grandchild": True}]}),
    )

    launch = _launch(world)

    assert launch.returncode == 0, launch.stderr
    assert launch.phases == ["begin", "reconcile"], launch.phases
    begin = next(entry for entry in launch.publisher if entry.get("phase") == "begin")
    assert begin["pgid"] == begin["pid"], "each phase child runs in its own process group"
    grandchild = next(entry["grandchild"] for entry in launch.publisher if "grandchild" in entry)
    assert _gone(begin["pid"]) and _gone(grandchild), "the whole group is killed"
    assert launch.requests("reconcile") == [
        {"schemaVersion": 1, "launcherRunGeneration": "gen-1", "wrapperPid": launch.wrapper_pid}
    ]
    assert launch.engines() == []
    assert launch.tui_args() == [TODAY]
    assert launch.notices() == 1, launch.stderr


@posix_only
@pytest.mark.parametrize("possibly_persisted", [False, True])
def test_given_begin_exits_4_when_the_agent_restarts_then_the_next_begin_can_attach(world, possibly_persisted):
    uncertain = {"exit": 4, "reason": "partial-write", "possiblyPersisted": possibly_persisted}
    _write_config(world, _publisher_settings(world, {"begin": [uncertain, _accepted_begin(world)]}))

    first = _launch(world, tui_seconds=2)
    restarted = _launch(world, scenario="one-refresh")

    assert first.returncode == restarted.returncode == 0
    assert first.phases == ["begin", "reconcile"]
    assert first.engines() == [] and first.tui_args() == [TODAY]
    assert first.notices() == 1
    assert restarted.phases[:6] == ["begin", "reconcile", "begin", "running", "enroll", "refresh"], restarted.phases
    assert restarted.phases[-1] == "finish"
    assert restarted.tui_args() == [_attached(world)]
    assert restarted.notices() == 0, restarted.stderr


@posix_only
def test_given_begin_refused_with_exit_3_when_launching_then_no_app_server_starts_and_codex_launches_as_today(world):
    _write_config(
        world,
        _publisher_settings(world, {"begin": [{"exit": 3, "status": "unavailable", "reason": "unsupported-host"}]}),
    )

    launch = _launch(world, tmux=("/tmp/tmux-1000/default,1,0", "%42"))

    assert launch.returncode == 0, launch.stderr
    assert launch.phases == ["begin"]
    assert launch.requests("begin")[0]["tmuxSession"] == SESSION
    assert launch.requests("begin")[0]["paneId"] == "%42"
    assert launch.engines() == []
    assert launch.tui_args() == [TODAY]
    assert launch.notices() == 1, launch.stderr


@posix_only
def test_given_begin_rejected_as_invalid_with_exit_2_when_launching_then_one_notice_names_a_launcher_defect(world):
    _write_config(
        world,
        _publisher_settings(world, {"begin": [{"exit": 2, "status": "unavailable", "reason": "invalid-request"}]}),
    )

    launch = _launch(world)

    assert launch.phases == ["begin"]
    assert launch.notices() == 1, launch.stderr
    assert "launcher defect" in launch.stderr
    assert launch.tui_args() == [TODAY]

    again = _launch(world)

    assert again.phases == ["begin"], "no further phase for a generation the publisher called invalid"
    assert again.notices() == 0


@posix_only
def test_given_begin_prints_unparsable_stdout_when_launching_then_it_is_handled_as_outcome_uncertain(world):
    _write_config(world, _publisher_settings(world, {"begin": [{"exit": 0, "stdout": "ok, record made\n"}]}))

    launch = _launch(world)

    assert launch.phases == ["begin", "reconcile"]
    assert launch.engines() == []
    assert launch.tui_args() == [TODAY]


@posix_only
@pytest.mark.parametrize("parent", ["a shell", "an exec that dropped the shell's variables"])
def test_given_no_publisher_command_configured_when_launching_then_no_phase_is_called_and_the_launch_is_unchanged(
    world, monkeypatch, parent
):
    """The baseline launch skips bash, so its environment must not depend on how pytest started.

    bash hands every command it runs ``_``, ``PWD`` and ``SHLVL``, but its ``exec`` builtin
    passes no ``_`` once the shell has run a command, so a pytest a push gate starts through
    ``exec`` has none. ``_environment`` gives both launches all three, and evens out the
    variables bash itself drops or adds.
    """
    for name, value in {"_": sys.executable, "PWD": str(world["project"]), "SHLVL": "1"}.items():
        if parent == "a shell":
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    _write_config(world, None)

    launch = _launch(world)
    today = _launch_without_publisher_handoff(world)

    assert launch.returncode == 0, launch.stderr
    assert launch.publisher == []
    assert launch.engines() == []
    assert launch.notices() == 0 and "publisher" not in launch.stderr
    [tui] = launch.tuis()
    [today_tui] = [entry for entry in today if "tui" in entry]
    assert tui["tui"] == today_tui["tui"] == TODAY
    assert tui["keys"] == today_tui["keys"] and PUBLISHER_ENV not in tui["keys"]
    assert not (world["tmp"] / "state" / "ai-cli-utils" / "codex-publisher").exists()


@posix_only
def test_given_an_invalid_timeout_when_launching_then_the_publisher_is_off_with_one_message_and_codex_starts(
    world, capsys
):
    _write_config(world, _publisher_settings(world, {"begin": [_accepted_begin(world)]}, timeout_ms=0))

    launch = _launch(world)

    assert launch.returncode == 0, launch.stderr
    assert launch.publisher == []
    assert launch.tui_args() == [TODAY]
    messages = capsys.readouterr().err + launch.stderr
    assert messages.count("timeout_ms") == 1, messages


@posix_only
def test_given_a_script_built_with_a_command_when_the_command_is_removed_before_launch_then_nothing_is_called(world):
    built_with = {"codex": {"publisher": _publisher_settings(world, {"begin": [_accepted_begin(world)]})}}
    _write_config(world, None)

    launch = _launch(world, built_with=built_with)

    assert launch.returncode == 0, launch.stderr
    assert launch.publisher == []
    assert launch.engines() == []
    [tui] = launch.tuis()
    assert tui["tui"] == TODAY and PUBLISHER_ENV not in tui["keys"]
    assert launch.notices() == 0 and "publisher" not in launch.stderr


@posix_only
def test_given_no_publisher_command_when_the_codex_script_is_built_then_it_has_no_publisher_line(world):
    command = {"codex": {"publisher": _publisher_settings(world, {})}}

    without, with_command = _script({}), _script(command)

    assert all(marker not in without for marker in ("internal codex-publisher", PUBLISHER_ENV, "_cx_monitor_pid"))
    assert "ai internal codex-publisher monitor" in with_command
    assert f"export {PUBLISHER_ENV}=" in with_command and f"unset {PUBLISHER_ENV}" in with_command
    assert with_command.replace(_CODEX_PUBLISHER_START, "").replace(_CODEX_PUBLISHER_END, "") == without


@pytest.mark.parametrize("engine", ["c", "g", "p"])
def test_given_a_publisher_command_when_another_engines_script_is_built_then_it_has_no_publisher_line(world, engine):
    command = {"codex": {"publisher": _publisher_settings(world, {})}}

    assert _script(command, engine) == _script({}, engine)


def test_given_windows_when_a_codex_script_would_be_built_with_a_command_then_the_publisher_is_left_out(
    world, monkeypatch
):
    from ai_cli.session_script import _codex_publisher_configured

    command = {"codex": {"publisher": _publisher_settings(world, {})}}
    host_is_windows = sys.platform == "win32"
    with patch("ai_cli.config.load_config", return_value=command):
        on_posix = _codex_publisher_configured()
        monkeypatch.setattr("ai_cli.session_script.sys.platform", "win32")
        on_windows = _codex_publisher_configured()

    assert on_posix is not host_is_windows
    assert on_windows is False


@pytest.fixture
def attach_env(world, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(world["tmp"] / "state"))
    monkeypatch.setenv("AI_CLI_RUN_GENERATION", "gen-1")
    monkeypatch.setenv("CODEX_HOME", str(world["tmp"] / "codex-home"))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(world["tmp"] / "codex.log"))
    monkeypatch.setenv("PATH", f"{world['bin']}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.chdir(world["project"])
    return world


def _attach(capsys, config: dict, ai_name: str = NAME) -> tuple[list[str] | None, str]:
    from ai_cli import codex_publisher

    with patch("ai_cli.config.load_config", return_value=config):
        attach = codex_publisher.attach(f"{os.getpid()}:launch-1", SESSION, ai_name, HOOK_DECLARATION)
    return attach, capsys.readouterr().err


def _phases(world) -> list[str]:
    return [entry["phase"] for entry in _read_log(world["tmp"] / "publisher.log") if "phase" in entry]


@pytest.mark.parametrize("value", [-5, True, 1.5, "15000", 10**9], ids=["negative", "bool", "float", "text", "huge"])
@posix_only
def test_given_an_invalid_timeout_value_when_beginning_then_no_phase_runs_and_one_message_says_why(
    attach_env, capsys, value
):
    settings = _publisher_settings(attach_env, {"begin": [_accepted_begin(attach_env)]}, timeout_ms=value)

    attach, err = _attach(capsys, {"codex": {"publisher": settings}})

    assert attach is None
    assert _phases(attach_env) == []
    assert err.count("timeout_ms") == 1, err


@posix_only
def test_given_a_request_over_the_stdin_bound_when_beginning_then_the_publisher_is_never_called(attach_env, capsys):
    settings = _publisher_settings(attach_env, {"begin": [_accepted_begin(attach_env)]})

    attach, err = _attach(capsys, {"codex": {"publisher": settings}}, ai_name="x" * 17000)

    assert attach is None
    assert _phases(attach_env) == []
    assert err.count(NOTICE) == 1, err


@posix_only
def test_given_a_request_just_under_the_stdin_bound_when_beginning_then_it_is_sent(attach_env, capsys):
    settings = _publisher_settings(attach_env, {"begin": [{"exit": 3, "status": "unavailable", "reason": "disabled"}]})

    _attach(capsys, {"codex": {"publisher": settings}}, ai_name="x" * 15000)

    [entry] = [entry for entry in _read_log(attach_env["tmp"] / "publisher.log") if "size" in entry]
    assert 15000 < entry["size"] <= 16384


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        '{"schemaVersion": 1}',
        '{"schemaVersion":1,"phase":"begin","status":"accepted","reason":"ok","possiblyPersisted":false,'
        '"recordId":"r","socketPath":"/tmp/s","extra":1}',
        '{"schemaVersion":1,"phase":"begin","status":"accepted","reason":"ok","possiblyPersisted":false,'
        '"recordId":"r","recordId":"r2","socketPath":"/tmp/s"}',
        '{"schemaVersion":1,"phase":"begin","status":"accepted","reason":"ok","possiblyPersisted":false,'
        '"recordId":"r","socketPath":"/tmp/s"} {}',
        '{"schemaVersion":true,"phase":"begin","status":"accepted","reason":"ok","possiblyPersisted":false,'
        '"recordId":"r","socketPath":"/tmp/s"}',
        '{"schemaVersion":1,"phase":"running","status":"accepted","reason":"ok","possiblyPersisted":false,'
        '"recordId":"r","socketPath":"/tmp/s"}',
    ],
    ids=["empty", "missing-keys", "unknown-key", "duplicate-key", "two-values", "bool-version", "wrong-phase"],
)
@posix_only
def test_given_a_response_that_does_not_match_the_fixed_keys_when_beginning_then_reconcile_runs(
    attach_env, capsys, stdout
):
    settings = _publisher_settings(attach_env, {"begin": [{"exit": 0, "stdout": stdout}]})

    attach, _err = _attach(capsys, {"codex": {"publisher": settings}})

    assert attach is None
    assert _phases(attach_env) == ["begin", "reconcile"]


def test_given_windows_when_beginning_then_no_phase_is_called(attach_env, capsys, monkeypatch):
    monkeypatch.setattr("ai_cli.codex_publisher.sys.platform", "win32")
    settings = _publisher_settings(attach_env, {"begin": [_accepted_begin(attach_env)]})

    attach, err = _attach(capsys, {"codex": {"publisher": settings}})

    assert attach is None and err == ""
    assert _phases(attach_env) == []


def test_given_a_publisher_configured_when_bare_launching_ai_cx_then_no_phase_is_called(attach_env):
    settings = _publisher_settings(attach_env, {"begin": [_accepted_begin(attach_env)]})

    with patch("ai_cli.config.load_config", return_value={"codex": {"publisher": settings}}):
        command = _bare_engine_command("cx", NAME, Path.cwd(), None, "gemini", "--no-sandbox", [])

    assert "--remote" not in command
    assert _phases(attach_env) == []


@pytest.mark.parametrize(
    "answer",
    [
        {"exit": 3, "status": "unavailable", "reason": "registry-busy", "possiblyPersisted": True},
        {"exit": 3, "status": "unavailable", "reason": "registry-busy", "recordId": RECORD},
    ],
    ids=["possibly-persisted", "record-known"],
)
@posix_only
def test_given_begin_refused_with_a_possible_effect_when_restarting_then_begin_waits_for_the_backoff(
    attach_env, capsys, answer
):
    settings = _publisher_settings(attach_env, {"begin": [answer]})
    config = {"codex": {"publisher": settings}}

    with patch("ai_cli.codex_publisher.time", wraps=time) as clock:
        clock.monotonic.return_value = 100
        first, first_notice = _attach(capsys, config)
        clock.monotonic.return_value = 100.5
        early, early_notice = _attach(capsys, config)
        assert _phases(attach_env) == ["begin", "reconcile"]
        clock.monotonic.return_value = 101
        later, later_notice = _attach(capsys, config)

    assert first is early is later is None
    assert _phases(attach_env) == ["begin", "reconcile", "begin", "reconcile"]
    assert first_notice.count(NOTICE) == 1
    assert not early_notice and not later_notice


@posix_only
def test_given_begin_refused_with_no_effect_when_the_agent_restarts_then_begin_is_tried_again(attach_env, capsys):
    settings = _publisher_settings(attach_env, {"begin": [{"exit": 3, "status": "unavailable", "reason": "disabled"}]})
    config = {"codex": {"publisher": settings}}

    _attach(capsys, config)
    _attach(capsys, config)

    assert _phases(attach_env) == ["begin", "begin"]


@posix_only
@pytest.mark.parametrize(
    ("answer", "reconcile"),
    [
        ({}, False),
        ({"reason": "unexpected"}, True),
        ({"reason": "thread-not-loaded"}, True),
        ({"exit": 2}, True),
        ({"possiblyPersisted": True}, True),
    ],
    ids=["contention", "unknown-reason", "wrong-phase-reason", "wrong-exit", "possible-write"],
)
def test_given_a_pending_begin_reply_when_restarting_then_backoff_applies_and_unknown_effects_reconcile(
    attach_env, capsys, answer, reconcile
):
    pending = {"exit": 3, "status": "pending", "reason": "registry-busy"} | answer
    config = {"codex": {"publisher": _publisher_settings(attach_env, {"begin": [pending]})}}
    attempt = ["begin", "reconcile"] if reconcile else ["begin"]

    with patch("ai_cli.codex_publisher.time", wraps=time) as clock:
        clock.monotonic.return_value = 100
        first, _ = _attach(capsys, config)
        assert _phases(attach_env) == attempt
        clock.monotonic.return_value = 100.5
        early, _ = _attach(capsys, config)
        assert _phases(attach_env) == attempt
        clock.monotonic.return_value = 101
        later, _ = _attach(capsys, config)

    assert first is early is later is None
    assert _phases(attach_env) == attempt * 2


@posix_only
def test_given_begin_accepted_with_a_record_id_that_is_not_a_uuid_when_beginning_then_reconcile_runs(
    attach_env, capsys
):
    answer = {"exit": 0, "recordId": "not-a-uuid", "socketPath": _socket(attach_env)}
    settings = _publisher_settings(attach_env, {"begin": [answer]})

    attach, _err = _attach(capsys, {"codex": {"publisher": settings}})

    assert attach is None
    assert _phases(attach_env) == ["begin", "reconcile"]


@posix_only
def test_given_the_session_shell_is_gone_when_the_monitor_sees_it_then_it_stops_the_engine_without_calling_finish(
    attach_env, capsys
):
    from ai_cli import codex_publisher

    settings = _publisher_settings(
        attach_env, {"begin": [_accepted_begin(attach_env)], "enroll": [{"exit": 3, "status": "pending"}]}
    )
    config = {"codex": {"publisher": settings}}
    attach, _err = _attach(capsys, config)
    assert attach == ["--remote", f"unix://{_socket(attach_env)}"]
    [engine] = [entry["engine"] for entry in _read_log(attach_env["tmp"] / "codex.log") if "engine" in entry]
    wrapper = spawn_owned([sys.executable, "-c", "import time; time.sleep(60)"])
    wrapper.kill()
    wrapper.wait()

    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with patch("ai_cli.config.load_config", return_value=config):
            code = codex_publisher.main(["monitor", SESSION, str(wrapper.pid), "launch-1"])
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        if not _gone(engine, within=10):
            os.kill(engine, 9)

    assert code == 0
    assert _phases(attach_env) == ["begin", "running"]
    assert capsys.readouterr().err.count(NOTICE) == 1


@posix_only
def test_given_short_enroll_window_when_thread_is_loaded_then_enrollment_is_attempted(world):
    _write_config(
        world,
        _publisher_settings(
            world,
            {"begin": [_accepted_begin(world)]},
            refresh_seconds=60,
            lease_seconds=35,
            enroll_window_seconds=1,
        ),
    )
    launch = _launch(world, tui_seconds=12)
    assert launch.returncode == 0, launch.stderr
    assert "enroll" in launch.phases, launch.phases
    assert "refresh" in launch.phases, launch.phases
