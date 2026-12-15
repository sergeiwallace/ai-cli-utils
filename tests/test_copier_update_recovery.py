"""Failed isolated updates are recoverable without leaving dirty checkouts.

The public entry point and Git repositories/worktrees are real. Only the Copier
process and issue tracker are substituted; no service or user repository is used.
"""

import json
import re
import shlex
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml

from ai_cli import copier_recovery, copier_update, session_migrate
from ai_cli.git_repair import _git_env

_REAL_ROUTED_OWNER = copier_recovery._routed_owner


@pytest.fixture(autouse=True)
def _no_live_routing(monkeypatch):
    """Routing asks the live fleet; these tests substitute the answer."""
    monkeypatch.setattr(copier_recovery, "_routed_owner", lambda repo_name: None)


def _git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check, env=_git_env())


@pytest.fixture
def recovery_project(tmp_path):
    template = tmp_path / "project-template"
    template.mkdir()
    _git(template, "init", "-q", "-b", "main")
    _git(template, "config", "user.name", "Test User")
    _git(template, "config", "user.email", "test@example.com")
    _git(template, "config", "core.autocrlf", "false")
    _git(template, "config", "core.hooksPath", str(tmp_path / "empty-hooks"))
    (template / "copier.yml").write_text("{}\n")
    (template / ".gitignore").write_text(".worktrees/\nignored.log\n")
    (template / "message.txt").write_text("original\n")
    (template / "other.txt").write_text("original\n")
    (template / "removed.txt").write_text("obsolete\n")
    _git(template, "add", "-A")
    _git(template, "commit", "-qm", "Initial template")
    previous = _git(template, "rev-parse", "HEAD").stdout.strip()

    project = tmp_path / "projects" / "myproject"
    project.parent.mkdir()
    _git(tmp_path, "clone", "-q", str(template), str(project))
    _git(project, "remote", "remove", "origin")
    _git(project, "config", "user.name", "Test User")
    _git(project, "config", "user.email", "test@example.com")
    _git(project, "config", "core.autocrlf", "false")
    _git(project, "config", "core.hooksPath", str(tmp_path / "empty-hooks"))
    (project / ".copier-answers.yml").write_text(
        yaml.safe_dump({"_src_path": str(template), "_commit": previous, "feature_enabled": True})
    )
    (project / "message.txt").write_text("project customization\n")
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "Customize project")

    project_origin = tmp_path / "project-origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(project), str(project_origin))
    _git(project, "remote", "add", "origin", str(project_origin))

    (template / "message.txt").write_text("template update\n")
    (template / "other.txt").write_text("updated\n")
    # Git's apply step, rather than fixture cleanup, exercises a tracked deletion.
    _git(template, "rm", "removed.txt")
    _git(template, "commit", "-qam", "Update template")
    current = _git(template, "rev-parse", "HEAD").stdout.strip()
    template_origin = tmp_path / "template-origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(template), str(template_origin))
    _git(template, "remote", "add", "origin", str(template_origin))
    # Copy only local Git objects; the entry point never needs a network remote.
    _git(project, "fetch", "-q", str(template), current)
    return project, previous, current


def _run(project, current, *, mode="conflict", inject=None, file_issue=None):
    """Substitute Copier with a real merge, retaining actual unmerged index stages."""
    if mode in ("clean-push", "dirty-push", "reject-push", "anchor-push-fail"):
        # Push rejection needs an otherwise valid update. Restore the template's
        # old content before the run so the parity check accepts its exact hunk.
        (project / "message.txt").write_text("original\n")
        _git(project, "commit", "-qam", "Use template content before update")
        _git(project, "push", "-q", "origin", "main")
    real_run = subprocess.run
    observed = {}

    def run(command, **kwargs):
        if command[0] == "test-copier" and command[1:2] != ["update"]:
            # Only the update is simulated; a render (``copier copy``) is unavailable, so conflicts stay.
            return subprocess.CompletedProcess(command, 1, "", "render unavailable in this double")
        if command[0] == "test-copier":
            wt = Path(kwargs["cwd"])
            observed["worktree"] = wt
            if mode == "conflict":
                merge = real_run(
                    ["git", "-C", str(wt), "merge", "--no-commit", current],
                    capture_output=True,
                    text=True,
                    env=_git_env(),
                    check=False,
                )
                assert merge.returncode == 1
                assert "message.txt" in merge.stdout
                observed["unmerged"] = _git(wt, "ls-files", "-u").stdout
                assert observed["unmerged"]
            else:
                (wt / "message.txt").write_text("template update\n")
                (wt / "other.txt").write_text("updated\n")
                _git(wt, "rm", "removed.txt")
            answers = yaml.safe_load((wt / ".copier-answers.yml").read_text())
            answers["_commit"] = current
            if mode == "semantic":
                answers["feature_enabled"] = False
            (wt / ".copier-answers.yml").write_text(yaml.safe_dump(answers))
            (wt / "new.txt").write_bytes(b"untracked content\n")
            (wt / "ignored.log").write_text("ignored content\n")
            if mode in ("reject-push", "anchor-push-fail"):
                competing = project.parent.parent / "competing"
                origin = real_run(
                    ["git", "-C", str(project), "remote", "get-url", "origin"],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=_git_env(),
                ).stdout.strip()
                real_run(
                    ["git", "clone", "-q", origin, str(competing)],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=_git_env(),
                )
                real_run(
                    ["git", "-C", str(competing), "config", "user.name", "Test User"],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=_git_env(),
                )
                real_run(
                    ["git", "-C", str(competing), "config", "user.email", "test@example.com"],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=_git_env(),
                )
                (competing / "competing.txt").write_text("origin advanced\n")
                real_run(
                    ["git", "-C", str(competing), "add", "competing.txt"],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=_git_env(),
                )
                real_run(
                    ["git", "-C", str(competing), "commit", "-qm", "Advance origin"],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=_git_env(),
                )
                real_run(
                    ["git", "-C", str(competing), "push", "-q", "origin", "main"],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=_git_env(),
                )
            return subprocess.CompletedProcess(command, 0, "", "")
        if "push" in command:
            wt = observed["worktree"]
            observed["commit"] = _git(wt, "rev-parse", "HEAD").stdout.strip()
            if mode == "anchor-push-fail" and any("refs/backup/" in arg for arg in command):
                return subprocess.CompletedProcess(command, 1, "", "anchor push rejected")
            if mode in ("reject-push", "anchor-push-fail", "commit-fail"):
                return real_run(command, **kwargs)
            if mode == "dirty-push":
                (wt / "other.txt").write_text("post-commit edit\n")
                (wt / "late.txt").write_bytes(b"post-commit untracked\n")
            return subprocess.CompletedProcess(command, 1, "", "push rejected")
        if inject:
            result = inject(command, observed)
            if result is not None:
                return result
        return real_run(command, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(copier_update.shutil, "which", return_value="test-copier"))
        stack.enter_context(patch.object(copier_update.subprocess, "run", side_effect=run))
        if file_issue is not None:
            stack.enter_context(patch.object(copier_update, "_file_recovery_issue", file_issue, create=True))
        code = copier_update.run_copier_update(projects_dir=project.parent, project_filter=project.name)
    return code, observed


def _anchors(project):
    return _git(project, "for-each-ref", "--format=%(refname)", "refs/backup/").stdout.splitlines()


def _assert_removed(project):
    assert not (project / ".worktrees" / "copier-update").exists()
    assert _git(project, "branch", "--list", "copier-update-tmp").stdout == ""
    listed = _git(project, "worktree", "list", "--porcelain").stdout
    assert sum(line.startswith("worktree ") for line in listed.splitlines()) == 1
    assert _git(project, "status", "--porcelain").stdout == ""


def test_given_conflicting_update_when_entry_runs_then_verified_snapshot_survives_cleanup(recovery_project, capsys):
    project, previous, current = recovery_project
    issue = Mock(return_value="issue-1")
    dates = {datetime.now(UTC).strftime("%Y-%m-%d")}
    code, _ = _run(project, current, file_issue=issue)
    dates.add(datetime.now(UTC).strftime("%Y-%m-%d"))

    assert code == copier_update.EX_PARTIAL_MUTATION
    _assert_removed(project)
    anchors = _anchors(project)
    assert len(anchors) == 1
    anchor = anchors[0]
    short = _git(project.parent.parent / "project-template", "rev-parse", "--short", current).stdout.strip()
    assert anchor in {f"refs/backup/{date}/copier-update/myproject-{short}" for date in dates}
    conflict = _git(project, "show", f"{anchor}:message.txt").stdout
    assert "<<<<<<<" in conflict and "project customization" in conflict and "template update" in conflict
    assert _git(project, "show", f"{anchor}:other.txt").stdout == "updated\n"
    assert _git(project, "show", f"{anchor}:new.txt").stdout == "untracked content\n"
    tree = _git(project, "ls-tree", "-r", "--name-only", anchor).stdout.splitlines()
    assert "removed.txt" not in tree
    assert "ignored.log" not in tree
    assert _git(project, "rev-parse", f"{anchor}^1").stdout == _git(project, "rev-parse", "HEAD").stdout
    issue.assert_called_once_with(project, anchor, ["message.txt"], f"{previous}..{current}")
    output = capsys.readouterr().out
    assert anchor in output
    assert "resolve in temp worktree" not in output


@pytest.mark.parametrize("failure", ["write", "verify", "verify-mismatch"])
def test_given_anchor_failure_when_entry_runs_then_worktree_and_index_are_untouched(recovery_project, capsys, failure):
    project, _, current = recovery_project
    issue = Mock()
    before = {}

    def inject(command, observed):
        if "worktree" not in observed:
            return None
        if (failure == "write" and "update-ref" in command) or (
            failure.startswith("verify") and "rev-parse" in command and any("refs/backup/" in arg for arg in command)
        ):
            wt = observed["worktree"]
            before["status"] = _git(wt, "status", "--porcelain").stdout
            before["index"] = _git(wt, "ls-files", "--stage").stdout
            before["content"] = (wt / "message.txt").read_bytes()
            if failure == "verify-mismatch":
                return subprocess.CompletedProcess(command, 0, "0" * 40 + "\n", "")
            return subprocess.CompletedProcess(command, 1, "", "injected anchor failure")
        return None

    code, observed = _run(project, current, inject=inject, file_issue=issue)

    assert code != 0
    wt = observed["worktree"]
    assert wt.is_dir()
    assert _git(wt, "status", "--porcelain").stdout == before["status"]
    assert _git(wt, "ls-files", "--stage").stdout == before["index"]
    assert (wt / "message.txt").read_bytes() == before["content"]
    assert _git(project, "branch", "--list", "copier-update-tmp").stdout.strip()
    issue.assert_not_called()
    assert "anchor" in capsys.readouterr().out.lower()


def test_given_semantic_failure_when_entry_runs_then_state_is_anchored_and_removed(recovery_project):
    project, previous, current = recovery_project
    issue = Mock(return_value="issue-1")
    code, _ = _run(project, current, mode="semantic", file_issue=issue)

    assert code == copier_update.EX_PARTIAL_MUTATION
    _assert_removed(project)
    (anchor,) = _anchors(project)
    answers = yaml.safe_load(_git(project, "show", f"{anchor}:.copier-answers.yml").stdout)
    assert answers["feature_enabled"] is False
    assert _git(project, "show", f"{anchor}:new.txt").stdout == "untracked content\n"
    issue.assert_called_once_with(project, anchor, [], f"{previous}..{current}")


@pytest.mark.parametrize("mode", ["clean-push", "dirty-push"])
def test_given_main_and_anchor_pushes_are_rejected_when_entry_runs_then_local_anchor_holds_the_update(
    recovery_project, mode
):
    # The fleet pre-push gate runs on every ref, so a gate that refuses the
    # update refuses the anchor too; the local anchor alone permits cleanup.
    project, _, current = recovery_project
    issue = Mock(return_value="issue-1")
    code, observed = _run(project, current, mode=mode, file_issue=issue)

    assert code == copier_update.EX_PARTIAL_MUTATION
    _assert_removed(project)
    (anchor,) = _anchors(project)
    assert _git(project, "rev-parse", f"{anchor}^1").stdout.strip() == observed["commit"]
    assert _git(project, "show", f"{anchor}:message.txt").stdout == "template update\n"
    if mode == "dirty-push":
        assert _git(project, "show", f"{anchor}:other.txt").stdout == "post-commit edit\n"
        assert _git(project, "show", f"{anchor}:late.txt").stdout == "post-commit untracked\n"
    assert issue.call_args.args[1] == anchor
    assert "local only" in issue.call_args.args[-1]


def test_given_origin_rejects_update_when_entry_runs_then_anchor_is_pushed_and_temp_state_is_removed(
    recovery_project, capsys
):
    project, previous, current = recovery_project
    issue = Mock(return_value="issue-1")

    code, _ = _run(project, current, mode="reject-push", file_issue=issue)

    assert code == copier_update.EX_PARTIAL_MUTATION
    _assert_removed(project)
    (anchor,) = _anchors(project)
    local_tip = _git(project, "rev-parse", anchor).stdout.strip()
    remote = _git(project, "ls-remote", "--refs", "origin", anchor).stdout.split()
    assert remote == [local_tip, anchor]
    assert issue.call_args.args[1] == anchor
    assert f"{previous}..{current}" in issue.call_args.args
    assert "rejected" in issue.call_args.args[-1].lower()
    summary = next(line for line in capsys.readouterr().out.splitlines() if "PUSH FAILED" in line)
    assert anchor in summary


def test_given_anchor_push_fails_when_entry_runs_then_local_anchor_is_kept_and_temp_state_is_removed(
    recovery_project, capsys
):
    project, _, current = recovery_project
    issue = Mock(return_value="issue-1")

    code, observed = _run(project, current, mode="anchor-push-fail", file_issue=issue)

    assert code == copier_update.EX_PARTIAL_MUTATION
    _assert_removed(project)
    (anchor,) = _anchors(project)
    assert _git(project, "rev-parse", f"{anchor}^1").stdout.strip() == observed["commit"]
    assert _git(project, "ls-remote", "--refs", "origin", anchor).stdout == ""
    assert "local only" in issue.call_args.args[-1]
    out = capsys.readouterr().out
    assert "RECOVERY FAILED" not in out
    assert "local only" in out


def test_given_repeat_conflicts_when_entry_runs_then_existing_issue_is_commented_once(recovery_project, monkeypatch):
    project, previous, current = recovery_project
    (project / ".beads").mkdir()

    existing = []
    comments = []
    tracker_calls = []

    def bd(store, *args):
        assert store == project
        tracker_calls.append(args)
        if args[0] == "list":
            return subprocess.CompletedProcess(args, 0, json.dumps(existing), "")
        if args == ("comments", "issue-1", "--json"):
            return subprocess.CompletedProcess(args, 0, json.dumps(comments), "")
        assert args[:3] == ("comments", "add", "issue-1")
        assert args[3] == "--file"
        body = Path(args[4]).read_text(encoding="utf-8")
        lines = body.splitlines()
        assert lines[0].startswith("Backup ref: refs/backup/")
        assert lines[1] == "Conflicted paths: 1"
        assert lines[2].startswith("Restore: git worktree add <dir> refs/backup/")
        assert "message.txt" not in body
        comments.append({"text": body})
        return subprocess.CompletedProcess(args, 0, "", "")

    def create(command, observed):
        if Path(command[0]).name != "bd-new":
            return None
        tracker_calls.append(command)
        assert command[command.index("--repo") + 1] == str(project)
        title = command[command.index("--title") + 1]
        body = Path(command[command.index("--body-file") + 1]).read_text(encoding="utf-8")
        assert "copier-update" in title and project.name in title
        assert "refs/backup/" in body and "message.txt" in body
        assert f"{previous}..{current}" in body
        existing.append({"id": "issue-1", "title": title, "status": "open"})
        return subprocess.CompletedProcess(command, 0, "issue-1", "")

    monkeypatch.setattr(session_migrate, "_bd", bd)
    first_snapshot = None
    for _ in range(3):
        code, _ = _run(project, current, inject=create)
        assert code == copier_update.EX_PARTIAL_MUTATION
        _assert_removed(project)
        (anchor,) = _anchors(project)
        if first_snapshot is not None:
            assert _git(project, "rev-parse", f"{anchor}^2").stdout.strip() == first_snapshot
        first_snapshot = _git(project, "rev-parse", anchor).stdout.strip()
    assert len([call for call in tracker_calls if Path(call[0]).name == "bd-new"]) == 1
    assert len([call for call in tracker_calls if call[:2] == ("comments", "add")]) == 1
    assert "Restore the backup" not in comments[0]["text"]


@pytest.fixture
def recovery_store(tmp_path, monkeypatch):
    (tmp_path / ".beads").mkdir()
    issues = [{"id": "issue-1", "title": f"[copier-update:{tmp_path.name}] Recover", "status": "open"}]
    comments = []

    def bd(store, *args):
        assert store == tmp_path
        if args == ("list", "--all", "--json", "--limit", "0"):
            return subprocess.CompletedProcess(args, 0, json.dumps(issues), "")
        if args == ("comments", "issue-1", "--json"):
            return subprocess.CompletedProcess(args, 0, json.dumps(comments), "")
        assert args[:4] == ("comments", "add", "issue-1", "--file")
        comments.append({"text": Path(args[4]).read_text(encoding="utf-8")})
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(session_migrate, "_bd", bd)
    return tmp_path, comments


@pytest.mark.parametrize(
    ("anchor", "paths", "template_range", "new_comment"),
    [
        ("refs/backup/2026-01-01/copier-update/myproject-abcdef1", ["two.txt", "one.txt"], "1234567..abcdef1", False),
        ("refs/backup/2026-01-02/copier-update/myproject-abcdef1", ["two.txt", "one.txt"], "1234567..abcdef1", True),
        ("refs/backup/2026-01-01/copier-update/myproject-abcdef1", ["one.txt", "three.txt"], "1234567..abcdef1", True),
        ("refs/backup/2026-01-01/copier-update/myproject-abcdef1", ["one.txt", "two.txt"], "1234567..abcdef2", True),
    ],
    ids=["same-state", "changed-anchor", "changed-paths", "changed-range"],
)
def test_given_legacy_conflict_comment_when_filing_then_only_new_conflicts_are_added(
    recovery_store, anchor, paths, template_range, new_comment
):
    root, comments = recovery_store
    old_comment = (
        "Backup anchor: refs/backup/2026-01-01/copier-update/myproject-abcdef1\n"
        "Conflicted paths: one.txt, two.txt\n"
        "Template commit range: 1234567..abcdef1\n"
        "Restore the backup in a separate worktree to resolve and validate the template update."
    )
    comments.extend([{"text": old_comment}, {"text": "Will investigate."}])
    assert copier_recovery._file_recovery_issue(root, anchor, paths, template_range) == "issue-1"
    assert len(comments) == 2 + new_comment
    if new_comment:
        body = comments[-1]["text"]
        lines = body.splitlines()
        assert lines[0] == f"Backup ref: {anchor}"
        assert lines[1] == f"Conflicted paths: {len(set(paths))}"
        assert lines[2] == f"Restore: git worktree add <dir> {anchor}"
        assert lines[3].startswith("Conflict fingerprint: ")
        assert not any(path in body for path in paths)


def test_given_oversized_conflict_paths_when_filing_again_then_short_comment_still_deduplicates(
    recovery_store,
):
    root, comments = recovery_store
    anchor = "refs/backup/2026-01-02/copier-update/myproject-abcdef1"
    paths = ["first.txt", *(f"folder/{n:04d}-{'é' * 40}.txt" for n in range(300)), "tail.txt"]
    template_range = "1234567..abcdef1"
    copier_recovery._file_recovery_issue(root, anchor, paths, template_range)
    copier_recovery._file_recovery_issue(root, anchor, paths, template_range)
    assert len(comments) == 1
    copier_recovery._file_recovery_issue(root, anchor, paths[1:], template_range)
    assert len(comments) == 2
    for comment in comments:
        body = comment["text"]
        assert len(body.encode()) < 512
        assert body.startswith(f"Backup ref: {anchor}\n")
        assert "tail.txt" not in body


def test_given_unreadable_comment_history_when_update_repeats_then_no_comment_is_written(
    recovery_project, monkeypatch, capsys
):
    project, _, current = recovery_project
    (project / ".beads").mkdir()
    issues = [{"id": "issue-1", "title": f"[copier-update:{project.name}] Recover", "status": "open"}]

    def bd(store, *args):
        assert store == project
        if args == ("list", "--all", "--json", "--limit", "0"):
            return subprocess.CompletedProcess(args, 0, json.dumps(issues), "")
        assert args == ("comments", "issue-1", "--json")
        return subprocess.CompletedProcess(args, 1, "", "test tracker is unavailable")

    monkeypatch.setattr(session_migrate, "_bd", bd)
    code, _ = _run(project, current)
    assert code == copier_update.EX_PARTIAL_MUTATION
    _assert_removed(project)
    assert "could not read existing recovery comments (exit 1: test tracker is unavailable)" in capsys.readouterr().out


@pytest.mark.parametrize("existing_issue", [False, True], ids=["create", "comment"])
@pytest.mark.parametrize("long_output", [False, True], ids=["short", "oversized"])
def test_given_push_output_when_recovery_issue_is_written_then_body_keeps_the_diagnostic_tail(
    tmp_path, monkeypatch, existing_issue, long_output
):
    project = tmp_path / "myproject"
    (project / ".beads").mkdir(parents=True)
    anchor = "refs/backup/2026-01-01/copier-update/myproject-abcdef1"
    template_range = "1234567..abcdef1"
    location = "Backup anchor location: local only (push to origin was refused)"
    verdict = "Test gate verdict: failed"
    diagnostics = f"First diagnostic\n{'é' * (300 * 1024)}\n{verdict}" if long_output else verdict
    failure_output = f"{location}\n{diagnostics}"
    issues = '[{"id":"issue-1","title":"[copier-update:myproject] Recover","status":"open"}]'
    tracker = f"""
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["--sandbox", "list"]:
    print({issues if existing_issue else "[]"!r})
else:
    if {existing_issue!r}:
        assert args[:4] == ["--sandbox", "comments", "add", "issue-1"]
        flag = "--file"
    else:
        assert args[:3] == ["--repo", str(Path.cwd()), "--title"]
        flag = "--body-file"
    body_path = Path(args[args.index(flag) + 1])
    assert body_path.is_absolute()
    Path("stored-body.txt").write_bytes(body_path.read_bytes())
    Path("source-path.txt").write_text(str(body_path), encoding="utf-8")
    print("issue-1")
"""
    real_run = subprocess.run

    def run_tracker(command, **kwargs):
        # Substitute only the tracker executable. The OS still receives the real arguments.
        assert Path(command[0]).name in {"bd", "bd-new"}
        return real_run([sys.executable, "-c", tracker, *command[1:]], **kwargs)

    monkeypatch.setattr(copier_recovery.subprocess, "run", run_tracker)

    assert copier_recovery._file_recovery_issue(project, anchor, [], template_range, failure_output) == "issue-1"

    body_bytes = (project / "stored-body.txt").read_bytes()
    body = body_bytes.decode("utf-8")
    body_path = Path((project / "source-path.txt").read_text(encoding="utf-8"))
    assert not body_path.parent.exists()
    prefix = f"Backup anchor: {anchor}\nPush failure output:\n{location}\n"
    suffix = (
        f"\nTemplate commit range: {template_range}\n"
        "Restore the backup in a separate worktree to resolve and validate the template update."
    )
    if long_output:
        assert len(body_bytes) <= 20 * 1024
        assert body.startswith(prefix) and body.endswith(suffix)
        marker, _, tail = body[len(prefix) : -len(suffix)].partition("\n")
        cut = re.fullmatch(r"\[(\d+) bytes cut from the beginning\]", marker)
        assert cut is not None
        assert tail.endswith(verdict) and diagnostics.endswith(tail)
        removed_bytes = len(diagnostics.encode("utf-8")) - len(tail.encode("utf-8"))
        assert int(cut[1]) == removed_bytes > 0
    else:
        assert body == f"{prefix}{diagnostics}{suffix}"


def test_given_issue_filing_failure_when_entry_runs_then_anchor_and_clean_checkout_are_reported(
    recovery_project, capsys
):
    project, _, current = recovery_project
    code, _ = _run(project, current, file_issue=Mock(side_effect=RuntimeError("tracker unavailable")))

    assert code != 0
    _assert_removed(project)
    (anchor,) = _anchors(project)
    output = capsys.readouterr().out
    assert anchor in output and "tracker unavailable" in output


def test_given_issue_search_fails_when_entry_runs_then_output_names_the_trackers_reason(
    recovery_project, monkeypatch, capsys
):
    project, _, current = recovery_project
    (project / ".beads").mkdir()

    def bd(store, *args):
        return subprocess.CompletedProcess(args, 7, "", "no beads database found in myproject\n")

    monkeypatch.setattr(session_migrate, "_bd", bd)
    code, _ = _run(project, current)

    assert code != 0
    output = capsys.readouterr().out
    assert "could not search the repository issue store" in output
    assert "no beads database found in myproject" in output
    assert "exit 7" in output


def test_given_long_tracker_stderr_when_recovery_filing_fails_then_output_keeps_the_reason_and_the_hint(
    recovery_project, monkeypatch, capsys
):
    project, _, current = recovery_project
    (project / ".beads").mkdir()
    reason = "error: bd-new: refusing to file a P1 with no owner: no [stores.EXAMPLE] routing table"
    hint = "/handoff <the display_id= value that filing prints>"
    stderr = f"{reason}. " + "middle " * 200 + hint

    def bd(store, *args):
        return subprocess.CompletedProcess(args, 1, "", stderr)

    monkeypatch.setattr(session_migrate, "_bd", bd)
    code, _ = _run(project, current)

    assert code != 0
    output = capsys.readouterr().out
    assert reason in output and hint in output
    assert re.search(r"\[\d+ chars elided\]", output)


@pytest.mark.parametrize("mode", ["conflict", "reject-push"])
def test_given_consumer_without_issue_store_when_update_fails_then_recovery_completes_with_manual_filing_step(
    recovery_project, monkeypatch, capsys, mode
):
    project, previous, current = recovery_project
    tracker_calls = []

    def bd(store, *args):
        tracker_calls.append(args)
        return subprocess.CompletedProcess(args, 1, "", "Error: no beads database found")

    def tracker(command, observed):
        if Path(command[0]).name == "bd-new":
            tracker_calls.append(command)
            return subprocess.CompletedProcess(command, 1, "", "Error: no beads database found")
        return None

    monkeypatch.setattr(session_migrate, "_bd", bd)
    code, _ = _run(project, current, mode=mode, inject=tracker)

    assert code == copier_update.EX_PARTIAL_MUTATION
    assert tracker_calls == []
    assert not (project / ".beads").exists()
    _assert_removed(project)
    (anchor,) = _anchors(project)
    output = capsys.readouterr().out
    assert "RECOVERY FAILED" not in output
    assert anchor in output
    assert "no Beads store" in output
    command = next(line.strip() for line in output.splitlines() if "bd-new" in line)
    assert "--repo STORE_REPO" in command and "[copier-update:myproject]" in command
    args = shlex.split(command)
    body_path = Path(args[args.index("--body-file") + 1])
    assert body_path.is_file() and body_path.is_relative_to(project / ".git")
    body = body_path.read_text(encoding="utf-8")
    assert f"Backup anchor: {anchor}" in body and f"{previous}..{current}" in body
    if mode == "conflict":
        assert "message.txt" in body


def _registry(tmp_path, monkeypatch, entry):
    """Point the fleet registry at a file holding ``myproject``'s entry, or no entry at all."""
    from ai_cli import config

    path = tmp_path / "registry" / "fleet-projects.toml"
    path.parent.mkdir(exist_ok=True)
    rows = ['[[projects]]\nname = "unrelated"\ntask_prefix = "un"\n']
    if entry is not None:
        rows.append(
            '[[projects]]\nname = "myproject"\ntask_prefix = "mp"\n'
            + "".join(f'{key} = "{value}"\n' for key, value in entry.items())
        )
    path.write_text("\n".join(rows), encoding="utf-8")
    monkeypatch.setattr(config, "get_fleet_registry_path", lambda: path)


def _bd_new_tracker(calls, result="STORE-issue-1"):
    def tracker(command, observed):
        if Path(command[0]).name != "bd-new":
            return None
        body = Path(command[command.index("--body-file") + 1]).read_text(encoding="utf-8")
        calls.append((command, body))
        return subprocess.CompletedProcess(command, 0, result, "")

    return tracker


@pytest.mark.parametrize("mode", ["conflict", "reject-push"])
@pytest.mark.parametrize("store_prefix", ["DG", None], ids=["sub-store", "store-root"])
def test_given_registry_names_the_issue_store_when_update_fails_then_bd_new_files_it_there(
    recovery_project, tmp_path, monkeypatch, capsys, mode, store_prefix
):
    project, previous, current = recovery_project
    store = project.parent / "workspace-store"
    store.mkdir()
    entry = {"beads_store": store.name}
    if store_prefix:
        entry["beads_store_prefix"] = store_prefix
    _registry(tmp_path, monkeypatch, entry)
    local_tracker = []
    monkeypatch.setattr(session_migrate, "_bd", lambda repo, *args: local_tracker.append((repo, args)))
    calls = []

    code, _ = _run(project, current, mode=mode, inject=_bd_new_tracker(calls))

    assert code == copier_update.EX_PARTIAL_MUTATION
    assert local_tracker == []
    assert not (project / ".beads").exists()
    _assert_removed(project)
    (anchor,) = _anchors(project)
    ((command, body),) = calls
    assert command[command.index("--repo") + 1] == str(store)
    if store_prefix:
        assert command[command.index("--store") + 1] == store_prefix
    else:
        assert "--store" not in command
    assert "[copier-update:myproject]" in command[command.index("--title") + 1]
    assert f"Backup anchor: {anchor}" in body and f"{previous}..{current}" in body
    assert not (project / ".git" / "copier-update-recovery").exists()
    output = capsys.readouterr().out
    assert "RECOVERY FAILED" not in output
    assert "no Beads store" not in output and "STORE_REPO" not in output


@pytest.mark.parametrize(
    "entry", [None, {"beads_store": "absent-store", "beads_store_prefix": "DG"}], ids=["no-entry", "no-checkout"]
)
def test_given_registry_cannot_reach_a_store_when_update_fails_then_issue_is_saved_for_manual_filing(
    recovery_project, tmp_path, monkeypatch, capsys, entry
):
    project, previous, current = recovery_project
    _registry(tmp_path, monkeypatch, entry)
    calls = []

    code, _ = _run(project, current, inject=_bd_new_tracker(calls))

    assert code == copier_update.EX_PARTIAL_MUTATION
    assert calls == []
    _assert_removed(project)
    output = capsys.readouterr().out
    assert "no Beads store" in output
    command = next(line.strip() for line in output.splitlines() if "bd-new" in line)
    assert "--repo STORE_REPO" in command
    args = shlex.split(command)
    body_path = Path(args[args.index("--body-file") + 1])
    assert body_path.is_file() and body_path.is_relative_to(project / ".git")


def test_given_project_has_its_own_store_when_registry_names_another_then_its_own_store_is_used(
    recovery_project, tmp_path, monkeypatch
):
    project, previous, current = recovery_project
    (project / ".beads").mkdir()
    store = project.parent / "workspace-store"
    store.mkdir()
    _registry(tmp_path, monkeypatch, {"beads_store": store.name, "beads_store_prefix": "DG"})
    monkeypatch.setattr(session_migrate, "_bd", lambda repo, *args: subprocess.CompletedProcess(args, 0, "[]", ""))
    calls = []

    code, _ = _run(project, current, inject=_bd_new_tracker(calls))

    assert code == copier_update.EX_PARTIAL_MUTATION
    ((command, _body),) = calls
    assert command[command.index("--repo") + 1] == str(project)
    assert "--store" not in command


@pytest.mark.skipif(sys.platform == "win32", reason="the fixture hook is a POSIX shell script")
def test_given_failing_pre_commit_hook_when_entry_runs_then_update_is_anchored_cleaned_and_rerunnable(
    recovery_project, tmp_path, capsys
):
    project, previous, current = recovery_project
    (project / "message.txt").write_text("original\n")
    _git(project, "commit", "-qam", "Use template content before update")
    _git(project, "push", "-q", "origin", "main")
    hooks_dir = tmp_path / "failing-hooks"
    hooks_dir.mkdir()
    hook = hooks_dir / "pre-commit"
    hook.write_text(
        '#!/bin/sh\necho "hook stdout: missing dev tool"\necho "hook stderr: install deps first" >&2\nexit 1\n'
    )
    hook.chmod(0o755)
    _git(project, "config", "core.hooksPath", str(hooks_dir))
    issue = Mock(return_value="issue-commit-1")

    code, _ = _run(project, current, mode="commit-fail", file_issue=issue)

    assert code == copier_update.EX_PARTIAL_MUTATION
    _assert_removed(project)
    (anchor,) = _anchors(project)
    assert _git(project, "show", f"{anchor}:message.txt").stdout == "template update\n"
    assert _git(project, "show", f"{anchor}:other.txt").stdout == "updated\n"
    assert _git(project, "show", f"{anchor}:new.txt").stdout == "untracked content\n"
    tree = _git(project, "ls-tree", "-r", "--name-only", anchor).stdout.splitlines()
    assert "removed.txt" not in tree
    issue.assert_called_once()
    call_args, call_kwargs = issue.call_args
    assert call_args[:4] == (project, anchor, [], f"{previous}..{current}")
    assert "hook stdout: missing dev tool" in call_args[4]
    assert "hook stderr: install deps first" in call_args[4]
    assert call_kwargs == {"failure_label": "Commit failure output:"}
    output = capsys.readouterr().out
    assert f"COMMIT FAILED — saved in backup anchor {anchor}" in output
    assert "hook stdout: missing dev tool" in output
    assert "hook stderr: install deps first" in output
    assert "Backup failed template update" not in _git(project, "log", "--format=%s", "origin/main").stdout

    hook.write_text("#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    code_retry, _ = _run(project, current, mode="commit-fail", file_issue=Mock())
    assert code_retry == 0
    _assert_removed(project)
    assert "LEFTOVER KEPT" not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="the fixture hook is a POSIX shell script")
def test_given_anchor_failure_on_commit_hook_error_when_entry_runs_then_worktree_is_retained(
    recovery_project, tmp_path, capsys
):
    project, _, current = recovery_project
    (project / "message.txt").write_text("original\n")
    _git(project, "commit", "-qam", "Use template content before update")
    _git(project, "push", "-q", "origin", "main")
    hooks_dir = tmp_path / "failing-hooks-2"
    hooks_dir.mkdir()
    hook = hooks_dir / "pre-commit"
    hook.write_text('#!/bin/sh\necho "hook rejected" >&2\nexit 1\n')
    hook.chmod(0o755)
    _git(project, "config", "core.hooksPath", str(hooks_dir))

    with patch.object(copier_update, "_anchor_failed_update", side_effect=RuntimeError("disk full")):
        code, observed = _run(project, current, mode="commit-fail", file_issue=Mock())

    assert code == copier_update.EX_PARTIAL_MUTATION
    wt = observed["worktree"]
    assert wt.is_dir()
    assert (wt / "message.txt").read_text() == "template update\n"
    assert "RECOVERY FAILED" in capsys.readouterr().out


def test_given_backup_anchor_commit_on_head_when_pushing_then_refuses_to_push_to_main(recovery_project):
    project, _, current = recovery_project
    (project / "message.txt").write_text("original\n")
    _git(project, "commit", "-qam", "Use template content before update")
    _git(project, "push", "-q", "origin", "main")
    real_run = subprocess.run

    def fake_run(command, **kwargs):
        if command[0] == "test-copier":
            wt = Path(kwargs["cwd"])
            (wt / "message.txt").write_text("template update\n")
            (wt / "other.txt").write_text("updated\n")
            _git(wt, "rm", "removed.txt")
            answers = yaml.safe_load((wt / ".copier-answers.yml").read_text())
            answers["_commit"] = current
            (wt / ".copier-answers.yml").write_text(yaml.safe_dump(answers))
            return subprocess.CompletedProcess(command, 0, "", "")
        if "commit" in command and "-m" in command:
            idx = command.index("-m")
            rewritten = [*command[: idx + 1], "Backup failed template update"]
            return real_run(rewritten, **kwargs)
        return real_run(command, **kwargs)

    wt = project / ".worktrees" / "copier-update"
    _git(project, "worktree", "add", "-q", str(wt), "-b", "copier-update-tmp", "origin/main")
    try:
        with patch.object(copier_update.subprocess, "run", side_effect=fake_run):
            status, detail = copier_update._do_update_in_worktree(
                wt, project, "test-copier", push=True, resolved_source=str(project.parent.parent / "project-template")
            )
    finally:
        copier_update._cleanup_worktree(project, wt, "copier-update-tmp")

    assert status == "pushfail"
    assert "Refusing to push a backup anchor commit to main" in str(detail)
    assert "Backup failed template update" not in _git(project, "log", "--format=%s", "origin/main").stdout


def test_given_the_temp_worktree_removal_fails_when_an_update_lands_then_the_run_fails_naming_the_path(
    recovery_project, capsys
):
    project, _, current = recovery_project
    (project / "message.txt").write_text("original\n")
    _git(project, "commit", "-qam", "Use template content before update")
    _git(project, "push", "-q", "origin", "main")

    def refuse_removal(command, observed):
        if command[3:5] == ["worktree", "remove"]:
            return subprocess.CompletedProcess(command, 1, b"", b"error: removal refused")
        return None

    code, _ = _run(project, current, mode="commit-fail", inject=refuse_removal)

    assert code == copier_update.EX_PARTIAL_MUTATION
    wt = project / ".worktrees" / "copier-update"
    assert wt.is_dir()
    output = capsys.readouterr().out
    assert "RECOVERY FAILED" in output
    assert f"{wt}: worktree or branch cleanup failed" in output


class _FakeTracker:
    """An in-memory Beads store for the template and the ``bd-new`` calls made against it."""

    def __init__(self):
        self.issues = []
        self.created = []
        self.comments = []

    def bd(self, store, *args):
        if args[:2] == ("list", "--all"):
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(self.issues), stderr="")
        if len(args) == 3 and args[0] == "comments" and args[2] == "--json":
            rows = [{"text": body} for issue_id, body in self.comments if issue_id == args[1]]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(rows), stderr="")
        assert args[:2] == ("comments", "add")
        body = Path(args[4]).read_text(encoding="utf-8") if len(args) > 4 else ""
        self.comments.append((args[2], body))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def bd_new(self, command):
        def flag(name):
            return command[command.index(name) + 1] if name in command else None

        issue = f"T-{len(self.issues) + 1}"
        self.issues.append({"id": issue, "title": flag("--title"), "status": "open"})
        self.created.append(
            {"id": issue, "type": flag("--type"), "parent": flag("--parent"), "assignee": flag("--assignee")}
        )
        return subprocess.CompletedProcess(command, 0, stdout=issue + "\n", stderr="")


@pytest.fixture
def template_store(tmp_path, monkeypatch):
    template = tmp_path / "projects" / "project-template"
    (template / ".beads").mkdir(parents=True)
    tracker = _FakeTracker()
    real_run = subprocess.run

    def run(command, **kwargs):
        if Path(command[0]).name == "bd-new":
            return tracker.bd_new(command)
        return real_run(command, **kwargs)

    monkeypatch.setattr(copier_recovery.subprocess, "run", run)
    monkeypatch.setattr(session_migrate, "_bd", tracker.bd)
    return tmp_path / "projects", tracker


def _consumer(projects, name, template="project-template"):
    consumer = projects / name
    consumer.mkdir()
    (consumer / ".copier-answers.yml").write_text(f"_src_path: {template}\n_commit: v1\n")
    return consumer


def test_given_two_repos_failing_on_one_template_commit_when_filed_then_they_share_one_epic(template_store):
    projects, tracker = template_store
    commit = "a" * 40
    for name in ("alpha", "beta"):
        consumer = _consumer(projects, name)
        copier_recovery._file_recovery_issue(consumer, f"refs/backup/d/copier-update/{name}", [], f"v1..{commit}")

    epics = [row for row in tracker.created if row["type"] == "epic"]
    children = [row for row in tracker.created if row["type"] == "bug"]
    assert len(epics) == 1
    assert [row["parent"] for row in children] == [epics[0]["id"]] * 2
    assert any(f"[copier-update-epic:{commit[:12]}]" in row["title"] for row in tracker.issues)


def test_given_a_new_template_commit_when_a_repo_fails_then_it_gets_its_own_epic(template_store):
    projects, tracker = template_store
    consumer = _consumer(projects, "alpha")
    for commit in ("a" * 40, "b" * 40):
        copier_recovery._file_recovery_issue(consumer, "refs/backup/d/copier-update/alpha", [], f"v1..{commit}")

    assert len([row for row in tracker.created if row["type"] == "epic"]) == 2


def test_given_a_repo_already_has_an_open_child_when_it_fails_again_then_the_child_gets_a_comment(template_store):
    projects, tracker = template_store
    consumer = _consumer(projects, "alpha")
    for _ in range(2):
        copier_recovery._file_recovery_issue(consumer, "refs/backup/d/copier-update/alpha", [], f"v1..{'a' * 40}")

    assert len([row for row in tracker.created if row["type"] == "bug"]) == 1
    assert len(tracker.comments) == 1


def test_given_routing_names_an_owner_when_a_child_is_filed_then_it_is_assigned_to_that_session(
    template_store, monkeypatch
):
    projects, tracker = template_store
    monkeypatch.setattr(copier_recovery, "_routed_owner", lambda repo_name: f"{repo_name}-owner")
    consumer = _consumer(projects, "alpha")
    copier_recovery._file_recovery_issue(consumer, "refs/backup/d/copier-update/alpha", [], f"v1..{'a' * 40}")

    (child,) = [row for row in tracker.created if row["type"] == "bug"]
    assert child["assignee"] == "alpha-owner"


def test_given_routing_names_nobody_when_a_child_is_filed_then_no_assignee_is_forced(template_store):
    projects, tracker = template_store
    consumer = _consumer(projects, "alpha")
    copier_recovery._file_recovery_issue(consumer, "refs/backup/d/copier-update/alpha", [], f"v1..{'a' * 40}")

    (child,) = [row for row in tracker.created if row["type"] == "bug"]
    assert child["assignee"] is None


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (0, "route-to: repo-owner@host-1\n  (ai-heartbeat: ok)\n", "repo-owner"),
        (3, "own-it\n", None),
        (2, "", None),
    ],
)
def test_given_fleet_liveness_output_when_routing_a_repo_then_the_owning_session_is_read(
    monkeypatch, returncode, stdout, expected
):
    monkeypatch.setattr(copier_recovery, "_routed_owner", _REAL_ROUTED_OWNER)
    seen = []

    def run(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(copier_recovery.subprocess, "run", run)

    assert copier_recovery._routed_owner("knowledge-curation") == expected
    assert seen == [["fleet-liveness", "route", "--repo", "knowledge-curation"]]
