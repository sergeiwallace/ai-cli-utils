"""Durable registry for canonical AI session worktrees.

The registry records paths rather than deriving safety from a directory-name
pattern.  That makes it safe for installations which use a different session
naming convention and avoids confusing nested feature worktrees with the
session worktree that owns them.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import portalocker

from .atomic_file import replace_file
from .config import get_xdg_data_home

REGISTRY_FILENAME = "canonical-session-worktrees.json"
REGISTRY_VERSION = 1

RegistryAction = Literal["created", "updated", "validated-already-tracked"]


class CanonicalWorktreeRegistryError(RuntimeError):
    """The canonical-worktree registry could not be safely read or written."""


_NETWORK_FILESYSTEMS = frozenset({"nfs", "nfs4", "cifs", "smb3", "fuse.efs", "lustre"})


def _is_network_backed(path: Path) -> bool:
    """Return whether *path* is served by a network filesystem.

    Resolved from ``/proc/self/mounts`` by longest matching mountpoint, so a
    subdirectory of a network mount counts as well as the mountpoint itself.
    Where that file is unavailable -- macOS, or a restricted container -- fall
    back to ``os.path.ismount``, which still rejects an ordinary local
    directory and is the property this predicate actually needs.
    """
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return False
    try:
        entries = [line.split() for line in Path("/proc/self/mounts").read_text(encoding="utf-8").splitlines()]
    except OSError:
        return os.path.ismount(resolved)

    ancestors = {str(parent) for parent in (resolved, *resolved.parents)}
    best_mountpoint = ""
    best_fstype = ""
    for fields in entries:
        if len(fields) < 3:
            continue
        mountpoint, fstype = fields[1], fields[2]
        if mountpoint in ancestors and len(mountpoint) >= len(best_mountpoint):
            best_mountpoint, best_fstype = mountpoint, fstype
    return best_fstype in _NETWORK_FILESYSTEMS


def get_canonical_worktree_registry_path() -> Path:
    """Return the persistent per-machine registry path.

    SageMaker Code Editor stores ``$HOME`` on ephemeral instance storage while
    ``$HOME/user-default-efs`` is an EFS mount that persists across restarts.
    Keep the state below that mount when it is genuinely present; other machines
    use the normal XDG data directory.  The environment override exists for
    administrators and tests that keep state on a separately managed persistent
    volume.

    The mount check is the whole point, not a formality.  This used
    to accept the path whenever a DIRECTORY of that name existed, which is a claim
    about a name rather than about storage.  On one EC2 Linux host that directory exists --
    ``credo`` created it, and it holds only ``.credo`` -- while the host has no EFS
    at all, so the registry resolved onto the root volume under a SageMaker-shaped
    path instead of this machine's own durable location.
    """
    override = os.environ.get("AI_CLI_CANONICAL_WORKTREE_REGISTRY")
    if override:
        candidate = Path(override)
        if candidate.is_absolute():
            return candidate

    efs_home = Path.home() / "user-default-efs"
    if efs_home.is_dir() and _is_network_backed(efs_home):
        return efs_home / ".local" / "share" / "ai-cli-utils" / REGISTRY_FILENAME
    return get_xdg_data_home() / REGISTRY_FILENAME


def _load_registry(path: Path) -> dict:
    if not path.exists():
        return {"version": REGISTRY_VERSION, "worktrees": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CanonicalWorktreeRegistryError(f"cannot read canonical worktree registry {path}: {exc}") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != REGISTRY_VERSION
        or not isinstance(payload.get("worktrees"), list)
        or not all(isinstance(entry, dict) and isinstance(entry.get("path"), str) for entry in payload["worktrees"])
    ):
        raise CanonicalWorktreeRegistryError(f"canonical worktree registry {path} has an invalid schema")
    return payload


def session_entries() -> list[dict]:
    """Read session metadata, including entries whose worktrees are currently unavailable."""
    return _load_registry(get_canonical_worktree_registry_path())["worktrees"]


def registered_session_names() -> set[str]:
    """Read canonical session names, including entries whose worktree is currently unavailable."""
    return {name for entry in session_entries() if isinstance(name := entry.get("session_name"), str) and name}


def prune_missing_worktrees(payload: dict) -> int:
    """Drop entries whose path no longer exists, returning how many were removed.

    A registry entry only exists to answer "is this path a canonical session worktree",
    which a path that is gone cannot be. Without this the file only ever grows: a removed
    session worktree leaves a dead entry behind forever, and a run of the test suite used to
    leave one per test (one measurement found 935 dead pytest temp paths out of 938 entries,
    which made the registry useless for the question deletion guards ask it).

    Applied on WRITE, under the exclusive lock the caller already holds, rather than on
    read. The read path (:func:`registered_canonical_worktrees`) is the fail-closed reader a
    deletion guard consults, and filtering there would turn "I cannot see this path right
    now" -- an unmounted network volume, a stale handle -- into "this path is not protected",
    which is the one direction that guard must not fail in.

    A live worktree wrongly pruned because its storage was briefly unreachable is re-added
    by the next launch, which registers unconditionally, so the loss is bounded.
    """
    kept = [entry for entry in payload["worktrees"] if Path(entry["path"]).exists()]
    removed = len(payload["worktrees"]) - len(kept)
    payload["worktrees"] = kept
    return removed


def _write_registry(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.write("\n")
            replace_file(Path(temporary), path)
        except Exception:
            Path(temporary).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise CanonicalWorktreeRegistryError(f"cannot write canonical worktree registry {path}: {exc}") from exc


def register_canonical_worktree(path: Path, *, engine: str, session_name: str) -> tuple[RegistryAction, Path]:
    """Create or validate a canonical worktree entry and return its outcome.

    The exclusive lock and atomic replacement prevent a concurrent launcher
    from losing a registration.  A lock failure is surfaced to the launcher:
    silently starting an unregistered canonical session would defeat the guard.
    """
    registry_path = get_canonical_worktree_registry_path()
    canonical_path = str(path.resolve())
    now = datetime.now(UTC).isoformat()
    lock_path = registry_path.with_suffix(f"{registry_path.suffix}.lock")
    try:
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(lock_path), mode="a", timeout=10):
            payload = _load_registry(registry_path)
            prune_missing_worktrees(payload)
            for entry in payload["worktrees"]:
                if entry["path"] != canonical_path:
                    continue
                changed = entry.get("engine") != engine or entry.get("session_name") != session_name
                entry["engine"] = engine
                entry["session_name"] = session_name
                entry["last_validated_at"] = now
                _write_registry(registry_path, payload)
                return ("updated" if changed else "validated-already-tracked"), registry_path
            payload["worktrees"].append(
                {
                    "path": canonical_path,
                    "engine": engine,
                    "session_name": session_name,
                    "first_registered_at": now,
                    "last_validated_at": now,
                }
            )
            _write_registry(registry_path, payload)
            return "created", registry_path
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise CanonicalWorktreeRegistryError(f"cannot lock canonical worktree registry {registry_path}: {exc}") from exc


_READ_LOCK_TIMEOUT_SECONDS = 5.0


def _read_lock_flags() -> portalocker.LockFlags:
    if os.name == "posix":
        return portalocker.LOCK_SH | portalocker.LOCK_NB
    return portalocker.LOCK_EX | portalocker.LOCK_NB


def registered_canonical_worktrees(*, timeout: float = _READ_LOCK_TIMEOUT_SECONDS) -> tuple[set[Path], Path]:
    """Return registered paths, refusing an absent, malformed, or locked registry.

    Deletion guards use this fail-closed reader.  A missing registry is not
    equivalent to an empty registry: it means the guard cannot prove a target
    is safe to remove.  Readers take a shared lock on POSIX (and wait briefly
    behind an active writer everywhere) so concurrent reads do not contend with
    each other.
    """
    registry_path = get_canonical_worktree_registry_path()
    if not registry_path.is_file():
        raise CanonicalWorktreeRegistryError(f"canonical worktree registry is missing: {registry_path}")
    lock_path = registry_path.with_suffix(f"{registry_path.suffix}.lock")
    try:
        with portalocker.Lock(str(lock_path), mode="a", flags=_read_lock_flags(), timeout=timeout):
            payload = _load_registry(registry_path)
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise CanonicalWorktreeRegistryError(f"cannot lock canonical worktree registry {registry_path}: {exc}") from exc
    return {Path(entry["path"]) for entry in payload["worktrees"]}, registry_path


def removal_targets_canonical_worktree(target: Path) -> tuple[bool, Path]:
    """Return whether *target* is exactly a registered worktree or its parent."""
    worktrees, registry_path = registered_canonical_worktrees()
    target = target.resolve(strict=False)
    for worktree in worktrees:
        try:
            worktree.resolve(strict=False).relative_to(target)
        except ValueError:
            continue
        return True, registry_path
    return False, registry_path


def move_canonical_worktree(old_path: Path, new_path: Path, old_name: str, new_name: str, *, dry_run: bool) -> int:
    """Repoint every entry for ``old_path`` at ``new_path`` and rename its session.

    For a session worktree moved by ``ai migrate-session``: the entry keeps its
    first-registration time, so the path stays protected without a gap. A
    ``session_name`` ending in ``old_name`` (``c-<old>`` or ``<old>``) takes
    ``new_name`` in its place. Returns how many entries matched; an absent
    registry has none.
    """
    registry_path = get_canonical_worktree_registry_path()
    if not registry_path.is_file():
        return 0
    old_str, new_str = str(old_path), str(new_path)
    if dry_run:
        # Unlocked: opening the lock file is itself a write, and a preview writes nothing.
        return sum(1 for entry in _load_registry(registry_path)["worktrees"] if entry["path"] == old_str)
    lock_path = registry_path.with_suffix(f"{registry_path.suffix}.lock")
    try:
        with portalocker.Lock(str(lock_path), mode="a", timeout=10):
            payload = _load_registry(registry_path)
            matched = [entry for entry in payload["worktrees"] if entry["path"] == old_str]
            if not matched:
                return 0
            for entry in matched:
                entry["path"] = new_str
                name = str(entry.get("session_name") or "")
                if name.endswith(old_name):
                    entry["session_name"] = name[: -len(old_name)] + new_name
                entry["last_validated_at"] = datetime.now(UTC).isoformat()
            _write_registry(registry_path, payload)
            return len(matched)
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise CanonicalWorktreeRegistryError(f"cannot lock canonical worktree registry {registry_path}: {exc}") from exc


def unregister_canonical_worktree(path: Path, *, dry_run: bool, expected: dict | None = None) -> int:
    """Drop every entry for ``path``, returning how many matched; an absent registry has none.

    For a session home retired by ``ai retire-session``, after its checkout is removed.
    """
    registry_path = get_canonical_worktree_registry_path()
    if not registry_path.is_file():
        return 0
    target = str(path)
    if dry_run:
        # Unlocked: opening the lock file is itself a write, and a preview writes nothing.
        return sum(1 for entry in _load_registry(registry_path)["worktrees"] if entry["path"] == target)
    lock_path = registry_path.with_suffix(f"{registry_path.suffix}.lock")
    try:
        with portalocker.Lock(str(lock_path), mode="a", timeout=10):
            payload = _load_registry(registry_path)
            if expected is not None:
                matched = [entry for entry in payload["worktrees"] if entry["path"] == target]
                if matched != [expected]:
                    raise CanonicalWorktreeRegistryError("the canonical worktree record changed; retry pruning")
            kept = [entry for entry in payload["worktrees"] if entry["path"] != target]
            removed = len(payload["worktrees"]) - len(kept)
            if removed:
                payload["worktrees"] = kept
                _write_registry(registry_path, payload)
            return removed
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise CanonicalWorktreeRegistryError(f"cannot lock canonical worktree registry {registry_path}: {exc}") from exc
