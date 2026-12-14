"""The iTerm2 session registry: launch records, liveness, refresh."""

import contextlib
import json
import logging
import os
import re
import shlex
import stat
import subprocess
import sys
import textwrap
from unittest.mock import MagicMock, patch

import pytest
from conftest import TEST_BOOT_ID, remote_allocation_reply, run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from launch_naming import human_names  # noqa: F401
from process_ownership import reap, spawn_owned

from ai_cli import session_registry
from ai_cli.iterm2 import _PERSISTENCE_DEFAULTS
from ai_cli.main import cli
from ai_cli.session_launch.launch import _do_session_launch
from ai_cli.session_launch.remote import _REMOTE_SHELL_PROBE_CMD

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

# Taken at import, before conftest's autouse fixture pins the reader for every test.
_REAL_CURRENT_BOOT_ID = session_registry.current_boot_id

_ITERM_SESSION_ID = "w0t3p1:ABCDEF01-2345-6789-ABCD-EF0123456789"
_PANE_TTY = "/dev/ttys042"

# A remote machine whose host, user and key path must never reach the registry.
_REMOTE_CONFIG = {
    "remote": {
        "default": "example-box",
        "machines": {
            "example-box": {
                "host": "192.0.2.10",
                "user": "exampleuser",
                "identity_file": "~/.ssh/id_example_key",
                "transport": "ssh",
                "reconnect_attempts": 3,
                "reconnect_backoff": 0.0,
            }
        },
    }
}


@pytest.fixture
def state_home(tmp_path, monkeypatch):
    """A per-test state home (XDG on POSIX, LOCALAPPDATA on Windows) that does not exist yet."""
    home = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    return home


@pytest.fixture
def iterm2_toml(tmp_path, monkeypatch):
    """Write the iterm2.toml the launch reads; returns a writer taking the file text."""
    config_home = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("APPDATA", str(config_home))
    path = config_home / "ai-cli-utils" / "iterm2.toml"
    path.parent.mkdir(parents=True)

    def write(text: str) -> None:
        path.write_text(text, encoding="utf-8")

    write("[iterm2]\nenabled = true\n")
    return write


@pytest.fixture
def outside_iterm2(monkeypatch):
    """A launch from a terminal that is not iTerm2, so no launch-time refresh runs."""
    monkeypatch.delenv("LC_TERMINAL", raising=False)
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.setenv("ITERM_SESSION_ID", _ITERM_SESSION_ID)


def _registry_file(state_home):
    return state_home / "ai-cli-utils" / "iterm2-sessions.json"


def _sessions(state_home):
    return json.loads(_registry_file(state_home).read_text(encoding="utf-8"))["sessions"]


def _snapshot(state_home):
    path = _registry_file(state_home)
    return _sessions(state_home) if path.is_file() else None


def _launch_local(state_home, *, argv, name="1", is_remote=False):
    """Drive a local tmux launch through ``_do_session_launch`` up to its exec into tmux.

    tmux answers every call with success and lists the slot's session, so the launch
    re-attaches an existing session (`attach-session -d`). Returns ``(exec_argv,
    registry_at_exec)``: the registry as it stood at the moment the launcher handed off.
    """
    seen: dict = {"exec": None, "registry": None}
    listed = f"c-myproject-tst-{name}\n" if name else ""

    def fake_run(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=listed if "list-sessions" in cmd else "", stderr="")

    def fake_execvp(file, exec_argv):
        seen["exec"] = list(exec_argv)
        seen["registry"] = _snapshot(state_home)
        raise SystemExit(0)

    with (
        patch("sys.argv", argv),
        patch("ai_cli.main.subprocess.run", side_effect=fake_run),
        patch("ai_cli.main.os.execvp", side_effect=fake_execvp),
        patch("ai_cli.tmux_setup.tmux_runs", return_value=True),
        patch("ai_cli.tmux_setup.formats_expand", return_value=True),
        patch("ai_cli.tmux_setup.probe", return_value=MagicMock(versions_disagree=False)),
        patch("ai_cli.tmux_setup.report_lines", return_value=[]),
        patch(
            "ai_cli.compact_transport.resolve",
            return_value=MagicMock(must_refuse=False, platform_limited=False, detail="tmux"),
        ),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.session._resolve_is_remote", return_value=is_remote),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch("ai_cli.session_script.get_engine_script", return_value="true\n"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._current_pane_tty", return_value=_PANE_TTY),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(
                engine="c",
                name=name,
                resume=False,
                once=False,
                bare=False,
                notify=False,
                sandbox=False,
                no_worktree=True,
                no_direnv=True,
                remote=False,
                project="",
                is_remote=is_remote,
                project_prefix_override="myproject",
                extra_args=[],
                config={"worktree": {"enabled": False}},
            )
    return seen["exec"], seen["registry"]


def _remote_preflight(command, **_kwargs):
    """Answer the remote launch's probes; nothing here reaches a network."""
    if isinstance(command, (list, tuple)) and any("dolt_server.py" in str(part) for part in command):
        return subprocess.CompletedProcess(command, 0, stdout='{"status": "healthy"}', stderr="")
    if isinstance(command, (list, tuple)) and command and command[-1] == _REMOTE_SHELL_PROBE_CMD:
        return subprocess.CompletedProcess(command, 0, stdout="zsh\n", stderr="")
    if (allocation := remote_allocation_reply(command)) is not None:
        return allocation
    return subprocess.CompletedProcess(command, 0, stdout="current", stderr="")


def _launch_remote(argv, *, runner=None, ssh_exit_codes=None, ssh_call=None, real_iterm2_setup=False, run=None):
    """Drive ``ai c -R`` over the pure-ssh transport through ``cli()``.

    With ``runner``, it replaces ``run_ssh_with_reconnect``. With ``ssh_exit_codes``, the
    real reconnect loop runs and each ssh attempt exits with the next code. With
    ``real_iterm2_setup``, the iTerm2 profile setup (and its pane rename) runs for real.
    ``run`` answers every ``subprocess.run`` instead of the remote preflight.
    """
    handoff = (
        patch("ai_cli.transport.run_ssh_with_reconnect", side_effect=runner)
        if runner is not None
        else patch(
            "ai_cli.transport.subprocess.call",
            side_effect=ssh_call if ssh_call is not None else list(ssh_exit_codes or [0]),
        )
    )
    with (
        patch("sys.argv", argv),
        patch("ai_cli.main.sys.platform", "linux"),
        patch("ai_cli.main.shutil.which", return_value="/usr/bin/tmux"),
        patch("ai_cli.config.load_config", return_value=_REMOTE_CONFIG),
        patch("ai_cli.session.get_project_prefix", return_value="myproject"),
        patch("ai_cli.session.is_current_project_resolved", return_value=True),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        contextlib.nullcontext() if real_iterm2_setup else patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._current_pane_tty", return_value=_PANE_TTY),
        patch("ai_cli.main.subprocess.run", side_effect=run or _remote_preflight),
        patch("ai_cli.transport.time.sleep"),
        handoff,
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli()
    return exc_info.value.code


# --- T-1.2 registry write at launch -----------------------------------------------


def test_given_tracking_enabled_when_local_session_launched_then_one_record_exists_before_the_tmux_handoff(
    state_home, iterm2_toml, outside_iterm2, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    exec_argv, registry_at_exec = _launch_local(state_home, argv=["ai", "c", "1", "-W", "-D"])

    assert exec_argv == ["tmux", "attach-session", "-d", "-t", "c-myproject-tst-1"]
    assert registry_at_exec is not None, "the record must exist before the launcher execs into tmux"
    assert len(registry_at_exec) == 1
    record = registry_at_exec[0]
    assert record["kind"] == "local"
    assert record["name"] == "c-myproject-tst-1"
    assert record["relaunch_argv"] == ["ai", "c", "1", "-W", "-D"]
    assert record["cwd"] == str(tmp_path)
    assert record["remote"] is None
    assert record["iterm2"] == {
        "session_uuid": "ABCDEF01-2345-6789-ABCD-EF0123456789",
        "window": 0,
        "tab": 3,
        "pane": 1,
        "tty": _PANE_TTY,
    }
    assert record["launcher_pid"] == os.getpid()
    assert record["ended_at"] is None
    assert record["exit"] is None
    assert record["boot_id"] == TEST_BOOT_ID


@pytest.mark.usefixtures("human_names")
def test_given_an_unnamed_launch_when_recorded_then_relaunch_argv_names_the_resolved_session(
    state_home, iterm2_toml, outside_iterm2
):
    """`ai c` alone picks a new first name, so re-running it would not re-attach."""
    _, registry_at_exec = _launch_local(state_home, argv=["ai", "c", "-W"], name="")

    record = registry_at_exec[0]
    assert record["relaunch_argv"] == ["ai", "c", "-W", record["name"]]


def test_given_tracking_enabled_when_remote_session_launched_then_record_holds_alias_and_no_host_user_or_key(
    state_home, iterm2_toml, outside_iterm2
):
    seen = {}

    def runner(ssh_args, cleanup_cmd, **kwargs):
        seen["registry"] = _snapshot(state_home)
        return 0

    _launch_remote(["ai", "c", "-R", "2"], runner=runner)

    assert seen["registry"] is not None, "the record must exist before the remote dial"
    (record,) = seen["registry"]
    assert record["kind"] == "remote"
    assert record["name"] == "c-r-myproject-2"
    assert record["remote"] == {"alias": "example-box", "session": "c-r-myproject-2"}
    assert record["relaunch_argv"] == ["ai", "c", "-R", "2"]
    stored = json.dumps(record)
    for private in ("192.0.2.10", "exampleuser", "id_example_key", "ssh"):
        assert private not in json.dumps(record["relaunch_argv"]), private
    for private in ("192.0.2.10", "exampleuser", "id_example_key"):
        assert private not in stored, private


@pytest.mark.parametrize(
    "toml_text",
    [
        "[iterm2.persistence.tracking]\nenabled = false\n",
        "[iterm2.persistence]\nenabled = false\n",
    ],
)
def test_given_tracking_disabled_when_session_launched_then_run_state_recipe_is_registered(
    state_home, iterm2_toml, outside_iterm2, toml_text
):
    iterm2_toml(toml_text)

    exec_argv, registry_at_exec = _launch_local(state_home, argv=["ai", "c", "1"])

    assert exec_argv is not None, "the launch must still hand off"
    assert registry_at_exec[0]["boot_recipe"]["session_name"] == "c-myproject-tst-1"
    assert registry_at_exec[0]["iterm2"] is None
    assert _registry_file(state_home).exists()


@pytest.mark.parametrize(
    "toml_text",
    [
        "[iterm2.persistence.tracking]\nenabled = false\n",
        "[iterm2.persistence]\nenabled = false\n",
    ],
)
def test_given_tracking_disabled_when_launch_is_tracked_then_the_state_directory_is_not_created(
    state_home, iterm2_toml, toml_text
):
    """The full launch writes other state of its own, so the directory claim is made here."""
    iterm2_toml(toml_text)

    outcome = session_registry.track_launch(kind="local", name="c-myproject-1", relaunch_argv=["ai", "c", "1"])

    assert outcome.record_id is None
    assert not state_home.exists()


@pytest.mark.parametrize(
    ("toml_text", "rule"),
    [
        ('[iterm2.persistence.tracking]\nexclude = ["c-myproject-*"]\n', "exclude glob 'c-myproject-*'"),
        ('[iterm2.persistence.tracking]\ninclude = ["c-other-*"]\n', "include ['c-other-*'] has no matching glob"),
        ("[iterm2.persistence.tracking]\ninclude_local = false\n", "include_local = false"),
    ],
)
def test_given_a_filter_rule_when_session_launched_then_recipe_is_recorded_and_terminal_rule_is_logged(
    state_home, iterm2_toml, outside_iterm2, caplog, toml_text, rule
):
    iterm2_toml(toml_text)
    caplog.set_level(logging.DEBUG, logger="ai_cli.session_registry")

    exec_argv, registry_at_exec = _launch_local(state_home, argv=["ai", "c", "1"])

    assert exec_argv is not None
    assert registry_at_exec[0]["boot_recipe"]["session_name"] == "c-myproject-tst-1"
    assert registry_at_exec[0]["iterm2"] is None
    debug = [
        r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG and r.name == "ai_cli.session_registry"
    ]
    assert any("c-myproject-tst-1" in message and rule in message for message in debug), debug


@pytest.mark.parametrize("value", [None, "", "not-an-iterm-id", "w0t3:ABCDEF01-2345"])
def test_given_iterm_session_id_absent_or_malformed_when_launched_then_record_has_null_iterm2_and_launch_proceeds(
    state_home, iterm2_toml, outside_iterm2, monkeypatch, capsys, value
):
    if value is None:
        monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    else:
        monkeypatch.setenv("ITERM_SESSION_ID", value)

    exec_argv, registry_at_exec = _launch_local(state_home, argv=["ai", "c", "1"])

    assert exec_argv == ["tmux", "attach-session", "-d", "-t", "c-myproject-tst-1"]
    (record,) = registry_at_exec
    assert record["iterm2"] is None
    assert "session registry" not in capsys.readouterr().err


def test_given_registry_cannot_be_written_when_launched_then_untracked_start_is_refused(
    state_home, iterm2_toml, outside_iterm2, capsys
):
    # A directory where the registry file belongs: the launcher's own state still works.
    _registry_file(state_home).mkdir(parents=True)

    exec_argv, _ = _launch_local(state_home, argv=["ai", "c", "1"])

    assert exec_argv is None
    assert _registry_file(state_home).is_dir()
    assert "launch refused" in capsys.readouterr().err


def test_given_a_bad_persistence_key_when_launched_then_one_warning_names_it_and_the_launch_proceeds(
    state_home, iterm2_toml, outside_iterm2, capsys
):
    iterm2_toml('[iterm2.persistence.tracking]\ninclude = "c-*"\n')

    exec_argv, _ = _launch_local(state_home, argv=["ai", "c", "1"])

    assert exec_argv == ["tmux", "attach-session", "-d", "-t", "c-myproject-tst-1"]
    warnings = [line for line in capsys.readouterr().err.splitlines() if "session registry" in line]
    assert len(warnings) == 1, warnings
    assert "include" in warnings[0] and "a list of strings" in warnings[0]


_CHILD_WRITER = textwrap.dedent(
    """
    import sys
    from ai_cli import session_registry
    from ai_cli.iterm2 import _PERSISTENCE_DEFAULTS
    worker = sys.argv[1]
    for i in range(int(sys.argv[2])):
        session_registry.record_launch(
            kind="local", name=f"c-myproject-{worker}-{i}", relaunch_argv=["ai", "c", worker],
            cwd=None, remote=None, tty="", iterm_session_id=None, launcher_pid=0,
            config=_PERSISTENCE_DEFAULTS,
        )
    """
)


def test_given_a_launch_mid_write_when_a_second_launch_records_then_both_records_survive(state_home, monkeypatch):
    """The second launch (a separate process) starts after the first has read the registry
    and before it writes. Without the lock it writes in that gap and the first launch's
    stale copy then overwrites it; with the lock it waits and re-reads."""
    env = {**os.environ, "XDG_STATE_HOME": str(state_home), "LOCALAPPDATA": str(state_home)}
    real_write = session_registry._write
    second: list[subprocess.Popen] = []

    def write_after_second_launch_started(path, doc):
        second.append(spawn_owned([sys.executable, "-c", _CHILD_WRITER, "second", "1"], env=env))
        try:
            second[0].wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass  # blocked on the lock, as it should be
        real_write(path, doc)

    monkeypatch.setattr(session_registry, "_write", write_after_second_launch_started)
    try:
        session_registry.record_launch(
            kind="local",
            name="c-myproject-first",
            relaunch_argv=["ai", "c", "first"],
            cwd=None,
            remote=None,
            tty="",
            iterm_session_id=None,
            launcher_pid=0,
            config=_PERSISTENCE_DEFAULTS,
        )
        assert second[0].wait(timeout=60) == 0
    finally:
        # Outside the patched callback, so a failure inside the write or the final wait
        # cannot leave the second writer running after this test.
        for writer in second:
            reap(writer)

    assert {record["name"] for record in _sessions(state_home)} == {"c-myproject-first", "c-myproject-second-0"}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_given_a_recorded_launch_when_written_then_file_is_owner_only(state_home, iterm2_toml, outside_iterm2):
    _launch_local(state_home, argv=["ai", "c", "1"])

    assert stat.S_IMODE(_registry_file(state_home).stat().st_mode) == 0o600
    assert [p.name for p in _registry_file(state_home).parent.iterdir() if p.name.endswith(".tmp")] == []


def test_given_the_same_session_relaunched_when_recorded_again_then_it_still_has_one_record(
    state_home, iterm2_toml, outside_iterm2
):
    _launch_local(state_home, argv=["ai", "c", "1"])
    first_id = _sessions(state_home)[0]["id"]

    _launch_local(state_home, argv=["ai", "c", "1"])

    (record,) = _sessions(state_home)
    assert record["id"] != first_id


def test_given_refresh_on_launch_when_launched_in_iterm2_then_a_detached_refresh_skipping_the_new_record_starts(
    state_home, iterm2_toml, monkeypatch
):
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setenv("ITERM_SESSION_ID", _ITERM_SESSION_ID)
    monkeypatch.setattr(session_registry.sys, "platform", "darwin")
    _seed("c-myproject-7")

    with (
        patch("ai_cli.iterm2._iterm2_panes_by_tty") as lookup,
        patch("ai_cli.iterm2._spawn_detached") as spawn,
    ):
        _launch_local(state_home, argv=["ai", "c", "1"])

    assert lookup.call_count == 0, "the AppleScript pass must not run in the launcher"
    new = next(r for r in _sessions(state_home) if r["name"] != "c-myproject-7")
    spawn.assert_called_once_with(
        [sys.executable, "-m", "ai_cli.main", "internal", "refresh-iterm2-sessions", new["id"]]
    )


def test_given_refresh_on_launch_disabled_when_launched_in_iterm2_then_no_applescript_pass_runs(
    state_home, iterm2_toml, monkeypatch
):
    iterm2_toml("[iterm2.persistence.tracking]\nrefresh_on_launch = false\n")
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(session_registry.sys, "platform", "darwin")

    with (
        patch("ai_cli.iterm2._iterm2_panes_by_tty") as lookup,
        patch("ai_cli.iterm2._spawn_detached") as spawn,
    ):
        _launch_local(state_home, argv=["ai", "c", "1"])
        _launch_local(state_home, argv=["ai", "c", "2"])

    assert lookup.call_count == 0
    assert [c for c in spawn.call_args_list if "refresh-iterm2-sessions" in c.args[0]] == []


class _DarwinSys:
    """``sys`` as one module sees it on macOS: ``platform`` is darwin, everything else is real."""

    platform = "darwin"

    def __getattr__(self, name):
        return getattr(sys, name)


def _launch_remote_from_slow_iterm2(state_home, *, in_iterm2=True):
    """``ai c -R 2`` from an iTerm2 pane on macOS whose AppleScript bridge never answers in time.

    The real pane rename and the real launch-time refresh run. Every blocking osascript
    call times out; a detached spawn is recorded instead of started. Returns
    ``(events, records_at_handoff)`` where ``events`` is the ordered list of
    ``("sync-osascript", script)``, ``("spawn", argv)`` and ``("handoff", None)``.
    """
    events: list[tuple[str, object]] = []
    real_popen = subprocess.Popen

    def iterm_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "osascript":
            events.append(("sync-osascript", cmd[2]))
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 5)
        return _remote_preflight(cmd, **kwargs)

    def popen(argv, *args, **kwargs):
        argv = list(argv)
        if argv[0] == "osascript" or "internal" in argv:
            events.append(("spawn", argv))
            return MagicMock(pid=0)
        return real_popen(argv, *args, **kwargs)

    seen: dict = {}

    def runner(ssh_args, cleanup_cmd, **kwargs):
        events.append(("handoff", None))
        seen["records"] = _sessions(state_home)
        return 0

    terminal = {"LC_TERMINAL": "iTerm2"} if in_iterm2 else {}
    with (
        patch.dict(os.environ, terminal),
        patch("ai_cli.iterm2.sys", _DarwinSys()),
        patch("ai_cli.session_registry.sys", _DarwinSys()),
        patch("subprocess.Popen", side_effect=popen),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.icon_generator.generate_session_icon", return_value=None),
        patch("ai_cli.icon_generator.generate_dynamic_profile"),
    ):
        _launch_remote(["ai", "c", "-R", "2"], runner=runner, real_iterm2_setup=True, run=iterm_run)
    return events, seen.get("records")


def test_given_iterm2_does_not_answer_when_launching_remote_then_no_osascript_call_waits_before_the_handoff(
    state_home, iterm2_toml, monkeypatch, capsys
):
    """A launch from a busy iTerm2 used to wait out two 5 s osascript deadlines before handoff.

    The pane rename and the launch-time registry refresh each blocked on an Apple Event
    that a loaded host answered late. Both are cosmetic or bookkeeping, so the launch
    must hand both off to detached processes and reach the dial without waiting on either.
    """
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.setenv("ITERM_SESSION_ID", _ITERM_SESSION_ID)
    other = _seed("c-myproject-7", iterm_session_id="w1t0p0:00000000-0000-0000-0000-000000000007")

    events, _ = _launch_remote_from_slow_iterm2(state_home)

    handoff = events.index(("handoff", None))
    before = events[:handoff]
    assert [e for e in before if e[0] == "sync-osascript"] == [], before
    spawns = [argv for kind, argv in before if kind == "spawn"]
    renames = [argv for argv in spawns if argv[0] == "osascript"]
    assert len(renames) == 1, spawns
    assert f'if tty of s is "{_PANE_TTY}" then' in renames[0][2]
    assert 'set name of s to "c-r-myproject-2"' in renames[0][2]
    refreshes = [argv for argv in spawns if "refresh-iterm2-sessions" in argv]
    assert len(refreshes) == 1, spawns
    assert other["id"] not in refreshes[0], "only the new record is skipped"
    err = capsys.readouterr().err
    assert "did not answer" not in err, err
    assert "refresh skipped" not in err, err


def test_given_a_deferred_refresh_when_it_runs_then_other_records_get_positions_and_the_new_one_is_skipped(
    state_home, iterm2_toml, monkeypatch
):
    """The detached refresh the launch spawns does the work the in-line refresh used to do."""
    monkeypatch.setattr(sys, "platform", "darwin")
    new = _seed("c-myproject-1", iterm_session_id="w0t0p0:00000000-0000-0000-0000-000000000001", tty="/dev/ttys001")
    _seed("c-myproject-7", iterm_session_id="w0t0p1:00000000-0000-0000-0000-000000000007")
    panes = {
        "/dev/ttys077": {"session_uuid": "FEDCBA98-0000-0000-0000-000000000000", "window": 1, "tab": 0, "pane": 2},
        "/dev/ttys011": {"session_uuid": "FEDCBA98-0000-0000-0000-000000000001", "window": 2, "tab": 0, "pane": 0},
    }
    clients = {"c-myproject-7": "/dev/ttys077", "c-myproject-1": "/dev/ttys011"}

    with (
        patch("ai_cli.iterm2._iterm_pane_tty_for_tmux_session", side_effect=lambda name: clients.get(name, "")),
        patch("ai_cli.iterm2._iterm2_panes_by_tty", return_value=panes) as lookup,
    ):
        code, _, _ = run_cli(["ai", "internal", "refresh-iterm2-sessions", new["id"]])

    assert code == 0
    assert lookup.call_args.args[0] > session_registry.REFRESH_TIMEOUT_SECONDS
    by_name = {r["name"]: r for r in _sessions(state_home)}
    assert by_name["c-myproject-7"]["iterm2"] == {**panes["/dev/ttys077"], "tty": "/dev/ttys077"}
    assert by_name["c-myproject-1"]["iterm2"]["tty"] == "/dev/ttys001"


def test_given_a_launch_outside_iterm2_when_launching_remote_then_nothing_is_renamed_or_refreshed(
    state_home, iterm2_toml, outside_iterm2
):
    _seed("c-myproject-7", iterm_session_id="w1t0p0:00000000-0000-0000-0000-000000000007")

    events, records = _launch_remote_from_slow_iterm2(state_home, in_iterm2=False)

    assert events == [("handoff", None)]
    assert records is not None


# --- T-1.4 clean-exit marking -----------------------------------------------------


def test_given_ssh_exits_zero_when_the_remote_wrapper_returns_then_the_record_is_marked_ended(
    state_home, iterm2_toml, outside_iterm2
):
    code = _launch_remote(["ai", "c", "-R", "2"], ssh_exit_codes=[0])

    assert code == 0
    (record,) = _sessions(state_home)
    assert record["ended_at"] is not None
    assert record["exit"]["cause"] == "manual_exit"
    assert record["exit"]["evidence"] == {"source": "on_clean_exit"}


@pytest.mark.parametrize(
    "exit_codes",
    [
        pytest.param([255, 255, 255], id="connection-lost-until-the-ladder-gives-up"),
        pytest.param([129, 255, 255], id="hangup-then-unreachable"),
        pytest.param([130], id="interrupted"),
    ],
)
def test_given_ssh_exits_non_zero_when_the_remote_wrapper_returns_then_the_record_stays_open(
    state_home, iterm2_toml, outside_iterm2, exit_codes
):
    code = _launch_remote(["ai", "c", "-R", "2"], ssh_exit_codes=exit_codes)

    assert code == exit_codes[-1]
    (record,) = _sessions(state_home)
    assert record["ended_at"] is None


def test_given_ssh_reconnects_then_exits_zero_when_the_wrapper_returns_then_the_record_is_marked_ended(
    state_home, iterm2_toml, outside_iterm2
):
    """A clean exit after a dropped link still means the remote session ended."""
    _launch_remote(["ai", "c", "-R", "2"], ssh_exit_codes=[255, 0])

    (record,) = _sessions(state_home)
    assert record["ended_at"] is not None


def test_given_no_record_written_when_ssh_exits_zero_then_the_launch_still_exits_cleanly(
    state_home, iterm2_toml, outside_iterm2
):
    iterm2_toml("[iterm2.persistence.tracking]\ninclude_remote = false\n")

    assert _launch_remote(["ai", "c", "-R", "2"], ssh_exit_codes=[0]) == 0
    assert not _registry_file(state_home).exists()


def _launch_remote_mosh(argv, *, vpn_active: bool, exit_code: int = 0, elapsed: float = 5.0):
    mosh_config = {
        "remote": {
            "default": "example-box",
            "machines": {
                "example-box": {
                    **_REMOTE_CONFIG["remote"]["machines"]["example-box"],
                    "transport": "mosh",
                }
            },
        }
    }
    proc = MagicMock()
    proc.pid = 42424
    proc.returncode = exit_code
    proc.poll.return_value = exit_code
    proc.wait.return_value = exit_code
    clock = iter([100.0, 100.0 + elapsed, 100.0 + elapsed])

    def mosh_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "ai":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if isinstance(cmd, (list, tuple)) and cmd and "diagnostic_file=" in str(cmd[-1]):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return _remote_preflight(cmd, **kwargs)

    with (
        patch("sys.argv", argv),
        patch("ai_cli.main.sys.platform", "linux"),
        patch("ai_cli.main.shutil.which", return_value="/usr/bin/tmux"),
        patch("ai_cli.config.load_config", return_value=mosh_config),
        patch("ai_cli.session.get_project_prefix", return_value="myproject"),
        patch("ai_cli.session.is_current_project_resolved", return_value=True),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._current_pane_tty", return_value=_PANE_TTY),
        patch("ai_cli.transport._ensure_vpn_watcher"),
        patch("ai_cli.transport._maybe_stop_vpn_watcher"),
        patch("ai_cli.event_bus.open_bus", side_effect=RuntimeError("no bus")),
        patch("ai_cli.transport._is_vpn_active", return_value=vpn_active),
        patch("ai_cli.transport.subprocess.Popen", return_value=proc),
        patch("subprocess.run", side_effect=mosh_run),
        patch("ai_cli.transport._monotonic", side_effect=lambda: next(clock, 100.0 + elapsed)),
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli()
    return exc_info.value.code


def test_given_mosh_transport_runs_ssh_under_vpn_when_ssh_exits_zero_then_the_record_is_marked_ended(
    state_home, iterm2_toml, outside_iterm2
):
    code = _launch_remote_mosh(["ai", "c", "-R", "2"], vpn_active=True, exit_code=0)

    assert code == 0
    outcome = json.loads((state_home / "ai-cli-utils" / "transport-outcomes" / "c-r-myproject-2.json").read_text())
    assert outcome["verdict"] == "clean_exit"
    assert outcome["pid"] == os.getpid()
    (record,) = _sessions(state_home)
    assert record["ended_at"] is not None
    assert record["exit"]["cause"] == "manual_exit"
    assert record["exit"]["evidence"] == {"source": "on_clean_exit"}


def test_given_mosh_transport_exits_cleanly_when_the_loop_returns_then_the_record_is_marked_ended(
    state_home, iterm2_toml, outside_iterm2
):
    code = _launch_remote_mosh(["ai", "c", "-R", "2"], vpn_active=False, exit_code=0, elapsed=20.0)

    assert code == 0
    (record,) = _sessions(state_home)
    assert record["ended_at"] is not None
    assert record["exit"]["cause"] == "manual_exit"
    assert record["exit"]["evidence"] == {"source": "on_clean_exit"}


def test_given_record_replaced_by_reattach_when_ssh_exits_zero_then_the_replacement_record_is_marked_ended(
    state_home, iterm2_toml, outside_iterm2
):
    def ssh_call_with_reattach(*_args, **_kwargs):
        original = _sessions(state_home)[0]
        replacement = session_registry.record_launch(
            kind="remote",
            name="c-r-myproject-2",
            relaunch_argv=["ai", "c", "-R", "2"],
            cwd=None,
            remote={"alias": "example-box", "session": "c-r-myproject-2"},
            tty=_PANE_TTY,
            iterm_session_id=_ITERM_SESSION_ID,
            launcher_pid=os.getpid() + 1000,
            config=_PERSISTENCE_DEFAULTS,
        )
        assert replacement is not None
        assert replacement["id"] != original["id"]
        return 0

    code = _launch_remote(["ai", "c", "-R", "2"], ssh_call=ssh_call_with_reattach)

    assert code == 0
    (record,) = _sessions(state_home)
    assert record["ended_at"] is not None
    assert record["exit"]["cause"] == "manual_exit"
    assert record["exit"]["evidence"] == {"source": "on_clean_exit"}


def test_remote_dial_argv_is_unchanged_by_tracking(state_home, iterm2_toml, outside_iterm2):
    """Bookkeeping must not alter what is dialled."""
    dialled = []

    def runner(ssh_args, cleanup_cmd, **kwargs):
        dialled.append(list(ssh_args))
        return 0

    _launch_remote(["ai", "c", "-R", "2"], runner=runner)
    iterm2_toml("[iterm2.persistence]\nenabled = false\n")
    _launch_remote(["ai", "c", "-R", "2"], runner=runner)

    assert dialled[0][0] == "ssh"
    assert dialled[0] != dialled[1]
    normalised_dials = []
    for args in dialled:
        # Only the per-launch diagnostic UUID may differ when tracking is toggled.
        ids = set(re.findall(r"(?<=/transport-errors/)[0-9a-f]{32}(?=\.stderr(?:\.agent)?\b)", args[-1]))
        assert len(ids) == 1
        remote_command = args[-1].replace(next(iter(ids)), "<launch-id>")
        normalised_dials.append([*args[:-1], remote_command])
    assert normalised_dials[0] == normalised_dials[1]


def test_given_a_clean_remote_exit_when_sessions_are_pruned_then_that_record_is_removed(
    state_home, iterm2_toml, outside_iterm2
):
    _launch_remote(["ai", "c", "-R", "2"], ssh_exit_codes=[0])
    tmux, _ = _fake_tmux_and_ssh()

    with patch("ai_cli.session_registry.subprocess.run", side_effect=tmux):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--prune"])

    assert code == 0
    assert "removed c-r-myproject-2 (remote session exited cleanly)" in out
    assert _sessions(state_home) == []


# --- T-1.3 liveness, refresh, prune: `ai iterm2 sessions` -------------------------


def _seed(name, *, kind="local", remote=None, tty="", iterm_session_id=None, launcher_pid=0):
    record = session_registry.record_launch(
        kind=kind,
        name=name,
        relaunch_argv=["ai", "c", name],
        cwd=None,
        remote=remote,
        tty=tty,
        iterm_session_id=iterm_session_id,
        launcher_pid=launcher_pid,
        config=_PERSISTENCE_DEFAULTS,
    )

    assert record is not None
    return record


def _fake_tmux_and_ssh(*, live_local=(), clients=None, remote_answers=None, remote_migrations=None):
    """Stand in for tmux (local) and ssh (remote probe).

    ``live_local``: local session names tmux reports as existing. ``clients``: session ->
    the client tty `tmux list-clients` reports. ``remote_answers``: remote session ->
    the exit code the probe's ssh returns. ``remote_migrations``: optional iterable of
    ``(old, new)`` pairs returned when the remote migration ledger is queried.
    """
    calls: list[list[str]] = []
    clients = clients or {}
    remote_answers = remote_answers or {}
    ledger_bytes = "\n".join(json.dumps({"old": old, "new": new}) for old, new in (remote_migrations or ())).encode(
        "utf-8"
    )

    def run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["tmux", "has-session"]:
            alive = cmd[3].removeprefix("=") in live_local
            return subprocess.CompletedProcess(cmd, 0 if alive else 1, b"", b"" if alive else b"can't find session")
        if cmd[:2] == ["tmux", "list-clients"]:
            tty = clients.get(cmd[3], "")
            return subprocess.CompletedProcess(cmd, 0 if tty else 1, f"{tty}\n" if tty else "", "")
        if cmd[0] == "ssh":
            if "session-migrations.jsonl" in cmd[-1]:
                return subprocess.CompletedProcess(cmd, 0, ledger_bytes, b"")
            session = shlex.split(cmd[-1])[-1].removeprefix("=")
            return subprocess.CompletedProcess(cmd, remote_answers.get(session, 255), b"", b"")
        raise AssertionError(f"unexpected command {cmd}")

    return run, calls


def test_given_a_dead_and_a_detached_local_session_when_pruned_then_only_the_dead_record_is_removed(state_home):
    _seed("c-myproject-1")
    _seed("c-myproject-2")
    # c-myproject-2 exists with no client attached: it is alive.
    tmux, _ = _fake_tmux_and_ssh(live_local={"c-myproject-2"}, clients={})

    with patch("ai_cli.session_registry.subprocess.run", side_effect=tmux):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--prune"])

    assert code == 0
    assert "removed c-myproject-1 (tmux session no longer exists)" in out
    assert [r["name"] for r in _sessions(state_home)] == ["c-myproject-2"]


def test_given_tmux_cannot_be_run_when_pruned_then_no_local_record_is_removed(state_home, monkeypatch):
    """An unanswered question is not proof of death."""
    _seed("c-myproject-1")
    # Even a complete absence proof cannot replace prune's required tmux reply.
    monkeypatch.setattr("psutil.process_iter", lambda *args, **kwargs: iter(()))

    with patch("ai_cli.session_registry.subprocess.run", side_effect=FileNotFoundError("tmux")):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "-p"])

    assert code == 0
    assert "nothing to prune" in out
    assert [r["name"] for r in _sessions(state_home)] == ["c-myproject-1"]


def test_given_remote_records_when_pruned_without_probe_then_only_a_cleanly_ended_one_is_removed(state_home):
    ended = _seed("c-r-myproject-1", kind="remote", remote={"alias": "example-box", "session": "c-r-myproject-1"})
    _seed("c-r-myproject-2", kind="remote", remote={"alias": "example-box", "session": "c-r-myproject-2"})
    session_registry.mark_ended(ended["id"])
    tmux, calls = _fake_tmux_and_ssh()

    with patch("ai_cli.session_registry.subprocess.run", side_effect=tmux):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--prune"])

    assert code == 0
    assert "removed c-r-myproject-1 (remote session exited cleanly)" in out
    assert [r["name"] for r in _sessions(state_home)] == ["c-r-myproject-2"]
    assert not [c for c in calls if c[0] == "ssh"], "no remote host is dialled without --probe-remote"


def test_given_probe_remote_when_pruned_then_only_a_session_the_remote_tmux_denies_is_removed(state_home):
    for n in (1, 2, 3):
        _seed(f"c-r-myproject-{n}", kind="remote", remote={"alias": "example-box", "session": f"c-r-myproject-{n}"})
    # 1: remote tmux has it. 2: remote tmux says no such session. 3: ssh itself failed.
    tmux, calls = _fake_tmux_and_ssh(
        remote_answers={"c-r-myproject-1": 0, "c-r-myproject-2": 1, "c-r-myproject-3": 255}
    )

    with patch("ai_cli.session_registry.subprocess.run", side_effect=tmux):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--prune", "--probe-remote"], config=_REMOTE_CONFIG)

    assert code == 0
    assert "removed c-r-myproject-2 (remote probe found no such tmux session)" in out
    assert [r["name"] for r in _sessions(state_home)] == ["c-r-myproject-1", "c-r-myproject-3"]
    ssh_calls = [c for c in calls if c[0] == "ssh"]
    has_session_calls = [c for c in ssh_calls if "has-session" in c[-1]]
    assert len(has_session_calls) == 3
    assert "exampleuser@192.0.2.10" in has_session_calls[0]


def test_given_remote_session_renamed_on_host_when_pruned_with_probe_remote_then_record_is_kept_and_updated(
    state_home,
):
    _seed("c-r-myproject-1", kind="remote", remote={"alias": "example-box", "session": "c-r-myproject-1"})
    tmux, _ = _fake_tmux_and_ssh(
        remote_answers={"c-r-myproject-1": 1, "c-r-myproject-22": 0},
        remote_migrations=[("myproject-1", "myproject-22")],
    )

    with patch("ai_cli.session_registry.subprocess.run", side_effect=tmux):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--prune", "--probe-remote"], config=_REMOTE_CONFIG)

    assert code == 0
    assert "nothing to prune" in out
    sessions = _sessions(state_home)
    assert len(sessions) == 1
    assert sessions[0]["name"] == "c-r-myproject-22"
    assert sessions[0]["remote"]["session"] == "c-r-myproject-22"
    assert sessions[0]["relaunch_argv"] == ["ai", "c", "c-r-myproject-22"]


def test_given_remote_tmux_version_mismatch_when_probed_then_retries_with_local_bin_on_path(state_home):
    _seed("c-r-myproject-1", kind="remote", remote={"alias": "example-box", "session": "c-r-myproject-1"})
    seen_commands: list[str] = []

    def fake_run(cmd, *args, **kwargs):
        seen_commands.append(cmd[-1])
        if "$HOME/.local/bin" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return subprocess.CompletedProcess(cmd, 1, b"", b"server exited unexpectedly")

    with patch("ai_cli.session_registry.subprocess.run", side_effect=fake_run):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--prune", "--probe-remote"], config=_REMOTE_CONFIG)

    assert code == 0
    assert "nothing to prune" in out
    assert [r["name"] for r in _sessions(state_home)] == ["c-r-myproject-1"]
    assert len(seen_commands) == 2
    assert seen_commands[0].startswith("tmux has-session ")
    assert 'PATH="$HOME/.local/bin:$PATH"' in seen_commands[1]


def test_given_probe_remote_without_prune_when_invoked_then_it_is_a_usage_error(state_home):
    code, _, err = run_cli(["ai", "iterm2", "sessions", "--probe-remote"])

    assert code == 1
    assert "requires -p/--prune" in err


def _pane_listing(*rows):
    return "".join("\t".join(str(field) for field in row) + "\n" for row in rows)


def test_given_records_when_refreshed_on_macos_then_positions_follow_the_live_ttys_in_one_applescript_pass(
    state_home, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "darwin")
    _seed("c-myproject-1", iterm_session_id="w0t0p0:00000000-0000-0000-0000-000000000001", tty="/dev/ttys001")
    _seed(
        "c-r-myproject-2",
        kind="remote",
        remote={"alias": "example-box", "session": "c-r-myproject-2"},
        iterm_session_id="w0t1p0:00000000-0000-0000-0000-000000000002",
        tty="/dev/ttys002",
        launcher_pid=4242,
    )
    stale = _seed("c-myproject-3", iterm_session_id="w0t2p0:00000000-0000-0000-0000-000000000003", tty="/dev/ttys003")
    tmux, _ = _fake_tmux_and_ssh(clients={"c-myproject-1": "/dev/ttys011", "c-myproject-3": "/dev/ttys099"})
    launcher = MagicMock()
    launcher.create_time.return_value = 0.0
    launcher.terminal.return_value = "/dev/ttys012"
    listing = _pane_listing(
        (1, 0, 0, "/dev/ttys011", "AAAAAAAA-0000-0000-0000-000000000011"),
        (1, 2, 1, "/dev/ttys012", "AAAAAAAA-0000-0000-0000-000000000012"),
    )
    applescript_passes = []

    def run(cmd, *args, **kwargs):
        if cmd[0] == "osascript":
            applescript_passes.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, listing, "")
        return tmux(cmd, *args, **kwargs)

    with (
        patch("ai_cli.iterm2.subprocess.run", side_effect=run),
        patch("psutil.Process", return_value=launcher) as process,
    ):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--refresh"])

    assert code == 0
    assert "refreshed 2 of 3 recorded position(s)" in out
    assert len(applescript_passes) == 1
    assert applescript_passes[0]["timeout"] == session_registry.REFRESH_TIMEOUT_SECONDS
    process.assert_called_once_with(4242)
    by_name = {r["name"]: r for r in _sessions(state_home)}
    assert by_name["c-myproject-1"]["iterm2"] == {
        "session_uuid": "AAAAAAAA-0000-0000-0000-000000000011",
        "window": 1,
        "tab": 0,
        "pane": 0,
        "tty": "/dev/ttys011",
    }
    assert by_name["c-r-myproject-2"]["iterm2"]["tty"] == "/dev/ttys012"
    assert (by_name["c-r-myproject-2"]["iterm2"]["tab"], by_name["c-r-myproject-2"]["iterm2"]["pane"]) == (2, 1)
    assert by_name["c-myproject-3"]["iterm2"] == stale["iterm2"], "a tty iTerm2 does not show keeps its position"
    assert by_name["c-myproject-3"]["refreshed_at"] == stale["refreshed_at"]


def test_given_iterm2_does_not_answer_when_refreshed_then_skip_is_reported_exit_0_and_registry_unchanged(
    state_home, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "darwin")
    _seed("c-myproject-1", iterm_session_id="w0t0p0:00000000-0000-0000-0000-000000000001", tty="/dev/ttys001")
    before = _registry_file(state_home).read_bytes()
    tmux, _ = _fake_tmux_and_ssh(clients={"c-myproject-1": "/dev/ttys011"})

    def run(cmd, *args, **kwargs):
        if cmd[0] == "osascript":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return tmux(cmd, *args, **kwargs)

    with patch("ai_cli.iterm2.subprocess.run", side_effect=run):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "--refresh"])

    assert code == 0
    assert f"refresh skipped (iTerm2 did not answer in {session_registry.REFRESH_TIMEOUT_SECONDS}s)" in out
    assert _registry_file(state_home).read_bytes() == before


def test_given_a_non_macos_platform_when_refreshed_then_it_is_skipped_and_nothing_is_run(state_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    _seed("c-myproject-1")

    with patch("ai_cli.iterm2.subprocess.run", side_effect=AssertionError("nothing may be run")):
        code, out, _ = run_cli(["ai", "iterm2", "sessions", "-r"])

    assert code == 0
    assert "refresh skipped (iTerm2 is macOS-only)" in out


def test_given_records_when_listed_as_json_then_the_registry_is_printed_unredacted_and_exit_is_0(state_home):
    _seed("c-myproject-1", iterm_session_id=_ITERM_SESSION_ID, tty=_PANE_TTY)
    _seed("c-r-myproject-2", kind="remote", remote={"alias": "example-box", "session": "c-r-myproject-2"})

    code, out, _ = run_cli(["ai", "iterm2", "sessions", "--json"])

    assert code == 0
    assert json.loads(out) == json.loads(_registry_file(state_home).read_text(encoding="utf-8"))


def test_given_prune_and_json_when_invoked_then_stdout_stays_valid_json(state_home):
    _seed("c-myproject-1")
    tmux, _ = _fake_tmux_and_ssh()

    with patch("ai_cli.session_registry.subprocess.run", side_effect=tmux):
        code, out, err = run_cli(["ai", "iterm2", "sessions", "-p", "-j"])

    assert code == 0
    assert json.loads(out)["sessions"] == []
    assert "removed c-myproject-1" in err


def test_given_no_registry_when_listed_then_it_says_so_and_creates_nothing(state_home):
    code, out, _ = run_cli(["ai", "iterm2", "sessions"])

    assert code == 0
    assert "no sessions recorded" in out
    assert not state_home.exists()


def test_given_a_corrupt_registry_when_listed_then_the_error_names_the_file(state_home):
    _registry_file(state_home).parent.mkdir(parents=True)
    _registry_file(state_home).write_text("{not json", encoding="utf-8")

    code, _, err = run_cli(["ai", "iterm2", "sessions"])

    assert code == 1
    assert "iterm2-sessions.json is not valid JSON" in err


# --- Exit causes -----------------------------------------------------------------


def _schema_1_record(name):
    """A record as schema 1 wrote it: no ``exit`` and no ``boot_id``."""
    return {
        "id": f"id-{name}",
        "kind": "local",
        "name": name,
        "relaunch_argv": ["ai", "c", name],
        "cwd": None,
        "remote": None,
        "iterm2": None,
        "launched_at": "2026-01-01T09:00:00Z",
        "refreshed_at": "2026-01-01T09:00:00Z",
        "launcher_pid": None,
        "ended_at": None,
    }


def _write_schema_1(state_home, *records):
    path = _registry_file(state_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"schema": 1, "machine": "test", "sessions": list(records)})
    path.write_text(text, encoding="utf-8")
    return text


def test_given_a_schema_1_registry_when_listed_then_every_record_reads_exit_null_and_the_file_is_not_rewritten(
    state_home,
):
    original = _write_schema_1(state_home, _schema_1_record("c-myproject-1"), _schema_1_record("c-myproject-2"))

    code, out, err = run_cli(["ai", "iterm2", "sessions", "--json"])

    assert (code, err) == (0, "")
    assert [r["exit"] for r in json.loads(out)["sessions"]] == [None, None]
    assert _registry_file(state_home).read_text(encoding="utf-8") == original


def test_given_a_schema_1_registry_when_an_exit_is_recorded_then_the_file_is_rewritten_as_schema_2(state_home):
    _write_schema_1(state_home, _schema_1_record("c-myproject-1"), _schema_1_record("c-myproject-2"))

    code, _, _ = run_cli(["ai", "iterm2", "sessions", "--record-exit", "c-myproject-1", "--cause", "manual_exit"])

    assert code == 0
    doc = json.loads(_registry_file(state_home).read_text(encoding="utf-8"))
    assert doc["schema"] == 2
    assert doc["sessions"][0]["exit"]["cause"] == "manual_exit"
    assert doc["sessions"][1]["exit"] is None


def test_given_a_registry_newer_than_this_version_when_read_then_the_error_names_both_schemas(state_home):
    path = _registry_file(state_home)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": 3, "machine": "test", "sessions": []}), encoding="utf-8")

    code, _, err = run_cli(["ai", "iterm2", "sessions"])

    assert code == 1
    assert "has schema 3" in err


def test_given_a_recorded_session_when_record_exit_is_called_then_the_record_carries_cause_time_and_evidence(
    state_home,
):
    _seed("c-myproject-1")
    _seed("c-myproject-2")

    code, out, _ = run_cli(
        [
            "ai",
            "iterm2",
            "sessions",
            "--record-exit",
            "c-myproject-1",
            "--cause",
            "manual_exit",
            "--evidence",
            '{"reason": "prompt_input_exit"}',
        ]
    )

    assert code == 0
    assert "c-myproject-1: exit recorded (cause=manual_exit)" in out
    first, second = _sessions(state_home)
    assert first["exit"]["cause"] == "manual_exit"
    assert first["exit"]["evidence"] == {"reason": "prompt_input_exit"}
    assert first["exit"]["at"].endswith("Z")
    assert first["ended_at"] is not None
    assert second["exit"] is None
    assert second["ended_at"] is None


def test_given_a_record_id_when_record_exit_is_called_then_that_record_is_the_one_marked(state_home):
    record = _seed("c-myproject-1")

    code, _, _ = run_cli(["ai", "iterm2", "sessions", "--record-exit", record["id"], "--cause", "host_reboot"])

    assert code == 0
    assert _sessions(state_home)[0]["exit"]["cause"] == "host_reboot"


def test_given_no_such_session_when_record_exit_is_called_then_it_fails_naming_it_and_writes_nothing(state_home):
    _seed("c-myproject-1")
    before = _registry_file(state_home).read_bytes()

    code, _, err = run_cli(["ai", "iterm2", "sessions", "--record-exit", "c-other-9", "--cause", "manual_exit"])

    assert code == 1
    assert "no recorded session named c-other-9" in err
    assert _registry_file(state_home).read_bytes() == before


@pytest.mark.parametrize(
    ("args", "message"),
    [
        pytest.param(["--record-exit", "c-myproject-1"], "--cause", id="cause-missing"),
        pytest.param(["--cause", "manual_exit"], "--record-exit", id="cause-without-record-exit"),
        pytest.param(["--record-exit", "c-myproject-1", "--cause", "reboot"], "reboot", id="cause-not-a-class"),
        pytest.param(
            ["--record-exit", "c-myproject-1", "--cause", "manual_exit", "--evidence", "{not json"],
            "--evidence",
            id="evidence-not-json",
        ),
        pytest.param(
            ["--record-exit", "c-myproject-1", "--cause", "manual_exit", "--evidence", "[1]"],
            "--evidence",
            id="evidence-not-an-object",
        ),
        pytest.param(
            ["--record-exit", "c-myproject-1", "--cause", "manual_exit", "--prune"], "--prune", id="with-prune"
        ),
    ],
)
def test_given_a_malformed_record_exit_when_invoked_then_it_is_a_usage_error_and_nothing_is_written(
    state_home, args, message
):
    _seed("c-myproject-1")
    before = _registry_file(state_home).read_bytes()

    code, _, err = run_cli(["ai", "iterm2", "sessions", *args])

    assert code == 1
    assert message in err
    assert _registry_file(state_home).read_bytes() == before


def test_given_linux_when_the_boot_identity_is_read_then_it_comes_from_the_kernel_boot_id_file(tmp_path, monkeypatch):
    boot_file = tmp_path / "boot_id"
    boot_file.write_text("6724abcd-0000\n", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(session_registry, "LINUX_BOOT_ID_PATH", boot_file)

    assert _REAL_CURRENT_BOOT_ID() == "6724abcd-0000"
    boot_file.unlink()
    assert _REAL_CURRENT_BOOT_ID() is None


def test_given_macos_when_the_boot_identity_is_read_then_it_asks_sysctl_for_the_boot_session_uuid(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []

    def run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="A1B2-C3\n", stderr="")

    with patch("ai_cli.session_registry.subprocess.run", side_effect=run):
        assert _REAL_CURRENT_BOOT_ID() == "A1B2-C3"
    assert calls == [["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]]

    with patch("ai_cli.session_registry.subprocess.run", side_effect=OSError("no sysctl")):
        assert _REAL_CURRENT_BOOT_ID() is None


def test_given_another_platform_when_the_boot_identity_is_read_then_it_is_none_and_runs_nothing(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")

    with patch("ai_cli.session_registry.subprocess.run", side_effect=AssertionError("ran a program")):
        assert _REAL_CURRENT_BOOT_ID() is None
