"""Shared state files are replaced through one helper that survives a Windows sharing violation."""

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from process_ownership import spawn_owned

from ai_cli import atomic_file, session_registry
from ai_cli.atomic_file import replace_file

SRC = Path(__file__).resolve().parents[1] / "src"


def _staged(tmp_path: Path, content: str = "new") -> tuple[Path, Path]:
    src = tmp_path / "staged.tmp"
    dst = tmp_path / "state.json"
    src.write_text(content, encoding="utf-8")
    dst.write_text("old", encoding="utf-8")
    return src, dst


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_posix_platform_when_replace_refused_then_one_attempt_and_error_unchanged(
    tmp_path, monkeypatch, platform
):
    src, dst = _staged(tmp_path)
    monkeypatch.setattr(atomic_file.sys, "platform", platform)
    error = PermissionError("refused")
    calls = []

    def refuse(self, target):
        calls.append((self, target))
        raise error

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(PermissionError) as raised:
        replace_file(src, dst)
    assert raised.value is error
    assert calls == [(src, dst)]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_posix_platform_when_replaced_then_dst_holds_src_content(tmp_path, monkeypatch, platform):
    src, dst = _staged(tmp_path)
    monkeypatch.setattr(atomic_file.sys, "platform", platform)
    replace_file(src, dst)
    assert dst.read_text(encoding="utf-8") == "new"
    assert not src.exists()


def test_given_win32_when_replace_refused_twice_then_later_attempt_succeeds_within_one_second(tmp_path, monkeypatch):
    src, dst = _staged(tmp_path)
    monkeypatch.setattr(atomic_file.sys, "platform", "win32")
    real_replace = Path.replace
    attempts = []

    def refuse_twice(self, target):
        attempts.append(time.monotonic())
        if len(attempts) <= 2:
            raise PermissionError("sharing violation")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", refuse_twice)
    started = time.monotonic()
    replace_file(src, dst)
    assert len(attempts) == 3
    assert time.monotonic() - started < 1.0
    assert dst.read_text(encoding="utf-8") == "new"
    assert not src.exists()


def test_given_win32_when_every_attempt_refused_for_one_second_then_last_error_raised_and_src_kept(
    tmp_path, monkeypatch
):
    src, dst = _staged(tmp_path)
    monkeypatch.setattr(atomic_file.sys, "platform", "win32")
    errors = []

    def refuse(self, target):
        errors.append(PermissionError(f"sharing violation {len(errors)}"))
        raise errors[-1]

    monkeypatch.setattr(Path, "replace", refuse)
    started = time.monotonic()
    with pytest.raises(PermissionError) as raised:
        replace_file(src, dst)
    elapsed = time.monotonic() - started
    assert len(errors) > 1
    assert raised.value is errors[-1]
    assert 1.0 <= elapsed < 1.5
    assert src.read_text(encoding="utf-8") == "new"
    assert dst.read_text(encoding="utf-8") == "old"


def test_given_win32_when_other_os_error_then_not_retried(tmp_path, monkeypatch):
    src, dst = _staged(tmp_path)
    monkeypatch.setattr(atomic_file.sys, "platform", "win32")
    calls = []

    def missing(self, target):
        calls.append(target)
        raise FileNotFoundError("gone")

    monkeypatch.setattr(Path, "replace", missing)
    with pytest.raises(FileNotFoundError):
        replace_file(src, dst)
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows refuses a replace while the target is open")
def test_given_reader_holds_dst_open_when_replaced_then_succeeds_after_reader_closes(tmp_path):
    src, dst = _staged(tmp_path)
    opened = threading.Event()
    closed_at = []

    def hold_open():
        with dst.open("r", encoding="utf-8"):
            opened.set()
            time.sleep(0.2)
            closed_at.append(time.monotonic())

    reader = threading.Thread(target=hold_open)
    reader.start()
    assert opened.wait(5)
    replace_file(src, dst)
    replaced_at = time.monotonic()
    reader.join()
    assert closed_at and replaced_at >= closed_at[0]
    assert dst.read_text(encoding="utf-8") == "new"
    assert not src.exists()


_READER = """
import sys, time
from ai_cli import session_registry
stop = time.monotonic() + float(sys.argv[1])
print("ready", flush=True)
reads = 0
while time.monotonic() < stop:
    session_registry.load_registry()
    reads += 1
print(reads, flush=True)
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows refuses a replace while another process reads the target")
def test_given_other_process_loads_registry_in_loop_when_written_100_times_then_every_write_succeeds():
    path = session_registry.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    session_registry._write(path, {"schema": session_registry.SCHEMA_VERSION, "sessions": []})
    reader = spawn_owned([sys.executable, "-c", _READER, "60"], stdout=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        assert reader.stdout.readline().strip() == "ready"
        for index in range(100):
            session_registry._write(path, {"schema": session_registry.SCHEMA_VERSION, "sessions": [], "n": index})
    finally:
        reader.terminate()
        reader.wait(10)
    assert json.loads(path.read_text(encoding="utf-8"))["n"] == 99


_REPLACE_CALL = re.compile(r"\.replace\([^,()\"']+\)|os\.replace\(")
_DATETIME = re.compile(r"tzinfo=|microsecond=")

_NOT_ADOPTED = {
    ("ai_cli/codex_session.py", "os.replace(staged_name, path.name, src_dir_fd=directory, dst_dir_fd=directory)"),
    ("ai_cli/background_attach.py", "prompt_file.replace(kept)"),
    ("ai_cli/session_launch/engine_command.py", "temporary.replace(script_path)"),
    ("ai_cli/session_launch/engine_command.py", "script_path.replace(aside)"),
    ("ai_cli/session_clients.py", "change.path.replace(change.moved_from)"),
    ("ai_cli/session_clients.py", "record.path.replace(target)"),
    ("ai_cli/session_migrate_links.py", "temporary.replace(path)"),
}


def test_given_source_tree_when_replace_calls_scanned_then_only_classified_sites_bypass_replace_file():
    """Each plain site moves a file to a name no other process opens, renames a link, or is the
    session-script writer, which keeps its own move-aside fallback for a script that stays open."""
    plain = set()
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "atomic_file.py":
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if _REPLACE_CALL.search(line) and not _DATETIME.search(line):
                plain.add((path.relative_to(SRC).as_posix(), line.strip()))
    assert plain == _NOT_ADOPTED
