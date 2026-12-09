"""Codex launcher slot records must be private under permissive inherited umasks."""

import json
import os
import stat

import pytest

from ai_cli import codex_session

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


def test_given_permissive_umask_when_writing_slot_then_directory_and_record_are_private(tmp_path):
    directory = tmp_path / "sessions"
    directory.mkdir(mode=0o775)
    directory.chmod(0o775)
    path = directory / "session.codex.json"
    path.write_text("old")
    path.chmod(0o664)
    previous = os.umask(0)
    try:
        codex_session._write(path, {"token": "test"})
    finally:
        os.umask(previous)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"token": "test"}
    assert list(directory.glob("*.pending")) == []


def test_given_failed_atomic_replace_when_writing_slot_then_old_record_survives(tmp_path, monkeypatch):
    path = tmp_path / "sessions" / "session.codex.json"
    path.parent.mkdir()
    path.write_text("old")

    def fail(_source, _destination, **_kwargs):
        raise OSError("replace failed")

    monkeypatch.setattr(codex_session.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        codex_session._write(path, {"token": "test"})
    assert path.read_text() == "old"
    assert list(path.parent.glob("*.pending")) == []


def test_given_symlink_directory_when_writing_slot_then_target_is_not_chmodded(tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    (tmp_path / "sessions").symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        codex_session._write(tmp_path / "sessions" / "session.codex.json", {})
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_given_symlink_slot_when_writing_then_target_is_untouched(tmp_path):
    directory = tmp_path / "sessions"
    directory.mkdir()
    target = tmp_path / "target"
    target.write_text("keep")
    (directory / "session.codex.json").symlink_to(target)
    with pytest.raises(codex_session.IdentityError):
        codex_session._write(directory / "session.codex.json", {})
    assert target.read_text() == "keep"


def test_given_directory_owned_by_another_user_when_opening_then_permissions_are_untouched(tmp_path, monkeypatch):
    directory = tmp_path / "sessions"
    directory.mkdir()
    directory.chmod(0o755)
    monkeypatch.setattr(codex_session.os, "getuid", lambda: directory.stat().st_uid + 1)
    with pytest.raises(codex_session.IdentityError, match="owned"):
        codex_session._private_directory(directory)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755


def test_given_symlink_slot_when_reading_then_target_is_not_read(tmp_path):
    directory = tmp_path / "sessions"
    directory.mkdir()
    target = tmp_path / "target"
    target.write_text("{}")
    path = directory / "session.codex.json"
    path.symlink_to(target)
    with pytest.raises(OSError):
        codex_session._read(path)


def test_given_umask_0002_when_codex_confirmation_is_refused_then_rolled_back_record_is_private(tmp_path, monkeypatch):
    from ai_cli import codex_control

    worktree = tmp_path / "wt"
    worktree.mkdir()
    (tmp_path / "native" / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "native"))
    monkeypatch.delenv(codex_session.ATTACHED_ENV, raising=False)
    record = tmp_path / "state" / "session.codex.json"

    def refuse(_path, _token):
        raise ValueError("live control confirmation refused")

    monkeypatch.setattr(codex_control, "notify", refuse)
    previous = os.umask(0o002)
    try:
        _, _, _, token = codex_session.prepare(
            record, worktree, "session", fresh=True, route="local-tmux", client_version="0.171.0"
        )
        before = record.read_bytes()
        with pytest.raises(ValueError, match="refused"):
            codex_session.confirm(
                record,
                token,
                {
                    "hook_event_name": "SessionStart",
                    "session_id": "11111111-2222-4333-8444-555555555555",
                    "cwd": str(worktree),
                    "transcript_path": None,
                },
            )
    finally:
        os.umask(previous)
    assert record.read_bytes() == before
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
