"""Tests for resumed idle Antigravity registration and adopted_from confirmation."""

from __future__ import annotations

import io
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from process_ownership import spawn_owned
from test_agy_control import FAKE_RUNNER
from test_agy_control import bridge_tmp_path as bridge_tmp_path
from test_agy_session import AI_NAME, CONV_1, SLOT, _mark_writer_dead, _seed_agy_home

from ai_cli import agy_control, agy_session
from ai_cli.session_launch import terminal as launch_terminal


@pytest.fixture(autouse=True)
def _restore_process_environ():
    with patch.dict(os.environ, {}, clear=False):
        yield


_REGISTRAR_SCRIPT = """\
import json, os, sys
from pathlib import Path
import psutil
from ai_cli.agy_control import contract, request

log, mode = Path(sys.argv[1]), sys.argv[2]
state_dir = Path(os.environ["XDG_STATE_HOME"]) / "ai-cli-utils" / "sessions"
publications = list(state_dir.glob(contract()["record_glob"]))
metadata = json.loads(publications[0].read_text(encoding="utf-8"))
snapshot = request(metadata["path"], {"method": "get"})
owner_pid = metadata["owner"]["pid"]
entry = {
    "argv": sys.argv[3:],
    "ancestors": [parent.pid for parent in psutil.Process().parents()],
    "owner_pid": owner_pid,
    "owner_cmdline": psutil.Process(owner_pid).cmdline(),
    "ai_tmux_session": os.environ.get("AI_TMUX_SESSION"),
    "ai_session_name": os.environ.get("AI_SESSION_NAME"),
    "tmux_pane": os.environ.get("TMUX_PANE"),
    "snapshot_phase": snapshot["phase"],
    "snapshot_conversation_id": (snapshot.get("binding") or {}).get("conversation_id"),
}
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(entry) + "\\n")
if mode == "fail":
    print("register refused: temporary-error")
    sys.exit(3)
"""


def _setup_idle_agy_env(root: Path, monkeypatch: pytest.MonkeyPatch, *, mode: str = "ok") -> tuple[Path, Path, Path]:
    home = root / "home"
    home.mkdir()
    _seed_agy_home(home, oauth=True)
    binary = root / "bin"
    binary.mkdir()
    client = binary / "agy"
    client.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '--version' in sys.argv:\n"
        "    print('antigravity 1.5.14'); sys.exit(0)\n"
        "print('started', flush=True)\n"
        "sys.stdin.readline()\n",
        encoding="utf-8",
    )
    client.chmod(0o755)
    launcher = binary / "agy-run"
    launcher.write_text(FAKE_RUNNER, encoding="utf-8")
    launcher.chmod(0o755)
    worktree = root / "worktree"
    worktree.mkdir()

    config_home = root / "config"
    config_file = config_home / "ai-cli-utils" / "config.toml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    registrar = root / "registrar.py"
    registrar.write_text(_REGISTRAR_SCRIPT, encoding="utf-8")
    log = root / "register-calls.jsonl"
    argv = [sys.executable, str(registrar), str(log), mode, "register", "--client", "{client}"]
    config_file.write_text(f"[session_register]\ncommand = {json.dumps(argv)}\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("TMUX_PANE", "%998")
    monkeypatch.setenv("PATH", str(binary) + os.pathsep + os.environ["PATH"])
    monkeypatch.delenv("AI_TMUX_SESSION", raising=False)
    return home, worktree, log


def _read_calls(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _prepare_resumed_record(home: Path, worktree: Path, record: Path, slot: str) -> None:
    cache = home / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({str(worktree.resolve()): CONV_1}), encoding="utf-8")
    conv_db = home / ".gemini" / "antigravity-cli" / "conversations" / f"{CONV_1}.db"
    conv_db.parent.mkdir(parents=True, exist_ok=True)
    conv_db.write_bytes(b"")
    agy_session.prepare(
        record,
        worktree,
        slot,
        fresh=False,
        route="local-tmux",
        client_version="1.5.14",
        adopt_conversation=(CONV_1, slot),
        home=home,
    )
    _mark_writer_dead(record)


def _launch_idle_slot(
    record: Path,
    worktree: Path,
    slot: str,
    *,
    fresh: bool,
    confined: bool = False,
) -> subprocess.Popen[str]:
    argv = [
        sys.executable,
        "-m",
        "ai_cli.agy_session",
        "launch",
        str(record),
        str(worktree),
        slot,
        "myproject-wt-1",
        "true" if fresh else "false",
        "local-tmux",
        "--command",
        "agy",
    ]
    if confined:
        argv.append("--confined")
    return spawn_owned(
        argv,
        cwd=worktree,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for_cleanup(directory: Path) -> None:
    deadline = time.monotonic() + 5
    while list(directory.glob(agy_control.contract()["record_glob"])) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not list(directory.glob(agy_control.contract()["record_glob"]))


@pytest.mark.skipif(os.name != "posix", reason="Live control bridge requires POSIX Unix-domain sockets")
def test_given_resumed_unconfined_agy_slot_when_launched_idle_then_control_bridge_registers_once_after_exec(
    bridge_tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, worktree, log = _setup_idle_agy_env(bridge_tmp_path, monkeypatch)
    directory = home / "state" / "ai-cli-utils" / "sessions"
    record = directory / "resumed-slot.agy.json"
    _prepare_resumed_record(home, worktree, record, "resumed-slot")

    process = _launch_idle_slot(record, worktree, "resumed-slot", fresh=False)
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "started"

        deadline = time.monotonic() + 5
        while not _read_calls(log) and time.monotonic() < deadline:
            time.sleep(0.05)
        calls = _read_calls(log)
        assert len(calls) == 1
        call = calls[0]
        assert call["argv"] == ["register", "--client", "agy"]
        assert process.pid in call["ancestors"]
        assert call["owner_pid"] == process.pid
        assert "ai_cli.agy_session" not in call["owner_cmdline"]
        assert "--conversation" in call["owner_cmdline"]
        assert CONV_1 in call["owner_cmdline"]
        assert call["ai_tmux_session"] == "resumed-slot"
        assert call["ai_session_name"] == "myproject-wt-1"
        assert call["tmux_pane"] == "%998"
        assert call["snapshot_phase"] == "waiting"
        assert call["snapshot_conversation_id"] == CONV_1

        time.sleep(0.3)
        assert len(_read_calls(log)) == 1
    finally:
        if process.poll() is None:
            process.communicate("exit\n", timeout=10)
        _wait_for_cleanup(directory)


@pytest.mark.skipif(os.name != "posix", reason="Live control bridge requires POSIX Unix-domain sockets")
def test_given_fresh_unconfined_agy_slot_when_launched_idle_then_control_bridge_does_not_register_before_session_start(
    bridge_tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, worktree, log = _setup_idle_agy_env(bridge_tmp_path, monkeypatch)
    directory = home / "state" / "ai-cli-utils" / "sessions"
    record = directory / "fresh-slot.agy.json"

    process = _launch_idle_slot(record, worktree, "fresh-slot", fresh=True)
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "started"

        time.sleep(0.35)
        assert _read_calls(log) == []
        publications = list(directory.glob(agy_control.contract()["record_glob"]))
        assert len(publications) == 1
        metadata = json.loads(publications[0].read_text(encoding="utf-8"))
        snapshot = agy_control.request(metadata["path"], {"method": "get"})
        assert snapshot["phase"] == "unconfirmed"
    finally:
        if process.poll() is None:
            process.communicate("exit\n", timeout=10)
        _wait_for_cleanup(directory)


@pytest.mark.skipif(os.name != "posix", reason="Live control bridge requires POSIX Unix-domain sockets")
def test_given_resumed_unconfined_agy_slot_when_registrar_fails_then_control_bridge_stays_live(
    bridge_tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, worktree, log = _setup_idle_agy_env(bridge_tmp_path, monkeypatch, mode="fail")
    directory = home / "state" / "ai-cli-utils" / "sessions"
    record = directory / "resumed-fail.agy.json"
    _prepare_resumed_record(home, worktree, record, "resumed-fail")

    process = _launch_idle_slot(record, worktree, "resumed-fail", fresh=False)
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "started"

        deadline = time.monotonic() + 5
        while not _read_calls(log) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(_read_calls(log)) == 1
        publications = list(directory.glob(agy_control.contract()["record_glob"]))
        assert len(publications) == 1
        metadata = json.loads(publications[0].read_text(encoding="utf-8"))
        snapshot = agy_control.request(metadata["path"], {"method": "get"})
        assert snapshot["phase"] == "waiting"
        assert snapshot["binding"]["conversation_id"] == CONV_1
    finally:
        if process.poll() is None:
            process.communicate("exit\n", timeout=10)
        _wait_for_cleanup(directory)


@pytest.mark.skipif(sys.platform != "linux", reason="Confined Antigravity launch requires Linux")
def test_given_resumed_confined_agy_slot_when_launched_idle_then_control_bridge_skips_session_register(
    bridge_tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, worktree, log = _setup_idle_agy_env(bridge_tmp_path, monkeypatch)
    directory = home / "state" / "ai-cli-utils" / "sessions"
    record = directory / "resumed-confined.agy.json"
    _prepare_resumed_record(home, worktree, record, "resumed-confined")

    process = _launch_idle_slot(record, worktree, "resumed-confined", fresh=False, confined=True)
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "started"

        time.sleep(0.35)
        assert _read_calls(log) == []
        publications = list(directory.glob(agy_control.contract()["record_glob"]))
        assert len(publications) == 1
        metadata = json.loads(publications[0].read_text(encoding="utf-8"))
        snapshot = agy_control.request(metadata["path"], {"method": "get"})
        assert snapshot["phase"] == "waiting"
        assert snapshot["binding"]["conversation_id"] == CONV_1
    finally:
        if process.poll() is None:
            process.communicate("exit\n", timeout=10)
        _wait_for_cleanup(directory)


def test_given_owner_cmdline_states_when_checked_then_only_post_exec_triggers_registration(
    monkeypatch: pytest.MonkeyPatch,
):
    initial = ("/usr/bin/python3", "-m", "ai_cli.agy_session", "launch", "/tmp/slot.agy.json")
    monkeypatch.setattr(agy_control, "_cmdline", lambda _pid: initial)
    assert agy_control._owner_execed(1234, initial) is False

    monkeypatch.setattr(agy_control, "_cmdline", lambda _pid: ())
    assert agy_control._owner_execed(1234, initial) is False

    monkeypatch.setattr(agy_control, "_cmdline", lambda _pid: None)
    assert agy_control._owner_execed(1234, initial) is False

    monkeypatch.setattr(agy_control, "_cmdline", lambda _pid: ("agy", "--conversation", CONV_1))
    assert agy_control._owner_execed(1234, initial) is True

    monkeypatch.setattr("ai_cli.session_register.register", lambda _client: (_ for _ in ()).throw(RuntimeError("boom")))
    agy_control._register_resumed_session()


def test_given_resumed_unconfined_launch_when_main_starts_control_then_ai_tmux_session_is_set_before_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_home(home, oauth=True, db_rows=[(CONV_1, [str(worktree)], "slot-1")], conv_files=[CONV_1])
    record = tmp_path / "state" / f"{SLOT}.agy.json"
    agy_session.prepare(
        record,
        worktree,
        SLOT,
        fresh=False,
        route="local-tmux",
        client_version="1.5.14",
        adopt_conversation=(CONV_1, SLOT),
        home=home,
    )
    _mark_writer_dead(record)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TMUX_PANE", "%12")
    monkeypatch.delenv("AI_TMUX_SESSION", raising=False)
    monkeypatch.setattr(agy_session.config, "load_config", lambda **_kw: {"agy": {"command": "myagy"}})

    seen_at_start: dict[str, str | None] = {}

    def fake_start(_record: Path) -> bool:
        seen_at_start["AI_TMUX_SESSION"] = os.environ.get("AI_TMUX_SESSION")
        seen_at_start["AI_SESSION_NAME"] = os.environ.get("AI_SESSION_NAME")
        seen_at_start["SLOT_RECORD_ENV"] = os.environ.get(agy_session.SLOT_RECORD_ENV)
        return True

    def fake_exec(_file: str, _args: list[str], **_kwargs) -> None:
        raise SystemExit(0)

    monkeypatch.setattr(agy_session.agy_control, "start", fake_start)
    launch = agy_session.launch_command("myagy", record, worktree, SLOT, AI_NAME, fresh=False, route="local-tmux")[3:]
    with (
        patch.object(agy_session, "_detect_version", return_value="1.5.14"),
        patch.object(launch_terminal, "_exec_handoff", side_effect=fake_exec),
        pytest.raises(SystemExit) as exc_info,
    ):
        agy_session.main(launch)
    assert exc_info.value.code == 0
    assert seen_at_start["AI_TMUX_SESSION"] == SLOT
    assert seen_at_start["AI_SESSION_NAME"] == AI_NAME
    assert seen_at_start["SLOT_RECORD_ENV"] == str(record.resolve())


def test_given_adopted_agy_slot_when_confirm_receives_adopted_from_cwd_then_confirms_and_registers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    source = tmp_path / "original"
    source.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_home(home, db_rows=[(CONV_1, [str(source)], "adopted")], conv_files=[CONV_1])
    record = tmp_path / "state" / f"{SLOT}.agy.json"
    _, _, token = agy_session.prepare(
        record,
        worktree,
        SLOT,
        fresh=False,
        route="local-tmux",
        client_version="1.5.14",
        adopt_conversation=(CONV_1, SLOT),
        adopted_from=source,
        home=home,
    )

    monkeypatch.setenv(agy_session.SLOT_RECORD_ENV, str(record))
    monkeypatch.setenv(agy_session.LAUNCH_TOKEN_ENV, token)
    registered: list[str] = []
    monkeypatch.setattr("ai_cli.session_register.register", lambda client: registered.append(client))

    event = {
        "hookEventName": "PreInvocation",
        "invocationNum": 0,
        "conversationId": CONV_1,
        "cwd": str(source),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    assert agy_session.confirm_from_environment([]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "{}"
    assert captured.err == ""
    assert registered == ["agy"]
    saved = json.loads(record.read_text(encoding="utf-8"))
    assert saved["in_flight"]["confirmed"] is True
    assert saved["adopted_from"] == str(source.resolve())

    _mark_writer_dead(record)
    _, _, confined_token = agy_session.prepare(
        record, worktree, SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
    )
    agy_session.confirm(
        record,
        confined_token,
        {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": CONV_1,
            "cwd": str(source.resolve()),
        },
        confined=True,
    )

    _mark_writer_dead(record)
    _, _, worktree_token = agy_session.prepare(
        record, worktree, SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
    )
    agy_session.confirm(
        record,
        worktree_token,
        {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": CONV_1,
            "cwd": str(worktree),
        },
    )


def test_given_adopted_agy_slot_when_confirm_receives_unrelated_cwd_then_refuses_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    source = tmp_path / "original"
    source.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    home = tmp_path / "home"
    _seed_agy_home(home, db_rows=[(CONV_1, [str(source)], "adopted")], conv_files=[CONV_1])
    record = tmp_path / "state" / f"{SLOT}.agy.json"
    _, _, token = agy_session.prepare(
        record,
        worktree,
        SLOT,
        fresh=False,
        route="local-tmux",
        client_version="1.5.14",
        adopt_conversation=(CONV_1, SLOT),
        adopted_from=source,
        home=home,
    )

    event = {
        "hookEventName": "PreInvocation",
        "invocationNum": 0,
        "conversationId": CONV_1,
        "cwd": str(unrelated),
    }
    with pytest.raises(agy_session.IdentityError, match="incompatible"):
        agy_session.confirm(record, token, event)

    monkeypatch.setenv(agy_session.SLOT_RECORD_ENV, str(record))
    monkeypatch.setenv(agy_session.LAUNCH_TOKEN_ENV, token)
    registered: list[str] = []
    monkeypatch.setattr("ai_cli.session_register.register", lambda client: registered.append(client))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    assert agy_session.confirm_from_environment([]) == 1
    assert registered == []
    assert "launch confirmation refused" in capsys.readouterr().err


def test_given_non_adopted_agy_slot_when_confirm_receives_different_cwd_then_refuses_fail_closed(tmp_path: Path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    home = tmp_path / "home"
    _seed_agy_home(home)
    record = tmp_path / "state" / f"{SLOT}.agy.json"
    _, _, token = agy_session.prepare(
        record, worktree, SLOT, fresh=True, route="local-tmux", client_version="1.5.14", home=home
    )
    event = {
        "hookEventName": "SessionStart",
        "conversationId": CONV_1,
        "cwd": str(other),
    }
    with pytest.raises(agy_session.IdentityError, match="incompatible"):
        agy_session.confirm(record, token, event)
