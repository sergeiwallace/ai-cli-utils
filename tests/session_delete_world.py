"""A session to delete: a repository with an ``origin``, its session home, transcript and name row.

Shared by the ``ai delete-session`` tests and the name-reconcile trigger tests. tmux is a
fake: a list of live session names and a recorder of the exact kill commands sent.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import psutil
import pytest
from name_fleet import HOST, REPO, STEM, build_fleet, git

from ai_cli import name_registry as reg
from ai_cli import session_exit
from ai_cli.canonical_worktrees import register_canonical_worktree
from ai_cli.cc_migrate import cc_project_dir
from ai_cli.config import get_xdg_state_home

TOKEN = "cleo"
TITLE = f"{STEM}-{TOKEN}"
BRANCH = f"wt-{TITLE}"
TMUX_KEY = f"c-{TITLE}"


class FakeTmux:
    """Live tmux session names, and the arguments of every tmux command sent through the exit path."""

    def __init__(self) -> None:
        self.live: list[str] = []
        self.sent: list[list[str]] = []

    def names(self) -> list[str]:
        return list(self.live)

    def run(self, args: list[str], timeout: float = 2) -> str | None:
        self.sent.append(list(args))
        if args[:2] == ["kill-session", "-t"] and args[2].startswith("="):
            target = args[2][1:]
            if target not in self.live:
                return None
            self.live.remove(target)
            return ""
        raise AssertionError(f"unexpected tmux command {args}")


@pytest.fixture
def world(tmp_path, monkeypatch):
    fleet = build_fleet(tmp_path, monkeypatch)
    monkeypatch.setattr("ai_cli.session_naming.resolve_host_alias", lambda: "box")
    monkeypatch.setattr(psutil.Process, "parents", lambda self: [])
    tmux = FakeTmux()
    monkeypatch.setattr("ai_cli.session._tmux_session_names", tmux.names)
    monkeypatch.setattr(session_exit, "_tmux", tmux.run)
    monkeypatch.setattr("ai_cli.tmux_binary.which", lambda config=None: "/usr/bin/tmux")

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = fleet.projects / REPO
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "T")
    git(repo, "config", "maintenance.auto", "false")
    git(repo, "config", "gc.auto", "0")
    (repo / "README.md").write_text("hi\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    repo = repo.resolve()
    wt = repo / ".worktrees" / TITLE
    git(repo, "worktree", "add", "-q", "--no-track", str(wt), "-b", BRANCH, "origin/main")
    register_canonical_worktree(wt, engine="c", session_name=TMUX_KEY)

    claude = Path.home() / ".claude"
    project = cc_project_dir(wt.resolve(strict=False), claude)
    project.mkdir(parents=True)
    transcript = project / "3a3a3a3a-0000-4000-8000-000000000003.jsonl"
    transcript.write_text(json.dumps({"type": "custom-title", "customTitle": TITLE, "cwd": str(wt)}) + "\n")

    slot = reg.Slot(
        repo=REPO,
        repo_alias=REPO,
        host_alias="box",
        label=None,
        machine=HOST,
        client="claude-code",
        worktree=True,
    )
    row = reg.reserve_hand_chosen(
        fleet.registry, TOKEN, slot, add=True, via="add-name", added_by="t@box", words=frozenset()
    ).row
    assert row["title"] == TITLE
    return {
        "fleet": fleet,
        "repo": repo,
        "wt": wt,
        "project": project,
        "transcript": transcript,
        "tmux": tmux,
        "state": get_xdg_state_home(),
        "tmp": tmp_path,
    }
