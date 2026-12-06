"""The event-bus seam: one interface for publishers and subscribers, whatever the backend.

``open_bus()`` reads ``[messaging] backend`` each time it is called and returns the bus for it.
``auto``, the default, resolves to ``local`` on Windows and to ``nats`` everywhere else.

``LocalBus`` is a host-local bus in one SQLite file: an append-only ``events`` log, one cursor
per durable consumer in ``consumers``, and a ``kv`` table. A publisher touches ``bell`` next to
the database after each commit, and waiting subscribers wake on it through watchdog, with a
poll as the backstop.
"""

import asyncio
import contextlib
import json
import logging
import math
import os
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from . import messaging

logger = logging.getLogger(__name__)

BACKENDS = ("auto", "nats", "local")
DEFAULT_NATS_SERVERS = ["nats://localhost:4222"]

Callback = Callable[[dict], Awaitable[None]]


class EventBus(Protocol):
    """What every caller may do with the bus. ``publish_*`` compose a subject and call ``publish``."""

    name: str

    async def connect(self) -> bool:
        """Reach the backend now; ``False`` when it is unavailable. Never raises."""
        ...

    async def publish(self, subject: str, payload: dict) -> bool: ...

    async def subscribe(self, subject: str, callback: Callback) -> None: ...

    async def subscribe_durable(self, subject: str, consumer: str, callback: Callback) -> None: ...

    async def kv_get(self, bucket: str, key: str) -> dict | None: ...

    async def kv_put(self, bucket: str, key: str, value: dict) -> bool: ...

    async def close(self) -> None: ...

    async def publish_heartbeat(self, session_id: str, data: dict) -> bool:
        return await self.publish(f"fleet.worker.{session_id}.heartbeat", data)

    async def publish_event(self, session_id: str, event_type: str, data: dict | None = None) -> bool:
        payload = {"type": event_type, "data": data or {}, "ts": time.time()}
        return await self.publish(f"fleet.worker.{session_id}.event", payload)


class NatsBus(EventBus):
    """The bus on a NATS server, through the existing ``NATSClient`` and its fallbacks."""

    name = "NATS"

    def __init__(self, servers: list[str] | None = None) -> None:
        self.client = messaging.NATSClient(servers=servers)

    async def connect(self) -> bool:
        try:
            if not self.client.nc:
                await self.client.connect()
        except Exception:
            return False
        return bool(self.client.nc)

    async def publish(self, subject: str, payload: dict) -> bool:
        return await self.client.publish(subject, payload)

    async def publish_heartbeat(self, session_id: str, data: dict) -> bool:
        return await self.client.publish_heartbeat(session_id, data)

    async def publish_event(self, session_id: str, event_type: str, data: dict | None = None) -> bool:
        return await self.client.publish_event(session_id, event_type, data)

    async def subscribe(self, subject: str, callback: Callback) -> None:
        await self.client.subscribe(subject, callback)

    async def subscribe_durable(self, subject: str, consumer: str, callback: Callback) -> None:
        await self.client.subscribe_durable(subject, consumer, callback)

    async def _key_value(self, bucket: str):
        if not self.client.nc:
            await self.client.connect()
        if not self.client.js:
            return None
        return await self.client.js.key_value(bucket)

    async def kv_get(self, bucket: str, key: str) -> dict | None:
        try:
            kv = await self._key_value(bucket)
            if kv is None:
                return None
            entry = await kv.get(key)
            return None if entry.value is None else json.loads(entry.value)
        except Exception:
            return None

    async def kv_put(self, bucket: str, key: str, value: dict) -> bool:
        try:
            kv = await self._key_value(bucket)
            if kv is None:
                return False
            await kv.put(key, json.dumps(value).encode())
            return True
        except Exception:
            return False

    async def close(self) -> None:
        await self.client.close()


def subject_matches(pattern: str, subject: str) -> bool:
    """NATS subject matching: ``*`` is exactly one token, a final ``>`` is one or more tokens."""
    wanted = pattern.split(".")
    tokens = subject.split(".")
    for index, token in enumerate(wanted):
        if token == ">" and index == len(wanted) - 1:
            return len(tokens) > index
        if index >= len(tokens) or (token != "*" and token != tokens[index]):
            return False
    return len(tokens) == len(wanted)


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS events ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL, payload TEXT NOT NULL, ts REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS events_ts ON events (ts)",
    "CREATE TABLE IF NOT EXISTS consumers (name TEXT PRIMARY KEY, subject TEXT NOT NULL, last_id INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS kv (bucket TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, "
    "updated_at REAL NOT NULL, PRIMARY KEY (bucket, key))",
)
_READ_BATCH = 500
_AGE_PRUNE_INTERVAL = 60.0
_age_pruned: dict[str, float] = {}


class _BellHandler(FileSystemEventHandler):
    def __init__(self, bus: "LocalBus") -> None:
        self._bus = bus

    def on_any_event(self, event: FileSystemEvent) -> None:
        paths = (event.src_path, event.dest_path or "")
        if any(Path(os.fsdecode(path)).name == "bell" for path in paths if path):
            self._bus._wake()


class LocalBus(EventBus):
    """The bus in a local SQLite file: at-least-once durable consumers and new-only plain subscribers.

    WAL mode needs every process on one host, so a network share (a UNC path on Windows) is
    refused. Publishing deletes rows beyond ``max_events`` every time, and rows older than
    ``retention_days`` at most once a minute per database in a process.
    """

    name = "the local event bus"

    def __init__(
        self,
        path: Path | str,
        *,
        retention_days: float = 7,
        max_events: int = 100000,
        poll_seconds: float = 2.0,
        busy_timeout: float = 5.0,
    ) -> None:
        if str(path).startswith("\\\\"):
            raise ValueError(f"the local event bus needs a local disk, not a network path: {path}")
        self.path = Path(path)
        self.retention_days = retention_days
        self.max_events = max_events
        self.poll_seconds = poll_seconds
        self.busy_timeout = busy_timeout
        self._schema_ready = False
        self._observer = None
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    @contextlib.contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None)
        try:
            conn.execute("PRAGMA synchronous=NORMAL")
            if not self._schema_ready:
                self._create_schema(conn)
                self._schema_ready = True
            yield conn
        finally:
            conn.close()

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        """Create the tables in WAL mode.

        Switching to WAL takes an exclusive lock that the busy handler does not always wait
        for, so many processes opening a new database at once retry it until the busy timeout.
        """
        deadline = time.monotonic() + self.busy_timeout
        while True:
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower()
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
            else:
                if mode == "wal":
                    break
                if time.monotonic() >= deadline:
                    raise sqlite3.OperationalError(f"the event bus database stayed in {mode} journal mode, not WAL")
            time.sleep(0.02)
        with self._write(conn):
            for statement in _SCHEMA:
                conn.execute(statement)

    @staticmethod
    @contextlib.contextmanager
    def _write(conn: sqlite3.Connection):
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    @staticmethod
    def _sequence(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
        return row[0] if row else 0

    def _publish(self, subject: str, text: str) -> None:
        with self._connect() as conn, self._write(conn):
            ts = time.time()
            new_id = conn.execute(
                "INSERT INTO events (subject, payload, ts) VALUES (?, ?, ?)", (subject, text, ts)
            ).lastrowid
            conn.execute("DELETE FROM events WHERE id <= ?", ((new_id or 0) - self.max_events,))
            key = str(self.path)
            now = time.monotonic()
            if now - _age_pruned.get(key, -math.inf) >= _AGE_PRUNE_INTERVAL:
                conn.execute("DELETE FROM events WHERE ts < ?", (ts - self.retention_days * 86400,))
                _age_pruned[key] = now
        self._ring(ts)

    def _ring(self, inserted_at: float) -> None:
        """Touch ``bell`` to wake subscribers.

        Its time is set explicitly and rounded up past the microsecond, so the bell is never older
        than the row on a filesystem whose clock or timestamp resolution is coarser than time.time().
        """
        bell = self.path.parent / "bell"
        stamp = max(time.time_ns(), math.ceil(inserted_at * 1e9))
        stamp = (stamp // 1000 + 2) * 1000
        try:
            bell.write_text(str(stamp), encoding="ascii")
            os.utime(bell, ns=(stamp, stamp))
        except OSError as exc:
            logger.debug("event bus bell %s not touched: %s", bell, exc)

    async def connect(self) -> bool:
        try:
            await asyncio.to_thread(self._latest)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("event bus %s unavailable: %s", self.path, exc)
            return False
        return True

    async def publish(self, subject: str, payload: dict) -> bool:
        try:
            text = json.dumps(payload)
            await asyncio.to_thread(self._publish, subject, text)
            return True
        except (TypeError, ValueError, OSError, sqlite3.Error) as exc:
            logger.debug("event bus publish to %s failed: %s", subject, exc)
            return False

    def _open_consumer(self, consumer: str, subject: str) -> int:
        with self._connect() as conn, self._write(conn):
            conn.execute(
                "INSERT INTO consumers (name, subject, last_id) VALUES (?, ?, ?) "
                "ON CONFLICT (name) DO UPDATE SET subject = excluded.subject",
                (consumer, subject, self._sequence(conn)),
            )
            return conn.execute("SELECT last_id FROM consumers WHERE name = ?", (consumer,)).fetchone()[0]

    def _latest(self) -> int:
        with self._connect() as conn:
            return self._sequence(conn)

    def _read_after(self, cursor: int) -> tuple[int, list[tuple[int, str, str]]]:
        """Rows after ``cursor``, and the oldest id still held (the next id when the log is empty)."""
        with self._connect() as conn:
            oldest = conn.execute("SELECT MIN(id) FROM events").fetchone()[0]
            if oldest is None:
                oldest = self._sequence(conn) + 1
            rows = conn.execute(
                "SELECT id, subject, payload FROM events WHERE id > ? ORDER BY id LIMIT ?", (cursor, _READ_BATCH)
            ).fetchall()
            return oldest, rows

    def _save_cursor(self, consumer: str, cursor: int) -> None:
        with self._connect() as conn, self._write(conn):
            conn.execute("UPDATE consumers SET last_id = ? WHERE name = ?", (cursor, consumer))

    async def _ack(self, consumer: str, cursor: int) -> None:
        """Save the cursor, finishing the save in this thread when the task is cancelled.

        A cancel can drop the queued save before a worker thread runs it, which would redeliver
        an event the callback already handled. The save is idempotent, so running it twice is safe.
        """
        try:
            await asyncio.to_thread(self._save_cursor, consumer, cursor)
        except asyncio.CancelledError:
            try:
                self._save_cursor(consumer, cursor)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("event bus consumer %s cursor not saved at %d: %s", consumer, cursor, exc)
            raise

    def _wake(self) -> None:
        for loop, event in list(self._waiters):
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    def _watch(self) -> None:
        if self._observer is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        observer = Observer()
        observer.daemon = True
        observer.schedule(_BellHandler(self), str(self.path.parent), recursive=False)
        observer.start()
        self._observer = observer

    async def _consume(self, subject: str, callback: Callback, cursor: int, consumer: str | None) -> None:
        wake = asyncio.Event()
        waiter = (asyncio.get_running_loop(), wake)
        self._waiters.add(waiter)
        try:
            self._watch()
        except OSError as exc:
            logger.warning("event bus wake unavailable, polling every %s s: %s", self.poll_seconds, exc)
        try:
            while True:
                wake.clear()
                more = False
                try:
                    cursor, more = await self._deliver(subject, callback, cursor, consumer)
                except (OSError, sqlite3.Error) as exc:
                    logger.warning("event bus read for %s failed: %s", subject, exc)
                if more:
                    continue
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), self.poll_seconds)
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
        finally:
            self._waiters.discard(waiter)

    async def _deliver(self, subject: str, callback: Callback, cursor: int, consumer: str | None) -> tuple[int, bool]:
        """Deliver the rows after ``cursor``; return the new cursor and whether more rows may wait.

        A durable consumer's cursor is saved after each callback returns, and a failed callback
        stops the pass with the cursor before its event, so the event is delivered again.
        """
        oldest, rows = await asyncio.to_thread(self._read_after, cursor)
        saved = cursor
        if consumer is not None and oldest > cursor + 1:
            logger.warning(
                "event bus consumer %s skipped %d pruned events; resuming at the oldest remaining one",
                consumer,
                oldest - cursor - 1,
            )
            cursor = oldest - 1
        failed = False
        for row_id, row_subject, text in rows:
            if subject_matches(subject, row_subject):
                try:
                    data = json.loads(text)
                except ValueError:
                    data = {}
                try:
                    await callback(data)
                except Exception:
                    logger.warning("event bus callback for %s failed on event %d", row_subject, row_id, exc_info=True)
                    if consumer is not None:
                        failed = True
                        break
                if consumer is not None:
                    await self._ack(consumer, row_id)
                    saved = row_id
            cursor = row_id
        if consumer is not None and cursor != saved:
            await self._ack(consumer, cursor)
        return cursor, not failed and len(rows) == _READ_BATCH

    async def subscribe(self, subject: str, callback: Callback) -> None:
        """Deliver each matching event published after this call; blocks until cancelled."""
        try:
            cursor = await asyncio.to_thread(self._latest)
        except (asyncio.CancelledError, KeyboardInterrupt):
            return
        except (OSError, sqlite3.Error) as exc:
            logger.warning("event bus subscribe to %s failed: %s", subject, exc)
            return
        await self._consume(subject, callback, cursor, None)

    async def subscribe_durable(self, subject: str, consumer: str, callback: Callback) -> None:
        """Deliver each matching event after the consumer's cursor; blocks until cancelled.

        The first subscription under a name starts at the newest event.
        """
        try:
            cursor = await asyncio.to_thread(self._open_consumer, consumer, subject)
        except (asyncio.CancelledError, KeyboardInterrupt):
            return
        except (OSError, sqlite3.Error) as exc:
            logger.warning("event bus consumer %s failed to open: %s", consumer, exc)
            return
        await self._consume(subject, callback, cursor, consumer)

    def _kv_get(self, bucket: str, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv WHERE bucket = ? AND key = ?", (bucket, key)).fetchone()
            return None if row is None else row[0]

    def _kv_put(self, bucket: str, key: str, text: str) -> None:
        with self._connect() as conn, self._write(conn):
            conn.execute(
                "INSERT INTO kv (bucket, key, value, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (bucket, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (bucket, key, text, time.time()),
            )

    async def kv_get(self, bucket: str, key: str) -> dict | None:
        try:
            text = await asyncio.to_thread(self._kv_get, bucket, key)
            return None if text is None else json.loads(text)
        except (ValueError, OSError, sqlite3.Error):
            return None

    async def kv_put(self, bucket: str, key: str, value: dict) -> bool:
        try:
            await asyncio.to_thread(self._kv_put, bucket, key, json.dumps(value))
            return True
        except (TypeError, ValueError, OSError, sqlite3.Error):
            return False

    async def close(self) -> None:
        observer, self._observer = self._observer, None
        if observer is not None:
            observer.stop()
            await asyncio.to_thread(observer.join)


def _resolve_backend(backend: object) -> str:
    if not isinstance(backend, str) or backend not in BACKENDS:
        allowed = ", ".join(f'"{name}"' for name in BACKENDS)
        raise ValueError(f"invalid messaging.backend {backend!r}: use one of {allowed}")
    if backend == "auto":
        return "local" if sys.platform == "win32" else "nats"
    return backend


def open_bus(config: dict | None = None) -> EventBus:
    """Return the bus ``[messaging] backend`` names, reading the config file now when none is given."""
    from .config import get_xdg_state_home, load_config, read_local_bus_config, read_messaging_config

    config = load_config(read_only=True) if config is None else config
    section = read_messaging_config(config)
    if _resolve_backend(section["backend"]) == "local":
        return LocalBus(get_xdg_state_home() / "bus" / "events.db", **read_local_bus_config(config))
    return NatsBus(servers=section.get("nats_servers", DEFAULT_NATS_SERVERS))
