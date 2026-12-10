"""Tests for ai_cli.workspace — workspace file parser and ws_pull."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli.workspace import _parse_workspace_folders, _pull_rebase, _run, _upstream_drift, ws_pull

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_workspace(tmp_path: Path, folders: list[Path]) -> Path:
    ws_file = tmp_path / "test.code-workspace"
    ws_file.write_text(json.dumps({"folders": [{"path": str(f)} for f in folders]}))
    return ws_file


def _git_run_factory(
    *,
    is_repo: bool = True,
    main_dirty: bool = False,
    worktree_output: str = "",
    pull_output: str = "Already up to date.",
):
    """Return a side_effect function that simulates git subprocesses."""

    def _run(cmd: list[str]) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "rev-parse" in joined:
            return (0, ".git\n", "") if is_repo else (128, "", "not a git repo")
        if "status" in joined and "--porcelain" in joined:
            return (0, "M file.py\n", "") if main_dirty else (0, "", "")
        if "worktree" in joined and "list" in joined:
            return (0, worktree_output, "")
        if "pull" in joined:
            return (0, pull_output, "")
        if "stash" in joined:
            return (0, "", "")
        return (0, "", "")

    return _run


def _worktree_porcelain(main_path: Path, linked: list[tuple[Path, str]]) -> str:
    """Build a git worktree list --porcelain string."""
    blocks = [f"worktree {main_path}\nHEAD abc123\nbranch refs/heads/main"]
    for wt_path, branch in linked:
        blocks.append(f"worktree {wt_path}\nHEAD def456\nbranch refs/heads/{branch}")
    return "\n\n".join(blocks) + "\n\n"


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=False)


# ---------------------------------------------------------------------------
# _parse_workspace_folders
# ---------------------------------------------------------------------------


def test_given_workspace_files_when_parsed_then_folders_resolve_through_comments_and_trailing_commas(tmp_path):
    """VS Code workspace files are a JSON5 subset: comments and trailing commas must parse."""
    p1, p2 = tmp_path / "proj1", tmp_path / "proj2"
    j1, j2 = json.dumps(str(p1)), json.dumps(str(p2))
    rows = [
        (json.dumps({"folders": [{"path": str(p1)}, {"path": str(p2)}]}), [p1, p2]),
        (f'// workspace comment\n{{"folders": [{{"path": {j1}}}]}}', [p1]),
        (f'{{"folders": [{{"path": {j1}}},]}}', [p1]),
        (
            f'// My workspace\n{{\n "folders": [\n  {{"path": {j1}}}, // first\n  {{"path": {j2}}}, // second\n ],\n}}',
            [p1, p2],
        ),
        ('{"folders": []}', []),
        ('{"folders": [{"path": "subdir"}]}', [tmp_path / "subdir"]),
    ]
    ws = tmp_path / "test.code-workspace"
    wrong = []
    for content, expected in rows:
        ws.write_text(content)
        got = _parse_workspace_folders(ws)
        if got != [p.resolve() for p in expected]:
            wrong.append((content, got))
    assert wrong == []
    with pytest.raises(FileNotFoundError, match="not found"):
        _parse_workspace_folders(tmp_path / "missing.code-workspace")


# ---------------------------------------------------------------------------
# ws_pull
# ---------------------------------------------------------------------------


class TestWsPull:
    def test_given_a_clean_main_tree_and_worktree_when_pulling_then_both_are_pulled_and_counted(self, tmp_path, capsys):
        repo = tmp_path / "myrepo"
        repo.mkdir()
        wt = tmp_path / "wt1"
        wt.mkdir()
        ws = _make_workspace(tmp_path, [repo])
        run = _git_run_factory(worktree_output=_worktree_porcelain(repo, [(wt, "wt-branch")]))

        with patch("ai_cli.workspace._run", side_effect=run) as mock_run:
            result = ws_pull(ws)

        assert result == 0
        pulled = [c.args[0][2] for c in mock_run.call_args_list if "pull" in c.args[0]]
        assert pulled == [str(repo), str(wt)]
        out = capsys.readouterr().out
        assert "2 pulled" in out
        assert "0 stashed" in out
        assert "0 skipped" in out

    def test_given_a_dirty_main_tree_when_pulling_then_it_is_stashed_pulled_and_popped_in_order(self, tmp_path, capsys):
        repo = tmp_path / "myrepo"
        repo.mkdir()
        ws = _make_workspace(tmp_path, [repo])

        call_log: list[str] = []

        def run(cmd: list[str]) -> tuple[int, str, str]:
            joined = " ".join(cmd)
            if "rev-parse" in joined:
                return (0, ".git\n", "")
            if "status" in joined and "--porcelain" in joined:
                return (0, "M file.py\n", "")
            if "worktree" in joined:
                return (0, _worktree_porcelain(repo, []), "")
            if "stash" in joined and "push" in joined:
                call_log.append("stash_push")
                return (0, "", "")
            if "pull" in joined:
                call_log.append("pull")
                return (0, "", "")
            if "stash" in joined and "pop" in joined:
                call_log.append("stash_pop")
                return (0, "", "")
            return (0, "", "")

        with patch("ai_cli.workspace._run", side_effect=run):
            ws_pull(ws)

        assert call_log == ["stash_push", "pull", "stash_pop"]
        assert "stashed+pulled" in capsys.readouterr().out

    def test_dirty_worktree_skipped_and_logged(self, tmp_path, capsys):
        repo = tmp_path / "myrepo"
        repo.mkdir()
        wt = tmp_path / "wt1"
        wt.mkdir()
        ws = _make_workspace(tmp_path, [repo])
        wt_output = _worktree_porcelain(repo, [(wt, "wt-branch")])

        def run(cmd: list[str]) -> tuple[int, str, str]:
            joined = " ".join(cmd)
            if "rev-parse" in joined:
                return (0, ".git\n", "")
            if "status" in joined and "--porcelain" in joined:
                # main is clean, worktree is dirty — distinguish by path
                if str(wt) in joined:
                    return (0, "M file.py\n", "")
                return (0, "", "")
            if "worktree" in joined and "list" in joined:
                return (0, wt_output, "")
            if "pull" in joined:
                return (0, "", "")
            return (0, "", "")

        with patch("ai_cli.workspace._run", side_effect=run) as mock_run:
            ws_pull(ws)

        out = capsys.readouterr().out
        assert "dirty, skipped" in out
        # Worktree should NOT be pulled
        pull_cmds = [c for c in mock_run.call_args_list if "pull" in c.args[0]]
        assert not any(str(wt) in str(c.args[0]) for c in pull_cmds)

    def test_given_a_missing_or_non_git_folder_when_pulling_then_it_is_skipped_and_only_non_git_is_named(
        self, tmp_path, capsys
    ):
        missing = tmp_path / "ghost"
        notgit = tmp_path / "notgit"
        notgit.mkdir()
        rows = [(missing, False, ""), (notgit, True, "not a git repo")]
        wrong = []
        for folder, probed, message in rows:
            with patch("ai_cli.workspace._run", side_effect=_git_run_factory(is_repo=False)) as mock_run:
                result = ws_pull(_make_workspace(tmp_path, [folder]))
            out = capsys.readouterr().out
            pulled = [c for c in mock_run.call_args_list if "pull" in c.args[0]]
            if result != 0 or mock_run.called is not probed or pulled or message not in out:
                wrong.append((folder.name, result, mock_run.call_args_list, out))
        assert wrong == []

    def test_given_clean_or_dirty_trees_when_dry_run_then_nothing_is_pulled_or_stashed(self, tmp_path):
        repo = tmp_path / "myrepo"
        repo.mkdir()
        wt = tmp_path / "wt1"
        wt.mkdir()
        ws = _make_workspace(tmp_path, [repo])
        mutating = []
        for dirty in (False, True):
            run = _git_run_factory(main_dirty=dirty, worktree_output=_worktree_porcelain(repo, [(wt, "wt-branch")]))
            with patch("ai_cli.workspace._run", side_effect=run) as mock_run:
                ws_pull(ws, dry_run=True)
            mutating += [c.args[0] for c in mock_run.call_args_list if "pull" in c.args[0] or "stash" in c.args[0]]
        assert mutating == []

    def test_clean_worktree_when_pull_rebase_conflicts_then_aborts_and_reports_failure(self, tmp_path, capsys):
        remote = tmp_path / "remote"
        remote.mkdir()
        assert _git(remote, "init", "-q", "-b", "main").returncode == 0
        assert _git(remote, "config", "user.email", "test@example.com").returncode == 0
        assert _git(remote, "config", "user.name", "Test User").returncode == 0
        (remote / "conflict.txt").write_text("base\n")
        assert _git(remote, "add", "conflict.txt").returncode == 0
        assert _git(remote, "commit", "-q", "-m", "initial").returncode == 0

        repo = tmp_path / "repo"
        assert subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=False).returncode == 0
        assert _git(repo, "config", "user.email", "test@example.com").returncode == 0
        assert _git(repo, "config", "user.name", "Test User").returncode == 0
        wt = tmp_path / "worktree"
        assert _git(repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt)).returncode == 0
        assert _git(repo, "branch", "--set-upstream-to=origin/main", "wt-branch").returncode == 0

        (wt / "conflict.txt").write_text("local change\n")
        assert _git(wt, "commit", "-q", "-am", "local change").returncode == 0
        original_commit = _git(wt, "rev-parse", "HEAD").stdout.strip()

        (remote / "conflict.txt").write_text("remote change\n")
        assert _git(remote, "commit", "-q", "-am", "remote change").returncode == 0

        result = ws_pull(_make_workspace(tmp_path, [repo]))

        out = capsys.readouterr().out
        assert result == 1
        assert "worktree  (pull --rebase failed, rebase aborted" in out
        assert "Done: 1 pulled" in out
        assert " +  worktree" not in out
        assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "wt-branch"
        assert _git(wt, "rev-parse", "HEAD").stdout.strip() == original_commit
        assert _git(wt, "status", "--porcelain").stdout == ""
        assert not Path(_git(wt, "rev-parse", "--git-path", "rebase-merge").stdout.strip()).exists()
        assert "<<<<<<<" not in (wt / "conflict.txt").read_text()


# ---------------------------------------------------------------------------
# _upstream_drift
# ---------------------------------------------------------------------------


def test_given_branch_upstream_and_expected_upstream_when_checking_drift_then_only_real_drift_warns(tmp_path):
    """Only a canonical wt-* branch can drift, and only from an expectation that resolves.

    A worktree tracking a non-main integration branch is NOT drift: hardcoding
    ``origin/main`` as the expectation made this the reported-drift case in exactly
    the repositories the fix targets, and in those repos origin/main is itself the
    drifted state. An unresolvable expectation must not be reported as drift.
    """
    no_upstream = (128, "", "fatal: no upstream configured for branch 'wt-session-1'")
    rows = [
        # HEAD answer, upstream answer, expected upstream, fragments of the warning (None = no warning)
        ((0, "main\n", ""), (0, "", ""), "origin/main", None),
        ((128, "", "fatal: not a git repository"), (0, "", ""), "origin/main", None),
        ((0, "wt-session-1\n", ""), no_upstream, "origin/main", ["no upstream"]),
        ((0, "wt-session-1\n", ""), (0, "origin/wt-session-1\n", ""), "origin/main", ["origin/wt-session-1"]),
        ((0, "wt-session-1\n", ""), (0, "origin/workspace\n", ""), "origin/workspace", None),
        ((0, "wt-session-1\n", ""), (0, "origin/main\n", ""), "origin/workspace", ["origin/main", "origin/workspace"]),
        ((0, "wt-session-1\n", ""), (0, "origin/anything\n", ""), None, None),
        ((0, "wt-session-1\n", ""), (0, "origin/main\n", ""), "origin/main", None),
    ]
    wrong = []
    for head, upstream, expected, fragments in rows:

        def run(cmd, head=head, upstream=upstream):
            joined = " ".join(cmd)
            if "@{u}" in joined:
                return upstream
            if "--abbrev-ref" in joined and "HEAD" in joined:
                return head
            return (0, "", "")

        with (
            patch("ai_cli.workspace._run", side_effect=run),
            patch("ai_cli.workspace._expected_upstream", return_value=expected),
        ):
            result = _upstream_drift(tmp_path)
        ok = result is None if fragments is None else result is not None and all(f in result for f in fragments)
        if not ok:
            wrong.append((head, upstream, expected, result))
    assert wrong == []


def test_given_a_drifted_or_tracking_worktree_when_pulling_then_only_drift_is_reported_and_the_pull_succeeds(
    tmp_path, capsys
):
    repo = tmp_path / "myrepo"
    repo.mkdir()
    wt = tmp_path / "wt1"
    wt.mkdir()
    ws = _make_workspace(tmp_path, [repo])
    wt_output = _worktree_porcelain(repo, [(wt, "wt-branch")])
    rows = [
        # the worktree's upstream answer, drift reported
        ((128, "", "fatal: no upstream configured for branch 'wt-branch'"), True),
        ((0, "origin/main\n", ""), False),
    ]
    wrong = []
    for upstream, reported in rows:

        def run(cmd, upstream=upstream):
            joined = " ".join(cmd)
            if "--abbrev-ref" in joined and "HEAD" in joined and str(wt) in joined:
                return (0, "wt-branch\n", "")
            if "@{u}" in joined and str(wt) in joined:
                return upstream
            if "rev-parse" in joined:
                return (0, ".git\n", "")
            if "worktree" in joined and "list" in joined:
                return (0, wt_output, "")
            return (0, "", "")

        with patch("ai_cli.workspace._run", side_effect=run):
            result = ws_pull(ws)
        out = capsys.readouterr().out
        # report-only, never fails the pull
        if result != 0 or ("(not tracking origin/main)" in out) is not reported:
            wrong.append((upstream, result, out))
    assert wrong == []


# ---------------------------------------------------------------------------
# credential-prompt containment
#
# git writes its credential prompt to /dev/tty, NOT to the subprocess's stdin or
# stdout, so the capture_output=True in workspace._run does not contain it. `ai ws`
# walks every folder in a .code-workspace unattended, so a remote git cannot
# authenticate to can only ever hang the whole walk on the first such repo -- the
# same defect PR #164 fixed for git_repair.
# ---------------------------------------------------------------------------


def _real_repo_with_remote(path: Path, url: str) -> Path:
    """A real git repo with one commit whose origin is ``url``."""
    path.mkdir(parents=True, exist_ok=True)

    def run(*args: str) -> None:
        subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True)

    run("init", "-b", "main")
    run("config", "user.email", "test@example.com")
    run("config", "user.name", "test")
    # Reset the helper list so the machine's own credential helper cannot answer
    # (or, on Windows, raise a GUI prompt) and mask the behaviour under test.
    run("config", "credential.helper", "")
    (path / "f.txt").write_text("x")
    run("add", "f.txt")
    run("commit", "-m", "seed")
    run("remote", "add", "origin", url)
    return path


@pytest.mark.timeout(180)
def test_pull_rebase_when_remote_demands_credentials_then_fails_without_prompting(
    tmp_path, remote_demanding_credentials
):
    """Drives the real `git` CLI against a real 401 remote, because the defect IS
    git's prompting behaviour -- a mocked _run would only assert what the mock said.
    Unattended, git must fail fast; prompting instead blocks `ai ws` forever.

    180s, not 60s: every step here is a real git subprocess, and measured on one host this
    test takes 15-48s alone and exceeded 60s inside a full parallel run -- the timeout was
    firing on host load rather than on the hang it exists to catch. The failure mode it
    guards against is an unbounded block, which a longer budget still catches."""
    repo = _real_repo_with_remote(tmp_path / "repo", remote_demanding_credentials)

    rc, output = _pull_rebase(repo)

    assert rc != 0
    assert "terminal prompts disabled" in output, output


def test_run_when_invoked_then_git_targeting_vars_cannot_redirect_the_repo(tmp_path, monkeypatch):
    """Every call here targets a repo via `git -C`, which GIT_DIR silently overrides.
    Routing through _git_env strips it, so an ambient GIT_DIR cannot retarget the walk."""
    repo = _real_repo_with_remote(tmp_path / "repo", "http://127.0.0.1:1/unused.git")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere" / ".git"))

    rc, stdout, _ = _run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"])

    assert rc == 0
    assert stdout.strip() == "main"
