"""Verified local snapshots and issue filing for failed isolated template updates."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import config as _config
from .git_repair import _git_env

_RECOVERY_BODY_MAX_BYTES = 20 * 1024
_COMMENT_NOTE = (
    "Automated template-update conflict; backup ref and conflict details are in the backup ref named on the issue."
)
_RESTORE_NOTE = "Restore the backup in a separate worktree to resolve and validate the template update."
_STDERR_EDGE = 300


def _git(path: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        env=env if env is not None else _git_env(),
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        # External diagnostics can contain credentials in remote URLs.
        raise RuntimeError(f"backup anchor: git {args[0]} failed")
    return result.stdout.strip()


def _template_tip(source: str) -> tuple[str, str]:
    if Path(source).is_dir():
        commit = _git(Path(source), "rev-parse", "--verify", "HEAD^{commit}")
        short = _git(Path(source), "rev-parse", "--short", commit)
    else:
        try:
            result = subprocess.run(
                ["git", "ls-remote", source, "HEAD"],
                capture_output=True,
                text=True,
                env=_git_env(),
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("backup anchor: could not query template HEAD") from exc
        if result.returncode != 0 or not result.stdout.split():
            raise RuntimeError("backup anchor: could not resolve template HEAD")
        commit = result.stdout.split()[0]
        short = commit[:7]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) or not re.fullmatch(r"[0-9a-f]{4,64}", short):
        raise RuntimeError("backup anchor: invalid template commit")
    return commit, short


def _anchor_failed_update(wt_dir: Path, repo_name: str, source: str) -> tuple[str, str]:
    """Capture final worktree bytes without writing its index or changing its HEAD.

    A copied index retains staged additions, including tracked ignored files.
    ``add -A`` resolves unmerged stages only in that copy using the files on disk.
    An earlier snapshot at the same ref becomes a second parent, so repeated
    failures on the same day retain every snapshot. The ref update uses a CAS.
    """
    template_commit, short = _template_tip(source)
    date = datetime.now(UTC).strftime("%Y-%m-%d")
    ref = f"refs/backup/{date}/copier-update/{repo_name}-{short}"
    _git(wt_dir, "check-ref-format", ref)
    previous = _git(wt_dir, "for-each-ref", "--format=%(objectname)", ref)
    if previous:
        _git(wt_dir, "cat-file", "-e", f"{previous}^{{commit}}")
    head = _git(wt_dir, "rev-parse", "--verify", "HEAD")
    index_path = Path(_git(wt_dir, "rev-parse", "--git-path", "index"))
    if not index_path.is_absolute():
        index_path = wt_dir / index_path
    with tempfile.TemporaryDirectory(prefix="ai-copier-index-") as directory:
        index = Path(directory) / "index"
        shutil.copyfile(index_path, index)
        env = {**_git_env(), "GIT_INDEX_FILE": str(index)}
        _git(wt_dir, "add", "-A", env=env)
        tree = _git(wt_dir, "write-tree", env=env)
    parents = ["-p", head]
    if previous and previous != head:
        parents += ["-p", previous]
    commit = _git(wt_dir, "commit-tree", tree, *parents, "-m", "Backup failed template update")
    _git(wt_dir, "update-ref", ref, commit, previous or "")
    if _git(wt_dir, "rev-parse", "--verify", ref) != commit or _git(wt_dir, "rev-parse", f"{ref}^{{tree}}") != tree:
        raise RuntimeError(f"backup anchor verification failed: {ref}")
    return ref, template_commit


def _push_backup_anchor(root: Path, ref: str) -> str:
    """Copy a verified local backup ref to origin, without bypassing hooks.

    Best effort: the fleet pre-push gate runs on every ref, so a project whose
    gate refused the update usually refuses the anchor too. The local ref is
    the durable copy; the returned line says where the anchor lives.
    """
    local = _git(root, "rev-parse", "--verify", ref)
    try:
        _git(root, "push", "origin", f"{ref}:{ref}")
        remote = _git(root, "ls-remote", "--refs", "origin", ref).split()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return "Backup anchor location: local only (push to origin was refused)"
    if remote != [local, ref]:
        return "Backup anchor location: local only (origin readback did not match)"
    return "Backup anchor location: local and origin"


def _check_recovery_target(root: Path, wt_dir: Path, branch: str, ref: str) -> None:
    """Confirm the actual linked checkout and its saved HEAD before any cleanup."""
    listing = _git(root, "worktree", "list", "--porcelain", "-z")
    expected_branch = f"branch refs/heads/{branch}"
    if not any(
        f"worktree {wt_dir.resolve().as_posix()}" in entry.split("\0") and expected_branch in entry.split("\0")
        for entry in listing.split("\0\0")
    ):
        raise RuntimeError("backup anchor: recovery target is not the expected linked worktree")
    if _git(wt_dir, "rev-parse", "HEAD") != _git(root, "rev-parse", f"{ref}^1"):
        raise RuntimeError("backup anchor: worktree HEAD changed before cleanup")


def _clean_anchored_pushfail(root: Path, wt_dir: Path, branch: str, ref: str) -> None:
    _check_recovery_target(root, wt_dir, branch, ref)
    # Only this run's verified snapshot permits discarding these local changes.
    _git(wt_dir, "reset", "--hard", "HEAD")
    _git(wt_dir, "clean", "-fd")
    if _git(wt_dir, "status", "--porcelain"):
        raise RuntimeError(f"backup anchor {ref}: rejected-push worktree is still dirty")


@dataclass(frozen=True)
class UnfiledRecoveryIssue:
    """A recovery issue saved for filing by hand, because the repository has no issue store."""

    body_path: Path
    command: str


def _save_unfiled_recovery_issue(root: Path, ref: str, title: str, body: bytes) -> UnfiledRecoveryIssue:
    """Keep the body under the repository's Git directory, which is never committed.

    A repository whose work is tracked in another repository's store has no ``.beads/``, and
    creating one there is exactly what such a routing forbids. With no registry entry naming that
    store, or no checkout of it, the filing step is left to the user.
    """
    common = Path(_git(root, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = root / common
    directory = common.resolve() / "copier-update-recovery"
    directory.mkdir(parents=True, exist_ok=True)
    date, _, name = ref.removeprefix("refs/backup/").partition("/copier-update/")
    body_path = directory / f"{date}-{name}.txt"
    body_path.write_bytes(body)
    command = shlex.join(
        [
            str(Path.home() / ".claude" / "bin" / "bd-new"),
            "--repo",
            "STORE_REPO",
            "--title",
            title,
            "--body-file",
            str(body_path),
            "--type",
            "bug",
            "--priority",
            "1",
        ]
    )
    return UnfiledRecoveryIssue(body_path, command)


def _registry_issue_store(root: Path) -> tuple[Path, str | None] | None:
    """The store repository and sub-store prefix the fleet registry names for ``root``.

    ``beads_store`` names a sibling checkout under the projects directory and
    ``beads_store_prefix`` selects a store inside it, which ``bd-new --store`` resolves.
    No readable entry, or no checkout of the named repository, returns ``None``.
    """
    try:
        path = _config.get_fleet_registry_path()
        if path is None:
            return None
        with path.open("rb") as file:
            projects = tomllib.load(file).get("projects", [])
    except (OSError, ValueError):
        return None
    if not isinstance(projects, list):
        return None
    entry = next(
        (
            project
            for project in projects
            if isinstance(project, dict)
            and isinstance(project.get("name"), str)
            and project["name"].casefold() == root.name.casefold()
        ),
        None,
    )
    if entry is None:
        return None
    store_name = entry.get("beads_store")
    if not isinstance(store_name, str) or not store_name.strip():
        return None
    store_repo = root.parent / store_name.strip()
    if not store_repo.is_dir():
        return None
    prefix = entry.get("beads_store_prefix")
    return store_repo, prefix.strip() if isinstance(prefix, str) and prefix.strip() else None


def _routed_owner(repo_name: str) -> str | None:
    """The session ``fleet-liveness route --repo`` names for ``repo_name``, or ``None`` when it names none."""
    try:
        routed = subprocess.run(
            ["fleet-liveness", "route", "--repo", repo_name],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if routed.returncode != 0:
        return None
    match = re.search(r"^route-to:\s*([^\s@]+)@\S+", routed.stdout, re.MULTILINE)
    return match.group(1) if match else None


def _create_with_bd_new(
    repo: Path,
    store_prefix: str | None,
    title: str,
    body_path: Path,
    *,
    assignee: str | None = None,
    parent: str | None = None,
    issue_type: str = "bug",
) -> str:
    # The supported creator is user-installed; pathlib keeps its location portable.
    command = [str(Path.home() / ".claude" / "bin" / "bd-new"), "--repo", str(repo)]
    if store_prefix:
        command += ["--store", store_prefix]
    command += ["--title", title, "--body-file", str(body_path), "--type", issue_type, "--priority", "1"]
    if assignee:
        command += ["--assignee", assignee]
    if parent:
        command += ["--parent", parent]
    env = {k: v for k, v in os.environ.items() if k not in ("BEADS_DIR", "BEADS_DB")}
    created = subprocess.run(command, cwd=repo, capture_output=True, text=True, env=env, timeout=120, check=False)
    if created.returncode != 0:
        raise RuntimeError(_tracker_failure("could not create the repository recovery issue with bd-new", created))
    return created.stdout.strip()


def _template_store(root: Path) -> Path | None:
    """The template's checkout beside ``root`` when it keeps a Beads store, else ``None``.

    ``root``'s ``.copier-answers.yml`` names the template by ``_src_path``; its last path segment names the
    sibling checkout.
    """
    answers = root / ".copier-answers.yml"
    try:
        text = answers.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"^_src_path:\s*['\"]?([^'\"\n]+?)['\"]?\s*$", text, re.MULTILINE)
    if match is None:
        return None
    name = Path(match.group(1).removesuffix(".git")).name
    store = root.parent / name
    return store if name and (store / ".beads").exists() and store.resolve() != root.resolve() else None


def _open_issue_id(store: Path, marker: str) -> str | None:
    """The id of the open issue in ``store`` whose title carries ``marker``."""
    import json

    from .session_migrate import _bd

    listed = _bd(store, "list", "--all", "--json", "--limit", "0")
    if listed.returncode != 0:
        raise RuntimeError(_tracker_failure("could not search the template issue store", listed))
    try:
        rows = json.loads(listed.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("template issue search returned invalid JSON") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("template issue search returned no issue list")
    for row in rows:
        if marker in str(row.get("title", "")) and row.get("status") not in ("closed", "tombstone") and row.get("id"):
            return str(row["id"])
    return None


def _conflict_fingerprint(ref: str, template_range: str, paths: list[str]) -> str:
    return hashlib.sha256(json.dumps([ref, template_range, paths]).encode()).hexdigest()


def _format_short_conflict_comment(ref: str, paths: list[str], fingerprint: str) -> str:
    return (
        f"Backup ref: {ref}\n"
        f"Conflicted paths: {len(paths)}\n"
        f"Restore: git worktree add <dir> {ref}\n"
        f"Conflict fingerprint: {fingerprint}\n"
    )


def _file_under_epic(
    root: Path,
    store: Path,
    template_commit: str,
    title: str,
    body: bytes,
    comment: str | None = None,
    dedupe: tuple[str, list[str], str, str] | None = None,
) -> str:
    """File the failure as a child of the one epic for ``template_commit`` in the template's store.

    The epic is created by the first failing repository for that commit; a later one adds a child, or a comment on
    its own open child. The child is assigned to the session that owns ``root``, or to the filer when routing names
    none.
    """
    from .session_migrate import _bd

    short = template_commit[:12]
    epic_marker = f"[copier-update-epic:{short}]"
    with tempfile.TemporaryDirectory(prefix="ai-copier-recovery-") as directory:
        body_path = Path(directory).absolute() / "body.txt"
        body_path.write_bytes(body)
        epic = _open_issue_id(store, epic_marker)
        if epic is None:
            epic_body = Path(directory).absolute() / "epic.txt"
            epic_body.write_text(
                f"Template commit {template_commit} broke the isolated update in at least one repository.\n"
                "Each failing repository is a child of this epic. Find the shared cause once; each child is that "
                "repository's re-run.\n",
                encoding="utf-8",
            )
            epic = _create_with_bd_new(
                store, None, f"{epic_marker} Template update failures", epic_body, issue_type="epic"
            )
        child_marker = f"[copier-update:{root.name}]"
        child = _open_issue_id(store, child_marker)
        if child is not None:
            if dedupe is not None and _has_conflict_comment(store, child, *dedupe):
                return child
            if comment is not None:
                body_path.write_text(comment, encoding="utf-8")
            commented = _bd(store, "comments", "add", child, "--file", str(body_path))
            if commented.returncode != 0:
                raise RuntimeError(_tracker_failure("could not comment on the existing recovery issue", commented))
            return child
        return _create_with_bd_new(store, None, title, body_path, assignee=_routed_owner(root.name), parent=epic)


def _tracker_failure(summary: str, proc: subprocess.CompletedProcess) -> str:
    """``summary`` plus the tracker's exit status and the head and tail of its stderr.

    A tracker states its reason first and ends with usage or retry hints, so a tail alone drops the
    reason. Stderr over twice ``_STDERR_EDGE`` keeps its first and last ``_STDERR_EDGE`` characters
    around an elision marker that counts what was left out.
    """
    text = " ".join((proc.stderr or "").split())
    if len(text) > 2 * _STDERR_EDGE:
        elided = len(text) - 2 * _STDERR_EDGE
        text = f"{text[:_STDERR_EDGE]} [{elided} chars elided] {text[-_STDERR_EDGE:]}"
    return f"{summary} (exit {proc.returncode}: {text})" if text else f"{summary} (exit {proc.returncode})"


def _has_conflict_comment(
    root: Path, issue: str, ref: str, paths: list[str], template_range: str, fingerprint: str
) -> bool:
    from .session_migrate import _bd

    listed = _bd(root, "comments", issue, "--json")
    if listed.returncode != 0:
        raise RuntimeError(_tracker_failure("could not read existing recovery comments", listed))
    try:
        comments = json.loads(listed.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("recovery comment search returned invalid JSON") from exc
    if not isinstance(comments, list) or any(not isinstance(row, dict) for row in comments):
        raise RuntimeError("recovery comment search returned no comment list")
    legacy_pattern = re.compile(
        r"Backup anchor: "
        + re.escape(ref)
        + r"\nConflicted paths: ([^\n]+)\nTemplate commit range: "
        + re.escape(template_range)
        + "\n"
        + re.escape(_RESTORE_NOTE)
        + "\n?"
    )
    legacy_paths = set(paths or ["(semantic failure; inspect snapshot)"])
    for row in comments:
        body = row.get("text")
        if not isinstance(body, str):
            continue
        lines = body.splitlines()
        if (
            lines
            and lines[-1] == f"Conflict fingerprint: {fingerprint}"
            and (
                lines[0] == f"Backup ref: {ref}" or lines[0] == _COMMENT_NOTE or lines[0].startswith("Backup anchor: ")
            )
        ):
            return True
        legacy = legacy_pattern.fullmatch(body)
        if legacy and set(legacy[1].split(", ")) == legacy_paths:
            return True
    return False


def _file_recovery_issue(
    root: Path,
    ref: str,
    conflicts: list[str],
    template_range: str,
    failure_output: str | None = None,
    *,
    failure_label: str = "Push failure output:",
) -> str | UnfiledRecoveryIssue:
    """Create an issue or add new conflict details to the matching open issue.

    Cap the UTF-8 body at 20 KiB, retaining the diagnostic tail and reporting bytes cut.
    A repository with no ``.beads/`` files into the store its fleet registry entry names, and
    gets the body saved for manual filing when no entry or checkout names one.
    """
    # Reuse the existing local-store helper: it strips store overrides and uses
    # sandbox mode, leaving store publication to the caller.
    from .session_migrate import _bd

    marker = f"[copier-update:{root.name}]"
    title = f"{marker} Resolve failed template update"
    issue = None
    store = (root, None)
    if (root / ".beads").exists():
        listed = _bd(root, "list", "--all", "--json", "--limit", "0")
        if listed.returncode != 0:
            raise RuntimeError(_tracker_failure("could not search the repository issue store", listed))
        try:
            rows = json.loads(listed.stdout)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("repository issue search returned invalid JSON") from exc
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise RuntimeError("repository issue search returned no issue list")
        issue = next(
            (
                str(row["id"])
                for row in rows
                if marker in str(row.get("title", ""))
                and row.get("status") not in ("closed", "tombstone")
                and row.get("id")
            ),
            None,
        )
    else:
        store = _registry_issue_store(root)

    header = f"Backup anchor: {ref}\n"
    footer = _RESTORE_NOTE
    if failure_output:
        header += f"{failure_label}\n"
        details = failure_output
        if details.startswith("Backup anchor location: "):
            location, newline, diagnostics = details.partition("\n")
            if newline:
                header += location + newline
                details = diagnostics
    else:
        header += "Conflicted paths: "
        details = ", ".join(conflicts) or "(semantic failure; inspect snapshot)"
        paths = sorted(set(conflicts))
        fingerprint = _conflict_fingerprint(ref, template_range, paths)
        if issue:
            if _has_conflict_comment(root, issue, ref, paths, template_range, fingerprint):
                return issue
            footer = f"Conflict fingerprint: {fingerprint}"

    prefix = header.encode("utf-8")
    suffix = f"\nTemplate commit range: {template_range}\n{footer}".encode()
    payload = details.encode("utf-8")
    available = _RECOVERY_BODY_MAX_BYTES - len(prefix) - len(suffix)
    if len(payload) > available:
        notice = "[{} bytes cut from the beginning]\n"
        # Reserve space for the largest possible byte count and drop any partial UTF-8 character.
        start = len(payload) - available + len(notice.format(len(payload)))
        tail = payload[start:].decode("utf-8", errors="ignore").encode("utf-8")
        payload = notice.format(len(payload) - len(tail)).encode("utf-8") + tail

    short_comment = None
    dedupe = None
    if not failure_output:
        short_comment = _format_short_conflict_comment(ref, paths, fingerprint)
        dedupe = (ref, paths, template_range, fingerprint)
    template_commit = template_range.rpartition("..")[2]
    epic_store = _template_store(root)
    if epic_store is not None and template_commit:
        return _file_under_epic(
            root, epic_store, template_commit, title, prefix + payload + suffix, short_comment, dedupe
        )

    if store is None:
        return _save_unfiled_recovery_issue(root, ref, title, prefix + payload + suffix)
    with tempfile.TemporaryDirectory(prefix="ai-copier-recovery-") as directory:
        body_path = Path(directory).absolute() / "body.txt"
        body_path.write_bytes(prefix + payload + suffix)
        if issue:
            if short_comment is not None:
                body_path.write_text(short_comment, encoding="utf-8")
            commented = _bd(root, "comments", "add", issue, "--file", str(body_path))
            if commented.returncode != 0:
                raise RuntimeError(_tracker_failure("could not comment on the existing recovery issue", commented))
            return issue
        return _create_with_bd_new(*store, title, body_path, assignee=_routed_owner(root.name))
