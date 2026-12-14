"""Shared readiness wait and diagnostics for POSIX slot control bridges."""

from __future__ import annotations

import contextlib
import os
import re
import select
import subprocess
import tempfile
import time
from collections.abc import Collection, Sequence
from typing import BinaryIO

READY_TIMEOUT_ENV = "AI_CLI_CONTROL_BRIDGE_READY_TIMEOUT_SECONDS"
BASE_READY_TIMEOUT_SECONDS = 30.0
MAX_READY_TIMEOUT_SECONDS = 60.0
_MAX_STDERR_HINT_CHARS = 160
_JSON_OBJECT_RE = re.compile(r"\{.*\}")


class ControlBridgeUnavailableError(ValueError):
    """Raised when a live control bridge fails to become ready before launch."""


def readiness_timeout_seconds() -> float:
    """Return a load-aware readiness bound for control-bridge cold startup."""
    raw = os.environ.get(READY_TIMEOUT_ENV, "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            override = float(raw)
            if override > 0:
                return override
    try:
        load1 = os.getloadavg()[0]
        cpus = max(1, os.cpu_count() or 1)
        scale = max(1.0, load1 / cpus)
        return min(MAX_READY_TIMEOUT_SECONDS, BASE_READY_TIMEOUT_SECONDS * scale)
    except (AttributeError, OSError):
        return BASE_READY_TIMEOUT_SECONDS


def _read_stderr_hint(err_file: BinaryIO | None) -> str:
    if err_file is None:
        return ""
    try:
        err_file.seek(0)
        raw = err_file.read(4096)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    last = _JSON_OBJECT_RE.sub("<redacted>", lines[-1])
    if len(last) > _MAX_STDERR_HINT_CHARS:
        last = last[: _MAX_STDERR_HINT_CHARS - 3] + "..."
    return f": {last}"


def _terminate_child(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=5)


def await_bridge_ready(
    child: subprocess.Popen[bytes],
    accepted_replies: Collection[bytes],
    *,
    err_file: BinaryIO | None = None,
    timeout: float | None = None,
    label: str = "live control bridge",
) -> bytes:
    """Wait for ``child`` to emit an accepted readiness line or raise a diagnostic error."""
    limit = readiness_timeout_seconds() if timeout is None else timeout
    deadline = time.monotonic() + limit
    reply = b""
    timed_out = False
    try:
        assert child.stdout is not None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            ready, _, _ = select.select([child.stdout], [], [], remaining)
            if not ready:
                timed_out = True
                break
            reply = child.stdout.readline(32)
            if reply in accepted_replies:
                return reply
            break
        rc = child.poll()
        if timed_out and rc is None:
            pid = child.pid
            _terminate_child(child)
            hint = _read_stderr_hint(err_file)
            raise ControlBridgeUnavailableError(
                f"{label} did not become ready within {limit:.1f}s "
                f"(bridge pid {pid} still starting; cold import or host load exceeded readiness bound{hint})"
            )
        if rc is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                rc = child.wait(timeout=0.5)
        if rc is None:
            _terminate_child(child)
            rc = child.poll()
        hint = _read_stderr_hint(err_file)
        if rc is not None:
            raise ControlBridgeUnavailableError(f"{label} exited before ready (exit {rc}{hint})")
        raise ControlBridgeUnavailableError(f"{label} closed before ready (reply {reply!r}{hint})")
    except BaseException:
        if child.poll() is None:
            _terminate_child(child)
        raise


def spawn_and_await_ready(
    argv: Sequence[str],
    accepted_replies: Collection[bytes],
    *,
    timeout: float | None = None,
    label: str = "live control bridge",
) -> bytes:
    """Spawn a detached control bridge with captured startup stderr and wait for readiness."""
    with tempfile.TemporaryFile(mode="w+b") as err_file:
        child = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err_file,
            start_new_session=True,
        )
        try:
            return await_bridge_ready(
                child,
                accepted_replies,
                err_file=err_file,
                timeout=timeout,
                label=label,
            )
        finally:
            if child.stdout is not None:
                child.stdout.close()
