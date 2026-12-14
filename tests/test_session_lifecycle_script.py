"""Run the generated lifecycle functions and final-exit supervisor path."""

import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import posix_shell
import pytest
from process_wait import scaled

from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli.session_lifecycle_script import lifecycle_command, session_state_functions
from ai_cli.session_script import get_engine_script


@pytest.fixture
def shell_environment(tmp_path, monkeypatch):
    shell = posix_shell.bash()
    if shell is None:
        pytest.skip("bash is unavailable")
    name = "c-session-1"
    state.register(name, recipe={"argv": ["ai", "c", "1"], "cwd": str(tmp_path)}, host="host-a")
    generation = state.begin(name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ai = bin_dir / "ai"
    bootstrap = (
        "from ai_cli import session_registry as registry; registry.current_boot_id = lambda: 'test-boot'; "
        "from ai_cli.main import cli; cli()"
    )
    ai.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(bootstrap)} "$@"\n')
    ai.chmod(0o755)
    # No real terminal, manager, agent or tmux is reached by these tests.
    tmux = bin_dir / "tmux"
    tmux.write_text("#!/bin/sh\nexit 1\n")
    tmux.chmod(0o755)

    def fixed_boot_command(path):
        command = lifecycle_command(path)
        command[-1] = command[-1].replace(
            "from ai_cli.main import cli", "registry.current_boot_id = lambda: 'test-boot'; from ai_cli.main import cli"
        )
        return command

    monkeypatch.setattr("ai_cli.session_lifecycle_script.lifecycle_command", fixed_boot_command)
    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "AI_CLI_RUN_GENERATION": generation,
        "ZDOTDIR": str(tmp_path),
    }
    return shell, env, name, tmp_path


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
def test_given_status_77_when_supervisor_returns_then_manual_exit_is_persisted(shell_environment):
    shell, env, name, tmp_path = shell_environment
    child = registry.registry_path().parent / "sessions" / f"{name}.sh"
    child.parent.mkdir(parents=True)
    child.write_text("#!/bin/sh\nexit 77\n")
    script = tmp_path / "supervisor.sh"
    script.write_text(
        get_engine_script("c", "session-1", name, "c-session-", "myproject", worktree_dir=str(tmp_path)),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [shell, str(script)], env=env, capture_output=True, text=True, check=False, timeout=scaled(20)
    )
    assert completed.returncode == 0, completed.stderr
    record = registry.load_registry()["sessions"][0]
    assert record["run_state"] == "exited"
    assert record["supervisor_exit"]["cause"] == "manual_exit"


def test_given_persistence_failure_when_final_exit_retries_then_no_agent_is_started(shell_environment, monkeypatch):
    shell, env, name, tmp_path = shell_environment
    fake = tmp_path / "bin" / "fake_ai.py"
    count = tmp_path / "attempts"
    # A Python helper runs on every platform; an extensionless shell script cannot be executed on Windows.
    fake.write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        f"count = Path({count.as_posix()!r})\n"
        "args = sys.argv[1:]\n"
        'if len(args) > 1 and args[1] == "mark":\n'
        "    attempts = (int(count.read_text()) if count.exists() else 0) + 1\n"
        "    count.write_text(str(attempts))\n"
        "    if attempts < 3:\n"
        "        sys.exit(1)\n"
        'sys.exit(subprocess.call([sys.executable, "-m", "ai_cli.main", *args]))\n'
    )
    monkeypatch.setattr(
        "ai_cli.session_lifecycle_script.lifecycle_command",
        lambda _path: [Path(sys.executable).as_posix(), fake.as_posix()],
    )
    monkeypatch.setattr(
        "ai_cli.session_lifecycle_script.persistence_settings",
        lambda _cfg: {
            "deadline_seconds": scaled(90),
            "command_timeout_seconds": scaled(30),
            "backoff_seconds": 0.25,
            "max_backoff_seconds": 2.0,
        },
    )
    body = (
        session_state_functions(name)
        + f'\ntmux_session={name}\n_ai_state_dir={shlex.quote(str(registry.registry_path().parent))}\n_ai_emit() {{ printf "%s\\n" "$*"; }}\n_ai_persist_exit manual_exit \'{{}}\'\nprintf shell-returned\n'
    )
    completed = subprocess.run(
        [shell, "-c", body], env=env, capture_output=True, text=True, check=False, timeout=scaled(120)
    )
    assert completed.returncode == 0, completed.stderr
    assert count.read_text() == "3"
    assert completed.stderr.count("retrying") == 2
    assert completed.stdout.endswith("shell-returned")
    assert state.run_state(registry.load_registry()["sessions"][0]) == "exited"


def test_given_missing_registration_when_running_mark_attempted_then_agent_start_is_refused(shell_environment):
    shell, env, _, _ = shell_environment
    body = (
        session_state_functions("missing")
        + "\ntmux_session=missing\n_ai_mark_running || exit 76\nprintf agent-started\n"
    )
    result = subprocess.run(
        [shell, "-c", body], env=env, capture_output=True, text=True, check=False, timeout=scaled(20)
    )
    assert result.returncode == 76
    assert "agent-started" not in result.stdout


def test_given_generated_supervisor_when_failed_start_stops_then_unknown_cause_is_written():
    script = get_engine_script("c", "session-1", "c-session-1", "c-session-", "myproject")
    assert '_ai_persist_exit unknown \'{"reason":"three consecutive agent exits"}\'' in script
    assert (
        """_ai_persist_exit unknown '{"reason":"agent exited too quickly","status":'"$agent_exit_code"'}'""" in script
    )
    assert script.index("_ai_mark_running || exit 76") < script.index('publish-session-event "$tmux_session" "started"')


@pytest.mark.parametrize("status", ["running", "exited"])
def test_given_no_python_on_path_when_lifecycle_marks_then_state_is_persisted(shell_environment, status):
    shell, env, name, tmp_path = shell_environment
    env["PATH"] = str(tmp_path / "bin")
    body = (
        session_state_functions(name)
        + f"\ntmux_session={name}\n_ai_state_dir={shlex.quote(str(registry.registry_path().parent))}\n"
        + ("_ai_mark_running" if status == "running" else "_ai_persist_exit manual_exit '{}' ")
    )
    result = subprocess.run(
        [shell, "-c", body], env=env, capture_output=True, text=True, check=False, timeout=scaled(20)
    )
    assert result.returncode == 0, result.stderr
    record = registry.load_registry()["sessions"][0]
    assert record["run_state"] == status
    if status == "exited":
        assert record["supervisor_exit"]["cause"] == "manual_exit"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor signals")
@pytest.mark.parametrize("action", ["term", "cleanup"])
def test_running_supervisor_when_teardown_runs_then_exit_is_persisted(shell_environment, action):
    from process_ownership import reap, spawn_owned, spawn_owned_sleeper

    shell, env, name, tmp_path = shell_environment
    generation = env["AI_CLI_RUN_GENERATION"]
    assert state.mark_running(name, generation=generation)
    script = get_engine_script("c", "session-1", name, "c-session-", "myproject")
    cleanup = script.split("      _supervisor_cleanup() {", 1)[1].split("      _supervisor_wait_for_child()", 1)[0]
    term = script.split("      _supervisor_term() {", 1)[1].split("      _supervisor_terminating=false", 1)[0]
    child = spawn_owned_sleeper()
    process = None
    try:
        body = session_state_functions(name) + (
            f"\ntmux_session={name}\nai_name=session-1\n"
            f"_ai_state_dir={shlex.quote(str(registry.registry_path().parent))}\n"
            '_ai_reload_reason_file="$_ai_state_dir/reload"\n_heartbeat_pid=""\n_supervisor_tmux_ownership_established=false\n'
            "_ai_close_progress() { :; }\n_ai_emit() { :; }\n"
            '_supervisor_wait_for_child() { while kill -0 "$_child_pid" 2>/dev/null; do sleep 0.02; done; }\n'
            f"_child_pid={child.pid}\n_supervisor_terminating=false\n"
            "_supervisor_cleanup() {"
            + cleanup
            + "\n_supervisor_term() {"
            + term
            + "\ntrap '_supervisor_cleanup' EXIT\n"
            + (
                "trap '_supervisor_term' TERM\nprintf 'ready\\n'\nwhile true; do sleep 0.02; done\n"
                if action == "term"
                else "exit 0\n"
            )
        )
        probe = tmp_path / "teardown.sh"
        probe.write_text(body)
        process = spawn_owned([shell, str(probe)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if action == "term":
            assert process.stdout.readline() == b"ready\n"
            process.send_signal(signal.SIGTERM)
            child.wait(timeout=scaled(10))
        stdout, stderr = process.communicate(timeout=scaled(20))
        assert process.returncode == 0, stderr.decode()
        record = registry.load_registry()["sessions"][0]
        assert record["run_state"] == "exited"
        assert record["supervisor_exit"]["cause"] == ("manual_exit" if action == "term" else "terminal_quit_or_crash")
    finally:
        reap(child)
        if process is not None:
            reap(process)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor signals and process groups")
def test_given_exit_persistence_failure_when_supervisor_terminates_then_child_stops_and_pipes_close(
    shell_environment, monkeypatch
):
    from process_ownership import reap, spawn_owned, spawn_owned_python

    shell, env, name, tmp_path = shell_environment
    monkeypatch.setattr(
        "ai_cli.session_lifecycle_script.lifecycle_command",
        lambda _path: [sys.executable, "-c", "raise SystemExit(1)"],
    )
    monkeypatch.setattr(
        "ai_cli.session_lifecycle_script.persistence_settings",
        lambda _cfg: {
            "deadline_seconds": 0.3,
            "command_timeout_seconds": 0.1,
            "backoff_seconds": 0.05,
            "max_backoff_seconds": 0.05,
        },
    )
    script = get_engine_script("c", "session-1", name, "c-session-", "myproject")
    term = script.split("      _supervisor_term() {", 1)[1].split("      _supervisor_terminating=false", 1)[0]
    body = session_state_functions(name) + (
        f"\ntmux_session={name}\n_ai_state_dir={shlex.quote(str(registry.registry_path().parent))}\n"
        f"{shlex.quote(sys.executable)} -c 'import time; time.sleep(30)' &\n"
        "_child_pid=$!\n_supervisor_terminating=false\n"
        '_supervisor_wait_for_child() { wait "$_child_pid"; }\n'
        "_supervisor_term() {" + term + "\n_supervisor_term\n"
    )
    # The child inherits the shell's pipes and process group, as in a real pane.
    # A sibling in another group must survive the supervisor's termination.
    sibling = spawn_owned_python("import time; time.sleep(30)")
    process = spawn_owned([shell, "-c", body], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout, stderr = process.communicate(timeout=scaled(5))
        assert process.returncode == 77, stderr.decode()
        assert b"exit persistence failed" in stderr
        assert stdout == b""
        assert sibling.poll() is None
        assert state.tombstone_path(name, "host-a").exists()
    finally:
        reap(process)
        reap(sibling)


def test_committed_manual_exit_when_supervisor_acknowledges_then_teardown_evidence_survives(shell_environment):
    shell, env, name, tmp_path = shell_environment
    generation = env["AI_CLI_RUN_GENERATION"]
    state.request_manual_exit(
        name, host="host-a", generation=generation, targets={"agent": None, "supervisor": None, "tmux": None}
    )
    before = registry.registry_path().read_bytes()
    body = session_state_functions(name) + (
        f"\ntmux_session={name}\n_ai_state_dir={shlex.quote(str(registry.registry_path().parent))}\n"
        "_ai_persist_exit terminal_quit_or_crash '{}'\n"
    )
    result = subprocess.run([shell, "-c", body], env=env, capture_output=True, timeout=scaled(40), check=False)
    assert result.returncode == 0
    assert registry.registry_path().read_bytes() == before
    assert not state.tombstone_path(name, "host-a").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_given_a_heartbeat_write_in_flight_when_cleanup_runs_then_it_is_stopped_before_the_revoke(shell_environment):
    from process_ownership import reap, spawn_owned

    shell, env, name, tmp_path = shell_environment
    script = get_engine_script("c", "session-1", name, "c-session-", "myproject")
    cleanup = script.split("      _supervisor_cleanup() {", 1)[1].split("      _supervisor_wait_for_child()", 1)[0]
    late = tmp_path / "late-write"
    revoked = tmp_path / "revoked"
    ticker_pid = tmp_path / "ticker.pid"
    # spawn_owned makes the ticker lead its own process group, as the real one's session does; its child stands for a heartbeat
    # write that is still running when the supervisor starts to clean up.
    ticker_code = (
        "import os, subprocess, sys\n"
        "assert os.getpgrp() == os.getpid()\n"
        f"open({str(ticker_pid)!r}, 'w').write(str(os.getpid()))\n"
        f"subprocess.run(['sh', '-c', 'sleep 1.5; touch {late}'])\n"
    )
    ticker = spawn_owned([sys.executable, "-c", ticker_code], env=env)
    process = None
    try:
        deadline = time.monotonic() + scaled(10)
        while not (ticker_pid.exists() and ticker_pid.read_text()) and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = ticker_pid.read_text()
        state_dir = registry.registry_path().parent
        body = (
            f"tmux_session={name}\nai_name=session-1\n_ai_state_dir={shlex.quote(str(state_dir))}\n"
            f': > "$_ai_state_dir/session-final-exit-{name}"\n'
            '_ai_reload_reason_file="$_ai_state_dir/reload"\n_supervisor_tmux_ownership_established=false\n'
            f"_heartbeat_pid={pid}\ngeneration_token=token\n"
            "_ai_close_progress() { :; }\n_ai_emit() { :; }\n"
            f'ai() {{ [[ "$2" == revoke-heartbeat ]] && touch {shlex.quote(str(revoked))}; return 0; }}\n'
            "_supervisor_cleanup() {" + cleanup + "\n_supervisor_cleanup\n"
        )
        probe = tmp_path / "cleanup.sh"
        probe.write_text(body)
        process = spawn_owned([shell, str(probe)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = process.communicate(timeout=scaled(20))
        assert process.returncode == 0, stderr.decode()
        assert revoked.exists()
        time.sleep(2)
        assert not late.exists(), "a heartbeat write outlived the cleanup and could recreate the revoked record"
    finally:
        reap(ticker)
        if process is not None:
            reap(process)


@pytest.mark.parametrize("windows", [False, True], ids=["posix", "windows"])
def test_given_agent_setup_before_launch_when_script_generated_then_run_time_clock_starts_at_launch(
    windows, monkeypatch
):
    monkeypatch.setattr("ai_cli.session_script._native_windows_launcher", lambda: windows)
    script = get_engine_script("c", "session-1", "c-session-1", "c-session-", "myproject")
    run_agent = script.split("    run_agent() {", 1)[1].split("\n    }\n", 1)[0]
    clock = run_agent.index("start_ts=$(date +%s)")
    assert run_agent.count("start_ts=$(date +%s)") == 1
    # Setup that can take seconds on a loaded host must come before the clock starts.
    assert run_agent.index("direnv export bash") < clock
    assert run_agent.index("refresh_plugins()") < clock
    assert run_agent.index("_reset_agent_terminal\n") < clock
    # POSIX backgrounds the agent; native Windows runs it in the foreground.
    wait = run_agent.index('      "$@"\n      agent_exit_code=$?' if windows else 'wait "$active_agent_pid"')
    assert clock < wait
    if not windows:
        assert run_agent.index("_agent_tty=$(tty") < run_agent.index("active_agent_pid=$!") < clock


def _counting_agent(tmp_path, name, config_file, *, flip_on_run=None):
    """An agent that logs each run, exits 0 (a normal exit, so a restart), and stops by run 3.

    ``flip_on_run`` writes ``auto_restart = false`` into the live config file during that run,
    before it exits, as an operator editing the file would.
    """
    runs = tmp_path / "agent-runs"
    flip = (
        f'[ "$n" = "{flip_on_run}" ] && printf "[session]\\nauto_restart = false\\n" > {shlex.quote(str(config_file))}\n'
        if flip_on_run
        else ""
    )
    child = registry.registry_path().parent / "sessions" / f"{name}.sh"
    child.parent.mkdir(parents=True, exist_ok=True)
    child.write_text(
        "#!/bin/sh\n"
        f"echo run >> {shlex.quote(str(runs))}\n"
        f"n=$(wc -l < {shlex.quote(str(runs))} | tr -d ' ')\n"
        f"{flip}"
        '[ "$n" -ge 3 ] && exit 77\n'
        "exit 0\n"
    )
    return runs


def _run_supervisor(shell, env, name, tmp_path):
    script = tmp_path / "supervisor.sh"
    script.write_text(
        get_engine_script("c", "session-1", name, "c-session-", "myproject", worktree_dir=str(tmp_path)),
        encoding="utf-8",
    )
    return subprocess.run(
        [shell, str(script)], env=env, capture_output=True, text=True, check=False, timeout=scaled(60)
    )


def _config_file(tmp_path):
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-cli-utils" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
def test_given_auto_restart_flipped_to_false_during_a_run_when_the_agent_exits_then_the_supervisor_does_not_restart_it(
    shell_environment,
):
    """The key is read from the file at the exit, so an edit applies with no relaunch."""
    shell, env, name, tmp_path = shell_environment
    config = _config_file(tmp_path)
    runs = _counting_agent(tmp_path, name, config, flip_on_run=2)

    completed = _run_supervisor(shell, env, name, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert runs.read_text().count("run") == 2, completed.stderr
    assert "auto_restart = false" in completed.stderr, completed.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
def test_given_auto_restart_false_when_the_agent_exits_then_the_session_ends_after_one_run(shell_environment):
    shell, env, name, tmp_path = shell_environment
    config = _config_file(tmp_path)
    config.write_text("[session]\nauto_restart = false\n", encoding="utf-8")
    runs = _counting_agent(tmp_path, name, config)

    completed = _run_supervisor(shell, env, name, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert runs.read_text().count("run") == 1, completed.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
def test_given_no_auto_restart_key_when_the_agent_exits_then_the_supervisor_restarts_it(shell_environment):
    shell, env, name, tmp_path = shell_environment
    config = _config_file(tmp_path)
    config.write_text("[session]\n", encoding="utf-8")
    runs = _counting_agent(tmp_path, name, config)

    completed = _run_supervisor(shell, env, name, tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert runs.read_text().count("run") == 3, completed.stderr
