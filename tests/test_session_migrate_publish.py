"""Store publication through the migration and launch CLIs."""

from __future__ import annotations

import json

import pytest
import test_session_migrate
from test_session_migrate import NEW, OLD, _assignees, _finish, _ledger_finished, _migrate, _publish_calls
from test_session_migrate_on_launch import _launch

slot = test_session_migrate.slot
stores = test_session_migrate.stores
publish = test_session_migrate.publish


def test_given_an_assignee_race_when_migrated_then_the_unchanged_store_is_not_published(stores, publish, slot):
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    data["fail"][str(stores["workspace"])] = "reassigned"
    stores["db"].write_text(json.dumps(data), encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    assert _assignees(stores)["WS-1"] == "other-1"
    assert [call["cwd"] for call in _publish_calls(publish)] == [str(stores["repo"])]
    assert _ledger_finished(slot)


@pytest.mark.parametrize("section", ["archived_repos", "retired_stores", "malformed"])
def test_given_a_store_registry_when_migrated_then_only_listed_stores_are_skipped(
    stores, publish, monkeypatch, section
):
    monkeypatch.setattr("ai_cli.copier_update.get_canonical_source_repo", lambda: "registry")
    directory = stores["repo"].parent / "registry" / "config"
    directory.mkdir(parents=True)
    content = "[" if section == "malformed" else f"{section}:\n  - repo: workspace\n"
    (directory / "bd_fleet_prefixes.yaml").write_text(content, encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    published = {call["cwd"] for call in _publish_calls(publish)}
    assert str(stores["repo"]) in published
    assert _assignees(stores)["TST-1"] == NEW
    if section == "malformed":
        assert str(stores["workspace"]) in published
        assert _assignees(stores)["WS-1"] == NEW
    else:
        assert str(stores["workspace"]) not in published
        assert _assignees(stores)["WS-1"] == OLD
        assert str(stores["workspace"]) not in stores["log"].read_text(encoding="utf-8")


@pytest.mark.parametrize("failure", ["remote: repository is read-only", "push rejected: HTTP 403 Forbidden"])
def test_given_an_unwritable_remote_when_migrated_then_local_updates_are_verified_and_publish_is_recorded(
    stores, publish, slot, failure
):
    publish["control"].write_text(
        json.dumps({"exit": 6, "stdout": failure, "stderr": "push exited 6"}), encoding="utf-8"
    )

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    assert _assignees(stores)["WS-1"] == NEW
    assert "publish skipped" in out and failure in out
    assert _ledger_finished(slot)[-1]["verified"] is True
    assert _finish(stores["repo"], "-y")[0] == 0
    assert len(_publish_calls(publish)) == 2


@pytest.mark.parametrize("failure", ["HTTP 403: authentication failed", "push failed: connection timed out"])
def test_given_a_retryable_push_failure_when_finished_again_then_its_clean_diagnostic_and_pending_publish_survive(
    stores, publish, slot, failure
):
    noisy = f"{failure}\n\x1b[2K\r" + "⠋⠙⠹\r" * 500 + "\n" + "detail " * 500
    publish["control"].write_text(json.dumps({"exit": 6, "stderr": noisy}), encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 1, out + err
    assert _assignees(stores)["WS-1"] == NEW
    assert not _ledger_finished(slot)
    lines = [line for line in err.splitlines() if "publish FAILED" in line]
    assert lines and failure in lines[0]
    assert all(len(line) < 1500 and "⠋" not in line and "\x1b[2K" not in line for line in lines)
    code, out, err = _finish(stores["repo"], "--dry-run")
    assert code == 0, out + err
    assert "publish pending" in out
    assert len(_publish_calls(publish)) == 2
    publish["control"].write_text(json.dumps({"exit": 0}), encoding="utf-8")

    code, out, err = _finish(stores["repo"], "-y")

    assert code == 0, out + err
    assert len(_publish_calls(publish)) == 4
    assert _ledger_finished(slot)[-1]["verified"] is True


def test_given_a_pending_publish_when_launch_finds_the_remote_archived_then_it_records_completion_and_starts(
    stores, publish, slot
):
    publish["control"].write_text(json.dumps({"exit": 6}), encoding="utf-8")
    assert _migrate(stores["repo"], "-y")[0] == 1
    assert not _ledger_finished(slot)
    failure = "remote: This repository was archived so it is read-only."
    publish["control"].write_text(json.dumps({"exit": 6, "stderr": failure + "\r" + "⠋⠙" * 1000}), encoding="utf-8")

    code, out, err, launched = _launch(slot)

    assert code == 0, out + err
    assert [record["ai_name"] for record in launched] == [NEW]
    assert launched[0]["ledger"][-1]["verified"] is True
    logs = sorted((slot["state"] / "launch-logs").glob(f"c-{NEW}-*.log"))
    assert logs
    log = logs[-1].read_text(encoding="utf-8")
    assert f"finished the migration {OLD} -> {NEW}" in log
    assert "publish skipped" in log and failure in log and "⠋" not in log
    assert _launch(slot)[0] == 0
    assert len(_publish_calls(publish)) == 4


def test_given_a_peer_files_during_a_read_only_publish_when_migrated_then_local_rekeying_converges(
    stores, publish, slot
):
    peer = {"store": str(stores["repo"]), "rounds": 1, "assignee": OLD}
    failure = "remote: repository was archived"
    publish["control"].write_text(json.dumps({"exit": 6, "peer": peer, "stderr": failure}), encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    assert _assignees(stores)["PEER-1"] == NEW
    assert "publish skipped" in out and failure in out
    assert _ledger_finished(slot)[-1]["verified"] is True


def test_given_a_resolved_issue_returns_to_old_when_publish_fails_then_finish_retries_that_store(stores, publish, slot):
    assert _migrate(stores["repo"], "-y")[0] == 0
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    data["stores"][str(stores["workspace"])][0]["assignee"] = OLD
    stores["db"].write_text(json.dumps(data), encoding="utf-8")
    publish["control"].write_text(json.dumps({"exit": 6}), encoding="utf-8")

    assert _finish(stores["repo"], "-y")[0] == 1
    publish["control"].write_text(json.dumps({"exit": 0}), encoding="utf-8")
    code, out, err = _finish(stores["repo"], "-y")

    assert code == 0, out + err
    assert [call["cwd"] for call in _publish_calls(publish)[2:]] == [str(stores["workspace"])] * 2
    assert _ledger_finished(slot)[-1]["verified"] is True


class _Phase:
    def outcome(self, line):
        pass


class _Reporter:
    def __init__(self):
        self.warnings = []

    def phase(self, name):
        return _Phase()

    def warning(self, phase, message):
        self.warnings.append(message)

    def detail(self, phase, message):
        pass


def test_given_a_restart_finish_that_raises_noisy_output_when_the_agent_restarts_then_the_warning_is_short_and_clean(
    monkeypatch, tmp_path
):
    import ai_cli.session_migrate as migrate
    from ai_cli import main

    noise = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏\n" * 300
    monkeypatch.setattr(migrate, "pending_finishes", lambda name, state_dir=None: [("old-1", tmp_path)])

    def failing_finish(*args, **kwargs):
        raise RuntimeError("publish failed\n" + noise + "remote rejected the push")

    monkeypatch.setattr(migrate, "finish_session", failing_finish)
    reporter = _Reporter()

    main._finish_migrations_on_restart("session-tmux", "new-1", reporter)

    (warning,) = reporter.warnings
    assert "migration old-1 -> new-1 not finished: publish failed" in warning
    assert "restarting the agent" in warning
    assert not any(0x2800 <= ord(char) <= 0x28FF for char in warning)
    assert len(warning) < 1500
