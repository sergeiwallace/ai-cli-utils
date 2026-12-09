"""Claude Code's worktree binding, as fixtures and a replay, shared by the adoption and audit tests.

The replay models what Claude Code 2.1.223 was observed to do when a session
leaves a worktree: the *last* ``worktree-state`` record decides, and a non-null
binding renames the transcript into the project directory of the recorded
original cwd. Every test that relies on it pairs it with a positive control
showing it does relocate an unfixed transcript, so a replay that never moves
anything cannot pass for a fix.
"""

from __future__ import annotations

import json
from pathlib import Path

from ai_cli.cc_migrate import cc_project_dir


def _record(**kw) -> str:
    return json.dumps(kw, separators=(",", ":"))


def worktree_state_record(uuid: str, original_cwd: Path, worktree_path: Path) -> str:
    """A ``worktree-state`` record shaped as Claude Code writes one."""
    return _record(
        type="worktree-state",
        worktreeSession={
            "originalCwd": str(original_cwd),
            "preEnterOriginalCwd": str(original_cwd),
            "worktreePath": str(worktree_path),
            "worktreeName": worktree_path.name,
            "worktreeBranch": f"worktree-{worktree_path.name}",
            "originalBranch": "main",
            "originalHeadCommit": "0" * 40,
            "sessionId": uuid,
        },
        sessionId=uuid,
    )


def cc_relocation_on_exit(transcript: Path, home: Path) -> Path:
    """Replay Claude Code's relocate-on-worktree-exit against a transcript.

    Faithful to the real client's observed behaviour, confirmed empirically
    against it before this was written: the *last* ``worktree-state`` record
    decides. A non-null ``worktreeSession`` means a binding is restored on
    resume, and leaving that worktree renames the transcript into the project
    directory of the recorded original cwd. A null one means no worktree session
    is active, so nothing is renamed.

    Returns the transcript's path afterwards — unchanged when no relocation is
    due, which is what the fix must produce.
    """
    binding = None
    for raw in transcript.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(record, dict) and record.get("type") == "worktree-state":
            binding = record.get("worktreeSession")
    if not isinstance(binding, dict):
        return transcript
    target = binding.get("preEnterOriginalCwd") or binding.get("originalCwd")
    if not target:
        return transcript
    dest_dir = cc_project_dir(Path(target), home)
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = dest_dir / transcript.name
    transcript.replace(dest)
    return dest
