"""The first name a launch test gives the new session it starts.

A new session always takes a first name, never an index. A launch test that is not about
naming either names its session ``FIRST_NAME`` from the test's own local registry (with
``human_names`` and ``NAMED`` or ``NAME_ARGS``) and asserts ``titled(stem)``, or stubs the
naming step with ``stub_identity`` when it never reaches the registry at all. A test that
only reattaches an index session that already exists keeps its index.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from ai_cli import session_registry
from ai_cli.session_launch.identity import _NamingRequest

FIRST_NAME = "ada"
NAMED = _NamingRequest(custom=FIRST_NAME)
NAME_ARGS = ["-N", FIRST_NAME]


def titled(stem: str) -> str:
    """The title a session named ``FIRST_NAME`` takes under ``stem``, e.g. ``myrepo-tst-ada``."""
    return f"{stem}-{FIRST_NAME}"


def stub_identity(engine: str, title: str, *, remote: bool = False):
    """A patch that resolves every launch's naming step to ``title`` without a registry."""
    session_id = f"{engine}{'-r' if remote else ''}-{title}"
    return patch("ai_cli.session_launch.identity._resolve_session_identity", return_value=(session_id, title))


@pytest.fixture
def human_names(monkeypatch):
    """Turn human names on for this test, over the suite's names-off default."""
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")


def record_stopped_session(session_id: str) -> None:
    """Leave the session registry's record of ``session_id``, a session that has since stopped."""
    path = session_registry.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "id": f"record-{session_id}",
        "kind": "local",
        "name": session_id,
        "relaunch_argv": ["ai", session_id.split("-", 1)[0], session_id],
        "cwd": None,
        "remote": None,
        "iterm2": None,
        "launched_at": "2026-01-01T00:00:00Z",
        "refreshed_at": "2026-01-01T00:00:00Z",
        "launcher_pid": None,
        "ended_at": "2026-01-01T01:00:00Z",
        "exit": None,
        "boot_id": None,
    }
    doc = {"schema": session_registry.SCHEMA_VERSION, "machine": "test-host", "sessions": [record]}
    path.write_text(json.dumps(doc), encoding="utf-8")
