"""Lifecycle insertions preserve the supported supervisor upgrade contract."""

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from process_ownership import spawn_owned
from test_restart_supervisor import SESSION, _wait_for
from test_restart_supervisor import supervisor_fixture as supervisor_fixture
from test_session_lifecycle_script import shell_environment as shell_environment
from test_session_restart import world as world

from ai_cli import config, main, session_restart
from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_lifecycle_script import session_state_functions
from ai_cli.session_script import POSIX_AGENT_RUN, WINDOWS_AGENT_RUN, WINDOWS_CHILD_INT, get_engine_script

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


@pytest.fixture
def programs(tmp_path, monkeypatch):
    legacy = (Path(__file__).parent / "fixtures/session_restart_legacy.txt").read_text(encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n')
    legacy = legacy.replace("__PROJECT_DIR__", tmp_path.as_posix())
    metadata_line = next(line for line in legacy.splitlines() if "printf '%s'" in line and "session-meta-" in line)
    metadata = json.loads(shlex.split(metadata_line)[2])
    monkeypatch.setattr(main._session_script, "resolve_session_shell", lambda: "bash")
    # The fixture is a POSIX program, and a Windows launcher renders a different one by
    # design (no terminal handoff, native pids); certify like against like on every host.
    monkeypatch.setattr(main._session_script, "_native_windows_launcher", lambda: False)
    return legacy, launch_engine_command._engine_script_from_meta(metadata)


@pytest.fixture
def promotion_environment(shell_environment):
    shell, environment, name, root = shell_environment
    allowed = {"PATH", "HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "PYTHONPATH", "AI_CLI_RUN_GENERATION", "ZDOTDIR"}
    return shell, {key: value for key, value in environment.items() if key in allowed}, name, root


def test_given_pre_feature_program_when_ac_i_1_compared_then_lifecycle_insertions_are_compatible(programs):
    legacy, current = programs
    assert session_restart._compatible(legacy, current)
    assert "_ai_mark_running || exit 76" in current
    assert "(( _promotion_status == 2 )) && break" in current


def test_given_supervisor_with_retired_command_metadata_when_compared_then_only_the_field_is_ignored(programs):
    _, current = programs
    metadata_line = next(line for line in current.splitlines() if "printf '%s'" in line and "session-meta-" in line)
    raw = shlex.split(metadata_line)[2]
    old_payload = shlex.quote(json.dumps({**json.loads(raw), "gemini_cmd": "/opt/example's tools/gemini"}))
    old_line = metadata_line.replace(shlex.quote(raw), old_payload)

    assert session_restart._compatible(current.replace(metadata_line, old_line), current)
    edited_line = old_line.replace(old_payload, f"{old_payload} extra")
    assert not session_restart._compatible(current.replace(metadata_line, edited_line), current)


def test_given_program_launched_before_host_refresh_when_compared_then_it_is_compatible(programs):
    _, current = programs
    bracket = r"(?ms)^    # BEGIN HOST REFRESH[^\n]*\n.*?^    # END HOST REFRESH\n"
    before_feature = re.sub(bracket, "", current)
    assert before_feature != current
    assert "resolve-host-env" in current and "resolve-host-env" not in before_feature
    assert session_restart._compatible(before_feature, current)
    assert session_restart._compatible(current, before_feature)


def test_given_program_launched_before_plugin_refresh_when_compared_then_it_is_compatible(programs):
    _, current = programs
    bracket = r"(?ms)^    # BEGIN PLUGIN REFRESH[^\n]*\n.*?^    # END PLUGIN REFRESH\n"
    before_feature = re.sub(bracket, "", current)
    assert before_feature != current
    assert session_restart._compatible(before_feature, current)
    assert session_restart._compatible(current, before_feature)


def test_given_program_launched_before_quota_watch_retired_when_compared_then_only_the_old_one_runs_it(programs):
    legacy, current = programs
    assert "ai quota watch" in legacy
    assert "ai quota" not in current
    anchor = "    ai memory watch &>/dev/null &\n"
    retired = (
        "\n"
        "    # Auto-start quota-watch (idempotent — circusd skips if already registered).\n"
        "    # Gated on [quota_watch] auto_start in config.toml (default off — see config.py).\n"
        "    ai quota watch start --auto 2>/dev/null || true\n"
    )
    running = current.replace(anchor, anchor + retired, 1)
    assert running != current
    assert session_restart._compatible(running, current)
    tampered = running.replace("ai quota watch start --auto", "ai quota scrape")
    assert not session_restart._compatible(tampered, current)


_STOP_ON_EVERY_CLEAN_EXIT = """    # BEGIN SHELL RETURN interrupt-exit
      # Raw-mode TUIs consume Ctrl+C themselves and may exit successfully;
      # a clean exit or status 130 is a deliberate stop, even immediately after
      # startup. Otherwise an early raw Ctrl+C opens a remote recovery shell
      # whose interactive prompt consumes all further interrupts.
      if $agent_attempted && (( agent_exit_code == 130 || agent_exit_code == 0 )); then
        _ai_final_manual_exit
        exit 77
      fi
    # END SHELL RETURN
"""


def test_given_program_that_stops_on_every_clean_exit_when_compared_then_it_is_compatible(programs):
    _, current = programs
    bracket = r"(?ms)^    # BEGIN SHELL RETURN interrupt-exit\n.*?^    # END SHELL RETURN\n"
    running = re.sub(bracket, lambda _: _STOP_ON_EVERY_CLEAN_EXIT, current)
    assert running != current
    assert session_restart._compatible(running, current)
    tampered = running.replace("agent_exit_code == 130 || agent_exit_code == 0", "agent_exit_code == 130")
    assert not session_restart._compatible(tampered, current)


def test_given_program_launched_before_codex_display_when_compared_then_it_is_compatible(programs):
    _, current = programs
    bracket = r"(?ms)^    # BEGIN CODEX DISPLAY[^\n]*\n.*?^    # END CODEX DISPLAY\n"
    before_feature = re.sub(bracket, "", current)
    assert before_feature != current
    assert "resolve-codex-display" in current and "resolve-codex-display" not in before_feature
    assert session_restart._compatible(before_feature, current)
    assert session_restart._compatible(current, before_feature)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the session scope is rendered on Linux only")
def test_given_program_launched_before_session_scopes_when_compared_then_it_is_compatible(programs):
    _, current = programs
    bracket = r"(?ms)^    # BEGIN SESSION SCOPE[^\n]*\n.*?^    # END SESSION SCOPE\n"
    before_feature = re.sub(bracket, "", current)
    assert "systemd-run" in current and "systemd-run" not in before_feature
    assert session_restart._compatible(before_feature, current)
    assert session_restart._compatible(current, before_feature)


@pytest.mark.parametrize("program", ["legacy", "current"])
def test_given_outside_insertion_edit_when_ac_i_2_compared_then_program_is_rejected(programs, program):
    legacy, current = programs
    assert session_restart._compatible(legacy, current)
    source = legacy if program == "legacy" else current
    changed = source.replace("_child_status=$?", "_child_status=0")
    assert changed != source
    assert not session_restart._compatible(changed, current)


@pytest.mark.parametrize("program", ["legacy", "current"])
def test_given_tmux_cleanup_edit_when_program_compared_then_upgrade_is_refused(programs, program):
    legacy, current = programs
    assert session_restart._compatible(legacy, current)
    source = legacy if program == "legacy" else current
    changed = source.replace("kill-session -t", "display-message -t")
    assert changed != source
    assert not session_restart._compatible(changed, current)


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ('"$_relaunch_policy" == never ||', '"$_relaunch_policy" == off ||'),
        ("agent_exit_code == 130", "agent_exit_code == 143"),
    ],
)
def test_given_shell_handoff_edit_when_program_compared_then_upgrade_is_refused(programs, original, replacement):
    _, current = programs
    assert session_restart._compatible(current, current)
    changed = current.replace(original, replacement)
    assert changed != current
    assert not session_restart._compatible(changed, current)


def test_given_outside_insertion_edit_when_ac_i_2_gate_runs_then_no_action_is_taken(world):
    code, report, _ = world.cli("-Y", world.record["sessionId"])
    assert code == 0 and report["reason"] == "ready"
    source = world.script.read_text(encoding="utf-8")
    changed = source.replace("_child_status=$?", "_child_status=0")
    assert changed != source
    world.script.write_text(changed, encoding="utf-8")
    code, report, _ = world.cli("-X", world.record["sessionId"])
    assert code == 1 and report["reason"] == "supervisor-upgrade-required"
    assert not world.signals and not world.injected


def _install_real_lifecycle(ai, fault_root, monkeypatch):
    """Delegate lifecycle commands to the real CLI, injecting only storage faults."""
    source = ai.read_text(encoding="utf-8")
    insertion = f"""
if args and args[0] == 'sessions':
    from pathlib import Path
    from ai_cli import session_registry as registry
    registry.current_boot_id = lambda: 'test-boot'
    from ai_cli.main import cli
    original_write = registry._write
    def write(path, doc):
        fault = Path({str(fault_root)!r}) / 'storage-fault'
        if 'exited' in args and fault.exists():
            mode = fault.read_text(encoding='utf-8')
            if mode == 'both' or path == registry.registry_path():
                (fault.parent / 'write-failed').touch()
                raise OSError('fixture storage unavailable')
        original_write(path, doc)
    registry._write = write
    cli()
    sys.exit(0)
"""
    assert "args = sys.argv[1:]\n" in source
    ai.write_text(source.replace("args = sys.argv[1:]\n", "args = sys.argv[1:]\n" + insertion), encoding="utf-8")
    monkeypatch.setattr("ai_cli.session_lifecycle_script.lifecycle_command", lambda _path: [sys.executable, str(ai)])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.real_tmux
@pytest.mark.parametrize("fault", ["none", "registry", "both"])
def test_given_old_supervisor_when_ac_i_4_child_refreshes_then_real_final_exit_is_durable(
    supervisor_fixture, fault, monkeypatch
):
    root, script, supervisor = supervisor_fixture
    # The supervisor inherits this process's environment. Check it here too, because
    # macOS hides a platform binary's environment from psutil and the line below
    # then passes vacuously.
    assert os.environ.get("AI_CLI_RUN_GENERATION") is None
    assert not psutil.Process(supervisor.pid).environ().get("AI_CLI_RUN_GENERATION")

    def launches():
        path = root / "launches"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    initial = _wait_for(launches, supervisor)[0]
    # The legacy quick-exit guard must see a healthy initial agent.
    observed = time.monotonic()
    _wait_for(lambda: time.monotonic() - observed >= 4, supervisor)
    state.register(SESSION, recipe={"argv": ["ai", "c", "1"], "cwd": str(root / "myproject")}, host="host-a")
    _install_real_lifecycle(root / "bin/ai", root, monkeypatch)
    (root / "myproject" / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n', encoding="utf-8")
    metadata = session_restart._object(config.get_xdg_state_home() / f"session-meta-{SESSION}.json")
    old_inode = script.stat().st_ino
    launch_engine_command._write_launch_script_if_changed(
        script, launch_engine_command._engine_script_from_meta(metadata)
    )
    assert script.stat().st_ino != old_inode
    os.kill(initial["pid"], signal.SIGTERM)
    replacement = _wait_for(lambda: launches()[1] if len(launches()) == 2 else None, supervisor)
    assert psutil.Process(replacement["ppid"]).ppid() == supervisor.pid
    record = registry.load_registry()["sessions"][0]
    assert record["run_state"] == "running"
    generation, sequence = record["generation"], record["transition_seq"]
    assert generation and sequence > 0
    assert not state.mark_running(SESSION, generation="stale-generation", sequence=sequence + 1)
    assert not state.mark_running(SESSION, generation=generation, sequence=sequence)
    assert registry.load_registry()["sessions"][0] == record

    if fault != "none":
        (root / "storage-fault").write_text(fault, encoding="utf-8")
    (config.get_xdg_state_home() / f"session-int-exit-{SESSION}").touch()
    os.kill(replacement["pid"], signal.SIGTERM)
    if fault == "both":
        _wait_for(lambda: (root / "write-failed").exists(), supervisor)
        time.sleep(1.2)
        assert supervisor.poll() is None
        assert len(launches()) == 2
        assert not (config.get_xdg_state_home() / f"session-final-exit-{SESSION}").exists()
        assert registry.load_registry()["sessions"][0]["run_state"] == "running"
        assert (root / "storage-fault").read_text(encoding="utf-8") == "both"
        (root / "storage-fault").unlink()
    assert supervisor.wait(timeout=30) == 0
    if fault == "registry":
        safety = state.tombstone_path(SESSION, "host-a")
        saved = json.loads(safety.read_text(encoding="utf-8"))
        assert saved["deny_boot"] and saved["generation"] == generation
        assert saved["record"]["supervisor_exit"]["cause"] == "manual_exit"
        assert (root / "storage-fault").read_text(encoding="utf-8") == "registry"
        (root / "storage-fault").unlink()
        assert not state.mark_running(SESSION, generation=generation, sequence=saved["record"]["transition_seq"] + 1)
        state.reconcile_safety()
    final = registry.load_registry()["sessions"][0]
    assert final["run_state"] == "exited"
    assert final["supervisor_exit"]["cause"] == "manual_exit"
    assert state.cause(final, "next-boot") == "manual_exit"
    assert not state.mark_running(SESSION, generation=generation, sequence=sequence)
    assert len(launches()) == 2
    calls = [json.loads(line) for line in (root / "tmux-calls").read_text(encoding="utf-8").splitlines()]
    assert not any("respawn-pane" in call for call in calls)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX supervisor fixture")
@pytest.mark.parametrize("fault", ["none", "registry", "both"])
def test_given_promotion_interrupt_when_ac_i_3_breaks_then_final_exit_persists_first(
    promotion_environment, fault, monkeypatch
):
    shell, env, name, tmp_path = promotion_environment
    generated = get_engine_script("c", "session-1", name, "c-session-", "myproject")
    start = generated.index("          # A Ctrl+C while a child is still starting")
    end = generated.index("          exit 1", start)
    interrupt = generated[start:end]
    assert "(( _promotion_status == 2 )) && break" in interrupt
    assert interrupt.index("_ai_final_manual_exit") < interrupt.index("(( _promotion_status == 2 )) && break")
    ai = tmp_path / "bin/ai"
    # This fixture's executable is a shell trampoline; replace it after inspecting it.
    assert "registry.current_boot_id" in ai.read_text(encoding="utf-8")
    ai.write_text(f"#!{sys.executable}\nimport sys\nargs = sys.argv[1:]\n", encoding="utf-8")
    _install_real_lifecycle(ai, tmp_path, monkeypatch)
    if fault != "none":
        (tmp_path / "storage-fault").write_text(fault, encoding="utf-8")
    body = (
        session_state_functions(name)
        + f"\ntmux_session={name}\n_ai_state_dir={shlex.quote(str(registry.registry_path().parent))}\n"
        + '_ai_emit() { printf "%s\\n" "$*"; }\n_promotion_status=2\nwhile true; do\n'
        + interrupt
        + "\ndone\nprintf shell-returned\n"
    )
    process = spawn_owned([shell, "-c", body], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        if fault == "both":
            _wait_for(lambda: (tmp_path / "write-failed").exists(), process)
            time.sleep(1.2)
            assert process.poll() is None
            assert not (registry.registry_path().parent / f"session-final-exit-{name}").exists()
            assert (tmp_path / "storage-fault").read_text(encoding="utf-8") == "both"
            (tmp_path / "storage-fault").unlink()
        out, err = process.communicate(timeout=20)
        assert process.returncode == 0, err
        assert out.endswith("shell-returned")
        if fault == "both":
            assert "retrying" in err
        if fault == "registry":
            saved = json.loads(state.tombstone_path(name, "host-a").read_text(encoding="utf-8"))
            assert saved["deny_boot"] and saved["record"]["supervisor_exit"]["cause"] == "manual_exit"
            assert (tmp_path / "storage-fault").read_text(encoding="utf-8") == "registry"
            (tmp_path / "storage-fault").unlink()
            state.reconcile_safety()
        assert registry.load_registry()["sessions"][0]["supervisor_exit"]["cause"] == "manual_exit"
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def test_given_program_sending_the_single_pop_terminal_restore_when_compared_then_it_is_compatible(programs):
    """A live session rendered its restore with one `CSI < u` before the restore was doubled.

    The restore is printf data, so a changed byte string must not make every
    running supervisor uncertifiable for an in-place upgrade.
    """
    legacy, current = programs
    single_pop = current.replace("\\033[<99u\\033[?1049l\\033[<99u", "\\033[?1049l").replace(
        "\\033[>4;0m\\033[0m", "\\033[>4;0m\\033[<u\\033[0m"
    )
    assert single_pop != current and "\\033[<99u" not in single_pop
    assert "\\033[<u" in legacy
    assert session_restart._compatible(single_pop, current)
    assert session_restart._compatible(legacy, current)


def test_given_program_launched_before_the_terminal_size_hold_when_compared_then_it_is_compatible(programs):
    """A live session rendered before the size hold and the clock fallback still certifies."""
    legacy, current = programs
    before_feature = current
    for name in ("terminal-size-hold", "agent-elapsed-fallback"):
        before_feature = re.sub(rf"(?ms)^    # BEGIN RUN STATE {name}\n.*?^    # END RUN STATE\n", "", before_feature)
    before_feature = re.sub(r"(?m)^.*_agent_started_seconds=\$SECONDS\n", "", before_feature)
    assert "stty size" in current and "stty size" not in before_feature
    assert "_agent_started_seconds" not in before_feature
    assert session_restart._compatible(before_feature, current)
    assert session_restart._compatible(current, before_feature)
    assert session_restart._compatible(legacy, current)


def test_given_program_whose_terminal_restore_was_otherwise_edited_when_compared_then_it_is_rejected(programs):
    _, current = programs
    edited = current.replace("\\033[>4;0m", "\\033[>4;2m")
    assert edited != current
    assert not session_restart._compatible(edited, current)


def test_given_program_started_before_the_upgrade_when_restart_is_refused_then_it_names_the_one_time_relaunch(world):
    from conftest import run_cli

    source = world.script.read_text(encoding="utf-8")
    world.script.write_text(source.replace("_child_status=$?", "_child_status=0"), encoding="utf-8")

    code, report, _ = world.cli("-X", world.record["sessionId"])
    relaunch = f"ai c {world.record['name']}"
    assert code == 1 and report["reason"] == "supervisor-upgrade-required"
    assert relaunch in report["remedy"] and "relaunch" in report["remedy"]
    assert not world.signals and not world.injected

    code, out, err = run_cli(["ai", "-X", world.record["sessionId"]], config=world.settings)
    assert code == 1
    assert "started before" in out + err and relaunch in out + err


@pytest.fixture
def windows_program(programs, monkeypatch):
    """The current program as a Git Bash launcher renders it, from the same metadata."""
    legacy, _ = programs
    metadata_line = next(line for line in legacy.splitlines() if "printf '%s'" in line and "session-meta-" in line)
    monkeypatch.setattr(main._session_script, "_native_windows_launcher", lambda: True)
    return launch_engine_command._engine_script_from_meta(json.loads(shlex.split(metadata_line)[2]))


def test_given_windows_program_launched_before_the_foreground_agent_when_compared_then_it_is_compatible(
    windows_program,
):
    assert WINDOWS_AGENT_RUN in windows_program
    assert WINDOWS_CHILD_INT in windows_program
    previous = windows_program.replace(WINDOWS_AGENT_RUN, POSIX_AGENT_RUN).replace(WINDOWS_CHILD_INT, "")
    assert session_restart._compatible(previous, windows_program)


def test_given_windows_program_whose_agent_launch_was_edited_when_compared_then_it_is_rejected(windows_program):
    edited = windows_program.replace(WINDOWS_AGENT_RUN, WINDOWS_AGENT_RUN.replace('"$@"\n', '"$@" &\n'))
    assert edited != windows_program
    assert not session_restart._compatible(edited, windows_program)


def test_given_rejected_program_when_compared_then_each_rebuilt_template_is_normalized_once(
    windows_program, monkeypatch
):
    normalize = session_restart._normalize_program
    normalized: list[str] = []

    def normalize_once(text):
        assert text not in normalized, f"program normalized again after {len(normalized)} normalizations"
        normalized.append(text)
        return normalize(text)

    reset = main._session_script.rendered_terminal_reset
    visited = 0

    def visit():
        nonlocal visited
        visited += 1
        assert visited <= 2**9, "rebuilt templates revisited"
        return reset()

    monkeypatch.setattr(session_restart, "_normalize_program", normalize_once)
    monkeypatch.setattr(main._session_script, "rendered_terminal_reset", visit)
    edited = windows_program.replace(WINDOWS_AGENT_RUN, WINDOWS_AGENT_RUN.replace('"$@"\n', '"$@" &\n'))

    assert not session_restart._compatible(edited, windows_program)
    assert len(normalized) <= 3


def test_given_rejected_programs_when_compared_then_decides_under_one_second_with_constant_normalizations(
    programs, monkeypatch
):
    import time

    legacy, current = programs
    normalize = session_restart._normalize_program
    calls = 0

    def counted_normalize(text):
        nonlocal calls
        calls += 1
        return normalize(text)

    monkeypatch.setattr(session_restart, "_normalize_program", counted_normalize)
    for tampered in (current + "\necho tampered\n", legacy + "\necho tampered\n"):
        calls = 0
        started = time.perf_counter()
        assert not session_restart._compatible(tampered, current)
        elapsed = time.perf_counter() - started
        assert calls <= 3
        assert elapsed < 1.0
