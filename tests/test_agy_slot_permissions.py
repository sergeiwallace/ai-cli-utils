"""Antigravity slot records stay owner-only whatever umask the launcher inherits."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import agy_control, agy_session

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="POSIX file modes"),
    pytest.mark.usefixtures("refuse_the_hosts_naming_registry"),
]

CONVERSATION = "11111111-2222-4333-8444-555555555555"
SLOT = "g-myproject-1"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("mask", [0o002, 0o022])
def test_given_inherited_umask_when_writing_agy_slot_then_record_is_private(tmp_path, mask):
    path = tmp_path / "sessions" / f"{SLOT}.agy.json"
    path.parent.mkdir()
    path.write_text("old")
    path.chmod(0o664)
    previous = os.umask(mask)
    try:
        agy_session._write(path, {"token": "test"})
    finally:
        os.umask(previous)
    assert _mode(path) == 0o600
    assert path.read_text() == '{\n  "token": "test"\n}\n'
    assert list(path.parent.glob("*.pending")) == []


def test_given_umask_0002_when_agy_confirmation_is_refused_then_rolled_back_record_is_private(tmp_path, monkeypatch):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    record = tmp_path / "state" / f"{SLOT}.agy.json"

    def refuse(_path, _token):
        raise ValueError("live control confirmation refused")

    monkeypatch.setattr(agy_control, "notify", refuse)
    previous = os.umask(0o002)
    try:
        _, _, token = agy_session.prepare(
            record, worktree, SLOT, fresh=True, route="local-tmux", client_version="1.5.14", home=home
        )
        before = record.read_bytes()
        with pytest.raises(ValueError, match="refused"):
            agy_session.confirm(
                record,
                token,
                {"hookEventName": "SessionStart", "conversationId": CONVERSATION, "cwd": str(worktree)},
            )
    finally:
        os.umask(previous)
    assert record.read_bytes() == before
    assert _mode(record) == 0o600
