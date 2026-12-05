"""The event-bus seam: one interface for publishers and subscribers, whatever the backend.

``open_bus()`` reads ``[messaging] backend`` each time it is called and returns the bus for it.
``auto``, the default, resolves to ``local`` on Windows and to ``nats`` everywhere else.
"""

import json
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from .messaging import NATSClient

BACKENDS = ("auto", "nats", "local")
DEFAULT_NATS_SERVERS = ["nats://localhost:4222"]

Callback = Callable[[dict], Awaitable[None]]


class EventBus(Protocol):
    """What every caller may do with the bus. ``publish_*`` compose a subject and call ``publish``."""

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

    def __init__(self, servers: list[str] | None = None) -> None:
        self.client = NATSClient(servers=servers)

    async def publish(self, subject: str, payload: dict) -> bool:
        return await self.client.publish(subject, payload)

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


def _resolve_backend(backend: object) -> str:
    if not isinstance(backend, str) or backend not in BACKENDS:
        allowed = ", ".join(f'"{name}"' for name in BACKENDS)
        raise ValueError(f"invalid messaging.backend {backend!r}: use one of {allowed}")
    if backend == "auto":
        return "local" if sys.platform == "win32" else "nats"
    return backend


def open_bus(config: dict | None = None) -> EventBus:
    """Return the bus ``[messaging] backend`` names, reading the config file now when none is given."""
    from .config import load_config, read_messaging_config

    section = read_messaging_config(load_config(read_only=True) if config is None else config)
    if _resolve_backend(section["backend"]) == "local":
        raise NotImplementedError('the local event bus backend is not available yet; set messaging.backend = "nats"')
    return NatsBus(servers=section.get("nats_servers", DEFAULT_NATS_SERVERS))
