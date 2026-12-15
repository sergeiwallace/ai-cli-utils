"""Short fixed-template recovery comments posted only on conflict state change."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from ai_cli import copier_recovery, session_migrate


def _setup_local_store(tmp_path: Path, monkeypatch) -> tuple[Path, list[dict[str, str]]]:
    (tmp_path / ".beads").mkdir()
    issues = [
        {"id": "issue-1", "title": f"[copier-update:{tmp_path.name}] Resolve failed template update", "status": "open"}
    ]
    comments: list[dict[str, str]] = []

    def bd(store: Path, *args: str) -> subprocess.CompletedProcess[str]:
        assert store == tmp_path
        if args[:2] == ("list", "--all"):
            return subprocess.CompletedProcess(args, 0, json.dumps(issues), "")
        if args == ("comments", "issue-1", "--json"):
            return subprocess.CompletedProcess(args, 0, json.dumps(comments), "")
        assert args[:4] == ("comments", "add", "issue-1", "--file")
        comments.append({"text": Path(args[4]).read_text(encoding="utf-8")})
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(session_migrate, "_bd", bd)
    return tmp_path, comments


def test_two_same_state_runs_add_one_fixed_template_comment_and_changed_state_adds_one(
    tmp_path: Path, monkeypatch
) -> None:
    root, comments = _setup_local_store(tmp_path, monkeypatch)
    ref1 = "refs/backup/2026-12-15/copier-update/demo-abcdef1"
    ref2 = "refs/backup/2026-12-16/copier-update/demo-abcdef1"
    paths1 = ["src/alpha.py", "docs/beta.md"]
    paths2 = ["src/alpha.py", "docs/gamma.md"]

    copier_recovery._file_recovery_issue(root, ref1, paths1, "1111111..abcdef1")
    copier_recovery._file_recovery_issue(root, ref1, list(reversed(paths1)), "1111111..abcdef1")
    assert len(comments) == 1

    body = comments[0]["text"]
    lines = body.splitlines()
    assert lines[0] == f"Backup ref: {ref1}"
    assert lines[1] == "Conflicted paths: 2"
    assert lines[2] == f"Restore: git worktree add <dir> {ref1}"
    assert lines[3].startswith("Conflict fingerprint: ")
    assert "src/alpha.py" not in body
    assert "docs/beta.md" not in body

    copier_recovery._file_recovery_issue(root, ref2, paths1, "1111111..abcdef1")
    assert len(comments) == 2
    assert comments[1]["text"].splitlines()[0] == f"Backup ref: {ref2}"

    copier_recovery._file_recovery_issue(root, ref2, paths2, "1111111..abcdef1")
    assert len(comments) == 3
    assert comments[2]["text"].splitlines()[1] == "Conflicted paths: 2"
    assert "docs/gamma.md" not in comments[2]["text"]


def test_epic_store_skips_duplicate_comment_and_posts_only_on_state_change(tmp_path: Path, monkeypatch) -> None:
    projects = tmp_path / "projects"
    template = projects / "project-template"
    (template / ".beads").mkdir(parents=True)
    consumer = projects / "demo"
    consumer.mkdir()
    (consumer / ".copier-answers.yml").write_text("_src_path: project-template\n_commit: v1\n", encoding="utf-8")

    issues: list[dict[str, str]] = []
    comments: dict[str, list[dict[str, str]]] = {}

    def bd(store: Path, *args: str) -> subprocess.CompletedProcess[str]:
        assert store == template
        if args[:2] == ("list", "--all"):
            return subprocess.CompletedProcess(args, 0, json.dumps(issues), "")
        if len(args) == 3 and args[0] == "comments" and args[2] == "--json":
            return subprocess.CompletedProcess(args, 0, json.dumps(comments.get(args[1], [])), "")
        assert args[:2] == ("comments", "add")
        issue_id = args[2]
        text = Path(args[4]).read_text(encoding="utf-8")
        comments.setdefault(issue_id, []).append({"text": text})
        return subprocess.CompletedProcess(args, 0, "", "")

    real_run = subprocess.run

    def fake_run(command, **kwargs):
        if Path(command[0]).name == "bd-new":
            issue_id = f"T-{len(issues) + 1}"
            title = command[command.index("--title") + 1]
            issues.append({"id": issue_id, "title": title, "status": "open"})
            return subprocess.CompletedProcess(command, 0, f"{issue_id}\n", "")
        return real_run(command, **kwargs)

    monkeypatch.setattr(session_migrate, "_bd", bd)
    monkeypatch.setattr(copier_recovery.subprocess, "run", fake_run)
    monkeypatch.setattr(copier_recovery, "_routed_owner", lambda _name: None)

    commit = "a" * 40
    ref1 = "refs/backup/2026-12-15/copier-update/demo-aaaaaaa"
    ref2 = "refs/backup/2026-12-16/copier-update/demo-aaaaaaa"

    child = copier_recovery._file_recovery_issue(consumer, ref1, ["a.txt"], f"v1..{commit}")
    copier_recovery._file_recovery_issue(consumer, ref1, ["a.txt"], f"v1..{commit}")
    copier_recovery._file_recovery_issue(consumer, ref1, ["a.txt"], f"v1..{commit}")
    assert len(comments.get(child, [])) == 1
    assert comments[child][0]["text"].splitlines()[0] == f"Backup ref: {ref1}"
    assert "a.txt" not in comments[child][0]["text"]

    copier_recovery._file_recovery_issue(consumer, ref2, ["a.txt"], f"v1..{commit}")
    assert len(comments[child]) == 2
    assert comments[child][1]["text"].splitlines()[0] == f"Backup ref: {ref2}"
