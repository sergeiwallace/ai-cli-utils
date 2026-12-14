"""Tests for ``LocalBus``, the SQLite event log: a real database under ``tmp_path`` and real child processes.

``DURABLE_CHILD`` is a durable consumer in its own process. It prints READY once its cursor
exists, then one JSON line per message, and exits after it has received the given count.
"""

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from process_ownership import spawn_owned

from ai_cli.event_bus import LocalBus

CHILD_TIMEOUT = 120

DURABLE_CHILD = """
import asyncio, json, sqlite3, sys
from ai_cli.event_bus import LocalBus

db, subject, consumer, count = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])

async def main():
    bus = LocalBus(db, poll_seconds=0.2)
    received = []
    done = asyncio.Event()

    async def callback(data):
        received.append(data)
        print(json.dumps(data), flush=True)
        if len(received) >= count:
            done.set()

    task = asyncio.create_task(bus.subscribe_durable(subject, consumer, callback))
    while True:
        try:
            with sqlite3.connect(db) as conn:
                if conn.execute("SELECT 1 FROM consumers WHERE name = ?", (consumer,)).fetchone():
                    break
        except sqlite3.Error:
            pass
        await asyncio.sleep(0.05)
    print("READY", flush=True)
    await asyncio.wait_for(done.wait(), 60)
    task.cancel()
    await task
    await bus.close()

asyncio.run(main())
"""

PUBLISH_CHILD = """
import asyncio, os, sys, time
from ai_cli.event_bus import LocalBus

db, subject, count, go = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]

async def main():
    bus = LocalBus(db)
    while go != "-" and not os.path.exists(go):
        time.sleep(0.01)
    for index in range(count):
        if not await bus.publish(subject, {"pid": os.getpid(), "index": index, "ts": time.time()}):
            sys.exit(f"publish {index} failed")

asyncio.run(main())
"""

KV_PUT_CHILD = """
import asyncio, json, sys
from ai_cli.event_bus import LocalBus

db, bucket, key, value = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.exit(0 if asyncio.run(LocalBus(db).kv_put(bucket, key, value)) else 1)
"""


def _db(tmp_path: Path) -> Path:
    return tmp_path / "bus" / "events.db"


def _rows(db: Path) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT id, subject, payload, ts FROM events ORDER BY id").fetchall()


def _spawn(code: str, *args: object) -> subprocess.Popen:
    return spawn_owned(
        [sys.executable, "-c", code, *map(str, args)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _await_ready(child: subprocess.Popen) -> None:
    line = child.stdout.readline()
    if line.strip() != "READY":
        child.kill()
        _out, err = child.communicate(timeout=CHILD_TIMEOUT)
        pytest.fail(f"child did not get ready: {line!r} {err}")


def _finish(child: subprocess.Popen) -> list[dict]:
    out, err = child.communicate(timeout=CHILD_TIMEOUT)
    assert child.returncode == 0, err
    return [json.loads(line) for line in out.splitlines() if line.strip()]


async def _wait_for_consumer(db: Path, name: str) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with sqlite3.connect(db) as conn:
                if conn.execute("SELECT 1 FROM consumers WHERE name = ?", (name,)).fetchone():
                    return
        except sqlite3.Error:
            pass
        await asyncio.sleep(0.02)
    pytest.fail(f"durable consumer {name} was never created")


async def _stop(task: asyncio.Task, bus: LocalBus) -> None:
    task.cancel()
    await task
    await bus.close()


class TestPublish:
    def test_given_a_bus_when_publish_returns_true_then_one_row_holds_the_subject_and_json_payload_and_bell_is_newer(
        self, tmp_path
    ):
        db = _db(tmp_path)
        payload = {"machine": "myhost", "count": 3}

        assert asyncio.run(LocalBus(db).publish("sync.pull.requested", payload)) is True

        rows = _rows(db)
        assert len(rows) == 1
        _id, subject, text, ts = rows[0]
        assert subject == "sync.pull.requested"
        assert json.loads(text) == payload
        assert (db.parent / "bell").stat().st_mtime >= ts

    def test_given_a_payload_json_cannot_encode_when_published_then_returns_false_and_writes_no_row(self, tmp_path):
        db = _db(tmp_path)
        bus = LocalBus(db)

        assert asyncio.run(bus.publish("sync.pull.requested", {"when": object()})) is False
        asyncio.run(bus.kv_put("hw_state", "probe", {}))

        assert _rows(db) == []

    def test_given_a_unc_bus_path_when_opened_then_refused_with_a_local_disk_error(self):
        with pytest.raises(ValueError, match="local disk"):
            LocalBus(r"\\fileserver\share\ai-cli-utils\bus\events.db")


class TestDurableConsumers:
    def test_given_two_processes_with_different_consumers_when_messages_published_then_each_gets_every_one_in_order(
        self, tmp_path
    ):
        db = _db(tmp_path)
        bus = LocalBus(db)
        assert asyncio.run(bus.publish("sync.pull.requested", {"n": "before"}))
        first = _spawn(DURABLE_CHILD, db, "sync.pull.requested", "watcher-a", 5)
        second = _spawn(DURABLE_CHILD, db, "sync.pull.requested", "watcher-b", 5)
        _await_ready(first)
        _await_ready(second)

        async def publish_all():
            for n in range(5):
                assert await bus.publish("sync.pull.requested", {"n": n})
                assert await bus.publish("quota.snapshot", {"n": f"other-{n}"})

        asyncio.run(publish_all())

        expected = [{"n": n} for n in range(5)]
        assert _finish(first) == expected
        assert _finish(second) == expected

    def test_given_a_consumer_process_exited_when_a_new_process_takes_its_name_then_it_gets_only_the_missed_messages(
        self, tmp_path
    ):
        db = _db(tmp_path)
        bus = LocalBus(db)
        first = _spawn(DURABLE_CHILD, db, "sync.>", "sync-watch", 2)
        _await_ready(first)
        asyncio.run(bus.publish("sync.pull.requested", {"n": 1}))
        asyncio.run(bus.publish("sync.pull.requested", {"n": 2}))
        assert _finish(first) == [{"n": 1}, {"n": 2}]

        asyncio.run(bus.publish("sync.pull.requested", {"n": 3}))
        asyncio.run(bus.publish("sync.push.done", {"n": 4}))
        second = _spawn(DURABLE_CHILD, db, "sync.>", "sync-watch", 2)
        _await_ready(second)

        assert _finish(second) == [{"n": 3}, {"n": 4}]

    def test_given_a_durable_callback_raises_when_resubscribed_with_that_name_then_the_message_is_received_again(
        self, tmp_path
    ):
        db = _db(tmp_path)
        delivered: list[dict] = []

        async def run():
            bus = LocalBus(db, poll_seconds=0.2)
            failed = asyncio.Event()

            async def failing(data):
                failed.set()
                raise RuntimeError("handler failed")

            task = asyncio.create_task(bus.subscribe_durable("sync.>", "sync-watch", failing))
            await _wait_for_consumer(db, "sync-watch")
            await bus.publish("sync.pull.requested", {"n": 1})
            await asyncio.wait_for(failed.wait(), 10)
            await _stop(task, bus)

            with sqlite3.connect(db) as conn:
                cursor = conn.execute("SELECT last_id FROM consumers WHERE name = 'sync-watch'").fetchone()[0]
            assert cursor < _rows(db)[0][0]

            bus = LocalBus(db, poll_seconds=0.2)
            received = asyncio.Event()

            async def recording(data):
                delivered.append(data)
                received.set()

            task = asyncio.create_task(bus.subscribe_durable("sync.>", "sync-watch", recording))
            await asyncio.wait_for(received.wait(), 10)
            await _stop(task, bus)

        asyncio.run(run())

        assert delivered == [{"n": 1}]


class TestCancellation:
    @pytest.mark.parametrize("durable", [True, False])
    def test_given_a_subscription_cancelled_before_it_is_set_up_when_awaited_then_it_returns_like_nats(
        self, tmp_path, durable
    ):
        async def run():
            bus = LocalBus(_db(tmp_path))
            if durable:
                task = asyncio.create_task(bus.subscribe_durable("sync.>", "sync-watch", _ignore))
            else:
                task = asyncio.create_task(bus.subscribe("sync.>", _ignore))
            await asyncio.sleep(0)
            task.cancel()
            result = await task
            await bus.close()
            return result

        assert asyncio.run(run()) is None


class TestPlainSubscribe:
    def test_given_a_message_published_before_subscribe_starts_when_subscribed_then_only_later_messages_arrive(
        self, tmp_path
    ):
        db = _db(tmp_path)
        received: list[dict] = []

        async def run():
            bus = LocalBus(db, poll_seconds=0.2)
            await bus.publish("vpn.state.changed", {"n": "old"})
            got_new = asyncio.Event()

            async def callback(data):
                received.append(data)
                got_new.set()

            task = asyncio.create_task(bus.subscribe("vpn.state.changed", callback))
            for n in range(100):
                await bus.publish("vpn.state.changed", {"n": n})
                try:
                    await asyncio.wait_for(got_new.wait(), 0.2)
                    break
                except TimeoutError:
                    continue
            await _stop(task, bus)

        asyncio.run(run())

        assert received
        assert {"n": "old"} not in received


WILDCARD_TABLE = [
    ("telemetry.action.>", "telemetry.action.launch", True, "telemetry.action.marker"),
    ("telemetry.action.>", "telemetry.action", False, "telemetry.action.marker"),
    ("fleet.worker.*.heartbeat", "fleet.worker.session-1.heartbeat", True, "fleet.worker.marker.heartbeat"),
    ("fleet.worker.*.heartbeat", "fleet.worker.a.b.heartbeat", False, "fleet.worker.marker.heartbeat"),
    ("sync.pull.requested", "sync.pull.requested", True, "sync.pull.requested"),
    ("sync.>", "quota.snapshot", False, "sync.marker"),
]


class TestSubjectWildcards:
    @pytest.mark.parametrize(("pattern", "subject", "matches", "marker"), WILDCARD_TABLE)
    def test_given_a_subject_pattern_when_a_subject_is_published_then_it_is_delivered_only_if_it_matches(
        self, tmp_path, pattern, subject, matches, marker
    ):
        db = _db(tmp_path)
        received: list[dict] = []

        async def run():
            bus = LocalBus(db, poll_seconds=0.2)
            got_marker = asyncio.Event()

            async def callback(data):
                received.append(data)
                if data.get("marker"):
                    got_marker.set()

            task = asyncio.create_task(bus.subscribe_durable(pattern, "wildcard-check", callback))
            await _wait_for_consumer(db, "wildcard-check")
            await bus.publish(subject, {"marker": False})
            await bus.publish(marker, {"marker": True})
            await asyncio.wait_for(got_marker.wait(), 10)
            await _stop(task, bus)

        asyncio.run(run())

        assert ({"marker": False} in received) is matches


class TestWake:
    def test_given_a_waiting_subscriber_when_another_process_publishes_then_the_callback_runs_within_one_second(
        self, tmp_path
    ):
        db = _db(tmp_path)
        latency: list[float] = []

        async def run():
            bus = LocalBus(db, poll_seconds=60)
            received = asyncio.Event()

            async def callback(data):
                latency.append(time.time() - data["ts"])
                received.set()

            task = asyncio.create_task(bus.subscribe_durable("fleet.worker.>", "latency-check", callback))
            await _wait_for_consumer(db, "latency-check")
            await asyncio.sleep(1.0)
            publisher = await asyncio.to_thread(_spawn, PUBLISH_CHILD, db, "fleet.worker.session-1.heartbeat", 1, "-")
            await asyncio.wait_for(received.wait(), 30)
            await asyncio.to_thread(_finish, publisher)
            await _stop(task, bus)

        asyncio.run(run())

        assert len(latency) == 1
        assert latency[0] < 1.0

    def test_given_the_watchdog_wake_is_lost_when_a_message_is_published_then_the_poll_delivers_it(self, tmp_path):
        db = _db(tmp_path)
        poll_seconds = 0.5
        elapsed: list[float] = []

        async def run():
            bus = LocalBus(db, poll_seconds=poll_seconds)
            received = asyncio.Event()

            async def callback(data):
                received.set()

            task = asyncio.create_task(bus.subscribe_durable("sync.>", "poll-check", callback))
            await _wait_for_consumer(db, "poll-check")
            await asyncio.sleep(0.2)
            observer = bus._observer
            observer.stop()
            await asyncio.to_thread(observer.join)
            start = time.monotonic()
            await bus.publish("sync.pull.requested", {})
            await asyncio.wait_for(received.wait(), 30)
            elapsed.append(time.monotonic() - start)
            await _stop(task, bus)

        asyncio.run(run())

        assert elapsed[0] < poll_seconds + 1


class TestKeyValue:
    def test_given_kv_put_in_another_process_when_kv_get_then_returns_the_value(self, tmp_path):
        db = _db(tmp_path)
        value = {"session_pct": 42.0, "ts": 1000.0}
        child = _spawn(KV_PUT_CHILD, db, "hw_state", "quota.claude.current.myhost", json.dumps(value))
        _finish(child)

        assert asyncio.run(LocalBus(db).kv_get("hw_state", "quota.claude.current.myhost")) == value

    def test_given_a_key_put_twice_when_kv_get_then_returns_the_latest_value(self, tmp_path):
        bus = LocalBus(_db(tmp_path))

        async def run():
            assert await bus.kv_put("hw_state", "quota.claude.current", {"v": 1})
            assert await bus.kv_put("hw_state", "quota.claude.current", {"v": 2})
            return await bus.kv_get("hw_state", "quota.claude.current")

        assert asyncio.run(run()) == {"v": 2}

    def test_given_an_absent_key_when_kv_get_then_returns_none(self, tmp_path):
        bus = LocalBus(_db(tmp_path))

        async def run():
            await bus.kv_put("hw_state", "quota.claude.current", {"v": 1})
            other_key = await bus.kv_get("hw_state", "quota.codex.current")
            other_bucket = await bus.kv_get("other", "quota.claude.current")
            return other_key, other_bucket

        assert asyncio.run(run()) == (None, None)


class TestRetention:
    def test_given_more_events_than_max_events_when_publishing_then_only_the_newest_max_events_remain(self, tmp_path):
        db = _db(tmp_path)
        bus = LocalBus(db, max_events=5)

        async def run():
            for n in range(8):
                assert await bus.publish("sync.pull.requested", {"n": n})

        asyncio.run(run())

        assert [json.loads(row[2])["n"] for row in _rows(db)] == [3, 4, 5, 6, 7]

    def test_given_rows_older_than_retention_when_publishing_then_they_are_deleted(self, tmp_path):
        db = _db(tmp_path)
        bus = LocalBus(db, retention_days=7)
        asyncio.run(bus.kv_put("hw_state", "probe", {}))
        old = time.time() - 8 * 86400
        recent = time.time() - 6 * 86400
        with sqlite3.connect(db) as conn:
            conn.executemany(
                "INSERT INTO events (subject, payload, ts) VALUES (?, ?, ?)",
                [("sync.old", "{}", old), ("sync.old", "{}", old), ("sync.recent", "{}", recent)],
            )

        assert asyncio.run(bus.publish("sync.pull.requested", {}))

        assert [row[1] for row in _rows(db)] == ["sync.recent", "sync.pull.requested"]

    def test_given_a_cursor_pruned_past_when_the_consumer_resubscribes_then_it_resumes_at_the_oldest_row_and_warns(
        self, tmp_path, caplog
    ):
        db = _db(tmp_path)
        received: list[dict] = []

        async def run():
            bus = LocalBus(db, max_events=5, poll_seconds=0.2)
            task = asyncio.create_task(bus.subscribe_durable("sync.>", "slow-reader", _ignore))
            await _wait_for_consumer(db, "slow-reader")
            await _stop(task, bus)
            for n in range(8):
                await bus.publish("sync.pull.requested", {"n": n})

            done = asyncio.Event()

            async def callback(data):
                received.append(data)
                if len(received) == 5:
                    done.set()

            bus = LocalBus(db, max_events=5, poll_seconds=0.2)
            task = asyncio.create_task(bus.subscribe_durable("sync.>", "slow-reader", callback))
            await asyncio.wait_for(done.wait(), 10)
            await asyncio.sleep(0.5)
            await _stop(task, bus)

        with caplog.at_level(logging.WARNING, logger="ai_cli.event_bus"):
            asyncio.run(run())

        assert received == [{"n": n} for n in range(3, 8)]
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "slow-reader" in warnings[0]
        assert "3" in warnings[0]


async def _ignore(data):
    return None


class TestLockContention:
    def _hold_write_lock(self, db: Path, seconds: float) -> threading.Thread:
        locked = threading.Event()

        def hold():
            conn = sqlite3.connect(db, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(seconds)
            conn.execute("ROLLBACK")
            conn.close()

        thread = threading.Thread(target=hold)
        thread.start()
        locked.wait(10)
        return thread

    def test_given_another_writer_holds_the_lock_briefly_when_publishing_then_waits_and_succeeds(self, tmp_path):
        db = _db(tmp_path)
        bus = LocalBus(db, busy_timeout=5.0)
        asyncio.run(bus.kv_put("hw_state", "probe", {}))
        holder = self._hold_write_lock(db, 0.5)

        assert asyncio.run(bus.publish("sync.pull.requested", {"n": 1})) is True

        holder.join()
        assert len(_rows(db)) == 1

    def test_given_another_writer_holds_the_lock_past_the_busy_timeout_when_publishing_then_returns_false(
        self, tmp_path
    ):
        db = _db(tmp_path)
        bus = LocalBus(db, busy_timeout=0.3)
        asyncio.run(bus.kv_put("hw_state", "probe", {}))
        holder = self._hold_write_lock(db, 3.0)

        start = time.monotonic()
        result = asyncio.run(bus.publish("sync.pull.requested", {"n": 1}))
        elapsed = time.monotonic() - start

        holder.join()
        assert result is False
        assert elapsed >= 0.3
        assert _rows(db) == []


class TestConcurrentPublishers:
    def test_given_twenty_processes_publishing_fifty_each_when_all_finish_then_events_holds_1000_distinct_rows(
        self, tmp_path
    ):
        db = _db(tmp_path)
        go = tmp_path / "go"
        children = [_spawn(PUBLISH_CHILD, db, "telemetry.action.launch", 50, go) for _ in range(20)]
        time.sleep(0.5)
        go.touch()

        for child in children:
            _finish(child)

        rows = _rows(db)
        assert len(rows) == 1000
        assert len({row[0] for row in rows}) == 1000
