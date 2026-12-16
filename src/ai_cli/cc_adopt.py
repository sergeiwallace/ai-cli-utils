"""Adopt a stopped, unmanaged Claude Code conversation into a named slot."""

from __future__ import annotations

import filecmp
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import portalocker

from . import config, session_migrate_tasks
from .cc_migrate import _rewrite_line, cc_project_dir, transcript_agent_name, transcript_title
from .session_adopt import (
    RECORD_NAME_KEYS,
    AdoptionError,
    _neutralise_worktree_record,
    adopt_memory,
    live_sessions,
    probe_resolves,
    task_namespace_candidates,
)
from .session_audit import _recorded_cwds
from .session_migrate import _write_migration_file

if TYPE_CHECKING:
    from .adopt_migrate import Destination, Transfer

_UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.IGNORECASE)


@dataclass(frozen=True)
class Conversation:
    identity: str
    workspace: str
    title: str | None

    def path(self, home: Path) -> Path:
        return cc_project_dir(Path(self.workspace), home) / f"{self.identity}.jsonl"


def _find(selector: str, source: Path | None, home: Path) -> Conversation:
    project = cc_project_dir(source, home) if source is not None else home / "projects"
    prefix = "" if source is not None else "*/"
    by_id = _UUID.fullmatch(selector) is not None
    candidates = project.glob(f"{prefix}{selector}.jsonl" if by_id else f"{prefix}*.jsonl")
    matches = sorted(
        path
        for path in candidates
        if path.is_file() and _UUID.fullmatch(path.stem) and (by_id or transcript_title(path) == selector)
    )
    if not matches:
        raise AdoptionError(f"no Claude Code transcript matches {selector!r} in {project}")
    if len(matches) > 1:
        paths = ", ".join(str(path) for path in matches)
        raise AdoptionError(f"ambiguous Claude Code session {selector!r}: {paths}; specify its UUID or --source")
    path = matches[0]
    if source is None:
        source = next(
            (
                Path(cwd)
                for cwd in reversed(_recorded_cwds(path))
                if Path(cwd).is_absolute() and cc_project_dir(Path(cwd), home) == path.parent
            ),
            None,
        )
    if source is None:
        raise AdoptionError(f"no source workspace recorded for Claude Code transcript {path}; pass --source")
    return Conversation(path.stem, str(source), transcript_title(path) or transcript_agent_name(path))


def _require_stopped(conversation: Conversation, destination: Destination, home: Path) -> None:
    for running in live_sessions(home):
        legacy_match = (
            not running.session_id
            and conversation.title
            and running.name == conversation.title
            and running.cwd == conversation.workspace
        )
        if running.session_id == conversation.identity or legacy_match or running.cwd == str(destination.worktree):
            raise AdoptionError(
                f"Claude Code session {running.name or conversation.identity} is still running (pid {running.pid}); "
                "exit it before adopting"
            )


def _retitle_line(line: str, old_title: str | None, new_title: str) -> str:
    if not old_title or old_title == new_title:
        return line
    stripped = line.strip()
    if not stripped:
        return line
    try:
        record = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return line
    if not isinstance(record, dict):
        return line
    keys = [key for key in RECORD_NAME_KEYS if record.get(key) == old_title]
    if not keys:
        return line
    record.update(dict.fromkeys(keys, new_title))
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


def _publish_transcript(source: Path, target: Path, conversation: Conversation, destination: Destination) -> None:
    workspace = str(destination.worktree)
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    staged = Path(temporary)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", errors="surrogateescape", newline="") as out:
            last_line = ""
            with source.open(encoding="utf-8", errors="surrogateescape", newline="") as original:
                for line in original:
                    rewritten = _rewrite_line(line, conversation.workspace, workspace)
                    rewritten = _neutralise_worktree_record(rewritten, workspace)
                    last_line = _retitle_line(rewritten, conversation.title, destination.title)
                    out.write(last_line)
            if last_line and not last_line.endswith(("\n", "\r")):
                out.write("\n")
            for kind, key in (("custom-title", "customTitle"), ("agent-name", "agentName")):
                out.write(json.dumps({"type": kind, key: destination.title, "sessionId": conversation.identity}) + "\n")
            out.flush()
            os.fsync(out.fileno())
        if target.exists():
            if not filecmp.cmp(staged, target, shallow=False):
                raise AdoptionError(f"destination transcript {target} differs; refusing to overwrite")
        else:
            os.link(staged, target)
    finally:
        staged.unlink()


class ClaudeAdapter:
    client = "claude-code"
    engine = "c"

    def plan(self, selector: str, source: Path | None, destination: Destination) -> Transfer:
        planned = self._plan(selector, source, destination)
        lock = config.get_xdg_state_home() / "session-adoptions" / f"claude-{planned.identity}.lock"

        def apply() -> None:
            with portalocker.Lock(str(lock), mode="a", timeout=20):
                latest = self._plan(selector, source, destination)
                if latest.identity != planned.identity:
                    raise AdoptionError(f"Claude Code selector {selector!r} changed during adoption")
                latest.apply()

        return replace(planned, apply=apply)

    def _plan(self, selector: str, source: Path | None, destination: Destination) -> Transfer:
        from .adopt_migrate import Transfer

        home = Path.home() / ".claude"
        state = config.get_xdg_state_home()
        intent = state / "session-adoptions" / f"{destination.title}.claude.json"
        record = intent.read_bytes() if intent.exists() else None
        if record is None:
            conversation = _find(selector, source, home)
        else:
            conversation = Conversation(**json.loads(record))
            if selector not in {conversation.title, conversation.identity} or (
                source is not None and str(source) != conversation.workspace
            ):
                raise AdoptionError(f"Claude Code adoption intent {intent} belongs to another session")
        _require_stopped(conversation, destination, home)
        original = conversation.path(home)
        project = cc_project_dir(destination.worktree, home)
        target = project / original.name
        workspace = Path(conversation.workspace)
        assignee = conversation.title or conversation.identity
        if record is None and any(project.glob("*.jsonl")):
            raise AdoptionError(f"destination Claude Code project {project} already contains a transcript")
        if not original.is_file():
            if record is None or probe_resolves(destination.worktree, destination.title, home) != target:
                raise AdoptionError(f"missing Claude Code transcript {original}")
            return Transfer(conversation.identity, workspace, (), lambda: None, assignee)

        old_sidecar, new_sidecar = original.with_suffix(""), target.with_suffix("")
        if new_sidecar.exists() and (record is None or old_sidecar.exists()):
            raise AdoptionError(f"destination Claude Code sidecar {new_sidecar} already exists")
        copies, conflicts = adopt_memory(original.parent, project, dry_run=True)
        for path in conflicts:
            if record is None or not filecmp.cmp(original.parent / path.relative_to(project), path, shallow=False):
                raise AdoptionError(f"destination Claude Code memory file {path} already exists")
        namespaces = task_namespace_candidates(conversation.identity)
        for namespace in namespaces:
            session_migrate_tasks.plan(namespace, destination.title, home, state, resuming=False)

        def apply() -> None:
            """Record the selector and task IDs for recovery before retiring the source."""
            if record is None:
                _write_migration_file(intent, json.dumps(asdict(conversation)).encode())
            before = original.stat()
            project.mkdir(mode=0o700, parents=True, exist_ok=True)
            for path in copies:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                _write_migration_file(path, (original.parent / path.relative_to(project)).read_bytes())
            if old_sidecar.is_dir():
                old_sidecar.rename(new_sidecar)
            for namespace in namespaces:
                moves, mapping = session_migrate_tasks.plan(namespace, destination.title, home, state, resuming=False)
                session_migrate_tasks.apply(moves, mapping, state)
            _require_stopped(conversation, destination, home)
            _publish_transcript(original, target, conversation, destination)
            if probe_resolves(destination.worktree, destination.title, home) != target:
                raise AdoptionError(f"Claude Code resume could not resolve {target}")
            after = original.stat()
            if not os.path.samestat(before, after) or (before.st_size, before.st_mtime_ns) != (
                after.st_size,
                after.st_mtime_ns,
            ):
                raise AdoptionError(f"Claude Code transcript {original} changed during adoption")
            original.unlink()

        moves = (f"Claude Code transcript {original} -> {target}",)
        moves += tuple(f"Claude Code memory -> {path}" for path in copies)
        if old_sidecar.is_dir():
            moves += (f"Claude Code sidecar {old_sidecar} -> {new_sidecar}",)
        moves += tuple(
            f"Claude Code tasks {namespace} -> {destination.title}"
            for namespace in namespaces
            if any((home / "tasks" / namespace).glob("*.json"))
        )
        return Transfer(conversation.identity, workspace, moves, apply, assignee)
