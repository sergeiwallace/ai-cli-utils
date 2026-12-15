"""Tests for cc_usage module — CC CLI per-call token tracking."""

import json
import urllib.error
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
from conftest import run_cli

from ai_cli.cc_usage import (
    EX_CONFIG,
    EX_TEMPFAIL,
    CCTokenEvent,
    PushResult,
    _decode_project_path,
    _extract_event,
    _load_cursor,
    _parse_iso,
    _push_to_api,
    _read_jsonl,
    _save_cursor,
    get_cursor_summary,
    scan_and_push,
    scan_new_events,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_assistant_entry(
    uuid="entry-1",
    session_id="sess-1",
    timestamp="2026-04-17T10:00:00Z",
    model="claude-opus-4-6",
    input_tokens=100,
    cache_creation=50,
    cache_read=25,
    output_tokens=200,
    version="2.1.0",
    git_branch="main",
    cwd="/home/user/myproject",
) -> dict:
    return {
        "type": "assistant",
        "uuid": uuid,
        "sessionId": session_id,
        "timestamp": timestamp,
        "version": version,
        "gitBranch": git_branch,
        "cwd": cwd,
        "message": {
            "model": model,
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_creation,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
            },
        },
    }


def _make_human_entry(uuid="h-1", timestamp="2026-04-17T10:00:00Z") -> dict:
    return {"type": "human", "uuid": uuid, "timestamp": timestamp, "message": "hello"}


def _write_jsonl(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def _event(uid="e1", session_id="s1") -> CCTokenEvent:
    return CCTokenEvent(
        id=uid,
        session_id=session_id,
        project_path="/myapp",
        machine="m",
        model="claude-opus-4-6",
        input_tokens=10,
        cache_creation_tokens=0,
        cache_read_tokens=0,
        output_tokens=20,
        cc_version="2.1.0",
        git_branch=None,
        occurred_at="2026-04-17T10:00:00+00:00",
    )


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def test_given_timestamps_when_parsed_then_each_is_utc_aware_or_none():
    rows = [
        ("2026-04-17T10:00:00Z", datetime(2026, 4, 17, 10, tzinfo=UTC)),
        ("2026-04-17T10:00:00+00:00", datetime(2026, 4, 17, 10, tzinfo=UTC)),
        ("2026-04-17T10:00:00", datetime(2026, 4, 17, 10, tzinfo=UTC)),
        ("not-a-date", None),
        (None, None),
    ]
    wrong = []
    for ts, expected in rows:
        got = _parse_iso(ts)
        if got != expected or (got is not None and got.tzinfo is None):
            wrong.append((ts, got))
    assert wrong == []


def test_given_project_dir_names_when_decoded_then_only_dash_encoded_ones_become_paths():
    rows = [("-Users-user-projects-myapp", "/Users/user/projects/myapp"), ("myproject", "myproject")]
    assert [(name, _decode_project_path(name)) for name, _ in rows] == rows


def test_given_an_assistant_entry_when_extracted_then_every_field_maps_and_cwd_backs_up_the_project():
    entry = _make_assistant_entry(cwd="/fallback/cwd")
    event = _extract_event(entry, "sess-1", "/myproject", "mymachine")
    assert event is not None
    assert (event.id, event.session_id, event.machine, event.model) == (
        "entry-1",
        "sess-1",
        "mymachine",
        "claude-opus-4-6",
    )
    assert (event.input_tokens, event.cache_creation_tokens, event.cache_read_tokens, event.output_tokens) == (
        100,
        50,
        25,
        200,
    )
    assert (event.cc_version, event.git_branch, event.project_path) == ("2.1.0", "main", "/myproject")
    assert _extract_event(entry, "sess-1", None, "machine").project_path == "/fallback/cwd"


def test_given_entries_without_usage_data_when_extracted_then_none_is_an_event():
    no_usage = _make_assistant_entry()
    no_usage["message"].pop("usage")
    no_uuid = _make_assistant_entry()
    no_uuid.pop("uuid")
    rows = {
        "human": _make_human_entry(),
        "no usage": no_usage,
        "no uuid": no_uuid,
        "bad timestamp": _make_assistant_entry(timestamp="not-a-date"),
    }
    assert [label for label, entry in rows.items() if _extract_event(entry, "sess-1", "/p", "m") is not None] == []


def test_given_jsonl_files_when_read_then_good_lines_return_and_missing_files_are_empty(tmp_path):
    good = tmp_path / "good.jsonl"
    _write_jsonl(good, [{"a": 1}, {"b": 2}])
    mixed = tmp_path / "mixed.jsonl"
    mixed.write_text('{"good": 1}\nnot-json\n{"also": 2}\n')
    rows = [(good, [{"a": 1}, {"b": 2}]), (mixed, [{"good": 1}, {"also": 2}]), (tmp_path / "absent.jsonl", [])]
    assert [(p, _read_jsonl(p)) for p, _ in rows] == rows


def test_given_cursor_files_when_loaded_then_missing_or_corrupt_read_empty_and_a_save_round_trips(tmp_path):
    cursor_file = tmp_path / "state" / "cursor.json"
    with patch("ai_cli.cc_usage._CURSOR_FILE", cursor_file), patch("ai_cli.cc_usage._STATE_DIR", tmp_path / "state"):
        assert _load_cursor() == {}
        _save_cursor({"sess-1": "2026-04-17T10:00:00+00:00"})
        assert _load_cursor() == {"sess-1": "2026-04-17T10:00:00+00:00"}
        cursor_file.write_text("not json")
        assert _load_cursor() == {}


# ---------------------------------------------------------------------------
# scan_new_events
# ---------------------------------------------------------------------------


def test_given_sessions_a_memory_file_and_a_cursor_when_scanned_then_only_new_assistant_events_return(tmp_path):
    projects_dir = tmp_path / "projects"
    proj_dir = projects_dir / "-Users-user-myapp"
    _write_jsonl(
        proj_dir / "sess-a.jsonl",
        [
            _make_human_entry(),
            _make_assistant_entry(uuid="old", timestamp="2026-04-17T09:00:00Z"),
            _make_assistant_entry(uuid="new", timestamp="2026-04-17T11:00:00Z"),
        ],
    )
    with (proj_dir / "sess-a.jsonl").open("a") as f:
        f.write("not-json\n")
    _write_jsonl(proj_dir / "sess-b.jsonl", [_make_assistant_entry(uuid="b1", timestamp="2026-04-17T10:30:00Z")])
    _write_jsonl(proj_dir / "memory.jsonl", [_make_assistant_entry(uuid="mem-entry")])
    cursor = {"sess-a": "2026-04-17T10:00:00+00:00"}

    with patch.dict("os.environ", {"AI_HOST": "mymachine"}):
        events, new_cursor = scan_new_events(claude_dir=projects_dir, cursor=cursor)

    assert [(e.id, e.session_id, e.machine, e.project_path) for e in events] == [
        ("new", "sess-a", "mymachine", "/Users/user/myapp"),
        ("b1", "sess-b", "mymachine", "/Users/user/myapp"),
    ]
    assert new_cursor == {"sess-a": "2026-04-17T11:00:00+00:00", "sess-b": "2026-04-17T10:30:00+00:00"}


def test_given_no_projects_dir_or_nothing_new_when_scanned_then_no_events_and_the_cursor_is_unchanged(tmp_path):
    projects_dir = tmp_path / "projects"
    _write_jsonl(
        projects_dir / "-Users-user-myapp" / "sess.jsonl",
        [_make_assistant_entry(uuid="e1", timestamp="2026-04-17T10:00:00Z")],
    )
    cursor = {"sess": "2026-04-17T12:00:00+00:00"}
    rows = [(tmp_path / "nonexistent", {}), (projects_dir, cursor)]
    got = [(d, scan_new_events(claude_dir=d, machine="m", cursor=c)) for d, c in rows]
    assert got == [(d, ([], c)) for d, c in rows]


# ---------------------------------------------------------------------------
# _push_to_api
# ---------------------------------------------------------------------------


def _response(body: dict) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = json.dumps(body).encode()
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def test_given_an_api_url_and_key_when_pushing_then_it_posts_with_bearer_auth_and_returns_the_counts():
    captured = {}

    def fake_open(req, timeout=None):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        return _response({"inserted": 3, "skipped": 1})

    with patch("ai_cli.cc_usage._open_no_redirect", fake_open):
        counts = _push_to_api([_event()], "https://example.com///", "mykey")
    assert counts == (3, 1)
    assert captured == {"url": "https://example.com/api/v1/usage/cc/ingest", "auth": "Bearer mykey"}

    with patch("ai_cli.cc_usage._open_no_redirect", side_effect=urllib.error.URLError("timeout")):
        with pytest.raises(urllib.error.URLError):
            _push_to_api([_event()], "https://example.com", "mykey")


def test_given_plaintext_or_userinfo_url_when_pushing_then_request_is_not_constructed():
    for api_url in ("http://example.com", "https://key@example.com", "https://éxample.com"):
        with patch("urllib.request.Request") as request:
            with pytest.raises(ValueError):
                _push_to_api([_event()], api_url, "mykey")
        request.assert_not_called()


# ---------------------------------------------------------------------------
# scan_and_push
# ---------------------------------------------------------------------------


class TestScanAndPush:
    _CONFIG_MISSING: ClassVar[dict] = {"usage_api": {}}
    _CONFIG_OK: ClassVar[dict] = {"usage_api": {"api_url": "https://example.com", "api_key": "ua-api-key"}}

    def test_scan_and_push_when_config_missing_then_error_names_the_section_read(self):
        """The error must name the section the code actually reads.

        A message pointing at a section the template no longer declares is
        unactionable, so the asserted name is derived from the key
        ``scan_and_push`` looks up rather than written out twice.
        """
        section = next(iter(self._CONFIG_MISSING))
        result = scan_and_push(config=self._CONFIG_MISSING)
        assert result.error is not None
        assert result.error_kind == "config"
        assert "api_url" in result.error or "api_key" in result.error
        assert f"[{section}]" in result.error

    def test_given_no_new_events_or_a_dry_run_when_scan_and_push_runs_then_nothing_is_pushed_or_saved(self):
        rows = [([], False), ([_event()], True)]
        wrong = []
        for events, dry_run in rows:
            with (
                patch("ai_cli.cc_usage._load_cursor", return_value={}),
                patch("ai_cli.cc_usage.scan_new_events", return_value=(events, {"s1": "2026-04-17T10:00:00+00:00"})),
                patch("ai_cli.cc_usage._push_to_api") as push,
                patch("ai_cli.cc_usage._save_cursor") as save,
            ):
                result = scan_and_push(config=self._CONFIG_OK, dry_run=dry_run)
            got = (push.called, save.called, result.new_events, result.inserted, result.error)
            if got != (False, False, len(events), 0, None):
                wrong.append((dry_run, got))
        assert wrong == []

    def test_scan_and_push_when_push_succeeds_then_saves_cursor(self):
        new_cursor = {"s1": "2026-04-17T10:00:00+00:00"}
        with (
            patch("ai_cli.cc_usage._load_cursor", return_value={}),
            patch("ai_cli.cc_usage.scan_new_events", return_value=([_event()], new_cursor)),
            patch("ai_cli.cc_usage._push_to_api", return_value=(1, 0)),
            patch("ai_cli.cc_usage._save_cursor") as mock_save,
        ):
            result = scan_and_push(config=self._CONFIG_OK)

        mock_save.assert_called_once_with(new_cursor)
        assert result.inserted == 1
        assert result.error is None

    def test_scan_and_push_when_push_fails_then_returns_error(self):
        with (
            patch("ai_cli.cc_usage._load_cursor", return_value={}),
            patch("ai_cli.cc_usage.scan_new_events", return_value=([_event()], {})),
            patch("ai_cli.cc_usage._push_to_api", side_effect=Exception("network error")),
            patch("ai_cli.cc_usage._save_cursor") as mock_save,
        ):
            result = scan_and_push(config=self._CONFIG_OK)

        mock_save.assert_not_called()
        assert result.error == "network error"
        assert result.error_kind == "transient"

    def test_given_config_or_transient_errors_when_push_command_runs_then_each_exits_with_its_code(self):
        rows = [("config", EX_CONFIG), ("transient", EX_TEMPFAIL)]
        got = []
        for kind, _ in rows:
            with patch("ai_cli.cc_usage.scan_and_push", return_value=PushResult(error="failed", error_kind=kind)):
                exit_code, _, _ = run_cli(["ai", "cc-usage", "push"])
            got.append((kind, exit_code))
        assert got == rows

    def test_scan_and_push_batches_large_event_sets(self):
        events = [_event(uid=f"e{i}") for i in range(1200)]
        call_sizes = []

        def fake_push(batch, api_url, api_key):
            call_sizes.append(len(batch))
            return len(batch), 0

        with (
            patch("ai_cli.cc_usage._load_cursor", return_value={}),
            patch("ai_cli.cc_usage.scan_new_events", return_value=(events, {})),
            patch("ai_cli.cc_usage._push_to_api", side_effect=fake_push),
            patch("ai_cli.cc_usage._save_cursor"),
        ):
            scan_and_push(config=self._CONFIG_OK)

        assert call_sizes == [500, 500, 200]


# ---------------------------------------------------------------------------
# get_cursor_summary
# ---------------------------------------------------------------------------


def test_given_empty_or_filled_cursors_when_summarised_then_counts_and_latest_push_follow_them():
    filled = {
        "sess-a": "2026-04-17T09:00:00+00:00",
        "sess-b": "2026-04-17T11:00:00+00:00",
        "sess-c": "2026-04-17T10:00:00+00:00",
    }
    rows = [
        ({}, {"sessions_tracked": 0, "last_push": None}),
        (filled, {"sessions_tracked": 3, "last_push": "2026-04-17T11:00:00+00:00"}),
    ]
    got = []
    for cursor, _ in rows:
        with patch("ai_cli.cc_usage._load_cursor", return_value=cursor):
            got.append((cursor, get_cursor_summary()))
    assert got == rows
