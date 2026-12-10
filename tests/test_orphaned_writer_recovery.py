"""Regression tests for orphaned slot-writer recovery and live-pane reattach."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import agy_session, codex_session, launch_logging, output
from ai_cli.process_probe import probe_for
from ai_cli.session_launch import launch as session_launch

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

CONV_1 = "11111111-2222-4333-8444-555555555555"
THREAD_1 = "22222222-3333-4444-8555-666666666666"
AGY_SLOT = "g-myproject-1"
CODEX_SLOT = "cx-myproject-1"


def _seed_agy_store(home: Path, worktree: Path, conv_id: str) -> None:
    store = home / ".gemini" / "antigravity-cli"
    store.mkdir(parents=True, exist_ok=True)
    (store / "antigravity-oauth-token").write_text("placeholder", encoding="utf-8")
    db = store / "conversation_summaries.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, workspace_uris TEXT NOT NULL, title TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO conversation_summaries (conversation_id, workspace_uris, title) VALUES (?, ?, ?)",
            (conv_id, json.dumps([str(worktree.resolve().as_uri())]), "session"),
        )
        conn.commit()
    finally:
        conn.close()
    conv_dir = store / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    (conv_dir / f"{conv_id}.db").write_bytes(b"")


def _seed_codex_store(home: Path, worktree: Path, thread_id: str) -> Path:
    rollouts = home / ".codex" / "sessions" / "2026" / "11" / "20"
    rollouts.mkdir(parents=True, exist_ok=True)
    rollout = rollouts / f"rollout-2026-11-20T00-00-00-{thread_id}.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": thread_id, "cwd": str(worktree.resolve())}}) + "\n",
        encoding="utf-8",
    )
    return rollout


def _write_agy_record(record: Path, worktree: Path, slot: str, writer: dict, *, route: str = "local-tmux") -> None:
    record.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": agy_session.SCHEMA_VERSION,
        "slot": slot,
        "cwd": str(worktree.resolve()),
        "phase": "confirmed",
        "conversation_id": CONV_1,
        "transcript_path": None,
        "result": "confirmed",
        "resumable": {"conversation_id": CONV_1, "transcript_path": None},
        "client_version": "1.5.14",
        "execution_mode": "interactive",
        "route": route,
        "in_flight": {
            "token": "fixture-token",
            "writer": writer,
            "launched_at": "2026-11-21T00:00:00+00:00",
            "client_version": "1.5.14",
            "route": route,
            "expected_conversation_id": CONV_1,
        },
    }
    record.write_text(json.dumps(doc), encoding="utf-8")


def _write_codex_record(
    record: Path, worktree: Path, slot: str, rollout: Path, writer: dict, *, route: str = "local-tmux"
) -> None:
    record.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": codex_session.SCHEMA_VERSION,
        "slot": slot,
        "cwd": str(worktree.resolve()),
        "phase": "confirmed",
        "thread_id": THREAD_1,
        "rollout_path": str(rollout),
        "client_version": "0.171.0",
        "execution_mode": "interactive",
        "route": route,
        "result": "confirmed",
        "resumable": {"thread_id": THREAD_1, "rollout_path": str(rollout)},
        "in_flight": {
            "token": "fixture-token",
            "writer": writer,
            "launched_at": "2026-11-21T00:00:00+00:00",
            "client_version": "0.171.0",
            "route": route,
        },
    }
    record.write_text(json.dumps(doc), encoding="utf-8")


def _writer_identity(pid: int) -> dict:
    identity = probe_for().capture_identity(pid)
    assert identity is not None
    return {"pid": pid, "backend": identity.backend, "start_time": identity.marker}


@contextlib.contextmanager
def _spawn_detached_orphan(*, ignore_sigterm: bool = False):
    """Spawn a real POSIX orphan process with no controlling terminal and no live tmux parent."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="orp-") as ready_dir:
        ready_file = Path(ready_dir) / "ready"
        child_code = (
            "import pathlib, signal, time\n"
            + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_sigterm else "")
            + f"pathlib.Path({str(ready_file)!r}).write_text('ok', encoding='utf-8')\n"
            + "time.sleep(120)\n"
        )
        spawner = (
            "import subprocess, sys\n"
            f"p = subprocess.Popen([sys.executable, '-c', {child_code!r}], "
            "start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(p.pid, flush=True)\n"
        )
        res = subprocess.run([sys.executable, "-c", spawner], capture_output=True, text=True, check=True, timeout=15)
        pid = int(res.stdout.strip())
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                proc = psutil.Process(pid)
                if ready_file.exists() and proc.terminal() is None and proc.ppid() != os.getpid():
                    break
            except psutil.Error:
                pass
            time.sleep(0.05)
        assert ready_file.exists(), "detached orphan child did not initialize in time"
        try:
            yield pid
        finally:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
            end = time.monotonic() + 3.0
            while psutil.pid_exists(pid) and time.monotonic() < end:
                time.sleep(0.05)


@contextlib.contextmanager
def _spawn_process_with_controlling_tty():
    """Spawn a real POSIX process attached to a real controlling pty."""
    import pty
    import select

    master_fd, slave_fd = pty.openpty()
    slave_name = os.ttyname(slave_fd)
    child_code = (
        "import fcntl, os, termios, time\n"
        "os.setsid()\n"
        f"fd = os.open({slave_name!r}, os.O_RDWR)\n"
        "fcntl.ioctl(fd, termios.TIOCSCTTY, 0)\n"
        "os.write(fd, b'ready\\n')\n"
        "time.sleep(120)\n"
    )
    spawner = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
    )
    try:
        res = subprocess.run(
            [sys.executable, "-c", spawner],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        pid = int(res.stdout.strip())
        buf = b""
        deadline = time.monotonic() + 10.0
        while b"ready" not in buf and time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            ready, _, _ = select.select([master_fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(master_fd, 64)
            if not chunk:
                break
            buf += chunk
        assert b"ready" in buf, f"pty child did not report ready: {buf!r}"
        os.close(slave_fd)
        slave_fd = -1
        from ai_cli.process_probe import TerminalStatus

        assert probe_for().controlling_terminal(pid).status is TerminalStatus.PRESENT
        try:
            yield pid
        finally:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
            end = time.monotonic() + 3.0
            while psutil.pid_exists(pid) and time.monotonic() < end:
                time.sleep(0.05)
    finally:
        if slave_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        with contextlib.suppress(OSError):
            os.close(master_fd)


@pytest.mark.skipif(os.name != "posix", reason="POSIX orphan process recovery test")
def test_given_orphaned_agy_writer_without_tty_or_tmux_when_prepare_called_then_retires_and_resumes(tmp_path, capsys):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    with _spawn_detached_orphan() as orphan_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(orphan_pid), route="paired-host-tmux")

        target, _, _ = agy_session.prepare(
            record, worktree, AGY_SLOT, fresh=False, route="paired-host-tmux", client_version="1.5.14", home=home
        )

        assert target == CONV_1
        assert probe_for().has_ended(orphan_pid)
        err = capsys.readouterr().err
        assert str(orphan_pid) in err
        assert AGY_SLOT in err
        assert "orphaned writer" in err.lower()


@pytest.mark.skipif(os.name != "posix", reason="POSIX orphan process recovery test")
def test_given_orphaned_codex_writer_without_tty_or_tmux_when_prepare_called_then_retires_and_resumes(
    tmp_path, monkeypatch, capsys
):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    rollout = _seed_codex_store(home, worktree, THREAD_1)
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    record = tmp_path / "state" / f"{CODEX_SLOT}.codex.json"

    with _spawn_detached_orphan() as orphan_pid:
        _write_codex_record(record, worktree, CODEX_SLOT, rollout, _writer_identity(orphan_pid), route="local-tmux")

        target, _, _, _ = codex_session.prepare(
            record, worktree, CODEX_SLOT, fresh=False, route="local-tmux", client_version="0.171.0"
        )

        assert target == THREAD_1
        assert probe_for().has_ended(orphan_pid)
        err = capsys.readouterr().err
        assert str(orphan_pid) in err
        assert CODEX_SLOT in err
        assert "orphaned writer" in err.lower()


@pytest.mark.skipif(os.name != "posix", reason="POSIX orphan process recovery test")
def test_given_sigterm_ignoring_orphaned_writer_when_prepare_called_then_escalates_to_sigkill_and_resumes(
    tmp_path, monkeypatch, capsys
):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    with _spawn_detached_orphan(ignore_sigterm=True) as orphan_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(orphan_pid), route="local-tmux")
        monkeypatch.setattr("ai_cli.slot_writer_recovery.DEFAULT_TERM_TIMEOUT_SECONDS", 0.3, raising=False)
        monkeypatch.setattr("ai_cli.slot_writer_recovery.DEFAULT_KILL_TIMEOUT_SECONDS", 2.0, raising=False)

        target, _, _ = agy_session.prepare(
            record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
        )

        assert target == CONV_1
        assert probe_for().has_ended(orphan_pid)
        err = capsys.readouterr().err
        assert "SIGKILL" in err
        assert str(orphan_pid) in err


@pytest.mark.skipif(os.name != "posix", reason="POSIX controlling-terminal guard test")
def test_given_live_writer_with_controlling_tty_when_prepare_called_then_refuses_without_killing(tmp_path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    psutil.Process(os.getpid()).terminal()
    with _spawn_process_with_controlling_tty() as tty_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(tty_pid), route="local-tmux")

        with pytest.raises(agy_session.IdentityError, match="slot collision refused"):
            agy_session.prepare(
                record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
            )

        assert not probe_for().has_ended(tty_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX non-tmux route guard test")
def test_given_bare_route_writer_without_tty_when_prepare_called_then_refuses_without_killing(tmp_path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    with _spawn_detached_orphan() as bare_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(bare_pid), route="bare")

        with pytest.raises(agy_session.IdentityError, match="slot collision refused"):
            agy_session.prepare(
                record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
            )

        assert not probe_for().has_ended(bare_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX tmux pane ownership guard test")
def test_given_live_writer_in_tmux_pane_when_prepare_called_then_refuses_naming_session_without_killing(
    tmp_path, monkeypatch
):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    with _spawn_detached_orphan() as live_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(live_pid), route="local-tmux")
        fake_list = subprocess.CompletedProcess(
            ["tmux", "list-panes", "-a"], 0, stdout=f"g-other-name\t{live_pid}\n", stderr=""
        )
        monkeypatch.setattr("ai_cli.slot_writer_recovery.discover_tmux_sockets", lambda: [None], raising=False)
        monkeypatch.setattr("ai_cli.slot_writer_recovery.subprocess.run", lambda *a, **k: fake_list, raising=False)

        with pytest.raises(agy_session.IdentityError, match="g-other-name"):
            agy_session.prepare(
                record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
            )

        assert not probe_for().has_ended(live_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX tmux fail-closed probe test")
def test_given_unreadable_tmux_probe_when_prepare_called_then_fails_closed_without_killing(tmp_path, monkeypatch):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    with _spawn_detached_orphan() as live_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(live_pid), route="local-tmux")
        failed = subprocess.CompletedProcess(["tmux", "list-panes", "-a"], 1, stdout="", stderr="protocol mismatch")
        monkeypatch.setattr("ai_cli.slot_writer_recovery.discover_tmux_sockets", lambda: [None], raising=False)
        monkeypatch.setattr("ai_cli.slot_writer_recovery.subprocess.run", lambda *a, **k: failed, raising=False)

        with pytest.raises(agy_session.IdentityError, match="slot collision refused"):
            agy_session.prepare(
                record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
            )

        assert not probe_for().has_ended(live_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX trampoline launch-log test")
def test_given_launch_log_env_when_agy_trampoline_retires_orphan_then_logs_to_terminal_and_launch_log(
    tmp_path, monkeypatch, capsys
):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    monkeypatch.setenv("HOME", str(home))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: state_dir)

    log = launch_logging.create_launch_log(AGY_SLOT)
    assert log.path is not None
    log.close()

    record = state_dir / "sessions" / f"{AGY_SLOT}.agy.json"
    with _spawn_detached_orphan() as orphan_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(orphan_pid), route="local-tmux")
        monkeypatch.setenv(launch_logging.LAUNCH_LOG_ENV, str(log.path))
        monkeypatch.setattr("ai_cli.agy_session._detect_version", lambda _exe: "1.5.14")

        rc = agy_session.main(["prepare", str(record), str(worktree), AGY_SLOT, "myproject-1", "false", "local-tmux"])

        assert rc == 0
        assert launch_logging.LAUNCH_LOG_ENV not in os.environ
        err = capsys.readouterr().err
        log_text = log.path.read_text(encoding="utf-8")
        assert str(orphan_pid) in err
        assert str(orphan_pid) in log_text
        assert "orphaned writer" in log_text.lower()


@pytest.mark.skipif(os.name != "posix", reason="POSIX launcher pre-check reattach test")
def test_given_writer_live_in_other_tmux_session_when_launching_then_reattaches_and_logs(tmp_path, monkeypatch, capsys):
    state_dir = tmp_path / "state"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    monkeypatch.chdir(worktree)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: state_dir)

    record = state_dir / "sessions" / f"{AGY_SLOT}.agy.json"
    log = launch_logging.create_launch_log(AGY_SLOT)
    assert log.path is not None
    previous_sink = output.attach_file_sink(log.write_line)
    attached: list[str] = []

    try:
        with _spawn_detached_orphan() as live_pid:
            _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(live_pid), route="local-tmux")
            monkeypatch.setattr("ai_cli.slot_writer_recovery.discover_tmux_sockets", lambda: [None])
            monkeypatch.setattr(
                "ai_cli.slot_writer_recovery.probe_tmux_panes",
                lambda _sock=None: ({live_pid: "g-renamed-slot"}, True),
            )

            import shutil as _shutil

            real_which = _shutil.which
            with (
                patch("ai_cli.main._direnv_setup.ensure_direnv", return_value=MagicMock(installed=True, detail="")),
                patch("ai_cli.session._resolve_is_remote", return_value=False),
                patch("ai_cli.session.cleanup_stale_sessions"),
                patch(
                    "ai_cli.main.shutil.which",
                    side_effect=lambda name, *a, **kw: "/usr/bin/agy" if name == "agy" else real_which(name, *a, **kw),
                ),
                patch(
                    "ai_cli.session_launch.identity._resolve_session_identity", return_value=(AGY_SLOT, "myproject-1")
                ),
                patch("ai_cli.session_launch.terminal._tmux_session_has_live_pane", return_value=False),
                patch("ai_cli.agy_session.subscription_refusal", return_value=None),
                patch("ai_cli.main._session_launch_state.reattach"),
                patch("ai_cli.session_launch.launch._track_launch"),
                patch("ai_cli.session_launch.claude_resume._resume_suspended_panes"),
                patch(
                    "ai_cli.session_launch.terminal._attach_terminal",
                    side_effect=lambda s: (attached.append(s), sys.exit(0)),
                ),
                patch("ai_cli.config.get_current_project_name", return_value="myproject"),
            ):
                with pytest.raises(SystemExit) as exc_info:
                    session_launch._do_session_launch(
                        engine="g",
                        name="1",
                        resume=False,
                        once=False,
                        bare=False,
                        notify=False,
                        sandbox=False,
                        no_worktree=True,
                        remote=False,
                        project="",
                        is_remote=False,
                        project_prefix_override="myproject",
                        extra_args=[],
                        config={"worktree": {"enabled": False}},
                    )
            assert exc_info.value.code == 0
            assert not probe_for().has_ended(live_pid)
    finally:
        output.attach_file_sink(previous_sink)
        log.close()

    assert attached == ["g-renamed-slot"]
    err = capsys.readouterr().err
    log_text = log.path.read_text(encoding="utf-8")
    assert "g-renamed-slot" in err
    assert "g-renamed-slot" in log_text
    assert "reattaching" in err.lower()
    assert "reattaching" in log_text.lower()


@pytest.mark.skipif(os.name != "posix", reason="POSIX socket discovery test")
def test_given_ai_cli_tmux_socket_dir_when_discovering_sockets_then_finds_default_and_ai_cli_sockets(monkeypatch):
    import socket as sock_mod
    import tempfile

    from ai_cli.slot_writer_recovery import discover_tmux_sockets

    with tempfile.TemporaryDirectory(prefix="ts-", dir="/tmp") as short_tmp:
        base = Path(short_tmp)
        sock_dir = base / f"tmux-{os.getuid()}"
        sock_dir.mkdir(parents=True)
        monkeypatch.setenv("TMUX_TMPDIR", str(base))
        monkeypatch.delenv("TMUX", raising=False)

        ai_sock = sock_dir / "ai-cli-custom"
        other_sock = sock_dir / "unrelated"
        plain_file = sock_dir / "ai-cli-not-a-socket"
        plain_file.write_text("x", encoding="utf-8")

        s1 = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
        s2 = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
        try:
            s1.bind(str(ai_sock))
            s2.bind(str(other_sock))
            found = discover_tmux_sockets()
        finally:
            s1.close()
            s2.close()

        assert found[0] is None
        assert str(ai_sock) in found
        assert str(other_sock) not in found
        assert str(plain_file) not in found


def test_given_procfs_stat_files_when_inspecting_tty_and_ancestors_then_parses_reliably(tmp_path):
    from ai_cli.process_probe import ProcfsProbe, TerminalStatus

    def write_stat(pid: int, comm: str, state: str, ppid: int, tty_nr: int, starttime: int = 1000) -> None:
        proc_dir = tmp_path / str(pid)
        proc_dir.mkdir(parents=True, exist_ok=True)
        rest = [state, str(ppid), "10", "10", str(tty_nr)] + ["0"] * 14 + [str(starttime)]
        (proc_dir / "stat").write_text(f"{pid} ({comm}) {' '.join(rest)}\n", encoding="utf-8")

    write_stat(300, "agy (worker)", "S", 200, 0)
    write_stat(200, "systemd", "S", 1, 0)
    write_stat(400, "agy", "S", 1, 34816)
    write_stat(500, "orphan-broken", "S", 999, 0)
    write_stat(600, "cycle-a", "S", 601, 0)
    write_stat(601, "cycle-b", "S", 600, 0)

    probe = ProcfsProbe(tmp_path)
    assert probe.controlling_terminal(300).status is TerminalStatus.NONE
    tty_400 = probe.controlling_terminal(400)
    assert tty_400.status is TerminalStatus.PRESENT
    assert tty_400.device == "tty_nr=34816"
    assert probe.controlling_terminal(999).status is TerminalStatus.UNKNOWN
    assert probe.ancestors(300) == ([200, 1], True)
    assert probe.ancestors(500) == ([999], False)
    assert probe.ancestors(600)[1] is False


@pytest.mark.skipif(os.name != "posix", reason="POSIX non-POSIX degradation test")
def test_given_non_posix_platform_when_writer_is_live_then_refuses_cleanly_without_signaling(tmp_path, monkeypatch):
    from ai_cli import slot_writer_recovery

    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    with _spawn_detached_orphan() as live_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(live_pid), route="local-tmux")
        monkeypatch.setattr(slot_writer_recovery, "_is_posix", lambda: False)

        with pytest.raises(agy_session.IdentityError, match="slot collision refused"):
            agy_session.prepare(
                record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
            )

        assert not probe_for().has_ended(live_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX unkillable orphan refusal test")
def test_given_orphan_that_survives_sigkill_when_prepare_called_then_refuses_with_manual_hint(tmp_path, monkeypatch):
    from ai_cli import slot_writer_recovery

    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"

    with _spawn_detached_orphan() as live_pid:
        _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(live_pid), route="local-tmux")
        monkeypatch.setattr(slot_writer_recovery, "DEFAULT_TERM_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(slot_writer_recovery, "DEFAULT_KILL_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(slot_writer_recovery.os, "kill", lambda _pid, _sig: None)

        with pytest.raises(agy_session.IdentityError, match="did not exit after SIGTERM/SIGKILL"):
            agy_session.prepare(
                record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
            )


@pytest.mark.skipif(os.name != "posix", reason="POSIX codex trampoline launch-log test")
def test_given_launch_log_env_when_codex_trampoline_refuses_collision_then_logs_to_terminal_and_launch_log(
    tmp_path, monkeypatch, capsys
):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    rollout = _seed_codex_store(home, worktree, THREAD_1)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: state_dir)

    log = launch_logging.create_launch_log(CODEX_SLOT)
    assert log.path is not None
    log.close()

    record = state_dir / "sessions" / f"{CODEX_SLOT}.codex.json"
    with _spawn_detached_orphan() as live_pid:
        _write_codex_record(record, worktree, CODEX_SLOT, rollout, _writer_identity(live_pid), route="bare")
        monkeypatch.setenv(launch_logging.LAUNCH_LOG_ENV, str(log.path))
        monkeypatch.setattr(
            "ai_cli.codex_session.subprocess.run",
            lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "codex-cli 0.171.0\n", ""),
        )

        rc = codex_session.main(["prepare", str(record), str(worktree), CODEX_SLOT, "false", "local-tmux"])

        assert rc == 1
        assert launch_logging.LAUNCH_LOG_ENV not in os.environ
        assert not probe_for().has_ended(live_pid)
        err = capsys.readouterr().err
        log_text = log.path.read_text(encoding="utf-8")
        assert "slot collision refused" in err
        assert "slot collision refused" in log_text
        assert str(live_pid) in log_text


@pytest.mark.real_tmux
@pytest.mark.skipif(os.name != "posix", reason="Real tmux server test requires POSIX")
def test_given_real_tmux_pane_hosting_writer_when_prepare_called_then_refuses_naming_real_session(
    tmp_path, monkeypatch
):
    import shutil
    import tempfile

    from process_ownership import watch_tmux_directory

    tmux = shutil.which("tmux")
    if tmux is None:
        pytest.skip("tmux not installed")

    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    _seed_agy_store(home, worktree, CONV_1)
    record = tmp_path / "state" / f"{AGY_SLOT}.agy.json"
    pid_file = tmp_path / "child.pid"
    session_name = "g-live-hosted-1"

    with tempfile.TemporaryDirectory(prefix="tm-", dir="/tmp") as short_tmp:
        sock_dir = Path(short_tmp) / f"tmux-{os.getuid()}"
        sock_dir.mkdir(parents=True)
        sock = sock_dir / "ai-cli-real"
        monkeypatch.setenv("TMUX_TMPDIR", short_tmp)
        monkeypatch.delenv("TMUX", raising=False)
        with watch_tmux_directory(sock_dir):
            try:
                started = subprocess.run(
                    [
                        tmux,
                        "-S",
                        str(sock),
                        "new-session",
                        "-d",
                        "-s",
                        session_name,
                        sys.executable,
                        "-c",
                        f"import os, pathlib, time; pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(120)",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                assert started.returncode == 0, started.stderr
                deadline = time.monotonic() + 5.0
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert pid_file.exists()
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                _write_agy_record(record, worktree, AGY_SLOT, _writer_identity(child_pid), route="local-tmux")

                with pytest.raises(agy_session.IdentityError, match=session_name):
                    agy_session.prepare(
                        record, worktree, AGY_SLOT, fresh=False, route="local-tmux", client_version="1.5.14", home=home
                    )

                assert not probe_for().has_ended(child_pid)
            finally:
                subprocess.run([tmux, "-S", str(sock), "kill-server"], capture_output=True, check=False, timeout=5)
