"""VPN state watcher — Circus-managed process that publishes vpn.state.changed to the event bus.

Started lazily by the first ``ai c -R`` session and torn down when the last session exits.
All active transport loops subscribe to ``vpn.state.changed`` and switch transports on receipt.
"""

import asyncio
import contextlib
import json
from datetime import UTC, datetime

from . import output as _out
from .config import get_xdg_state_home
from .event_bus import open_bus
from .output import Tag
from .transport import _is_vpn_active


def run_vpn_watch(config: dict) -> None:
    """Entry point for ``ai watch-vpn``. Runs the watcher loop until interrupted."""
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_vpn_watch_loop(config))


async def _vpn_watch_loop(config: dict) -> None:
    from .config import get_remote_machine

    poll_interval = int(get_remote_machine(config).get("vpn_poll_interval", 3))
    state_dir = get_xdg_state_home()
    state_dir.mkdir(parents=True, exist_ok=True)
    log_file = state_dir / "vpn-transitions.log"

    try:
        bus = open_bus(config)
    except Exception as exc:
        _out.emit(Tag.VPN, "watch", f"event bus not opened, transitions are only logged: {exc}", err=True)
        bus = None
    connected = bus is not None and await bus.connect()

    last_vpn = _is_vpn_active()
    _out.emit(Tag.VPN, "watch", f"started (VPN {'active' if last_vpn else 'inactive'})", err=True)

    try:
        while True:
            await asyncio.sleep(poll_interval)
            current_vpn = _is_vpn_active()
            if current_vpn == last_vpn:
                continue

            # Debounce: wait 2s and re-check before committing to the transition
            await asyncio.sleep(2)
            confirmed_vpn = _is_vpn_active()
            if confirmed_vpn == last_vpn:
                # State reverted within debounce window — suppress (VPN flap)
                continue

            last_vpn = confirmed_vpn
            state_str = "active" if confirmed_vpn else "inactive"
            ts = datetime.now(UTC).isoformat()
            payload = {"vpn": confirmed_vpn, "ts": ts}

            # Log the transition
            try:
                with log_file.open("a") as f:
                    f.write(json.dumps(payload) + "\n")
            except OSError:
                pass  # Not covered: requires filesystem write failure

            _out.emit(Tag.VPN, "watch", f"VPN {state_str} at {ts}", err=True)

            if bus is not None and connected:
                with contextlib.suppress(Exception):
                    await bus.publish("vpn.state.changed", payload)
    finally:
        if bus is not None:
            with contextlib.suppress(Exception):
                await bus.close()
