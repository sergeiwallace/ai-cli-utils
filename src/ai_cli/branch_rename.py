"""Rename a local branch with a durable anchor at its tip first.

``git branch -m`` deletes the old ref and creates the new one. A rename interrupted
between the two, or refused by a ``reference-transaction`` hook that judges the
deletion of an unintegrated branch, must never leave the tip unreachable. So the tip
is first written to ``refs/preserved/migrate-session/<old branch>`` and only then is
the branch renamed. The anchor stays after a successful rename: it is what lets a
ref-deletion guard prove the old tip is contained, and it costs one small ref.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from .git_repair import _git_env

ANCHOR_NAMESPACE = "refs/preserved/migrate-session"


@dataclass
class BranchRename:
    """The outcome (or, under ``dry_run``, the plan) of one anchored rename."""

    old: str
    new: str
    anchor: str
    tip: str = ""
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        check=False,
    )


def _resolve(repo: Path, ref: str) -> str | None:
    res = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def anchor_ref(branch: str, namespace: str = ANCHOR_NAMESPACE) -> str:
    return f"{namespace}/{branch}"


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _branch_worktrees(repo: Path) -> dict[str, Path]:
    listed = _git(repo, "worktree", "list", "--porcelain")
    if listed.returncode != 0:
        return {}
    holders: dict[str, Path] = {}
    current: Path | None = None
    for line in (listed.stdout or "").splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree ") :].strip()).resolve()
        elif line.startswith("branch refs/heads/") and current is not None:
            holders[line[len("branch refs/heads/") :].strip()] = current
        elif not line.strip():
            current = None
    return holders


def _write_anchor(repo: Path, anchor: str, old: str, tip: str, existing: str | None) -> str | None:
    if existing is not None:
        return None
    written = _git(repo, "update-ref", "-m", f"migrate-session: anchor {old}", anchor, tip, "")
    if written.returncode != 0:
        return f"could not write anchor {anchor}: {(written.stderr or '').strip()}"
    return None


def _worktree_blocking_changes(worktree: Path, base_tip: str, target_tip: str) -> str | None:
    status = _git(worktree, "status", "--porcelain", "--untracked-files=no")
    if status.returncode != 0:
        return f"could not inspect git status: {(status.stderr or '').strip()}"
    if status.stdout.strip():
        return "has uncommitted changes"
    changed = _git(worktree, "diff", "--name-only", base_tip, target_tip)
    untracked = _git(worktree, "ls-files", "--others", "--exclude-standard")
    if changed.returncode == 0 and untracked.returncode == 0:
        collisions = sorted(set(changed.stdout.splitlines()) & set(untracked.stdout.splitlines()))
        if collisions:
            return f"has untracked files that collide with incoming commits ({', '.join(collisions)})"
    return None


def rename_branch_anchored(repo_root: Path, old: str, new: str, *, dry_run: bool = False) -> BranchRename:
    """Anchor ``old``'s tip under :data:`ANCHOR_NAMESPACE`, then ``git branch -m old new``.

    Never raises for a git refusal: the returned :class:`BranchRename` carries the
    reason in ``error``, quoting git's stderr. The rename is not attempted unless
    the anchor is in place, and an existing anchor pointing at a different commit
    is never overwritten (it preserves some earlier tip).
    """
    result = BranchRename(old=old, new=new, anchor=anchor_ref(old))
    tip = _resolve(repo_root, f"refs/heads/{old}")
    if tip is None:
        result.error = f"branch {old} does not exist"
        return result
    result.tip = tip
    if _resolve(repo_root, f"refs/heads/{new}") is not None:
        result.error = f"branch {new} already exists"
        return result
    existing = _resolve(repo_root, result.anchor)
    if existing is not None and existing != tip:
        result.error = f"anchor {result.anchor} already points at {existing}, not {old}'s tip {tip}"
        return result
    if dry_run:
        return result

    if existing is None:
        # The empty old value makes the write fail if the ref appeared meanwhile.
        written = _git(repo_root, "update-ref", "-m", f"migrate-session: anchor {old}", result.anchor, tip, "")
        if written.returncode != 0:
            result.error = f"could not write anchor {result.anchor}: {(written.stderr or '').strip()}"
            return result
    renamed = _git(repo_root, "branch", "-m", old, new)
    if renamed.returncode != 0:
        result.error = f"git branch -m {old} {new} was refused: {(renamed.stderr or '').strip()}"
    return result


def recover_branch_anchored(
    repo_root: Path,
    old: str,
    new: str,
    *,
    worktree: Path | None = None,
    releasing_worktree: Path | None = None,
    dry_run: bool = False,
) -> BranchRename:
    """Recover an interrupted branch rename where ``new`` may already exist.

    When ``new`` does not exist, delegates to :func:`rename_branch_anchored`. When both
    ``old`` and ``new`` exist, anchors ``old`` first and reconciles them only when one is
    an ancestor of the other without losing commits or clobbering uncommitted changes:

    - ``old`` is an ancestor of ``new``: keeps ``new`` and deletes ``old`` (switching
      ``worktree`` onto ``new`` if it is still on ``old``).
    - ``new`` is an ancestor of ``old``: moves ``old`` onto ``new`` via ``git branch -M``
      when ``new`` is not checked out, or fast-forwards ``worktree`` when it is cleanly on
      ``new``, then deletes ``old``.
    - diverged: refuses naming both tips so no commits can be lost.
    """
    old_tip = _resolve(repo_root, f"refs/heads/{old}")
    if old_tip is None:
        return BranchRename(old=old, new=new, anchor=anchor_ref(old), error=f"branch {old} does not exist")
    new_tip = _resolve(repo_root, f"refs/heads/{new}")
    if new_tip is None:
        return rename_branch_anchored(repo_root, old, new, dry_run=dry_run)

    result = BranchRename(old=old, new=new, anchor=anchor_ref(old), tip=old_tip)
    existing = _resolve(repo_root, result.anchor)
    if existing is not None and existing != old_tip:
        result.error = f"anchor {result.anchor} already points at {existing}, not {old}'s tip {old_tip}"
        return result

    old_in_new = old_tip == new_tip or _is_ancestor(repo_root, old_tip, new_tip)
    new_in_old = old_tip == new_tip or _is_ancestor(repo_root, new_tip, old_tip)
    if not old_in_new and not new_in_old:
        result.error = f"branches {old} ({old_tip}) and {new} ({new_tip}) have diverged; reconcile them before retrying"
        return result

    target_wt = worktree.resolve() if worktree is not None else None
    releasing = releasing_worktree.resolve() if releasing_worktree is not None else None
    holders = _branch_worktrees(repo_root)
    old_holder = holders.get(old)
    if old_holder is not None and old_holder == releasing:
        old_holder = None
    new_holder = holders.get(new)

    if old_holder is not None and old_holder != target_wt:
        result.error = f"branch {old} is checked out in {old_holder}; switch or remove that worktree first"
        return result

    if old_in_new:
        if old_holder is None:
            if dry_run:
                return result
            anchor_err = _write_anchor(repo_root, result.anchor, old, old_tip, existing)
            if anchor_err is not None:
                result.error = anchor_err
                return result
            deleted = _git(repo_root, "branch", "-D", old)
            if deleted.returncode != 0:
                result.error = f"git branch -D {old} was refused: {(deleted.stderr or '').strip()}"
            return result
        if new_holder is not None:
            result.error = f"branch {new} is checked out in {new_holder}; cannot switch {target_wt} from {old} to {new}"
            return result
        if old_tip == new_tip:
            if dry_run:
                return result
            anchor_err = _write_anchor(repo_root, result.anchor, old, old_tip, existing)
            if anchor_err is not None:
                result.error = anchor_err
                return result
            moved = _git(repo_root, "branch", "-M", old, new)
            if moved.returncode != 0:
                result.error = f"git branch -M {old} {new} was refused: {(moved.stderr or '').strip()}"
            return result
        assert target_wt is not None
        why = _worktree_blocking_changes(target_wt, old_tip, new_tip)
        if why is not None:
            result.error = f"worktree {target_wt} {why} on {old}; cannot switch to {new}"
            return result
        if dry_run:
            return result
        anchor_err = _write_anchor(repo_root, result.anchor, old, old_tip, existing)
        if anchor_err is not None:
            result.error = anchor_err
            return result
        switched = _git(target_wt, "checkout", new)
        if switched.returncode != 0:
            result.error = f"git checkout {new} in {target_wt} was refused: {(switched.stderr or '').strip()}"
            return result
        deleted = _git(repo_root, "branch", "-D", old)
        if deleted.returncode != 0:
            result.error = f"git branch -D {old} was refused: {(deleted.stderr or '').strip()}"
        return result

    if new_holder is None:
        if dry_run:
            return result
        anchor_err = _write_anchor(repo_root, result.anchor, old, old_tip, existing)
        if anchor_err is not None:
            result.error = anchor_err
            return result
        moved = _git(repo_root, "branch", "-M", old, new)
        if moved.returncode != 0:
            result.error = f"git branch -M {old} {new} was refused: {(moved.stderr or '').strip()}"
        return result

    if new_holder != target_wt or target_wt is None:
        result.error = f"branch {new} is checked out in {new_holder}; cannot advance it to {old}"
        return result

    why = _worktree_blocking_changes(target_wt, new_tip, old_tip)
    if why is not None:
        result.error = f"worktree {target_wt} {why} on {new}; cannot fast-forward to {old}"
        return result
    if dry_run:
        return result
    anchor_err = _write_anchor(repo_root, result.anchor, old, old_tip, existing)
    if anchor_err is not None:
        result.error = anchor_err
        return result
    ff = _git(target_wt, "merge", "--ff-only", old_tip)
    if ff.returncode != 0:
        result.error = f"git merge --ff-only {old} in {target_wt} was refused: {(ff.stderr or '').strip()}"
        return result
    deleted = _git(repo_root, "branch", "-D", old)
    if deleted.returncode != 0:
        result.error = f"git branch -D {old} was refused: {(deleted.stderr or '').strip()}"
    return result
