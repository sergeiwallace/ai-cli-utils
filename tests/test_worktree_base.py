"""A session worktree must be based on a remote-tracking ref, not on whatever HEAD holds.

``create_worktree`` attaches every worktree branch an upstream (AI-CLI-128) but used to
create the branch with no start-point, so git branched it from the main tree's current
HEAD. Base and upstream could then disagree: the new branch inherited commits that were
never pushed while claiming to track a remote branch.

Which branch is resolved is AI-CLI-193's concern (the repository's integration branch,
no longer always ``main``) and is covered in ``tests/test_worktree_upstream.py``. This
file pins the orthogonal property: whichever branch resolves, the base is its
*remote-tracking* ref, never the local tip.

Two consequences, both invisible at launch time:

* The branch is not review-clean. Promoting it opens a pull request containing unrelated
  commits — the exact scope leak per-session worktrees exist to prevent.
* ``git pull --rebase`` in the worktree tries to replay those inherited commits onto the
  upstream. An unreachable or unauthenticated remote masks this: the pull fails before
  the rebase, so the only symptom is a sync warning. Repair the remote without repairing
  the base and the warning is replaced by a surprising rebase.

See ``docs/bugs/worktree-base-not-origin-main.md``.
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli.session import create_worktree

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


def _git(*args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def _out(*args, cwd):
    return _git(*args, cwd=cwd).stdout.strip()


@pytest.fixture
def repo_on_workspace_branch(tmp_path):
    """A clone whose checked-out branch is NOT ``main`` and has diverged from it.

    Mirrors the reported layout: the main working tree sits on a long-running
    workspace branch carrying commits that never landed on ``main``, while
    ``origin/main`` has meanwhile moved on independently.
    """
    remote = tmp_path / "origin.git"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)

    repo = tmp_path / "myproject"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    _git("config", "user.email", "t@example.com", cwd=seed)
    _git("config", "user.name", "T", cwd=seed)
    (seed / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myrepo"\n')
    (seed / "README.md").write_text("base\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "shared base", cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)

    # Workspace branch forks from that base and gains its own commits.
    _git("checkout", "-q", "-b", "user/dev-workspace", cwd=seed)
    (seed / "workspace-notes.md").write_text("workspace only\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "workspace only commit", cwd=seed)
    _git("push", "-q", str(remote), "user/dev-workspace", cwd=seed)

    # main advances separately, so the two are genuinely divergent.
    _git("checkout", "-q", "main", cwd=seed)
    (seed / "shipped.md").write_text("landed on main\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "landed on main", cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)

    _git("clone", "-q", str(remote), str(repo), cwd=tmp_path)
    _git("config", "user.email", "t@example.com", cwd=repo)
    _git("config", "user.name", "T", cwd=repo)
    _git("checkout", "-q", "-b", "user/dev-workspace", "origin/user/dev-workspace", cwd=repo)
    return repo


def test_given_main_tree_on_workspace_branch_when_worktree_created_then_based_on_remote_tracking_ref(
    repo_on_workspace_branch, monkeypatch, tmp_path
):
    """The new branch must start at a REMOTE-TRACKING ref, never at the local tip.

    This is the property that survives AI-CLI-193, which changed *which* branch is
    resolved (the repository's integration branch, no longer always ``main``) but not
    this: a base of local ``HEAD`` picks up commits that exist only on this machine,
    so promoting the worktree would open a review full of unrelated commits.

    The fixture's checkout is deliberately AHEAD of its own remote-tracking ref, so
    basing on HEAD and basing on ``origin/<branch>`` give different answers and the
    assertion can fail.
    """
    repo = repo_on_workspace_branch
    monkeypatch.chdir(repo)
    assert _out("rev-parse", "--abbrev-ref", "HEAD", cwd=repo) == "user/dev-workspace"

    # Give the checkout a local-only commit, so HEAD != origin/user/dev-workspace.
    (repo / "unpushed.md").write_text("local only, never pushed\n")
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "unpushed local commit", cwd=repo)
    assert _out("rev-parse", "HEAD", cwd=repo) != _out("rev-parse", "origin/user/dev-workspace", cwd=repo)

    with patch("ai_cli.trust.ensure_workspace_trusted"):
        worktree = create_worktree("myrepo-tst-1")

    assert worktree is not None and worktree.is_dir()

    # Positive: the branch is exactly the remote-tracking ref of the integration branch.
    assert _out("rev-parse", "wt-myrepo-tst-1", cwd=repo) == _out("rev-parse", "origin/user/dev-workspace", cwd=repo)
    ahead = _out("rev-list", "--count", "origin/user/dev-workspace..wt-myrepo-tst-1", cwd=repo)
    assert ahead == "0", f"wt-myrepo-tst-1 must add no commits to its integration branch, but is {ahead} ahead"

    # Negative: the local-only commit did NOT leak in. A base of HEAD would have
    # brought this commit — and its file — along.
    subjects = _out("log", "--format=%s", "wt-myrepo-tst-1", cwd=repo).splitlines()
    assert "unpushed local commit" not in subjects, f"unpushed local history leaked in: {subjects}"
    assert not (worktree / "unpushed.md").exists(), "unpushed local file leaked into the worktree"

    # And the checked-out worktree really is at that base, not merely the ref.
    assert _out("rev-parse", "HEAD", cwd=worktree) == _out("rev-parse", "origin/user/dev-workspace", cwd=repo)

    # Upstream tracking (AI-CLI-128) still attaches, now to the integration branch
    # rather than to main (AI-CLI-193).
    upstream = _out("rev-parse", "--abbrev-ref", "--symbolic-full-name", "wt-myrepo-tst-1@{u}", cwd=repo)
    assert upstream == "origin/user/dev-workspace"


def test_given_main_tree_on_workspace_branch_when_worktree_created_then_that_branch_is_untouched(
    repo_on_workspace_branch, monkeypatch
):
    """Basing elsewhere must not move or rewrite the branch the main tree is on."""
    repo = repo_on_workspace_branch
    before = _out("rev-parse", "user/dev-workspace", cwd=repo)
    monkeypatch.chdir(repo)

    with patch("ai_cli.trust.ensure_workspace_trusted"):
        create_worktree("myrepo-tst-1")

    assert _out("rev-parse", "user/dev-workspace", cwd=repo) == before
    assert _out("rev-parse", "--abbrev-ref", "HEAD", cwd=repo) == "user/dev-workspace"


def test_given_no_origin_remote_when_worktree_created_then_raises_instead_of_basing_on_head(tmp_path, monkeypatch):
    """No remote at all is a hard failure, never a silent fallback to HEAD.

    Consistent with AI-CLI-128's upstream hard-fail: a worktree branch that cannot be
    anchored to any remote branch is worse than no worktree, because the drift only
    shows up at push or review time.
    """
    repo = tmp_path / "myproject"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("config", "user.email", "t@example.com", cwd=repo)
    _git("config", "user.name", "T", cwd=repo)
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myrepo"\n')
    (repo / "README.md").write_text("hi\n")
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "init", cwd=repo)
    monkeypatch.chdir(repo)

    with patch("ai_cli.trust.ensure_workspace_trusted"), pytest.raises(RuntimeError, match="no `origin` remote"):
        create_worktree("myrepo-tst-1")

    assert not (repo / ".worktrees" / "myrepo-tst-1").exists(), "no worktree may be left behind on an unresolvable base"


def test_given_existing_worktree_branch_when_worktree_recreated_then_its_history_is_preserved(
    repo_on_workspace_branch, monkeypatch
):
    """Re-creating a removed worktree directory must reuse the branch, not rebase it.

    The resume path checks out an existing ``wt-<name>``; forcing a start-point there
    would silently discard commits the previous session made.
    """
    repo = repo_on_workspace_branch
    monkeypatch.chdir(repo)

    with patch("ai_cli.trust.ensure_workspace_trusted"):
        worktree = create_worktree("myrepo-tst-1")

    assert worktree is not None
    (worktree / "session-work.md").write_text("work from the session\n")
    _git("add", "-A", cwd=worktree)
    _git("commit", "-q", "-m", "session work", cwd=worktree)
    session_tip = _out("rev-parse", "wt-myrepo-tst-1", cwd=repo)

    _git("worktree", "remove", "--force", str(worktree), cwd=repo)
    assert not worktree.exists()

    with patch("ai_cli.trust.ensure_workspace_trusted"):
        again = create_worktree("myrepo-tst-1")

    assert again is not None
    assert again == worktree
    assert _out("rev-parse", "wt-myrepo-tst-1", cwd=repo) == session_tip
    assert (Path(again) / "session-work.md").exists(), "the session's own commit must survive re-creation"
