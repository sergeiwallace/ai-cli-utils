"""The guarded check reads only the appended transcript rows once a verified ledger exists."""

import json
import os
import time

import pytest

from ai_cli import config
from ai_cli import session_restart as restart


@pytest.fixture
def state_home(monkeypatch, tmp_path):
    home = tmp_path / "state"
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: home)
    return home


@pytest.fixture
def parses(monkeypatch):
    calls = []
    real = restart.json.loads

    def counting(value, *args, **kwargs):
        if isinstance(value, bytes):
            calls.append(1)
        return real(value, *args, **kwargs)

    monkeypatch.setattr(restart.json, "loads", counting)
    return calls


def turn(index):
    return {"type": "assistant", "uuid": f"u{index}", "message": {"id": f"m{index}", "content": "x"}}


def launch(task_id):
    return {"type": "user", "toolUseResult": {"backgroundTaskId": task_id}}


def completion(task_id):
    return {
        "type": "user",
        "message": {
            "content": f"<task-notification><task-id>{task_id}</task-id><status>completed</status></task-notification>"
        },
    }


def write(path, rows, mode="w"):
    with path.open(mode, encoding="utf-8", newline="\n") as output:
        for row in rows:
            output.write(json.dumps(row) + "\n")


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "projects" / "session.jsonl"
    path.parent.mkdir()
    return path


def test_given_appended_rows_when_checked_again_then_only_the_new_rows_are_parsed(state_home, parses, transcript):
    write(transcript, [turn(i) for i in range(50)])
    restart.transcript_tail(transcript, incremental=True)
    assert len(parses) == 50

    parses.clear()
    write(transcript, [turn(i) for i in range(50, 55)], mode="a")
    rows = restart.transcript_tail(transcript, incremental=True)

    assert len(parses) == 5
    assert rows == restart.transcript_tail(transcript)


def test_given_an_unchanged_transcript_when_checked_again_then_nothing_is_parsed_or_rewritten(
    state_home, parses, transcript
):
    write(transcript, [turn(i) for i in range(10)])
    restart.transcript_tail(transcript, incremental=True)
    ledger = restart._ledger_path(transcript)
    stamp = ledger.stat().st_mtime_ns

    parses.clear()
    restart.transcript_tail(transcript, incremental=True)

    assert parses == []
    assert ledger.stat().st_mtime_ns == stamp


def test_given_a_truncated_transcript_when_checked_then_it_is_scanned_in_full(state_home, parses, transcript):
    write(transcript, [turn(i) for i in range(50)])
    restart.transcript_tail(transcript, incremental=True)

    write(transcript, [turn(i) for i in range(100, 103)])
    parses.clear()
    rows = restart.transcript_tail(transcript, incremental=True)

    assert len(parses) == 3
    assert [row["uuid"] for row in rows] == ["u100", "u101", "u102"]


def test_given_a_rotated_transcript_when_checked_then_it_is_scanned_in_full(state_home, parses, tmp_path, transcript):
    write(transcript, [turn(i) for i in range(5)])
    restart.transcript_tail(transcript, incremental=True)

    replacement = tmp_path / "replacement.jsonl"
    write(replacement, [turn(i) for i in range(200, 220)])
    replacement.replace(transcript)
    parses.clear()
    rows = restart.transcript_tail(transcript, incremental=True)

    assert len(parses) == 20
    assert rows[0]["uuid"] == "u200"


def test_given_a_rewritten_last_line_with_same_size_and_mtime_when_checked_then_it_is_scanned_in_full(
    state_home, parses, transcript
):
    write(transcript, [turn(i) for i in range(10)])
    restart.transcript_tail(transcript, incremental=True)

    before = transcript.stat()
    transcript.write_bytes(transcript.read_bytes().replace(b'"u9"', b'"v9"'))
    os.utime(transcript, ns=(before.st_atime_ns, before.st_mtime_ns))
    parses.clear()
    rows = restart.transcript_tail(transcript, incremental=True)

    assert len(parses) == 10
    assert rows[-1]["uuid"] == "v9"


@pytest.mark.parametrize("damage", ["garbage", "schema", "shape"])
def test_given_an_unusable_ledger_when_checked_then_it_is_scanned_in_full_and_repaired(
    state_home, parses, transcript, damage
):
    write(transcript, [turn(i) for i in range(10)])
    restart.transcript_tail(transcript, incremental=True)
    ledger = restart._ledger_path(transcript)
    if damage == "garbage":
        ledger.write_text("{not json", encoding="utf-8")
    else:
        state = json.loads(ledger.read_text(encoding="utf-8"))
        if damage == "schema":
            state["schema"] = restart.LEDGER_SCHEMA + 1
        else:
            state["tasks"] = {"t": [7, 7]}
        ledger.write_text(json.dumps(state), encoding="utf-8")

    parses.clear()
    rows = restart.transcript_tail(transcript, incremental=True)
    assert len(parses) == 10
    assert len(rows) == 10

    parses.clear()
    restart.transcript_tail(transcript, incremental=True)
    assert parses == []


def test_given_a_launch_before_the_resume_offset_when_checked_then_it_stays_unfinished_until_completed(
    state_home, parses, transcript
):
    write(transcript, [launch("task-1"), *[turn(i) for i in range(20)]])
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.transcript_tail(transcript, incremental=True)

    write(transcript, [turn(i) for i in range(20, 23)], mode="a")
    parses.clear()
    with pytest.raises(restart.Refusal, match="background-work") as unfinished:
        restart.transcript_tail(transcript, incremental=True)
    assert unfinished.value.detail == "unfinished background launch"
    assert len(parses) == 3

    write(transcript, [completion("task-1")], mode="a")
    parses.clear()
    rows = restart.transcript_tail(transcript, incremental=True)
    assert len(parses) == 1
    assert len(rows) == 25


def test_given_a_completion_before_the_launch_when_resumed_then_the_task_is_finished(state_home, parses, transcript):
    write(transcript, [completion("task-1"), *[turn(i) for i in range(5)]])
    restart.transcript_tail(transcript, incremental=True)

    write(transcript, [launch("task-1")], mode="a")
    rows = restart.transcript_tail(transcript, incremental=True)

    assert len(rows) == 7


def test_given_an_incremental_scan_when_it_finishes_then_the_ledger_lives_in_the_state_dir_not_beside_the_transcript(
    state_home, transcript
):
    write(transcript, [turn(0)])
    restart.transcript_tail(transcript, incremental=True)

    ledger = restart._ledger_path(transcript)
    assert ledger.is_file()
    assert ledger.is_relative_to(state_home / "restart-session")
    assert sorted(path.name for path in transcript.parent.iterdir()) == ["session.jsonl"]


def test_given_a_stale_ledger_for_another_transcript_when_one_is_saved_then_it_is_removed(state_home, transcript):
    write(transcript, [turn(0)])
    restart.transcript_tail(transcript, incremental=True)
    stale = restart._ledger_path(transcript).parent / "old.json"
    stale.write_text("{}", encoding="utf-8")
    old = time.time() - 3 * 86400 - 60
    os.utime(stale, (old, old))
    recent = restart._ledger_path(transcript).parent / "recent.json"
    recent.write_text("{}", encoding="utf-8")

    write(transcript, [turn(1)], mode="a")
    restart.transcript_tail(transcript, incremental=True, retention_days=3)

    assert not stale.exists()
    assert recent.exists()


def test_given_the_default_retention_when_a_ledger_is_saved_then_a_ledger_inside_it_is_kept(state_home, transcript):
    write(transcript, [turn(0)])
    restart.transcript_tail(transcript, incremental=True)
    inside = restart._ledger_path(transcript).parent / "inside.json"
    inside.write_text("{}", encoding="utf-8")
    age = time.time() - (config.HEALTH_DEFAULTS["ledger_retention_days"] - 1) * 86400
    os.utime(inside, (age, age))

    write(transcript, [turn(1)], mode="a")
    restart.transcript_tail(transcript, incremental=True)

    assert inside.exists()


@pytest.mark.parametrize("value", [0, -1, 1.5, True, "14"])
def test_given_an_invalid_ledger_retention_when_the_health_config_is_read_then_it_is_refused(value):
    with pytest.raises(ValueError, match="ledger_retention_days"):
        config.read_health_config({"restart_session": {"health": {"ledger_retention_days": value}}})


def test_given_a_configured_retention_when_the_health_config_is_read_then_it_is_returned():
    health = config.read_health_config({"restart_session": {"health": {"ledger_retention_days": 30}}})

    assert health["ledger_retention_days"] == 30


def test_given_a_transcript_that_grows_during_the_first_scan_when_checked_again_then_only_the_growth_is_parsed(
    state_home, parses, transcript, monkeypatch
):
    write(transcript, [turn(i) for i in range(50)])
    real = restart._background_events
    grown = []

    def append_once(row):
        if not grown:
            grown.append(1)
            write(transcript, [turn(i) for i in range(50, 53)], mode="a")
        return real(row)

    monkeypatch.setattr(restart, "_background_events", append_once)
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.transcript_tail(transcript, incremental=True)
    monkeypatch.setattr(restart, "_background_events", real)

    parses.clear()
    rows = restart.transcript_tail(transcript, incremental=True)

    assert len(parses) == 3
    assert rows == restart.transcript_tail(transcript)


def test_given_a_partial_last_line_during_the_first_scan_when_it_completes_then_it_is_parsed_once(
    state_home, parses, transcript
):
    write(transcript, [turn(i) for i in range(10)])
    full = json.dumps(turn(10)) + "\n"
    with transcript.open("a", encoding="utf-8") as output:
        output.write(full[:20])
    with pytest.raises(restart.Refusal, match="background-work"):
        restart.transcript_tail(transcript, incremental=True)

    with transcript.open("a", encoding="utf-8") as output:
        output.write(full[20:])
    parses.clear()
    rows = restart.transcript_tail(transcript, incremental=True)

    assert len(parses) == 1
    assert rows[-1]["uuid"] == "u10"


def test_given_a_full_scan_when_the_ledger_is_not_requested_then_no_state_is_written(state_home, transcript):
    write(transcript, [turn(0)])

    restart.transcript_tail(transcript)

    assert not (state_home / "restart-session" / "transcript-ledger").exists()


@pytest.fixture
def bytes_read(monkeypatch, transcript):
    counted = []
    real = type(transcript).open

    class Counting:
        def __init__(self, handle):
            self.handle = handle

        def read(self, size=-1):
            data = self.handle.read(size)
            counted.append(len(data))
            return data

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self.handle.__exit__(*exc)

    def opening(self, *args, **kwargs):
        handle = real(self, *args, **kwargs)
        return Counting(handle) if self == transcript and "b" in (args[0] if args else "") else handle

    monkeypatch.setattr(type(transcript), "open", opening)
    return counted


def write_malformed(path, rows_before, bad, rows_after):
    write(path, rows_before)
    with path.open("ab") as output:
        output.write(bad + b"\n")
    write(path, rows_after, mode="a")


def test_given_a_malformed_row_when_checked_three_times_then_later_passes_read_no_new_bytes_and_stay_healthy(
    state_home, bytes_read, transcript
):
    write_malformed(transcript, [turn(i) for i in range(20)], b'{"type": "assistant", "message": {"id"', [turn(20)])
    assert not state_home.exists()

    first = restart.transcript_tail(transcript, incremental=True)
    assert first.skipped == 1
    assert restart._ledger_path(transcript).is_file()

    write(transcript, [turn(21)], mode="a")
    bytes_read.clear()
    second = restart.transcript_tail(transcript, incremental=True)
    appended = len(json.dumps(turn(21))) + 1
    assert sum(bytes_read) == 2 * appended

    bytes_read.clear()
    third = restart.transcript_tail(transcript, incremental=True)

    assert sum(bytes_read) == appended
    assert third.skipped == second.skipped == 1
    assert [row["uuid"] for row in third][-2:] == ["u20", "u21"]


def test_given_a_malformed_row_naming_a_background_task_when_checked_again_then_it_refuses_without_a_rescan(
    state_home, bytes_read, transcript
):
    bad = b'{"type": "user", "toolUseResult": {"backgroundTaskId": "t1"'
    write_malformed(transcript, [turn(i) for i in range(20)], bad, [turn(20)])
    with pytest.raises(restart.Refusal) as refused:
        restart.transcript_tail(transcript, incremental=True)
    assert refused.value.reason == "background-work"

    bytes_read.clear()
    with pytest.raises(restart.Refusal):
        restart.transcript_tail(transcript, incremental=True)

    whole = transcript.stat().st_size
    assert sum(bytes_read) < whole - 19 * (len(json.dumps(turn(0))) + 1)
