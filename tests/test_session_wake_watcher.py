"""Per-session wake windows are detached from the agent and retry every exit."""

import json
import shlex
import shutil
import subprocess
import sys
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import fake_agent_wake
import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from launch_naming import stub_identity, titled

from ai_cli import main, retry
from ai_cli.session_launch import agy_once as launch_agy_once
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_launch import identity as launch_identity
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import remote as launch_remote
from ai_cli.session_launch import terminal as launch_terminal

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

TITLE = titled("myproject-tst")


@pytest.fixture
def launch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class LaunchSys:
        platform = "linux"

        def __getattr__(self, name):
            return getattr(sys, name)

    # Model a tmux-capable host even when the test runner is on Windows.
    launch_sys = LaunchSys()
    for module in (
        main,
        launch_terminal,
        launch_engine_command,
        launch_remote,
        launch_agy_once,
        launch_identity,
        session_launch,
    ):
        monkeypatch.setattr(module, "sys", launch_sys)
    # Privilege detection must match the modeled host, not the runner's OS APIs.
    monkeypatch.setattr(launch_engine_command, "_is_root", lambda: False)
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: "tmux" if name == "tmux" else which(name))
    agent_wake = fake_agent_wake.install(tmp_path / "watcher tools", "")
    state = SimpleNamespace(
        mode="session",
        enabled=True,
        existing=False,
        failure=None,
        calls=[],
        execs=[],
        agent_wake=agent_wake,
        generation="",
        active_window="main",
        renames=[],
    )

    def fake_run(argv, **kwargs):
        state.calls.append((argv, kwargs))
        stdout = ""
        stderr = ""
        code = 0
        if argv[:2] == [str(agent_wake), "service"]:
            assert argv[2:] == ["show", "--json"]
            if isinstance(state.failure, Exception):
                raise state.failure
            code = 1 if state.failure == "exit" else 0
            answer = {**fake_agent_wake.shape("show-session"), "enabled": state.enabled, "mode": state.mode}
            stdout = "invalid" if state.failure == "json" else json.dumps(answer, sort_keys=True)
        elif argv[0] == "tmux":
            if argv[1] == "-V":
                stdout = "tmux 3.7c"
            elif argv[1] == "has-session":
                code = 0 if state.existing else 1
                # Real tmux names the missing session; an unexplained failure means "unknown".
                stderr = "" if state.existing else "can't find session: c-myproject-tst-ada"
            elif argv[1] == "new-session":
                stdout = "$1\n"
            elif argv[1] == "set-option" and "@ai_cli_session_generation" in argv:
                state.generation = argv[-1]
            elif argv[1] == "display-message":
                if argv[-1] == "#{version}":
                    stdout = "3.7c"
                elif argv[-1] == "#{session_id}":
                    stdout = "$1"
                elif argv[-1] == "#{window_name}":
                    stdout = state.active_window
                elif "@ai_cli_session_generation" in argv[-1]:
                    stdout = f"$1\tc-myproject-tst-ada\t{state.generation}"
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def fake_execvp(file, argv):
        state.execs.append(argv)
        raise SystemExit(0)

    def invoke(**overrides):
        options = {
            "engine": "c",
            "name": "1",
            "resume": False,
            "once": False,
            "bare": False,
            "notify": False,
            "sandbox": False,
            "no_worktree": True,
            "remote": False,
            "project": "",
            "is_remote": False,
            "project_prefix_override": "myproject",
            "extra_args": [],
            "config": {"worktree": {"enabled": False}},
        }
        options.update(overrides)
        with (
            patch("ai_cli.main.subprocess.run", side_effect=fake_run),
            patch("ai_cli.main.os.execvp", side_effect=fake_execvp),
            stub_identity("c", TITLE),
            patch("ai_cli.session_launch.terminal._pty_handoff", return_value=launch_terminal._exec_handoff),
            patch("ai_cli.session_launch.terminal._session_shell_or_exit", return_value="sh"),
            patch(
                "ai_cli.session_launch.terminal._agent_wake",
                return_value=None if state.agent_wake is None else str(state.agent_wake),
            ),
            patch("ai_cli.config.validate_registry_completeness", return_value=True),
            patch("ai_cli.config.get_current_project_name", return_value="myproject"),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.trust.ensure_workspace_trusted"),
            patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
            patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
            patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
            patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
            patch("ai_cli.iterm2._rename_tmux_window", side_effect=lambda *args: state.renames.append(args)),
        ):
            if options.get("detached"):
                # A detached launch returns once its session exists; it never exits.
                session_launch._do_session_launch(**options)
            else:
                with pytest.raises(SystemExit) as exited:
                    session_launch._do_session_launch(**options)
                assert exited.value.code == 0
        return [argv for argv, _ in state.calls if argv[:2] == ["tmux", "new-window"]]

    state.invoke = invoke
    return state


@pytest.mark.parametrize("mode", ["session", "both"])
def test_given_session_mode_when_launching_then_one_detached_watcher_targets_slug(launch, mode):
    launch.mode = mode
    windows = launch.invoke()
    assert len(windows) == 1
    assert windows[0][:10] == ["tmux", "new-window", "-d", "-t", "$1:", "-n", "wake-watch", "sh", "-c", windows[0][-1]]
    assert "watch --session myproject-tst-ada" in windows[0][-1]
    shows = [(argv, kw) for argv, kw in launch.calls if "show" in argv]
    assert len(shows) == 1
    assert shows[0][1]["timeout"] == retry.shipped_table()["wake_sidecar"]["timeout_seconds"]
    assert shows[0][0] == [str(launch.agent_wake), "service", "show", "--json"]
    assert shlex.split(windows[0][-1].removeprefix("while :; do ").split("; sleep 2")[0]) == [
        str(launch.agent_wake),
        "service",
        "watch",
        "--session",
        "myproject-tst-ada",
    ]


@pytest.mark.parametrize(("mode", "enabled"), [("machine", True), ("session", False), ("invalid", True)])
def test_given_inactive_session_mode_when_launching_then_no_watcher_window(launch, mode, enabled):
    launch.mode, launch.enabled = mode, enabled
    assert launch.invoke() == []


@pytest.mark.parametrize("failure", ["exit", "json", OSError(), subprocess.TimeoutExpired("show", 3)])
def test_given_failed_show_when_launching_then_no_watcher_window(launch, failure):
    launch.failure = failure
    assert launch.invoke() == []


@pytest.mark.parametrize("options", [{"is_remote": True}, {"bare": True}])
def test_given_excluded_launch_when_launching_then_no_watcher_query(launch, options):
    assert launch.invoke(**options) == []
    assert not any("show" in argv for argv, _ in launch.calls)


def test_given_existing_session_when_reattaching_then_no_watcher_query(launch):
    launch.existing = True
    assert launch.invoke() == []
    assert not any("show" in argv for argv, _ in launch.calls)
    assert launch.renames == [("c-myproject-tst-ada", "myproject-tst-ada")]


def test_given_selected_watcher_when_reattaching_then_keeps_window_name(launch):
    launch.existing = True
    launch.active_window = "wake-watch"
    assert launch.invoke() == []
    assert launch.renames == []
    assert not any("show" in argv for argv, _ in launch.calls)


def test_given_windows_when_launching_then_no_watcher_query(launch):
    class WindowsSys:
        platform = "win32"

        def __getattr__(self, name):
            return getattr(sys, name)

    windows_sys = WindowsSys()
    with ExitStack() as stack:
        for module in (
            main,
            launch_terminal,
            launch_engine_command,
            launch_remote,
            launch_agy_once,
            launch_identity,
            session_launch,
        ):
            stack.enter_context(patch.object(module, "sys", windows_sys))
        assert launch.invoke() == []
    assert not any("show" in argv for argv, _ in launch.calls)


def test_given_once_launch_when_starting_then_watcher_precedes_attach(launch):
    windows = launch.invoke(once=True)
    assert len(windows) == 1
    assert windows[0][4] == "=c-myproject-tst-ada:"
    creation = next(argv for argv, _ in launch.calls if argv[:2] == ["tmux", "new-session"])
    assert "-d" in creation
    assert launch.calls.index(next(call for call in launch.calls if call[0] == creation)) < launch.calls.index(
        next(call for call in launch.calls if call[0] == windows[0])
    )
    assert launch.execs == [["tmux", "attach-session", "-t", "=c-myproject-tst-ada"]]
    assert sum("show" in argv for argv, _ in launch.calls) == 1


@pytest.mark.parametrize("options", [{"once": True}, {"bare": True}])
def test_given_host_without_getuid_when_launching_then_fixture_models_unprivileged_host(launch, monkeypatch, options):
    monkeypatch.delattr(main.os, "getuid", raising=False)
    windows = launch.invoke(**options)
    assert len(windows) == (0 if options.get("bare") else 1)


@pytest.mark.parametrize("mode", ["machine", "session"])
def test_given_no_session_watcher_when_once_launching_then_preserves_attached_creation(launch, mode):
    launch.mode = mode
    launch.enabled = mode == "machine"
    assert launch.invoke(once=True) == []
    assert launch.execs[0][:2] == ["tmux", "new-session"]
    assert "-d" not in launch.execs[0]
    assert not any(argv[:2] == ["tmux", "new-session"] for argv, _ in launch.calls)


@pytest.mark.parametrize(("mode", "enabled"), [("session", True), ("both", True), ("session", False)])
def test_given_local_mode_without_implementation_when_launching_then_skips_watcher(launch, mode, enabled):
    launch.agent_wake = None
    assert launch.invoke(config={"sidecar": {"mode": mode, "enabled": enabled}}) == []
    assert not any("show" in argv for argv, _ in launch.calls)


@pytest.mark.skipif(shutil.which("sh") is None, reason="requires a POSIX shell")
@pytest.mark.parametrize("exit_code", [0, 7])
def test_given_watcher_exit_when_window_loop_runs_then_restarts_within_two_seconds(launch, tmp_path, exit_code):
    """Execute the exact window loop; fake sleep records delays and bounds retries."""
    starts = tmp_path / "starts"
    fake_agent_wake.install(
        launch.agent_wake.parent,
        "import pathlib, sys\n"
        f"with pathlib.Path({str(starts)!r}).open('a') as log:\n"
        "    log.write(repr(sys.argv[1:]) + '\\n')\n"
        f"sys.exit({exit_code})\n",
    )
    loop = launch.invoke()[0][-1]
    pauses = tmp_path / "pauses"
    # This substitutes only the clock delay, keeping the generated loop intact.
    clock = (
        "count=0; sleep() { "
        f"printf '%s\\n' \"$1\" >> {shlex.quote(str(pauses))}; "
        'count=$((count + 1)); if [ "$count" -ge 3 ]; then exit 0; fi; }; '
    )
    completed = subprocess.run(["sh", "-c", clock + loop], capture_output=True, text=True, timeout=5, check=False)
    assert completed.returncode == 0, completed.stderr
    assert starts.read_text().splitlines() == ["['service', 'watch', '--session', 'myproject-tst-ada']"] * 3
    assert [float(value) for value in pauses.read_text().splitlines()] == [2, 2, 2]


_SHOW_HANGS_ONCE = """\
import json, pathlib, time
counter = pathlib.Path(__file__).with_name("show-calls")
n = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(n))
if n == 1:
    time.sleep(30)
print(json.dumps({"enabled": True, "mode": "session"}))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="the session wake watcher is POSIX-only")
def test_given_a_show_lookup_that_times_out_once_when_resolving_the_watcher_then_it_is_retried_and_found(
    tmp_path, monkeypatch
):
    agent_wake = fake_agent_wake.install(tmp_path / "hub", _SHOW_HANGS_ONCE)
    config = tmp_path / "user-config" / "ai-cli-utils" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[retry.wake_sidecar]\ntimeout_seconds = 1\nmax_timeout_seconds = 5\ndelay_seconds = 0\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "user-config"))

    with patch("ai_cli.session_launch.terminal._agent_wake", return_value=str(agent_wake)):
        loop = launch_terminal._session_wake_watch_loop({}, "myproject-tst-ada")

    assert (agent_wake.parent / "show-calls").read_text() == "2"
    assert loop is not None
    assert "watch --session myproject-tst-ada" in loop
