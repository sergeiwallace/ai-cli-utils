"""Passive restart evidence rejects unknown or contradictory state."""

import json
import shlex
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ai_cli import config
from ai_cli import process_probe as probes
from ai_cli import session_restart as restart
from ai_cli.process_probe import ProcfsProbe, PsutilProbe, StartTimeMatch
from ai_cli.session_launch import claude_resume as launch_claude_resume


def test_given_non_utf8_locale_when_adapter_outputs_utf8_then_text_is_preserved(monkeypatch):
    monkeypatch.setattr(restart.subprocess, "_text_encoding", lambda: "cp1252")
    output = restart._run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes.fromhex('636166c3a9'))"])
    assert output == "café"


@pytest.mark.parametrize("kind", ["shell", "agent"])
def test_given_completed_task_when_idle_checked_then_no_pending_work(kind):
    launch = {"backgroundTaskId": "task-1"} if kind == "shell" else {"status": "async_launched", "agentId": "task-1"}
    rows = [
        {"type": "user", "toolUseResult": launch},
        {
            "type": "user",
            "message": {
                "content": "<task-notification><task-id>task-1</task-id><status>completed</status></task-notification>"
            },
        },
        {"type": "system", "subtype": "turn_duration", "pendingBackgroundAgentCount": 0},
    ]
    restart.idle_gate(
        {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000}, rows, config.read_restart_config({})
    )


def test_given_mcp_tree_when_classified_then_only_configured_servers_allowed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(restart.Path, "home", lambda: home)
    # The interpreter running the tests, by absolute path: a bare `python3` resolves through
    # the host PATH, and on Windows that can be the Store alias, which no path resolves.
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"example": {"command": sys.executable, "args": ["server.py"]}}}), encoding="utf-8"
    )
    children = [
        SimpleNamespace(pid=2, ppid=lambda: 1, cmdline=lambda: [sys.executable, "server.py"], create_time=lambda: 1001),
        SimpleNamespace(pid=3, ppid=lambda: 2, cmdline=lambda: ["worker"]),
    ]
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda pid: SimpleNamespace(children=lambda **kwargs: children, create_time=lambda: 1000),
    )
    restart.descendants_gate(1, tmp_path)
    children.append(SimpleNamespace(pid=4, ppid=lambda: 1, cmdline=lambda: ["sleep", "300"], create_time=lambda: 1001))
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.descendants_gate(1, tmp_path)


@pytest.mark.parametrize("model", ["claude-sonnet-99", "claude-unreleased-9"])
@pytest.mark.parametrize("tokens", [40_000, 40_001])
def test_given_ac_f3_unknown_model_when_window_unconfigured_then_context_refuses(model, tokens):
    rows = [
        {
            "type": "assistant",
            "message": {
                "model": model,
                "usage": {"input_tokens": tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
            },
        }
    ]
    assert not restart.context_gate(rows, config.read_restart_config({}))


@pytest.mark.parametrize(
    ("model", "override", "tokens", "allowed"),
    [
        ("claude-sonnet-4-6", 0, 40_000, True),
        ("claude-sonnet-4-6", 0, 40_001, False),
        ("claude-sonnet-4-6[1m]", 0, 200_000, True),
        ("claude-sonnet-4-6[1m]", 0, 200_001, False),
        ("unknown-model", 0, 20_000, False),
        ("claude-sonnet-4-6", 100_000, 20_000, True),
        ("claude-sonnet-4-6", 100_000, 20_001, False),
        ("claude-sonnet-4-6[1m]", 100_000, 20_001, False),
        ("unknown-model", 100_000, 20_000, True),
    ],
)
def test_given_ac_f3_model_window_when_context_checked_then_known_or_configured_window_applies(
    model, override, tokens, allowed
):
    rows = [
        {
            "type": "assistant",
            "message": {
                "model": model,
                "usage": {"input_tokens": tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
            },
        }
    ]
    settings = config.read_restart_config({})
    settings["context_window_tokens"] = override
    assert restart.context_gate(rows, settings) is allowed


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-5-5", "claude-haiku-5-5"])
@pytest.mark.parametrize(("tokens", "allowed"), [(40_000, True), (40_001, False)])
def test_given_ac_f3_claude_5_model_when_context_checked_then_base_window_is_200k(model, tokens, allowed):
    rows = [
        {
            "type": "assistant",
            "message": {
                "model": model,
                "usage": {"input_tokens": tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
            },
        }
    ]
    assert restart.context_gate(rows, config.read_restart_config({})) is allowed


def test_given_ac_f3_claude_5_model_with_1m_tag_when_context_checked_then_window_is_1m():
    rows = [
        {
            "type": "assistant",
            "message": {
                "model": "claude-opus-5-5[1m]",
                "usage": {"input_tokens": 200_000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
            },
        }
    ]
    assert restart.context_gate(rows, config.read_restart_config({}))


def test_given_oversized_history_when_tail_read_then_no_unbounded_read(tmp_path, monkeypatch):
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes(b" " * 1024)
    monkeypatch.setattr(restart, "TAIL_LIMIT", 100)
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.transcript_tail(transcript)


def test_given_duplicate_adapter_when_loaded_then_config_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_xdg_config_home", lambda: tmp_path)
    directory = tmp_path / "restart-session.d"
    directory.mkdir()
    for name in ("one", "two"):
        (directory / f"{name}.toml").write_text('[inject]\nargv = ["example_injector"]\n', encoding="utf-8")
    with pytest.raises(restart.Refusal, match="config"):
        restart.load_commands()


def test_given_running_notification_when_shell_pending_then_background_refuses():
    rows = [
        {"type": "user", "toolUseResult": {"backgroundTaskId": "task-1"}},
        {
            "type": "user",
            "message": {
                "content": "<task-notification><task-id>task-1</task-id><status>running</status></task-notification>"
            },
        },
        {"type": "system", "subtype": "turn_duration", "pendingBackgroundAgentCount": 0},
    ]
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.idle_gate(
            {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000}, rows, config.read_restart_config({})
        )


@pytest.mark.parametrize("counter", ["absent", 0, 1, None, False, "0"])
def test_given_turn_boundary_when_counter_read_then_only_absent_or_zero_is_idle(counter):
    boundary = {"type": "system", "subtype": "turn_duration"}
    if counter != "absent":
        boundary["pendingBackgroundAgentCount"] = counter
    record = {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000}
    if counter in ("absent", 0) and counter is not False:
        restart.idle_gate(record, [boundary], config.read_restart_config({}))
    else:
        with pytest.raises(restart.Refusal, match="background-work"):
            restart.idle_gate(record, [boundary], config.read_restart_config({}))


@pytest.mark.parametrize("source", ["message", "queue", "structured"])
def test_given_task_completion_when_in_transcript_then_launch_is_finished(source):
    notification = "<task-notification><task-id>task-1</task-id><status>completed</status></task-notification>"
    row = {
        "message": {"type": "user", "message": {"content": notification}},
        "queue": {"type": "queue-operation", "operation": "enqueue", "content": notification},
        "structured": {"type": "task-notification", "taskId": "task-1", "status": "completed"},
    }[source]
    rows = [
        {"type": "user", "toolUseResult": {"backgroundTaskId": "task-1"}},
        row,
        {"type": "system", "subtype": "turn_duration"},
    ]
    restart.idle_gate(
        {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000}, rows, config.read_restart_config({})
    )


def _stop_result(task_id):
    return {
        "type": "user",
        "toolUseResult": {
            "message": f"Successfully stopped task: {task_id} (sleep 300)",
            "task_id": task_id,
            "task_type": "local_bash",
            "command": "sleep 300",
        },
    }


def _notification(body):
    return {"type": "user", "message": {"content": f"<task-notification>{body}</task-notification>"}}


_EXPIRY = "<event>[Monitor expired after 30m with no events delivered. Re-arm it if you still need the watch.]</event>"


@pytest.mark.parametrize(
    "ending",
    [
        pytest.param(_stop_result("task-1"), id="taskstop-result"),
        pytest.param(_notification(f"<task-id>task-1</task-id><summary>Monitor event</summary>{_EXPIRY}"), id="expiry"),
        pytest.param(
            _notification("<task-id>task-1</task-id><status>stopped</status><summary>Task was stopped</summary>"),
            id="stopped",
        ),
        pytest.param(
            _notification(
                "<task-id>task-0</task-id><task-id>task-1</task-id><task-id>__orphan_summary__:shell</task-id>"
                "<status>stopped</status><summary>2 background shell command tasks didn't finish</summary>"
            ),
            id="orphan-summary",
        ),
    ],
)
def test_given_a_stopped_or_expired_launch_when_idle_checked_then_no_pending_work(ending):
    rows = [
        {"type": "user", "toolUseResult": {"backgroundTaskId": "task-1"}},
        ending,
        {"type": "system", "subtype": "turn_duration", "pendingBackgroundAgentCount": 0},
    ]
    restart.idle_gate(
        {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000}, rows, config.read_restart_config({})
    )


@pytest.mark.parametrize(
    "ending",
    [
        pytest.param(_stop_result("task-2"), id="stop-of-another-id"),
        pytest.param(
            _notification("<task-id>task-1</task-id><summary>Monitor event</summary><event>STANDBY</event>"),
            id="ordinary-monitor-event",
        ),
        pytest.param(
            {"type": "user", "message": {"content": "Successfully stopped task: task-1 (sleep 300)"}},
            id="stop-text-in-prose",
        ),
        pytest.param(
            _notification(f"<task-id>task-2</task-id><summary>Monitor event</summary>{_EXPIRY}"),
            id="expiry-of-another-id",
        ),
    ],
)
def test_given_an_ending_for_something_else_when_idle_checked_then_the_launch_stays_pending(ending):
    rows = [
        {"type": "user", "toolUseResult": {"backgroundTaskId": "task-1"}},
        ending,
        {"type": "system", "subtype": "turn_duration", "pendingBackgroundAgentCount": 0},
    ]
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.idle_gate(
            {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000}, rows, config.read_restart_config({})
        )


@pytest.fixture
def mcp_tree(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(restart.Path, "home", lambda: home)
    command = home / ".claude" / "bin" / "notifier"
    command.parent.mkdir(parents=True)
    interpreter = home / "interpreter"
    interpreter.touch()
    command.write_text(f"#!{shlex.quote(interpreter.as_posix())}\n", encoding="utf-8")
    child = SimpleNamespace(pid=2, ppid=lambda: 1, cmdline=lambda: [str(interpreter), str(command), "mcp-adapter"])
    child.create_time = lambda: 1001
    children = [child, SimpleNamespace(pid=3, ppid=lambda: 2, cmdline=lambda: ["worker"])]
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda pid: SimpleNamespace(children=lambda **kwargs: children, create_time=lambda: 1000),
    )
    return SimpleNamespace(home=home, cwd=tmp_path, child=child, children=children)


@pytest.mark.parametrize(
    ("argv", "allowed"),
    [
        (["python3", "server.py"], True),
        (["python3", "worker.py"], False),
        (["other", "server.py"], False),
        (["python3", "worker.py", "server.py"], False),
    ],
)
def test_given_ac_f2_mcp_command_when_identity_checked_then_executable_and_args_must_match(
    mcp_tree, monkeypatch, argv, allowed
):
    for name in ("python3", "other"):
        (mcp_tree.cwd / name).touch()
    monkeypatch.setattr(restart.shutil, "which", lambda name: str(mcp_tree.cwd / name))
    (mcp_tree.cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"example": {"command": "python3", "args": ["server.py"]}}}), encoding="utf-8"
    )
    mcp_tree.child.cmdline = lambda: argv
    if allowed:
        restart.descendants_gate(1, mcp_tree.cwd)
    else:
        with pytest.raises(restart.Refusal, match="background-work"):
            restart.descendants_gate(1, mcp_tree.cwd)


@pytest.mark.parametrize("mismatch", ["interpreter", "script", "arguments", "shebang"])
def test_given_ac_f2_wrapped_server_when_identity_differs_then_background_refuses(mcp_tree, mismatch):
    command = mcp_tree.home / ".claude" / "bin" / "notifier"
    (mcp_tree.cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"example": {"command": str(command), "args": ["mcp-adapter"]}}}),
        encoding="utf-8",
    )
    argv = mcp_tree.child.cmdline()
    if mismatch == "shebang":
        command.write_text("print('server')\n", encoding="utf-8")
    else:
        argv[{"interpreter": 0, "script": 1, "arguments": 2}[mismatch]] = "unrelated"
    mcp_tree.child.cmdline = lambda: argv
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.descendants_gate(1, mcp_tree.cwd)


@pytest.mark.parametrize(
    ("location", "delay", "allowed"),
    [
        ("user", 0, True),
        ("user-project", 0, True),
        ("project", 0, True),
        ("project", 60, True),
        ("project", 61, False),
        ("project", -1, False),
        ("project", None, False),
    ],
)
def test_given_wrapped_mcp_when_birth_and_config_checked_then_only_startup_server_allowed(
    mcp_tree, location, delay, allowed
):
    command = mcp_tree.home / ".claude" / "bin" / "notifier"
    servers = {"mcpServers": {"notifier": {"command": str(command), "args": ["mcp-adapter"]}}}
    path = mcp_tree.cwd / ".mcp.json" if location == "project" else mcp_tree.home / ".claude.json"
    data = {"projects": {str(mcp_tree.cwd): servers}} if location == "user-project" else servers
    path.write_text(json.dumps(data), encoding="utf-8")
    mcp_tree.child.create_time = lambda: None if delay is None else 1000 + delay
    if allowed:
        restart.descendants_gate(1, mcp_tree.cwd)
    else:
        with pytest.raises(restart.Refusal, match="background-work"):
            restart.descendants_gate(1, mcp_tree.cwd)


def _symlinks_available(directory):
    probe = directory / "symlink-probe"
    try:
        probe.symlink_to(directory / "probe-target")
        return True
    except OSError:
        return False
    finally:
        probe.unlink(missing_ok=True)


@pytest.fixture
def symlink_mcp_tree(tmp_path, request):
    if not _symlinks_available(tmp_path):
        pytest.skip("symlink creation unavailable")
    return request.getfixturevalue("mcp_tree")


@pytest.mark.parametrize("matching", [True, False])
def test_given_empty_mcp_args_when_command_resolved_then_only_same_executable_allowed(
    symlink_mcp_tree, matching, monkeypatch
):
    mcp_tree = symlink_mcp_tree
    command = mcp_tree.home / "notifier"
    command.touch()
    alias = mcp_tree.home / "notifier-alias"
    alias.symlink_to(command)
    (mcp_tree.cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"notifier": {"command": str(alias), "args": []}}}), encoding="utf-8"
    )
    mcp_tree.child.cmdline = lambda: [str(command) if matching else "unrelated", "extra"]
    monkeypatch.setattr(restart.shutil, "which", lambda name: None)
    if matching:
        restart.descendants_gate(1, mcp_tree.cwd)
    else:
        with pytest.raises(restart.Refusal, match="background-work"):
            restart.descendants_gate(1, mcp_tree.cwd)


@pytest.mark.parametrize("recorded", ["21660029", 21660029, "21660030", "bad", "21660029.0", None, True])
def test_given_linux_registry_marker_when_normalized_then_only_same_ticks_match(tmp_path, recorded):
    root = tmp_path / "101"
    root.mkdir()
    (root / "stat").write_text("101 (claude) S " + "0 " * 18 + "21660029\n", encoding="utf-8")
    actual = ProcfsProbe(tmp_path).start_time_match(101, probes.normalize_proc_start(recorded))
    assert (actual is StartTimeMatch.MATCH) is (type(recorded) in (str, int) and recorded in ("21660029", 21660029))


def test_given_macos_registry_marker_when_normalized_then_lstart_remains_supported(monkeypatch):
    from datetime import UTC, datetime

    created = datetime(2026, 10, 5, 21, 28, 33, tzinfo=UTC).timestamp()
    monkeypatch.setattr(probes.psutil, "Process", lambda pid: SimpleNamespace(create_time=lambda: created))
    recorded = probes.normalize_proc_start("Mon Oct  5 21:28:33 2026")
    assert PsutilProbe().start_time_match(101, recorded) is StartTimeMatch.MATCH


@pytest.mark.parametrize("recorded", ["21660029", "21660030"])
def test_given_string_marker_when_registry_liveness_checked_then_birth_is_compared(tmp_path, recorded):
    root = tmp_path / "101"
    root.mkdir()
    (root / "stat").write_text("101 (claude) S " + "0 " * 18 + "21660029\n", encoding="utf-8")
    assert launch_claude_resume._cc_record_liveness({"pid": 101, "procStart": recorded}, tmp_path) == (
        "live" if recorded == "21660029" else "unproven"
    )


def test_given_summary_notifications_when_idle_checked_then_no_launch_is_inferred():
    notification = "<task-notification><summary>Task finished</summary></task-notification>"
    rows = [
        {"type": "queue-operation", "operation": "enqueue", "content": notification},
        {"type": "queue-operation", "operation": "dequeue"},
        {"type": "user", "message": {"content": notification}},
        {"type": "system", "subtype": "turn_duration"},
    ]
    restart.idle_gate(
        {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000}, rows, config.read_restart_config({})
    )


def test_given_nested_matching_process_when_parent_unclassified_then_background_refuses(mcp_tree):
    (mcp_tree.cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"notifier": {"command": "notifier", "args": ["mcp-adapter"]}}}), encoding="utf-8"
    )
    mcp_tree.child.ppid = lambda: 4
    mcp_tree.children.append(
        SimpleNamespace(pid=4, ppid=lambda: 1, cmdline=lambda: ["unrelated"], create_time=lambda: 1001)
    )
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.descendants_gate(1, mcp_tree.cwd)


@pytest.fixture
def compacted_rows():
    return [
        {"type": "system", "subtype": "turn_duration"},
        {"type": "user", "message": {"content": "/compact"}},
        {
            "type": "system",
            "subtype": "compact_boundary",
            "compactMetadata": {"trigger": "manual", "preTokens": 157274, "postTokens": 15397},
        },
        {"type": "user", "isCompactSummary": True, "message": {"content": "Session summary"}},
        {
            "type": "user",
            "isMeta": True,
            "message": {"content": "<local-command-caveat>Local command</local-command-caveat>"},
        },
        {"type": "user", "message": {"content": "<command-name>/compact</command-name>"}},
        {"type": "user", "message": {"content": "<local-command-stdout>Compacted</local-command-stdout>"}},
    ]


def test_given_completed_compaction_when_idle_checked_then_turn_is_finished(compacted_rows):
    restart.idle_gate(
        {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000},
        compacted_rows,
        config.read_restart_config({}),
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"type": "assistant", "message": {"content": "Working"}},
        {"type": "user", "message": {"content": "Continue"}},
        {"type": "tool", "content": "Tool result"},
        {"type": "user", "toolUseResult": {"backgroundTaskId": "task-1"}},
        {"type": "user", "message": {"content": "<command-name>/help</command-name>"}},
    ],
)
def test_given_work_after_compaction_when_idle_checked_then_busy_refuses(compacted_rows, extra):
    with pytest.raises(restart.Refusal, match="busy"):
        restart.idle_gate(
            {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000},
            [*compacted_rows, extra],
            config.read_restart_config({}),
        )


@pytest.mark.parametrize("counter", [1, None, False])
def test_given_pending_agents_before_compaction_when_idle_checked_then_background_refuses(compacted_rows, counter):
    compacted_rows[0]["pendingBackgroundAgentCount"] = counter
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.idle_gate(
            {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000},
            compacted_rows,
            config.read_restart_config({}),
        )


@pytest.mark.parametrize(
    ("tokens", "window", "allowed"),
    [
        (40000, 200_000, True),
        (40001, 200_000, False),
        (None, 200_000, False),
        (True, 200_000, False),
        (-1, 200_000, False),
        (float("nan"), 200_000, False),
        (40000, 0, False),
    ],
)
def test_given_manual_compaction_without_usage_when_context_checked_then_post_tokens_threshold_applies(
    compacted_rows, tokens, window, allowed
):
    compacted_rows[2]["compactMetadata"]["postTokens"] = tokens
    settings = config.read_restart_config({})
    settings["context_window_tokens"] = window
    assert restart.context_gate(compacted_rows, settings) is allowed


def test_given_missing_post_tokens_when_manual_compaction_checked_then_context_refuses(compacted_rows):
    del compacted_rows[2]["compactMetadata"]["postTokens"]
    assert not restart.context_gate(compacted_rows, config.read_restart_config({}))


def test_given_usage_after_compaction_when_context_checked_then_usage_overrides_post_tokens(compacted_rows):
    compacted_rows.append(
        {
            "type": "assistant",
            "message": {
                "model": "unknown-model",
                "usage": {"input_tokens": 40001, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
            },
        }
    )
    assert not restart.context_gate(compacted_rows, config.read_restart_config({}))


@pytest.mark.parametrize("missing", ["turn-end", "summary"])
def test_given_incomplete_compaction_evidence_when_idle_checked_then_refuses(compacted_rows, missing):
    del compacted_rows[0 if missing == "turn-end" else 3]
    with pytest.raises(restart.Refusal, match="background-work" if missing == "turn-end" else "busy"):
        restart.idle_gate(
            {"status": "idle", "statusUpdatedAt": (time.time() - 1000) * 1000},
            compacted_rows,
            config.read_restart_config({}),
        )


@pytest.mark.parametrize(("window", "threshold", "allowed"), [(100000, 10, False), (100000, 16, True)])
def test_given_post_tokens_when_context_configured_then_window_and_threshold_apply(
    compacted_rows, window, threshold, allowed
):
    settings = config.read_restart_config({})
    settings.update(context_window_tokens=window, context_threshold_pct=threshold)
    assert restart.context_gate(compacted_rows, settings) is allowed


@pytest.mark.parametrize("trigger", ["manual", "auto"])
def test_given_high_post_tokens_when_compaction_checked_then_only_auto_uses_fresh_arm(compacted_rows, trigger):
    compacted_rows[2]["compactMetadata"].update(trigger=trigger, postTokens=100000)
    assert restart.context_gate(compacted_rows, config.read_restart_config({})) is (trigger == "auto")


@pytest.mark.parametrize("rows", [[None], [{}], [{"title": "session-2"}], [{"session_id": "id-2"}]])
def test_given_ac_4_5_malformed_observer_rows_when_absent_then_unknown(monkeypatch, rows):
    monkeypatch.setattr(restart.time, "time", lambda: 1000)
    monkeypatch.setattr(
        restart,
        "_run",
        lambda argv: json.dumps({"observed_at": 1000, "complete": True, "status": "absent", "rows": rows}),
    )
    assert (
        restart.observer_verdict({"sessionId": "id-1", "name": "session-1", "tmux": "session-1:@1.%1"}, ["observer"])
        == "UNKNOWN"
    )


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([None], "UNKNOWN"),
        # A row with neither a session ID nor a title cannot be shown to be someone
        # else's, so it must not turn "target absent" into positive failure evidence.
        ([{}], "UNKNOWN"),
        ([{"name": "session-2"}], "FAILED"),
        ([{"sessionId": "id-2", "name": "session-2"}], "FAILED"),
    ],
)
def test_given_unrelated_local_rows_when_target_absent_then_listing_shape_decides_verdict(monkeypatch, rows, expected):
    monkeypatch.setattr(
        restart,
        "probe_for",
        lambda: SimpleNamespace(has_ended=lambda pid: False, start_time_match=lambda *args: StartTimeMatch.MATCH),
    )
    monkeypatch.setattr(restart.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(restart.socket, "socket", lambda *args: MagicMock())
    monkeypatch.setattr(restart, "_run", lambda argv: json.dumps(rows))
    record = {
        "pid": 101,
        "procStart": 101,
        "sessionId": "id-1",
        "name": "session-1",
        "nameSource": "user",
        "bridgeSessionId": "bridge-1",
        "messagingSocketPath": "socket",
    }
    assert restart.local_verdict(record) == expected


def test_given_ac_4_5_pagination_notice_when_observer_absent_then_unknown(monkeypatch):
    monkeypatch.setattr(restart.time, "time", lambda: 1000)
    monkeypatch.setattr(
        restart,
        "_run",
        lambda argv: json.dumps(
            {
                "observed_at": 1000,
                "complete": True,
                "status": "absent",
                "rows": [],
                "notice": "sessions beyond the first pages are missing from this listing",
            }
        ),
    )
    assert (
        restart.observer_verdict({"sessionId": "id-1", "name": "session-1", "tmux": "session-1:@1.%1"}, ["observer"])
        == "UNKNOWN"
    )


@pytest.mark.parametrize(("title", "expected"), [("session-1", "NO"), ("generated-title", "YES")])
def test_given_ac_4_2_configured_title_when_registry_and_peers_agree_then_drift_is_detected(
    tmp_path, monkeypatch, title, expected
):
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: tmp_path)
    monkeypatch.setattr(restart.Path, "home", lambda: tmp_path)
    (tmp_path / "session-meta-session-1.json").write_text(
        json.dumps({"engine": "c", "session": "session-1", "ai_name": "session-1"}), encoding="utf-8"
    )
    monkeypatch.setattr(restart, "local_verdict", lambda record: "VERIFIED")
    monkeypatch.setattr(restart, "observer_verdict", lambda *args: "VERIFIED")
    monkeypatch.setattr(restart, "_run", lambda *args: "")
    verdicts = restart.trigger_verdicts(
        {"sessionId": "id-1", "name": title, "nameSource": "user", "tmux": "session-1:@1.%1"}, {}
    )
    assert verdicts["unreachable"] == expected
