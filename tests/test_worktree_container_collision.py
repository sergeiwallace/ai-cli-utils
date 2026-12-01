"""``.worktrees/<name>`` means two incompatible things, and used to delete work.

``ai c <name>`` treats ``.worktrees/<name>`` as that session's own git checkout.
Other tooling — anything that gives an agent its own worktree per task — uses the
same path as a *container*, spelled ``.worktrees/<name>/<task>/<leaf>``. A session
launched from a repository root therefore finds its container sitting exactly
where its own checkout must go, and the two readings of that path collide.

Two defects met there, and masked each other:

* the registration check was a **substring** test against
  ``git worktree list --porcelain``, and ``…/.worktrees/myrepo-tst-1`` is a substring
  of the line ``worktree …/.worktrees/myrepo-tst-1/agent-a`` — so a container with no
  checkout of its own reported as a registered worktree;
* the branch taken when that test failed used an unconditional
  ``shutil.rmtree`` — which, reached with a container in place, deleted every
  nested worktree and any commit in it that was never pushed.

The safe outcome was luck: the substring matched, so the deletion was never
reached. Fixing only the substring test would have armed the deletion. These
tests pin both halves against real repositories, because the whole defect lives
in what git actually prints.
"""

import subprocess
from pathlib import Path

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli.config import resolve_project_prefix
from ai_cli.session import build_session_name, create_worktree, registered_worktrees
from ai_cli.session_naming import naming_prefix, resolve_host_alias

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


def _git(*args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    """A clone of a bare remote, so ``origin/main`` exists.

    ``create_worktree`` refuses to base a session worktree on anything but a
    branch that exists on a remote, so a plain ``git init`` is not a repository
    it will accept.
    """
    remote = tmp_path / "origin.git"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)

    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    _git("config", "user.email", "t@example.com", cwd=seed)
    _git("config", "user.name", "T", cwd=seed)
    (seed / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myrepo"\n')
    (seed / "README.md").write_text("base\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "init", cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)

    checkout = tmp_path / "myproject"
    _git("clone", "-q", str(remote), str(checkout), cwd=tmp_path)
    _git("config", "user.email", "t@example.com", cwd=checkout)
    _git("config", "user.name", "T", cwd=checkout)
    return checkout


def _nested_worktree_with_unpushed_work(repo: Path, container: str, leaf: str) -> Path:
    """Register ``.worktrees/<container>/<leaf>`` and give it a commit only it has.

    The unpushed commit is what makes a deletion unrecoverable, so it is what the
    assertions look for: a directory that still exists but lost its history would
    pass a mere ``is_dir()`` check.
    """
    path = repo / ".worktrees" / container / leaf
    _git("worktree", "add", "-q", "--detach", str(path), cwd=repo)
    (path / "agent-work.md").write_text("work that only exists here\n")
    _git("add", "-A", cwd=path)
    _git("commit", "-q", "-m", "unpushed agent work", cwd=path)
    return path


def test_given_only_a_child_worktree_is_registered_when_the_parent_is_listed_then_the_parent_is_absent(repo):
    """The parent of a registered worktree must not itself read as registered.

    The discriminating probe: ``<parent>`` is a substring of the porcelain line for
    ``<parent>/<leaf>``, so a substring test answers "registered" for both paths
    and cannot tell them apart. An exact-line test answers for the leaf only. If
    the parent were genuinely registered this test would print it in the
    ``registered`` list and fail on the second assertion.
    """
    leaf = _nested_worktree_with_unpushed_work(repo, "myrepo-tst-1", "agent-a")
    container = repo / ".worktrees" / "myrepo-tst-1"

    registered = registered_worktrees(repo)

    assert leaf in registered, "the leaf worktree really is registered"
    assert container not in registered, f"the container is not a worktree, got {registered}"
    assert not (container / ".git").exists(), "the container has no checkout of its own"


def test_given_a_path_that_is_not_a_repository_when_worktrees_are_listed_then_none_are_reported(tmp_path):
    """A failed ``git worktree list`` reports nothing, rather than raising.

    The caller then falls through to the checkout guard, so "git could not answer"
    still cannot become "safe to delete". If this returned the porcelain output of
    some *other* repository — which is what happens when git resolves an unexpected
    directory — the list would be non-empty and this would fail.
    """
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()

    assert registered_worktrees(not_a_repo) == []


def test_given_an_unregistered_clone_in_the_session_slot_when_created_then_it_is_refused(repo, monkeypatch):
    """The slot itself being a checkout git does not know about must also refuse.

    Distinct from the nested case: here ``.git`` is directly in the slot, so the
    recursive scan never runs. A clone made by hand into that path is invisible to
    ``git worktree list`` and would otherwise be deleted outright.
    """
    monkeypatch.chdir(repo)
    slot = repo / ".worktrees" / "myrepo-tst-5"
    slot.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=slot)
    _git("config", "user.email", "t@example.com", cwd=slot)
    _git("config", "user.name", "T", cwd=slot)
    (slot / "notes.md").write_text("hand-made clone\n")
    _git("add", "-A", cwd=slot)
    _git("commit", "-q", "-m", "by hand", cwd=slot)

    with pytest.raises(RuntimeError, match="refusing to delete"):
        create_worktree("myrepo-tst-5")

    assert (slot / "notes.md").read_text() == "hand-made clone\n"
    assert (slot / ".git").is_dir()


def test_given_a_container_of_nested_worktrees_when_a_session_worktree_is_created_then_it_is_refused(repo, monkeypatch):
    """A container in the session's slot must stop the launch, not be deleted.

    Relocating a nested worktree moves a human's unpushed work, so it is a human
    decision; the only correct automatic behaviour is to refuse and say what
    collided.
    """
    monkeypatch.chdir(repo)
    leaf = _nested_worktree_with_unpushed_work(repo, "myrepo-tst-1", "agent-a")
    before = _git("rev-parse", "HEAD", cwd=leaf).stdout.strip()

    with pytest.raises(RuntimeError, match="refusing to delete"):
        create_worktree("myrepo-tst-1")

    assert leaf.is_dir(), "the nested worktree must survive"
    assert (leaf / "agent-work.md").read_text() == "work that only exists here\n"
    assert _git("rev-parse", "HEAD", cwd=leaf).stdout.strip() == before, "its unpushed commit must survive"


def test_given_a_container_of_nested_worktrees_when_a_session_worktree_is_created_then_the_error_names_the_collision(
    repo, monkeypatch
):
    """The refusal has to be actionable: which path, and what to do about it."""
    monkeypatch.chdir(repo)
    _nested_worktree_with_unpushed_work(repo, "myrepo-tst-1", "agent-a")

    with pytest.raises(RuntimeError) as caught:
        create_worktree("myrepo-tst-1")

    message = str(caught.value)
    assert str(repo / ".worktrees" / "myrepo-tst-1") in message
    assert str(repo / ".worktrees" / "myrepo-tst-1" / "agent-a") in message
    assert "git worktree move" in message


def test_given_a_directory_holding_an_unregistered_checkout_when_a_session_worktree_is_created_then_it_is_refused(
    repo, monkeypatch
):
    """Any git checkout under the slot blocks the deletion, registered or not.

    A clone that this repository knows nothing about — a vendored dependency, a
    checkout someone made by hand — is not in ``git worktree list`` at all, so the
    registration check cannot see it. It still holds commits, so it still must not
    be deleted.
    """
    monkeypatch.chdir(repo)
    container = repo / ".worktrees" / "myrepo-tst-2"
    inner = container / "unrelated-clone"
    inner.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=inner)
    _git("config", "user.email", "t@example.com", cwd=inner)
    _git("config", "user.name", "T", cwd=inner)
    (inner / "notes.md").write_text("independent history\n")
    _git("add", "-A", cwd=inner)
    _git("commit", "-q", "-m", "independent", cwd=inner)

    with pytest.raises(RuntimeError, match="refusing to delete"):
        create_worktree("myrepo-tst-2")

    assert (inner / ".git").is_dir(), "the unrelated repository must survive"
    assert (inner / "notes.md").read_text() == "independent history\n"


def test_given_an_unregistered_directory_when_a_session_worktree_is_created_then_it_is_recovered(repo, monkeypatch):
    """A non-empty non-checkout slot is preserved before its worktree is recreated."""
    monkeypatch.chdir(repo)
    stale = repo / ".worktrees" / "myrepo-tst-3"
    stale.mkdir(parents=True)
    (stale / "leftover.txt").write_text("debris from an interrupted run\n")

    created = create_worktree("myrepo-tst-3")

    recovered = next(stale.parent.glob("myrepo-tst-3-orphaned-*"))
    assert created == stale
    assert (recovered / "leftover.txt").read_text() == "debris from an interrupted run\n"


def test_given_an_empty_unregistered_directory_when_a_session_worktree_is_created_then_it_is_reused(repo, monkeypatch):
    """An empty slot must launch, because ``git worktree add`` accepts one.

    Windows leaves this state behind routinely: ``git worktree remove`` drops the
    registration before it verifies the directory is gone, so a file held open by
    a live process leaves the slot present and deregistered. Refusing it stops the
    launch over a directory git itself would have written into, and the refusal has
    nothing to protect — an empty directory holds no work.

    The checkout assertions are what separate this from a shallow fix that merely
    swallows the refusal and returns the path: an empty directory would still be
    empty.
    """
    monkeypatch.chdir(repo)
    slot = repo / ".worktrees" / "myrepo-tst-empty-1"
    slot.mkdir(parents=True)

    created = create_worktree("myrepo-tst-empty-1")

    assert created == slot
    assert slot in registered_worktrees(repo), "the slot must end up a real registered worktree"
    assert (slot / "README.md").read_text() == "base\n", "a real checkout must have landed in it"
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=slot).stdout.strip() == "wt-myrepo-tst-empty-1"


def test_given_a_slot_holding_only_a_dotfile_when_a_session_worktree_is_created_then_it_is_recovered(repo, monkeypatch):
    """Emptiness is every entry, not every visible entry.

    ``git worktree add`` counts a dotfile as occupied, so preserve the content
    outside the slot before asking git to create the worktree.
    """
    monkeypatch.chdir(repo)
    slot = repo / ".worktrees" / "myrepo-tst-dotfile-1"
    slot.mkdir(parents=True)
    (slot / ".leftover").write_text("hidden debris\n")

    created = create_worktree("myrepo-tst-dotfile-1")

    recovered = next(slot.parent.glob("myrepo-tst-dotfile-1-orphaned-*"))
    assert created == slot
    assert (recovered / ".leftover").read_text() == "hidden debris\n"


def test_given_a_slot_holding_only_an_empty_subdirectory_when_a_session_worktree_is_created_then_it_is_recovered(
    repo, monkeypatch
):
    """git's emptiness test is one level deep, and this one must agree with it.

    A recursive reading would call this slot empty; ``git worktree add`` does not,
    so recover the occupied slot before letting git create the checkout.
    """
    monkeypatch.chdir(repo)
    slot = repo / ".worktrees" / "myrepo-tst-subdir-1"
    nested = slot / "nested"
    nested.mkdir(parents=True)

    created = create_worktree("myrepo-tst-subdir-1")

    recovered = next(slot.parent.glob("myrepo-tst-subdir-1-orphaned-*"))
    assert created == slot
    assert (recovered / "nested").is_dir(), "the nested directory must be preserved"


@pytest.fixture
def uppercase_repo_prefix(repo, monkeypatch):
    """Register an uppercase prefix through the repository's own metadata tier.

    The fleet registry refuses an uppercase repo alias; the per-machine tiers keep
    the looser task-prefix form, so this is where an uppercase prefix still comes from.
    """
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "APP"\n')
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: repo.parent)
    monkeypatch.setattr("ai_cli.config._get_project_registry_path", lambda: None)
    monkeypatch.setattr("ai_cli.config.load_config", dict)
    return "APP"


def test_given_an_uppercase_repo_prefix_and_lowercase_registered_worktree_when_created_then_it_is_reused(
    repo, monkeypatch, uppercase_repo_prefix, case_insensitive_filesystem
):
    """The production prefix-to-name chain reuses a case-alias worktree.

    The capability question is answered by the ``case_insensitive_filesystem``
    fixture, at setup. It used to be asked here, after ``create_worktree`` had
    already run a full checkout that a case-sensitive host then threw away
    (AI-CLI-bug-tests-skip-capability-probe-bfqy).
    """
    monkeypatch.chdir(repo)
    lower = create_worktree("app-tst-1")
    assert lower is not None
    requested = lower.parent / "APP-TST-1"
    assert requested.exists(), (
        "the fixture established this filesystem aliases case, so the uppercase "
        "spelling of a created worktree must resolve to it"
    )

    prefix = naming_prefix(resolve_project_prefix(repo), resolve_host_alias())
    _session_id, ai_name = build_session_name("c", prefix, "1", use_tmux=False)
    assert ai_name == "app-tst-1"

    reused = create_worktree(ai_name)

    assert reused == lower


def _unregistered_checkout(repo: Path, name: str) -> Path:
    slot = repo / ".worktrees" / name
    slot.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=slot)
    _git("config", "user.email", "t@example.com", cwd=slot)
    _git("config", "user.name", "T", cwd=slot)
    (slot / "README.md").write_text("base\n")
    _git("add", "-A", cwd=slot)
    _git("commit", "-q", "-m", "initial", cwd=slot)
    return slot


def test_given_unregistered_slot_with_uncommitted_work_when_created_then_it_is_refused_and_preserved(repo, monkeypatch):
    monkeypatch.chdir(repo)
    slot = _unregistered_checkout(repo, "myrepo-tst-uncommitted-1")
    marker = slot / "work.md"
    marker.write_text("uncommitted work\n")

    with pytest.raises(RuntimeError, match="refusing to delete"):
        create_worktree("myrepo-tst-uncommitted-1")

    assert marker.read_text() == "uncommitted work\n"
    assert _git("status", "--porcelain", cwd=slot).stdout == "?? work.md\n"


def test_given_unregistered_slot_with_an_unpushed_commit_when_created_then_it_is_refused_and_preserved(
    repo, monkeypatch
):
    monkeypatch.chdir(repo)
    slot = _unregistered_checkout(repo, "myrepo-tst-unpushed-1")
    (slot / "work.md").write_text("unpushed work\n")
    _git("add", "-A", cwd=slot)
    _git("commit", "-q", "-m", "unpushed work", cwd=slot)
    before = _git("rev-parse", "HEAD", cwd=slot).stdout.strip()

    with pytest.raises(RuntimeError, match="refusing to delete"):
        create_worktree("myrepo-tst-unpushed-1")

    assert _git("rev-parse", "HEAD", cwd=slot).stdout.strip() == before
    assert _git("remote", cwd=slot).stdout == ""


def test_given_unregistered_slot_with_commit_outside_integration_when_created_then_it_is_refused_and_preserved(
    repo, monkeypatch
):
    monkeypatch.chdir(repo)
    slot = repo / ".worktrees" / "myrepo-tst-off-main-1"
    _git("clone", "-q", str(repo / ".git"), str(slot), cwd=repo)
    _git("config", "user.email", "t@example.com", cwd=slot)
    _git("config", "user.name", "T", cwd=slot)
    (slot / "work.md").write_text("off integration\n")
    _git("add", "-A", cwd=slot)
    _git("commit", "-q", "-m", "off integration", cwd=slot)
    before = _git("rev-parse", "HEAD", cwd=slot).stdout.strip()

    with pytest.raises(RuntimeError, match="refusing to delete"):
        create_worktree("myrepo-tst-off-main-1")

    assert _git("rev-parse", "HEAD", cwd=slot).stdout.strip() == before
    assert _git("merge-base", "--is-ancestor", "HEAD", "origin/main", cwd=slot, check=False).returncode == 1


def test_given_a_registered_session_worktree_when_created_again_then_it_is_returned_untouched(repo, monkeypatch):
    """Control for the exact-match path: a real worktree is still reused as-is."""
    monkeypatch.chdir(repo)
    first = create_worktree("myrepo-tst-4")
    assert first is not None
    sentinel = first / "in-progress.txt"
    sentinel.write_text("uncommitted\n")

    again = create_worktree("myrepo-tst-4")

    assert again == first
    assert sentinel.read_text() == "uncommitted\n"


def test_given_a_session_slot_whose_git_registration_is_gone_when_created_then_it_is_moved_aside_and_relaunched(
    repo, monkeypatch
):
    """A slot whose ``.git`` file names a deleted admin directory must not stop the launch.

    Windows reaches this state: when a slot's two linkage records spell its path
    differently, ``git worktree list`` reports it prunable and a prune removes its
    ``.git/worktrees/<slot>`` directory. ``git worktree repair`` then answers
    "unable to locate repository", so nothing can relink it. Nothing in git refers
    to the slot any more, so moving it aside loses nothing: its commits are on its
    branch in the repository, and its uncommitted files move with it.
    """
    monkeypatch.chdir(repo)
    name = "myrepo-tst-dead-1"
    slot = create_worktree(name)
    assert slot is not None
    (slot / "draft.md").write_text("uncommitted work\n")
    admin = Path(_git("rev-parse", "--git-common-dir", cwd=repo).stdout.strip()).resolve() / "worktrees" / name
    assert admin.is_dir()
    for entry in sorted(admin.rglob("*"), reverse=True):
        entry.unlink() if entry.is_file() else entry.rmdir()
    admin.rmdir()
    assert _git("worktree", "repair", str(slot), cwd=repo, check=False).returncode != 0

    created = create_worktree(name)

    recovered = next(slot.parent.glob(f"{name}-orphaned-*"))
    assert created == slot
    assert slot in registered_worktrees(repo), "the slot must end up a real registered worktree"
    assert (slot / "README.md").read_text() == "base\n"
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=slot).stdout.strip() == f"wt-{name}"
    assert (recovered / "draft.md").read_text() == "uncommitted work\n", "uncommitted files move, never vanish"
