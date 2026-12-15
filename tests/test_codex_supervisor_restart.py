"""Pane-supervisor restarts of a supervised ``ai cx`` session keep a fresh, proved publisher binding.

When a supervised Codex pane restarts after an exit, each child body must tear down the previous
publisher monitor and engine, obtain a fresh publisher socket and engine (never rebinding to a
previous or shared daemon socket), and enroll promptly even under production refresh/lease
intervals. If the publisher refuses ``begin`` on the restart, the fallback must pass
``--no-daemon`` so the session never lands on the shared Codex daemon.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys

import posix_shell
from test_codex_notification_publisher import (
    _LAUNCH_TIMEOUT_SECONDS,
    NAME,
    RECORD,
    SESSION,
    TUI_THREAD,
    _codex_thread_block,
    _environment,
    _gone,
    _publisher_settings,
    _read_log,
    _reset_logs,
    _world_config,
    _write_config,
    posix_only,
)

pytest_plugins = ["test_codex_notification_publisher"]

RECORD_2 = "1c0f8e75-3a54-4d3b-8e75-2a2e7a1b6d22"


def _run_two_supervisor_cycles(
    env_world, *, tui_seconds: float, generation: str = "gen-restart-1"
) -> tuple[int, str, list[dict], list[dict]]:
    tmp = env_world["tmp"]
    block = _codex_thread_block(_world_config(env_world))
    _reset_logs(env_world)
    state_dir = tmp / "state" / "ai-cli-utils"
    child_script = tmp / "child-cycle.sh"
    child_script.write_text(
        f"""
engine=cx
ai_name={shlex.quote(NAME)}
tmux_session={SESSION}
first_run="$1"
agent_direnv_initialized=true
_ai_state_dir={shlex.quote(str(state_dir))}
prompt_file={shlex.quote(str(tmp / "no-prompt"))}
_ai_launch_log=""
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
    supervisor = tmp / "supervisor.sh"
    bash = posix_shell.require_bash()
    supervisor.write_text(
        f"""
set -e
{shlex.quote(bash)} {shlex.quote(str(child_script))} true
{shlex.quote(bash)} {shlex.quote(str(child_script))} false
""",
        encoding="utf-8",
    )
    done = subprocess.run(
        [bash, str(supervisor)],
        capture_output=True,
        text=True,
        timeout=_LAUNCH_TIMEOUT_SECONDS,
        check=False,
        env=_environment(env_world, generation, tui_seconds, None, ""),
        cwd=env_world["project"],
    )
    return done.returncode, done.stderr, _read_log(tmp / "publisher.log"), _read_log(tmp / "codex.log")


@posix_only
def test_given_supervised_cx_session_with_production_lease_when_restarted_then_each_run_enrolls_promptly_on_fresh_socket(
    world,
):
    socket_1 = str(world["short"] / "s1")
    socket_2 = str(world["short"] / "s2")
    _write_config(
        world,
        _publisher_settings(
            world,
            {
                "begin": [
                    {"exit": 0, "recordId": RECORD, "socketPath": socket_1},
                    {"exit": 0, "recordId": RECORD_2, "socketPath": socket_2},
                ],
                "enroll": [{"exit": 0}],
                "refresh": [{"exit": 0}],
            },
            refresh_seconds=60,
            lease_seconds=35,
            enroll_window_seconds=60,
        ),
    )

    code, stderr, publisher_log, codex_log = _run_two_supervisor_cycles(world, tui_seconds=3.0)

    assert code == 0, stderr
    phases = [entry["phase"] for entry in publisher_log if "phase" in entry]
    assert phases.count("begin") == 2, phases
    assert phases.count("running") == 2, phases
    assert phases.count("enroll") >= 2, phases
    assert phases.count("refresh") >= 2, phases
    assert phases.count("finish") == 2, phases

    enrolls = [entry["request"]["recordId"] for entry in publisher_log if entry.get("phase") == "enroll"]
    assert RECORD in enrolls and RECORD_2 in enrolls, enrolls

    tuis = [entry["tui"] for entry in codex_log if "tui" in entry]
    assert len(tuis) == 2, tuis
    assert ["--remote", f"unix://{socket_1}"] == [
        tuis[0][tuis[0].index("--remote")],
        tuis[0][tuis[0].index("--remote") + 1],
    ]
    assert ["--remote", f"unix://{socket_2}"] == [
        tuis[1][tuis[1].index("--remote")],
        tuis[1][tuis[1].index("--remote") + 1],
    ]
    assert f"unix://{socket_1}" not in tuis[1]

    engines = [entry["engine"] for entry in codex_log if "engine" in entry]
    assert len(engines) == 2 and engines[0] != engines[1]
    assert _gone(engines[0]) and _gone(engines[1])

    slot = json.loads((world["tmp"] / "state" / "ai-cli-utils" / "sessions" / f"{SESSION}.codex.json").read_text())
    assert slot["in_flight"].get("attached_thread_id") == TUI_THREAD


@posix_only
def test_given_publisher_refuses_begin_on_supervisor_restart_when_relaunching_then_codex_uses_no_daemon_not_previous_socket(
    world,
):
    socket_1 = str(world["short"] / "s1")
    _write_config(
        world,
        _publisher_settings(
            world,
            {
                "begin": [
                    {"exit": 0, "recordId": RECORD, "socketPath": socket_1},
                    {"exit": 3, "status": "unavailable", "reason": "publisher-offline"},
                ],
                "enroll": [{"exit": 0}],
                "refresh": [{"exit": 0}],
            },
            refresh_seconds=60,
            lease_seconds=35,
            enroll_window_seconds=60,
        ),
    )

    code, stderr, publisher_log, codex_log = _run_two_supervisor_cycles(world, tui_seconds=2.5)

    assert code == 0, stderr
    tuis = [entry["tui"] for entry in codex_log if "tui" in entry]
    assert len(tuis) == 2, tuis
    assert "--remote" in tuis[0] and f"unix://{socket_1}" in tuis[0]
    assert "--remote" not in tuis[1]
    assert "--no-daemon" in tuis[1]

    engines = [entry["engine"] for entry in codex_log if "engine" in entry]
    assert len(engines) == 1
    assert _gone(engines[0])
