"""Restart checks exercise a real temporary configuration, registry and decision log."""

import json
from pathlib import Path

import pytest

from ai_cli import config
from ai_cli import session_registry as registry
from ai_cli import session_restart_policy as policy

SESSION = "session-1"
SETTINGS = ("relaunch", "reattach", "if_running_after")


@pytest.fixture
def restart_files(tmp_path, monkeypatch):
    for variable, folder in (
        ("XDG_STATE_HOME", "state"),
        ("LOCALAPPDATA", "state"),
        ("XDG_CONFIG_HOME", "config"),
        ("APPDATA", "config"),
    ):
        monkeypatch.setenv(variable, str(tmp_path / folder))
    cfg = Path(config.config_file_text())
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[machine]\nhost_id = "test-host"\nos_type = "linux"\n', encoding="utf-8")
    record_path = registry.registry_path()
    record_path.parent.mkdir(parents=True)
    record_path.write_text(
        json.dumps(
            {
                "schema": 2,
                "machine": "test-host",
                "sessions": [
                    {"name": SESSION, "kind": "local", "owning_host": "test-host", "boot_id": "test-boot-0000"}
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("ai_cli.session_reconcile._process_alive", lambda record: True)
    return cfg, record_path, record_path.parent / "session-restart" / "decisions.jsonl"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("relaunch", "if_running"),
        ("reattach", "if_running"),
        ("if_running_after", ["machine_reboot", "terminal_quit_or_crash"]),
    ],
)
def test_given_unset_settings_when_checked_then_shipped_defaults_resolve(restart_files, key, value):
    decision = policy.decide_restart(SESSION)
    assert decision["settings"][key] == {"value": value, "source": "default"}


def test_given_shipped_config_when_checked_then_no_setting_defaults_to_always(restart_files):
    cfg, _, _ = restart_files
    cfg.write_text(config.DEFAULT_CONFIG, encoding="utf-8")
    decision = policy.decide_restart(SESSION)
    assert all(decision["settings"][key]["value"] != "always" for key in SETTINGS)


@pytest.mark.parametrize(
    ("key", "first", "second"),
    [
        ("relaunch", "never", "always"),
        ("reattach", "always", "never"),
        ("if_running_after", ["machine_reboot"], ["terminal_quit_or_crash"]),
    ],
)
def test_given_changed_machine_config_when_rechecked_then_latest_value_resolves(restart_files, key, first, second):
    cfg, _, _ = restart_files
    machine = cfg.read_text(encoding="utf-8")
    for value in (first, second):
        cfg.write_text(machine + f"\n[session_restart]\n{key} = {json.dumps(value)}\n", encoding="utf-8")
        decision = policy.decide_restart(SESSION)
        assert decision["settings"][key] == {"value": value, "source": "machine"}


@pytest.mark.parametrize("source", ["machine", "session"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("relaunch", "auto"),
        ("reattach", False),
        ("if_running_after", ["manual_exit"]),
        ("if_running_after", ["other"]),
        ("if_running_after", "machine_reboot"),
    ],
)
def test_given_invalid_setting_when_checked_then_refusal_logs_the_value(restart_files, source, key, value):
    cfg, record_path, log = restart_files
    if source == "machine":
        encoded = "false" if value is False else json.dumps(value)
        cfg.write_text(f"[session_restart]\n{key} = {encoded}\n", encoding="utf-8")
    else:
        doc = json.loads(record_path.read_text(encoding="utf-8"))
        doc["sessions"][0]["restart"] = {key: value}
        record_path.write_text(json.dumps(doc), encoding="utf-8")
    before = record_path.read_bytes()
    decision = policy.decide_restart(SESSION)
    assert decision["relaunch"]["verdict"] == decision["reattach"]["verdict"] == "refused"
    assert decision["action"]["taken"] is False
    assert record_path.read_bytes() == before
    logged = json.loads(log.read_text(encoding="utf-8"))
    assert logged["settings"][key] == {"source": source, "value": value}
    assert repr(value) in logged["relaunch"]["reason"]


def test_given_registered_session_when_checked_then_one_complete_line_is_appended(restart_files):
    _, record_path, log = restart_files
    doc = json.loads(record_path.read_text(encoding="utf-8"))
    doc["sessions"][0].update(
        exit={"at": "2026-01-01T00:00:00Z", "cause": "manual_exit"},
        reservation={"status": "reserved", "token": "example-token"},
    )
    record_path.write_text(json.dumps(doc), encoding="utf-8")
    first = policy.decide_restart(SESSION, trigger="terminal_start")
    second = policy.decide_restart(SESSION)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [first, second]
    assert first["decision_id"] != second["decision_id"]
    assert set(first) == {
        "schema",
        "at",
        "decision_id",
        "event",
        "decided_by",
        "session",
        "trigger",
        "host",
        "dry_run",
        "boot_id",
        "record_boot_id",
        "boot_match",
        "process_alive",
        "interruption",
        "recovery_attachment",
        "status",
        "at_interruption",
        "recovery_eligibility",
        "evidence",
        "validation",
        "previous_end",
        "reported_end",
        "settings",
        "relaunch",
        "reattach",
        "action",
        "conflict",
        "end_evidence_source",
        "incarnation_id",
        "interrupted_generation",
        "reservation",
        "stale_keys",
    }
    assert first["trigger"] == "terminal_start"
    assert first["boot_match"] is True
    assert first["process_alive"] is True
    assert set(first["settings"]) == {*SETTINGS, "resume_prompt"}
    assert first["previous_end"]["kind"] == "manual_exit"
    assert first["reservation"] == {"decision_id": None, "status": "reserved", "expires_at": None}
    assert first["relaunch"]["rule"] == first["reattach"]["verdict"] == "not-implemented"


def test_given_unwritable_log_when_checked_then_verdict_survives_and_stderr_reports(restart_files, capsys):
    _, _, log = restart_files
    log.parent.mkdir()
    log.mkdir()
    decision = policy.decide_restart(SESSION)
    assert decision["relaunch"]["verdict"] == "not-implemented"
    assert "Unable to write restart decision log" in capsys.readouterr().err


def test_given_full_log_when_checked_then_rotation_retains_three_archives(restart_files, monkeypatch):
    _, _, log = restart_files
    monkeypatch.setattr(policy, "_LOG_MAX_BYTES", 1)
    decisions = [policy.decide_restart(SESSION) for _ in range(5)]
    assert json.loads(log.read_text(encoding="utf-8")) == decisions[-1]
    for number in range(1, 4):
        assert json.loads(log.with_suffix(f".jsonl.{number}").read_text(encoding="utf-8")) == decisions[-1 - number]
    assert not log.with_suffix(".jsonl.4").exists()


def test_given_unknown_session_when_checked_then_no_decision_is_written(restart_files):
    _, _, log = restart_files
    with pytest.raises(ValueError, match="unknown session: missing-session"):
        policy.decide_restart("missing-session")
    assert not log.parent.exists()
