"""
ai sync push/pull — bidirectional CC session data sync via git staging repo.

Scope: CC session data only — conversation JSONL files, memory files
(MEMORY.md + memory/*.md), history.jsonl, and task JSON files under
~/.claude/tasks/<session-name>/. The session files are not git repos; sync is
the mechanism that moves this data between machines.

What sync does NOT touch:
  - Git-tracked files (config, hooks, statusline) — use git.
  - ~/.claude/shell-snapshots/*.sh, which are ephemeral per-machine environment dumps.
  - ~/.claude.json and ~/.claude/settings.json, which contain machine-specific
    and auth-adjacent state.

Architecture:
  Client: ~/.claude-sync-staging/  (working git repo, remote = ssh://{user}@{host}/{home}/.claude-sync-staging.git)
  Server: ~/.claude-sync-staging.git  (bare repo, receives pushes from clients and server)
  Server: ~/.claude-sync-staging/     (working checkout, remote = file://{home}/.claude-sync-staging.git)

Push flow: stage local ~/.claude/projects/ files → git commit → git push to bare repo
Pull flow: git fetch + merge from bare repo → apply merged files to ~/.claude/projects/
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import portalocker

from . import output as _out
from . import tmux_binary
from .cc_migrate import _rewrite_line
from .git_repair import _git_env
from .notifications import notify_desktop
from .output import Tag

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CONFLICT_LOG = Path.home() / ".claude-sync-conflicts.log"
CONFLICT_DIR = Path.home() / ".claude-sync-conflicts"


def _assert_safe_staging_path(path: Path, staging_dir: Path, *, require_exists: bool = True) -> None:
    """Reject a staging path that is a symlink or resolves outside its root."""
    try:
        relative = path.relative_to(staging_dir)
    except ValueError:
        raise ValueError(f"Path is outside the sync staging directory: {path}") from None
    root: Path | None = None
    try:
        root_info = staging_dir.lstat()
    except FileNotFoundError:
        # The staging root itself may not exist yet on a first run -- the
        # per-file mkdir(parents=True) calls create it fresh, so there is
        # nothing pre-existing here that could be a symlink.
        root_info = None
    if root_info is not None:
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise ValueError(f"Sync staging root is not a real directory: {staging_dir}")
        root = staging_dir.resolve(strict=True)
    current = staging_dir
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            # Nothing from here down exists yet, so nothing remains to inspect for a
            # pre-existing symlink; a not-yet-created directory is what every
            # first-time staging write looks like (dst.parent.mkdir(parents=True)
            # runs after this check).
            break
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Refusing symlink in sync staging tree: {current}")
    if require_exists and not path.exists():
        raise ValueError(f"Missing staging file: {path}")
    if path.exists() and root is not None and not path.resolve(strict=True).is_relative_to(root):
        raise ValueError(f"Staging path escapes its root: {path}")


def _read_staging_bytes(path: Path, staging_dir: Path) -> bytes:
    _assert_safe_staging_path(path, staging_dir)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


def _copy_staging_file(src: Path, dst: Path, staging_dir: Path) -> None:
    """Copy a verified staging file without reopening it through a symlink."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(_read_staging_bytes(src, staging_dir))


def _copy_to_staging(src: Path, dst: Path, staging_dir: Path) -> None:
    """Write to a verified staging destination without following a symlink."""
    _assert_safe_staging_path(dst, staging_dir, require_exists=False)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(src.read_bytes())


def _write_staging_text(path: Path, text: str, staging_dir: Path) -> None:
    _assert_safe_staging_path(path, staging_dir)
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


_DREAM_GUARD_TIMEOUT_SECONDS = 30.0
_DREAM_GUARD_POLL_SECONDS = 0.1
_STAGING_LOCK_TIMEOUT_SECONDS = 600

# Built from git_repair._git_env() rather than raw os.environ so this module cannot
# drift from the one place the fleet's git-subprocess containment is defined. It
# supplies GIT_TERMINAL_PROMPT=0 -- every git call below is unattended automation
# reading back a captured result, and git writes its credential prompt to /dev/tty,
# which capture_output=True does NOT contain, so a remote git cannot authenticate to
# hangs `ai sync` silently instead of failing. It also strips the git *targeting*
# vars (GIT_DIR, GIT_WORK_TREE, ...), so an ambient GIT_DIR -- which git exports into
# every hook subprocess, and which overrides cwd= -- cannot redirect a staging-repo
# operation into the caller's own repo. The identity assignments stay last: they are
# the point of this dict, and the staging repo has no user.name of its own.
_GIT_ENV = {
    **_git_env(),
    "GIT_AUTHOR_NAME": "ai-sync",
    "GIT_AUTHOR_EMAIL": "ai-sync@local",
    "GIT_COMMITTER_NAME": "ai-sync",
    "GIT_COMMITTER_EMAIL": "ai-sync@local",
}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class SyncConfig:
    staging_dir: Path
    remote_url: str
    local_prefix: str
    remote_host: str
    source_machine: str  # "client" or "server"


class _StagingLockUnavailableError(Exception):
    """Raised when another local sync holds the shared staging repository lock."""


@contextlib.contextmanager
def _staging_repo_lock(staging_dir: Path):
    """Serialize local sync operations that mutate one staging working tree."""
    lock_path = staging_dir.parent / f".{staging_dir.name}.sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with portalocker.Lock(str(lock_path), mode="a", timeout=_STAGING_LOCK_TIMEOUT_SECONDS):
            yield
    except portalocker.exceptions.LockException as exc:
        raise _StagingLockUnavailableError(lock_path) from exc


def _canonical_path(path: str) -> str:
    """Return a filesystem path in separator-neutral form for comparisons."""
    return path.replace("\\", "/")


def _is_absolute_filesystem_path(path: str) -> bool:
    """Return whether ``path`` is absolute on either supported path syntax."""
    return path.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", path))


def _home_from_project_path(path: str) -> str | None:
    """Extract the home-directory prefix from an absolute path below ``projects``."""
    canonical = _canonical_path(path)
    marker = "/projects/"
    index = canonical.find(marker)
    if not _is_absolute_filesystem_path(path) or index == -1:
        return None
    return path[:index]


def _is_worktree_path(path: str) -> bool:
    """Return whether a filesystem path identifies a worktree."""
    return ".worktrees/" in _canonical_path(path)


def _replace_serialized_path(line: str, source: str, destination: str) -> str:
    """Replace a path in either plain or JSON-escaped serialized text."""
    source_json = json.dumps(source)[1:-1]
    destination_json = json.dumps(destination)[1:-1]
    return line.replace(source_json, destination_json).replace(source, destination)


def _home_relative(path: Path) -> str:
    """Render a path as ``~/...`` when it is under home, else absolute."""
    try:
        return f"~/{path.relative_to(Path.home()).as_posix()}"
    except ValueError:
        return str(path)


def get_local_prefix() -> str:
    """Derive the CC project directory prefix for this machine from the home path.

    Claude Code encodes project paths by replacing each non-alphanumeric character
    with '-'. The prefix for all projects on this machine is the encoded home path
    plus '-projects-'.

    Examples:
      Mac  /Users/username  -> -Users-username-projects-
      Linux /home/user      -> -home-user-projects-
    """
    home = str(Path.home())
    encoded = re.sub(r"[^a-zA-Z0-9]", "-", home)
    return f"{encoded}-projects-"


def _resolve_remote_host(config: dict) -> str:
    """Resolve the configured sync remote host from [sync] or [remote], or '' when unset."""
    sync_cfg = config.get("sync", {})
    remote_host = sync_cfg.get("remote_host")
    if remote_host:
        return str(remote_host)
    # Derive from the default remote machine if available.
    from .config import get_remote_machine

    remote_cfg = get_remote_machine(config)
    r_host = remote_cfg.get("host")
    if r_host:
        r_user = remote_cfg.get("user", "ubuntu")
        return f"{r_user}@{r_host}"
    return ""


def get_source_machine(config: dict | None = None) -> str:
    """Derive this machine's sync role from configuration rather than sys.platform.

    A machine with a configured remote host is a ``client`` unless ``[sync] remote_url``
    explicitly targets a local ``file://`` bare repository; a machine without a configured
    remote is a ``server``.
    """
    if config is None:
        from .config import load_config

        config = load_config()
    sync_cfg = config.get("sync", {})
    explicit_url = str(sync_cfg.get("remote_url", "") or "")
    if explicit_url.startswith("file://"):
        return "server"
    return "client" if _resolve_remote_host(config) else "server"


def _default_remote_bare_url(remote_host: str) -> str:
    """Derive the default SSH URL for the bare repo from a user@host string.

    Assumes the bare repo lives at ~/.claude-sync-staging.git on the remote.
    root -> /root/.claude-sync-staging.git
    other users -> /home/{user}/.claude-sync-staging.git
    """
    if "@" in remote_host:
        user = remote_host.split("@")[0]
        repo_home = "/root" if user == "root" else f"/home/{user}"
    else:
        repo_home = "/root"
    return f"ssh://{remote_host}{repo_home}/.claude-sync-staging.git"


def auto_watch_enabled() -> bool:
    """Whether a session launch should start the sync watcher on this machine.

    Defaults to True, so every machine that has been relying on the launch to start
    the watcher keeps doing so. A machine that does not participate in session sync
    at all sets ``[sync] auto_watch = false`` in its own config.toml, which is
    machine-local state and therefore the right place for it -- nothing about which
    machines sync belongs in this package.

    Only the automatic path is gated. ``ai sync push``/``pull``/``watch`` invoked by
    hand still work, because turning off an unattended background process is a
    different decision from removing the command.
    """
    from .config import load_config

    return bool(load_config().get("sync", {}).get("auto_watch", True))


def load_sync_config() -> SyncConfig:
    """Load sync config, deriving client/server role from configuration."""
    from .config import config_file_text, load_config

    config = load_config()
    sync_cfg = config.get("sync", {})

    local_prefix = get_local_prefix()
    remote_host = _resolve_remote_host(config)
    source_machine = get_source_machine(config)
    explicit_url = sync_cfg.get("remote_url")
    local_bare_repo = Path.home() / ".claude-sync-staging.git"

    if not remote_host and not explicit_url and not local_bare_repo.is_dir():
        _out.error(
            Tag.SYNC,
            "load",
            f"[sync] remote_host not set in {config_file_text()} and no local bare staging repo "
            f"exists at {local_bare_repo}.\n"
            'Set [sync] remote_host = "user@host" (or configure [remote] host + user) for a sync client, '
            "or initialize ~/.claude-sync-staging.git (or set [sync] remote_url) on a sync server.",
        )
        sys.exit(1)

    staging_dir = Path(sync_cfg.get("staging_dir", "~/.claude-sync-staging")).expanduser()

    if explicit_url:
        remote_url = str(explicit_url)
    elif source_machine == "client":
        remote_url = _default_remote_bare_url(remote_host)
    else:
        remote_url = local_bare_repo.as_uri()

    return SyncConfig(
        staging_dir=staging_dir,
        remote_url=remote_url,
        local_prefix=local_prefix,
        remote_host=remote_host,
        source_machine=source_machine,
    )


def _cc_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def _cc_tasks_dir() -> Path:
    """Return Claude Code's task-namespace directory."""
    return Path.home() / ".claude" / "tasks"


def _sync_projects_root() -> Path:
    """Return the configured local projects root, or fail before rewriting paths.

    A transcript can only be resumed when its rewritten paths point at this
    machine's real project root.  Requiring the directory to exist avoids
    silently replacing a valid foreign path with a guessed local one.
    """
    from .config import _get_projects_dir

    projects_dir = _get_projects_dir().expanduser()
    if not projects_dir.is_dir():
        raise ValueError(
            f"Cannot determine this machine's projects root: {projects_dir} does not exist. "
            "Create it or configure [project] projects_dir in ~/.config/ai-cli-utils/config.toml."
        )
    return projects_dir.resolve()


def _dream_state_path() -> Path:
    """Return the watcher-owned marker that makes a dream write observable."""
    from .config import get_xdg_state_home

    return get_xdg_state_home() / "memory-dream-active"


def _parse_flags(flags: list[str]) -> tuple[bool, bool, bool, bool, bool]:
    """Parse common sync flags. Returns (memories_only, dry_run, verbose, force, prefer_remote)."""
    return (
        "--memories-only" in flags or "-m" in flags,
        "--dry-run" in flags or "-n" in flags,
        "--verbose" in flags or "-v" in flags,
        "--force" in flags or "-f" in flags,
        "--prefer-remote" in flags,
    )


# ---------------------------------------------------------------------------
# Path normalization
# ---------------------------------------------------------------------------


def normalize_project_path(cc_dir_name: str, local_prefix: str) -> str | None:
    """Convert a CC project dir name to a bare project name.

    E.g. '-Users-username-projects-myproject' -> 'myproject'
    '-Users-username-projects-myproject--worktrees-session-1' -> 'myproject--worktrees-session-1'
    Returns None if the dir name does not match the local prefix.
    """
    if cc_dir_name.startswith(local_prefix):
        return cc_dir_name[len(local_prefix) :]
    return None


def denormalize_project_name(bare_name: str, local_prefix: str) -> str:
    """Convert a bare project name to the CC project dir name for this machine.

    E.g. 'myproject' -> '-Users-username-projects-myproject'
    """
    return local_prefix + bare_name


# ---------------------------------------------------------------------------
# File classification
# ---------------------------------------------------------------------------


def is_memory_file(path: Path) -> bool:
    """Returns True if path is a memory file (MEMORY.md or memory/*.md)."""
    if path.name == "MEMORY.md":
        return True
    return "memory" in path.parts and path.suffix == ".md"


def is_jsonl_file(path: Path) -> bool:
    return path.suffix == ".jsonl"


def _wt_name_from_bare_name(bare_name: str) -> str | None:
    """Return the worktree session name from a bare CC dir name, or None if not a worktree dir.

    E.g. "myproject--worktrees-session-5" → "session-5", "myproject" → None.
    """
    marker = "--worktrees-"
    idx = bare_name.find(marker)
    if idx == -1:
        return None
    return bare_name[idx + len(marker) :]


def _jsonl_custom_title(path: Path) -> str | None:
    """Return the customTitle field from a JSONL file, or None if absent or unreadable.

    Reads the full file line-by-line so compacted JSONL files (which start with
    file-history-snapshot records before any customTitle line) are handled correctly.
    """
    import json as _json

    with contextlib.suppress(Exception):
        with path.open("rb") as fh:
            for raw_line in fh:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    obj = _json.loads(raw_line)
                    title = obj.get("customTitle", "")
                    if title:
                        return title
                except (_json.JSONDecodeError, ValueError):
                    continue
    return None


def should_sync_file(path: Path, memories_only: bool) -> bool:
    """Return whether a Claude Code session-state file belongs in bidirectional sync.

    This is intentionally an allowlist.  ``~/.claude/projects`` can contain
    arbitrary files associated with a project, including copies of git-owned
    configuration or source files.  Only Claude conversation logs and memory
    markdown are two-way mutable session state; code and configuration flow
    through their repository's normal git remote.
    """
    if is_memory_file(path):
        return True
    if memories_only:
        return False

    # Conversation logs are the only non-memory file type owned by this sync.
    # Keep the explicit subagents check because those JSONL files recreate
    # session lock directories on the receiving machine.
    return (
        is_jsonl_file(path)
        and not path.name.startswith("conflict-")
        and "tool-results" not in path.parts
        and "subagents" not in path.parts
    )


# ---------------------------------------------------------------------------
# File hashing and JSONL divergence detection
# ---------------------------------------------------------------------------


def file_hash(path: Path) -> str:
    """Return SHA-256 hex digest of file content."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_foreign_home(jsonl_path: Path) -> str | None:
    """Read the first cwd or project field in a JSONL file. Return the home prefix if it differs from local."""
    import json as _json

    local_home = str(Path.home())
    with contextlib.suppress(Exception):
        with jsonl_path.open("rb") as f:
            for raw in f:
                if b'"cwd"' not in raw and b'"project"' not in raw:
                    continue
                try:
                    entry = _json.loads(raw)
                except Exception:
                    continue
                for key in ("cwd", "project"):
                    val = entry.get(key, "")
                    foreign_home = _home_from_project_path(val) if isinstance(val, str) else None
                    if foreign_home and not val.startswith(local_home):
                        return foreign_home
    return None


def translate_cwd_paths(content: bytes, foreign_home: str) -> bytes:
    """Replace foreign home path prefix with local home in a JSONL file's bytes."""
    local_home = str(Path.home())
    foreign_json = json.dumps(foreign_home)[1:-1].encode()
    local_json = json.dumps(local_home)[1:-1].encode()
    return content.replace(foreign_json, local_json).replace(foreign_home.encode(), local_home.encode())


def _projects_root_from_path(path: str) -> str | None:
    """Return the path through ``projects`` for an absolute project path."""
    canonical = _canonical_path(path)
    marker = "/projects/"
    index = canonical.find(marker)
    if not _is_absolute_filesystem_path(path) or index == -1:
        return None
    separator = "\\" if "\\" in path and "/" not in path else "/"
    return path[:index] + separator + "projects"


def rewrite_transcript_for_local_projects(content: bytes, local_projects_root: Path) -> bytes:
    """Rewrite transcript cwd fields to the configured local projects root.

    This deliberately delegates each record to ``cc_migrate._rewrite_line``:
    it changes only top-level ``cwd`` and ``originalCwd`` fields and preserves
    malformed records and conversation content byte-for-byte.
    """
    destination = str(local_projects_root)
    out: list[str] = []
    changed = False
    for raw in content.decode("utf-8").splitlines(keepends=True):
        rewritten = raw
        try:
            record = json.loads(raw.strip())
        except (json.JSONDecodeError, ValueError):
            record = None
        if isinstance(record, dict):
            roots = {
                root
                for key in ("cwd", "originalCwd")
                if isinstance(record.get(key), str)
                if (root := _projects_root_from_path(record[key])) and root != destination
            }
            for source in roots:
                rewritten = _rewrite_line(rewritten, source, destination)
        changed |= rewritten != raw
        out.append(rewritten)
    return "".join(out).encode("utf-8") if changed else content


def detect_jsonl_divergence(local_path: Path, staging_path: Path, local_projects_root: Path | None = None) -> str:
    """Classify the relationship between a local and staged JSONL file.

    Applies the SAME field-scoped cwd/originalCwd rewrite that ``_write_jsonl_translated``
    uses to actually apply a file, so this comparison predicts exactly what applying
    ``staging_path`` would produce on disk. Using a different, blanket substring
    replace here (the earlier ``translate_cwd_paths``, which rewrites the foreign home
    prefix wherever it appears in the line -- including inside ordinary conversation
    content that happens to mention a path) caused mass false "diverged" results on
    real transcripts that mention this repo's own paths in tool calls or messages: the
    applied on-disk file only has cwd/originalCwd rewritten, but the old comparison
    also rewrote occurrences inside message content, so the two were never byte-equal
    even when nothing meaningfully differed.

    Returns one of:
    - "identical"           — files are the same (after translation)
    - "fast_forward_local"  — local is an extension of staging (local is newer)
    - "fast_forward_remote" — staging is an extension of local (remote is newer)
    - "diverged"            — both files grew independently
    """
    local_exists = local_path.exists()
    staging_exists = staging_path.exists()

    if not local_exists and not staging_exists:
        return "identical"
    if not local_exists:
        return "fast_forward_remote"
    if not staging_exists:
        return "fast_forward_local"

    local_bytes = local_path.read_bytes()
    staging_bytes = staging_path.read_bytes()

    # Translate staging content the same way it would be written to disk, so this
    # comparison never disagrees with what applying it actually produces.
    projects_root = local_projects_root or Path.home() / "projects"
    staging_bytes = rewrite_transcript_for_local_projects(staging_bytes, projects_root)

    if local_bytes == staging_bytes:
        return "identical"
    if staging_bytes.startswith(local_bytes):
        return "fast_forward_remote"
    if local_bytes.startswith(staging_bytes):
        return "fast_forward_local"

    return "diverged"


# ---------------------------------------------------------------------------
# Staging repo initialization
# ---------------------------------------------------------------------------


def _git(args: list[str], cwd: Path, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, env=_GIT_ENV, **kwargs)


def init_staging_repo(staging_dir: Path, remote_url: str) -> None:
    """Initialize the local staging repo if it does not exist.

    Tries to clone from remote first (preserves shared history with the bare repo).
    Falls back to git init + initial commit only if remote is empty/unreachable.

    A pre-existing staging repo's ``origin`` is reconciled against ``remote_url`` on
    every call: switching ``[sync] remote_host`` (e.g. targeting a different machine)
    must retarget the same local staging repo rather than silently keep pushing to
    whichever host it was first initialized against.
    """
    if staging_dir.exists() and (staging_dir / ".git").exists():
        # Already initialized — verify remote is set and matches the configured URL
        res = _git(["remote", "get-url", "origin"], staging_dir, check=False, text=True)
        if res.returncode != 0:
            _git(["remote", "add", "origin", remote_url], staging_dir)
        elif res.stdout.strip() != remote_url:
            _git(["remote", "set-url", "origin", remote_url], staging_dir)
        return

    # Try to clone from remote (handles case where remote already has commits)
    staging_dir.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["git", "clone", remote_url, str(staging_dir)],
        capture_output=True,
        text=True,
        timeout=120,
        env=_GIT_ENV,
        check=False,
    )
    if res.returncode == 0:
        return  # Successfully cloned — shared history established

    # Clone failed (bare repo empty or does not exist yet) — init + seed commit
    staging_dir.mkdir(parents=True, exist_ok=True)
    _git(["init"], staging_dir)
    _git(["remote", "add", "origin", remote_url], staging_dir)
    (staging_dir / ".gitkeep").write_text("")
    _git(["add", ".gitkeep"], staging_dir)
    _git(["commit", "-m", "init staging repo"], staging_dir)


def init_server_bare_repo(remote_host: str) -> None:
    """Initialize the bare repo on the server if it does not exist. Non-fatal."""
    subprocess.run(
        ["ssh", remote_host, "git init --bare ~/.claude-sync-staging.git 2>/dev/null || true"],
        capture_output=True,
        timeout=30,
        check=False,
    )


# ---------------------------------------------------------------------------
# Stage files (push direction)
# ---------------------------------------------------------------------------


def stage_project_files(
    staging_dir: Path,
    cc_projects_dir: Path,
    local_prefix: str,
    memories_only: bool,
    verbose: bool,
    dry_run: bool,
) -> dict:
    """Copy files from cc_projects_dir into staging_dir with normalized paths.

    Returns:
      staged_files: list of (src_path, dst_path) tuples
      project_names: list of bare project names processed
      memory_count: int
      jsonl_count: int
    """
    staged_files: list[tuple[Path, Path]] = []
    project_names: list[str] = []
    memory_count = 0
    jsonl_count = 0

    if not cc_projects_dir.exists():
        return {
            "staged_files": staged_files,
            "project_names": project_names,
            "memory_count": memory_count,
            "jsonl_count": jsonl_count,
        }

    _assert_safe_staging_path(staging_dir, staging_dir, require_exists=False)
    for cc_dir in sorted(cc_projects_dir.iterdir()):
        if not cc_dir.is_dir():
            continue
        bare_name = normalize_project_path(cc_dir.name, local_prefix)
        if bare_name is None:
            continue

        project_names.append(bare_name)
        staging_project_dir = staging_dir / bare_name

        # If this is a worktree CC dir, only stage JSONL files whose customTitle
        # matches the worktree session name. Staging foreign JSONL files would
        # replicate session contamination to the other machine via sync.
        wt_name = _wt_name_from_bare_name(bare_name)

        for src in cc_dir.rglob("*"):
            if not src.is_file():
                continue
            rel = src.relative_to(cc_dir)
            if not should_sync_file(rel, memories_only):
                continue

            # Worktree-dir JSONL guard: skip files that don't belong here.
            if wt_name and is_jsonl_file(rel) and len(rel.parts) == 1:
                title = _jsonl_custom_title(src)
                if title != wt_name:
                    continue  # Foreign or untitled session — belongs in main project dir

            dst = staging_project_dir / rel

            if not dry_run:
                _assert_safe_staging_path(dst, staging_dir, require_exists=False)
                # Skip copy if content is identical — avoids creating new git blobs
                # for unchanged files, which is the primary driver of pack bloat.
                if (
                    not dst.exists()
                    or file_hash(src) != hashlib.sha256(_read_staging_bytes(dst, staging_dir)).hexdigest()
                ):
                    _copy_to_staging(src, dst, staging_dir)
                else:
                    continue  # unchanged — exclude from staged_files too

            staged_files.append((src, dst))
            if is_memory_file(rel):
                memory_count += 1
            elif is_jsonl_file(rel):
                jsonl_count += 1

            if verbose:
                _out.emit(Tag.SYNC, "stage", f"  stage: {bare_name}/{rel}")

    return {
        "staged_files": staged_files,
        "project_names": project_names,
        "memory_count": memory_count,
        "jsonl_count": jsonl_count,
    }


def stage_task_files(staging_dir: Path, cc_tasks_dir: Path, verbose: bool, dry_run: bool) -> list[tuple[Path, Path]]:
    """Stage Claude Code task JSON files under their stable session namespaces."""
    staged_files: list[tuple[Path, Path]] = []
    if not cc_tasks_dir.is_dir():
        return staged_files
    _assert_safe_staging_path(staging_dir, staging_dir, require_exists=False)

    for namespace in sorted(cc_tasks_dir.iterdir()):
        if not namespace.is_dir() or namespace.name.startswith("."):
            continue
        for src in sorted(namespace.glob("*.json")):
            dst = staging_dir / "tasks" / namespace.name / src.name
            if not dry_run:
                _assert_safe_staging_path(dst, staging_dir, require_exists=False)
                if dst.exists() and file_hash(src) == hashlib.sha256(_read_staging_bytes(dst, staging_dir)).hexdigest():
                    continue
                _copy_to_staging(src, dst, staging_dir)
            staged_files.append((src, dst))
            if verbose:
                _out.emit(Tag.SYNC, "stage", f"  stage task: {namespace.name}/{src.name}")
    return staged_files


# History sync deliberately excludes shell snapshots and ~/.claude.json/settings.json:
# they contain per-machine environment dumps and machine-specific, auth-adjacent state.
def stage_history_file(staging_dir: Path, history_path: Path, dry_run: bool) -> list[tuple[Path, Path]]:
    """Stage the CC resume-history index when it exists."""
    if not history_path.is_file():
        return []
    _assert_safe_staging_path(staging_dir, staging_dir, require_exists=False)
    dst = staging_dir / "history.jsonl"
    if not dry_run:
        _assert_safe_staging_path(dst, staging_dir, require_exists=False)
        if (
            dst.exists()
            and file_hash(history_path) == hashlib.sha256(_read_staging_bytes(dst, staging_dir)).hexdigest()
        ):
            return []
        _copy_to_staging(history_path, dst, staging_dir)
    return [(history_path, dst)]


# ---------------------------------------------------------------------------
# Git commit
# ---------------------------------------------------------------------------


def git_commit_staged(
    staging_dir: Path,
    source_machine: str,
    project_names: list[str],
    memory_count: int,
    jsonl_count: int,
    total_count: int,
) -> bool:
    """Stage all changes and commit. Returns True if a commit was made."""
    _git(["add", "-A"], staging_dir)

    # Check if there is anything to commit
    res = _git(["diff", "--cached", "--quiet"], staging_dir, check=False)
    if res.returncode == 0:
        return False  # Nothing to commit

    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    projects_str = ", ".join(sorted(project_names)) if project_names else "(none)"
    msg = (
        f"sync push from {source_machine} {ts}\n\n"
        f"projects: {projects_str}\n"
        f"files: {total_count} changed\n"
        f"memories: {memory_count} files\n"
        f"jsonl: {jsonl_count} files"
    )

    _git(["commit", "-m", msg], staging_dir)
    # Repack loose objects periodically to keep pack files lean.
    # --auto only runs when git's internal heuristics decide it's needed
    # (loose objects > gc.auto threshold, typically 6700).
    _git(["gc", "--auto", "--quiet"], staging_dir)
    return True


# ---------------------------------------------------------------------------
# Apply files (pull direction)
# ---------------------------------------------------------------------------


def _write_jsonl_translated(
    src: Path, dst: Path, local_projects_root: Path | None = None, staging_dir: Path | None = None
) -> None:
    """Write a transcript with cwd fields rooted at this machine's projects directory."""
    projects_root = local_projects_root or Path.home() / "projects"
    raw = _read_staging_bytes(src, staging_dir) if staging_dir is not None else src.read_bytes()
    content = rewrite_transcript_for_local_projects(raw, projects_root)
    dst.write_bytes(content)


def _detect_foreign_home_in_history(history_path: Path) -> str | None:
    """Scan history.jsonl for a project field pointing to a foreign home directory."""
    import json as _json

    local_home = str(Path.home())
    with contextlib.suppress(Exception):
        with history_path.open("rb") as f:
            for raw in f:
                if b'"project"' not in raw:
                    continue
                with contextlib.suppress(Exception):
                    entry = _json.loads(raw)
                    project = entry.get("project", "")
                    foreign_home = _home_from_project_path(project) if isinstance(project, str) else None
                    if foreign_home and not project.startswith(local_home):
                        return foreign_home
    return None


def translate_history_jsonl(verbose: bool = False) -> int:
    """Translate foreign home paths in ~/.claude/history.jsonl project fields.

    CC validates each history entry's project path against the filesystem.
    Entries with Mac paths on the server cause synced conversations to flash
    then disappear in the picker. This replaces foreign home prefixes in the
    project field with the local home path.

    Returns the number of byte-level replacements made (0 = nothing changed).
    """
    history_path = Path.home() / ".claude" / "history.jsonl"
    if not history_path.exists():
        return 0

    foreign_home = _detect_foreign_home_in_history(history_path)
    if not foreign_home:
        return 0

    local_home = str(Path.home())
    content = history_path.read_bytes()
    updated = translate_cwd_paths(content, foreign_home)

    if updated == content:
        return 0

    foreign_raw = foreign_home.encode()
    foreign_json = json.dumps(foreign_home)[1:-1].encode()
    count = content.count(foreign_json)
    if foreign_json != foreign_raw:
        count += content.count(foreign_raw)
    history_path.write_bytes(updated)
    if verbose:
        _out.emit(
            Tag.SYNC,
            "translate",
            f"  translate history.jsonl: {count} project paths updated ({foreign_home} → {local_home})",
        )
    return count


def replicate_history_to_worktrees(verbose: bool = False) -> int:
    """Add worktree-translated entries to history.jsonl for projects with active worktrees.

    CC's /resume picker filters conversations by matching the `project` field in
    history.jsonl against the current session's working directory. When a session
    runs inside a worktree (e.g. /home/user/projects/myproject/.worktrees/myproject-1),
    history entries with project=/home/user/projects/myproject won't match.

    This function finds main-project history entries and creates copies with
    project paths rewritten to each active worktree path, so conversations
    appear in the /resume picker for worktree sessions.

    Only adds entries if they don't already exist. Safe to run multiple times.

    Returns the number of entries added.
    """
    import json as _json

    history_path = Path.home() / ".claude" / "history.jsonl"
    if not history_path.exists():
        return 0

    from .config import _get_projects_dir

    projects_base = _get_projects_dir()
    entries = history_path.read_text().strip().split("\n")
    existing_projects = set()
    main_entries_by_project: dict[str, list[str]] = {}

    for line in entries:
        if not line:
            continue
        with contextlib.suppress(Exception):
            d = _json.loads(line)
            proj = d.get("project", "")
            existing_projects.add(proj)
            # Collect main project entries (not worktree entries)
            if (
                proj
                and "/projects/" in _canonical_path(proj)
                and "--worktrees-" not in proj
                and not _is_worktree_path(proj)
            ):
                main_entries_by_project.setdefault(proj, []).append(line)

    new_entries = []
    for main_cwd, lines in main_entries_by_project.items():
        # Find the project name from the path
        project_name = _canonical_path(main_cwd).rstrip("/").rsplit("/", 1)[-1]
        project_path = projects_base / project_name
        if not project_path.is_dir():
            continue

        worktrees_dir = project_path / ".worktrees"
        if not worktrees_dir.is_dir():
            continue

        for wt in worktrees_dir.iterdir():
            if not wt.is_dir() or not (wt / ".git").exists():
                continue
            wt_cwd = str(wt)
            if wt_cwd in existing_projects:
                continue  # Already have entries for this worktree

            for line in lines:
                translated = _replace_serialized_path(line, main_cwd, wt_cwd)
                if translated != line:
                    new_entries.append(translated)

            existing_projects.add(wt_cwd)  # Prevent duplicates across iterations

    if new_entries:
        with history_path.open("a") as f:
            for entry in new_entries:
                f.write(entry + "\n")
        if verbose:
            _out.emit(Tag.SYNC, "translate", f"  replicate history: {len(new_entries)} worktree entries added")

    return len(new_entries)


def purge_phantom_history_entries(verbose: bool = False) -> int:
    """Remove phantom worktree entries from history.jsonl.

    ``replicate_history_to_worktrees`` (now removed from the sync pipeline)
    used to copy every main-project history entry into worktree-path variants
    on each pull.  These phantom entries cause the conversation picker to show
    main-project conversations inside worktree sessions, then fail to load them
    because the JSONL files live in the main CC directory, not the worktree CC
    directory.

    A phantom entry is a history.jsonl line whose ``project`` field is a
    worktree path AND whose ``sessionId`` also appears under a main-project
    path.  Genuine worktree-initiated conversations (created by CC with the
    worktree CWD) are not phantoms — their UUIDs only exist under the worktree
    path.

    Returns the number of entries removed.
    """
    import json as _json

    history_path = Path.home() / ".claude" / "history.jsonl"
    if not history_path.exists():
        return 0

    lines = history_path.read_text().strip().split("\n")

    # Collect UUIDs that appear in *main-project* entries (not worktrees).
    main_project_uuids: set[str] = set()
    for line in lines:
        if not line:
            continue
        with contextlib.suppress(Exception):
            d = _json.loads(line)
            proj = d.get("project", "")
            if proj and not _is_worktree_path(proj) and "--worktrees-" not in proj:
                session_id = d.get("sessionId", "")
                if session_id:
                    main_project_uuids.add(session_id)

    kept: list[str] = []
    removed = 0
    for line in lines:
        if not line:
            continue
        with contextlib.suppress(Exception):
            d = _json.loads(line)
            proj = d.get("project", "")
            session_id = d.get("sessionId", "")
            if (_is_worktree_path(proj) or "--worktrees-" in proj) and session_id in main_project_uuids:
                removed += 1
                continue
        kept.append(line)

    if removed:
        history_path.write_text("\n".join(kept) + "\n" if kept else "")
        if verbose:
            _out.emit(Tag.SYNC, "translate", f"  purge phantom history: {removed} phantom worktree entries removed")

    return removed


def retranslate_project_jsonls(verbose: bool = False, local_projects_root: Path | None = None) -> int:
    """Translate foreign home paths in-place in all conversation JSONL files.

    Fixes files that were synced before path translation was implemented,
    or files that were skipped due to divergence detection (fast_forward_local).
    CC reads cwd/project fields from conversation JSONL files when building the
    picker — untranslated Mac paths cause entries to flash then disappear.

    Returns the number of files translated.
    """
    cc_projects_dir = _cc_projects_dir()
    if not cc_projects_dir.exists():
        return 0

    local_projects_root = local_projects_root or Path.home() / "projects"
    count = 0
    for jsonl_path in cc_projects_dir.rglob("*.jsonl"):
        if not jsonl_path.is_file():
            continue
        content = jsonl_path.read_bytes()
        updated = rewrite_transcript_for_local_projects(content, local_projects_root)
        # Preserve support for older transcript records that only stored a
        # ``project`` field. New cwd/originalCwd rewrites above use the safer
        # line-level migration helper.
        if updated == content:
            foreign_home = _detect_foreign_home(jsonl_path)
            if foreign_home:
                updated = translate_cwd_paths(content, foreign_home)
        if updated != content:
            jsonl_path.write_bytes(updated)
            count += 1
            if verbose:
                _out.emit(Tag.SYNC, "translate", f"  retranslate: {jsonl_path.relative_to(cc_projects_dir)}")
    return count


def apply_pull_files(
    staging_dir: Path,
    cc_projects_dir: Path,
    local_prefix: str,
    memories_only: bool,
    verbose: bool,
    dry_run: bool,
    prefer_remote: bool = False,
    local_projects_root: Path | None = None,
) -> dict:
    """Apply files from staging_dir to cc_projects_dir.

    Returns:
      conflicts: list of conflict description strings
      applied_count: int
    """
    conflicts: list[str] = []
    conflict_events: list[dict[str, str]] = []
    applied_count = 0
    # Files where staging should be overwritten with local to prevent re-detection.
    # Populated during divergence handling; committed to staging after apply loop.
    staging_to_overwrite: list[tuple[Path, Path]] = []  # (local_src, staging_dst)
    # Staging files already written directly (e.g. LLM merge) that need git commit.
    staging_to_commit: list[Path] = []
    # Bare project names (staging dir names) that had at least one file applied.
    updated_bare_names: set[str] = set()
    local_projects_root = local_projects_root or Path.home() / "projects"

    _assert_safe_staging_path(staging_dir, staging_dir)
    for staging_project_dir in sorted(staging_dir.iterdir()):
        if staging_project_dir.name.startswith(".") or staging_project_dir.name == "tasks":
            continue
        _assert_safe_staging_path(staging_project_dir, staging_dir)
        if not staging_project_dir.is_dir():
            continue

        bare_name = staging_project_dir.name
        cc_dir_name = denormalize_project_name(bare_name, local_prefix)
        cc_project_dir = cc_projects_dir / cc_dir_name

        # If this is a worktree CC dir, only apply JSONL files whose customTitle
        # matches the worktree session name. This prevents contamination from
        # spreading via the staging repo if the push side ever stages foreign files.
        wt_name = _wt_name_from_bare_name(bare_name)

        for src in staging_project_dir.rglob("*"):
            _assert_safe_staging_path(src, staging_dir)
            if not src.is_file():
                continue
            rel = src.relative_to(staging_project_dir)
            if not should_sync_file(rel, memories_only):
                continue

            # Worktree-dir JSONL guard: skip files that don't belong here.
            if wt_name and is_jsonl_file(src) and len(rel.parts) == 1:
                title = _jsonl_custom_title(src)
                if title != wt_name:
                    continue  # Foreign or untitled session — skip

            dst = cc_project_dir / rel

            if is_jsonl_file(src):
                divergence = detect_jsonl_divergence(dst, src, local_projects_root)
                if divergence == "identical":
                    continue
                if divergence == "fast_forward_remote":
                    if not dry_run:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        _write_jsonl_translated(src, dst, local_projects_root, staging_dir)
                    applied_count += 1
                    updated_bare_names.add(bare_name)
                    if verbose:
                        _out.emit(Tag.SYNC, "pull", f"  apply (ff): {bare_name}/{rel}")
                elif divergence == "fast_forward_local":
                    if verbose:
                        _out.emit(Tag.SYNC, "pull", f"  skip (local ahead): {bare_name}/{rel}")
                elif divergence == "diverged":
                    if prefer_remote:
                        if not dry_run:
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            _write_jsonl_translated(src, dst, local_projects_root, staging_dir)
                        applied_count += 1
                        updated_bare_names.add(bare_name)
                        if verbose:
                            _out.emit(Tag.SYNC, "pull", f"  apply (prefer-remote): {bare_name}/{rel}")
                    else:
                        ts = time.strftime("%Y-%m-%dT%H-%M-%S", time.gmtime())
                        conflict_name = f"conflict-{ts}.jsonl"
                        conflict_path = CONFLICT_DIR / bare_name / conflict_name
                        if not dry_run:
                            conflict_path.parent.mkdir(parents=True, exist_ok=True)
                            _copy_staging_file(src, conflict_path, staging_dir)
                        conflict_str = f"jsonl  {bare_name}/{rel.name} — remote saved as {conflict_path}"
                        conflicts.append(conflict_str)
                        conflict_events.append(
                            {
                                "path": f"{bare_name}/{rel}",
                                "direction": "remote_to_local",
                                "classification": "jsonl_diverged",
                                "artifact": str(conflict_path),
                            }
                        )
                        _out.emit(
                            Tag.SYNC,
                            "pull",
                            f"JSONL CONFLICT: {bare_name}/{rel.name} — remote version saved as {conflict_name}",
                            err=True,
                        )
                        # Queue staging update: overwrite staging with local so future
                        # pulls don't re-detect the same divergence and fire again.
                        if dst.exists():
                            staging_to_overwrite.append((dst, src))
            else:
                # Memory or other text file — skip if identical, then check for git conflict markers
                if dst.exists() and file_hash(src) == file_hash(dst):
                    continue

                content = _read_staging_bytes(src, staging_dir).decode(errors="replace")
                has_conflict_markers = _has_conflict_markers(content)

                if has_conflict_markers:
                    # Attempt LLM auto-merge before saving a conflict file.
                    merged = _llm_merge_memory_conflict(content, src.name) if not dry_run else None
                    if merged is not None:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_text(merged, encoding="utf-8")
                        _write_staging_text(src, merged, staging_dir)  # Update staging file
                        staging_to_commit.append(src)  # Track for git commit+push
                        applied_count += 1
                        updated_bare_names.add(bare_name)
                        if verbose:
                            _out.emit(Tag.SYNC, "pull", f"  auto-merged: {bare_name}/{rel}")
                    else:
                        conflict_path = CONFLICT_DIR / bare_name / rel.with_suffix(rel.suffix + ".conflict")
                        if not dry_run:
                            conflict_path.parent.mkdir(parents=True, exist_ok=True)
                            _copy_staging_file(src, conflict_path, staging_dir)
                        conflict_str = f"memory {bare_name}/{rel} — .conflict file written"
                        conflicts.append(conflict_str)
                        conflict_events.append(
                            {
                                "path": f"{bare_name}/{rel}",
                                "direction": "remote_to_local",
                                "classification": "memory_merge_markers_unresolved",
                                "artifact": str(conflict_path),
                            }
                        )
                        _out.emit(
                            Tag.SYNC,
                            "pull",
                            f"CONFLICT: {bare_name}/{rel} — resolve manually with: ai sync resolve",
                            err=True,
                        )
                        # Queue staging update: overwrite the marker-laden staging file with
                        # the local version so future pulls don't re-detect the same conflict.
                        if dst.exists():
                            staging_to_overwrite.append((dst, src))
                else:
                    if not dry_run:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        _copy_staging_file(src, dst, staging_dir)
                    applied_count += 1
                    updated_bare_names.add(bare_name)
                    if verbose:
                        _out.emit(Tag.SYNC, "pull", f"  apply: {bare_name}/{rel}")

    # After applying files to main CC project dirs, replicate JSONL files to
    # any active worktree CC dirs with translated cwd paths. This lets CC sessions
    # running inside worktrees see conversations that were synced from the other machine.
    if not memories_only and not dry_run:
        wt_count = _replicate_to_worktrees(cc_projects_dir, local_prefix, verbose)
        applied_count += wt_count
        # Note: clean_worktree_cc_dirs is not called here automatically.
        # It is a one-time cleanup tool exposed as `ai sync cleanup`.
        # Running it on every pull would remove files placed by repair_worktree_cc_dir
        # before the user has had a chance to extend them by resuming the conversation.

    return {
        "conflicts": conflicts,
        "conflict_events": conflict_events,
        "applied_count": applied_count,
        "staging_to_overwrite": staging_to_overwrite,
        "staging_to_commit": staging_to_commit,
        "updated_bare_names": updated_bare_names,
    }


def apply_task_files(staging_dir: Path, cc_tasks_dir: Path, verbose: bool, dry_run: bool) -> int:
    """Apply staged task JSON files into their matching CC task namespaces."""
    staging_tasks_dir = staging_dir / "tasks"
    applied = 0
    if not staging_tasks_dir.is_dir():
        return applied
    for namespace in sorted(staging_tasks_dir.iterdir()):
        if not namespace.is_dir() or namespace.name.startswith("."):
            continue
        for src in sorted(namespace.glob("*.json")):
            dst = cc_tasks_dir / namespace.name / src.name
            if dst.exists() and file_hash(src) == file_hash(dst):
                continue
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            applied += 1
            if verbose:
                _out.emit(Tag.SYNC, "pull", f"  apply task: {namespace.name}/{src.name}")
    return applied


def _history_line_identity(line: str) -> tuple[str, str]:
    """Return the de-duplication key for one history JSONL line."""
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return ("line", line)
    if isinstance(entry, dict) and "sessionId" in entry and "timestamp" in entry:
        return ("event", json.dumps((entry["sessionId"], entry["timestamp"]), sort_keys=True))
    return ("line", line)


def _history_line_timestamp(line: str) -> float | None:
    """Return a sortable timestamp for one history line when available."""
    try:
        entry = json.loads(line)
        timestamp = entry.get("timestamp") if isinstance(entry, dict) else None
        if isinstance(timestamp, bool) or timestamp is None:
            return None
        return float(timestamp)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _merge_history_lines(target_content: str, staged_content: str) -> str:
    """Union independent history entries and order timestamped entries chronologically."""
    seen: set[tuple[str, str]] = set()
    merged: list[tuple[str, float | None, int]] = []
    for line in [*target_content.splitlines(), *staged_content.splitlines()]:
        identity = _history_line_identity(line)
        if identity in seen:
            continue
        seen.add(identity)
        merged.append((line, _history_line_timestamp(line), len(merged)))

    ordered = sorted(merged, key=lambda item: (item[1] is None, item[1] or 0, item[2]))
    return "".join(f"{line}\n" for line, _, _ in ordered)


# This history-only path also excludes shell snapshots and ~/.claude.json/settings.json.
def apply_history_file(staging_dir: Path, history_path: Path, dry_run: bool) -> int:
    """Union the staged and local CC resume-history indexes without data loss."""
    src = staging_dir / "history.jsonl"
    if not src.is_file():
        return 0
    target_content = history_path.read_text() if history_path.is_file() else ""
    merged_content = _merge_history_lines(target_content, src.read_text())
    if merged_content == target_content:
        return 0
    if not dry_run:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(merged_content)
    return 1


def _find_project_worktrees(project_path: Path) -> list[Path]:
    """Find active git worktree directories for a project.

    Returns a list of worktree absolute paths (e.g. /home/user/projects/myproject/.worktrees/myproject-1).
    """
    worktrees_dir = project_path / ".worktrees"
    if not worktrees_dir.is_dir():
        return []
    return [d for d in worktrees_dir.iterdir() if d.is_dir() and (d / ".git").exists()]


def _git_is_clean(path: Path) -> bool:
    """Return whether a repository working tree has no uncommitted changes."""
    result = subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        check=False,
    )
    return result.returncode == 0 and not result.stdout.strip()


def _git_pull_rebase(path: Path) -> tuple[bool, str]:
    """Run git pull --rebase at path. Retained for direct library callers only."""
    result = subprocess.run(
        ["git", "-C", str(path), "pull", "--rebase"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        check=False,
    )
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def _git_stash_pull_pop(path: Path) -> tuple[bool, str]:
    """Stash, pull --rebase, and restore local changes for a direct library caller."""
    output: list[str] = []
    stash = subprocess.run(
        ["git", "-C", str(path), "stash", "push", "-m", "ai-sync auto-stash"],
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    output.append(stash.stdout.strip())
    if stash.returncode != 0:
        return False, "\n".join(output)
    pull = subprocess.run(
        ["git", "-C", str(path), "pull", "--rebase"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        check=False,
    )
    output.append(pull.stdout.strip())
    pop = subprocess.run(
        ["git", "-C", str(path), "stash", "pop"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        check=False,
    )
    output.append(pop.stdout.strip())
    return pull.returncode == 0 and pop.returncode == 0, "\n".join(part for part in output if part)


def _cc_session_state_for_worktree(project_name: str, wt_dir: Path) -> str | None:
    """Return an active/idle Claude Code state for a worktree, if one is known.

    The worktree directory is the session's title and its tmux session is that title
    with the engine prefix, whatever the title ends in. The target is exact (``=``): a
    bare name is a unique-prefix match in tmux.
    """
    del project_name
    session_name = f"=c-{wt_dir.name}"
    has_session = subprocess.run(tmux_binary.argv("has-session", "-t", session_name), capture_output=True, check=False)
    if has_session.returncode != 0:
        return None
    pane = subprocess.run(
        tmux_binary.argv("list-panes", "-t", session_name, "-F", "#{pane_pid}"),
        capture_output=True,
        text=True,
        check=False,
    )
    if pane.returncode != 0 or not pane.stdout.strip():
        return "idle"
    pane_pid = pane.stdout.strip().split()[0]
    claude = subprocess.run(["pgrep", "-P", pane_pid, "claude"], capture_output=True, text=True, check=False)
    if claude.returncode != 0 or not claude.stdout.strip():
        return "idle"
    state = subprocess.run(
        ["ps", "-o", "state=", "-p", claude.stdout.strip().split()[0]],
        capture_output=True,
        text=True,
        check=False,
    )
    return "active" if state.stdout.strip().startswith("R") else "idle"


def sync_repos(updated_bare_names: set[str], projects_dir: Path, verbose: bool) -> None:
    """Synchronize repositories for an explicit library caller.

    ``sync_pull`` deliberately does not call this function: session-state sync
    must never initiate source-code changes.  It remains for compatibility with
    callers that explicitly choose to run normal git operations themselves.
    """
    project_names = {bare.split("--worktrees-", 1)[0] for bare in updated_bare_names}
    for project_name in sorted(project_names):
        project_path = projects_dir / project_name
        if (
            not project_path.is_dir()
            or subprocess.run(
                ["git", "-C", str(project_path), "rev-parse", "--git-dir"],
                capture_output=True,
                env=_git_env(),
                check=False,
            ).returncode
        ):
            continue
        if _git_is_clean(project_path):
            ok, output = _git_pull_rebase(project_path)
            if ok:
                _out.emit(Tag.SYNC, "pull", f"  sync-repos: pulled {project_name}")
            else:
                _out.emit(Tag.SYNC, "pull", f"  sync-repos: pull failed for {project_name}: {output}", err=True)
        else:
            ok, output = _git_stash_pull_pop(project_path)
            if ok:
                _out.emit(
                    Tag.SYNC,
                    "pull",
                    f"  sync-repos: stash+pulled {project_name} (main tree had local changes)",
                    err=True,
                )
            else:
                _out.emit(Tag.SYNC, "pull", f"  sync-repos: stash+pull failed for {project_name}: {output}", err=True)
        for worktree in _find_project_worktrees(project_path):
            if _git_is_clean(worktree):
                ok, output = _git_pull_rebase(worktree)
                if ok:
                    _out.emit(Tag.SYNC, "pull", f"  sync-repos: pulled {project_name}/{worktree.name}")
                else:
                    _out.emit(
                        Tag.SYNC,
                        "pull",
                        f"  sync-repos: pull failed for {project_name}/{worktree.name}: {output}",
                        err=True,
                    )
            else:
                state = _cc_session_state_for_worktree(project_name, worktree)
                if state == "active":
                    _out.emit(
                        Tag.SYNC,
                        "pull",
                        f"  sync-repos: skipped {project_name}/{worktree.name} (dirty, CC actively executing)",
                        err=True,
                    )
                elif state == "idle":
                    _out.emit(
                        Tag.SYNC,
                        "pull",
                        f"  sync-repos: skipped {project_name}/{worktree.name} (dirty, CC session idle — pull manually when ready)",
                    )
                else:
                    _out.emit(
                        Tag.SYNC,
                        "pull",
                        f"  sync-repos: skipped {project_name}/{worktree.name} (dirty, no active CC session — pull manually when ready)",
                    )


def _replicate_to_worktrees(
    cc_projects_dir: Path,
    local_prefix: str,
    verbose: bool,
) -> int:
    """Replicate JSONL conversation files from main CC project dirs to worktree CC dirs.

    For each project that has git worktrees, copies JSONL files from the main CC project
    directory to each worktree's CC directory, translating the `cwd` field inside the
    JSONL to match the worktree path. This is necessary because CC keys conversations
    to the exact cwd path, and worktrees have a different path than the main project.

    Also copies session lock directories (uuid dirs) needed for /resume metadata.

    Returns the number of files replicated.
    """

    from .config import _get_projects_dir

    projects_base = _get_projects_dir()
    count = 0

    for cc_dir in sorted(cc_projects_dir.iterdir()):
        if not cc_dir.is_dir():
            continue

        bare_name = normalize_project_path(cc_dir.name, local_prefix)
        if bare_name is None:
            continue

        # Skip worktree CC dirs themselves (they contain '--worktrees-' in the name)
        if "--worktrees-" in bare_name:
            continue

        # Find the actual project directory on disk
        project_path = projects_base / bare_name
        if not project_path.is_dir():
            continue

        worktrees = _find_project_worktrees(project_path)
        if not worktrees:
            continue

        main_cwd = str(project_path)

        for wt_path in worktrees:
            # Derive the CC dir name for this worktree
            wt_cc_name = local_prefix + bare_name + "--worktrees-" + wt_path.name
            wt_cc_dir = cc_projects_dir / wt_cc_name
            wt_cc_dir.mkdir(parents=True, exist_ok=True)
            wt_cwd = str(wt_path)

            # Worktree name is the directory name (e.g. "session-5" from .worktrees/session-5)
            wt_session_name = wt_path.name

            # Copy and translate JSONL files — only those belonging to this worktree's session.
            # Match criterion: customTitle field must equal the worktree session name.
            # This is set by `ai c N` via --name flag and is the authoritative identifier.
            # cwd-based matching is intentionally removed: translated cwd copies could
            # false-positive match, and titles are a more reliable discriminator.
            for src in cc_dir.glob("*.jsonl"):
                dst = wt_cc_dir / src.name
                if dst.exists() and not dst.is_symlink():
                    # Don't overwrite the worktree's own conversations
                    continue

                # Only replicate sessions explicitly named for this worktree
                if _jsonl_custom_title(src) != wt_session_name:
                    continue

                # Read, translate cwd, write
                content = src.read_bytes()
                translated = content.replace(
                    f'"cwd":"{main_cwd}"'.encode(),
                    f'"cwd":"{wt_cwd}"'.encode(),
                )
                # Also translate cwd with trailing slash variants
                translated = translated.replace(
                    f'"cwd": "{main_cwd}"'.encode(),
                    f'"cwd": "{wt_cwd}"'.encode(),
                )
                dst.write_bytes(translated)
                count += 1
                if verbose:
                    _out.emit(Tag.SYNC, "pull", f"  replicate to worktree: {bare_name}/{src.name} → {wt_path.name}")

            # Copy session lock directories only for conversations we replicated
            replicated_uuids = {f.stem for f in wt_cc_dir.glob("*.jsonl")}
            for d in cc_dir.iterdir():
                if d.is_dir() and d.name != "memory" and not d.name.endswith(".jsonl"):
                    if d.name not in replicated_uuids:
                        continue  # Only copy lock dirs for replicated conversations
                    wt_d = wt_cc_dir / d.name
                    if not wt_d.exists():
                        shutil.copytree(d, wt_d)
                        if verbose:
                            _out.emit(Tag.SYNC, "pull", f"  replicate dir: {bare_name}/{d.name} → {wt_path.name}")

    return count


def clean_worktree_cc_dirs(
    cc_projects_dir: Path,
    local_prefix: str,
    dry_run: bool = False,
    verbose: bool = False,
) -> tuple[int, int]:
    """Remove stale JSONL copies and orphan lock dirs from worktree CC directories.

    Two categories of stale files are removed:

    1. JSONL duplicates — a JSONL file in a worktree CC dir whose UUID also exists
       in the corresponding main project CC dir AND whose customTitle does not match
       the worktree session name.  These are leftover copies created by old versions
       of ``_replicate_to_worktrees`` before the customTitle filter was introduced.
       Removing them is safe: the originals remain in the main project CC dir.

    2. Orphan lock directories — UUID-named directories in a worktree CC dir with no
       corresponding ``{uuid}.jsonl`` file in the same dir.  CC treats these as
       active sessions and hides the conversation from the /resume picker.

    Returns (removed_jsonl_count, removed_lock_count).
    """
    removed_jsonl = 0
    removed_lock = 0

    if not cc_projects_dir.exists():
        return 0, 0

    for cc_dir in sorted(cc_projects_dir.iterdir()):
        if not cc_dir.is_dir():
            continue
        bare_name = normalize_project_path(cc_dir.name, local_prefix)
        if bare_name is None:
            continue
        wt_name = _wt_name_from_bare_name(bare_name)
        if not wt_name:
            continue  # Not a worktree CC dir

        # Locate the corresponding main project CC dir
        main_bare = bare_name.split("--worktrees-")[0]
        main_cc_dir = cc_projects_dir / (local_prefix + main_bare)
        main_uuids = {f.stem for f in main_cc_dir.glob("*.jsonl")} if main_cc_dir.is_dir() else set()

        # Track which UUIDs have a valid .jsonl in the worktree CC dir (after cleanup)
        valid_uuids: set[str] = set()

        for jsonl_path in sorted(cc_dir.glob("*.jsonl")):
            title = _jsonl_custom_title(jsonl_path)
            if title == wt_name:
                valid_uuids.add(jsonl_path.stem)
                continue  # Correct session — keep

            # Foreign or untitled: remove only if the UUID also exists in the main CC dir
            # (i.e. it is a copy, not a standalone worktree-native conversation) AND
            # the worktree file is not larger than the main copy (which would mean the
            # conversation was resumed and extended in the worktree — keep those).
            if jsonl_path.stem in main_uuids:
                main_copy = (main_cc_dir / jsonl_path.name) if main_cc_dir.is_dir() else None
                wt_size = jsonl_path.stat().st_size
                main_size = main_copy.stat().st_size if (main_copy and main_copy.exists()) else 0
                if wt_size > main_size:
                    # Worktree copy is larger — conversation was continued here, keep it
                    valid_uuids.add(jsonl_path.stem)
                else:
                    if not dry_run:
                        jsonl_path.unlink()
                    removed_jsonl += 1
                    if verbose:
                        _out.emit(
                            Tag.SYNC,
                            "cleanup",
                            f"  rm stale copy: {bare_name}/{jsonl_path.name} (title={title!r}, exists in main)",
                        )
            else:
                # Unique to this worktree — keep it
                valid_uuids.add(jsonl_path.stem)

        # Remove orphan lock directories (UUID dirs with no matching .jsonl)
        for item in sorted(cc_dir.iterdir()):
            if not item.is_dir() or item.name == "memory":
                continue
            # Only consider UUID-looking names (32+ hex chars with dashes)
            if item.name in valid_uuids:
                continue  # Has a matching .jsonl — keep
            if not dry_run:
                shutil.rmtree(item)
            removed_lock += 1
            if verbose:
                _out.emit(Tag.SYNC, "cleanup", f"  rm orphan lock: {bare_name}/{item.name}/")

    return removed_jsonl, removed_lock


def repair_worktree_cc_dir(
    project_name: str,
    wt_name: str,
    cc_projects_dir: Path,
    local_prefix: str,
    dry_run: bool = False,
    verbose: bool = False,
) -> int:
    """Copy all JSONL conversations from a main project CC dir to a worktree CC dir.

    Used when conversations created in the main project context (e.g. on another
    machine without a worktree) need to be accessible from a worktree CC session.

    Translates the ``cwd`` field from the main project path to the worktree path.
    Skips files that already exist in the worktree CC dir (non-destructive).
    Removes orphan lock directories before copying.

    Returns the number of files copied.
    """
    from .config import _get_projects_dir

    projects_base = _get_projects_dir()
    project_path = projects_base / project_name
    if not project_path.is_dir():
        _out.error(Tag.SYNC, "repair", f"project '{project_name}' not found at {project_path}")
        return 0

    wt_path = project_path / ".worktrees" / wt_name
    if not wt_path.is_dir():
        _out.error(Tag.SYNC, "repair", f"worktree '{wt_name}' not found at {wt_path}")
        return 0

    main_cc_name = local_prefix + project_name
    main_cc_dir = cc_projects_dir / main_cc_name
    if not main_cc_dir.is_dir():
        _out.error(Tag.SYNC, "repair", f"no CC dir for '{project_name}' at {main_cc_dir}")
        return 0

    wt_cc_name = local_prefix + project_name + "--worktrees-" + wt_name
    wt_cc_dir = cc_projects_dir / wt_cc_name
    if not dry_run:
        wt_cc_dir.mkdir(parents=True, exist_ok=True)

    main_cwd = str(project_path)
    wt_cwd = str(wt_path)

    # Remove orphan lock dirs first so they don't block resumed conversations
    existing_jsonl = {f.stem for f in wt_cc_dir.glob("*.jsonl")} if wt_cc_dir.is_dir() else set()
    for item in sorted(wt_cc_dir.iterdir()) if wt_cc_dir.is_dir() else []:
        if not item.is_dir() or item.name == "memory":
            continue
        if item.name not in existing_jsonl:
            if not dry_run:
                shutil.rmtree(item)
            if verbose:
                _out.emit(Tag.SYNC, "repair", f"  rm orphan lock: {wt_cc_name}/{item.name}/")

    copied = 0
    for src in sorted(main_cc_dir.glob("*.jsonl")):
        dst = wt_cc_dir / src.name
        if dst.exists() and not dst.is_symlink():
            if verbose:
                _out.emit(Tag.SYNC, "repair", f"  skip (exists): {src.name}")
            continue

        content = src.read_bytes()
        translated = content.replace(
            f'"cwd":"{main_cwd}"'.encode(),
            f'"cwd":"{wt_cwd}"'.encode(),
        )
        translated = translated.replace(
            f'"cwd": "{main_cwd}"'.encode(),
            f'"cwd": "{wt_cwd}"'.encode(),
        )
        if not dry_run:
            dst.write_bytes(translated)
        copied += 1
        if verbose:
            _out.emit(Tag.SYNC, "repair", f"  copy: {src.name} → {wt_cc_name}/")

    if not dry_run:
        _out.emit(Tag.SYNC, "repair", f"repair-worktree: {copied} conversations copied to {wt_cc_name}")
    else:
        _out.emit(Tag.SYNC, "repair", f"repair-worktree (dry-run): would copy {copied} conversations to {wt_cc_name}")
    return copied


# ---------------------------------------------------------------------------
# CC active detection
# ---------------------------------------------------------------------------


def is_cc_active_on_server(remote_host: str) -> bool:
    """Check if any Claude Code process is running on the server via SSH pgrep."""
    result = subprocess.run(
        ["ssh", remote_host, "pgrep", "-f", "claude"],
        capture_output=True,
        timeout=10,
        check=False,
    )
    return result.returncode == 0


def is_cc_active_locally() -> bool:
    """Check if Claude Code is active on this machine."""
    if sys.platform == "win32":
        import psutil

        return any("claude" in (p.info.get("name") or "").lower() for p in psutil.process_iter(["name"]))
    result = subprocess.run(["pgrep", "-f", "claude"], capture_output=True, check=False)
    return result.returncode == 0


# ---------------------------------------------------------------------------
# LLM memory merge
# ---------------------------------------------------------------------------


_CONFLICT_START_RE = re.compile(r"^<<<<<<<(?:[ \t].*)?$", re.MULTILINE)
_CONFLICT_END_RE = re.compile(r"^>>>>>>>(?:[ \t].*)?$", re.MULTILINE)


def _has_conflict_markers(text: str) -> bool:
    """True when text contains a real git conflict hunk: a start AND end marker, each
    anchored to the start of its own line.

    A bare substring search (``"<<<<<<<" in text``) false-positives on prose that
    legitimately quotes marker characters — a memory file about avoiding naive marker
    detection contained an example command with `<<<<<<<`/`>>>>>>>` mid-line, got
    misclassified as conflicted, and its LLM-merge response corrupted it (measured). Git
    always writes a real marker at the start of its own line, e.g. ``<<<<<<< HEAD``.
    """
    return bool(_CONFLICT_START_RE.search(text)) and bool(_CONFLICT_END_RE.search(text))


def _leaves_conflict_marker(text: str) -> bool:
    """True when text still contains ANY unresolved git conflict marker (start or end),
    anchored to line-start. Used to reject an LLM merge response that left the file
    still broken — see :func:`_has_conflict_markers` for why line-anchoring matters."""
    return bool(_CONFLICT_START_RE.search(text)) or bool(_CONFLICT_END_RE.search(text))


def _staged_paths_with_conflict_markers(staging_dir: Path) -> list[str] | None:
    """Return staged paths containing unresolved markers, or None if the index cannot be read."""
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z"],
        cwd=staging_dir,
        capture_output=True,
        env=_GIT_ENV,
        check=False,
    )
    if staged.returncode != 0:
        return None

    marker_paths: list[str] = []
    for raw_path in staged.stdout.split(b"\0"):
        if not raw_path:
            continue
        path = os.fsdecode(raw_path)
        blob = subprocess.run(
            ["git", "show", f":{path}"],
            cwd=staging_dir,
            capture_output=True,
            env=_GIT_ENV,
            check=False,
        )
        if blob.returncode != 0:
            return None
        if _has_conflict_markers(blob.stdout.decode("utf-8", errors="replace")):
            marker_paths.append(path)
    return marker_paths


def _memory_merge_prompt(conflict_content: str, filename: str) -> str:
    return (
        f"You are resolving a git merge conflict in a memory file named '{filename}'.\n"
        "The file has git conflict markers (<<<<<<, =======, >>>>>>>).\n"
        "Merge both versions, preserving ALL information from both sides.\n"
        "Rules:\n"
        "- Keep ALL entries from both the HEAD (<<<<<<) and incoming (>>>>>>>) sections.\n"
        "- For duplicate keys with different values, prefer the HEAD version (local machine).\n"
        "- Remove ALL conflict markers from the output.\n"
        "- Preserve original structure, headings, and markdown formatting.\n"
        "- Output ONLY the merged file content. No explanation, no preamble.\n\n"
        f"{conflict_content}"
    )


def _codex_merge_memory_conflict(conflict_content: str, filename: str) -> str | None:
    """Use Codex (``cx mechanical``) to resolve git conflict markers in a memory markdown file.

    Primary merge path — no API key required, since it goes through this fleet's
    existing Codex delegation wrapper rather than calling an LLM API directly.
    Returns merged content without conflict markers, or None if merge fails
    (cx unavailable, non-zero exit, subprocess error, or the output still
    carries markers), so the caller can fall back to the Gemini path.
    """
    cx_path = shutil.which("cx")
    if cx_path is None:
        fallback = Path.home() / ".claude" / "bin" / "cx"
        if not fallback.exists():
            return None
        cx_path = str(fallback)

    prompt = _memory_merge_prompt(conflict_content, filename)
    try:
        result = subprocess.run(
            [cx_path, "mechanical", "--effort", "low", "-C", str(Path.cwd()), prompt],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if result.returncode != 0:
        return None
    merged = result.stdout
    if not merged or _leaves_conflict_marker(merged):
        return None  # cx failed to resolve all markers
    return merged


def _gemini_merge_memory_conflict(conflict_content: str, filename: str) -> str | None:
    """Use Gemini Flash to resolve git conflict markers in a memory markdown file.

    Fallback merge path, used only when the Codex path is unavailable or fails.
    Returns merged content without conflict markers, or None if merge fails
    (no API key, network error, or LLM left markers in the output).
    """
    import os

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None

    try:
        from google import genai  # type: ignore

        client = genai.Client(api_key=api_key)
        prompt = _memory_merge_prompt(conflict_content, filename)
        response = client.models.generate_content(model="gemini-2.0-flash", contents=prompt)
        merged = response.text
        if not merged or _leaves_conflict_marker(merged):
            return None  # LLM failed to resolve all markers
        return merged
    except Exception:
        return None


def _llm_merge_memory_conflict(conflict_content: str, filename: str) -> str | None:
    """Resolve git conflict markers in a memory markdown file.

    Tries Codex (``cx mechanical``) first — this fleet's standard delegation
    path, which needs no extra credentials in the invoking shell — and falls
    back to Gemini only when the Codex path is unavailable or fails.

    Content with no genuine (line-anchored) conflict markers is returned
    unchanged without ever reaching an LLM: there is nothing to resolve, and
    sending it anyway risks a nonsensical response corrupting the file.
    """
    if not _has_conflict_markers(conflict_content):
        return conflict_content
    merged = _codex_merge_memory_conflict(conflict_content, filename)
    if merged is not None:
        return merged
    return _gemini_merge_memory_conflict(conflict_content, filename)


# ---------------------------------------------------------------------------
# Conflict notification
# ---------------------------------------------------------------------------


def notify_conflicts(conflicts: list[str], events: list[dict[str, str]] | None = None) -> None:
    """Notify about conflicts and append structured, diagnosable event records.

    ``events`` is supplied by ``apply_pull_files`` at the point the conflict is
    classified.  The fallback retains useful logs for programmatic callers that
    only have legacy display strings.

    Nothing to report is a no-op — no notification, no log file.  The log is
    written *before* the notification so the remedy the notification names
    always exists by the time the user can act on it.
    """
    if not conflicts:
        return

    if events is None:
        events = [
            {
                "path": conflict,
                "direction": "unknown",
                "classification": "unclassified_legacy_caller",
                "artifact": "",
            }
            for conflict in conflicts
        ]

    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    CONFLICT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with CONFLICT_LOG.open("a", encoding="utf-8") as log:
        for event in events:
            log.write(
                json.dumps(
                    {"event": "sync_conflict", "timestamp": timestamp, **event},
                    sort_keys=True,
                )
                + "\n"
            )

    summary = ", ".join(conflicts[:3])
    if len(conflicts) > 3:
        summary += f" (+{len(conflicts) - 3} more)"

    result = notify_desktop(
        "ai sync: conflict detected",
        f"{summary}\nReview .conflict files or check {_home_relative(CONFLICT_LOG)}",
        feature="build",
        macos_banner_only=True,
    )
    if result is not None and not result.success:
        _out.warning(Tag.SYNC, "notify", f"conflict notification not posted: {result.error}")


# ---------------------------------------------------------------------------
# git push helpers
# ---------------------------------------------------------------------------

_PUSH_TIMEOUT = 300  # 5 minutes — large first push can take time


def _push_to_remote(staging_dir: Path, verbose: bool) -> bool:
    """Push staging repo to remote. Retries after pull --rebase on rejection. Returns True on success."""
    res = subprocess.run(
        ["git", "push", "origin", "HEAD:main"],
        cwd=staging_dir,
        capture_output=True,
        text=True,
        timeout=_PUSH_TIMEOUT,
        env=_GIT_ENV,
        check=False,
    )
    if res.returncode == 0:
        return True

    # Non-fast-forward: pull --rebase then retry
    if "non-fast-forward" in res.stderr or "rejected" in res.stderr:
        # Abort any stale rebase left by a previous interrupted push
        rebase_merge = staging_dir / ".git" / "rebase-merge"
        rebase_apply = staging_dir / ".git" / "rebase-apply"
        if rebase_merge.exists() or rebase_apply.exists():
            subprocess.run(
                ["git", "rebase", "--abort"],
                cwd=staging_dir,
                capture_output=True,
                env=_GIT_ENV,
                check=False,
            )

        rebase = subprocess.run(
            ["git", "pull", "--rebase", "origin", "main"],
            cwd=staging_dir,
            capture_output=True,
            text=True,
            timeout=60,
            env=_GIT_ENV,
            check=False,
        )
        if rebase.returncode != 0:
            # A real content conflict (not just a stale rebase) leaves the repo
            # mid-rebase. Abort it so the caller — which may swallow this
            # False return (e.g. the pre-pull memory push is non-fatal) —
            # doesn't leave the staging repo in a broken interrupted state
            # for the next git operation to trip over.
            subprocess.run(
                ["git", "rebase", "--abort"],
                cwd=staging_dir,
                capture_output=True,
                env=_GIT_ENV,
                check=False,
            )
            _out.error(Tag.SYNC, "push", f"git pull --rebase failed: {rebase.stderr}")
            return False
        res2 = subprocess.run(
            ["git", "push", "origin", "HEAD:main"],
            cwd=staging_dir,
            capture_output=True,
            text=True,
            timeout=_PUSH_TIMEOUT,
            env=_GIT_ENV,
            check=False,
        )
        if res2.returncode == 0:
            return True
        _out.emit(Tag.SYNC, "push", f"Error pushing to remote after rebase: {res2.stderr}", err=True)
        return False

    _out.emit(Tag.SYNC, "push", f"Error pushing to remote: {res.stderr}", err=True)
    return False


def _remote_newer_files(staging_dir: Path) -> list[str]:
    """Return relative paths of tracked files where remote has a newer commit than local HEAD.

    Fetches origin first. Files that are new (untracked) are skipped — they have
    no remote version to conflict with. Returns an empty list if remote cannot
    be reached (guard is non-fatal on network error).
    """
    fetch = _git(["fetch", "origin"], staging_dir, check=False)
    if fetch.returncode != 0:
        return []  # Can't reach remote — skip guard

    # Get files that are modified relative to HEAD (M = modified tracked file)
    status = _git(["status", "--porcelain"], staging_dir, check=False)
    if status.returncode != 0:
        return []

    modified: list[str] = []
    for line in status.stdout.decode().splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        # Working-tree modified (unstaged) — "staged" shows in index col, but
        # stage_project_files uses shutil.copy2 without git-add, so changes
        # appear as unstaged modifications or new untracked files.
        # ' M' = modified in working tree; 'MM' = modified in both.
        # 'AM' / ' M' etc. — skip '??' (untracked/new).
        if xy == "??":
            continue  # New file — no remote version to conflict with
        path = line[3:].strip()
        if path:
            modified.append(path)

    if not modified:
        return []

    newer: list[str] = []
    for rel in modified:
        remote_ts_raw = (
            _git(
                ["log", "-1", "--format=%ct", "origin/main", "--", rel],
                staging_dir,
                check=False,
            )
            .stdout.decode()
            .strip()
        )

        if not remote_ts_raw:
            continue  # File not on remote yet — no conflict

        local_ts_raw = (
            _git(
                ["log", "-1", "--format=%ct", "HEAD", "--", rel],
                staging_dir,
                check=False,
            )
            .stdout.decode()
            .strip()
        )

        remote_ts = int(remote_ts_raw)
        local_ts = int(local_ts_raw) if local_ts_raw else 0

        if remote_ts > local_ts:
            newer.append(rel)

    return newer


# ---------------------------------------------------------------------------
# Pre-pull memory push
# ---------------------------------------------------------------------------


def _pre_pull_push_memories(cfg: SyncConfig, cc_projects_dir: Path, verbose: bool) -> None:
    """Stage and push local memory files before applying a pull.

    Without this, remote changes silently overwrite any local memory edits that
    haven't been pushed yet (the Stop-hook push only fires on session end). By
    pushing memories first, git can detect true conflicts and produce conflict
    markers instead of blindly overwriting.

    Non-fatal — if anything fails the pull still proceeds.
    """
    try:
        result = stage_project_files(
            staging_dir=cfg.staging_dir,
            cc_projects_dir=cc_projects_dir,
            local_prefix=cfg.local_prefix,
            memories_only=True,
            verbose=False,
            dry_run=False,
        )
        committed = git_commit_staged(
            staging_dir=cfg.staging_dir,
            source_machine=cfg.source_machine,
            project_names=result["project_names"],
            memory_count=result["memory_count"],
            jsonl_count=0,
            total_count=result["memory_count"],
        )
        if committed:
            _push_to_remote(cfg.staging_dir, verbose=False)
            if verbose:
                _out.emit(Tag.SYNC, "pull", f"  pre-pull: pushed {result['memory_count']} local memory file(s)")
    except Exception as exc:
        _out.warning(
            Tag.SYNC,
            "pull",
            f"Could not push local memory files before the pull ({exc}). "
            "Proceeding: a local memory edit that was never pushed may be overwritten.",
        )


# ---------------------------------------------------------------------------
# Dream safety guard
# ---------------------------------------------------------------------------


def _wait_for_dream_completion(verbose: bool) -> None:
    """Wait for the watcher-owned dream marker to clear before staging memory.

    NATS completion events are lossy for this purpose: a write can settle in
    the interval between detecting it and subscribing.  The memory watcher now
    writes an on-disk marker before publishing ``dream.started`` and removes it
    only after the debounce settles, making the guard race-free and independent
    of NATS availability.
    """
    state_path = _dream_state_path()
    if not state_path.exists():
        _wait_for_dream_completion_legacy(verbose)
        return

    try:
        from .config import _pid_alive

        writer_pid = int(state_path.read_text(encoding="utf-8").strip())
        if not _pid_alive(writer_pid):
            state_path.unlink(missing_ok=True)
            return
    except (OSError, ValueError):
        return

    if verbose:
        _out.emit(Tag.SYNC, "push", "Dream write detected — waiting for completion (up to 30s)...")
    deadline = time.monotonic() + _DREAM_GUARD_TIMEOUT_SECONDS
    while state_path.exists() and time.monotonic() < deadline:
        time.sleep(_DREAM_GUARD_POLL_SECONDS)

    if verbose:
        if state_path.exists():
            _out.emit(Tag.SYNC, "push", "Dream wait timed out after 30s — proceeding anyway.")
        else:
            _out.emit(Tag.SYNC, "push", "Dream completed — proceeding with sync push.")


def _wait_for_dream_completion_legacy(verbose: bool) -> None:
    """Use the pre-marker NATS guard for an older running memory watcher.

    A watcher upgraded with this release always creates ``memory-dream-active``
    first.  This fallback lets a sync invocation coexist safely with a watcher
    that has not yet been restarted; it is removed from the normal path once the
    marker exists.
    """
    import asyncio

    from .event_bus import open_bus

    with contextlib.suppress(Exception):
        pid_path = _pid_file_path("memory-watch")
        if not pid_path.exists():
            return
        bus = open_bus()

        async def check() -> None:
            if not await bus.connect():
                return
            cc_projects = Path.home() / ".claude" / "projects"
            recent_write = False
            if cc_projects.exists():
                now = time.time()
                for memory_file in cc_projects.rglob("MEMORY.md"):
                    with contextlib.suppress(Exception):
                        if now - memory_file.stat().st_mtime < 5.0:
                            recent_write = True
                            break
            if not recent_write:
                await bus.close()
                return
            if verbose:
                _out.emit(Tag.SYNC, "push", "Dream write detected — waiting for completion (up to 30s)...")
            completed = asyncio.Event()

            async def on_completed(_data) -> None:
                completed.set()

            listener = asyncio.create_task(bus.subscribe("memory.dream.completed", on_completed))
            await asyncio.wait({listener}, timeout=0)
            try:
                await asyncio.wait_for(completed.wait(), timeout=_DREAM_GUARD_TIMEOUT_SECONDS)
                if verbose:
                    _out.emit(Tag.SYNC, "push", "Dream completed — proceeding with sync push.")
            except TimeoutError:
                if verbose:
                    _out.emit(Tag.SYNC, "push", "Dream wait timed out after 30s — proceeding anyway.")
            finally:
                listener.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await listener
                await bus.close()

        asyncio.run(check())


# ---------------------------------------------------------------------------
# Public entry points: sync_push / sync_pull / sync_conflicts
# ---------------------------------------------------------------------------


def sync_push(flags: list[str]) -> int:
    """Push local CC data to the staging repo and server.

    Exit codes: 0 = success, 1 = fatal error, 2 = conflicts preserved
    """
    try:
        cfg = load_sync_config()
    except Exception as e:
        _out.emit(Tag.SYNC, "push", f"Error loading sync config: {e}", err=True)
        return 1

    if "--dry-run" in flags or "-n" in flags:
        return _sync_push(flags, cfg)

    try:
        with _staging_repo_lock(cfg.staging_dir):
            return _sync_push(flags, cfg)
    except _StagingLockUnavailableError:
        _out.error(Tag.SYNC, "push", "another ai sync operation is using the staging repository; try again shortly.")
        return 1


def _sync_push(flags: list[str], cfg: SyncConfig) -> int:
    """Run a push after the caller has loaded config and acquired the staging lock."""
    memories_only, dry_run, verbose, force, _ = _parse_flags(flags)

    if not dry_run:
        if cfg.remote_host:
            # Non-fatal — bare repo may already exist
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                init_server_bare_repo(cfg.remote_host)
        try:
            init_staging_repo(cfg.staging_dir, cfg.remote_url)
        except Exception as e:
            _out.emit(Tag.SYNC, "push", f"Error initializing staging repo: {e}", err=True)
            return 1

    if not force and not dry_run and cfg.remote_host:
        try:
            if is_cc_active_on_server(cfg.remote_host):
                _out.warning(
                    Tag.SYNC,
                    "push",
                    "Claude Code is active on server. Sync aborted.\n"
                    "Exit the server CC session first, or use --force to sync anyway.",
                )
                return 1
        except subprocess.TimeoutExpired:
            _out.warning(Tag.SYNC, "push", "Could not reach server to check CC status. Proceeding.")
        except Exception as exc:
            _out.warning(
                Tag.SYNC, "push", f"Could not check whether Claude Code is active on server ({exc}). Proceeding."
            )

    # Dream safety guard — wait if auto-dream is actively writing MEMORY.md
    if not dry_run:
        _wait_for_dream_completion(verbose)

    cc_projects_dir = _cc_projects_dir()
    if not cc_projects_dir.exists():
        _out.emit(Tag.SYNC, "push", f"CC projects dir not found: {cc_projects_dir}", err=True)
        return 1

    result = stage_project_files(
        staging_dir=cfg.staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=cfg.local_prefix,
        memories_only=memories_only,
        verbose=verbose,
        dry_run=dry_run,
    )
    task_files = (
        [] if memories_only else stage_task_files(cfg.staging_dir, _cc_tasks_dir(), verbose=verbose, dry_run=dry_run)
    )
    history_files = (
        []
        if memories_only
        else stage_history_file(cfg.staging_dir, Path.home() / ".claude" / "history.jsonl", dry_run=dry_run)
    )

    if dry_run:
        staged = result["staged_files"]
        project_names = result["project_names"]
        _out.emit(
            Tag.SYNC,
            "push",
            f"Would sync {len(staged) + len(task_files) + len(history_files)} files across {len(project_names)} projects:",
        )
        for src, _dst in staged:
            _out.emit(Tag.SYNC, "push", f"  {src}")
        for src, _dst in task_files:
            _out.emit(Tag.SYNC, "push", f"  {src}")
        for src, _dst in history_files:
            _out.emit(Tag.SYNC, "push", f"  {src}")
        return 0

    if not force:
        newer = _remote_newer_files(cfg.staging_dir)
        if newer:
            files_list = "\n".join(f"  {f}" for f in newer)
            _out.error(
                Tag.SYNC,
                "push",
                f"remote has newer content for {len(newer)} file(s):\n"
                f"{files_list}\n"
                "Run 'ai sync pull' first, or use --force / -f to overwrite.",
            )
            return 1

    committed = git_commit_staged(
        staging_dir=cfg.staging_dir,
        source_machine=cfg.source_machine,
        project_names=result["project_names"],
        memory_count=result["memory_count"],
        jsonl_count=result["jsonl_count"],
        total_count=len(result["staged_files"]) + len(task_files) + len(history_files),
    )

    if not committed:
        if verbose:
            _out.emit(Tag.SYNC, "push", "Nothing to commit — staging repo is up to date.")
        return 0

    if not _push_to_remote(cfg.staging_dir, verbose):
        return 1

    # Notify server to pull — fire-and-forget, non-fatal if the bus is unavailable
    with contextlib.suppress(Exception):
        import asyncio as _asyncio

        from .event_bus import open_bus

        _asyncio.run(open_bus().publish("sync.pull.requested", {"machine": cfg.source_machine}))

    if verbose:
        _out.emit(
            Tag.SYNC,
            "push",
            f"Pushed {len(result['staged_files']) + len(task_files) + len(history_files)} files "
            f"({len(result['project_names'])} projects) to {cfg.remote_host or cfg.remote_url}",
        )
    return 0


def sync_pull(flags: list[str]) -> int:
    """Pull from staging repo and apply to local CC projects dir.

    Exit codes: 0 = success, 1 = fatal error, 2 = conflicts preserved
    """
    try:
        cfg = load_sync_config()
    except Exception as e:
        _out.emit(Tag.SYNC, "pull", f"Error loading sync config: {e}", err=True)
        return 1

    if "--dry-run" in flags or "-n" in flags:
        return _sync_pull(flags, cfg)

    try:
        with _staging_repo_lock(cfg.staging_dir):
            return _sync_pull(flags, cfg)
    except _StagingLockUnavailableError:
        _out.error(Tag.SYNC, "pull", "another ai sync operation is using the staging repository; try again shortly.")
        return 1


def _sync_pull(flags: list[str], cfg: SyncConfig) -> int:
    """Run a pull after the caller has loaded config and acquired the staging lock."""
    memories_only, dry_run, verbose, force, prefer_remote = _parse_flags(flags)

    if not memories_only:
        try:
            local_projects_root = _sync_projects_root()
        except ValueError as e:
            _out.error(Tag.SYNC, "pull", f"{e}")
            return 1
    else:
        # Same root the branch above resolves, minus its requirement that the directory
        # exist: a memories-only pull has nothing to repath if it is missing, so refusing
        # would be worse than proceeding. What it must not do is disagree with the other
        # branch about where this machine keeps its projects.
        from .config import _get_projects_dir

        local_projects_root = _get_projects_dir().expanduser()

    if not force and is_cc_active_locally():
        _out.warning(
            Tag.SYNC,
            "pull",
            "Claude Code is active locally. Sync will modify files CC may have loaded.\n"
            "Proceeding anyway — run `ai sync pull` after your session to be safe, or use --force.",
        )

    if not dry_run:
        try:
            init_staging_repo(cfg.staging_dir, cfg.remote_url)
        except Exception as e:
            _out.emit(Tag.SYNC, "pull", f"Error initializing staging repo: {e}", err=True)
            return 1

        # Push local memory files first so git can detect conflicts on merge.
        # Without this, remote changes silently overwrite local edits that
        # haven't been pushed yet (Stop-hook push only fires on session end).
        _pre_pull_push_memories(cfg, _cc_projects_dir(), verbose)

        fetch = subprocess.run(
            ["git", "fetch", "origin"],
            cwd=cfg.staging_dir,
            capture_output=True,
            text=True,
            timeout=60,
            env=_GIT_ENV,
            check=False,
        )
        if fetch.returncode != 0:
            _out.emit(Tag.SYNC, "pull", f"Error fetching from remote: {fetch.stderr}", err=True)
            return 1

        # Merge — continue even if there are conflicts (they show as markers in files)
        subprocess.run(
            ["git", "merge", "origin/main", "--no-edit"],
            cwd=cfg.staging_dir,
            capture_output=True,
            text=True,
            env=_GIT_ENV,
            check=False,
        )
    elif not cfg.staging_dir.exists():
        # Dry-run intentionally skips init_staging_repo (no mutation). On a machine
        # that has never synced, there is nothing to preview yet.
        _out.emit(Tag.SYNC, "pull", "Nothing to preview — no local staging repo yet. Run without --dry-run first.")
        return 0

    cc_projects_dir = _cc_projects_dir()
    result = apply_pull_files(
        staging_dir=cfg.staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=cfg.local_prefix,
        memories_only=memories_only,
        verbose=verbose,
        dry_run=dry_run,
        prefer_remote=prefer_remote,
        local_projects_root=local_projects_root,
    )
    if not memories_only:
        result["applied_count"] += apply_task_files(cfg.staging_dir, _cc_tasks_dir(), verbose=verbose, dry_run=dry_run)
        result["applied_count"] += apply_history_file(
            cfg.staging_dir, Path.home() / ".claude" / "history.jsonl", dry_run=dry_run
        )

    if verbose and not dry_run:
        _out.emit(Tag.SYNC, "pull", f"Applied {result['applied_count']} files to {cc_projects_dir}")

    if not dry_run and not memories_only:
        translate_history_jsonl(verbose=verbose)
        retranslate_project_jsonls(verbose=verbose, local_projects_root=local_projects_root)
        purge_phantom_history_entries(verbose=verbose)
    if not dry_run:
        # Commit and push any staging files that were modified during apply:
        # - staging_to_overwrite: local won a divergence, copy local → staging then commit
        # - staging_to_commit: LLM-merged content already written to staging file directly
        # Without this push, the remote staging repo still has the old content, so the
        # next pull re-fetches it and re-detects the same conflict, firing again.
        staging_to_commit: list[Path] = list(result.get("staging_to_commit", []))
        overwrites = result.get("staging_to_overwrite", [])
        if overwrites:
            for local_src, staging_dst in overwrites:
                shutil.copy2(local_src, staging_dst)
            staging_to_commit.extend(staging_dst for _, staging_dst in overwrites)
        if staging_to_commit:
            git_add = subprocess.run(
                ["git", "add"] + [str(p) for p in staging_to_commit],
                cwd=cfg.staging_dir,
                capture_output=True,
                env=_GIT_ENV,
                check=False,
            )
            if git_add.returncode == 0:
                marker_paths = _staged_paths_with_conflict_markers(cfg.staging_dir)
                if marker_paths is None:
                    _out.error(Tag.SYNC, "pull", "refusing to commit because the staging index could not be verified.")
                    subprocess.run(
                        ["git", "reset"], cwd=cfg.staging_dir, capture_output=True, env=_GIT_ENV, check=False
                    )
                    result["conflicts"].append("staging index could not be verified before commit")
                elif marker_paths:
                    paths = ", ".join(marker_paths)
                    _out.error(
                        Tag.SYNC,
                        "pull",
                        f"refusing to commit staged files with unresolved git conflict markers: {paths}",
                    )
                    # Clear the complete shared index. A concurrent caller may have
                    # staged paths outside staging_to_commit; leaving those staged
                    # would let a future commit include data this pull never checked.
                    subprocess.run(
                        ["git", "reset"], cwd=cfg.staging_dir, capture_output=True, env=_GIT_ENV, check=False
                    )
                    result["conflicts"].append(f"staging conflict markers refused: {paths}")
                else:
                    commit = subprocess.run(
                        ["git", "commit", "-m", "sync: update staging after conflict resolution"],
                        cwd=cfg.staging_dir,
                        capture_output=True,
                        env=_GIT_ENV,
                        check=False,
                    )
                    if commit.returncode == 0:
                        _push_to_remote(cfg.staging_dir, verbose=False)

    if result["conflicts"]:
        if not dry_run:
            notify_conflicts(result["conflicts"], result.get("conflict_events"))
        return 2

    return 0


def sync_conflicts(flags: list[str]) -> int:
    """List unresolved .conflict files and recent log entries."""
    conflict_files: list[str] = []
    # New location: ~/.claude-sync-conflicts/
    if CONFLICT_DIR.exists():
        conflict_files = sorted(
            str(f)
            for f in CONFLICT_DIR.rglob("*")
            if f.is_file() and (f.suffix == ".conflict" or (f.name.startswith("conflict-") and f.suffix == ".jsonl"))
        )
    # Legacy location: CC project dirs (pre-fix)
    cc_projects_dir = _cc_projects_dir()
    if cc_projects_dir.exists():
        legacy = sorted(
            str(f)
            for f in cc_projects_dir.rglob("*")
            if f.is_file() and (f.suffix == ".conflict" or (f.name.startswith("conflict-") and f.suffix == ".jsonl"))
        )
        if legacy:
            conflict_files.extend(legacy)

    if conflict_files:
        _out.emit(Tag.SYNC, "list", "Unresolved conflict files:")
        for f in conflict_files:
            _out.emit(Tag.SYNC, "list", f"  {f}")
    else:
        _out.emit(Tag.SYNC, "list", "No unresolved conflict files.")

    if CONFLICT_LOG.exists():
        lines = CONFLICT_LOG.read_text().splitlines()
        recent = lines[-20:]
        if recent:
            _out.emit(Tag.SYNC, "list", "\nRecent conflict log entries:")
            for line in recent:
                _out.emit(Tag.SYNC, "list", f"  {line}")

    return 2 if conflict_files else 0


def sync_resolve(flags: list[str]) -> int:
    """Scan and resolve accumulated conflict files.

    - JSONL conflict backups: delete them (local already won via staging-overwrite).
    - Memory .conflict files: attempt LLM merge, apply result, clean up.
    - Cascading .conflict.conflict files: delete (bug artifacts from old code).

    Exit codes: 0 = all resolved, 1 = some memory files could not be auto-merged
    """
    dry_run = "--dry-run" in flags or "-n" in flags
    verbose = "--verbose" in flags or "-v" in flags

    try:
        cfg = load_sync_config()
    except Exception as e:
        _out.emit(Tag.SYNC, "resolve", f"Error loading sync config: {e}", err=True)
        return 1

    cc_projects_dir = _cc_projects_dir()
    jsonl_deleted = 0
    mem_merged = 0
    mem_failed = 0
    artifacts_deleted = 0

    def _resolve_memory_conflict_file(f: Path, local_cc_file: Path | None) -> str:
        """Attempt to resolve one .conflict file. Returns 'merged', 'failed', or 'no_markers'."""
        content = f.read_text(errors="replace")
        if not _has_conflict_markers(content):
            if not dry_run:
                f.unlink()
            return "no_markers"
        merged = _llm_merge_memory_conflict(content, f.stem)
        if merged:
            if not dry_run:
                if local_cc_file and local_cc_file.exists():
                    local_cc_file.write_text(merged, encoding="utf-8")
                f.unlink()
            return "merged"
        return "failed"

    # Process new location: ~/.claude-sync-conflicts/
    if CONFLICT_DIR.exists():
        for f in sorted(CONFLICT_DIR.rglob("*")):
            if not f.is_file() or f.name == ".DS_Store":
                continue

            if f.name.startswith("conflict-") and f.suffix == ".jsonl":
                if verbose:
                    _out.emit(Tag.SYNC, "resolve", f"  rm (jsonl backup): {f.relative_to(CONFLICT_DIR)}")
                if not dry_run:
                    f.unlink()
                jsonl_deleted += 1

            elif ".conflict.conflict" in f.name:
                if verbose:
                    _out.emit(Tag.SYNC, "resolve", f"  rm (cascading artifact): {f.relative_to(CONFLICT_DIR)}")
                if not dry_run:
                    f.unlink()
                artifacts_deleted += 1

            elif f.suffix == ".conflict":
                rel = f.relative_to(CONFLICT_DIR)
                parts = rel.parts
                if len(parts) < 2:
                    continue
                bare_name = parts[0]
                rel_in_project = Path(*parts[1:]).with_suffix("")
                cc_dir_name = denormalize_project_name(bare_name, cfg.local_prefix)
                local_cc_file = cc_projects_dir / cc_dir_name / rel_in_project
                outcome = _resolve_memory_conflict_file(f, local_cc_file)
                if verbose:
                    _out.emit(Tag.SYNC, "resolve", f"  {outcome}: {rel}")
                if outcome == "merged":
                    mem_merged += 1
                elif outcome == "failed":
                    mem_failed += 1
                else:
                    artifacts_deleted += 1

    # Process legacy location: .conflict files inside CC projects dir
    if cc_projects_dir.exists():
        for f in sorted(cc_projects_dir.rglob("*")):
            if not f.is_file() or f.name == ".DS_Store":
                continue

            if f.name.startswith("conflict-") and f.suffix == ".jsonl":
                if verbose:
                    _out.emit(Tag.SYNC, "resolve", f"  rm (legacy jsonl backup): {f.name}")
                if not dry_run:
                    f.unlink()
                jsonl_deleted += 1

            elif ".conflict.conflict" in f.name:
                if verbose:
                    _out.emit(Tag.SYNC, "resolve", f"  rm (legacy cascading): {f.name}")
                if not dry_run:
                    f.unlink()
                artifacts_deleted += 1

            elif f.suffix == ".conflict":
                local_cc_file = f.with_suffix("")
                outcome = _resolve_memory_conflict_file(f, local_cc_file)
                if verbose:
                    _out.emit(Tag.SYNC, "resolve", f"  {outcome}: {f.name}")
                if outcome == "merged":
                    mem_merged += 1
                elif outcome == "failed":
                    mem_failed += 1
                else:
                    artifacts_deleted += 1

    # Remove empty conflict subdirectories
    if not dry_run and CONFLICT_DIR.exists():
        for d in sorted(CONFLICT_DIR.iterdir(), reverse=True):
            if d.is_dir():
                with contextlib.suppress(OSError):
                    d.rmdir()

    prefix = "[dry-run] " if dry_run else ""
    total = jsonl_deleted + artifacts_deleted + mem_merged + mem_failed
    if total == 0:
        _out.emit(Tag.SYNC, "resolve", f"{prefix}No conflict files found.")
    else:
        if jsonl_deleted:
            _out.emit(Tag.SYNC, "resolve", f"{prefix}Removed {jsonl_deleted} stale JSONL conflict backup(s).")
        if artifacts_deleted:
            _out.emit(Tag.SYNC, "resolve", f"{prefix}Removed {artifacts_deleted} cascading conflict artifact(s).")
        if mem_merged:
            _out.emit(Tag.SYNC, "resolve", f"{prefix}LLM-merged {mem_merged} memory conflict file(s).")
        if mem_failed:
            _out.emit(
                Tag.SYNC,
                "resolve",
                f"{prefix}Could not auto-merge {mem_failed} memory file(s) — "
                "no API key or LLM error. Resolve manually: ai sync conflicts",
                err=True,
            )

    return 1 if mem_failed > 0 else 0


def _pid_file_path(name: str) -> Path:
    """Return path for a daemon PID file under XDG state dir."""
    from .config import get_xdg_state_home

    return get_xdg_state_home() / f"{name}.pid"


def _acquire_pid_file(name: str) -> bool:
    """Write PID file if no other live process holds it. Returns True if acquired."""
    pid_path = _pid_file_path(name)
    if pid_path.exists():
        try:
            old_pid = int(pid_path.read_text().strip())
            from .config import _pid_alive

            if _pid_alive(old_pid):
                return False  # Another instance is running
        except ValueError:
            pass  # Stale PID file
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()))
    return True


def _holds_pid_file(name: str) -> bool:
    """Return True while this process's PID file still exists and names this process.

    A watcher's PID file lives in the state dir of the home it was started for. When
    that home is removed, or another instance takes the file over, the watcher has
    nothing left to serve and must stop rather than run on as an orphan.
    """
    try:
        return _pid_file_path(name).read_text().strip() == str(os.getpid())
    except (OSError, UnicodeDecodeError):
        return False


def _release_pid_file(name: str) -> None:
    """Remove the PID file, but only while it still names this process."""
    if not _holds_pid_file(name):
        return
    with contextlib.suppress(Exception):
        _pid_file_path(name).unlink(missing_ok=True)


# How often a long-running watcher re-reads its PID file.
_PID_FILE_CHECK_SECS = 1.0


async def _run_while_pid_file_held(name: str, work) -> None:
    """Await *work* until it ends or this process stops holding its PID file."""
    import asyncio

    task = asyncio.ensure_future(work)
    while not task.done():
        if not _holds_pid_file(name):
            task.cancel()
            break
        await asyncio.wait({task}, timeout=_PID_FILE_CHECK_SECS)
    with contextlib.suppress(asyncio.CancelledError):
        await task


@contextlib.contextmanager
def _neutral_watcher_cwd():
    """Move a long-lived host watcher out of any launching worktree while it runs."""
    from .config import get_xdg_state_home

    previous: Path | None = None
    with contextlib.suppress(OSError):
        previous = Path.cwd()
    target = get_xdg_state_home()
    try:
        target.mkdir(parents=True, exist_ok=True)
        os.chdir(target)
    except OSError:
        target = Path.home()
        with contextlib.suppress(OSError):
            os.chdir(target)
    try:
        yield target
    finally:
        if previous is not None:
            with contextlib.suppress(OSError):
                os.chdir(previous)


def sync_watch(flags: list[str]) -> int:
    """Subscribe to sync.pull.requested events and auto-run ai sync pull.

    Intended to run as a long-lived background process (e.g. inside a tmux pane).
    Uses PID file guard to prevent duplicate instances.
    Exit codes: 0 = clean stop, 1 = event bus unavailable, 2 = already running
    """
    import asyncio

    from .event_bus import open_bus

    verbose = "--verbose" in flags

    if "--auto" in flags and not auto_watch_enabled():
        # The launch path asked for the watcher and this machine declines. Silent and
        # zero: a launch must not be noisier or slower for a machine that does not
        # sync, and `ai sync watch` by hand still works, as do push and pull.
        return 0

    if not _acquire_pid_file("sync-watch"):
        _out.emit(Tag.SYNC, "watch", "ai sync watch is already running.", err=True)
        return 2

    async def on_pull_requested(data: dict):
        machine = data.get("machine", "unknown")
        _out.emit(Tag.SYNC_WATCH, "pull", f"sync.pull.requested from {machine} — running ai sync pull --force")
        result = sync_pull(["--force"])
        if result == 0:
            _out.emit(Tag.SYNC_WATCH, "pull", "pull complete")
        elif result == 2:
            _out.emit(Tag.SYNC_WATCH, "pull", "pull complete (conflicts preserved — resolve with: ai sync conflicts)")
        else:
            _out.emit(Tag.SYNC_WATCH, "pull", f"pull failed (exit {result})", err=True)

    async def run():
        try:
            bus = open_bus()
        except Exception as exc:
            _out.emit(Tag.SYNC, "watch", f"event bus not opened ({exc}) — cannot start sync watcher.", err=True)
            return False
        if not await bus.connect():
            _out.emit(Tag.SYNC, "watch", f"{bus.name} unavailable — cannot start sync watcher.", err=True)
            return False
        if verbose:
            _out.emit(Tag.SYNC_WATCH, "watch", f"connected to {bus.name}, watching sync.pull.requested")
        await _run_while_pid_file_held(
            "sync-watch", bus.subscribe_durable("sync.pull.requested", "sync-watch", on_pull_requested)
        )
        return True

    _out.emit(Tag.SYNC, "watch", "ai sync watch — listening for sync.pull.requested (Ctrl+C to stop)")
    try:
        with _neutral_watcher_cwd():
            ok = asyncio.run(run())
    except KeyboardInterrupt:
        ok = True
    finally:
        _release_pid_file("sync-watch")
    return 0 if ok else 1
