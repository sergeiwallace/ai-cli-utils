"""Tests for quota_db — SQLite storage layer for Claude usage telemetry."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

import ai_cli.quota_db as quota_db


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path):
    """Each test gets a fresh in-memory quota DB."""
    db_path = tmp_path / "quota.db"
    quota_db.set_db_path(db_path)
    yield
    quota_db.set_db_path(None)  # type: ignore[arg-type]


_ANCHOR = datetime(2026, 4, 4, 6, 0, 0, tzinfo=UTC)


def _insert_snapshot(usage_percent: float, week_start: str, snapshotted_at: str) -> None:
    conn = quota_db._get_conn()
    conn.execute(
        "INSERT INTO quota_snapshots (usage_percent, week_start, snapshotted_at) VALUES (?, ?, ?)",
        (usage_percent, week_start, snapshotted_at),
    )
    conn.commit()
    conn.close()


def _clear_snapshots() -> None:
    conn = quota_db._get_conn()
    conn.execute("DELETE FROM quota_snapshots")
    conn.commit()
    conn.close()


# --- quota week boundaries ---


def test_given_times_around_the_reset_anchor_when_placing_them_then_week_start_and_next_reset_are_as_tabled():
    """Week boundaries are whole weeks from the anchor, before and after it."""
    rows = [
        # now, week start, next reset
        (datetime(2026, 4, 2, 12, 0, 0, tzinfo=UTC), "2026-03-28T06:00:00Z", "2026-04-04T06:00:00Z"),
        (datetime(2026, 4, 5, 12, 0, 0, tzinfo=UTC), "2026-04-04T06:00:00Z", "2026-04-11T06:00:00Z"),
        (_ANCHOR, "2026-04-04T06:00:00Z", "2026-04-11T06:00:00Z"),
        (datetime(2026, 4, 15, 12, 0, 0, tzinfo=UTC), "2026-04-11T06:00:00Z", "2026-04-18T06:00:00Z"),
    ]
    with patch("ai_cli.quota_db._get_reset_anchor_utc", return_value=_ANCHOR):
        got = [(now, quota_db._get_current_week_start(now), quota_db._get_reset_at(now)) for now, _, _ in rows]
    assert got == rows


def test_given_a_reset_exactly_one_week_before_the_anchor_when_asking_the_next_reset_then_it_is_the_anchor():
    now = _ANCHOR - timedelta(seconds=quota_db._WEEK_SECONDS)
    with patch("ai_cli.quota_db._get_reset_anchor_utc", return_value=_ANCHOR):
        assert quota_db._get_reset_at(now) == "2026-04-04T06:00:00Z"


# --- usage and snapshots ---


def test_given_usage_reports_from_two_sessions_when_recorded_then_deltas_never_go_negative_and_the_week_sums_them():
    quota_db.record_usage("sess-1", "host-a", "claude-sonnet", 1000)
    quota_db.record_usage("sess-1", "host-a", "claude-sonnet", 1500)
    # A lower total (a restarted session) adds nothing rather than a negative delta.
    quota_db.record_usage("sess-1", "host-a", "claude-sonnet", 800)
    quota_db.record_usage("sess-2", "host-b", "claude-opus", 600)
    conn = quota_db._get_conn()
    deltas = [r["delta_tokens"] for r in conn.execute("SELECT delta_tokens FROM usage_records ORDER BY id")]
    total = conn.execute("SELECT total_consumed FROM weekly_state").fetchone()["total_consumed"]
    conn.close()
    assert deltas == [1000, 500, 0, 600]
    assert total == 2100
    status = quota_db.get_current_status()
    assert status["total_consumed"] == 2100
    assert {(s["session_id"], s["tokens"]) for s in status["per_session_breakdown"]} == {
        ("sess-1", 1500),
        ("sess-2", 600),
    }


def test_given_full_and_partial_snapshots_when_recorded_then_fields_are_stored_and_omitted_ones_are_null():
    quota_db.record_quota_snapshot(usage_percent=72.5, session_pct=15.0, weekly_sonnet_pct=40.0, extra_pct=0.0)
    quota_db.record_quota_snapshot(usage_percent=30.0)
    conn = quota_db._get_conn()
    rows = [
        tuple(r)
        for r in conn.execute(
            "SELECT usage_percent, session_pct, weekly_sonnet_pct, extra_pct FROM quota_snapshots ORDER BY id"
        )
    ]
    last_snapshot_at = conn.execute("SELECT last_snapshot_at FROM weekly_state").fetchone()["last_snapshot_at"]
    conn.close()
    assert rows == [(72.5, 15.0, 40.0, 0.0), (30.0, None, None, None)]
    assert last_snapshot_at is not None


def test_given_snapshot_histories_when_computing_the_burn_rate_then_the_rate_follows_the_snapshots():
    week = "2026-04-04T06:00:00Z"
    rows = [
        # snapshots (percent, at), expected actual %/day, expected %/day
        ([], 0.0, 0.0),
        ([(14.3, "2026-04-05T06:00:00Z")], 14.3, 100.0 / 7.0),
        ([(10.0, "2026-04-04T06:00:00Z"), (24.3, "2026-04-05T06:00:00Z")], 14.3, 100.0 / 7.0),
    ]
    wrong = []
    for snapshots, actual, expected in rows:
        _clear_snapshots()
        for pct, at in snapshots:
            _insert_snapshot(pct, week, at)
        result = quota_db.compute_burn_rate(week)
        multiplier = round(actual / expected, 2) if expected else 0.0
        if (
            result["actual_pct_per_day"] != pytest.approx(actual, abs=0.1)
            or result["expected_pct_per_day"] != pytest.approx(expected)
            or result["multiplier"] != pytest.approx(multiplier, abs=0.01)
        ):
            wrong.append((snapshots, result))
    assert wrong == []


# --- status and history ---


def test_given_no_data_when_reading_status_then_it_is_empty_with_time_left_in_the_week():
    result = quota_db.get_current_status()
    assert result["latest_snapshot"] is None
    assert result["total_consumed"] == 0
    assert result["per_session_breakdown"] == []
    assert result["alerts"] == []
    assert 0 <= result["days_remaining"] <= 7


def test_given_usage_levels_when_reading_status_then_the_alert_names_the_band():
    rows = [(40.0, None), (55.0, "half"), (80.0, "approaching"), (92.0, "critical")]
    wrong = []
    for pct, word in rows:
        _clear_snapshots()
        quota_db.record_quota_snapshot(usage_percent=pct)
        result = quota_db.get_current_status()
        band_alerts = [a for a in result["alerts"] if a.startswith("Usage at")]
        expected_count = 0 if word is None else 1
        band_ok = len(band_alerts) == expected_count and all(word in a for a in band_alerts)
        if result["latest_snapshot"]["usage_percent"] != pct or not band_ok:
            wrong.append((pct, result["alerts"]))
    assert wrong == []


def test_given_no_snapshots_or_two_in_one_week_when_reading_history_then_one_row_per_week():
    assert quota_db.get_weekly_history() == []
    _insert_snapshot(30.0, "2026-04-04T06:00:00Z", "2026-04-05T06:00:00Z")
    _insert_snapshot(55.0, "2026-04-04T06:00:00Z", "2026-04-06T06:00:00Z")
    assert quota_db.get_weekly_history() == [
        {"week_start": "2026-04-04T06:00:00Z", "peak_percent": 55.0, "total_consumed": 0, "snapshot_count": 2}
    ]


class TestGetResetAnchorUtc:
    def test_when_load_config_raises_then_uses_default(self, tmp_path):
        """Exception in load_config falls back to _DEFAULT_RESET_ANCHOR."""
        missing = tmp_path / "no-anchor.txt"
        with patch.object(quota_db, "_get_reset_anchor_path", return_value=missing):
            with patch("ai_cli.config.load_config", side_effect=Exception("no config")):
                result = quota_db._get_reset_anchor_utc()
        assert result == datetime(2026, 4, 4, 6, 0, 0, tzinfo=UTC)


class TestGetQuotaDbPath:
    def test_when_no_override_then_uses_home_state_dir(self, tmp_path):
        """The statusline script opens this path directly, so it is a contract."""
        # Temporarily clear the module-level override set by autouse fixture
        with patch.object(quota_db, "_DB_PATH_OVERRIDE", None):
            with patch("pathlib.Path.home", return_value=tmp_path):
                result = quota_db._get_quota_db_path()
        expected = tmp_path / ".local" / "state" / "ai-cli" / "quota.db"
        assert result == expected
        assert (tmp_path / ".local" / "state" / "ai-cli").exists()


# --- notification log ---


def _log(*, source="quota-watch", title="Alert", failed=()):
    quota_db.log_notification(
        source=source,
        title=title,
        body="Body",
        priority="high",
        tags=[],
        channels_attempted=["discord", "os"],
        channels_succeeded=[c for c in ("discord", "os") if c not in failed],
        channels_failed=list(failed),
    )


def _set_last_fired_at(fired_at: datetime) -> None:
    conn = quota_db._get_conn()
    conn.execute(
        "UPDATE notification_log SET fired_at = ? WHERE id = (SELECT MAX(id) FROM notification_log)",
        (fired_at.strftime("%Y-%m-%dT%H:%M:%SZ"),),
    )
    conn.commit()
    conn.close()


def test_given_a_logged_notification_when_queried_then_it_reads_back_with_channel_lists():
    _log(title="Claude quota 75% threshold crossed", failed=["os"])
    conn = quota_db._get_conn()
    raw_tags = conn.execute("SELECT tags FROM notification_log").fetchone()["tags"]
    conn.close()
    assert raw_tags is None
    (row,) = quota_db.query_notification_log()
    assert (row["source"], row["title"], row["priority"]) == (
        "quota-watch",
        "Claude quota 75% threshold crossed",
        "high",
    )
    assert row["channels_attempted"] == ["discord", "os"]
    assert row["channels_succeeded"] == ["discord"]
    assert row["channels_failed"] == ["os"]


def test_given_logged_notifications_when_filtered_then_each_filter_keeps_only_its_rows():
    assert quota_db.query_notification_log() == []
    now = datetime.now(UTC)
    _log(title="old", source="manual")
    _set_last_fired_at(now - timedelta(hours=3))
    _log(title="failed", failed=["os"])
    _set_last_fired_at(now - timedelta(minutes=40))
    for i in range(3):
        _log(title=f"recent-{i}")
        _set_last_fired_at(now - timedelta(minutes=30 - i))
    rows = [
        ({"last": 2}, ["recent-2", "recent-1"]),
        ({"source": "manual"}, ["old"]),
        ({"failed_only": True}, ["failed"]),
        ({"since": "2h"}, ["recent-2", "recent-1", "recent-0", "failed"]),
    ]
    got = [(kwargs, [r["title"] for r in quota_db.query_notification_log(**kwargs)]) for kwargs, _ in rows]
    assert got == rows


def test_given_since_strings_when_parsed_then_each_maps_to_a_utc_cutoff():
    now = datetime.now(UTC)
    rows = [
        ("2h", now - timedelta(hours=2)),
        ("30m", now - timedelta(minutes=30)),
        ("1d", now - timedelta(days=1)),
        ("yesterday", (now - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")),
        ("2026-04-20T10:00:00Z", "2026-04-20T10:00:00Z"),
        ("2026-04-20", "2026-04-20T00:00:00Z"),
        ("garbage", None),
    ]
    wrong = []
    for since, expected in rows:
        got = quota_db._parse_since_datetime(since)
        if isinstance(expected, datetime):
            parsed = datetime.strptime(got, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            ok = abs((parsed - expected).total_seconds()) < 5
        else:
            ok = got == expected
        if not ok:
            wrong.append((since, got))
    assert wrong == []


# --- _migrate_added_columns ---

_LEGACY_SNAPSHOTS_TABLE = """
    CREATE TABLE quota_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        usage_percent REAL NOT NULL,
        session_pct REAL,
        extra_pct REAL,
        week_start TEXT NOT NULL,
        snapshotted_at TEXT NOT NULL
    )
"""


class TestMigrateSnapshotColumns:
    def test_when_weekly_sonnet_pct_absent_then_added_by_init_db(self, tmp_path):
        """_init_db must add weekly_sonnet_pct to tables created before that column existed.

        Root cause of the legacy-DB regression: quota_statusline_part() opened sqlite3.connect()
        directly (bypassing _init_db), so existing DBs without weekly_sonnet_pct raised
        OperationalError on SELECT — the outer except swallowed it, producing empty output
        that then bypassed the 30-second bash cache and caused concurrent 1.4s blocking
        calls during streaming, manifesting as duplicate prompt boxes in the scrollback.
        """
        import sqlite3

        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(_LEGACY_SNAPSHOTS_TABLE)
        conn.commit()

        cols_before = {row[1] for row in conn.execute("PRAGMA table_info(quota_snapshots)")}
        assert "weekly_sonnet_pct" not in cols_before

        quota_db._init_db(conn)
        quota_db._init_db(conn)  # a second run on a migrated table must not raise

        cols_after = {row[1] for row in conn.execute("PRAGMA table_info(quota_snapshots)")}
        conn.close()
        assert "weekly_sonnet_pct" in cols_after

    def test_when_legacy_db_then_insert_with_sonnet_pct_succeeds_after_migration(self, tmp_path):
        """After migration, writing weekly_sonnet_pct to a previously-lacking table must succeed."""
        import sqlite3

        db_path = tmp_path / "legacy.db"
        quota_db.set_db_path(db_path)
        try:
            conn = sqlite3.connect(str(db_path))
            conn.execute(_LEGACY_SNAPSHOTS_TABLE)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS weekly_state (
                    week_start TEXT PRIMARY KEY,
                    total_consumed INTEGER NOT NULL DEFAULT 0,
                    last_snapshot_at TEXT,
                    reset_at TEXT
                )
                """
            )
            conn.commit()
            conn.close()

            # record_quota_snapshot calls _get_conn() → _init_db() → migration runs first
            quota_db.record_quota_snapshot(usage_percent=30.0, weekly_sonnet_pct=20.0)

            conn2 = sqlite3.connect(str(db_path))
            rows = conn2.execute("SELECT weekly_sonnet_pct FROM quota_snapshots").fetchall()
            conn2.close()
            assert rows[0][0] == 20.0
        finally:
            quota_db.set_db_path(None)  # type: ignore[arg-type]
