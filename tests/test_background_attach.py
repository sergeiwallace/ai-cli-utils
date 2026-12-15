"""Relaunch attaches to the live background session, not a stale resume.

Every test drives ``ai internal resolve-background-target`` through its real entry
point. ``claude agents --json`` and ``tmux capture-pane`` are answered by a stand-in
for ``subprocess.run`` (the suite forbids spawning a real ``claude``); the resolver
command is a real script, run as a subprocess exactly as the supervisor runs it.
"""

import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import posix_shell
import psutil
import pytest
from process_ownership import exited_pid, owned_process, spawn_owned

from ai_cli import background_attach, session_restart
from ai_cli.internal_dispatch import handle_internal
from ai_cli.session_script import get_engine_script

# The fake executables are POSIX shell scripts, and the supervisor that calls the
# command only runs under tmux, which Windows does not provide.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="tmux and sh are POSIX-only")

# What an idle attached pane shows: Claude's prompt line between two rules.
COMPOSER = "some output\n" + "─" * 40 + "\n❯ \n" + "─" * 40 + "\n  ? for shortcuts\n"
LIVE_ID = "aaaa1111"
OTHER_ID = "bbbb2222"
THIRD_ID = "cccc3333"
SESSION = "myproject-1"
_TEST_IDENTITY_KEYS = (
    "CLAUDE_CODE_TASK_LIST_ID",
    "BEADS_ACTOR",
    "BD_ACTOR",
    "AI_HARNESS_SESSION_ID",
    "AI_TMUX_SESSION",
    "CC_TMUX_SESSION",
    "CLAUDE_CODE_SESSION_ID",
    "AI_HOST",
)


@pytest.fixture
def claude_environment_recorder(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    calls = tmp_path / "calls.jsonl"
    config_dir = tmp_path / "claude-config"
    for key in _TEST_IDENTITY_KEYS:
        monkeypatch.setenv(key, "test-identity-leak")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    claude.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"with Path({str(calls)!r}).open('a', encoding='utf-8') as log:\n"
        f"    keys = [key for key in {_TEST_IDENTITY_KEYS!r} if key in os.environ]\n"
        "    log.write(json.dumps([sys.argv[1:], keys, os.environ.get('CLAUDE_CONFIG_DIR')]) + '\\n')\n"
        "print('[]')\n",
        encoding="utf-8",
    )
    claude.chmod(0o755)
    return claude, calls, config_dir


@pytest.mark.parametrize("operation", ["list", "stop", "restart-probe"])
def test_given_session_identity_when_calling_daemon_client_then_child_has_no_identity(
    operation, monkeypatch, claude_environment_recorder
):
    claude, calls, config_dir = claude_environment_recorder

    def run(argv, **kwargs):
        assert argv[0] == "claude"
        child = spawn_owned(
            [sys.executable, str(claude), *argv[1:]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=kwargs.get("env"),
        )
        stdout, stderr = child.communicate(timeout=10)
        return subprocess.CompletedProcess(argv, child.returncode, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", run)
    if operation == "list":
        assert background_attach.list_live_background_sessions() == []
    elif operation == "stop":
        assert background_attach.stop_background_session(LIVE_ID)
    else:
        assert json.loads(session_restart._run(["claude", "agents", "--json"])) == []

    expected = ["stop", LIVE_ID] if operation == "stop" else ["agents", "--json"]
    assert json.loads(calls.read_text(encoding="utf-8")) == [expected, [], str(config_dir)]
    assert all(os.environ.get(key) == "test-identity-leak" for key in _TEST_IDENTITY_KEYS)


def test_given_session_identity_when_attaching_then_client_has_no_identity(tmp_path, claude_environment_recorder):
    _claude, calls, config_dir = claude_environment_recorder
    script = get_engine_script("c", SESSION, f"c-{SESSION}", "c-myproject-", "myproject")
    start = script.index("    run_agent() {")
    end = script.index("    first_run=true", start)
    harness = tmp_path / "attach.sh"
    harness.write_text(
        script[start:end]
        + "\nagent_direnv_initialized=true\n"
        + "_reset_agent_terminal() { :; }\n"
        + f"bg_target={LIVE_ID}\n"
        + next(line for line in script.splitlines() if line.strip() == 'run_agent claude attach "$bg_target"')
        + '\nexit "$agent_exit_code"\n',
        encoding="utf-8",
    )
    child = spawn_owned(
        [posix_shell.require_bash(), str(harness)], cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL
    )
    assert child.wait(timeout=60) == 0
    assert json.loads(calls.read_text(encoding="utf-8")) == [["attach", LIVE_ID], [], str(config_dir)]


def _script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _row(kind: str, row_id: str | None, cwd: Path, name: str = SESSION, status: str | None = None) -> dict:
    row = {"kind": kind, "name": name, "cwd": str(cwd), "state": "blocked"}
    if row_id is not None:
        row["id"] = row_id
    if status is not None:
        row["status"] = status
    return row


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def fake_tools(monkeypatch: pytest.MonkeyPatch):
    """Stand in for the two system boundaries, ``claude agents --json`` and ``tmux capture-pane``.

    The suite forbids spawning a real ``claude``, so those two commands are answered here.
    Everything else, notably the resolver command under test, runs as a real subprocess.
    Returns a function that sets the agents list; if it is never called, ``claude`` exits 1.
    """
    state: dict = {"rows": None, "tmux": [], "pane": COMPOSER, "stopped": [], "stop_status": 0}
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        program = Path(str(command[0])).name
        if program == "claude" and list(command[1:]) == ["agents", "--json"]:
            rows = state["rows"]() if callable(state["rows"]) else state["rows"]
            if rows is None:
                return subprocess.CompletedProcess(command, 1, "", "no agents list")
            if isinstance(rows, str):  # Claude Code's own refusal text, verbatim
                return subprocess.CompletedProcess(command, 1, "", rows)
            return subprocess.CompletedProcess(command, 0, json.dumps(rows), "")
        if program == "claude" and command[1] == "stop":
            state["stopped"].append(command[2])
            return subprocess.CompletedProcess(command, state["stop_status"], "", "")
        if program == "tmux" and command[1] in ("load-buffer", "paste-buffer", "send-keys"):
            text = Path(command[-1]).read_text(encoding="utf-8") if command[1] == "load-buffer" else ""
            state["tmux"].append((command[1], text))
            return subprocess.CompletedProcess(command, 0, "", "")
        if program == "tmux" and command[1] == "capture-pane":
            # Scrollback is requested with `-S -`; the visible screen alone lacks the older lines.
            text = "scrollback line\nbackgrounded - b85c864a\n" if "-S" in command else state["pane"]
            return subprocess.CompletedProcess(command, 0, text, "")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")

    def set_agents(rows) -> None:
        state["rows"] = rows

    set_agents.tmux = state["tmux"]
    set_agents.stopped = state["stopped"]
    set_agents.set_pane = lambda text: state.__setitem__("pane", text)
    set_agents.fail_stop = lambda: state.__setitem__("stop_status", 1)
    return set_agents


def _resolve(workdir: Path, config: dict, capsys) -> tuple[str, str]:
    with patch("ai_cli.config.load_config", return_value=config), pytest.raises(SystemExit) as exc_info:
        handle_internal(["resolve-background-target", str(workdir), SESSION, "c-myproject-1"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    return captured.out.strip(), captured.err


def _resolve_with(workdir: Path, config: dict, capsys, *flags: str) -> tuple[str, str, int]:
    with patch("ai_cli.config.load_config", return_value=config), pytest.raises(SystemExit) as exc_info:
        handle_internal(["resolve-background-target", str(workdir), SESSION, "c-myproject-1", *flags])
    captured = capsys.readouterr()
    return captured.out.strip(), captured.err, exc_info.value.code


def _resolver_config(command: Path | str, timeout: float = 60) -> dict:
    relaunch = {"background_session_resolver": str(command), "background_session_resolver_timeout_seconds": timeout}
    return {"relaunch": relaunch}


def test_given_resolver_names_a_live_background_id_when_resolving_then_attaches_to_it(
    workdir, tmp_path, fake_tools, capsys
):
    # The named session matches neither this name nor this directory: only the hint can pick it.
    fake_tools([_row("background", LIVE_ID, tmp_path / "elsewhere", name="other")])
    resolver = _script(tmp_path / "resolver", f"echo {LIVE_ID}\n")

    out, err = _resolve(workdir, _resolver_config(resolver), capsys)

    assert out == LIVE_ID
    assert err == ""


def test_given_resolver_names_a_finished_background_id_when_resolving_then_nothing_is_attached(
    workdir, tmp_path, fake_tools, capsys
):
    fake_tools([_row("background", LIVE_ID, tmp_path / "elsewhere", name="other", status="finished")])
    resolver = _script(tmp_path / "resolver", f"echo {LIVE_ID}\n")

    out, err = _resolve(workdir, _resolver_config(resolver), capsys)

    assert out == ""
    assert LIVE_ID in err
    assert "not a live background session" in err
    assert "resuming by title" in err


def test_given_resolver_names_an_id_missing_from_the_agents_list_when_resolving_then_nothing_is_attached(
    workdir, tmp_path, fake_tools, capsys
):
    fake_tools([])
    resolver = _script(tmp_path / "resolver", f"echo {LIVE_ID}\n")

    out, err = _resolve(workdir, _resolver_config(resolver), capsys)

    assert out == ""
    assert "not a live background session" in err


def test_given_resolver_fails_and_one_name_and_directory_match_when_resolving_then_attaches_to_the_match(
    workdir, fake_tools, tmp_path, capsys
):
    fake_tools([_row("background", OTHER_ID, workdir)])
    resolver = _script(tmp_path / "resolver", "exit 3\n")

    out, _ = _resolve(workdir, _resolver_config(resolver), capsys)

    assert out == OTHER_ID


def _resolve_logged(workdir, tmp_path, capsys, monkeypatch, body: str) -> tuple[str, list[str]]:
    """Resolve against a resolver running ``body``, with a launch log; return stderr and its resume lines."""
    resolver = _script(tmp_path / "resolver", body)
    log = tmp_path / "launch.log"
    log.write_text("2026-01-01 00:00:00 EST launch log started for session test\n", encoding="utf-8")
    monkeypatch.setenv("AI_CLI_LAUNCH_LOG", str(log))
    out, err = _resolve(workdir, _resolver_config(resolver), capsys)
    assert out == ""
    return err, [line for line in log.read_text(encoding="utf-8").splitlines() if "[internal] resume:" in line]


def test_given_resolver_has_nothing_pending_when_relaunching_then_no_warning_is_shown_and_the_log_says_why(
    workdir, fake_tools, tmp_path, capsys, monkeypatch
):
    """A resolver's "nothing pending" exit is an ordinary no-answer: logged, never shown.

    Every ordinary launch and restart has no "Move to background" handoff pending, so
    warning about it printed "background resolver exited 1; resuming by title instead"
    on nearly every start.
    """
    fake_tools([_row("background", LIVE_ID, tmp_path / "elsewhere", name="other")])
    status = background_attach.RESOLVER_NOTHING_PENDING_EXIT

    err, logged = _resolve_logged(
        workdir,
        tmp_path,
        capsys,
        monkeypatch,
        f"echo 'resolver: no pending handoff for myproject-1' >&2\nexit {status}\n",
    )

    assert f"exited {status}" not in err
    assert "resuming by title" not in err
    assert any(f"exited {status}" in line and "no pending handoff for myproject-1" in line for line in logged), logged


@pytest.mark.parametrize("status", [1, 2])
def test_given_resolver_fails_with_any_other_status_when_relaunching_then_it_warns_with_its_reason(
    workdir, fake_tools, tmp_path, capsys, monkeypatch, status
):
    """Any other non-zero exit can be an unreadable capture, an ambiguous identity or a crash.

    It is shown, quoting the resolver's own reason line, and the warning reaches the launch log.
    """
    fake_tools([_row("background", LIVE_ID, tmp_path / "elsewhere", name="other")])

    err, logged = _resolve_logged(
        workdir, tmp_path, capsys, monkeypatch, f"echo 'resolver: pane capture unreadable' >&2\nexit {status}\n"
    )

    assert f"background resolver exited {status}: resolver: pane capture unreadable" in err
    assert "resuming by title" in err
    assert any("Warning:" in line and f"exited {status}" in line for line in logged), logged


def test_given_resolver_prints_two_ids_when_resolving_then_it_counts_as_no_answer(
    workdir, fake_tools, tmp_path, capsys
):
    fake_tools([_row("background", LIVE_ID, workdir), _row("background", OTHER_ID, tmp_path / "elsewhere", name="x")])
    resolver = _script(tmp_path / "resolver", f"echo {LIVE_ID}\necho {OTHER_ID}\n")

    out, _ = _resolve(workdir, _resolver_config(resolver), capsys)

    # Only the name-and-directory match is left, so it is the hint that was ignored.
    assert out == LIVE_ID


def test_given_resolver_prints_a_malformed_id_when_resolving_then_it_counts_as_no_answer(
    workdir, fake_tools, tmp_path, capsys
):
    fake_tools([])
    resolver = _script(tmp_path / "resolver", "echo not-an-id\n")

    out, err = _resolve(workdir, _resolver_config(resolver), capsys)

    assert out == ""
    assert "did not print exactly one 8-character id" in err


def test_given_resolver_runs_past_its_timeout_when_resolving_then_falls_through(workdir, fake_tools, tmp_path, capsys):
    fake_tools([_row("background", OTHER_ID, workdir)])
    # exec, so the timeout kills the sleeping process itself and nothing outlives the test.
    resolver = _script(tmp_path / "resolver", "exec sleep 30\n")

    out, _ = _resolve(workdir, _resolver_config(resolver, timeout=0.5), capsys)

    assert out == OTHER_ID


def test_given_resolver_key_unset_when_resolving_then_the_resolver_is_never_run(workdir, fake_tools, tmp_path, capsys):
    fake_tools([_row("background", OTHER_ID, workdir)])
    marker = tmp_path / "ran"
    _script(tmp_path / "resolver", f'touch "{marker}"\necho {LIVE_ID}\n')

    out, _ = _resolve(workdir, {}, capsys)

    assert out == OTHER_ID
    assert not marker.exists()


def test_given_resolver_when_resolving_then_it_gets_the_session_name_and_the_pane_with_scrollback(
    workdir, fake_tools, tmp_path, monkeypatch, capsys
):
    fake_tools([_row("background", LIVE_ID, workdir)])
    record = tmp_path / "record"
    record.mkdir()
    monkeypatch.setenv("RECORD_DIR", str(record))
    resolver = _script(
        tmp_path / "resolver",
        'printf "%s\\n" "$@" > "$RECORD_DIR/argv.txt"\n'
        'while [ $# -gt 0 ]; do [ "$1" = "--pane-capture" ] && cp "$2" "$RECORD_DIR/pane.txt"; shift; done\n'
        f"echo {LIVE_ID}\n",
    )

    _resolve(workdir, _resolver_config(resolver), capsys)

    assert (record / "argv.txt").read_text().splitlines()[:2] == ["--session", SESSION]
    assert "scrollback line" in (record / "pane.txt").read_text()


def test_given_resolver_command_with_a_home_prefix_when_resolving_then_the_prefix_is_expanded(
    workdir, fake_tools, tmp_path, monkeypatch, capsys
):
    fake_tools([_row("background", LIVE_ID, workdir)])
    monkeypatch.setenv("HOME", str(tmp_path))
    _script(tmp_path / "resolver", f"echo {LIVE_ID}\n")

    out, _ = _resolve(workdir, _resolver_config("~/resolver"), capsys)

    assert out == LIVE_ID


def test_given_one_name_and_directory_match_when_resolving_then_attaches_to_it(workdir, fake_tools, capsys):
    fake_tools([_row("background", LIVE_ID, workdir), _row("background", OTHER_ID, workdir, name="someone-else")])

    out, err = _resolve(workdir, {}, capsys)

    assert out == LIVE_ID
    assert err == ""


def test_given_two_named_background_copies_when_restarting_then_attaches_only_to_selected_transcript(
    workdir, fake_tools, capsys
):
    session_id = "11111111-1111-4111-8111-111111111111"
    other_session_id = "22222222-2222-4222-8222-222222222222"
    fake_tools(
        [
            {**_row("background", OTHER_ID, workdir), "sessionId": other_session_id},
            {**_row("background", LIVE_ID, workdir), "sessionId": session_id},
        ]
    )

    out, err, status = _resolve_with(workdir, {}, capsys, "--resume-follows", f"--session-id={session_id}")

    assert (out, err, status) == (LIVE_ID, "", 0)
    assert fake_tools.stopped == []


def test_given_several_name_and_directory_matches_when_resolving_then_nothing_is_attached_and_candidates_are_named(
    workdir, fake_tools, capsys
):
    fake_tools([_row("background", LIVE_ID, workdir), _row("background", OTHER_ID, workdir)])

    out, err = _resolve(workdir, {}, capsys)

    assert out == ""
    assert LIVE_ID in err
    assert OTHER_ID in err
    assert "resuming by title" in err


def test_given_only_an_interactive_row_with_the_same_name_when_resolving_then_nothing_is_attached(
    workdir, fake_tools, capsys
):
    fake_tools([_row("interactive", None, workdir)])

    out, err = _resolve(workdir, {}, capsys)

    assert out == ""
    assert err == ""


def test_given_finished_background_row_with_the_same_name_when_resolving_then_nothing_is_attached(
    workdir, fake_tools, capsys
):
    fake_tools([_row("background", LIVE_ID, workdir, status="finished")])

    out, err = _resolve(workdir, {}, capsys)

    assert out == ""
    assert err == ""


def test_given_no_background_rows_when_resolving_then_prints_nothing_and_stays_silent(workdir, fake_tools, capsys):
    fake_tools([])

    out, err = _resolve(workdir, {}, capsys)

    assert out == ""
    assert err == ""


def test_given_unreadable_agents_list_when_resolving_then_warns_and_prints_nothing(workdir, fake_tools, capsys):
    # fake_tools never wrote an agents file, so the fake claude exits 1.
    out, err = _resolve(workdir, {}, capsys)

    assert out == ""
    assert "claude agents --json" in err


def test_given_invalid_relaunch_config_when_resolving_then_the_resolver_is_ignored_with_a_warning(
    workdir, fake_tools, tmp_path, capsys
):
    fake_tools([])
    marker = tmp_path / "ran"
    resolver = _script(tmp_path / "resolver", f'touch "{marker}"\necho {LIVE_ID}\n')

    out, err = _resolve(workdir, _resolver_config(resolver, timeout=-1), capsys)

    assert out == ""
    assert "invalid relaunch.background_session_resolver_timeout_seconds" in err
    assert not marker.exists()


def test_given_missing_arguments_when_resolving_then_prints_usage_and_exits_one(capsys):
    with patch("ai_cli.config.load_config", return_value={}), pytest.raises(SystemExit) as exc_info:
        handle_internal(["resolve-background-target", "/tmp"])

    assert exc_info.value.code == 1
    assert "resolve-background-target" in capsys.readouterr().err


def _live(cwd: Path, row_id: str = LIVE_ID, name: str = SESSION, status: str = "idle", state: str = "done") -> dict:
    """A live moved copy as `claude agents --json` shows one between turns: state done, status idle."""
    return {**_row("background", row_id, cwd, name=name, status=status), "state": state}


def test_given_a_stopped_older_copy_beside_a_numbered_one_when_resolving_then_attaches_to_the_numbered_copy(
    workdir, fake_tools, capsys
):
    """A stopped row is over; Claude Code numbers the live copy when an older one holds the bare name."""
    fake_tools(
        [
            _live(workdir, row_id=OTHER_ID, state="stopped", status=None),
            _live(workdir, row_id=LIVE_ID, name=f"{SESSION} (2)"),
        ]
    )

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == (LIVE_ID, 0)


def test_given_a_done_copy_when_resolving_then_it_is_a_live_copy_not_a_finished_one(workdir, fake_tools, capsys):
    """state done is a live copy waiting for input (its process is alive), not an ended one."""
    fake_tools([_live(workdir, state="done", status="idle")])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == (LIVE_ID, 0)


def test_given_the_resolver_names_the_exact_copy_among_older_live_ones_when_resolving_then_it_is_the_one_attached(
    workdir, tmp_path, fake_tools, capsys
):
    """The proven id picks the moved copy even when older live copies carry the same name."""
    fake_tools(
        [_live(workdir, row_id=OTHER_ID), _live(workdir, row_id=THIRD_ID, name=f"{SESSION} (2)"), _live(workdir)]
    )
    resolver = _script(tmp_path / "resolver", f"echo {LIVE_ID}\n")

    out, _err, code = _resolve_with(workdir, _resolver_config(resolver), capsys, "--resume-follows", "--prompted")

    assert (out, code) == (LIVE_ID, 0)


@pytest.mark.parametrize("name", [f"{SESSION} (x)", f"{SESSION}-2", f"{SESSION}2 (2)"])
def test_given_a_row_with_another_name_when_resolving_then_it_is_not_this_sessions_copy(
    workdir, fake_tools, capsys, name
):
    fake_tools([_live(workdir, name=name)])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 0)


def test_given_a_resume_follows_and_several_live_copies_when_resolving_then_the_relaunch_holds(
    workdir, fake_tools, capsys
):
    """Never start a --resume while a matching live background copy exists."""
    fake_tools([_live(workdir, row_id=LIVE_ID), _live(workdir, row_id=OTHER_ID, name=f"{SESSION} (2)")])

    out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 75)
    assert LIVE_ID in err and OTHER_ID in err and "holding the relaunch" in err


def test_given_recent_exit_copy_and_only_idle_siblings_when_resolving_then_adopts_recent_copy(
    workdir, fake_tools, capsys
):
    recent = {
        **_live(workdir, row_id=LIVE_ID, name=f"{SESSION} (2)", status="idle", state="blocked"),
        "pid": 12345,
        "startedAt": 999_000,
    }
    older_idle = {**_live(workdir, row_id=OTHER_ID), "startedAt": 900_000}
    fake_tools([older_idle, recent])

    out, _err, code = _resolve_with(
        workdir,
        {"relaunch": {"background_exit_copy_window_seconds": 30}},
        capsys,
        "--resume-follows",
        "--prompted",
        "--relaunch-started-at=1000",
    )

    assert (out, code) == (LIVE_ID, 0)
    assert fake_tools.stopped == []


def test_given_no_resume_follows_and_several_live_copies_when_resolving_then_it_does_not_hold(
    workdir, fake_tools, capsys
):
    fake_tools([_live(workdir, row_id=LIVE_ID), _live(workdir, row_id=OTHER_ID, name=f"{SESSION} (2)")])

    out, err, code = _resolve_with(workdir, {}, capsys)

    assert (out, code) == ("", 0)
    assert "resuming by title instead" in err


def test_given_a_resume_follows_and_an_unreadable_list_when_resolving_then_the_relaunch_holds(
    workdir, fake_tools, capsys
):
    del fake_tools  # the list is never set, so `claude agents --json` exits 1

    out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 75)
    assert "holding the relaunch" in err


def test_given_no_resume_follows_and_an_unreadable_list_when_resolving_then_a_fresh_launch_goes_ahead(
    workdir, fake_tools, capsys
):
    del fake_tools

    out, err, code = _resolve_with(workdir, {}, capsys)

    assert (out, code) == ("", 0)
    assert "resuming by title instead" in err


# What Claude Code 2.1.312 prints, with exit status 1, when agent view is turned off.
AGENT_VIEW_OFF = [
    "'claude agents --json' is disabled by CLAUDE_CODE_DISABLE_AGENT_VIEW.\n",
    "'claude agents --json' is disabled by the 'disableAgentView' setting.\n",
]


@pytest.mark.parametrize("refusal", AGENT_VIEW_OFF)
def test_given_agent_view_is_off_and_a_resume_follows_when_resolving_then_the_resume_goes_ahead(
    workdir, fake_tools, capsys, refusal
):
    """With agent view off no background copy can exist, so its refusal is not an unreadable list."""
    fake_tools(refusal)

    out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 0)
    assert "holding the relaunch" not in err
    assert "could not read" not in err


def test_given_an_unrelated_agents_failure_and_a_resume_follows_when_resolving_then_the_relaunch_still_holds(
    workdir, fake_tools, capsys
):
    fake_tools("error: something else went wrong\n")

    out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 75)
    assert "holding the relaunch" in err


def test_given_a_live_copy_and_a_resume_follows_when_resolving_then_it_attaches_instead_of_resuming(
    workdir, fake_tools, capsys
):
    fake_tools([_live(workdir)])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted")

    assert (out, code) == (LIVE_ID, 0)


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("idle", "working"),
        ("busy", "working"),
        ("busy", "blocked"),
        ("idle", "thinking"),
        ("idle", ""),
    ],
)
def test_given_a_prompt_waits_and_the_copy_is_not_between_turns_when_resolving_then_the_relaunch_holds(
    workdir, fake_tools, capsys, status, state
):
    """Idle is an allowlist: a mid-turn copy, a busy one and an unknown word all hold."""
    fake_tools([_live(workdir, status=status, state=state)])

    out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted")

    assert (out, code) == ("", 75)
    assert "not between turns" in err


def test_given_no_prompt_waits_and_the_copy_is_mid_turn_when_resolving_then_it_still_attaches(
    workdir, fake_tools, capsys
):
    fake_tools([_live(workdir, status="idle", state="working")])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == (LIVE_ID, 0)


@contextlib.contextmanager
def _host(tmp_path: Path, **environment: str | None) -> Iterator[str]:
    """A real process standing in for the host of a background copy; yields the copy's id.

    Claude Code's host names the copy's socket, ``.../pty/<id>.sock``, in its arguments, and
    runs with the environment of the session whose daemon forked it. ``None`` drops a variable.
    The id is unique to the test, because the suite runs in parallel and every test's lookup
    scans the same process table.
    """
    host_id = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:8]
    env = {**os.environ, **{key: value for key, value in environment.items() if value is not None}}
    for key in (key for key, value in environment.items() if value is None):
        env.pop(key, None)
    socket = str(tmp_path / "cc-daemon" / "pty" / f"{host_id}.sock")
    with owned_process([sys.executable, "-c", "import time; time.sleep(60)", socket], env=env) as proc:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and socket not in _cmdline_or_empty(proc.pid):
            time.sleep(0.01)
        yield host_id


def _cmdline_or_empty(pid: int) -> list[str]:
    """The process's arguments, or ``[]`` while it is still exec'ing.

    macOS answers ``sysctl(KERN_PROCARGS2)`` with EIO for a child mid-exec, which psutil
    reports as ``AccessDenied``; Linux can still show the forking parent's arguments.
    Either way the host is not ready yet, so the caller keeps polling until its deadline.
    """
    try:
        return psutil.Process(pid).cmdline()
    except psutil.AccessDenied:
        return []


def test_given_the_copy_runs_in_another_sessions_environment_when_resolving_then_it_is_stopped_not_attached(
    workdir, tmp_path, fake_tools, capsys
):
    """A daemon spare forked from another session's environment carried that
    session's task list, and attaching to it ran this session on the other's task list."""
    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID="other-session-1") as host_id:
        fake_tools([_live(workdir, row_id=host_id)])
        out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 73)
    assert fake_tools.stopped == [host_id]
    assert "other-session-1" in err and "resuming its conversation instead" in err


def test_given_other_processes_argv_raising_system_error_when_resolving_then_the_host_is_still_found(
    workdir, tmp_path, fake_tools, capsys, monkeypatch
):
    """psutil on macOS can raise SystemError, not AccessDenied, reading another process's argv
    (``sysctl(KERN_PROCARGS2)``); one such process must not end the scan for the host."""
    real_cmdline = psutil.Process.cmdline

    def cmdline(self):
        arguments = real_cmdline(self)
        if not any(part.endswith(".sock") and "pty" in part for part in arguments):
            raise SystemError("<built-in function proc_cmdline> returned a result with an exception set")
        return arguments

    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID="other-session-1") as host_id:
        monkeypatch.setattr(psutil.Process, "cmdline", cmdline)
        fake_tools([_live(workdir, row_id=host_id)])
        out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 73)
    assert fake_tools.stopped == [host_id]
    assert "other-session-1" in err


def test_given_a_foreign_copy_is_mid_turn_when_resolving_then_the_relaunch_holds_without_stopping_it(
    workdir, tmp_path, fake_tools, capsys
):
    """Stopping a copy mid-turn would cut its work short, so the relaunch waits until it is idle."""
    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID="other-session-1") as host_id:
        fake_tools([_live(workdir, row_id=host_id, status="busy", state="working")])
        out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 75)
    assert fake_tools.stopped == []
    assert "until it is idle" in err


def test_given_a_foreign_copy_will_not_stop_when_resolving_then_the_relaunch_holds(
    workdir, tmp_path, fake_tools, capsys
):
    fake_tools.fail_stop()

    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID="other-session-1") as host_id:
        fake_tools([_live(workdir, row_id=host_id)])
        out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 75)
    assert f"claude stop {host_id}" in err


def test_given_a_foreign_copy_will_not_stop_when_attempt_limit_reached_then_relaunch_exits_with_remedies(
    workdir, tmp_path, fake_tools, capsys
):
    fake_tools.fail_stop()

    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID="other-session-1") as host_id:
        fake_tools([_live(workdir, row_id=host_id)])
        out, err, code = _resolve_with(
            workdir,
            {"relaunch": {"background_hold_max_attempts": 2}},
            capsys,
            "--resume-follows",
            "--hold-attempt=2",
        )

    assert (out, code) == ("", 76)
    assert err.count(f"claude stop {host_id}") == 2
    assert err.count(f"claude attach {host_id}") == 1


def test_given_the_copy_runs_with_its_own_task_list_when_resolving_then_it_is_attached(
    workdir, tmp_path, fake_tools, capsys
):
    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID=SESSION) as host_id:
        fake_tools([_live(workdir, row_id=host_id)])
        out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == (host_id, 0)
    assert fake_tools.stopped == []


def test_given_an_unpinned_copy_started_in_another_directory_when_resolving_then_it_is_stopped(
    workdir, tmp_path, fake_tools, capsys
):
    """Without a task-list id, the directory the host was started from says whose environment it is."""
    elsewhere = tmp_path / "other-worktree"
    elsewhere.mkdir()

    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID=None, PWD=str(elsewhere)) as host_id:
        fake_tools([_live(workdir, row_id=host_id)])
        out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == ("", 73)
    assert fake_tools.stopped == [host_id]


def test_given_an_unpinned_copy_started_in_this_directory_when_resolving_then_it_is_attached(
    workdir, tmp_path, fake_tools, capsys
):
    with _host(tmp_path, CLAUDE_CODE_TASK_LIST_ID=None, PWD=str(workdir)) as host_id:
        fake_tools([_live(workdir, row_id=host_id)])
        out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows")

    assert (out, code) == (host_id, 0)


def _hold_config(seconds: float | str, log: Path | None = None) -> dict:
    relaunch: dict = {"background_hold_timeout_seconds": seconds}
    if log is not None:
        relaunch["background_hold_log"] = str(log)
    return {"relaunch": relaunch}


def _held_copy(workdir: Path) -> list[dict]:
    return [_live(workdir, status="idle", state="working")]


def test_given_a_hold_shorter_than_the_limit_when_resolving_then_it_keeps_holding(workdir, fake_tools, capsys):
    fake_tools(_held_copy(workdir))

    out, _err, code = _resolve_with(
        workdir, _hold_config(120), capsys, "--resume-follows", "--prompted", "--held-seconds=119"
    )

    assert (out, code) == ("", 75)


def test_given_a_hold_that_reached_the_limit_when_resolving_then_it_times_out_and_logs_one_line(
    workdir, fake_tools, capsys, tmp_path
):
    """A hold is bounded: at the limit the lookup exits 76, says why, and writes a UR line to the configured log."""
    fake_tools(_held_copy(workdir))
    log = tmp_path / "fleet" / "update-restart.log"

    out, err, code = _resolve_with(
        workdir, _hold_config(120, log), capsys, "--resume-follows", "--prompted", "--held-seconds=120"
    )

    assert (out, code) == ("", 76)
    assert "gave up after 120s" in err and "background_hold_timeout_seconds = 120" in err
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert " UR-RELAUNCH-PARKED session=myproject-1 held=120s reason=" in lines[0]


def test_given_no_log_is_configured_when_a_hold_times_out_then_the_launchers_own_log_gets_the_line(
    workdir, fake_tools, capsys, tmp_path, monkeypatch
):
    monkeypatch.setattr("ai_cli.background_attach.get_xdg_state_home", lambda: tmp_path / "state")
    fake_tools(_held_copy(workdir))

    _out, _err, code = _resolve_with(
        workdir, _hold_config(60), capsys, "--resume-follows", "--prompted", "--held-seconds=60"
    )

    assert code == 76
    own = (tmp_path / "state" / "relaunch-hold.log").read_text(encoding="utf-8")
    assert " UR-RELAUNCH-PARKED session=myproject-1 held=60s " in own


def test_given_an_unwritable_log_when_a_hold_times_out_then_it_still_parks(workdir, fake_tools, capsys, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    fake_tools(_held_copy(workdir))

    _out, err, code = _resolve_with(
        workdir,
        _hold_config(60, blocker / "log"),
        capsys,
        "--resume-follows",
        "--prompted",
        "--held-seconds=60",
    )

    assert code == 76
    assert "gave up after 60s" in err


def test_given_the_limit_is_changed_between_calls_when_resolving_then_the_new_value_applies(
    workdir, fake_tools, capsys, tmp_path, monkeypatch
):
    """The limit is read on every call, so editing the config changes the next relaunch."""
    monkeypatch.setattr("ai_cli.background_attach.get_xdg_state_home", lambda: tmp_path / "state")
    fake_tools(_held_copy(workdir))
    flags = ("--resume-follows", "--prompted", "--held-seconds=200")

    _out, _err, first = _resolve_with(workdir, _hold_config(600), capsys, *flags)
    _out, _err, second = _resolve_with(workdir, _hold_config(100), capsys, *flags)

    assert (first, second) == (75, 76)


def test_given_the_default_limit_when_resolving_then_a_few_minutes_is_allowed(
    workdir, fake_tools, capsys, tmp_path, monkeypatch
):
    monkeypatch.setattr("ai_cli.background_attach.get_xdg_state_home", lambda: tmp_path / "state")
    fake_tools(_held_copy(workdir))

    _out, _err, early = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted", "--held-seconds=299")
    _out, _err, late = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted", "--held-seconds=300")

    assert (early, late) == (75, 76)


@pytest.mark.parametrize("value", [0, -5, "soon", True])
def test_given_an_invalid_limit_when_resolving_then_the_default_applies_and_the_hold_still_ends(
    workdir, fake_tools, capsys, tmp_path, monkeypatch, value
):
    monkeypatch.setattr("ai_cli.background_attach.get_xdg_state_home", lambda: tmp_path / "state")
    fake_tools(_held_copy(workdir))

    _out, _err, code = _resolve_with(
        workdir, _hold_config(value), capsys, "--resume-follows", "--prompted", "--held-seconds=300"
    )

    assert code == 76


def test_given_no_hold_when_the_time_is_long_then_nothing_times_out(workdir, fake_tools, capsys):
    fake_tools([_live(workdir)])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted", "--held-seconds=99999")

    assert (out, code) == (LIVE_ID, 0)


def test_given_the_copy_is_idle_when_a_prompt_waits_then_the_prompt_is_pasted_once_after_a_settle_and_submitted(
    fake_tools, tmp_path
):
    from ai_cli import background_attach

    fake_tools([_live(tmp_path)])
    prompt = tmp_path / "prompt"
    prompt.write_text("Resume after an update restart\nsecond line\n", encoding="utf-8")
    events: list[object] = []

    def settle(seconds: float) -> None:
        events.append(("settle", seconds))
        fake_tools.tmux.append(("settle", ""))

    failure = background_attach.deliver_resume_prompt("c-myproject-1", LIVE_ID, prompt, sleep=settle)

    assert failure is None
    # One trailing newline is dropped, and the Enter waits for the paste to be taken in.
    assert fake_tools.tmux == [
        ("load-buffer", "Resume after an update restart\nsecond line"),
        ("paste-buffer", ""),
        ("settle", ""),
        ("send-keys", ""),
    ]
    assert events == [("settle", background_attach.PASTE_SETTLE_SECONDS)]
    assert not prompt.exists()
    assert not prompt.with_name("prompt.undelivered").exists()


def test_given_the_input_box_is_not_drawn_yet_when_delivering_then_nothing_is_typed_until_it_is(fake_tools, tmp_path):
    """The agents row is idle before `claude attach` has drawn its input; the paste waits for the pane."""
    from ai_cli import background_attach

    fake_tools([_live(tmp_path)])
    fake_tools.set_pane("attaching...\n")
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            fake_tools.set_pane(COMPOSER)

    failure = background_attach.deliver_resume_prompt("c-myproject-1", LIVE_ID, prompt, sleep=sleep)

    assert failure is None
    assert [call for call, _ in fake_tools.tmux] == ["load-buffer", "paste-buffer", "send-keys"]
    assert len(waits) == 3


def test_given_the_copy_is_mid_turn_then_idle_when_delivering_then_it_waits_for_the_idle_row(fake_tools, tmp_path):
    from ai_cli import background_attach

    answers = iter([[_live(tmp_path, status="idle", state="working")]] * 3 + [[_live(tmp_path)]])
    fake_tools(lambda: next(answers))
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")
    waits: list[float] = []

    failure = background_attach.deliver_resume_prompt("c-myproject-1", LIVE_ID, prompt, sleep=waits.append)

    assert failure is None
    assert len(waits) == 4
    assert [call for call, _ in fake_tools.tmux] == ["load-buffer", "paste-buffer", "send-keys"]


@pytest.mark.parametrize("state", ["working", "thinking"])
def test_given_the_copy_never_goes_idle_when_delivering_then_nothing_is_typed_and_the_prompt_is_kept(
    fake_tools, tmp_path, state
):
    """Never type into a copy that is mid-turn."""
    from ai_cli import background_attach

    fake_tools([_live(tmp_path, status="idle", state=state)])
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")

    failure = background_attach.deliver_resume_prompt(
        "c-myproject-1", LIVE_ID, prompt, wait_seconds=0, sleep=lambda _seconds: None
    )

    assert failure is not None and "never became idle" in failure
    assert fake_tools.tmux == []  # nothing typed
    assert not prompt.exists()  # a later relaunch cannot replay it beside the live copy
    assert prompt.with_name("prompt.undelivered").read_text(encoding="utf-8") == "go"
    assert "prompt.undelivered" in failure


def test_given_the_copy_is_gone_when_delivering_then_nothing_is_typed(fake_tools, tmp_path):
    from ai_cli import background_attach

    fake_tools([])
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")

    failure = background_attach.deliver_resume_prompt(
        "c-myproject-1", LIVE_ID, prompt, wait_seconds=0, sleep=lambda _seconds: None
    )

    assert failure is not None and "no longer listed" in failure
    assert fake_tools.tmux == []


def _daemon(
    monkeypatch, tmp_path: Path, *, supervisor: int | None, workers: dict[str, int], jobs: tuple[str, ...]
) -> None:
    """Write Claude Code's daemon roster and the jobs it lists, as ``claude agents --json`` reads them.

    ``supervisor`` and each worker are process ids; a job's ``state.json`` names the daemon backend.
    """
    config = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    (config / "daemon").mkdir(parents=True)
    roster = {
        "proto": 1,
        "supervisorPid": supervisor if supervisor is not None else 0,
        "updatedAt": 0,
        "workers": {short: {"pid": pid} for short, pid in workers.items()},
    }
    (config / "daemon" / "roster.json").write_text(json.dumps(roster), encoding="utf-8")
    for short in jobs:
        (config / "jobs" / short).mkdir(parents=True)
        (config / "jobs" / short / "state.json").write_text(
            json.dumps({"state": "blocked", "backend": "daemon"}), encoding="utf-8"
        )


def _dead_pid() -> int:
    """A process id that names no live process: a child that has already exited."""
    return exited_pid()


def test_given_a_prompt_waits_and_the_copy_is_blocked_waiting_on_the_user_when_resolving_then_it_attaches(
    workdir, fake_tools, capsys, monkeypatch, tmp_path
):
    """Claude Code 2.1.311 reports a copy that finished its turn and waits on the
    user as `blocked`, so holding on it parked every update-restart relaunch."""
    _daemon(monkeypatch, tmp_path, supervisor=os.getpid(), workers={LIVE_ID: os.getpid()}, jobs=(LIVE_ID,))
    fake_tools([_live(workdir, status="idle", state="blocked")])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted")

    assert (out, code) == (LIVE_ID, 0)


def test_given_a_blocked_record_no_daemon_worker_backs_when_resolving_then_the_relaunch_does_not_hold(
    workdir, fake_tools, capsys, monkeypatch, tmp_path
):
    """The daemon's idle retire of a blocked job never writes a terminal state, so
    `claude agents --json` keeps listing a copy no worker hosts; it must not hold the relaunch."""
    _daemon(monkeypatch, tmp_path, supervisor=os.getpid(), workers={}, jobs=(LIVE_ID,))
    fake_tools([_live(workdir, status="idle", state="blocked")])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted")

    assert (out, code) == ("", 0)


def test_given_a_record_whose_daemon_is_gone_when_resolving_then_it_is_not_a_live_copy(
    workdir, fake_tools, capsys, monkeypatch, tmp_path
):
    gone = _dead_pid()
    _daemon(monkeypatch, tmp_path, supervisor=gone, workers={LIVE_ID: gone}, jobs=(LIVE_ID,))
    fake_tools([_live(workdir, status="idle", state="working")])

    out, _err, code = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted")

    assert (out, code) == ("", 0)


def test_given_a_listed_copy_with_no_daemon_job_record_when_resolving_then_it_is_still_treated_as_live(
    workdir, fake_tools, capsys, monkeypatch, tmp_path
):
    """Only a record the daemon owns can be proved stale; anything else keeps the safe hold."""
    _daemon(monkeypatch, tmp_path, supervisor=os.getpid(), workers={}, jobs=())
    fake_tools([_live(workdir, status="idle", state="working")])

    out, err, code = _resolve_with(workdir, {}, capsys, "--resume-follows", "--prompted")

    assert (out, code) == ("", 75)
    assert "not between turns" in err


def test_given_the_copy_is_blocked_waiting_on_the_user_when_delivering_then_the_prompt_is_pasted(fake_tools, tmp_path):
    from ai_cli import background_attach

    fake_tools([_live(tmp_path, status="idle", state="blocked")])
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")

    failure = background_attach.deliver_resume_prompt("c-myproject-1", LIVE_ID, prompt, sleep=lambda _s: None)

    assert failure is None
    assert [call for call, _ in fake_tools.tmux] == ["load-buffer", "paste-buffer", "send-keys"]


RULE = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m"


def _box(*rows: str) -> str:
    return "some output\n" + RULE + "\n" + "\n".join(rows) + "\n" + RULE + "\n  ? for shortcuts\n"


@pytest.mark.parametrize(
    "pane",
    [
        _box("\x1b[38;5;246m❯\u00a0\x1b[7m\x1b[39m \x1b[0m"),
        _box('❯ \x1b[2mTry "fix the failing test"\x1b[0m'),
        _box("❯ \x1b[7mP\x1b[27m\x1b[2mress up to edit queued messages\x1b[22m"),
    ],
    ids=["cursor-only", "ghost-suggestion", "queued-messages-hint"],
)
def test_given_the_input_box_shows_no_typed_text_when_delivering_then_the_prompt_is_pasted(fake_tools, tmp_path, pane):
    """The cursor is drawn in reverse video and suggestions and hints dim; none of them is a draft."""
    from ai_cli import background_attach

    fake_tools([_live(tmp_path)])
    fake_tools.set_pane(pane)
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")

    failure = background_attach.deliver_resume_prompt("c-myproject-1", LIVE_ID, prompt, sleep=lambda _s: None)

    assert failure is None
    assert [call for call, _ in fake_tools.tmux] == ["load-buffer", "paste-buffer", "send-keys"]


@pytest.mark.parametrize(
    "pane",
    [
        _box("❯ half a sentence\x1b[7m \x1b[0m"),
        _box("❯ \x1b[38;5;2mgreen text\x1b[39m"),
        _box("❯ \x1b[38;2;2;2;2mrgb text\x1b[39m"),
        _box("❯ first line", "  second line\x1b[7m \x1b[0m"),
        _box("❯ ", "  text on the second row"),
    ],
    ids=["typed", "palette-colour", "rgb-colour", "wrapped", "second-row-only"],
)
def test_given_the_input_box_holds_a_draft_when_delivering_then_nothing_is_typed_and_the_prompt_is_kept(
    fake_tools, tmp_path, pane
):
    """Pasting onto a person's draft would submit the draft with the resume prompt appended."""
    from ai_cli import background_attach

    fake_tools([_live(tmp_path)])
    fake_tools.set_pane(pane)
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")

    failure = background_attach.deliver_resume_prompt(
        "c-myproject-1", LIVE_ID, prompt, wait_seconds=0, sleep=lambda _s: None
    )

    assert failure is not None and "holds a draft" in failure
    assert fake_tools.tmux == []
    assert prompt.with_name("prompt.undelivered").read_text(encoding="utf-8") == "go"


def test_given_a_draft_is_cleared_while_waiting_when_delivering_then_the_prompt_is_pasted(fake_tools, tmp_path):
    from ai_cli import background_attach

    fake_tools([_live(tmp_path)])
    fake_tools.set_pane(_box("❯ half a sentence"))
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            fake_tools.set_pane(_box("❯ "))

    failure = background_attach.deliver_resume_prompt("c-myproject-1", LIVE_ID, prompt, sleep=sleep)

    assert failure is None
    assert [call for call, _ in fake_tools.tmux] == ["load-buffer", "paste-buffer", "send-keys"]


def test_given_a_numbered_dialog_is_drawn_when_delivering_then_nothing_is_typed(fake_tools, tmp_path):
    """A blocked copy can be showing a choice; its selected option starts with the same marker."""
    from ai_cli import background_attach

    dialog = "─" * 40 + "\n Do you want to proceed?\n❯ 1. Yes\n  2. No\n" + "─" * 40 + "\n"
    fake_tools([_live(tmp_path, status="idle", state="blocked")])
    fake_tools.set_pane(dialog)
    prompt = tmp_path / "prompt"
    prompt.write_text("go", encoding="utf-8")

    failure = background_attach.deliver_resume_prompt(
        "c-myproject-1", LIVE_ID, prompt, wait_seconds=0, sleep=lambda _s: None
    )

    assert failure is not None and "never became idle" in failure
    assert fake_tools.tmux == []
