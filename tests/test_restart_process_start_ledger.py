"""A background launch older than the live agent process is not live work (AI-CLI-4jh5j).

Background tasks end with their agent process, so a launch stamped before the process started can
never still be running. Every other launch, and every launch whose age cannot be read, still counts.
"""

import json
from datetime import UTC, datetime

import psutil
import pytest

from ai_cli import config
from ai_cli import session_restart as restart

PROCESS_START = datetime(2026, 12, 4, 0, 41, 16, tzinfo=UTC).timestamp()


def write_transcript(path, launches):
    rows = []
    for task_id, stamp in launches:
        row = {"type": "user", "message": {"content": "x"}, "toolUseResult": {"backgroundTaskId": task_id}}
        if stamp is not None:
            row["timestamp"] = stamp
        rows.append(row)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def test_given_an_unfinished_launch_before_the_process_started_when_read_then_it_is_not_counted(tmp_path):
    transcript = write_transcript(tmp_path / "t.jsonl", [("old", "2026-12-03T10:00:00.000Z")])

    assert restart.transcript_tail(transcript, PROCESS_START) == [
        {
            "type": "user",
            "message": {"content": "x"},
            "toolUseResult": {"backgroundTaskId": "old"},
            "timestamp": "2026-12-03T10:00:00.000Z",
        }
    ]


def test_given_an_unfinished_launch_after_the_process_started_when_read_then_it_refuses_background_work(tmp_path):
    transcript = write_transcript(tmp_path / "t.jsonl", [("live", "2026-12-04T09:00:00.000Z")])

    with pytest.raises(restart.Refusal) as refused:
        restart.transcript_tail(transcript, PROCESS_START)

    assert refused.value.reason == "background-work"


@pytest.mark.parametrize("stamp", [None, "not a time", "", 12])
def test_given_a_launch_with_no_usable_timestamp_when_read_then_it_stays_in_scope(tmp_path, stamp):
    transcript = write_transcript(tmp_path / "t.jsonl", [("odd", stamp)])

    with pytest.raises(restart.Refusal) as refused:
        restart.transcript_tail(transcript, PROCESS_START)

    assert refused.value.reason == "background-work"


def test_given_an_old_unfinished_launch_when_the_process_start_is_unknown_then_it_refuses_as_before(tmp_path):
    transcript = write_transcript(tmp_path / "t.jsonl", [("old", "2026-12-03T10:00:00.000Z")])

    with pytest.raises(restart.Refusal) as refused:
        restart.transcript_tail(transcript)

    assert refused.value.reason == "background-work"


def test_given_an_unreadable_process_start_when_a_record_is_read_then_the_old_launch_still_refuses(
    tmp_path, monkeypatch
):
    transcript = write_transcript(tmp_path / "t.jsonl", [("old", "2026-12-03T10:00:00.000Z")])
    monkeypatch.setattr(restart, "transcript_path", lambda record: transcript)

    def gone(pid):
        raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(restart.psutil, "Process", gone)

    with pytest.raises(restart.Refusal) as refused:
        restart.record_tail({"pid": 1})

    assert refused.value.reason == "background-work"


def test_given_a_readable_process_start_when_a_record_is_read_then_older_launches_are_ignored(tmp_path, monkeypatch):
    transcript = write_transcript(tmp_path / "t.jsonl", [("old", "2026-12-03T10:00:00.000Z")])
    monkeypatch.setattr(restart, "transcript_path", lambda record: transcript)
    monkeypatch.setattr(
        restart.psutil, "Process", lambda pid: type("P", (), {"create_time": lambda self: PROCESS_START})()
    )

    assert len(restart.record_tail({"pid": 1})) == 1


@pytest.mark.parametrize(
    ("stamp", "counts"),
    [
        ("2026-12-03T19:30:00+05:00", False),
        ("2026-12-03T19:50:00-05:00", True),
        ("2026-12-04T00:41:15", False),
        ("2026-12-04T00:41:17", True),
    ],
)
def test_given_offsets_when_stamps_are_compared_then_both_sides_are_in_utc(tmp_path, stamp, counts):
    transcript = write_transcript(tmp_path / "t.jsonl", [("zoned", stamp)])

    if counts:
        with pytest.raises(restart.Refusal):
            restart.transcript_tail(transcript, PROCESS_START)
    else:
        restart.transcript_tail(transcript, PROCESS_START)


def test_given_a_saved_ledger_when_the_process_start_changes_then_it_is_scanned_again(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: tmp_path / "state")
    transcript = write_transcript(tmp_path / "t.jsonl", [("earlier", "2026-12-04T09:00:00.000Z")])
    with pytest.raises(restart.Refusal):
        restart.transcript_tail(transcript, PROCESS_START, incremental=True)

    restarted = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC).timestamp()

    assert len(restart.transcript_tail(transcript, restarted, incremental=True)) == 1
