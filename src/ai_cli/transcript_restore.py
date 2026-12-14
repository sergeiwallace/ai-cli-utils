"""Run the configured ``[resume_restore]`` command before a Claude Code resume.

A deployment may archive an idle transcript, for example as ``<session-id>.jsonl.zst``
beside where it was, and remove the original. ``claude --resume`` cannot read the
archive, and the launcher cannot even see the session to pick it. The configured
command restores a session's transcripts; the launcher runs it for the archives when no
live transcript is the one to resume, and again for the session it resumes, and refuses
the resume when it fails.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import uuid
from pathlib import Path

from . import bounded_run, configured_command
from . import config as _config

CAPABILITY = "transcript-restore"
ARCHIVE_SUFFIX = ".jsonl.zst"
_DRAIN_SECONDS = 5.0


class TranscriptRestoreError(RuntimeError):
    """The restore command failed, so the resume must not go ahead."""


def _settings() -> dict | None:
    try:
        return _config.read_resume_restore_config(_config.load_config())
    except ValueError as exc:
        raise TranscriptRestoreError(f"Resume stopped: {exc} (config.toml [resume_restore])") from exc


def configured() -> bool:
    """Whether a valid restore command is configured, read at call time."""
    try:
        return _settings() is not None
    except TranscriptRestoreError:
        return False


def _run(settings: dict, session_id: str) -> None:
    argv = [word.replace(_config.RESUME_RESTORE_PLACEHOLDER, session_id) for word in settings["command"]]
    timeout = settings["timeout_seconds"]
    stopped = f"Transcript restore for session {session_id} failed"
    try:
        argv = configured_command.resolve(argv)
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as exc:
        raise TranscriptRestoreError(_message(f"{stopped} (could not start: {exc})", argv, "")) from exc
    with process:
        try:
            raw, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            bounded_run.kill_tree(process)
            try:
                raw, _ = process.communicate(timeout=_DRAIN_SECONDS)
            except subprocess.TimeoutExpired:
                raw = b""
            output = raw.decode(errors="replace").strip()
            raise TranscriptRestoreError(_message(f"{stopped} (timed out after {timeout:g}s)", argv, output)) from exc
        except BaseException:
            bounded_run.kill_tree(process)
            raise
    if process.returncode != 0:
        output = raw.decode(errors="replace").strip()
        raise TranscriptRestoreError(_message(f"{stopped} (exit {process.returncode})", argv, output))


def _message(headline: str, argv: list[str], output: str) -> str:
    shown = subprocess.list2cmdline(argv) if sys.platform == "win32" else shlex.join(argv)
    lines = [f"{headline}; the resume is stopped.", f"  command: {shown}"]
    if output:
        lines.append("  output:")
        lines.extend(f"    {line}" for line in output.splitlines())
    return "\n".join(lines)


def _archived_session_ids(project_dir: Path) -> list[tuple[str, Path]]:
    try:
        archives = sorted(project_dir.glob(f"*{ARCHIVE_SUFFIX}"))
    except OSError:
        return []
    found = []
    for archive in archives:
        stem = archive.name[: -len(ARCHIVE_SUFFIX)]
        try:
            canonical = str(uuid.UUID(stem))
        except ValueError:
            continue
        if canonical == stem and not (project_dir / f"{stem}.jsonl").exists():
            found.append((stem, archive))
    return found


def restore_archived(project_dir: Path) -> set[str]:
    """Restore every archived session transcript in ``project_dir``; return the ids restored.

    Runs when no live transcript is the resume target, then the target is chosen again
    from titles and mtimes. The restored file keeps the archive's mtime when the command gave it a newer
    one, so restoring an old conversation never makes it look the most recently active.
    """
    settings = _settings()
    if settings is None:
        return set()
    restored = set()
    for session_id, archive in _archived_session_ids(project_dir):
        try:
            archived_at = archive.stat().st_mtime
        except OSError:
            continue
        _run(settings, session_id)
        transcript = project_dir / f"{session_id}.jsonl"
        if not transcript.is_file():
            raise TranscriptRestoreError(
                f"Transcript restore for session {session_id} exited 0 but {transcript} is still missing; "
                "the resume is stopped."
            )
        stat = transcript.stat()
        if stat.st_mtime > archived_at:
            os.utime(transcript, (stat.st_atime, archived_at))
        restored.add(session_id)
    return restored


def restore_session(session_id: str, already: set[str] | frozenset[str] = frozenset()) -> None:
    """Run the restore command for the session about to be resumed, unless it already ran for it."""
    settings = _settings()
    if settings is None or session_id in already:
        return
    _run(settings, session_id)
