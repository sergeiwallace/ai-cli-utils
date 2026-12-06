"""The first name a launch test gives the new session it starts.

A new session always takes a first name, never an index. A launch test that is not about
naming either names its session ``FIRST_NAME`` from the test's own local registry (with
``human_names`` and ``NAMED`` or ``NAME_ARGS``) and asserts ``titled(stem)``, or stubs the
naming step with ``stub_identity`` when it never reaches the registry at all. A test that
only reattaches an index session that already exists keeps its index.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from ai_cli.main import _NamingRequest

FIRST_NAME = "ada"
NAMED = _NamingRequest(custom=FIRST_NAME)
NAME_ARGS = ["-N", FIRST_NAME]


def titled(stem: str) -> str:
    """The title a session named ``FIRST_NAME`` takes under ``stem``, e.g. ``myrepo-tst-ada``."""
    return f"{stem}-{FIRST_NAME}"


def stub_identity(engine: str, title: str, *, remote: bool = False):
    """A patch that resolves every launch's naming step to ``title`` without a registry."""
    session_id = f"{engine}{'-r' if remote else ''}-{title}"
    return patch("ai_cli.main._resolve_session_identity", return_value=(session_id, title))


@pytest.fixture
def human_names(monkeypatch):
    """Turn human names on for this test, over the suite's names-off default."""
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
