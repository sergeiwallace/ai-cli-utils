import contextlib
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import uuid as uuid_module
from collections.abc import Mapping, MutableMapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any, NoReturn, cast

import click
import portalocker

# Module aliases used by the call sites throughout this file. Tests can
# patch on the source module (``patch("ai_cli.config.load_config")``) and
# the dynamic attribute lookup here picks up the mock. The underscore
# prefix avoids clashing with the ``config: dict`` parameter name used by
# several helpers in this file.
from . import background_attach as _background_attach
from . import codex_session as _codex_session
from . import compact_transport as _compact_transport
from . import config as _config
from . import direnv_setup as _direnv_setup
from . import firstmate as _firstmate
from . import iterm2 as _iterm2
from . import iterm2_restore as _iterm2_restore
from . import launch_imports as _launch_imports
from . import launch_permissions as _launch_permissions
from . import launch_reporter as _launch_reporter
from . import name_reconcile_trigger as _name_reconcile_trigger
from . import native_deps as _native_deps
from . import output as _out
from . import process_manager as _process_manager
from . import remote_machines as _remote_machines
from . import retry as _retry
from . import session as _session
from . import session_launch_state as _session_launch_state
from . import session_naming as _session_naming
from . import session_registry as _session_registry
from . import tmux_binary
from . import tmux_ownership as _tmux_ownership
from . import tmux_setup as _tmux_setup
from . import transcript_restore as _transcript_restore
from . import transport as _transport
from . import tunnel as _tunnel
from . import windows_ownership as _windows_ownership
from . import zsh_setup as _zsh_setup
from .cc_migrate import (
    # The single title resolver for the package. This module used to carry its
    # own copy, and the two drifted into OPPOSITE semantics -- resume honoring a
    # rename while adopt resolved by the original title forever. Importing the
    # one implementation is what stops them diverging again; see
    # `cc_migrate.transcript_title` for the measurements.
    transcript_title as _cc_transcript_current_title,
)
from .cli_help import HelpGroup, RootHelpGroup
from .client_checkout import ClientCheck, ClientState, sync_client_checkout

# Backwards-compat re-exports so historical ``patch("ai_cli.main.<name>")``
# call sites in the test suite keep working.
from .config import (  # noqa: F401
    DEFAULT_CONFIG,
    WORKTREE_DIR,
    ProjectPrefixError,
    _find_project_dir,
    _get_main_project_dir,
    _get_main_project_name,
    _get_project_prefix_by_name,
    _get_project_registry_path,
    _get_projects_dir,
    _migrate_xdg_dir,
    get_current_project_name,
    get_project_aliases,
    get_xdg_cache_home,
    get_xdg_config_home,
    get_xdg_state_home,
    load_config,
    load_project_registry,
    register_project,
    resolve_project_prefix_by_name,
    validate_registry_completeness,
)
from .extensions import run_launch_extensions
from .git_repair import (
    GitProbeError,
    _git_env,
    pull_rebase_autostash,
    unmerged_paths,
)
from .internal_actions import INTERNAL_ACTIONS, UNKNOWN_ACTION_USAGE, internal_usage
from .iterm2 import (  # noqa: F401
    _DEFAULT_ITERM2_CONFIG,
    _assign_iterm2_color_slot,
    _configure_tmux_for_iterm2,
    _current_pane_tty,
    _emit_iterm2_profile_setup,
    _is_iterm2,
    _iterm2_palette,
    _iterm2_session_type,
    _iterm2_state_dir,
    _iterm_pane_tty_for_tmux_session,
    _load_iterm2_config,
    _release_iterm2_color_slot,
    _resolve_iterm2_config,
    _set_iterm2_name_by_tty,
)
from .launch_logging import REMOTE_DIAGNOSTIC_ENV, create_launch_log
from .launch_reporter import InstallOrigin, LaunchReporter
from .name_commands import COMMANDS as _NAME_COMMANDS
from .output import Tag, Untagged
from .process_manager import (  # noqa: F401
    _ensure_circusd,
)
from .session import (  # noqa: F401
    _AI_SESSION_RE,
    _resolve_is_remote,
    _sweep_stale_iterm2_profiles,
    build_session_name,
    cleanup_stale_sessions,
    create_worktree,
    detect_repo_root,
    find_next_index,
    find_recent_session,
    get_project_prefix,
    resolve_session,
)
from .session_commands import sessions as _sessions_group
from .session_launch import agy_once as _agy_once
from .session_launch import claude_resume as _claude_resume
from .session_launch import engine_command as _engine_command
from .session_launch import identity as _session_identity
from .session_launch import launch as _session_launch
from .session_launch import migration as _launch_migration
from .session_launch import remote as _remote_launch
from .session_launch import terminal as _terminal
from .session_script import get_engine_script  # noqa: F401
from .transport import (  # noqa: F401
    _ensure_tailscale_up,
    _ensure_vpn_watcher,
    _is_vpn_active,
    _maybe_stop_vpn_watcher,
    _monotonic,
    _run_transport_loop,
    _write_transport_state,
)
from .tunnel import (  # noqa: F401
    _cmd_cdp_start,
    _cmd_cdp_status,
    _cmd_cdp_stop,
    _cmd_tunnel_start,
    _cmd_tunnel_status,
    _cmd_tunnel_stop,
    _ensure_nats_tunnel,
    _find_chrome_binary,
)

# MAINTENANCE: when editing ai-cli, also update:
#   - docs/reference/cli.md and the README command index: regenerate them from the command
#     declarations with `uv run python scripts/generate_docs.py`; never edit them by hand
#   - docs/tools/ai-cli-usage.md (narrative guide: session naming, transport, auto-resume)
#   - README.md prose (if CLI behaviour changes)
#   - Code comments in this file (especially around session naming, resume logic, mosh/transport)
#   - CLAUDE.md ai-cli deploy note (reinstall in 3 places: Mac uv tool, server uv tool, extra_venvs)


# --- Helpers ---


def _dolt_server_script() -> Path | None:
    """Locate the environment's dolt_server.py without hardcoding a cross-repo path.

    Most sessions launch into a repo that is NOT the one shipping the script, so a
    bare cwd-relative lookup only ever fires inside that repository itself.
    Deliberately config.toml-driven, not env-var-driven: ``load_config()`` is
    re-read from disk on every call, so editing ``[dolt_server] script_path`` (or
    ``[project] projects_dir``, which ``_find_project_dir`` already reads) takes
    effect on the next launch -- no CC session or agent needs to restart to pick
    up the change, which an env var would require.

    Checked in order: an explicit ``[dolt_server] script_path`` override, the
    ``[project] environment_repo`` checkout under ``[project] projects_dir`` (default
    ``~/projects``), then a source checkout that vendors its own copy (resolved from cwd).
    """
    configured = load_config().get("dolt_server", {}).get("script_path")
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip()).expanduser()
    for root in _terminal._environment_roots():
        script = root / "scripts" / "dolt_server.py"
        if script.is_file():
            return script
    return None


def _ensure_dolt_server() -> None:
    """Run the optional local Dolt supervisor before a real session launch.

    The supervisor is advisory by design: it reports healthy, restarted, or the
    visible embedded fallback itself and always permits the requested session.
    Its output is relayed as ``[dolt_server]`` lines rather than inherited, so a
    child's ``dolt_server: healthy`` never reaches the terminal untagged.

    The wait is bounded under ``[retry.dolt_server]``. Stopping the ensure stops only this
    wait: a server it asked the unit manager to start keeps starting, and the launch
    continues as it does when the supervisor reports its embedded fallback.
    """
    script = _dolt_server_script()
    if script is None:
        return

    def attempt(current: _retry.Attempt) -> None:
        try:
            _out.run_relayed(
                Tag.DOLT_SERVER,
                "ensure",
                [sys.executable, str(script), "ensure", "--repo", str(Path.cwd())],
                check=False,
                timeout=current.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise _DoltEnsureTimeoutError(
                f"the Dolt server ensure did not finish within {current.timeout:g} s"
            ) from exc

    try:
        _retry.run("dolt_server", attempt, transient=lambda exc: isinstance(exc, _DoltEnsureTimeoutError))
    except _retry.RetryExhaustedError as exc:
        _out.error(Tag.DOLT_SERVER, "ensure", f"{exc}; launch continues")


class _DoltEnsureTimeoutError(Exception):
    """The Dolt supervisor's ensure did not answer within its attempt's timeout."""


def _sidecar_unit_manager_available() -> bool:
    """Return whether this platform can host the supported machine sidecar unit."""
    if sys.platform == "win32":
        return False
    if sys.platform == "darwin":
        return shutil.which("launchctl") is not None
    if sys.platform.startswith("linux"):
        return shutil.which("systemctl") is not None
    return False


def _ensure_wake_sidecar(config: dict) -> None:
    """Ask the optional sidecar CLI to idempotently ensure its machine unit."""
    if not _sidecar_unit_manager_available():
        return
    script = _terminal._wake_sidecar_script()
    if script is None:
        if _config.get_sidecar_config(config)["enabled"]:
            _out.warning(Tag.DAEMON, "ensure", "no wake sidecar implementation was found; launch continues")
        return

    try:
        completed = _terminal._run_wake_sidecar(script, "ensure")
    except _retry.RetryExhaustedError as exc:
        _out.error(Tag.DAEMON, "ensure", f"wake sidecar failed: {exc}; launch continues")
        return
    except OSError as exc:
        _out.error(Tag.DAEMON, "ensure", f"wake sidecar failed: {exc}; launch continues")
        return

    try:
        result = json.loads(completed.stdout)
        action = result["action"]
        reason = result["reason"]
    except (json.JSONDecodeError, KeyError, TypeError):
        _out.error(Tag.DAEMON, "ensure", "wake sidecar failed: invalid ensure response; launch continues")
        return

    if completed.returncode != 0 or action == "failed":
        _out.error(Tag.DAEMON, "ensure", f"wake sidecar failed: {reason}; launch continues")
    elif action == "started":
        _out.emit(Tag.DAEMON, "ensure", "wake sidecar started", err=True)


def _find_cc_session_by_title(cwd: Path, title: str) -> "Path | None":
    """Return the newest eligible CC transcript under ``cwd`` whose ``customTitle`` is ``title``.

    Claude Code transcript filenames are session UUIDs.  Callers pass the
    returned stem to ``--resume <session-id>`` to resume that session directly.
    See :func:`_find_cc_session_candidates_by_title` for eligibility rules.
    """
    matches = _claude_resume._find_cc_session_candidates_by_title(cwd, title)
    return matches[0] if matches else None


def _cc_live_session_warning(title: str, pid: int | str | None) -> str:
    """Explain why a named Claude Code transcript cannot be continued safely."""
    pid_detail = f" (pid {pid})" if pid is not None else ""
    return (
        f"Cannot continue session '{title}': its Claude Code session is still running{pid_detail}.\n"
        "Run `claude agents` to find and attach to it, or use `--fork-session` to branch a copy.\n"
        "This launch waits for it to exit, then resumes it, rather than start a second copy beside it."
    )


#: ``ai internal resolve-continue-target`` and ``restore-transcript`` exit status when the
#: ``[resume_restore]`` command failed; the session script stops instead of resuming.
_RESTORE_FAILED_STATUS = 74


def _cc_restart_records(project: Path, cwd: Path, title: str, newest: Path | None) -> tuple[Path, Path, float] | None:
    """Read the optional SessionEnd identity and the path shown by the launch-resume hook.

    The periodic stamp must belong to the same run as the end record. Its path
    was picked by project mtime, while SessionEnd received the UUID from Claude Code.
    Without a stamp, the hook also uses project mtime to name the transcript.
    """
    from .session_migrate import utc_instant

    if not re.fullmatch(r"[A-Za-z0-9._-]+", title) or ".." in title:
        return None
    root = Path.home() / ".claude" / "resume"
    end = _background_attach._read_json(root / "launch" / f"{title}.end.json")
    if not isinstance(end, dict) or end.get("key") != title:
        return None
    identity = ("key", "pid", "pane_id", "boot_id", "ended_at")
    if any(not end.get(key) for key in identity):
        return None
    ended = utc_instant(end["ended_at"])
    session_id = end.get("session_id")
    if ended is None or not isinstance(session_id, str):
        return None
    try:
        own = project / f"{uuid_module.UUID(session_id)}.jsonl"
        stamp_path = root / "boot-stamps" / f"{title}.json"
        stamp = _background_attach._read_json(stamp_path)
        if stamp is None and not stamp_path.exists():
            if own == newest and _background_attach.is_copy_title(_cc_transcript_current_title(own), title):
                return own, own, ended.timestamp()
            return None
        if not isinstance(stamp, dict) or stamp.get("cwd") != str(cwd):
            return None
        stamped = stamp.get("transcript_path")
        if not isinstance(stamped, str) or any(end[key] != stamp.get(key) for key in identity):
            return None
        expected = Path(stamped)
        if expected.parent != project or expected.suffix != ".jsonl":
            return None
        _claude_resume._cc_session_id(expected)
    except (OSError, ValueError, RuntimeError):
        return None
    return own, expected, ended.timestamp()


def _pick_cc_restart_transcript(cwd: Path, title: str) -> Path | None:
    """Require the restart's identity evidence to agree before handing off a transcript."""
    project = _claude_resume._cc_project_dir(cwd)
    try:
        newest = max(
            ((path.stat().st_mtime, path) for path in project.glob("*.jsonl")), key=lambda entry: entry[0], default=None
        )
    except OSError as exc:
        raise _claude_resume._ClaudeRestartTranscriptError(
            f"Cannot restart '{title}': could not read transcript timestamps."
        ) from exc
    recorded = _cc_restart_records(project, cwd, title, newest[1] if newest is not None else None)
    if recorded is not None:
        own, expected, ended = recorded
        if own == expected and newest is not None and newest[0] > ended:
            expected = newest[1]
        if own == expected and not own.is_file():
            raise _claude_resume._ClaudeRestartTranscriptError(
                f"Cannot restart '{title}': recorded transcript {own.stem} is missing."
            )
    else:
        own = _claude_resume._pick_cc_resume_transcript(cwd, title, None)
        expected = newest[1] if newest is not None else None
    if own is not None and expected is not None and own != expected:
        raise _claude_resume._ClaudeRestartTranscriptError(
            f"Cannot restart '{title}': transcript {own.stem} disagrees with {expected.stem}."
        )
    return own


def _launch_mode_label(*, remote: bool, bare: bool) -> str:
    """The ``(local, tmux)`` part of the first launch line, before tmux is resolved.

    The line is printed before the tmux preflight runs, so it can only predict. It
    predicts from what is already settled without starting tmux: an explicit bare
    request, and Windows with no tmux on PATH, which ``_do_session_launch`` turns into
    a bare launch without a further notice. Saying ``tmux`` there was the only mode
    statement such a launch made, and it was wrong. Where the preflight degrades to
    bare later on another platform, it says so in its own warning.
    """
    where = "remote" if remote else "local"
    if not bare and not remote and sys.platform == "win32" and not _tmux_setup.tmux_present():
        bare = True
    return f"{where}, {'bare' if bare else 'tmux'}"


def _find_aicli_project_path(config: dict) -> "Path | None":
    """Locate the ai-cli-utils source tree regardless of cwd.

    Priority:
    1. [deploy] project_path from config
    2. Package __file__ location (dev-editable install)
    """
    cfg_path = config.get("deploy", {}).get("project_path", "")
    if cfg_path:
        return Path(cfg_path).expanduser()
    with contextlib.suppress(Exception):
        import importlib.util

        spec = importlib.util.find_spec("ai_cli")
        if spec and spec.origin:
            pkg_dir = Path(spec.origin).parent  # …/ai_cli/
            for candidate in (pkg_dir.parent, pkg_dir.parent.parent):
                pyproject = candidate / "pyproject.toml"
                if pyproject.exists() and "ai-cli-utils" in pyproject.read_text():
                    return candidate
    # cwd fallback — valid when the user is already in the project directory.
    # Check the project name specifically to avoid matching projects that merely
    # depend on ai-cli-utils.
    cwd = Path.cwd()
    cwd_pyproject = cwd / "pyproject.toml"
    if cwd_pyproject.exists():
        content = cwd_pyproject.read_text()
        if re.search(r'^name\s*=\s*["\']ai-cli-utils["\']', content, re.MULTILINE):
            return cwd
    return None


def _deploy_cc_config_files(project_path: Path) -> None:
    """Copy bundled CC config files from the package data dir to ~/.claude/.

    Writes plain files, replacing any pre-existing symlinks. These files are
    owned by ai-cli-utils and must not be managed by ai sync or tracked in any
    project git repo.
    """
    data_dir = project_path / "src" / "ai_cli" / "data"
    cc_dir = Path.home() / ".claude"

    # Files to deploy: (source relative to data_dir, dest relative to ~/.claude/)
    # `data/statusline-command.sh` is the standalone fallback. Preserve an existing symlink,
    # because it may be managed by another installation.
    deployable = [
        ("statusline-command.sh", "statusline-command.sh"),
    ]

    for src_name, dst_rel in deployable:
        src = data_dir / src_name
        if not src.exists():
            continue
        dst = cc_dir / dst_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Skip externally managed symlinks.
        if dst.is_symlink():
            continue
        import shutil as _shutil

        if dst.exists():
            dst.unlink()
        _shutil.copy2(src, dst)
        if src.suffix == ".sh":
            dst.chmod(dst.stat().st_mode | 0o755)


_PEER_UPDATE_WAIT_SECONDS = 90.0
_PEER_UPDATE_POLL_SECONDS = 0.25


def _try_lock(lock_file: IO[str]) -> bool:
    """Take the update lock without blocking; False while another process holds it."""
    try:
        portalocker.lock(lock_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
    except portalocker.exceptions.LockException:
        return False
    return True


def _await_peer_update(
    lock_file: IO[str],
    stamp_file: Path,
    current_hash: str,
    timeout: float | None = None,
    poll: float | None = None,
) -> bool:
    """Wait for a peer's in-flight update, and report whether we must re-exec.

    Returns True when the peer advanced the stamp to ``current_hash`` -- our
    imported modules are then stale and our installed files were rewritten
    underneath us, so the caller must re-exec.  Returns False when the wait times
    out, warning on stderr: continuing is not safe, but blocking a launch forever
    on a stuck peer is worse, and a re-exec here could land while `uv tool install`
    is still rewriting the `ai` entry point.  A bounded wait is the lesser evil and
    is why this is not simply an unconditional re-exec.

    ``timeout``/``poll`` default to the module constants at CALL time, not as
    default arguments, so a test can patch the bound down instead of busy-spinning
    the real 90 seconds.
    """
    if timeout is None:
        timeout = _PEER_UPDATE_WAIT_SECONDS
    if poll is None:
        poll = _PEER_UPDATE_POLL_SECONDS
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # The peer's lock ends with the peer, whether it finished or was killed.
        if _try_lock(lock_file):
            portalocker.unlock(lock_file)
            break
        time.sleep(poll)
    try:
        advanced = stamp_file.exists() and stamp_file.read_text().strip() == current_hash
    except OSError:
        advanced = False
    if advanced:
        return True
    _out.warning(
        Tag.UPDATE,
        "update",
        "another `ai` process is still updating ai-cli-utils; continuing with the\n"
        "  currently-loaded version. If this command fails with an unexpected ImportError,\n"
        "  re-run it once the other update finishes.",
    )
    return False


UPDATE_VERBOSE_ENV = "AI_CLI_UPDATE_VERBOSE"
SKIP_AUTO_UPDATE_ENV = "AI_CLI_SKIP_AUTO_UPDATE"
_LAUNCH_REEXEC_ENV = "AI_CLI_LAUNCH_REEXEC"


def _update_verbose_requested() -> bool:
    """Whether the operator asked to see the whole update transcript at launch.

    The session-launch auto-update is quiet by default; ``AI_CLI_UPDATE_VERBOSE=1``
    is the escape hatch for the case the quieting exists to serve — checking
    whether a source change actually reached the installed build.
    """
    return os.environ.get(UPDATE_VERBOSE_ENV, "").strip().lower() not in ("", "0", "false", "no", "off")


def _auto_update_skipped() -> bool:
    """Whether the operator opted out of launch-time auto-update via ``AI_CLI_SKIP_AUTO_UPDATE``.

    Used by isolated canaries, review checkouts, and tests so launching from an
    alternate tree never fingerprints or reinstalls the global ``uv tool`` build.
    """
    return os.environ.get(SKIP_AUTO_UPDATE_ENV, "").strip().lower() not in ("", "0", "false", "no", "off")


def _packaged_source_paths(project_path: Path) -> list[Path]:
    """Return every file that ends up inside the installed wheel, sorted.

    ``pyproject.toml`` (metadata, dependencies, entry points) plus the whole
    ``src/`` tree, which is what ``[tool.hatch.build.targets.wheel]`` packages —
    modules and the bundled ``data/`` artifacts alike. Nothing else in the
    repository can change the installed code, so nothing else belongs here.
    """
    pyproject = project_path / "pyproject.toml"
    if not pyproject.is_file():
        return []
    paths = [pyproject]
    src_dir = project_path / "src"
    if src_dir.is_dir():
        paths += [
            p
            for p in src_dir.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc", ".pyo")
        ]
    # Sort on the POSIX-form relative path so the order is identical on every
    # platform; rglob's own order is filesystem-defined and would change the hash.
    return sorted(paths, key=lambda p: p.relative_to(project_path).as_posix())


def _installed_source_fingerprint(project_path: Path) -> str | None:
    """Hash the packaged source, or ``None`` if it cannot be read.

    This is the staleness signal for the session-launch auto-update, replacing a
    comparison against the repository's ``HEAD``. A commit pointer is the wrong
    question in both directions: it advances for commits that change nothing that
    ships (a docs edit, a task-tracker sync), which made every unrelated commit
    cost the next launch a full pull-and-reinstall, and it does not move at all
    for an uncommitted edit under ``src/``, which is the single most common way
    the installed build actually goes stale while someone is testing a change.
    """
    digest = hashlib.sha256()
    paths = _packaged_source_paths(project_path)
    if not paths:
        return None
    for path in paths:
        try:
            data = path.read_bytes()
        except OSError:
            # An unreadable input means the fingerprint cannot be trusted. Say so
            # rather than hashing a partial tree, which would read as "changed"
            # forever and reinstall on every launch.
            return None
        rel = path.relative_to(project_path).as_posix()
        # Length-delimit each record so a rename cannot collide with a content edit.
        digest.update(f"{rel}\0{len(data)}\0".encode())
        digest.update(data)
    return digest.hexdigest()


#: How long to wait before retrying a session-launch auto-update that failed, and
#: the ceiling that wait doubles up to. The failure record is keyed on the source
#: fingerprint, so any further source edit retries at once whatever the schedule
#: says; these bounds only govern how often an UNCHANGED, still-failing source is
#: retried. The base is short because a launch is interactive and frequent, so a
#: transient failure (a network blip, a busy lock) costs at most one skipped retry;
#: the ceiling is finite so a host repaired without touching the source still
#: retries on its own instead of waiting for a commit.
_UPDATE_RETRY_BASE_SECONDS = 15 * 60
_UPDATE_RETRY_MAX_SECONDS = 6 * 60 * 60


def _update_failure_record_path() -> Path:
    """Where the last failed auto-update attempt is remembered."""
    return _config.get_xdg_state_home() / "last_install_failure.json"


def _read_update_failure_record() -> dict | None:
    """Return the recorded failure, or None when there is no readable one.

    Every unreadable or malformed record reads as "no record", which retries. That
    direction is deliberate: the bug this whole mechanism exists to avoid is an
    update that never runs again, so the failure mode of the backoff itself must be
    an extra attempt, never another latch.
    """
    try:
        record = json.loads(_update_failure_record_path().read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _update_retry_delay(attempts: int) -> float:
    """Seconds to wait after ``attempts`` consecutive failures of the same source."""
    if attempts < 1:
        return 0.0
    return float(min(_UPDATE_RETRY_BASE_SECONDS * 2 ** (attempts - 1), _UPDATE_RETRY_MAX_SECONDS))


def _update_retry_wait_remaining(fingerprint: str) -> float:
    """Seconds still owed before retrying a failed update of ``fingerprint``.

    0.0 means attempt the update now -- including when the record describes some
    other source, when it is unusable, and when the clock has moved backwards since
    it was written (a reboot, an NTP correction), which would otherwise read as a
    wait of nearly forever.
    """
    record = _read_update_failure_record()
    if record is None or record.get("fingerprint") != fingerprint:
        return 0.0
    attempts = record.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        return 0.0
    last_attempt = record.get("last_attempt")
    if isinstance(last_attempt, bool) or not isinstance(last_attempt, int | float):
        return 0.0
    elapsed = time.time() - float(last_attempt)
    if elapsed < 0:
        return 0.0
    return max(_update_retry_delay(attempts) - elapsed, 0.0)


def _record_update_failure(fingerprint: str) -> None:
    """Remember a failed update so the next launch backs off rather than retrying at once.

    Consecutive failures of the same fingerprint accumulate; a failure of a
    different one starts the count over, because a changed source is a different
    attempt with a different chance of succeeding.
    """
    previous = _read_update_failure_record()
    attempts = 0
    if previous is not None and previous.get("fingerprint") == fingerprint:
        recorded = previous.get("attempts")
        if isinstance(recorded, int) and not isinstance(recorded, bool) and recorded > 0:
            attempts = recorded
    path = _update_failure_record_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fingerprint": fingerprint, "attempts": attempts + 1, "last_attempt": time.time()}))
    except OSError:
        # A state directory that cannot be written is not worth failing a launch
        # over. The only consequence is that the next launch retries immediately,
        # which is exactly the behaviour this record exists to soften.
        pass


def _clear_update_failure_record() -> None:
    """Forget any recorded failure, because an update has just succeeded."""
    with contextlib.suppress(OSError):
        _update_failure_record_path().unlink(missing_ok=True)


_UPDATE_CHILD = (sys.executable, "-P", "-m", "ai_cli.main")
_LAUNCH_VERSION_CHECK_TIMEOUT = 3.0


def _installed_release_is_newer(pyproject: Path, installed_version: str) -> bool:
    """Compare release numbers so post-release builds still check same-release source for changes."""
    installed = re.fullmatch(r"(\d+\.\d+\.\d+)(?:\.post\d+)?", installed_version)
    if installed is None:
        return False
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project")
    except (OSError, ValueError):
        return False
    if not isinstance(project, dict) or project.get("name") != "ai-cli-utils":
        return False
    source = project.get("version")
    if not isinstance(source, str) or re.fullmatch(r"\d+\.\d+\.\d+", source) is None:
        return False
    return tuple(map(int, installed[1].split("."))) > tuple(map(int, source.split(".")))


def _changed_install_source(config: dict, stamp_file: Path, installed_version: str = "") -> tuple[Path, str] | None:
    project_path = _find_aicli_project_path(config)
    if project_path is None or not (project_path / "pyproject.toml").exists():
        return None
    if _installed_release_is_newer(project_path / "pyproject.toml", installed_version):
        return None
    fingerprint = _installed_source_fingerprint(project_path)
    if fingerprint is None or (stamp_file.exists() and stamp_file.read_text().strip() == fingerprint):
        return None
    return project_path, fingerprint


@dataclass(frozen=True)
class _InstallCheck:
    version: str
    changed_source: tuple[Path, str] | None


def _check_launch_install(config: dict, stamp_file: Path | None) -> _InstallCheck:
    """Bound the read-only check. The daemon reader can neither install nor keep the launcher alive."""
    result: Future[_InstallCheck] = Future()

    def read() -> None:
        try:
            version = _pkg_version_string()
            changed_source = _changed_install_source(config, stamp_file, version) if stamp_file is not None else None
            result.set_result(_InstallCheck(version, changed_source))
        except Exception as exc:
            result.set_exception(exc)

    threading.Thread(target=read, daemon=True).start()
    return result.result(timeout=_LAUNCH_VERSION_CHECK_TIMEOUT)


def _auto_update_if_stale(config: dict, *, check: _InstallCheck | None = None) -> bool:
    """Reinstall at session launch only when the packaged source has changed, and
    report whether the invoking launcher must restart.

    The install is not editable — ``uv tool install`` copies the package into its
    own venv — so a source change really does need a reinstall before it can take
    effect, and ``ai update`` defeats uv's cache with a unique ``.post<timestamp>``
    version to guarantee it. That guarantee is preserved; what changes here is
    *when* it is spent and how loud it is. The trigger is a content fingerprint of
    the packaged files (see ``_installed_source_fingerprint``), and the update runs
    quietly, reporting one line instead of the whole pull-and-install transcript.

    A successful reinstall rewrote this process's own installed tree, so the
    caller must re-exec: True says so. Every other outcome returns False.

    The child is this running package (``_UPDATE_CHILD``), never the ``ai`` first on PATH:
    that can be another, older install, which would reject ``--package-only``. ``-P`` keeps
    the checkout the child runs in off ``sys.path``, so nothing there can shadow a module.
    ``--package-only`` reinstalls this package alone, since the bumped version already
    defeats uv's cache for it, and leaves the dependencies as they are.

    The read-only check has a deadline. The install child itself runs
    ``uv pip install`` or ``uv tool install --force`` into this launcher's own environment,
    and uv is not atomic about it: killed part way it can leave the environment with no
    packages and ``ai`` unable to start, so a timeout would turn a slow launch into a broken
    install, and a retry would repeat a whole pull and install. The launch reports progress
    with its "still checking" heartbeat instead, and the one-line summary times the pull,
    the install and the work after it.
    """
    if _auto_update_skipped():
        return False
    stamp_file = _config.get_xdg_state_home() / "last_install_fingerprint.txt"
    changed_source = _changed_install_source(config, stamp_file) if check is None else check.changed_source
    if changed_source is None:
        return False
    project_path, fingerprint = changed_source
    # The stamp below is written only after the install has succeeded, so a host
    # whose update keeps failing is never remembered as current -- the latch that
    # left one build host five days behind. The cost of that correctness is the
    # opposite failure: an unchanged, still-broken source would be retried on EVERY
    # launch, paying a full pull-and-install and reprinting the same warning each
    # time. Neither extreme is the answer, so back off between attempts. What keeps
    # this from being a second latch is that the record is keyed on the fingerprint
    # and the wait is capped: a source edit retries immediately, and an untouched
    # source retries within the ceiling regardless.
    retry_wait = _update_retry_wait_remaining(fingerprint)
    if retry_wait > 0:
        _launch_reporter.active().warning(
            "update",
            "skipping auto-update: the last attempt on this source failed, retrying in "
            f"~{max(int(retry_wait // 60), 1)}m. Run `ai update --force` to retry now.",
        )
        return False
    # Serialize concurrent workers with an exclusive OS lock on a persistent file.
    # The kernel releases it when its holder exits, killed or not, so a launcher
    # that dies mid-update cannot leave the update held. A create-only
    # lockfile could: its mere existence read as "a peer is updating", so every
    # later launch waited out the bound and skipped the update.
    lock_path = stamp_file.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a")
    if not _try_lock(lock_file):
        # Another process claimed the update -- which means it is running
        # `uv tool install`, tearing down and rewriting THIS process's own
        # installed tree while we run.  Returning False here said "no restart
        # needed" and let the caller carry on, so every not-yet-executed deferred
        # import was aimed at files being deleted.  An earlier fix handled
        # this for the lock WINNER (it re-execs); the loser was left behind on the
        # adjacent line.  Wait for the peer instead, then re-exec if it advanced
        # the stamp.  Terminating by construction: the re-exec'd process sees the
        # fresh stamp and early-returns above, so it never reaches this branch.
        try:
            return _await_peer_update(lock_file, stamp_file, fingerprint)
        finally:
            lock_file.close()
    try:
        # Re-check after acquiring lock — another process may have just updated.
        if stamp_file.exists() and stamp_file.read_text().strip() == fingerprint:
            return False
        # The stamp is deliberately NOT written here, before the install. Doing so
        # made a concurrent launch's early return above see the new fingerprint
        # while `uv tool install` was still rewriting the files that launch imports
        # from -- the same unsafe skip the lock-loser fix closed. It is
        # written only once the install has actually succeeded, below, which also
        # means a failed install is retried on the next launch rather than being
        # remembered as done.
        verbose = _update_verbose_requested()
        cmd = [*_UPDATE_CHILD, "update", "--force", "--package-only"] + ([] if verbose else ["--quiet"])
        # Captured even when verbose: the child's lines are replayed through the
        # tagged relay below rather than inherited raw.
        result = subprocess.run(
            cmd, cwd=project_path, capture_output=True, text=True, check=False, env=_out.record_relay_env()
        )
        if result.returncode != 0:
            # A failed update is not automatically a harmless no-op. `uv tool
            # install --force` tears the environment down before rebuilding it, so
            # an interrupted run can leave it with no packages — and reporting that
            # as "continuing with current version" sent users on to the next
            # command with a tool that could no longer start at all. Check the
            # environment before characterising the failure.
            self_venv = _running_uv_tool_venv()
            if self_venv is not None and not _tool_env_can_import(self_venv):
                _launch_reporter.active().error(
                    "update",
                    "auto-update failed AND left the installation broken — "
                    f"{self_venv} can no longer import ai_cli.\n"
                    f"  Repair it with:\n"
                    f"    uv pip install --python {_venv_interpreter(self_venv)} "
                    f"{'-e ' if _install_is_editable(self_venv) else ''}{project_path}",
                )
            else:
                _launch_reporter.active().warning(
                    "update", "auto-update failed; the existing installation is intact and still in use."
                )
            # Quieting the success path must never quiet a failure: with the
            # transcript captured rather than streamed, it is the only diagnostic
            # there is, so it is replayed in full here.
            captured = f"{result.stdout or ''}{result.stderr or ''}".rstrip()
            if captured:
                _out.relay(Tag.UPDATE, "update", captured, err=True)
            _record_update_failure(fingerprint)
            return False
        # Do not make a failed installation look current.  The caller must re-exec
        # after a successful installation because this process still has the old
        # template generator imported.
        # `ai update` pulls before installing, so the source can change after the
        # fingerprint above was calculated. Stamp the post-update tree: a lock
        # loser that observed the pulled source must re-exec after this install,
        # rather than continuing while its imported files have been replaced.
        installed_fingerprint = _installed_source_fingerprint(project_path) or fingerprint
        stamp_file.write_text(installed_fingerprint)
        _clear_update_failure_record()
        summary = (result.stdout or "").strip()
        if summary:
            _out.relay(Tag.UPDATE, "update", summary, err=False)
        warnings = (result.stderr or "").strip()
        if warnings:
            _out.relay(Tag.UPDATE, "update", warnings, err=True)
        return True
    finally:
        # The file stays: unlinking it would let the next launcher lock a fresh
        # inode while a waiter still polls this one.
        portalocker.unlock(lock_file)
        lock_file.close()


def trigger_background_update():
    if _auto_update_skipped():
        return
    state_file = _config.get_xdg_state_home() / "update_check.json"
    now = time.time()
    if state_file.exists():
        with contextlib.suppress(Exception):
            state = json.loads(state_file.read_text())
            if now - state.get("last_checked", 0) < 3600 * 24:
                return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_checked": now}))
    uv_bin = shutil.which("uv")
    if not uv_bin:
        # Warn but do not raise. This is an unrequested background check firing during
        # some other command, so a hard failure here would kill the foreground command
        # the user actually asked for (the AIH bug: bare "uv" + Popen without a shell
        # -> Windows CreateProcess raises FileNotFoundError -> `ai c 1` traceback).
        # Silent-skip would hide a permanently broken auto-updater, so warn on stderr.
        _launch_reporter.active().warning("update", "'uv' not found on PATH — skipping background update check.")
        return
    # Pass the resolved absolute path, not the bare name — see above.
    upgrade_cmd = [uv_bin, "tool", "upgrade", "ai-cli-utils"]
    if _should_use_uv_link_mode_copy(uv_bin):
        upgrade_cmd.append("--link-mode=copy")
    try:
        subprocess.Popen(
            upgrade_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        # Same reasoning: report, never propagate, so the foreground command survives.
        _launch_reporter.active().warning("update", f"background update check failed to launch: {exc}")


def _pkg_version_string() -> str:
    try:
        from importlib.metadata import version as _pkg_version

        return _pkg_version("ai-cli-utils")
    except Exception:
        return "unknown"


# Bound on how often the live-session template refresh may run. Each run spawns a
# ``tmux list-sessions`` subprocess plus a write and a chmod per live session, so a
# caller that re-enters it in a loop turns it into a subprocess storm against the
# tmux server and the state dir. A real `ai update` fires it once, so
# a budget of a few per minute is far above any legitimate use.
_REFRESH_BURST_LIMIT = 20
_REFRESH_BURST_WINDOW_SECS = 60.0
_REFRESH_CALL_TIMES: list[float] = []
_REFRESH_BURST_REPORTED_AT = 0.0


def _refresh_within_burst_budget() -> bool:
    """Record a refresh attempt; return False (loudly) once the burst budget is spent.

    Tracked both in-process and in the state dir, so a loop inside one process and a
    loop that re-execs ``ai update`` are both caught. A cooldown marker makes
    rejected calls no-ops rather than another state-dir write storm.
    """
    global _REFRESH_CALL_TIMES, _REFRESH_BURST_REPORTED_AT
    now = time.time()
    state_dir = _config.get_xdg_state_home()
    cooldown_path = state_dir / "refresh-template-cooldown"
    try:
        if 0 <= now - cooldown_path.stat().st_mtime < _REFRESH_BURST_WINDOW_SECS:
            return False
    except OSError:
        pass

    calls_path = state_dir / "refresh-template-calls.json"
    try:
        persisted = [float(t) for t in json.loads(calls_path.read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        persisted = []
    persisted = [t for t in persisted if 0 <= now - t < _REFRESH_BURST_WINDOW_SECS]
    in_process = [t for t in _REFRESH_CALL_TIMES if 0 <= now - t < _REFRESH_BURST_WINDOW_SECS]

    persisted.append(now)
    in_process.append(now)
    _REFRESH_CALL_TIMES = in_process[-_REFRESH_BURST_LIMIT * 2 :]
    attempts = max(len(persisted), len(in_process))
    if attempts <= _REFRESH_BURST_LIMIT:
        with contextlib.suppress(OSError):
            calls_path.parent.mkdir(parents=True, exist_ok=True)
            calls_path.write_text(json.dumps(persisted[-_REFRESH_BURST_LIMIT * 2 :]), encoding="utf-8", newline="\n")
        return True

    with contextlib.suppress(OSError):
        cooldown_path.touch(exist_ok=True)
    # Report once per window: a caller spinning at kHz would otherwise turn the
    # complaint into the same kind of storm the bound exists to stop.
    if now - _REFRESH_BURST_REPORTED_AT >= _REFRESH_BURST_WINDOW_SECS:
        _REFRESH_BURST_REPORTED_AT = now
        _out.error(
            Tag.UPDATE,
            "refresh",
            f"live session-template refresh attempted {attempts} times in "
            f"{int(_REFRESH_BURST_WINDOW_SECS)}s (limit {_REFRESH_BURST_LIMIT}) — refusing to run. "
            "Something is driving `ai update` in a loop; find and stop the caller.",
        )
    return False


def _write_stable_session_script(tmux_session: str) -> bool:
    """Bring ``sessions/<tmux_session>.sh`` in line with persisted metadata.

    A changed script bumps its mtime, which the running wrapper's hot-reload watches —
    so a live session picks up a new template on its next restart without a full
    ``ai c`` relaunch. An unchanged script is left untouched. Returns False only when
    the session has no usable metadata.
    """
    return _sync_stable_session_script(tmux_session) is not None


def _sync_stable_session_script(tmux_session: str) -> "bool | None":
    """Regenerate a session's stable script from metadata, skipping no-op writes.

    Returns True if the on-disk script changed, False if it was already current, and
    None if the session has no usable ``session-meta-*.json``.

    A probe session that cannot be regenerated is skipped without a warning: it is
    throwaway and never relaunched, so the failure (typically a repository with no
    registered task prefix) is nothing the user should fix.
    """
    state_dir = _config.get_xdg_state_home()
    meta_path = state_dir / f"session-meta-{tmux_session}.json"
    if not meta_path.exists():
        return None
    loaded = None
    try:
        loaded = meta = json.loads(meta_path.read_text(encoding="utf-8"))
        script = _engine_command._engine_script_from_meta(meta, expected_session=tmux_session)
    except Exception as exc:
        if isinstance(loaded, dict) and loaded.get("probe"):
            return None
        _out.emit(Tag.UPDATE, "refresh", f"  (warning: could not regenerate {tmux_session}: {exc})", err=True)
        return None
    return _engine_command._write_launch_script_if_changed(state_dir / "sessions" / f"{tmux_session}.sh", script)


def _refresh_live_session_scripts(quiet: bool = False) -> int:
    """Regenerate stable scripts for every live ai-cli tmux session.

    Called after ``ai update`` installs a new template so the wrapper's mtime
    hot-reload fires on each session's next restart. A session is "ai-cli-managed"
    iff it has a ``session-meta-*.json``. Best-effort; returns the count of scripts
    that actually changed — sessions already on the current template are left alone
    so they do not hot-reload for nothing.
    """
    if not _refresh_within_burst_budget():
        return 0
    from .session_enrol import heal_live_sessions

    try:
        ls = subprocess.run(
            tmux_binary.argv("list-sessions", "-F", "#{session_name}"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except Exception:
        return 0
    if ls.returncode != 0:
        return 0
    heal_live_sessions(names=ls.stdout.splitlines())
    refreshed = 0
    for sname in ls.stdout.split():
        if (_config.get_xdg_state_home() / f"session-meta-{sname}.json").exists() and _sync_stable_session_script(
            sname
        ):
            if not quiet:
                _out.emit(Tag.UPDATE, "refresh", f"  refreshed session template: {sname}")
            refreshed += 1
    return refreshed


# --- `ai internal` fast-path — machine-to-machine commands ---

_EMIT_TARGETS = {"terminal", "plain"}


def _internal_emit(args: list[str]) -> int:
    """``ai internal emit <tag> <level> <op> <terminal|plain> <text...>``: reply with one rendered record.

    The generated session script prints the reply itself, so it can fall back to
    the same grammar in plain text whenever this exits non-zero or replies empty.
    ``terminal`` styles the reply unless ``NO_COLOR`` or ``TERM=dumb`` says not to.
    ``op`` must be in the configured operation vocabulary. The record is also sent
    to the launch log and to telemetry, under their ``[output.sinks.*]`` settings.
    """
    usage = internal_usage("emit")
    if len(args) < 5 or args[1] not in _terminal._EMIT_LEVELS or args[3] not in _EMIT_TARGETS:
        _out.emit(Tag.INTERNAL, "usage", usage, err=True)
        return 1
    try:
        tag = Tag(args[0])
    except ValueError:
        _out.emit(Tag.INTERNAL, "usage", f"ai internal emit: unknown tag {args[0]!r}", err=True)
        return 1
    if args[2] not in _out.vocabulary():
        _out.emit(Tag.INTERNAL, "usage", f"ai internal emit: {args[2]!r} is not in the operation vocabulary", err=True)
        return 1
    color = args[3] == "terminal" and _out.color_allowed()
    record = _out.make_record(tag, " ".join(args[4:]), op=args[2], level=_terminal._EMIT_LEVELS[args[1]])
    _out.raw(Untagged.INTERNAL_REPLY, _out.render_record(record, color=color))
    _store_session_records([record])
    return 0


def _store_session_records(records: list[_out.Record]) -> None:
    """Send a session-script reply's records to its launch log and to telemetry.

    ``[output.sinks.*]`` decides what each sink keeps. The launch log is the one
    :func:`_handle_internal` attached from ``AI_CLI_LAUNCH_LOG``; without one the
    records still reach telemetry.
    """
    _out.store(records)
    _out.flush_sinks()


_RELOAD_REASONS = {
    "script-updated": "session script updated, reloading",
    "ai-cli-updated": "ai-cli updated, reloading the session template",
}


def _internal_progress(args: list[str]) -> int:
    """``ai internal progress <tag> <op> <terminal|plain> <attempt> <started> <reason>``: the reload row.

    The session supervisor runs this once per consecutive reload.
    ``started`` is the epoch second of the first reload in the run. The row turns
    into a warning at ``[output.progress.reload] warn_after`` and an error at
    ``error_after``, where the reply also leads with one persistent error line
    naming the stall and how to stop it, so a loop gets louder instead of looking
    healthy. ``terminal`` replies with an in-place row (no terminator) the next
    row replaces; ``plain`` with ordinary lines. Only an escalated row, and the
    persistent error, is stored in the launch log and in telemetry.
    """
    usage = internal_usage("progress")
    if (
        len(args) != 6
        or args[2] not in _EMIT_TARGETS
        or not args[3].isdigit()
        or not args[4].isdigit()
        or args[5] not in _RELOAD_REASONS
    ):
        _out.emit(Tag.INTERNAL, "usage", usage, err=True)
        return 1
    try:
        tag = Tag(args[0])
    except ValueError:
        _out.emit(Tag.INTERNAL, "usage", f"ai internal progress: unknown tag {args[0]!r}", err=True)
        return 1
    op = args[1]
    if op not in _out.vocabulary():
        _out.emit(Tag.INTERNAL, "usage", f"ai internal progress: {op!r} is not in the operation vocabulary", err=True)
        return 1
    attempt = int(args[3])
    elapsed = f"{max(0, int(time.time()) - int(args[4]))}s"
    thresholds = _out.settings().progress.reload
    level = _out.Level.INFO
    if attempt >= thresholds.error_after:
        level = _out.Level.ERROR
    elif attempt >= thresholds.warn_after:
        level = _out.Level.WARNING
    terminal = args[2] == "terminal"
    color = terminal and _out.color_allowed()
    row = _out.make_record(tag, f"{_RELOAD_REASONS[args[5]]} (attempt {attempt}, {elapsed})", op=op, level=level)
    reply = _out.render_progress(row, color=color, in_place=terminal)
    records = [row]
    if attempt == thresholds.error_after:
        stall = _out.make_record(
            tag,
            f"reloaded {attempt} times in a row in {elapsed} without reaching the agent; "
            "press Ctrl+C twice within 3 seconds to stop the session",
            op=op,
            level=_out.Level.ERROR,
        )
        persistent = _out.render_progress(stall, color=color, in_place=terminal)
        reply = persistent + ("\r\n" if terminal else "\n") + reply
        records.insert(0, stall)
    _out.raw(Untagged.INTERNAL_REPLY, reply)
    if level is not _out.Level.INFO:
        # A row that has not escalated is transient: the next row replaces it.
        _store_session_records(records)
    return 0


def _name_codex_session_command(args: list[str]) -> NoReturn:
    """``ai internal name-codex-session``: name a new Codex session, reporting into the launch log."""
    usage = internal_usage("name-codex-session")
    fifo_arg: str | None = None
    prompt_arg: str | None = None
    positional: list[str] = []
    rest = iter(args)
    for arg in rest:
        if arg in ("-f", "--fifo"):
            fifo_arg = next(rest, None)
        elif arg in ("-p", "--prompt-file"):
            prompt_arg = next(rest, None)
        else:
            positional.append(arg)
    if len(positional) != (1 if fifo_arg else 2):
        _out.emit(Tag.INTERNAL, "usage", usage, err=True)
        sys.exit(1)
    from .launch_logging import LAUNCH_LOG_ENV, open_launch_log

    log_path = os.environ.get(LAUNCH_LOG_ENV, "")
    launch_log = open_launch_log(log_path) if log_path else None
    previous_sink = _out.attach_file_sink(launch_log.write_line if launch_log is not None else None)
    codex_name = positional[-1]
    try:
        failure = _codex_session.name_session(
            codex_name,
            tmux_target=None if fifo_arg else positional[0],
            fifo=Path(fifo_arg) if fifo_arg else None,
            prompt_file=Path(prompt_arg) if prompt_arg else None,
        )
        if failure:
            _out.emit(
                Tag.INTERNAL,
                "session",
                f"{codex_name}: Codex session not named: {failure}; type /rename {codex_name} once in Codex",
                err=True,
            )
    finally:
        _out.flush_sinks()
        _out.attach_file_sink(previous_sink)
        if launch_log is not None:
            launch_log.close()
    sys.exit(1 if failure else 0)


def _handle_internal(argv: list[str]) -> None:
    """Handle `ai internal <action> [args...]` — invoked from bash hooks.

    Kept out of Click so sub-millisecond startup is preserved for hot paths.
    Always calls ``sys.exit`` — never returns.

    Every record any action emits also goes to the launch log the session script
    names in ``AI_CLI_LAUNCH_LOG``, stamped as it is emitted. The script exports that
    for its child body, whose stderr is the pane, so a relaunch's direnv, resume and
    restart lines reach the log exactly as the launcher's own do. Attaching it here,
    once, rather than per action is what stops an action from being added that
    reports only to the pane.
    """
    from .launch_logging import LAUNCH_LOG_ENV, open_launch_log

    _out.utf8_stdout_on_windows()
    log_path = os.environ.get(LAUNCH_LOG_ENV, "")
    if not log_path:
        _dispatch_internal(argv)
        return
    launch_log = open_launch_log(log_path)
    previous_sink = _out.attach_file_sink(launch_log.write_line)
    try:
        _dispatch_internal(argv)
    finally:
        _out.flush_sinks()
        _out.attach_file_sink(previous_sink)
        launch_log.close()


def _dispatch_internal(argv: list[str]) -> None:
    """The actions of :func:`_handle_internal`; every one ends in ``sys.exit``."""
    if not argv:
        _out.emit(Tag.INTERNAL, "usage", UNKNOWN_ACTION_USAGE, err=True)
        sys.exit(1)
    action = argv[0]
    if action not in INTERNAL_ACTIONS:
        _out.emit(Tag.INTERNAL, "usage", f"{UNKNOWN_ACTION_USAGE} (unknown action: {action})", err=True)
        sys.exit(1)
    if action == "codex-session-confirm":
        from .codex_session import confirm_from_environment

        sys.exit(confirm_from_environment(argv[1:]))
    if action == "agy-session-confirm":
        from .agy_session import confirm_from_environment

        sys.exit(confirm_from_environment(argv[1:]))
    if action == "codex-hook-contract" and len(argv) == 1:
        from .codex_session import hook_contract

        _out.raw(Untagged.INTERNAL_REPLY, json.dumps(hook_contract(), sort_keys=True))
        sys.exit(0)
    if action in ("restart-pin", "restart-detached", "restart-auto", "restart-remedy", "restart-exec"):
        from . import session_restart

        if action == "restart-exec" and len(argv) >= 3:
            sys.exit(session_restart.exec_replacement(argv[1], argv[2:]))
        if action == "restart-remedy" and len(argv) == 2:
            _out.raw(Untagged.INTERNAL_REPLY, session_restart.fenced_remedy(argv[1]))
            sys.exit(0)
        if action == "restart-pin" and argv[1:] == ["--probe"]:
            _out.raw(Untagged.INTERNAL_REPLY, session_restart.RESTART_PIN_PROTOCOL)
            sys.exit(0)
        if action == "restart-pin" and len(argv) == 3:
            status, transcript = session_restart.child_pin(argv[1], argv[2])
            if transcript:
                _out.raw(Untagged.INTERNAL_REPLY, transcript)
            sys.exit(status)
        if action == "restart-detached" and len(argv) == 2:
            report = session_restart.restart(argv[1], detached=True)
            sys.exit(0 if report["reason"] == "restarted" else 1)
        if action == "restart-auto" and len(argv) == 2:
            report = session_restart.restart_auto(argv[1])
            sys.exit(0 if report["reason"] in ("restarted", "no-trigger", "disabled") else 1)
        sys.exit(1)
    if action == "emit":
        # Before the config load: the session script runs this once per message.
        sys.exit(_internal_emit(argv[1:]))
    if action == "progress":
        sys.exit(_internal_progress(argv[1:]))
    config = _config.load_config()

    if action == "prepare-project-env":
        if len(argv) not in (2, 3):
            _out.emit(Tag.INTERNAL, "usage", internal_usage("prepare-project-env"), err=True)
            sys.exit(1)
        if len(argv) == 3 and _session_launch_state.launched_with(argv[2], "no_direnv"):
            _out.emit(Tag.SESSION, "direnv", "approval skipped (-D/--no-direnv)", err=True, level=_out.Level.DETAIL)
            sys.exit(0)
        prepared = _session.prepare_project_environment(_session.native_path(argv[1]), config=config)
        _out.emit(
            Tag.SESSION,
            "direnv",
            prepared.message,
            err=True,
            level=prepared.level,
            terminal=prepared.level is not _out.Level.DETAIL,
        )
        sys.exit(0 if prepared.ready else _direnv_setup.PROJECT_ENV_REFUSED_EXIT)
    if action == "finish-migrations":
        if len(argv) != 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("finish-migrations"), err=True)
            sys.exit(1)
        _finish_migrations_on_restart(argv[1], argv[2], LaunchReporter())
        sys.exit(0)
    elif action == "resolve-host-env":
        from .host_env import resolve_host_env

        source, host = resolve_host_env(config)
        _out.raw(Untagged.INTERNAL_REPLY, f"{source} {host}")
        sys.exit(0)
    elif action == "resolve-codex-display":
        from .codex_display import resolve_codex_display

        resolution = resolve_codex_display(os.environ)
        if resolution.reason:
            LaunchReporter().detail("display", resolution.reason)
        for variable, value in resolution.values.items():
            _out.raw(Untagged.INTERNAL_REPLY, f"{variable}={value}")
        sys.exit(0)
    elif action == "resolve-codex-session":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("resolve-codex-session"), err=True)
            sys.exit(1)
        thread = _codex_session.find_thread(argv[1])
        if thread:
            _out.raw(Untagged.INTERNAL_REPLY, thread)
        sys.exit(0)
    elif action == "bind-codex-pane":
        if len(argv) != 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("bind-codex-pane"), err=True)
            sys.exit(1)
        failure = _codex_session.bind_pane(argv[2], argv[1])
        if failure:
            _out.emit(Tag.INTERNAL, "session", f"{argv[2]}: Codex pane not recorded: {failure}", err=True)
        sys.exit(1 if failure else 0)
    elif action == "name-codex-session":
        _name_codex_session_command(argv[1:])
    elif action == "codex-publisher":
        from . import codex_publisher as _codex_publisher

        sys.exit(_codex_publisher.main(argv[1:]))
    elif action == "record-agent-identity":
        if len(argv) not in (3, 4) or not argv[2].isdigit():
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("record-agent-identity"),
                err=True,
            )
            sys.exit(1)
        from . import session_run_state as _run_state

        try:
            refusal = _run_state.record_agent(argv[1], int(argv[2]), argv[3] if len(argv) == 4 and argv[3] else None)
        except Exception as exc:
            refusal = type(exc).__name__
        if refusal:
            _out.emit(Tag.INTERNAL, "session", f"{argv[1]}: agent identity not recorded: {refusal}", err=True)
        sys.exit(1 if refusal else 0)
    elif action == "resolve-background-target":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("resolve-background-target"),
                err=True,
            )
            sys.exit(1)
        flags = {arg for arg in argv[3:] if arg.startswith("--") and "=" not in arg}
        positional = [arg for arg in argv[3:] if not arg.startswith("--")]
        held_seconds = 0.0
        hold_attempt = 0
        relaunch_started_at = 0.0
        for arg in argv[3:]:
            if arg.startswith("--held-seconds="):
                with contextlib.suppress(ValueError):
                    held_seconds = float(arg.partition("=")[2])
            elif arg.startswith("--hold-attempt="):
                with contextlib.suppress(ValueError):
                    hold_attempt = int(arg.partition("=")[2])
            elif arg.startswith("--relaunch-started-at="):
                with contextlib.suppress(ValueError):
                    relaunch_started_at = float(arg.partition("=")[2])
        resolution = _background_attach.resolve_background_target(
            config,
            Path(argv[1]),
            argv[2],
            positional[0] if positional else "",
            resume_follows="--resume-follows" in flags,
            prompted="--prompted" in flags,
            held_seconds=held_seconds,
            hold_attempt=hold_attempt,
            relaunch_started_at=relaunch_started_at,
            session_id=next((arg.partition("=")[2] for arg in argv[3:] if arg.startswith("--session-id=")), ""),
        )
        defer_hold_warning = "--defer-hold-warning" in flags
        if resolution.warning and (not defer_hold_warning or not resolution.hold or resolution.timed_out):
            _out.warning(Tag.INTERNAL, "resume", resolution.warning)
        if resolution.background_id:
            _out.raw(Untagged.INTERNAL_REPLY, resolution.background_id)
        if resolution.timed_out:
            _background_attach.record_hold_timeout(config, argv[2], resolution.warning or "", held_seconds)
            sys.exit(_background_attach.HOLD_TIMEOUT_EXIT_STATUS)
        if resolution.stopped:
            sys.exit(_background_attach.STOPPED_FOREIGN_EXIT_STATUS)
        # 75 (EX_TEMPFAIL) tells the supervisor script to hold: no attach, no resume.
        sys.exit(_background_attach.HOLD_EXIT_STATUS if resolution.hold else 0)
    elif action == "background-hold-attempt-limit":
        _out.raw(Untagged.INTERNAL_REPLY, str(_background_attach.hold_max_attempts(config)))
        sys.exit(0)
    elif action == "deliver-resume-prompt":
        if len(argv) < 4:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("deliver-resume-prompt"),
                err=True,
            )
            sys.exit(1)
        failure = _background_attach.deliver_resume_prompt(argv[1], argv[2], Path(argv[3]))
        if failure:
            _out.emit(Tag.INTERNAL, "resume", f"resume prompt not delivered: {failure}", err=True)
        sys.exit(1 if failure else 0)
    elif action == "resolve-continue-target":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("resolve-continue-target"),
                err=True,
            )
            sys.exit(1)
        cwd, title = Path(argv[1]), argv[2]
        restarting = "--restart" in argv[3:]

        def pick() -> "Path | None":
            found = (
                _pick_cc_restart_transcript(cwd, title)
                if restarting
                else _claude_resume._pick_cc_resume_transcript(cwd, title, Tag.INTERNAL)
            )
            if found is None:
                lone = _claude_resume._find_lone_mismatched_cc_session(cwd, title)
                if lone is not None and _claude_resume._confirm_mismatched_title_resume(title, lone):
                    found = lone
            return found

        try:
            matched, _restored = _claude_resume._pick_with_archive_restore(_claude_resume._cc_project_dir(cwd), pick)
        except _transcript_restore.TranscriptRestoreError as exc:
            _out.error(Tag.INTERNAL, "resume", str(exc))
            sys.exit(_RESTORE_FAILED_STATUS)
        except _claude_resume._ClaudeRestartTranscriptError as exc:
            _out.error(Tag.INTERNAL, "resume", str(exc))
            sys.exit(1)
        if matched is not None:
            _claude_resume._cc_session_id(matched)
            is_live, pid = _claude_resume._cc_session_is_live(matched)
            if is_live:
                if restarting:
                    _out.raw(Untagged.INTERNAL_REPLY, str(matched))
                    _out.emit(Tag.INTERNAL, "resume", f"Transcript {matched.stem} is still running.", err=True)
                else:
                    _out.emit(Tag.INTERNAL, "resume", _cc_live_session_warning(title, pid), err=True)
                sys.exit(2)
            _out.raw(Untagged.INTERNAL_REPLY, str(matched))
        sys.exit(0)
    elif action == "restore-transcript":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("restore-transcript"), err=True)
            sys.exit(1)
        try:
            _transcript_restore.restore_session(argv[1])
        except _transcript_restore.TranscriptRestoreError as exc:
            _out.error(Tag.INTERNAL, "resume", str(exc))
            sys.exit(_RESTORE_FAILED_STATUS)
        sys.exit(0)
    elif action == "release-color-slot":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("release-color-slot"), err=True)
            sys.exit(1)
        _iterm2._release_iterm2_color_slot(argv[1])
        sys.exit(0)
    elif action == "cleanup-session-files":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("cleanup-session-files"), err=True)
            sys.exit(1)
        from . import icon_generator as _ig_cs

        _ig_cs.cleanup_session_files(argv[1])
        sys.exit(0)
    elif action == "allocate-session-name":
        if len(argv) < 4:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("allocate-session-name"),
                err=True,
            )
            sys.exit(1)
        engine, project_prefix, name = argv[1], argv[2], argv[3]
        naming, project = _naming_from_internal_args(argv[4:])
        try:
            if project:
                _config.validate_remote_project(project, project_prefix)
        except _config.ProjectPrefixError as exc:
            _out.emit(Tag.INTERNAL, "allocate", str(exc), err=True)
            sys.exit(1)
        use_tmux = not _tmux_setup.config_opts_out(config)
        firstmate = "--firstmate" in argv[4:]
        try:
            _session_naming.validate_session_text(name, partial=True)
            if firstmate:
                name = _firstmate.chief_session_name(name)
            owner = (
                _config._find_project_dir(
                    _config.resolve_project_alias(
                        project, _config.get_project_aliases(project=project, prefix=project_prefix)
                    )
                )
                if project
                else _session.detect_repo_root()
            )
            if owner is None:
                raise _session_naming.naming_refusal(
                    "repo registration", project, "select a registered owning repository"
                )
            registered_alias = _session_naming.registered_repo_alias(Path(owner))
            if project_prefix.lower() != registered_alias:
                raise _session_naming.naming_refusal("repo alias", project_prefix, f"use {registered_alias!r}")
            launch_naming = _session_naming.resolve_launch_naming(project_prefix, config, prompt=True)
            _session_naming.validate_launch_input(
                name,
                repo_alias=registered_alias,
                host_alias=launch_naming.host_alias,
                legacy_repo=Path(owner) if launch_naming.legacy_prefix else None,
            )
            if naming.custom:
                _session_naming.validate_session_text(naming.custom)
        except _session_naming.HostAliasError as exc:
            _out.emit(Tag.INTERNAL, "allocate", str(exc), err=True)
            sys.exit(1)
        naming_prefix = launch_naming.prefix
        if "--resume" in argv[4:]:
            # A resume names an existing session on this host, or nothing: it never
            # reserves a name, so a NAME no session holds is refused here rather than
            # minted and then "resumed" by the launch that follows.
            project_dir = _config._find_project_dir(project) if project else None
            try:
                repo_root = project_dir if project_dir and project_dir.is_dir() else _session.detect_repo_root()
                target = _session_identity._resolve_resume_target(
                    engine,
                    naming_prefix,
                    launch_naming.legacy_prefix,
                    name,
                    is_remote=True,
                    bare=not use_tmux,
                    repo_root=Path(repo_root) if repo_root else None,
                    reporter=_launch_reporter.active(),
                    firstmate=firstmate,
                )
            except (RuntimeError, _session.SessionSlotAmbiguityError) as exc:
                _out.emit(Tag.INTERNAL, "allocate", str(exc), err=True)
                sys.exit(1)
            if target.session:
                session_id, ai_name = target.session, _session._session_slot_name(engine, target.session)
            else:
                session_id, ai_name = _session_identity._session_id(engine, target.title, True), target.title
            _out.raw(Untagged.INTERNAL_REPLY, json.dumps({"session_id": session_id, "ai_name": ai_name}))
            sys.exit(0)
        # The remote host names and reserves the session, so the row's machine is the
        # host that can see the worktree and release the name.
        from . import name_prompt as _name_prompt

        try:
            session_id, ai_name = _session_identity._resolve_session_identity(
                engine,
                naming_prefix,
                name,
                config,
                is_remote=True,
                use_tmux=use_tmux,
                legacy_prefix=launch_naming.legacy_prefix,
                naming=naming,
                repo=project or _config.get_current_project_name(),
                repo_alias=project_prefix,
                host_alias=launch_naming.host_alias,
                worktree=bool(config.get("worktree", {}).get("enabled", True)),
                dry_run=False,
                reporter=_launch_reporter.active(),
                raise_prompt_exit=True,
                firstmate=firstmate,
            )
        except _name_prompt.PromptExit as exc:
            if exc.code == _name_prompt.EXIT_REFUSED and exc.verdict is not None:
                _out.raw(
                    Untagged.INTERNAL_REPLY,
                    json.dumps(
                        {
                            "refused": True,
                            "verdict": exc.verdict,
                            "candidate": exc.candidate,
                            "reason": exc.message,
                        }
                    ),
                )
            _session_identity._naming_exit(_launch_reporter.active(), exc.message, exc.code)
        _out.raw(Untagged.INTERNAL_REPLY, json.dumps({"session_id": session_id, "ai_name": ai_name}))
        sys.exit(0)
    elif action == "resolve-chief-session":
        # Read-only: nothing is registered, named or reserved. Exit 1 with no reply when no
        # chief is running here, so the dispatching machine keeps its own placeholder.
        forwarded = argv[1:]

        def forwarded_value(flag: str) -> str:
            return forwarded[forwarded.index(flag) + 1] if flag in forwarded[:-1] else ""

        session_id = _running_chief_session(
            forwarded_value("--machine-key"), forwarded_value("--fm-home"), forwarded_value("--name")
        )
        if not session_id:
            sys.exit(1)
        _out.raw(Untagged.INTERNAL_REPLY, json.dumps({"session_id": session_id}))
        sys.exit(0)
    elif action == "get-version":
        _out.raw(Untagged.INTERNAL_REPLY, _pkg_version_string())
        sys.exit(0)
    elif action == "get-migration-format":
        from .session_migrate import MIGRATION_FORMAT

        _out.raw(Untagged.INTERNAL_REPLY, str(MIGRATION_FORMAT))
        sys.exit(0)
    elif action == "refresh-template":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("refresh-template"), err=True)
            sys.exit(1)
        from .session_enrol import heal_live_sessions

        heal_live_sessions()
        tmux_session = argv[1]
        state_dir = _config.get_xdg_state_home()
        meta_path = state_dir / f"session-meta-{tmux_session}.json"
        if not meta_path.exists():
            _out.emit(Tag.INTERNAL, "refresh", f"No session metadata for {tmux_session}", err=True)
            sys.exit(1)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            script = _engine_command._engine_script_from_meta(meta, expected_session=tmux_session)
        except Exception as exc:
            _out.emit(Tag.INTERNAL, "refresh", f"Failed to read session metadata: {exc}", err=True)
            sys.exit(1)
        stable_path = state_dir / "sessions" / f"{tmux_session}.sh"
        _engine_command._write_launch_script_if_changed(stable_path, script)
        _out.raw(Untagged.INTERNAL_REPLY, str(stable_path))
        sys.exit(0)
    elif action == "write-stable-script":
        if len(argv) < 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("write-stable-script"), err=True)
            sys.exit(1)
        if _write_stable_session_script(argv[1]):
            sys.exit(0)
        meta_path = _config.get_xdg_state_home() / f"session-meta-{argv[1]}.json"
        if meta_path.exists():
            reason = f"could not regenerate {argv[1]} from {meta_path}"
        else:
            reason = (
                f"no session metadata for {argv[1]} at {meta_path}: the session's supervisor writes it at "
                "start and removes it when it exits, so relaunch the session to rewrite its script"
            )
        _out.emit(Tag.INTERNAL, "refresh", reason, err=True)
        sys.exit(1)
    elif action == "notify":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("notify"), err=True)
            sys.exit(1)
        from .notifications import NotificationManager

        NotificationManager(argv[1]).notify(argv[2])
        sys.exit(0)
    elif action == "publish-event":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("publish-event"), err=True)
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(open_bus(config).publish_event(argv[1], argv[2]))
        sys.exit(0)
    elif action == "acquire-generation-lease":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("acquire-generation-lease"), err=True)
            sys.exit(1)
        try:
            import portalocker

            descriptor = int(argv[1])
            if descriptor < 0:
                raise ValueError("file descriptor must be non-negative")
            # The shell opened this descriptor and keeps its copy open after this
            # short helper exits. `flock` locks belong to that shared open file
            # description, so the shell remains the sole lifetime lease holder.
            with os.fdopen(os.dup(descriptor), "a+") as lease_file:
                portalocker.lock(lease_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except Exception as exc:
            _out.emit(Tag.INTERNAL, "lease", f"generation lease unavailable: {exc}", err=True)
            sys.exit(1)
        sys.exit(0)
    elif action == "publish-heartbeat":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("publish-heartbeat"),
                err=True,
            )
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        try:
            data = json.loads(argv[2])
        except json.JSONDecodeError as e:
            _out.emit(Tag.INTERNAL, "heartbeat", f"Invalid JSON: {e}", err=True)
            sys.exit(1)
        from .session_enrol import heal_live_sessions

        # Existing supervisors call this installed helper even while their agent
        # never exits. Package upgrades can therefore refresh their stable script
        # and register them without restarting a running session.
        heal_live_sessions(names=[argv[1]])
        # The wrapper supplies its generation token only after it has acquired its
        # lifetime lease.  Local persistence is deliberately independent from the
        # best-effort message publication below: a ledger failure must not suppress
        # an existing heartbeat delivery attempt, and a tokenless caller gains no
        # local reap evidence.
        if len(argv) >= 5:
            generation_token = argv[3]
            supervisor_pid = argv[4]
            try:
                marker = subprocess.run(
                    tmux_binary.argv("show-options", "-t", argv[1], "-v", "@ai_cli_session_generation"),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                pane = subprocess.run(
                    tmux_binary.argv("list-panes", "-t", argv[1], "-F", "#{pane_pid}\t#{pane_dead}"),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                live_supervisor = any(
                    fields == [supervisor_pid, "0"]
                    for fields in (line.split("\t") for line in pane.stdout.splitlines())
                )
                if (
                    marker.returncode != 0
                    or marker.stdout.strip() != generation_token
                    or pane.returncode != 0
                    or not supervisor_pid.isdecimal()
                    or int(supervisor_pid) <= 0
                    or not live_supervisor
                ):
                    _out.emit(Tag.INTERNAL, "heartbeat", "heartbeat ledger not written: generation_mismatch", err=True)
                else:
                    from .stale_session_reaper import write_heartbeat

                    if not write_heartbeat(_config.get_xdg_state_home(), argv[1], generation_token):
                        _out.emit(
                            Tag.INTERNAL, "heartbeat", "heartbeat ledger not written: heartbeat_invalid", err=True
                        )
            except Exception:
                _out.emit(Tag.INTERNAL, "heartbeat", "heartbeat ledger not written: heartbeat_invalid", err=True)
        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(open_bus(config).publish_heartbeat(argv[1], data))
        from .session_restart import schedule_auto

        schedule_auto(argv[1], config)
        sys.exit(0)
    elif action == "return-tmux-client":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("return-tmux-client"), err=True)
            sys.exit(1)
        sys.exit(0 if _tmux_ownership.return_switched_client(argv[1]) else 1)
    elif action == "revoke-heartbeat":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("revoke-heartbeat"), err=True)
            sys.exit(1)
        from .stale_session_reaper import remove_heartbeat

        # A clean supervisor exit may revoke only the record it created.  A failed
        # revoke is intentionally non-fatal and cannot remove another generation.
        remove_heartbeat(_config.get_xdg_state_home(), argv[1], argv[2])
        sys.exit(0)
    elif action == "publish-session-event":
        if len(argv) < 3:
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("publish-session-event"),
                err=True,
            )
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        session_id = argv[1]
        event_verb = argv[2]
        subject = f"session.{session_id}.{event_verb}"
        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(
                open_bus(config).publish(subject, {"session_id": session_id, "event": event_verb, "ts": time.time()})
            )
        sys.exit(0)
    elif action == "publish":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("publish"), err=True)
            sys.exit(1)
        import asyncio

        from .event_bus import open_bus

        subject = argv[1]
        try:
            payload = json.loads(argv[2])
        except (json.JSONDecodeError, IndexError):
            payload = {}
        # Bus unavailable or misconfigured: non-fatal
        with contextlib.suppress(Exception):
            asyncio.run(open_bus(config).publish(subject, payload))
        sys.exit(0)
    elif action == "quota-subscriber":
        _internal_quota_subscriber(config)
        sys.exit(0)
    elif action == "set-iterm2-name":
        if len(argv) < 3:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("set-iterm2-name"), err=True)
            sys.exit(1)
        # Resolve the physical pane by tty: accept a tty directly, or a tmux
        # session name whose live client tty we look up. tty matching renames
        # exactly the visible pane and can't collide across sessions.
        target = argv[1]
        tty = target if target.startswith("/dev/") else _iterm2._iterm_pane_tty_for_tmux_session(target)
        # Non-zero when nothing was renamed (no iTerm2 API on this host, or no pane on
        # that tty), so the session script can fall back to an escape sequence.
        sys.exit(0 if _iterm2._set_iterm2_name_by_tty(tty, argv[2]) else 1)
    elif action == "refresh-iterm2-sessions":
        # Spawned detached by a launch from an iTerm2 pane; argv[1] is the launch's own
        # record, which the pass leaves alone.
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("refresh-iterm2-sessions"), err=True)
            sys.exit(1)
        _session_registry.refresh(skip_ids={argv[1]}, timeout=_session_registry.DEFERRED_REFRESH_TIMEOUT_SECONDS)
        sys.exit(0)
    elif action == "resume-reconnect":
        if len(argv) != 2:
            _out.emit(Tag.INTERNAL, "usage", internal_usage("resume-reconnect"), err=True)
            sys.exit(1)
        try:
            state = _transport.load_reconnect_handoff(Path(argv[1]))
        except (OSError, ValueError) as exc:
            _out.error(Tag.INTERNAL, "reconnect", f"cannot load reconnect handoff {argv[1]}: {exc}")
            sys.exit(1)
        log_path = str(state.get("launch_log_path") or "")
        launch_log = None
        if log_path:
            from . import launch_logging as _launch_logging

            os.environ[_launch_logging.LAUNCH_LOG_ENV] = log_path
            with contextlib.suppress(OSError):
                launch_log = _launch_logging.open_launch_log(log_path)
                launch_log.install_stderr()
        reporter = _launch_reporter.active()
        record_id = state.get("record_id") or None
        handoff_session_name = str(state.get("session_name") or "") or None
        on_clean_exit = (
            functools.partial(
                _session_launch._mark_session_ended,
                reporter,
                record_id,
                kind="remote",
                name=handoff_session_name,
                remote_session=handoff_session_name,
                launcher_pid=os.getpid(),
            )
            if record_id
            else None
        )
        on_exit_receipt = (lambda: _remote_launch._receive_remote_exit(record_id)) if record_id else None
        try:
            if state["mode"] == "ssh":
                outcome_raw = state.get("outcome_path")
                rc = _transport.run_ssh_with_reconnect(
                    list(state["ssh_args"]),
                    list(state["cleanup_cmd"]),
                    max_attempts=int(state.get("max_attempts", 10)),
                    backoff_seconds=float(state.get("backoff_seconds", 2.0)),
                    max_backoff_seconds=float(state.get("max_backoff_seconds", 30.0)),
                    on_clean_exit=on_clean_exit,
                    stable_seconds=float(state.get("stable_seconds", 300.0)),
                    outcome_path=Path(outcome_raw) if outcome_raw else None,
                    auth_wait_seconds=float(state.get("auth_wait_seconds", 4 * 3600.0)),
                    auth_backoff_seconds=float(state.get("auth_backoff_seconds", 30.0)),
                    max_auth_backoff_seconds=float(state.get("max_auth_backoff_seconds", 900.0)),
                    auth_fault_patterns=tuple(
                        state.get("auth_fault_patterns") or _transport.DEFAULT_AUTH_FAULT_PATTERNS
                    ),
                    network_wait_seconds=float(state.get("network_wait_seconds", 4 * 3600.0)),
                    network_backoff_seconds=float(state.get("network_backoff_seconds", 5.0)),
                    max_network_backoff_seconds=float(state.get("max_network_backoff_seconds", 60.0)),
                    network_fault_patterns=tuple(
                        state.get("network_fault_patterns") or _transport.DEFAULT_NETWORK_FAULT_PATTERNS
                    ),
                    on_exit_receipt=on_exit_receipt,
                    diagnostic_ssh_args=list(state["diagnostic_ssh_args"])
                    if state.get("diagnostic_ssh_args")
                    else None,
                    remote_diagnostic_file=str(state.get("remote_diagnostic_file") or ""),
                    terminal_exit_codes=tuple(
                        state.get("terminal_exit_codes") or _transport.DEFAULT_REMOTE_TERMINAL_EXIT_CODES
                    ),
                    record_id=record_id,
                    _handoff=state,
                )
            else:
                import asyncio as _asyncio

                raw_cfg = state.get("config")
                loop_cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
                try:
                    rc = _asyncio.run(
                        _transport._run_transport_loop(
                            list(state["ssh_args"]),
                            list(state["mosh_args"]),
                            list(state["cleanup_cmd"]),
                            str(state["session_name"]),
                            loop_cfg,
                            tailscale_host=str(state.get("tailscale_host") or ""),
                            diagnostic_ssh_args=list(state["diagnostic_ssh_args"])
                            if state.get("diagnostic_ssh_args")
                            else None,
                            remote_diagnostic_file=str(state.get("remote_diagnostic_file") or ""),
                            on_exit_receipt=on_exit_receipt,
                            on_clean_exit=on_clean_exit,
                            ssh_diagnostic_args=list(state["ssh_diagnostic_args"])
                            if state.get("ssh_diagnostic_args")
                            else None,
                            terminal_exit_codes=tuple(
                                state.get("terminal_exit_codes") or _transport.DEFAULT_REMOTE_TERMINAL_EXIT_CODES
                            ),
                            record_id=record_id,
                            _handoff=state,
                        )
                    )
                finally:
                    _transport._maybe_stop_vpn_watcher()
        finally:
            if launch_log is not None:
                launch_log.close()
        sys.exit(rc or 0)
    elif action == "open-vscode-remote":
        if len(argv) not in (3, 4):
            _out.emit(
                Tag.INTERNAL,
                "usage",
                internal_usage("open-vscode-remote"),
                err=True,
            )
            sys.exit(1)
        from .vscode import open_vscode_remote

        try:
            status = open_vscode_remote(argv[1], argv[2], argv[3] if len(argv) == 4 else "")
        except (OSError, ValueError) as exc:
            _out.emit(Tag.INTERNAL, "open", f"VS Code remote open failed: {exc}", err=True)
            sys.exit(1)
        sys.exit(status)
    else:
        _out.emit(Tag.INTERNAL, "usage", f"{UNKNOWN_ACTION_USAGE} (unknown action: {action})", err=True)
        sys.exit(1)


async def _on_quota_snapshot_handler(data: dict) -> None:
    """Process one inbound quota.snapshot message.

    Extracted from the ``_on_quota_snapshot_msg`` closure inside
    ``_internal_quota_subscriber`` so it can be unit-tested independently.
    """
    from .quota_db import record_quota_snapshot

    with contextlib.suppress(Exception):
        record_quota_snapshot(
            usage_percent=data["usage_percent"],
            session_pct=data.get("session_pct"),
            weekly_sonnet_pct=data.get("weekly_sonnet_pct"),
            weekly_model_name=data.get("weekly_model_name"),
            extra_pct=data.get("extra_pct"),
            reset_at=data.get("reset_at"),
        )


def _internal_quota_subscriber(config: dict) -> None:
    # Persistent daemon: subscribes to quota.snapshot through a durable consumer on the bus.
    # Runs as a Circus-managed process on Mac, independent of CC session lifecycle.
    # Missed messages during downtime are replayed on reconnect (durable consumer).
    import asyncio

    from .event_bus import open_bus

    # Not covered: subscribe_durable blocks indefinitely on success; exception
    # path requires a live bus to fail mid-subscription.
    with contextlib.suppress(Exception):
        asyncio.run(
            open_bus(config).subscribe_durable(
                "quota.snapshot",
                "quota-subscriber-mac",
                _on_quota_snapshot_handler,
            )
        )


def _running_uv_tool_venv() -> "Path | None":
    """Return the uv tool environment this interpreter runs from, else None.

    uv writes ``uv-receipt.toml`` at the root of every tool environment, so its
    presence beside ``sys.prefix`` identifies one exactly — no ``uv tool dir``
    round trip, and it stays correct however uv relocates its directories.
    """
    if sys.prefix == sys.base_prefix:
        return None  # not a virtual environment at all
    prefix = Path(sys.prefix)
    return prefix if (prefix / "uv-receipt.toml").is_file() else None


def _venv_interpreter(venv: "Path") -> "Path":
    """Path to a venv's interpreter, on either platform layout."""
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


_INHERITED_LAUNCH_REASON_VAR = _iterm2_restore.INHERITED_LAUNCH_REASON_VAR


def _take_launch_reason(env: "MutableMapping[str, str]") -> str:
    """Remove the launch reason from ``env`` and return it when it was set for this launch.

    A relaunch hands ``ai c`` its reason in the environment of that one command
    (``AI_CLI_LAUNCH_REASON=<cause> ai c ...``, as ``ai iterm2 restore`` types it). A session
    hands its reason to its first agent the same way, marked with
    ``AI_CLI_INHERITED_LAUNCH_REASON``, so an ``ai c`` run from inside that session sees a
    reason equal to the mark and starts fresh. Both are removed, so nothing this launch
    starts, the tmux server included, inherits either.
    """
    reason = env.pop(_engine_command._LAUNCH_REASON_VAR, "")
    inherited = env.pop(_INHERITED_LAUNCH_REASON_VAR, None)
    return "" if inherited is not None and reason == inherited else reason


def _normalized_dist_name(package: str) -> str:
    return re.sub(r"[-_.]+", "_", package).lower()


def _site_packages_dirs(venv: "Path") -> list["Path"]:
    dirs: list[Path] = []
    for pattern in ("lib/python*/site-packages", "Lib/site-packages"):
        for candidate in venv.glob(pattern):
            if candidate.is_dir():
                dirs.append(candidate)
    return dirs


def _direct_url_is_editable(site: "Path", dist: str | None) -> bool:
    for dist_info in site.glob("*.dist-info"):
        if dist is not None:
            stem = dist_info.name.removesuffix(".dist-info")
            pkg_part = stem.split("-", 1)[0]
            if _normalized_dist_name(pkg_part) != dist:
                continue
        direct_url = dist_info / "direct_url.json"
        if not direct_url.is_file():
            continue
        try:
            payload = json.loads(direct_url.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        dir_info = payload.get("dir_info") if isinstance(payload, dict) else None
        if isinstance(dir_info, dict) and dir_info.get("editable") is True:
            return True
    return False


def _uv_tool_dir(uv_bin: str) -> "Path":
    override = os.environ.get("UV_TOOL_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    try:
        tool_result = subprocess.run([uv_bin, "tool", "dir"], capture_output=True, text=True, timeout=5, check=False)
        tool_dir_str = tool_result.stdout.strip() if tool_result.returncode == 0 else ""
        if tool_dir_str:
            return Path(tool_dir_str)
    except OSError:
        pass
    return _config.get_xdg_data_home().parent / "uv" / "tools"


def _find_uv_tool_venv(uv_bin: str, package: str) -> "Path | None":
    tool_dir = _uv_tool_dir(uv_bin)
    candidates = [package]
    lowered = package.lower()
    if lowered != package:
        candidates.append(lowered)
    for name in candidates:
        candidate = tool_dir / name
        if candidate.is_dir():
            return candidate
    return None


def _install_is_editable(venv: "Path", package: str | None = None) -> bool:
    """Whether this tool environment holds (or is recorded as) an editable install.

    Self-update must preserve editability, and NOT because editable is nicer.  A
    plain install silently converts the environment to a copied snapshot, and the
    fleet installer treats a missing editable marker as damage to repair with
    ``uv tool install --force --editable`` — which deletes and rebuilds the whole
    environment, taking ``~/.local/bin/ai`` with it.  Two owners then alternate
    forever, and every install-side repair is an outage window in which a fresh
    shell cannot resolve ``ai`` at all.

    Both evidence sources are consulted because they answer different questions.
    A marker in ``site-packages`` (or PEP 610 ``direct_url.json``) is ground
    truth about the CURRENT state.  uv's own ``uv-receipt.toml`` records the
    ORIGINAL intent and is not rewritten by ``uv pip install``, so it still
    reads ``editable`` after a plain install has already clobbered the marker —
    which is exactly the state that needs healing, so either being true means
    install editably.
    """
    dist = _normalized_dist_name(package) if package else None
    for site in _site_packages_dirs(venv):
        if _direct_url_is_editable(site, dist):
            return True
        if dist is None:
            if any(site.glob("__editable__*")) or any(site.glob("*_editable_impl_*")):
                return True
        else:
            for marker in (*site.glob("__editable__*"), *site.glob("*_editable_impl_*")):
                if dist in _normalized_dist_name(marker.name):
                    return True
    try:
        receipt = (venv / "uv-receipt.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    return "editable" in receipt


def _launch_install_origin() -> InstallOrigin:
    """Classify installation origin only when the available evidence supports it."""
    venv = _running_uv_tool_venv()
    if venv is not None and _install_is_editable(venv):
        return InstallOrigin.EDITABLE_CHECKOUT
    # An ordinary copied environment may have come from PyPI, another index, a
    # wheel, or a direct URL. Do not call it PyPI without source metadata.
    return InstallOrigin.UNKNOWN


@dataclass(frozen=True)
class _LaunchClient:
    checkout: Path
    check: ClientCheck


def _sync_launch_client(config: dict, origin: InstallOrigin) -> "_LaunchClient | None":
    """Fast-forward this machine's editable client checkout before a remote launch.

    Only an editable install runs straight from its checkout, so only then is the
    checkout's position the client's version. ``_auto_update_if_stale`` cannot see
    a checkout that is behind: it fingerprints the files on disk, and an unpulled
    checkout's files match what was last installed from them.
    """
    if origin is not InstallOrigin.EDITABLE_CHECKOUT:
        return None
    checkout = _find_aicli_project_path(config)
    if checkout is None or not (checkout / ".git").exists():
        return None
    return _LaunchClient(checkout, sync_client_checkout(checkout))


def _install_decision(client: "_LaunchClient | None", reinstalled: bool, *, skipped: bool = False) -> str:
    if client is not None:
        check = client.check
        if check.state is ClientState.SYNCED:
            return f"fast-forwarded {check.behind} commit(s) from origin/main; restarting"
        if check.state is ClientState.BEHIND:
            return f"{check.behind} commit(s) behind origin/main, not updated"
    if skipped:
        decision = f"skipped ({SKIP_AUTO_UPDATE_ENV})"
    else:
        decision = "reinstalled; restarting" if reinstalled else "current"
    if client is not None and client.check.state is ClientState.UNCHECKED:
        return f"{decision} locally; could not check origin/main ({client.check.reason})"
    return decision


def _tool_env_can_import(venv: "Path", module: str = "ai_cli") -> bool:
    """Whether a *fresh* interpreter from ``venv`` can import ``module``.

    Must be a subprocess: this process already holds the module in memory, so an
    in-process import proves nothing about what survived on disk.
    """
    py = _venv_interpreter(venv)
    if not py.exists():
        return False
    try:
        probe = subprocess.run(
            [str(py), "-c", f"import {module}"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except OSError:
        return False
    return probe.returncode == 0


def _should_use_uv_link_mode_copy(uv_bin: str, target_dir: "Path | None" = None) -> bool:
    """Detect if uv's cache and install target dirs are on different filesystems.

    When uv's cache directory and its install target directory reside on
    different filesystems (e.g. cache on NFS/EFS, target on local disk), hardlinking
    is physically impossible and uv falls back to copying with a warning. Detecting
    this condition lets us pass --link-mode=copy explicitly to suppress the warning.

    This decision is portable (os.stat().st_dev comparison works on Linux, macOS,
    and Windows) and automatic — no user-facing flag needed.

    Args:
        uv_bin: Path to the uv executable.
        target_dir: Optional target directory to check (e.g., a venv path for
            `uv pip install`). If None, checks the tool install directory.

    Returns True if the filesystems differ (use --link-mode=copy), False if they
    match (let uv hardlink), or False on any error (preserve default behavior).

    Implementation notes:
    - Resolve uv's cache directory via `uv cache dir` rather than reading UV_CACHE_DIR
      ourselves: this matches uv's own resolution (env var > platform default) and
      stays correct if uv's fallback logic changes. Cheap subprocess (exits immediately).
    - Resolve the tool install directory via `uv tool dir` if target_dir is None.
      If that returns nothing (on some uv versions), fall back to the platform-appropriate
      default.
    - If the target directory does not exist yet (first install), walk up to the
      nearest existing ancestor before stat'ing — st_dev is an inode property, so
      any ancestor on the same filesystem carries the same value.
    - On any failure (uv not found, command error, path stat error), return False
      to preserve the current "no explicit --link-mode" behavior — never let this
      detection break an update.
    """
    try:
        # Resolve uv's cache directory the way uv itself does.
        cache_result = subprocess.run([uv_bin, "cache", "dir"], capture_output=True, text=True, timeout=5, check=False)
        if cache_result.returncode != 0:
            return False
        cache_dir = Path(cache_result.stdout.strip())
        if not cache_dir or not cache_dir.exists():
            return False

        # Resolve the target directory.
        if target_dir is None:
            # Resolve the tool install directory. `uv tool dir` may print nothing on some
            # versions; fall back to the platform-appropriate default if so.
            tool_result = subprocess.run(
                [uv_bin, "tool", "dir"], capture_output=True, text=True, timeout=5, check=False
            )
            tool_dir_str = tool_result.stdout.strip() if tool_result.returncode == 0 else ""
            # Kept as if/else rather than a ternary (SIM108) to preserve the
            # else-branch comment documenting the platform defaults.
            if tool_dir_str:  # noqa: SIM108
                install_dir = Path(tool_dir_str)
            else:
                # Platform-specific default tool install location (uv 0.1.x - 0.5.x behavior).
                # Windows: %LOCALAPPDATA%\uv\tools or ~/.local/share/uv/tools
                # Unix: ~/.local/share/uv/tools
                install_dir = Path.home() / ".local" / "share" / "uv" / "tools"
        else:
            install_dir = target_dir

        # The target directory may not exist yet on a first install. Walk up to the
        # nearest existing ancestor — st_dev is the same for every path on that filesystem.
        target = install_dir
        while not target.exists():
            parent = target.parent
            if parent == target:
                # Reached the root without finding an existing ancestor.
                return False
            target = parent

        cache_dev = cache_dir.stat().st_dev
        target_dev = target.stat().st_dev
        return cache_dev != target_dev

    except Exception:
        # Preserve current behavior (no --link-mode flag) on any error.
        return False


# --- Command implementations (invoked by Click handlers below) ---


def _project_name(pyproject: bytes) -> str | None:
    """``[project] name`` from pyproject.toml's bytes, or None when it cannot be read."""
    try:
        name = tomllib.loads(pyproject.decode("utf-8")).get("project", {}).get("name")
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
        return None
    return name if isinstance(name, str) and name.strip() else None


def _run_update_step(
    cmd: list[str],
    *,
    tag: Tag,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    quiet: bool = False,
) -> tuple[int, str]:
    """Run one update subprocess; stream tagged lines live when verbose, capture when quiet."""
    if quiet:
        result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)
        return result.returncode, f"{result.stdout or ''}{result.stderr or ''}"
    with subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    ) as proc:
        captured: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            captured.append(line)
            _out.relay(tag, "update", line, err=False)
        return proc.wait(), "".join(captured)


def _do_update_or_deploy(force_reinstall: bool, config: dict, quiet: bool = False, package_only: bool = False) -> None:
    """Pull, bump the version so uv cannot serve a cached build, and install.

    ``quiet`` captures git's and uv's output instead of streaming it, and reports
    one summary line naming the version that was installed. It exists for the
    session-launch auto-update, where the full transcript scrolled past every
    launch immediately before the session painted. Failures are never quiet: the
    captured transcript is printed in full on stderr.

    The launch's own update (``package_only``) reinstalls this package alone; a hand-typed
    ``ai update --force`` keeps uv's full ``--reinstall``, which also reinstalls every
    dependency and revalidates each against the index (``--refresh``), so it can repair a
    damaged dependency. On one Linux host, warm cache, an editable install of this package
    took 0.87 to 0.91 s with ``--reinstall`` and 0.52 to 0.69 s with
    ``--reinstall-package``, three runs each: a saving, but not the cost of a slow
    launch-time reinstall, which the one-line summary's step times now name.

    Stale bytecode is cleared only under ``src/``: the checkout root also holds
    ``.worktrees/``, every other session's tree and virtualenv, whose caches are theirs,
    and walking them cost a cold 10 s on one host.
    """
    project_path = _find_aicli_project_path(config)
    if project_path is None:
        _out.error(Tag.UPDATE, "update", "could not locate ai-cli-utils source. Set [deploy] project_path in config.")
        sys.exit(1)
    pyproject = project_path / "pyproject.toml"
    if not pyproject.exists():
        _out.error(
            Tag.UPDATE, "update", f"pyproject.toml not found at {project_path}. Set [deploy] project_path in config."
        )
        sys.exit(1)
    started = time.monotonic()
    # Restore pyproject.toml before pull — it may be dirty from an interrupted previous update
    _run_update_step(
        ["git", "checkout", "--", "pyproject.toml"],
        tag=Tag.GIT,
        cwd=project_path,
        env=_git_env(),
        quiet=quiet,
    )
    if not quiet:
        _out.emit(Tag.UPDATE, "update", "Pulling latest from origin...")
    # Shape B: `git pull --rebase --autostash` exits 0 even when its
    # automatic stash pop conflicted, so the exit code alone cannot be trusted
    # (measured on git 2.43.0 and 2.55.0). Left unchecked this strands the
    # checkout: the index keeps conflict stages, every later pull refuses with
    # "Pulling is not possible because you have unmerged files", and the repo
    # never advances again. That is how the remote build host sat 50 commits
    # behind for five days while its disk filled — docs/bugs/stranded-autostash.md.
    pull, stranded = pull_rebase_autostash(project_path, autostash_if_clean=True)
    # A conflicted index means the pull could not advance the checkout — whether
    # this run caused it or a previous one did. Either way the source tree is
    # stale and cannot be built from, and every later pull will refuse too, so
    # this must be fatal rather than a warning that scrolls past.
    try:
        _conflicted = unmerged_paths(project_path)
    except GitProbeError as e:
        # Cannot verify; refuse rather than install from an unverifiable tree.
        _conflicted = {f"<unverifiable: {e}>"}
    if stranded or _conflicted:
        detail = stranded or f"pre-existing conflict in {', '.join(sorted(_conflicted))}"
        _out.error(
            Tag.UPDATE,
            "update",
            f"{project_path} has a conflicted index ({detail}); "
            f"git pull exited {pull.returncode}.\n"
            f"  Refusing to install from a half-applied checkout — it would ship broken or stale code.\n"
            f"  Nothing has been discarded. Resolve, then re-run:\n"
            f"    git -C {project_path} status\n"
            f"    git -C {project_path} stash list",
        )
        sys.exit(1)
    if pull.returncode != 0:
        # Tree is intact (nothing new conflicted, no autostash stranded), so the
        # pull merely failed — e.g. no network. Installing the current checkout
        # is still valid; say so rather than pretending the pull worked.
        _out.warning(
            Tag.UPDATE,
            "update",
            f"git pull failed (exit {pull.returncode}); installing the current checkout.\n  {pull.stderr.strip()}",
        )
    # Abort if pull left unresolved conflict markers — installing with conflicts produces a broken package
    src_dir = project_path / "src"
    conflict_files = []
    if src_dir.is_dir():
        for py_file in src_dir.rglob("*.py"):
            try:
                text = py_file.read_text(errors="replace")
                if any(ln.startswith(("<<<<<<< ", ">>>>>>> ")) for ln in text.splitlines()):
                    conflict_files.append(py_file.relative_to(project_path))
            except OSError:
                pass
    if conflict_files:
        _out.error(Tag.UPDATE, "update", "unresolved git conflict markers found — resolve before installing:")
        for f in conflict_files:
            _out.emit(Tag.UPDATE, "update", f"  {f}", err=True)
        sys.exit(1)
    # Read version after pull so the bump applies to the current remote state.
    #
    # Bytes, not text, for the whole round trip. Path.read_text() applies
    # universal-newline translation, so a CRLF pyproject.toml arrived as LF in
    # memory and the restore below wrote LF back to disk: the version bump was
    # reverted but the line endings were not, leaving a whole-file phantom diff
    # that re-appeared on every single update run. Only `git checkout --
    # pyproject.toml` above kept it from being noticed. write_bytes() translates
    # nothing, so the restore is byte-identical whatever the file's endings are.
    original = pyproject.read_bytes()
    m = re.search(rb'^(version\s*=\s*")([^"]+)(")', original, re.MULTILINE)
    if not m:
        _out.error(Tag.UPDATE, "update", "could not find version in pyproject.toml")
        sys.exit(1)
    old_version = m.group(2).decode("utf-8", "replace")
    pulled = time.monotonic()
    package = _project_name(original) or "ai-cli-utils"
    if not force_reinstall:
        reinstall, full_reinstall = [], []
    elif package_only:
        reinstall = full_reinstall = ["--reinstall-package", package]
    else:
        reinstall, full_reinstall = ["--force-reinstall"], ["--reinstall"]
    base = re.sub(r"\.post\d+$", "", old_version)
    new_version = f"{base}.post{int(time.strftime('%Y%m%d%H%M%S'))}"
    if not quiet:
        _out.emit(Tag.UPDATE, "update", f"Updating {old_version} → {new_version}")
    uv_bin = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    exit_code = 0
    captured = ""
    try:
        pyproject.write_bytes(original[: m.start(2)] + new_version.encode("utf-8") + original[m.end(2) :])
        # `uv tool install --force` REPLACES the tool environment: it deletes the
        # existing one and rebuilds it. When the tool being updated is the one
        # currently running, that environment holds this interpreter's own mapped
        # image (<venv>/Scripts/python.exe), and Windows refuses to unlink a mapped
        # image — `Access is denied. (os error 5)`. uv is not atomic about it, so it
        # removes Lib/site-packages, then fails on Scripts, leaving an environment
        # with no packages at all. Install into the live environment instead: that
        # rewrites Lib/site-packages and never touches Scripts.
        self_venv = _running_uv_tool_venv()
        if self_venv is not None:
            uv_cmd = [uv_bin, "pip", "install", "--python", str(_venv_interpreter(self_venv))]
            # Keep an editable install editable.  Dropping ``-e`` here is what
            # hands the environment back and forth with the fleet installer, and
            # its repair path is destructive — see `_install_is_editable`.
            editable_install = _install_is_editable(self_venv, package=package)
            if editable_install:
                if not quiet:
                    _out.emit(Tag.UPDATE, "update", "Preserving editable install.")
                uv_cmd.append("-e")
            uv_cmd.append(str(project_path))
            uv_cmd += reinstall
            if _should_use_uv_link_mode_copy(uv_bin, self_venv):
                uv_cmd.append("--link-mode=copy")
        else:
            tool_venv = _find_uv_tool_venv(uv_bin, package)
            editable_install = tool_venv is not None and _install_is_editable(tool_venv, package=package)
            uv_cmd = [uv_bin, "tool", "install"]
            if editable_install:
                if not quiet:
                    _out.emit(Tag.UPDATE, "update", "Preserving editable install.")
                uv_cmd.append("--editable")
            uv_cmd.extend([str(project_path), "--force", *full_reinstall])
            if _should_use_uv_link_mode_copy(uv_bin):
                uv_cmd.append("--link-mode=copy")
        exit_code, captured = _run_update_step(
            uv_cmd,
            tag=Tag.UPDATE,
            cwd=project_path,
            quiet=quiet,
        )
    finally:
        pyproject.write_bytes(original)
    if quiet and exit_code != 0 and captured.strip():
        # Quiet mode hides uv's progress, never its diagnosis.
        _out.relay(Tag.UPDATE, "update", captured, err=True)
    if exit_code == 0:
        # Install into any configured extra venvs (e.g. tool venvs that depend on ai-cli-utils)
        extra_venvs = config.get("update", {}).get("extra_venvs", [])
        for venv_path_str in extra_venvs:
            venv_path = Path(venv_path_str).expanduser()
            if venv_path.exists():
                pip_cmd = [uv_bin, "pip", "install"]
                if _install_is_editable(venv_path, package=package):
                    if not quiet:
                        _out.emit(Tag.UPDATE, "update", f"Preserving editable install in {venv_path}.")
                    pip_cmd.append("-e")
                pip_cmd.extend([str(project_path), *reinstall])
                if _should_use_uv_link_mode_copy(uv_bin, venv_path):
                    pip_cmd.append("--link-mode=copy")
                pip_rc, pip_out = _run_update_step(
                    pip_cmd,
                    tag=Tag.UPDATE,
                    env={**os.environ, "VIRTUAL_ENV": str(venv_path)},
                    quiet=quiet,
                )
                if quiet and pip_rc != 0:
                    _out.warning(
                        Tag.UPDATE,
                        "update",
                        f"installing into {venv_path} failed (exit {pip_rc}):\n{pip_out}".rstrip(),
                    )
        installed = time.monotonic()
        for _cache_dir in (project_path / "src").rglob("__pycache__"):
            if _cache_dir.is_dir():
                shutil.rmtree(_cache_dir, ignore_errors=True)
        # Record HEAD hash so session start (and each running wrapper's self-update)
        # can detect staleness. This is the monotonic update signal — it changes on
        # every update, unlike the package version which is restored to base above.
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=project_path, capture_output=True, text=True, env=_git_env(), check=False
        )
        if head.returncode == 0:
            stamp_file = _config.get_xdg_state_home() / "last_update_commit.txt"
            stamp_file.parent.mkdir(parents=True, exist_ok=True)
            stamp_file.write_text(head.stdout.strip())
        # Record the fingerprint of the source this install was built from, so the
        # next session launch can tell "already installed" from "genuinely stale"
        # without asking git what the current commit is. Written after the restore
        # above, so it describes the pyproject.toml that will be on disk next time —
        # not the transient bumped one. The HEAD stamp above stays: it is what the
        # generated session wrapper's own self-update reads.
        fingerprint = _installed_source_fingerprint(project_path)
        if fingerprint is not None:
            fingerprint_file = _config.get_xdg_state_home() / "last_install_fingerprint.txt"
            fingerprint_file.parent.mkdir(parents=True, exist_ok=True)
            fingerprint_file.write_text(fingerprint)
        # An update that worked ends the launch-time retry backoff, whoever ran it.
        # This is the path a hand-run `ai update --force` takes to repair a host the
        # auto-update had backed off from, so the backoff must lift here too and not
        # only when the launch itself succeeds.
        _clear_update_failure_record()
        # Regenerate the stable launch script for every live ai-cli session so the
        # wrapper's mtime hot-reload picks up this new template on its next restart —
        # no full `ai c` relaunch needed. Belt-and-suspenders alongside the commit-stamp
        # self-update baked into newly generated templates.
        _n = _refresh_live_session_scripts(quiet=quiet)
        if _n and not quiet:
            _out.emit(Tag.UPDATE, "update", f"Refreshed {_n} live session template(s) — they reload on next restart.")
        # Deploy bundled CC config files to ~/.claude/ — write as plain files so any
        # pre-existing symlinks are replaced. These files are owned by ai-cli-utils and
        # should not be managed by ai sync or tracked in any project git repo.
        _deploy_cc_config_files(project_path)
        if quiet:
            # The whole quiet path's output: one line, naming what is now installed
            # and why it was rebuilt.
            reason = "cache-bypassing reinstall" if force_reinstall else "fresh build"
            done = time.monotonic()
            _out.emit(
                Tag.UPDATE,
                "update",
                f"ai-cli-utils {new_version} installed ({reason}) in {done - started:.1f}s: "
                f"pull {pulled - started:.1f}s, install {installed - pulled:.1f}s, "
                f"post-install {done - installed:.1f}s",
            )
    sys.exit(exit_code)


def _do_reconnect(requested: "list[int] | None", config: dict) -> None:
    # List remote tmux sessions and print reconnect commands.
    remote_cfg = _config.get_remote_machine(config)
    host = remote_cfg.get("host", "")
    user = remote_cfg.get("user", "ubuntu")
    if not host:
        _out.error(Tag.REMOTE, "reconnect", "[remote] host not set in ~/.config/ai-cli-utils/config.toml")
        sys.exit(1)

    # The remote host's tmux, found by its own PATH: this host's [tmux] binary does not apply there.
    probe = subprocess.run(
        ["ssh", f"{user}@{host}", tmux_binary.REMOTE, "list-sessions", "-F", "#{session_name}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        _out.error(Tag.REMOTE, "reconnect", "could not list remote tmux sessions")
        sys.exit(1)

    remote_sessions = [s.strip() for s in probe.stdout.splitlines() if s.strip().startswith("c-r-")]
    if not remote_sessions:
        _out.emit(Tag.REMOTE, "reconnect", "No remote CC sessions found on server.")
        sys.exit(0)

    if requested:
        remote_sessions = [s for s in remote_sessions if any(s.endswith(f"-{n}") for n in requested)]

    if not remote_sessions:
        _out.emit(Tag.REMOTE, "reconnect", f"No matching remote sessions for: {requested}")
        sys.exit(0)

    aliases = _config.get_project_aliases()

    # Load active transport state files for annotation
    _state_dir = _config.get_xdg_state_home()
    _transport_by_session: dict[str, str] = {}
    for _tf in _state_dir.glob("transport-*.json"):
        with contextlib.suppress(Exception):
            _td = json.loads(_tf.read_text())
            _transport_by_session[_td.get("session", "")] = _td.get("transport", "")

    _out.emit(
        Tag.REMOTE, "reconnect", f"Found {len(remote_sessions)} remote session(s). Run each in a separate terminal:\n"
    )
    for session_name in sorted(remote_sessions):
        # The remote machine owns its host alias. Keep its complete title and use
        # only known project aliases to select the project, without resolving a local alias.
        title = session_name.removeprefix("c-r-")
        proj_prefix = next(
            (alias for alias in sorted(aliases, key=len, reverse=True) if title.startswith(f"{alias}-")), ""
        )
        _transport_tag = ""
        _transport = _transport_by_session.get(session_name, "")
        if _transport:
            _transport_tag = f"  [{_transport} connected]"
        project_arg = f" -p {shlex.quote(proj_prefix)}" if proj_prefix else ""
        _out.emit(Tag.REMOTE, "reconnect", f"  ai c {shlex.quote(session_name)} -R{project_arg}{_transport_tag}")
    sys.exit(0)


_G_CLIENT_EXEC_EXTS = (".exe", ".cmd", ".bat", ".ps1", ".com")
_G_PANE_QUERY_FORMAT = f"#{{{_agy_once._TMUX_CLIENT_OPTION}}}\t#{{pane_current_command}}"
_G_ALL_PANES_QUERY_FORMAT = f"#{{session_name}}\t{_G_PANE_QUERY_FORMAT}"


def _classify_g_command_name(token: str) -> str | None:
    cleaned = token.strip().strip("\"'")
    if not cleaned:
        return None
    base = re.split(r"[/\\]", cleaned)[-1].lower()
    for ext in _G_CLIENT_EXEC_EXTS:
        if base.endswith(ext) and len(base) > len(ext):
            base = base[: -len(ext)]
            break
    if base in ("agy", "antigravity"):
        return "agy"
    if base == "gemini":
        return "gemini"
    return None


def _decode_tmux_stdout(raw_out: bytes | str | None) -> str | None:
    if isinstance(raw_out, bytes):
        return raw_out.decode("utf-8", errors="replace")
    if isinstance(raw_out, str):
        return raw_out
    return None


def _client_from_pane_rows(rows: Sequence[tuple[str, str]]) -> str | None:
    found: set[str] = set()
    for marker, current_cmd in rows:
        if marker:
            return marker if marker in ("agy", "gemini") else None
        client = _classify_g_command_name(current_cmd)
        if client is not None:
            found.add(client)
    return next(iter(found)) if len(found) == 1 else None


def _probe_g_session_client_from_tmux(session_name: str, *, socket: str | None = None) -> str | None:
    """Fallback client detection for a live ``g-`` tmux session lacking metadata files."""
    try:
        res = subprocess.run(
            tmux_binary.argv_for_socket(
                socket, "list-panes", "-s", "-t", f"={session_name}:", "-F", _G_PANE_QUERY_FORMAT
            ),
            capture_output=True,
            text=False,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    stdout = _decode_tmux_stdout(res.stdout)
    if stdout is None:
        return None

    rows: list[tuple[str, str]] = []
    for line in stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        rows.append((parts[0], parts[1]))
    return _client_from_pane_rows(rows)


def _probe_all_g_session_clients_from_tmux(sockets: Sequence[str] | None = None) -> dict[str, str | None]:
    """Batch-probe live ``g-`` tmux sessions across sockets in one ``list-panes -a`` call per socket."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    for sock in sockets or (tmux_binary.DEFAULT_SOCKET,):
        try:
            res = subprocess.run(
                tmux_binary.argv_for_socket(sock, "list-panes", "-a", "-F", _G_ALL_PANES_QUERY_FORMAT),
                capture_output=True,
                text=False,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode != 0:
            continue
        stdout = _decode_tmux_stdout(res.stdout)
        if stdout is None:
            continue
        for line in stdout.splitlines():
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) != 3 or not parts[0].startswith("g-"):
                continue
            grouped.setdefault(parts[0], []).append((parts[1], parts[2]))
    return {name: _client_from_pane_rows(rows) for name, rows in grouped.items()}


def _g_session_client_from_files(session_name: str) -> str | None:
    state = _config.get_xdg_state_home()
    if (state / "sessions" / f"{session_name}.agy.json").is_file():
        return "agy"
    meta_path = state / f"session-meta-{session_name}.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if isinstance(meta, dict):
            if meta.get("agy_cmd"):
                return "agy"
            if meta.get("engine") == "g":
                return "gemini"
    return None


def _g_session_client(
    session_name: str,
    *,
    live_pane_clients: Mapping[str, str | None] | None = None,
    socket: str | None = None,
) -> str | None:
    """Identify whether a ``g-`` tmux session belongs to Antigravity (``agy``) or legacy ``gemini``."""
    if not session_name.startswith("g-"):
        return None
    from_files = _g_session_client_from_files(session_name)
    if from_files is not None:
        return from_files
    if live_pane_clients is not None:
        return live_pane_clients.get(session_name)
    return _probe_g_session_client_from_tmux(session_name, socket=socket)


def _do_attach(session_name: str) -> NoReturn:
    tmux_target = f"={session_name}" if session_name.startswith("g-") else session_name
    matched_sockets: list[str] = []
    first_error: tuple[str, int, object] | None = None
    for sock in tmux_binary.discover_sockets():
        try:
            argv = tmux_binary.argv_for_socket(sock, "has-session", "-t", tmux_target)
        except tmux_binary.TmuxBinaryMissing as exc:
            _out.emit(Tag.ATTACH, "attach", str(exc), err=True)
            sys.exit(1)
        try:
            check = subprocess.run(argv, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            _out.emit(Tag.ATTACH, "attach", f"tmux executable not found: {argv[0]}", err=True)
            sys.exit(1)
        if check.returncode == 0:
            matched_sockets.append(sock)
            continue
        stderr = getattr(check, "stderr", None)
        if not (check.returncode == 1 and tmux_binary.is_session_absent_error(stderr)) and first_error is None:
            first_error = (argv[0], check.returncode, stderr)
    if len(matched_sockets) > 1:
        names = ", ".join(matched_sockets)
        _out.emit(
            Tag.ATTACH,
            "attach",
            f"Session '{session_name}' exists on multiple tmux sockets ({names}). "
            f"Attach explicitly with: tmux -L <socket> attach-session -t {tmux_target}",
            err=True,
        )
        sys.exit(1)
    if not matched_sockets:
        if first_error is not None:
            err_bin, err_code, err_stderr = first_error
            detail = tmux_binary.stderr_text(err_stderr) or f"exit status {err_code}"
            resolved = tmux_binary.which() or err_bin
            _out.emit(
                Tag.ATTACH,
                "attach",
                f"tmux ({resolved}) failed while checking '{session_name}': {detail}. "
                "If another tmux build started the running server, set [tmux] binary in config.toml.",
                err=True,
            )
            sys.exit(1)
        _out.emit(Tag.ATTACH, "attach", f"No tmux session named '{session_name}'", err=True)
        sys.exit(1)
    target_socket = None if matched_sockets[0] == tmux_binary.DEFAULT_SOCKET else matched_sockets[0]
    client = _g_session_client(session_name, socket=target_socket) if target_socket else _g_session_client(session_name)
    if client == "agy":
        _out.emit(Tag.ATTACH, "attach", f"Attaching to {session_name} [agy]")
    elif client == "gemini":
        _out.emit(Tag.ATTACH, "attach", f"Attaching to {session_name} [legacy gemini]")
    if target_socket:
        _claude_resume._resume_suspended_panes(session_name, socket=target_socket)
        _terminal._attach_terminal(tmux_target, socket=target_socket)
    else:
        _claude_resume._resume_suspended_panes(session_name)
        _terminal._attach_terminal(tmux_target)


def _do_ls(show_all: bool) -> None:
    sockets = tmux_binary.discover_sockets()
    any_server_ok = False
    first_error: tuple[str, int, object] | None = None
    sessions_by_name: dict[str, int] = {}
    session_sockets: dict[str, list[str]] = {}
    for sock in sockets:
        try:
            argv = tmux_binary.argv_for_socket(sock, "list-sessions", "-F", "#{session_name} #{session_activity}")
        except tmux_binary.TmuxBinaryMissing as exc:
            _out.emit(Tag.SESSIONS, "list", str(exc), err=True)
            sys.exit(1)
        try:
            res = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            _out.emit(Tag.SESSIONS, "list", f"tmux executable not found: {argv[0]}", err=True)
            sys.exit(1)
        if res.returncode != 0:
            stderr = getattr(res, "stderr", None)
            if not (res.returncode == 1 and tmux_binary.is_no_server_error(stderr)) and first_error is None:
                first_error = (argv[0], res.returncode, stderr)
            continue
        any_server_ok = True
        for line in res.stdout.strip().splitlines():
            if not line:
                continue
            parts = line.split()
            name = parts[0]
            try:
                activity = int(parts[1]) if len(parts) > 1 else 0
            except ValueError:
                activity = 0
            if not show_all and not _AI_SESSION_RE.match(name):
                continue
            session_sockets.setdefault(name, []).append(sock)
            if name not in sessions_by_name or activity > sessions_by_name[name]:
                sessions_by_name[name] = activity
    if not any_server_ok:
        if first_error is not None:
            err_bin, err_code, err_stderr = first_error
            detail = tmux_binary.stderr_text(err_stderr) or f"exit status {err_code}"
            resolved = tmux_binary.which() or err_bin
            _out.emit(
                Tag.SESSIONS,
                "list",
                f"tmux ({resolved}) failed: {detail}. "
                "If another tmux build started the running server, set [tmux] binary in config.toml.",
                err=True,
            )
            sys.exit(1)
        _out.emit(Tag.SESSIONS, "list", "No tmux sessions found (is tmux running?)", err=True)
        sys.exit(0)

    now = int(time.time())
    sessions = list(sessions_by_name.items())

    if not sessions:
        msg = (
            "No tmux sessions found." if show_all else "No ai-cli sessions found. Use --all to show all tmux sessions."
        )
        _out.emit(Tag.SESSIONS, "list", msg)
        sys.exit(0)

    sessions.sort(key=lambda x: x[1], reverse=True)

    def _human_age(ts: int) -> str:
        delta = now - ts
        if delta < 60:
            return f"{delta}s"
        if delta < 3600:
            return f"{delta // 60}m"
        if delta < 86400:
            return f"{delta // 3600}h"
        return f"{delta // 86400}d"

    def _project_from_session(name: str) -> str:
        """Extract project prefix from a provider session name."""
        parts = name.split("-")
        # Format: {c|g|p|cx}[-r]-{project}-{index}
        if len(parts) >= 3 and parts[0] in ("c", "g", "p", "cx"):
            start = 2 if parts[1] == "r" else 1
            # project is everything between start and last segment
            return "-".join(parts[start:-1]) if len(parts) > start + 1 else parts[start]
        return name

    # fzf is an optional nicety, never a prerequisite: a list command must not mutate
    # the machine it runs on. Installing a system package here needed root, so on an
    # ordinary account it printed a package-manager permission error before falling
    # through to the plain list anyway -- and on a root account it would have silently
    # installed software nobody asked for.
    fzf = shutil.which("fzf")

    file_clients = {name: _g_session_client_from_files(name) for name, _ in sessions if name.startswith("g-")}
    live_pane_clients: dict[str, str | None] = (
        _probe_all_g_session_clients_from_tmux(sockets)
        if any(client is None for client in file_clients.values())
        else {}
    )

    def _client_tag(name: str) -> str:
        if not name.startswith("g-"):
            return ""
        client = file_clients.get(name)
        if client is None:
            client = live_pane_clients.get(name)
        if client == "agy":
            return " [agy]"
        if client == "gemini":
            return " [legacy gemini]"
        return ""

    if fzf:
        lines = [
            f"{name}\t{_project_from_session(name)}{_client_tag(name)}\t{_human_age(activity)}"
            for name, activity in sessions
        ]
        result = subprocess.run(
            [
                fzf,
                "--ansi",
                "--reverse",
                "--prompt=session> ",
                "--delimiter=\t",
                "--with-nth=1,2,3",
                "--preview-window=hidden",
            ],
            input="\n".join(lines),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            sys.exit(0)
        selected = result.stdout.strip().split("\t")[0]
        matched = session_sockets.get(selected, [tmux_binary.DEFAULT_SOCKET])
        if len(matched) > 1:
            names = ", ".join(matched)
            _out.emit(
                Tag.ATTACH,
                "attach",
                f"Session '{selected}' exists on multiple tmux sockets ({names}). "
                f"Attach explicitly with: tmux -L <socket> attach-session -t {selected}",
                err=True,
            )
            sys.exit(1)
        selected_socket = None if matched[0] == tmux_binary.DEFAULT_SOCKET else matched[0]
        if selected_socket:
            _claude_resume._resume_suspended_panes(selected, socket=selected_socket)
            _terminal._attach_terminal(selected, socket=selected_socket)
        else:
            _claude_resume._resume_suspended_panes(selected)
            _terminal._attach_terminal(selected)
    else:
        # Plain list fallback
        for i, (name, activity) in enumerate(sessions, 1):
            project = _project_from_session(name)
            project_label = f"  ({project})" if project != name else ""
            _out.emit(
                Tag.SESSIONS, "list", f"  {i}. {name}{project_label}{_client_tag(name)}  {_human_age(activity)} ago"
            )
        _out.emit(Tag.SESSIONS, "list", "\nTo attach: ai attach <name>")
        _out.emit(Tag.SESSIONS, "list", "Install fzf for an interactive picker.", err=True)
        sys.exit(0)


def _do_color(color_arg: str) -> None:
    _ai_name_env = os.environ.get("AI_TMUX_SESSION", "")
    if not _ai_name_env:
        _out.emit(Tag.COLOR, "set", "not inside an ai session (AI_TMUX_SESSION not set)", err=True)
        sys.exit(1)
    # Resolve color arg: named palette entry or raw hex
    _iterm2_cfg_c = _iterm2._load_iterm2_config()
    _palette_c = dict(_iterm2._iterm2_palette(_iterm2_cfg_c))
    if color_arg.startswith("#"):
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color_arg):
            _out.emit(Tag.COLOR, "set", f"unknown color '{color_arg}'. Use a palette name or #RRGGBB.", err=True)
            sys.exit(1)
        _new_hex = color_arg
    elif color_arg in _palette_c:
        _new_hex = f"#{_palette_c[color_arg]}"
    else:
        _out.emit(Tag.COLOR, "set", f"unknown color '{color_arg}'. Use a palette name or #RRGGBB.", err=True)
        sys.exit(1)
    # Determine engine from session name convention
    _engine_c = "g" if _ai_name_env.startswith("g-") else "c"
    _session_type_c = _iterm2._iterm2_session_type(_engine_c)
    try:
        from . import icon_generator as _ig_c

        _icon_color_c = _iterm2._resolve_iterm2_config(_iterm2_cfg_c, _ai_name_env).get("icon_color")
        _ig_c.cleanup_session_files(_ai_name_env)
        _icon_path_c = _ig_c.generate_session_icon(_ai_name_env, _new_hex, _session_type_c, _icon_color_c)
        _ig_c.generate_dynamic_profile(_ai_name_env, _new_hex, _session_type_c, _icon_path_c)
    except Exception as e:
        _out.emit(Tag.COLOR, "set", f"icon generation failed: {e}", err=True)
    if _iterm2._is_iterm2():
        _color_no_hash_c = _new_hex.lstrip("#")
        _safe_name_c = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", _ai_name_env)
        _profile_name_c = f"ai-cli:{_safe_name_c}"
        _out.raw(Untagged.TERMINAL_CONTROL, f"\033]1337;SetProfile={_profile_name_c}\007", nl=False)
        _out.raw(Untagged.TERMINAL_CONTROL, f"\033]1337;SetColors=tab={_color_no_hash_c}\007", nl=False)
        sys.stdout.flush()
    _out.emit(Tag.COLOR, "set", f"Color updated to {_new_hex}")
    sys.exit(0)


# --- Session launch (default command — `ai c NAME`, `ai g NAME`) ---


def _in_own_tmux_session(tmux_session: str) -> bool:
    """Whether this process runs in a pane of ``tmux_session``, as tmux itself reports for ``$TMUX_PANE``."""
    pane = os.environ.get("TMUX_PANE", "")
    if not os.environ.get("TMUX") or not pane:
        return False
    try:
        res = subprocess.run(
            tmux_binary.argv("display-message", "-p", "-t", pane, "#{session_name}"),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0 and res.stdout.strip() == tmux_session


def _finish_migrations_on_restart(tmux_session: str, ai_name: str, reporter: LaunchReporter) -> None:
    """Finish each migration to ``ai_name`` this host records unfinished, as its supervisor restarts the agent.

    The session wrapper calls this between one agent's exit and the next agent's start, the
    restart's equivalent of the launch-time finish in :func:`_finish_recorded_migrations`. No
    agent of this session runs then, but its own tmux session still hosts ``ai_name``, so that
    one tmux session, and only once tmux confirms this process runs inside it, is left out of
    the finish's live check. Every other check stands: a live agent named OLD or inside OLD's
    slot, or any tmux session hosting OLD, refuses the finish, and a live agent named
    ``ai_name`` or inside its slot, or another tmux session hosting it, makes the finish defer
    the parts that write that session's files and do the rest. A finish that refuses, raises
    or leaves a part never stops the restart: each such pair is one warning naming the
    ``--finish`` command, except a pair left with deferred parts only, which warns only the
    first time (:func:`_report_deferral`). Only a pair with no ``finished`` row is tried, so a
    restart with nothing pending costs one ledger read.
    """
    from .session_migrate import _session_variants, _tmux_names, finish_session, noted_deferral, pending_finishes
    from .session_migrate_status import deferred_only, finish_command, left_after

    pending = pending_finishes(ai_name, _config.get_xdg_state_home())
    if not pending:
        return
    own = tmux_session if tmux_session in _session_variants(ai_name) and _in_own_tmux_session(tmux_session) else None

    def others() -> list[str]:
        return [name for name in _tmux_names() if name != own]

    def progress(line: str) -> None:
        reporter.phase("migrate").outcome(line)

    for old, repo in pending:
        pair = f"migration {old} -> {ai_name}"
        command = finish_command(old, ai_name, repo)
        progress(f"{pair}: finishing before the agent restarts")
        noted = noted_deferral(old, ai_name)
        try:
            result = finish_session(
                repo,
                old,
                ai_name,
                regenerate_script=_engine_command._engine_script_from_meta,
                tmux_names=others,
                progress=progress,
            )
        except Exception as exc:  # a refused or failed finish never stops the restart
            reason = " ".join(str(exc).split()) or type(exc).__name__
            reporter.warning("migrate", f"{pair} not finished: {reason}; restarting the agent; run `{command}`")
            continue
        for move in result.moves:
            reporter.detail("migrate", move.describe())
        left = left_after(result)
        if deferred_only(left):
            _launch_migration._report_deferral(reporter, old, ai_name, repo, sorted(left), noted)
        elif left:
            named = "; ".join(f"{part} ({status})" for part, status in left.items())
            reporter.warning("migrate", f"{pair} partial; parts left: {named}; restarting the agent; run `{command}`")
        else:
            progress(f"finished the migration {old} -> {ai_name}")
        for straggler in result.references_left:
            reporter.warning("migrate", f"{pair}: reference left: {straggler}")


def _naming_from_internal_args(args: list[str]) -> tuple[_session_identity._NamingRequest, str]:
    """``_naming_cli_args``'s flags, plus ``--project``, read back on the remote host."""
    custom = project = None
    flags = set()
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg in ("--name", "--project") and rest:
            value = rest.pop(0)
            custom, project = (value, project) if arg == "--name" else (custom, value)
        else:
            flags.add(arg)
    return (
        _session_identity._NamingRequest(
            custom=custom,
            with_name="--with-name" in flags,
            no_name="--no-name" in flags,
            session_names=True if "--session-names" in flags else None,
            allow_name="--allow-name" in flags,
        ),
        project or "",
    )


# --- Click command tree ---


SESSION_CONTEXT = {
    "ignore_unknown_options": True,
    "allow_extra_args": True,
    "help_option_names": ["-h", "--help"],
}


def _session_command(engine: str):
    """Factory for the shared provider session-launch commands."""

    def _impl(
        ctx,
        name,
        resume,
        once,
        bare,
        notify,
        sandbox,
        unlocked,
        no_worktree,
        no_direnv,
        remote,
        remote_machine,
        project,
        is_remote,
        project_prefix,
        quiet,
        verbose,
        dry_run=False,
        remote_args=(),
        naming=None,
        allow_partial_migration=False,
        probe=False,
        split=False,
        confined=False,
        agy_overrides=None,
        take_over=False,
        firstmate=False,
    ):
        if remote_machine and not remote:
            raise click.UsageError("--remote-machine requires -R/--remote")
        # The remote side of -R prints its own launcher lines beside the launching machine's;
        # each is marked with this host so the two headers are told apart.
        previous_origin = _out.set_origin(_session_naming.host_id() or "host") if is_remote else None
        # Startup hooks happen only when launching a new session.
        launch_log = create_launch_log(name or engine, entry="ai c --is-remote" if is_remote else "ai c")
        launch_log.install_stderr()
        reporter = LaunchReporter(quiet=quiet, verbose=verbose, stream=launch_log.live_stderr)
        # Active for exactly the launch: a successful launch execs and never returns,
        # and a refused one unwinds through the finally, so a reporter bound to this
        # process's stderr and log never outlives the launch that created it.
        previous_reporter = reporter.activate()
        previous_file_sink = _out.attach_file_sink(launch_log.write_line)
        launch_reason = _take_launch_reason(os.environ)
        try:
            mode = _launch_mode_label(remote=remote or is_remote, bare=bare)
            reporter.start(
                engine=_engine_command._engine_display_name(engine),
                mode=mode,
                continuing=os.environ.pop(_LAUNCH_REEXEC_ENV, "") == "1",
            )
            config = _config.load_config()
            reporter.detail("request", "configuration loaded")
            elevated_refusal = _windows_ownership.elevated_launch_refusal(config)
            if elevated_refusal:
                reporter.error("start", elevated_refusal)
                sys.exit(1)
            # A dry run must not reinstall this CLI or start a tunnel either. Both
            # sit above _do_session_launch, so its own dry-run exit cannot cover
            # them: measured, `ai c 98 --dry-run` re-installed the tool and re-exec'd
            # itself before printing a plan that claimed nothing had happened.
            if not dry_run:
                _ensure_dolt_server()
                if not remote:
                    _ensure_wake_sidecar(config)
                trigger_background_update()
                _name_reconcile_trigger.start_background_reconcile()
                with reporter.phase("install", "checking installed version") as install_phase:
                    origin = _launch_install_origin()
                    skip_auto_update = _auto_update_skipped()
                    client = None if skip_auto_update else (_sync_launch_client(config, origin) if remote else None)
                    stamp_file = (
                        None if skip_auto_update else _config.get_xdg_state_home() / "last_install_fingerprint.txt"
                    )
                    check = None
                    try:
                        check = _check_launch_install(config, stamp_file)
                    except TimeoutError:
                        reporter.warning("install", "version check timed out; continuing with the installed version.")
                    except OSError:
                        reporter.warning("install", "version check could not read the source or state; continuing.")
                    reexec = (
                        not skip_auto_update
                        and check is not None
                        and _auto_update_if_stale(config, check=check) is True
                    )
                    if check is None:
                        version, decision = "unknown", "version unchecked"
                    else:
                        version = check.version
                        decision = _install_decision(client, reexec, skipped=skip_auto_update)
                    reexec = reexec or (client is not None and client.check.state is ClientState.SYNCED)
                    install_phase.outcome(f"{origin.value} {version}; {decision}")
                if client is not None and client.check.state is ClientState.BEHIND:
                    reporter.warning(
                        "install",
                        f"this machine's ai-cli-utils checkout {client.checkout} is {client.check.behind} "
                        f"commit(s) behind origin/main and was NOT updated: {client.check.reason}.\n"
                        f"  The launch continues on the older client. Fix it, then re-run the launch:\n"
                        f"    {client.check.fix}",
                    )
                if reexec:
                    ai_bin = shutil.which("ai") or "ai"
                    os.environ[_LAUNCH_REEXEC_ENV] = "1"
                    if launch_reason:
                        # The continuation is this same launch, so it takes this reason again.
                        os.environ[_engine_command._LAUNCH_REASON_VAR] = launch_reason
                    if launch_log.mirror_path:
                        # The re-run launch is the one that may refuse, so it keeps the copy.
                        os.environ[REMOTE_DIAGNOSTIC_ENV] = launch_log.mirror_path
                    _terminal._exec_handoff(ai_bin, [ai_bin, *sys.argv[1:]])
                _tunnel._ensure_nats_tunnel(config)
                if not remote:
                    _process_manager._start_stale_session_reaper_for_launch()
                    # After any re-exec, so each runs once per launch, on the host the session runs on.
                    run_launch_extensions(config, reporter, launch_log.path)
            _session_launch._do_session_launch(
                engine=engine,
                name=name,
                resume=resume,
                once=once,
                bare=bare,
                notify=notify,
                sandbox=sandbox,
                unlocked=unlocked,
                no_worktree=no_worktree,
                remote=remote,
                project=project,
                is_remote=is_remote,
                project_prefix_override=project_prefix,
                extra_args=list(ctx.args),
                config=config,
                remote_machine=remote_machine,
                no_direnv=no_direnv,
                reporter=reporter,
                launch_log_path=str(launch_log.path) if launch_log.path is not None else None,
                launch_log=launch_log,
                dry_run=dry_run,
                remote_args=list(remote_args),
                attach=_out.stdin_is_tty() and not split,
                naming=naming,
                allow_partial_migration=allow_partial_migration,
                probe=probe,
                launch_reason=launch_reason,
                split=split,
                confined=confined,
                agy_overrides=agy_overrides,
                take_over=take_over,
                firstmate=firstmate,
            )
        finally:
            _launch_reporter.activate(previous_reporter)
            _out.attach_file_sink(previous_file_sink)
            if previous_origin is not None:
                _out.set_origin(previous_origin)
            # Released here, not at process exit: Windows refuses to delete or prune a
            # file another handle still holds, and a launch that returns may be followed
            # by another in the same process.
            launch_log.close()

    _impl.__name__ = f"cmd_session_{engine}"
    return _impl


def _restart_options(func):
    for short, long, help_text in (
        ("-X", "--restart-session", "Restart one idle managed session; optional title, UUID or tmux name"),
        ("-Y", "--restart-check", "Check restart gates without acting; optional target"),
    ):
        func = click.option(short, long, is_flag=False, flag_value="", default=None, help=help_text)(func)
    func = click.option(
        "-E",
        "--event-completion",
        is_flag=True,
        help="Return a JSON launch receipt without waiting for replacement registration (requires -X)",
    )(func)
    return click.option("-j", "--json", "restart_json", is_flag=True, help="Print restart results as JSON")(func)


def _restart_cli(restart_session, restart_check, restart_json, options=None, *, event_completion=False):
    from . import session_restart as restart

    if restart_session is not None and restart_check is not None:
        raise click.UsageError("choose --restart-session or --restart-check")
    if event_completion and restart_session is None:
        raise click.UsageError("--event-completion requires --restart-session")
    restart_json = restart_json or event_completion
    target = restart_check if restart_check is not None else restart_session
    check = restart_check is not None
    try:
        if options:
            target = _restart_launch_target(
                target, check, options, json_output=restart_json, event_completion=event_completion
            )
        report = restart.restart(target or None, check=check, event_completion=event_completion)
    except (
        restart.Refusal,
        _config.ProjectPrefixError,
        _session_naming.HostAliasError,
        _session.SessionSlotAmbiguityError,
    ) as exc:
        report = restart._report(getattr(exc, "reason", "target"), detail=str(exc))
    except (OSError, ValueError, subprocess.SubprocessError):
        report = restart._report("unavailable", detail="restart target or remote route unavailable")
    if restart_json:
        _out.raw(Untagged.JSON, json.dumps(report, sort_keys=True))
    else:
        _out.emit(
            Tag.SESSION,
            "session",
            "restart; " + "; ".join(f"{key}={value}" for key, value in report.items() if key != "remedy"),
        )
        if report.get("remedy"):
            _out.emit(Tag.SESSION, "session", report["remedy"])
    raise SystemExit(
        0
        if report["reason"] in ("restarted", "ready", "detached")
        or (event_completion and report["reason"] == "started")
        else 1
    )


def _restart_launch_target(target, check, options, *, json_output=False, event_completion=False):
    """Resolve only. Never enter launch, update, allocation or cleanup paths."""
    from .session_restart import Refusal

    if options.get("remote"):
        # Resolve the convention on the host that owns the session. No mosh or
        # remote allocator: a restart must never create or attach to a session.
        remote = _config.get_remote_machine(_config.load_config(), options.get("remote_machine", ""))
        if not remote.get("host"):
            raise Refusal("target", "remote host is not configured")
        argv = ["ai", "c"]
        if options.get("name"):
            argv.append(options["name"])
        if options.get("project"):
            argv += ["-p", options["project"]]
        argv += ["--is-remote", "-Y" if check else "-X"]
        if target:
            argv.append(target)
        argv += ["-j"]
        if event_completion:
            argv.append("--event-completion")
        result = subprocess.run(_remote_ai_command(remote, argv), capture_output=True, text=True, check=False)
        # Pass through only structured results, never remote diagnostics.
        try:
            report = json.loads(result.stdout)
            if not isinstance(report, dict) or "reason" not in report:
                raise ValueError
        except ValueError:
            raise Refusal("unavailable", "remote restart returned no structured result") from None
        if json_output:
            _out.raw(Untagged.JSON, json.dumps(report))
        else:
            _out.emit(
                Tag.SESSION, "session", "restart; " + "; ".join(f"{key}={value}" for key, value in report.items())
            )
        raise SystemExit(result.returncode)
    if target:
        return target
    name = options.get("name", "")
    if not name:
        raise Refusal("target", "an existing session slot is required")
    override = options.get("project_prefix")
    project = options.get("project")
    prefix = (
        _config.validate_task_prefix(override)
        if override
        else (
            _config.resolve_project_prefix_by_name(_config.resolve_project_alias(project))
            if project
            else _session.get_project_prefix()
        )
    )
    loaded = _config.load_config()
    launch_naming = _session_naming.resolve_launch_naming(prefix, loaded)
    session, _ = _session.build_session_name(
        "c",
        launch_naming.prefix,
        name,
        loaded,
        is_remote=options.get("is_remote", False),
        legacy_prefix=launch_naming.legacy_prefix,
    )
    return session


@click.group(
    name="ai",
    cls=RootHelpGroup,
    invoke_without_command=True,
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100},
)
@click.option("-V", "--version", is_flag=True, help="Show version and exit")
@_restart_options
@click.pass_context
def _cli_group(ctx, version, restart_session, restart_check, restart_json, event_completion):
    """Unified AI CLI for Claude Code, Antigravity (agy), Pi, and Codex.

    Every command and subcommand is listed below with its one-line use, then again in the
    complete reference with its usage, full description and every option, hidden ones included.
    `-h` and `--help` print this same text at every level: `ai -h` and `ai COMMAND -h` agree."""
    _out.utf8_stdout_on_windows()
    if version:
        _out.raw(Untagged.VERSION, _pkg_version_string())
        ctx.exit(0)
    if restart_session is not None or restart_check is not None or event_completion:
        _restart_cli(restart_session, restart_check, restart_json, event_completion=event_completion)
    if ctx.invoked_subcommand is None:
        _out.raw(Untagged.HELP, ctx.get_help())
        ctx.exit(0)


@_cli_group.command(
    "exit-session",
    help="Persist a final exit and stop the exact recorded session processes. Without NAME, require a verified "
    "ancestor session record. Older supervisors without recorded process identities must first be relaunched. "
    "Self-exit hands cleanup to an independent worker; cleanup failures remain in the registry for retry. "
    "Remote mirrors use an acknowledged owning-host generation receipt.",
)
@click.argument("name", required=False)
@click.option("-r", "--remote", is_flag=True, help="Request an owning-host exit through the recorded remote mirror")
@click.option(
    "-t", "--timeout", default=5.0, type=click.FloatRange(min=0), show_default=True, help="Seconds per teardown wait"
)
@click.option("-d", "--dry-run", is_flag=True, help="Show the verified exit without writing or signalling")
def cmd_exit_session(name, remote, timeout, dry_run):
    import math

    from . import session_exit
    from . import session_run_state as state

    if not math.isfinite(timeout):
        raise click.BadParameter("must be finite", param_hint="--timeout")
    try:
        mirror = session_exit.remote_mirror(name)
        if mirror:
            session_exit.request_remote_exit(mirror, timeout=timeout, dry_run=dry_run)
            _out.emit(
                Tag.SESSION,
                "exit",
                f"{name}: "
                + ("Would exit on owning host" if dry_run else "exited; owning-host generation acknowledged"),
            )
            return
        if remote:
            raise ValueError("remote receipts require a named remote mirror; remote exit unresolved")
        row, targets, self_exit = session_exit.resolve_exit(name)
        name = row["name"]
        if dry_run:
            _out.emit(Tag.SESSION, "exit", f"Would exit {name}; verified targets: {targets}")
            return
        agent = session_exit.ProcessIdentity(**targets["agent"]) if targets.get("agent") else None
        supervisor = session_exit.ProcessIdentity(**targets["supervisor"]) if targets.get("supervisor") else None
        tmux = session_exit.TmuxIdentity(**targets["tmux"]) if targets.get("tmux") else None
        if self_exit:
            state.request_manual_exit(name, host=row["owning_host"], generation=row["generation"], targets=targets)
            _out.emit(Tag.SESSION, "exit", f"{name}: exited in registry; handing teardown to an independent worker")
            session_exit.detach_cleanup(name, host=row["owning_host"], generation=row["generation"], timeout=timeout)
            return
        result = session_exit.exit_session(
            name,
            host=row["owning_host"],
            generation=row["generation"],
            timeout=timeout,
            agent=agent,
            supervisor=supervisor,
            tmux=tmux,
        )
        if not result.complete:
            detail = (
                "registry committed; cleanup incomplete"
                if result.registry_committed
                else "exit not committed; nothing signalled"
            )
            raise click.ClickException(f"{name}: {detail}: {'; '.join(result.errors)}")
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        session_exit.psutil.Error,
        _session_registry.RegistryError,
        portalocker.exceptions.LockException,
    ) as exc:
        prefix = "cannot verify current session: " if name is None else ""
        raise click.ClickException(prefix + str(exc)) from exc
    _out.emit(Tag.SESSION, "exit", f"{name}: exited; verified process cleanup complete")


@_cli_group.command("clear-restart-request", help="Clear a fenced restart request after its recorded target has exited")
@click.argument("request_id")
@click.option("-r", "--reason", required=True, help="Record why this request is being cleared")
def cmd_clear_restart_request(request_id, reason):
    from . import session_restart

    try:
        session_restart.clear_request(request_id, reason)
    except session_restart.Refusal as exc:
        raise click.ClickException(f"{exc.reason}: {exc.detail}") from exc
    except (OSError, ValueError, session_restart.psutil.Error):
        raise click.ClickException("request or supervisor log unavailable; request was not cleared") from None
    _out.emit(Tag.SESSION, "session", f"Cleared restart request {request_id}")


def _session_options(func):
    """Decorator that adds the shared session-launch options."""
    func = click.pass_context(func)
    func = click.argument("name", required=False, default="")(func)
    func = click.option(
        "-r",
        "--resume",
        is_flag=True,
        help=(
            "Resume the existing session NAME names (its title, first name or index; running or stopped). "
            "Refuses, creating nothing, when no session holds NAME"
        ),
    )(func)
    func = click.option("-o", "--once", is_flag=True, help="Run once without tmux auto-resume loop")(func)
    func = click.option(
        *_session_identity.PROBE_OPTS,
        "probe",
        is_flag=True,
        help=(
            "Launch a throwaway probe or test session (PREFIX-probe[-NAME]-N): no first name, a worktree "
            "outside the repository that is not a canonical session worktree, no boot relaunch"
        ),
    )(func)
    func = click.option("-b", "--bare", is_flag=True, help="Run bare tool without tmux at all")(func)
    func = click.option("-n", "--notify", is_flag=True, help="Fire system notifications on task completion")(func)
    func = click.option(
        "-s",
        "--sandbox",
        is_flag=True,
        help="Run in sandboxed mode with approvals (overrides machine profile; default: unlocked)",
    )(func)
    func = click.option(
        "-U",
        "--unlocked",
        is_flag=True,
        help="Run fully unlocked without sandbox or approval prompts (overrides machine profile)",
    )(func)
    func = click.option("-W", "--no-worktree", is_flag=True, help="Disable git worktree isolation")(func)
    func = click.option(
        "-D", "--no-direnv", is_flag=True, help="Skip the direnv preflight, auto-install and .envrc approval"
    )(func)
    func = click.option("-q", "--quiet", is_flag=True, help="Suppress launch progress output")(func)
    func = click.option("-v", "--verbose", is_flag=True, help="Show additional launch progress details")(func)
    # MUST be a declared option, not merely handled. SESSION_CONTEXT sets
    # ignore_unknown_options, so an undeclared --dry-run is swallowed into
    # ctx.args and forwarded verbatim to the engine -- the launch proceeds for
    # real, creates a worktree and a branch, and starts a session. A flag whose
    # entire promise is "do nothing" silently doing everything is the worst
    # available failure, and docs/tools/ai-cli-usage.md has advertised this flag
    # for `ai c`/`ai g` the whole time.
    func = click.option(
        "-d",
        "--dry-run",
        is_flag=True,
        help="Print the resolved launch plan and exit; creates and starts nothing",
    )(func)
    func = click.option(
        *_session_identity.ALLOW_PARTIAL_MIGRATION_OPTS,
        "allow_partial_migration",
        is_flag=True,
        help=(
            "Start the session even though a recorded migration to its name is partial; "
            "the parts left are written into the launch log"
        ),
    )(func)
    func = click.option(
        *_session_identity.TAKE_OVER_OPTS,
        "take_over",
        is_flag=True,
        help=(
            "With -R: launch even though the remote host's own session for this home is registered but "
            "not running, and record the takeover so that host's boot relaunch skips its session"
        ),
    )(func)
    func = click.option(
        "-F",
        "--firstmate",
        "chief",
        is_flag=True,
        help="Launch as the firstmate session (one per machine; with -R, on the remote machine)",
    )(func)
    # The chief options ride on every engine command because --chief does: they are
    # refused rather than ignored without it, so a typo cannot silently launch an
    # ordinary session that looks like it was aimed at the chief home.
    func = click.option(
        "-k",
        "--machine-key",
        default="",
        help=f"With -F: machine key naming the chief home (default: ${_firstmate.MACHINE_KEY_ENV})",
    )(func)
    func = click.option(
        "-H",
        "--fm-home",
        default="",
        help="With -F: chief home directory (default: <[firstmate] homes_dir>/<machine-key>)",
    )(func)
    # Human session names. -N/--name is declared, so it is never forwarded to the engine.
    func = click.option(
        "-N",
        "--name",
        "human_name",
        default=None,
        help="Use this first name for the new session",
    )(func)
    func = click.option(
        "-a",
        "--allow-name",
        is_flag=True,
        help="With -N: add the name to the name database without asking, even when it is an English word",
    )(func)
    func = click.option("-w", "--with-name", is_flag=True, help="With a label, keep a first name after it")(func)
    func = click.option("-u", "--no-name", is_flag=True, help="With a label, drop the first name")(func)
    func = click.option("-S", "--session-names", is_flag=True, help="Use a first name for this launch")(func)
    func = click.option("-R", "--remote", is_flag=True, help="Run session on the default remote machine")(func)
    func = click.option(
        *_session_identity.SPLIT_OPTS,
        "split",
        is_flag=True,
        help=(
            "Start the session detached and attach it in a vertical iTerm2 split of this pane, "
            "keeping the focus here (macOS iTerm2; elsewhere the session is only started detached)"
        ),
    )(func)
    func = click.option("-m", "--remote-machine", default="", help="Remote-machine alias to use with -R/--remote")(func)
    func = click.option(
        "-p",
        "--project",
        default="",
        help="Project to open on remote server (directory name, e.g. 'myproject', 'webapp')",
    )(func)
    func = click.option(
        "--is-remote",
        is_flag=True,
        hidden=True,
        help="Internal: set by the local machine on the command it runs on the remote one",
    )(func)
    return click.option(
        "--project-prefix",
        default="",
        hidden=True,
        help="Internal: the project prefix a recorded or forwarded launch already resolved",
    )(func)


def _names_chief_project(project: str, chief_project: str) -> bool:
    """True when ``-p PROJECT`` names the chief's project: its directory, an alias, or its task prefix."""
    if _config.resolve_project_alias(project) == chief_project:
        return True
    try:
        return _config.resolve_project_prefix_by_name(project) == _config.resolve_project_prefix_by_name(chief_project)
    except _config.ProjectPrefixError:
        return False


def _chief_project_alias(chief_project: str) -> str:
    """The shortest name ``-p`` accepts for the chief's project: an alias, else its task prefix."""
    aliases = sorted(
        (alias for alias, target in _config.get_project_aliases().items() if target == chief_project),
        key=len,
    )
    if aliases:
        return aliases[0]
    try:
        return _config.resolve_project_prefix_by_name(chief_project)
    except _config.ProjectPrefixError:
        return chief_project


def _chief_has_saved_session(engine: str, ai_name: str, chief_project: str) -> bool:
    """Whether a chief that is not running left a session its relaunch would resume.

    Claude Code resumes by the transcript titled with the session name in the chief's
    worktree; the other engines resume from the worktree itself.
    """
    worktree = _config._find_project_dir(chief_project) / _session.WORKTREE_DIR / ai_name
    if engine == "c":
        return bool(_claude_resume._find_cc_session_candidates_by_title(worktree, ai_name))
    return worktree.is_dir()


def _running_chief(registration: dict | None, naming_prefix: str, session_name: str) -> "tuple[str, str, bool] | None":
    """``(agent, tmux target, registered)`` for the chief running on this machine, or None.

    The registration is the record, but a chief can be running under a registration that
    names another (a later launch that overwrote it and then died), so with no live
    registration the tmux sessions named ``<engine>[-r]-<naming prefix>-<session name>...`` are
    the evidence. Two such sessions with no registration to choose between them is a
    refusal, not a guess.
    """
    if registration is not None and _firstmate.registration_is_live(registration):
        target = str(registration.get("tmux_target") or "")
        return str(registration.get("native_agent_name") or _firstmate.chief_slot(target)), target, True
    segments = _firstmate.segment_pattern() or re.escape(session_name)
    pattern = re.compile(rf"^[a-z]+(?:-r)?-({re.escape(naming_prefix.casefold())}-{segments}(?:-[a-z0-9_-]+)?)$")
    try:
        names = _session._tmux_session_names()
    except OSError:
        names = []
    found = [(match.group(1), name) for name in names if (match := pattern.match(name.casefold()))]
    if len(found) > 1:
        _out.error(
            Tag.COS,
            "start",
            "several firstmate tmux sessions are running and none is registered "
            f"({', '.join(name for _agent, name in found)}); there is one chief per machine. "
            "Attach to the one to keep with `ai attach <session>` and end the others.",
        )
        sys.exit(1)
    return (*found[0], False) if found else None


def _requested_chief_slot(session_name: str, naming: "_session_identity._NamingRequest") -> str:
    """The chief slot a launch asks for; ``-N NAME`` makes it ``<session name>-NAME``, as its title is."""
    return _firstmate.chief_slot(f"{session_name}-{naming.custom}" if naming.custom else session_name)


def _running_chief_session(machine_key: str, fm_home: str, custom: str = "") -> str:
    """The tmux session of the chief running on this machine, or ``""``; nothing is written.

    A dispatching machine asks for this when it launches an unnumbered or ``-N``-named
    chief here, so its terminal title, colour lease and cleanup command name the session
    that exists (``ai internal resolve-chief-session``). With ``custom`` only the chief of
    that name answers: the launch refuses any other. A live registration answers on its
    own; only the fallback search of tmux session names needs this host's naming prefix,
    and with none it finds nothing.
    """
    try:
        chief_project = _firstmate.required_setting("project")
        chief_name = _firstmate.required_setting("session_name").casefold()
        home = _firstmate.resolve_chief_home(fm_home or None, machine_key or None)
        existing = _firstmate.read_registration(home)
    except _firstmate.FirstmateError:
        return ""
    naming_prefix = ""
    try:
        prefix = _config.resolve_project_prefix_by_name(chief_project)
        naming_prefix = _session_naming.resolve_launch_naming(prefix, _config.load_config(), dry_run=True).prefix
    except (_config.ProjectPrefixError, _session_naming.HostAliasError, _session_naming.NamingConventionError):
        pass
    running = _running_chief(existing, naming_prefix, chief_name)
    if running is None:
        return ""
    if custom and _firstmate.chief_slot(running[0]) != _requested_chief_slot(
        chief_name, _session_identity._NamingRequest(custom=custom)
    ):
        return ""
    return running[1]


def _prepare_chief_launch(
    engine: str, machine_key: str, fm_home: str, options: dict, naming: "_session_identity._NamingRequest | None" = None
) -> list[str]:
    """Turn ``options`` into a firstmate launch plan, or refuse before anything exists.

    Shared by ``--firstmate`` on every engine command and by ``ai c -F`` (the Claude
    shorthand), so there is one place that resolves the home, enforces one chief per
    machine, records the registration other sessions read, and exports FM_HOME and the
    role. Refuses rather than guesses: an unset ``[firstmate]`` setting it needs, no
    home, a home without its transport policy, or a
    request for a different chief while one is running all exit 1 before anything is
    created.

    The same command attaches, resumes or creates: a running chief the
    request names (or any running chief, for an unnumbered request) is attached to with
    nothing created; a registered chief that is no longer running is relaunched under its
    own session name, which resumes its worktree and its conversation; otherwise a new
    chief is created and registered.

    The positional NAME becomes the optional suffix in ``<session name>[-<suffix>]``; the index
    and the sanitization come from the ordinary session-naming path, so the chief's tmux
    session and worktree are named like every other session.

    Worktree isolation stays ON (the caller's ``-W`` still wins). The fleet's worktree model
    makes every main tree read-only, so a session running in the repo root is the anomaly --
    and the chief is asked to carry its own worktree naming convention.

    A chief need not run on the machine it coordinates: cross-machine messaging (Agent
    Mail, Buzz, git-inbox, native SendMessage) reaches it wherever it runs. With
    ``-R/--remote`` this machine only dispatches: everything above belongs to the REMOTE
    machine (its chief home, its one-chief check, its registration, its host alias in the
    session name, FM_HOME and the role in its pane), so nothing is resolved or written
    here and the returned arguments carry the chief launch to the remote ``ai``, which runs
    this same function as the remote side of the dispatch.

    Returns the arguments a remote dispatch must forward; empty for a local launch.
    """
    try:
        chief_project = _firstmate.required_setting("project")
        chief_name = _firstmate.required_setting("session_name").casefold()
        session_name = _firstmate.chief_session_name(str(options.get("name") or ""))
    except _firstmate.FirstmateError as exc:
        _out.error(Tag.COS, "start", f"{exc}")
        sys.exit(1)
    # The chief always launches into its configured project, whatever repository the
    # command ran from: `-p` may name it (by directory or alias) but never another project.
    requested = str(options.get("project") or "")
    if requested and not _names_chief_project(requested, chief_project):
        alias = _chief_project_alias(chief_project)
        raise click.UsageError(
            f"-p/--project {requested} names another project, and a firstmate always launches into "
            f"{chief_project}: pass `-p {alias}` (or drop -p)"
        )
    options["project"] = chief_project
    naming = naming or _session_identity._NamingRequest()
    if options.get("remote"):
        options["name"] = session_name
        # -N/--name picks the chief, so the remote host must see it to check its running chief.
        return [
            "--firstmate",
            *(["--machine-key", machine_key] if machine_key else []),
            *(["--fm-home", fm_home] if fm_home else []),
            *(["--name", naming.custom] if naming.custom else []),
            *(["--allow-name"] if naming.allow_name else []),
        ]
    try:
        instance_key_prefix = _firstmate.required_setting("instance_key_prefix")
        home = _firstmate.resolve_chief_home(fm_home or None, machine_key or None)
        _firstmate.validate_chief_home(home)
        existing = _firstmate.read_registration(home)
    except _firstmate.FirstmateError as exc:
        _out.error(Tag.COS, "start", f"{exc}")
        sys.exit(1)
    config = _config.load_config()
    try:
        prefix = options.get("project_prefix") or _config.resolve_project_prefix_by_name(chief_project)
    except _config.ProjectPrefixError as exc:
        _out.error(Tag.COS, "start", f"{exc}")
        sys.exit(1)
    is_remote = _session._resolve_is_remote(options.get("is_remote", False))
    bare = bool(options.get("bare")) or _tmux_setup.config_opts_out(config)
    dry_run = bool(options.get("dry_run"))
    try:
        launch_naming = _session_naming.resolve_launch_naming(prefix, config, dry_run=dry_run)
        naming_prefix = launch_naming.prefix
    except _session_naming.HostAliasError as exc:
        _out.error(Tag.COS, "start", f"{exc}")
        sys.exit(1)

    def register(ai_name: str, tmux_target: str) -> None:
        # The key that named the home, or the home's own directory name when -H named it.
        machine_key_used = machine_key or (
            home.name if not fm_home else os.environ.get(_firstmate.MACHINE_KEY_ENV, home.name)
        )
        _firstmate.write_registration(
            home,
            native_agent_name=ai_name,
            tmux_target=tmux_target,
            machine_key=machine_key_used,
            machine_name=_config.detect_machine_profile()["host_id"],
            launch_cwd=str(Path.cwd()),
            instance_key_prefix=instance_key_prefix,
        )
        _out.emit(Tag.COS, "register", f"firstmate registered: agent {ai_name} (FM_HOME={home})", err=True)

    requested_slot = _requested_chief_slot(session_name, naming)
    named = bool(naming.custom)

    def asked_for(slot: str) -> bool:
        # A -N/--name request is for that chief only; an unnumbered one means any of its name.
        return slot == requested_slot if named else _firstmate.same_chief(requested_slot, slot)

    running = _running_chief(existing, naming_prefix, chief_name)
    resuming = False
    # The session name the chief being resumed was recorded under.
    resumed_name = ""
    if running is not None:
        agent, target, registered = running
        running_slot = _firstmate.chief_slot(agent)
        if not asked_for(running_slot):
            _out.error(
                Tag.COS,
                "start",
                f"a firstmate is already running on this machine (agent {agent!r}, tmux session {target!r}) "
                f"and {requested_slot} is not it; there is one chief per machine. Attach to it with "
                f"`ai c {running_slot}` (from another machine: `ai c {running_slot} -R -p {_chief_project_alias(chief_project)}`) "
                f"or `ai attach {target}`.",
            )
            sys.exit(1)
        if not _firstmate.tmux_panes_all_dead(target):
            if dry_run:
                _out.emit(
                    Tag.PLAN,
                    "plan",
                    "\n".join(
                        [
                            "dry run -- nothing was created, started, or reaped.",
                            f"  role       firstmate {agent} is running here (one chief per machine)",
                            f"  action     attach to tmux session {target}"
                            + ("" if registered else " and register it (its registration names another chief)"),
                            "  created    nothing: no session, worktree or registration",
                        ]
                    ),
                )
                sys.exit(0)
            if not registered:
                register(agent, target)
            if options.get("split"):
                _session_launch._split_attach(target, _launch_reporter.active())
                sys.exit(0)
            _out.emit(
                Tag.COS, "attach", f"attaching to the running firstmate {agent} (tmux session {target})", err=True
            )
            _do_attach(target)
        _out.emit(
            Tag.COS,
            "attach",
            f"firstmate {agent} is in tmux session {target} but its process has exited; "
            f"resuming it as {running_slot} (its worktree and conversation)",
            err=True,
        )
        session_name = running_slot
        resuming = True
        resumed_name = agent
        # -r would reattach to the frozen pane; the relaunch reaps it and resumes instead.
        options["resume"] = False
    elif existing is not None and existing.get("native_agent_name"):
        registered_slot = _firstmate.chief_slot(str(existing.get("native_agent_name")))
        if asked_for(registered_slot):
            _out.emit(
                Tag.COS,
                "start",
                f"firstmate {existing.get('native_agent_name')} is registered but not running; "
                f"resuming it as {registered_slot} (its worktree and conversation)",
                err=True,
            )
            session_name = registered_slot
            resuming = True
            resumed_name = str(existing.get("native_agent_name"))
            if not bare:
                # In tmux mode -r means "attach to the running session", and there is none:
                # the relaunch under the same name is what resumes the conversation.
                options["resume"] = False
    if resuming and named:
        # The chief already holds its name: reattach to that title rather than reserve it again.
        naming = replace(naming, custom=None, session_names=True)
    retired = _firstmate.retired_segment(resumed_name) if resuming else ""
    if retired and (named or not _firstmate.is_chief_positional(requested_slot, first_name=True)):
        renamed = re.sub(rf"(^|-){re.escape(retired)}(-|$)", rf"\g<1>{chief_name}\g<2>", resumed_name, count=1)
        end_first = f"end its tmux session (`tmux kill-session -t ={running[1]}`), then " if running else ""
        _out.error(
            Tag.COS,
            "start",
            f"firstmate {resumed_name} is named with the retired segment {retired!r}; relaunching it as "
            f"{renamed} would start a new conversation and leave its worktree behind. "
            f"On {_config.detect_machine_profile()['host_id']}, {end_first}move it with "
            f"`ai migrate-session {resumed_name} {renamed} -r {_config._find_project_dir(chief_project)}` "
            "and re-run this command.",
        )
        sys.exit(1)

    try:
        tmux_target, ai_name = _session_identity._resolve_session_identity(
            engine,
            naming_prefix,
            session_name,
            config,
            is_remote=is_remote,
            use_tmux=not bare,
            legacy_prefix=launch_naming.legacy_prefix,
            naming=naming,
            repo=chief_project,
            repo_alias=prefix,
            host_alias=launch_naming.host_alias,
            worktree=not options.get("no_worktree"),
            dry_run=dry_run,
            reporter=_launch_reporter.active(),
            firstmate=True,
        )
    except _session.SessionSlotAmbiguityError as exc:
        _out.error(Tag.COS, "start", f"{exc}")
        sys.exit(1)
    # A human name is reserved here, once. The ordinary launch that follows is handed the
    # full title, which it reattaches to rather than picking a second name.
    human_named = not ai_name.rsplit("-", 1)[-1].isdigit()

    if resuming and resumed_name != ai_name:
        # The host now names its chiefs differently (a new host alias): relaunching under the
        # new name would open a fresh worktree and conversation and strand the recorded ones.
        project_dir = _config._find_project_dir(chief_project)
        worktrees = project_dir / _session.WORKTREE_DIR
        if (worktrees / resumed_name).is_dir() and not (worktrees / ai_name).exists():
            end_first = f"end its tmux session (`tmux kill-session -t ={running[1]}`), then " if running else ""
            _out.error(
                Tag.COS,
                "start",
                f"firstmate {resumed_name} is recorded under a name this host no longer gives it "
                f"({ai_name}); relaunching would start a new conversation and leave its worktree behind. "
                f"On {_config.detect_machine_profile()['host_id']}, {end_first}move it with "
                f"`ai migrate-session {resumed_name} {ai_name} -r {project_dir}` and re-run this command.",
            )
            sys.exit(1)

    if options.get("resume") and not resuming and not bare:
        # Nothing running and nothing registered under this name: -r can still resume a
        # conversation the chief saved before its registration was lost. Checked before
        # anything is written: a -r that found nothing used to register the chief it was
        # about to fail to attach to, then failed on a session name prefixed twice.
        if _chief_has_saved_session(engine, ai_name, chief_project):
            _out.emit(
                Tag.COS,
                "resume",
                f"firstmate {ai_name} is not running; resuming its saved session as {requested_slot}",
                err=True,
            )
            options["resume"] = False
        else:
            _out.error(
                Tag.COS,
                "resume",
                f"no resumable chief session for {ai_name} on {_config.detect_machine_profile()['host_id']}: "
                "nothing running, and no saved session to resume; start one with "
                f"`ai c {chief_name}` (from another machine: "
                f"`ai c {chief_name} -R -p {_chief_project_alias(chief_project)}`).",
            )
            sys.exit(1)

    if not dry_run:
        register(ai_name, "" if bare else tmux_target)
    os.environ[_firstmate.FM_HOME_ENV] = str(home)
    os.environ[_firstmate.ROLE_ENV] = _firstmate.ROLE
    options["name"] = ai_name if human_named and not dry_run else session_name
    return []


def _probe_naming(
    naming: _session_identity._NamingRequest, options: dict, *, chief: bool
) -> _session_identity._NamingRequest:
    """The naming a ``-t/--probe`` launch takes: an index title under the ``probe`` label.

    A probe is never a canonical session, so every flag that would name, reach or host
    one is refused before anything is written. ``options["name"]`` becomes ``probe`` or
    ``probe-NAME``, and the launch names it by index, never from the name registry.
    """
    conflicts = [
        flag
        for flag, given in (
            ("-r/--resume", options.get("resume")),
            ("-N/--name", naming.custom),
            ("-w/--with-name", naming.with_name),
            ("-u/--no-name", naming.no_name),
            ("-S/--session-names", naming.session_names is True),
            ("-F/--firstmate", chief),
            ("-R/--remote", options.get("remote")),
        )
        if given
    ]
    if conflicts:
        raise click.UsageError(
            f"{'/'.join(_session_identity.PROBE_OPTS)} launches a throwaway session that holds no first name and is never "
            f"resumed, relaunched or hosted remotely, so it cannot be combined with {', '.join(conflicts)}"
        )
    name = str(options.get("name") or "")
    options["name"] = f"probe-{name}" if name else "probe"
    return replace(naming, session_names=False)


def _dispatch_session(engine: str, ctx, options: dict) -> None:
    """Route one engine command's options to the ordinary or the firstmate launch.

    The chief options are not part of ``_session_command``'s signature, so they are
    consumed here; without ``-F`` they are a usage error rather than a silent no-op.
    """
    from .background_attach import drop_parent_agent_identity

    drop_parent_agent_identity(os.environ)
    project = str(options.get("project") or "")
    if project.startswith("-"):
        # Click hands `-p -myproject` the dash-led token as the value, so the typo would otherwise
        # surface as "unknown project -myproject" (or, for a chief, as a refusal of the project).
        raise click.UsageError(
            f"-p/--project got {project!r}, which starts with '-'; no project alias does. "
            f"Did you mean `-p {project.lstrip('-')}`?"
        )
    name = str(options.get("name") or "")
    if any(char.isspace() for char in name):
        # A shell that does not split a variable on spaces (zsh, unquoted) passes
        # `session-1 -p myproject` as ONE argument: the launch never sees -p, derives the
        # project from the cwd, and names a new session after the whole string.
        raise click.UsageError(
            f"NAME {name!r} contains whitespace, and no session name does. If it holds options, "
            f"pass each as its own argument: `ai {engine} {' '.join(name.split())}`"
        )
    if options.get("split") and (options.get("remote") or options.get("bare")):
        conflict = "-R/--remote" if options.get("remote") else "-b/--bare"
        raise click.UsageError(
            f"{_session_identity.SPLIT_OPTS[1]} attaches a local tmux session in an iTerm2 split and cannot be combined with {conflict}"
        )
    if options.get("sandbox") and options.get("unlocked"):
        raise click.UsageError("cannot combine -s/--sandbox and -U/--unlocked")
    take_over = options.pop("take_over", False)
    if take_over and not (options.get("remote") or options.get("is_remote")):
        raise click.UsageError(
            f"{'/'.join(_session_identity.TAKE_OVER_OPTS)} takes over a session home on a remote host; add -R/--remote"
        )
    chief = options.pop("chief", False)
    machine_key = options.pop("machine_key", "")
    fm_home = options.pop("fm_home", "")
    confined = options.pop("confined", False)
    agy_skip_permissions = options.pop("agy_skip_permissions", None)
    agy_agent_mode = options.pop("agy_agent_mode", None)
    agy_remote_control = options.pop("agy_remote_control", None)
    agy_effort = options.pop("agy_effort", None)
    agy_model = options.pop("agy_model", None)
    try:
        agy_overrides = (
            _launch_permissions.AgyLaunchOverrides.from_cli(
                skip_permissions=agy_skip_permissions,
                agent_mode=agy_agent_mode,
                remote_control=agy_remote_control,
                effort=agy_effort,
                model=agy_model,
            )
            if engine == "g"
            else None
        )
    except _launch_permissions.LaunchPermissionError as exc:
        raise click.UsageError(str(exc)) from exc
    naming = _session_identity._NamingRequest.from_options(options)
    chief_name = _firstmate.setting("session_name").casefold()
    retired = _firstmate.retired_segment(name)
    if (
        retired
        and not options.get("remote")
        and not (chief and not naming.custom and _firstmate.is_chief_positional(name, first_name=True))
        and not _firstmate.is_registered_chief(name, fm_home, machine_key)
    ):
        raise click.UsageError(
            f"{name!r} carries the retired firstmate segment {retired!r}; chiefs are now named with "
            f"{chief_name!r}: launch `ai {engine} {chief_name}[-SUFFIX]`, and move a session still named "
            f"with {retired!r} with `ai migrate-session OLD NEW`"
        )
    if chief_name and name.casefold() == chief_name and ctx.args and ctx.args[0].isdigit():
        # `ai c chief 1` is `ai c chief-1`: the number is the chief's index, not an
        # argument for the engine, which is where an extra positional otherwise goes.
        name = f"{chief_name}-{ctx.args[0]}"
        options["name"] = name
        ctx.args = ctx.args[1:]
    if not chief and _firstmate.is_chief_positional(name):
        # `ai c chief[-N]` is the chief launch itself, not an ordinary session that
        # happens to look like one: it must register, export FM_HOME and the role.
        chief = True
    elif not chief and _firstmate.names_a_chief(name):
        raise click.UsageError(
            f"{name!r} looks like a firstmate name but is not {chief_name} or {chief_name}-N; "
            f"launch the chief as `ai c {chief_name}[-N]`, or add a suffix with `ai c -F SUFFIX`"
        )
    if options.get("probe"):
        naming = _probe_naming(naming, options, chief=chief)
    remote_args: list[str] = []
    try:
        if chief:
            remote_args = _prepare_chief_launch(engine, machine_key, fm_home, options, naming)
        elif machine_key or fm_home:
            raise click.UsageError(
                "-k/--machine-key and -H/--fm-home name a firstmate home; add -F/--firstmate (to launch one"
            )
        else:
            # A chief that launches an ordinary session would otherwise hand it the chief's
            # role and home through the inherited environment.
            os.environ.pop(_firstmate.ROLE_ENV, None)
            os.environ.pop(_firstmate.FM_HOME_ENV, None)
        if take_over and options.get("remote"):
            remote_args = [*remote_args, _session_identity.TAKE_OVER_OPTS[1]]
        _session_command(engine)(
            ctx,
            **options,
            remote_args=remote_args,
            naming=naming,
            confined=confined,
            agy_overrides=agy_overrides,
            take_over=take_over,
            firstmate=chief,
        )
    except SystemExit as exc:
        # As the remote side of -R, a launch that refused before handing off exits with a
        # code of its own, so the dispatcher's reconnect ladder can tell a refusal, which
        # every retry repeats, from a dropped link (whose exit status ssh also relays).
        if options.get("is_remote") and exc.code == 1:
            sys.exit(_transport.REMOTE_LAUNCH_REFUSED_EXIT)
        raise


@_cli_group.command(
    "c",
    context_settings=SESSION_CONTEXT,
    help=(
        "Launch a Claude Code session. A migration to the session's name that this host "
        "recorded and never finished is finished first, as `ai migrate-session OLD NEW "
        "--finish -y` would, one recorded verified finished is trusted unless it has accepted kept holds "
        "(`ai migrate-session -s -a` "
        "re-checks it), and one recorded finished without verification is finished again when starting its existing slot. If any is "
        "still partial, the launch is refused: it starts nothing, prints the parts left and the "
        "--finish command, and exits 1. -P/--allow-partial-migration starts the session anyway. "
        "When the session is already running, nothing can be finished, so attaching to it warns "
        "with the parts left and the --finish command to run once it exits.\n\n"
        "Resume an existing session by name with `ai c TITLE -r`, or `ai c TITLE -R -r` for one "
        "on the remote host. TITLE is the session's title, ending in a first name "
        "(myrepo-box-ada), or the index of one started before first names (myrepo-box-2); a first name alone also works. "
        "Without -r, a NAME that is not an existing title labels a NEW session, and the "
        "launch says so before it creates anything. The firstmate resumes with `ai c -F -r`.\n\n"
        "For a throwaway probe or test session, use `ai c -t [NAME]`: nothing treats it as a "
        "session home, and `ai retire-session TITLE` removes it once it exits."
    ),
)
@_session_options
@_restart_options
def cmd_c(ctx, **options):
    # Pure delegation: every option is forwarded by name. Spelling the
    # parameter list out four times meant a new option had to be threaded
    # through eight places, and missing one is silent -- click accepts the
    # option, the wrapper drops it.
    restart_session = options.pop("restart_session")
    restart_check = options.pop("restart_check")
    restart_json = options.pop("restart_json")
    event_completion = options.pop("event_completion")
    if restart_session is not None or restart_check is not None or event_completion:
        _restart_cli(restart_session, restart_check, restart_json, options, event_completion=event_completion)
    _dispatch_session("c", ctx, options)


@_cli_group.command(
    "g",
    context_settings=SESSION_CONTEXT,
    help=(
        "Launch an Antigravity (agy) session.\n\n"
        "Interactive sessions run `agy` directly by default so they inherit the full host environment. "
        "Pass -K/--confined (or set `[agy] confined = true` in config.toml) to wrap Linux interactive "
        "launches through `agy-run interactive` and the one-shot `/agy-bridge` socket instead.\n\n"
        "Requires Google account sign-in (`~/.gemini/antigravity-cli/antigravity-oauth-token`) and refuses "
        "API-billed `modelProvider` settings so launches never fall back to API billing. "
        "Confirmed sessions bind to their native conversation ID and resume with `--conversation`. "
        "For a stopped legacy or manual slot with no identity record, owner-approved recovery is available "
        "through `python -m ai_cli.agy_session prepare RECORD CWD SESSION AI_NAME false local-tmux "
        "--start-fresh SESSION` (short form: -F SESSION) or `--adopt-conversation UUID SESSION` (short form: "
        "-A UUID SESSION)."
    ),
)
@_session_options
@click.option(
    "-K",
    "--confined",
    is_flag=True,
    help="Wrap Linux interactive agy launches through `agy-run interactive` and `/agy-bridge` (default: off; or set [agy] confined = true)",
)
@click.option(
    "-I",
    "--skip-permissions",
    "agy_skip_permissions",
    type=click.Choice(["on", "off"], case_sensitive=False),
    default=None,
    help="Override agy --dangerously-skip-permissions for this launch (default: from machine profile, else on)",
)
@click.option(
    "-M",
    "--agent-mode",
    "agy_agent_mode",
    type=click.Choice(["accept-edits", "auto", "plan", "default"], case_sensitive=False),
    default=None,
    help="Override agy --mode for this launch (default clears any configured mode; built-in unlocked default: auto)",
)
@click.option(
    "-C",
    "--remote-control",
    "agy_remote_control",
    type=click.Choice(["on", "off"], case_sensitive=False),
    default=None,
    help="Override agy --remote-control for this launch (default: from machine profile, else off)",
)
@click.option(
    "-E",
    "--effort",
    "agy_effort",
    type=click.Choice(["low", "medium", "high", "xhigh", "max", "default"], case_sensitive=False),
    default=None,
    help="Override agy --effort for this launch (default clears any configured effort)",
)
@click.option(
    "-L",
    "--model",
    "agy_model",
    default=None,
    help="Override agy --model for this launch ('default' clears any configured model)",
)
def cmd_g(ctx, **options):
    # Pure delegation: every option is forwarded by name. Spelling the
    # parameter list out four times meant a new option had to be threaded
    # through eight places, and missing one is silent -- click accepts the
    # option, the wrapper drops it.
    _dispatch_session("g", ctx, options)


@_cli_group.command("p", context_settings=SESSION_CONTEXT, help="Launch a Pi session")
@_session_options
def cmd_p(ctx, **options):
    # Pure delegation: every option is forwarded by name. Spelling the
    # parameter list out four times meant a new option had to be threaded
    # through eight places, and missing one is silent -- click accepts the
    # option, the wrapper drops it.
    _dispatch_session("p", ctx, options)


@_cli_group.command(
    "cx",
    context_settings=SESSION_CONTEXT,
    help=(
        "Launch a Codex session.\n\n"
        "For a stopped legacy slot with no identity record, owner-approved recovery is available through "
        "`python -m ai_cli.codex_session prepare RECORD CWD SESSION false local-tmux --start-fresh SESSION` "
        "(short form: -F SESSION). RECORD is the slot's absolute "
        "`<state>/ai-cli-utils/sessions/<SESSION>.codex.json` path, and CWD is its worktree. "
        "Both SESSION values must be the exact tmux session name. "
        "Then relaunch from the session's worktree with the slot's original launch flags "
        "(--is-remote, --project-prefix, --project); for example "
        "`ai cx --is-remote --project-prefix PREFIX --project PROJECT SESSION -r`. "
        "Approval creates only a missing record, starts a new thread, preserves old native records, "
        "and is never saved in the launch recipe. This is an option on the prepare/launch module, "
        "not on ai cx. Windows launch retains its existing exec-identity refusal."
    ),
)
@_session_options
def cmd_cx(ctx, **options):
    # Pure delegation: every option is forwarded by name. Spelling the
    # parameter list out four times meant a new option had to be threaded
    # through eight places, and missing one is silent -- click accepts the
    # option, the wrapper drops it.
    _dispatch_session("cx", ctx, options)


@_cli_group.command("upgrade", help="Upgrade ai-cli-utils via uv tool upgrade")
def cmd_upgrade():
    _out.emit(Tag.UPDATE, "update", "Upgrading ai-cli-utils...", err=True)
    uv_bin = shutil.which("uv")
    if not uv_bin:
        _out.emit(
            Tag.UPDATE,
            "update",
            "Cannot find 'uv' on PATH — unable to upgrade. Install uv, or add its\n"
            "directory to PATH, then re-run 'ai upgrade'.",
            err=True,
        )
        sys.exit(1)
    # Pass the resolved absolute path, not the bare name: on Windows a bare name is
    # not resolvable by CreateProcess/execvp and raises FileNotFoundError.
    upgrade_args = [uv_bin, "tool", "upgrade", "ai-cli-utils"]
    if _should_use_uv_link_mode_copy(uv_bin):
        upgrade_args.append("--link-mode=copy")
    _terminal._exec_handoff(uv_bin, upgrade_args, detach_on_windows=True)


@_cli_group.command("list-capabilities", help="Print the optional behaviours this launcher has enabled, one per line")
def cmd_list_capabilities():
    """Print one token per enabled optional behaviour, for a deployment's tooling to probe.

    \b
    transcript-restore  [resume_restore] command is set: it runs before every Claude Code
                        resume, and a failure stops the resume
    """
    if _transcript_restore.configured():
        _out.raw(Untagged.CAPABILITY, _transcript_restore.CAPABILITY)


@_cli_group.command("register", help="Register a repository root and its task prefix")
@click.option("-p", "--project", required=True, help="Repository path or project directory name")
@click.option("-x", "--prefix", required=True, help="Task and session prefix")
@click.option("-t", "--type", "project_type", default="tool", show_default=True, help="Project type")
def cmd_register(project, prefix, project_type):
    """Persist one repository-root prefix mapping in config.toml."""
    try:
        _config.validate_repo_alias(prefix, *_config.repo_alias_limit())
        root = _config.register_project(project, prefix, project_type)
    except _config.ProjectPrefixError as exc:
        raise click.ClickException(str(exc)) from exc
    _out.emit(Tag.REGISTER, "register", f"Registered {root} with prefix {prefix}")


@_cli_group.command("setup", help="Run interactive setup wizard")
def cmd_setup():
    from .setup import run_setup

    sys.exit(run_setup())


@_cli_group.command("doctor", help="Check the native binaries ai-cli-utils needs, installing what it can")
@click.option("-n", "--dry-run", is_flag=True, help="Report status only; install nothing")
def cmd_doctor(dry_run):
    """Report on the native dependencies pip/uv cannot supply, and repair direnv.

    Unlike the launch-time preflight this exits non-zero when something is still
    unusable: `ai doctor` is where an operator has asked to be told, so a silent
    pass would defeat the point.
    """
    config = _config.load_config()
    root = Path.cwd()

    # tmux is never *installed* here: `[session] use_tmux = false` and -b/--bare
    # are both legitimate permanent answers, so its absence is not a defect. A
    # broken loader path is a different matter — the binary is there and the
    # operator wants it — so a present-but-unrunnable tmux does get the repair,
    # which installs nothing and is the same one every launch performs.
    #
    # Being on PATH is reported separately from actually running, because a tmux
    # that resolves and then dies on a missing shared library used to read as
    # `OK tmux` while no session could start.
    tmux_note = "optional; -b/--bare and use_tmux=false opt out"
    tmux_ok = _tmux_setup.tmux_runs()
    if not tmux_ok and _tmux_setup.tmux_present():
        repair = _tmux_setup.repair_tmux_loader_path()
        tmux_ok = repair.repaired
        if repair.repaired:
            tmux_note = (
                f"repaired for this process: {', '.join(repair.missing)} found in "
                f"{', '.join(repair.added_dirs)}. To fix it for every shell: "
                f"export {repair.variable}={os.pathsep.join(repair.added_dirs)}"
            )
        else:
            tmux_note = f"on PATH but does not run: {repair.detail}"
    # zsh IS provisioned here, unlike tmux. The difference is that tmux has two
    # legitimate permanent answers (-b/--bare, use_tmux=false) so its absence may
    # be a choice, whereas zsh is simply the interpreter a session prefers and
    # nobody opts out of it -- they just end up on bash without being told.
    # `ai doctor` is an explicit command with a terminal, so it is
    # also a place escalation may be offered; --dry-run declines to install, which
    # is what makes the reporting side usable on its own.
    _zsh = _zsh_setup.ensure_zsh(
        auto_install=not dry_run,
        quiet=True,
        allow_root=not dry_run and _native_deps.can_prompt_for_root(),
    )
    if _zsh.installed:
        zsh_note = f"session interpreter ({_zsh.tool}); bash is the fallback"
    elif dry_run:
        zsh_note = "not usable; re-run without -n/--dry-run to provision it"
    else:
        zsh_note = f"could not be provisioned: {_zsh.detail or 'no reason reported'}"

    # Harness-driven compaction is the one capability a Windows launch loses without
    # saying so at launch (the launch reports it only under -v), so this is where an
    # operator finds out. Resolved exactly as a bare launch would resolve it.
    tmux_hosts = tmux_ok and not _tmux_setup.config_opts_out(config)
    if tmux_hosts:
        tmux_detail = "tmux runs here"
    elif sys.platform == "win32" and not tmux_ok:
        tmux_detail = _engine_command._WINDOWS_NO_TMUX
    else:
        tmux_detail = "tmux does not host sessions here"
    compact = _compact_transport.resolve(tmux_usable=tmux_hosts, tmux_detail=tmux_detail, config=config)
    if compact.platform_limited:
        compact_note = _compact_transport.advisory_message(compact)
    elif compact.must_refuse:
        compact_note = f"launches without tmux are refused: {compact.pty_detail}"
    else:
        compact_note = f"harness-driven via {compact.detail}"

    for label, present, note in (
        ("bash", _direnv_setup.bash_available(), "required by direnv to evaluate .envrc"),
        ("tmux", tmux_ok, tmux_note),
        ("zsh", _zsh.installed, zsh_note),
        ("compact", compact.usable, compact_note),
    ):
        _out.emit(Tag.DOCTOR, "check", f"  {'OK  ' if present else 'MISS'}  {label:<8} {note}")

    if sshd_advisory := _transport.check_local_sshd_max_startups():
        _out.emit(Tag.DOCTOR, "check", f"  WARN  {'sshd':<8} {sshd_advisory}")

    # Each agent CLI resolved as a launch from here resolves it: on the PATH of this
    # directory's direnv environment, through shutil.which (PATHEXT on Windows). A shell's
    # own lookup can find a program the launch cannot, so that answer proves nothing.
    from .direnv_exec import loaded_environment

    agent_env, agent_env_failure = dict(os.environ), ""
    if _direnv_setup.find_envrc(root) is not None and not _direnv_setup.is_bypassed(config):
        agent_env, agent_env_failure = loaded_environment(root, agent_env)
    where = "the project environment's PATH" if not agent_env_failure else f"PATH ({agent_env_failure})"
    agy = (shlex.split(config.get("agy", {}).get("command", "agy")) or ["agy"])[0]
    for agent in ("claude", "codex", agy, "pi"):
        found = shutil.which(agent, path=agent_env.get("PATH"))
        note = found or f"not found on {where}; a launch of this engine cannot start it"
        _out.emit(Tag.DOCTOR, "check", f"  {'OK  ' if found else 'MISS'}  {agent:<8} {note}")

    if _direnv_setup.is_bypassed(config):
        _out.emit(
            Tag.DOCTOR,
            "check",
            f"  SKIP  direnv    bypassed via {_direnv_setup.BYPASS_ENV} or [direnv] enabled = false",
        )
        return

    envrc = _direnv_setup.find_envrc(root)
    result = _direnv_setup.ensure_direnv(root, config, auto_install=not dry_run, full=True)
    if result.installed:
        _out.emit(Tag.DOCTOR, "check", f"  OK    direnv    {result.detail or result.tool or 'usable'}")
        return
    _out.emit(Tag.DOCTOR, "check", f"  MISS  direnv    {envrc} will not load", err=True)
    raise SystemExit(1)


# --- memory group ---


_cli_group.add_command(_sessions_group)
for _name_command in _NAME_COMMANDS:
    _cli_group.add_command(_name_command)


@_cli_group.group("memory", help="Memory-file watchers and helpers")
def cmd_memory_group():
    pass


@cmd_memory_group.command("watch", help="Run the memory-file watcher daemon")
def cmd_memory_watch():
    from .memory import memory_watch

    sys.exit(memory_watch())


# --- quota group ---


@_cli_group.group("quota", help="Claude weekly-quota tracking and statusline helpers")
def cmd_quota_group():
    pass


@_cli_group.group("session-reaper", help="Independently managed stale-session reaper")
def cmd_session_reaper_group():
    pass


@cmd_session_reaper_group.command("start", help="Register the stale-session reaper with Circus")
def cmd_session_reaper_start():
    sys.exit(0 if _process_manager._cmd_stale_session_reaper_start() else 1)


@cmd_session_reaper_group.command("stop", help="Stop the stale-session reaper")
def cmd_session_reaper_stop():
    sys.exit(0 if _process_manager._cmd_stale_session_reaper_stop() else 1)


@cmd_session_reaper_group.command("status", help="Show stale-session reaper status")
def cmd_session_reaper_status():
    sys.exit(0 if _process_manager._cmd_stale_session_reaper_status() else 1)


@cmd_session_reaper_group.command("run", hidden=True)
def cmd_session_reaper_run():
    from .stale_session_reaper import run_stale_session_reaper

    sys.exit(run_stale_session_reaper(_config.load_config()))


@cmd_quota_group.command("status", help="Print current quota snapshot")
@click.option("-j", "--json", "as_json", is_flag=True, help="Print Claude and Antigravity quota status as JSON")
def cmd_quota_status(as_json):
    from .quota import quota_status

    sys.exit(quota_status(as_json=as_json))


@cmd_quota_group.command("history", help="Print quota history")
def cmd_quota_history():
    from .quota import quota_history

    sys.exit(quota_history())


@cmd_quota_group.command("publish", help="Publish the statusline's current native quota reading to NATS")
def cmd_quota_publish():
    from .quota import quota_publish

    sys.exit(quota_publish())


@cmd_quota_group.command("statusline-part", help="Emit the quota section of a client statusline")
@click.option(
    "-p",
    "--provider",
    type=click.Choice(["claude", "agy"]),
    default="claude",
    show_default=True,
    help="Quota provider segment to emit",
)
def cmd_quota_statusline_part(provider):
    from .quota import quota_statusline_part

    sys.exit(quota_statusline_part(provider=provider))


@cmd_quota_group.command(
    "render-statusline",
    help="Render a single-line TUI statusline from Antigravity stdin JSON and persist quota state",
)
def cmd_quota_render_statusline():
    from .agy_quota import cmd_render_agy_statusline

    sys.exit(cmd_render_agy_statusline())


@cmd_quota_group.command("sync", help="Sync quota snapshot from the remote server")
def cmd_quota_sync():
    from .quota import quota_sync_from_remote

    sys.exit(quota_sync_from_remote())


@cmd_quota_group.command("record", help="Record a single AI-usage event into the quota DB")
@click.argument("session_id")
@click.argument("machine_id")
@click.argument("model")
@click.argument("total_tokens", type=int)
@click.argument("cost_usd", type=float, required=False, default=None)
def cmd_quota_record(session_id, machine_id, model, total_tokens, cost_usd):
    from .quota import quota_record

    sys.exit(quota_record(session_id, machine_id, model, total_tokens, cost_usd))


# --- notifications group ---


@_cli_group.group("notifications", help="Notification delivery and history")
def cmd_notifications_group():
    pass


@cmd_notifications_group.command("list", help="List configured notification channels")
def cmd_notifications_list():
    from .notifications import Notifier

    notifier = Notifier()
    channels = notifier.list_channels()
    _out.emit(Tag.NOTIFY, "list", f"{'Channel':<10} {'Enabled':<10} {'Credentials'}")
    _out.emit(Tag.NOTIFY, "list", "-" * 55)
    for ch in channels:
        enabled_str = "yes" if ch["enabled"] else "no"
        creds_str = (
            ", ".join(f"{k}: {v}" for k, v in ch["credentials"].items())
            if ch["credentials"]
            else "(no credentials needed)"
        )
        _out.emit(Tag.NOTIFY, "list", f"{ch['name']:<10} {enabled_str:<10} {creds_str}")
    sys.exit(0)


@cmd_notifications_group.command("send", help="Send a notification through the configured channels")
@click.option("-t", "--title", required=True, help="Notification title")
@click.option("-b", "--body", required=True, help="Notification body")
@click.option("-u", "--url", default=None, help="Link opened on click (Windows) or appended to the body")
@click.option(
    "-p",
    "--priority",
    type=click.Choice(["urgent", "high", "default", "low"]),
    default="default",
    show_default=True,
    help="Notification priority",
)
@click.option(
    "-c",
    "--channel",
    "channels",
    type=click.Choice(["discord", "os"]),
    multiple=True,
    help="Only attempt this channel (repeatable); the OS fallback still fires when every channel fails",
)
@click.option("-S", "--source", default=None, help="Source recorded in the notification log (e.g. nightly-job)")
@click.option(
    "-f",
    "--feature",
    default="general",
    show_default=True,
    help="Feature class passed to a configured [notifications] command as {feature}",
)
def cmd_notifications_send(title, body, url, priority, channels, source, feature):
    from .notifications import Notifier

    results = Notifier().send(
        title, body, priority=priority, channels=list(channels) or None, source=source or "", url=url, feature=feature
    )
    if not results:
        _out.error(Tag.NOTIFY, "notify", "no channel was attempted: none is configured and os_fallback is off")
        sys.exit(1)
    for r in results:
        if not r.success:
            _out.error(Tag.NOTIFY, "notify", f"{r.channel} failed: {r.error or 'unknown error'}")
        elif r.error:
            _out.warning(Tag.NOTIFY, "notify", f"{r.channel} sent: {r.error}")
        else:
            _out.emit(Tag.NOTIFY, "notify", f"{r.channel} sent")
    sys.exit(0 if any(r.success for r in results) else 1)


@cmd_notifications_group.command("log", help="Show notification history")
@click.option("-n", "--last", default=10, show_default=True, help="Show last N notifications")
@click.option("-s", "--since", default=None, help="Since DATETIME or relative (2h, 30m, 1d, yesterday)")
@click.option("-f", "--from", "from_date", default=None, help="Start of date range (inclusive)")
@click.option("-t", "--to", "to_date", default=None, help="End of date range (inclusive)")
@click.option("-S", "--source", default=None, help="Filter by source (e.g. quota-watch)")
@click.option("-F", "--failed", is_flag=True, help="Show only notifications with at least one failed channel")
def cmd_notifications_log(last, since, from_date, to_date, source, failed):
    from .quota_db import query_notification_log

    rows = query_notification_log(
        last=last,
        since=since,
        from_date=from_date,
        to_date=to_date,
        source=source,
        failed_only=failed,
    )
    if not rows:
        _out.emit(Tag.NOTIFY, "list", "No notifications found.")
        sys.exit(0)
    _out.emit(Tag.NOTIFY, "list", f"{'Time':<22} {'Source':<14} {'Title':<36} {'Channels'}")
    _out.emit(Tag.NOTIFY, "list", "-" * 90)
    for row in rows:
        time_str = row["fired_at"][:19].replace("T", " ")
        succeeded = row.get("channels_succeeded", [])
        channels_str = " ".join(f"{ch}✓" if ch in succeeded else f"{ch}✗" for ch in row.get("channels_attempted", []))
        title_val = row["title"]
        title_trunc = title_val[:33] + "..." if len(title_val) > 36 else title_val
        line = f"{time_str:<22} {row.get('source', ''):<14} {title_trunc:<36} {channels_str}"
        if row.get("url"):
            line = f"{line}  {row['url']}"
        _out.emit(Tag.NOTIFY, "list", line)
    sys.exit(0)


# --- telemetry group ---


@_cli_group.group("telemetry", help="Telemetry writer daemon")
def cmd_telemetry_group():
    pass


@cmd_telemetry_group.command("writer", help="Run the telemetry writer daemon")
def cmd_telemetry_writer():
    from .telemetry import telemetry_writer

    sys.exit(telemetry_writer())


# --- cc-usage, copier-update, layout, color ---


@_cli_group.group("cc-usage", help="Claude Code CLI per-call token usage")
def cmd_cc_usage_group():
    pass


@cmd_cc_usage_group.command("push", help="Scan JSONL session files and push new events")
@click.option("-d", "--dry-run", is_flag=True, help="Parse but do not push")
def cmd_cc_usage_push(dry_run):
    from .cc_usage import EX_CONFIG, EX_TEMPFAIL, scan_and_push

    config = _config.load_config()
    result = scan_and_push(config=config, dry_run=dry_run)
    if result.error:
        _out.error(Tag.USAGE, "push", f"{result.error}")
        if result.error_kind == "config":
            sys.exit(EX_CONFIG)
        if result.error_kind == "transient":
            sys.exit(EX_TEMPFAIL)
        sys.exit(1)
    if dry_run:
        _out.emit(
            Tag.USAGE,
            "push",
            f"Dry run: {result.new_events} new events across {result.scanned_sessions} sessions (not pushed)",
        )
    else:
        _out.emit(
            Tag.USAGE,
            "push",
            f"Pushed {result.inserted} new events, {result.skipped} skipped "
            f"({result.scanned_sessions} sessions scanned)",
        )
    sys.exit(0)


@cmd_cc_usage_group.command("status", help="Print cc-usage cursor summary")
def cmd_cc_usage_status():
    from .cc_usage import get_cursor_summary

    summary = get_cursor_summary()
    _out.emit(Tag.USAGE, "status", f"Sessions tracked: {summary['sessions_tracked']}")
    _out.emit(Tag.USAGE, "status", f"Last push:        {summary['last_push'] or 'never'}")
    sys.exit(0)


@_cli_group.command("copier-update", help="Propagate project-template changes to downstream projects")
@click.option("-d", "--dry-run", is_flag=True, help="Show diffs without applying")
@click.option("-p", "--project", default=None, help="Only update the given project")
@click.option(
    "-i",
    "--inspect-output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    metavar="PATH",
    help="Write isolated, no-push delivered content as JSON to PATH",
)
@click.option(
    "-n",
    "--no-isolate",
    is_flag=True,
    help="Run copier directly in each repo's main tree (legacy; unsafe while sessions are active)",
)
@click.option(
    "-N",
    "--no-push",
    is_flag=True,
    help="Isolated mode: commit in the temp worktree but do not push HEAD:main",
)
def cmd_copier_update(dry_run, project, inspect_output, no_isolate, no_push):
    from .copier_update import CopierUpdateInspection, run_copier_update, write_copier_update_inspection

    if inspect_output is not None:
        if no_isolate:
            raise click.UsageError("--inspect-output requires isolated mode; do not use --no-isolate.")
        if not no_push:
            raise click.UsageError("--inspect-output requires --no-push.")
        if dry_run:
            raise click.UsageError("--inspect-output cannot be used with --dry-run.")

        result = run_copier_update(
            dry_run=dry_run,
            project_filter=project,
            isolate=True,
            push=False,
            inspect=True,
        )
        assert isinstance(result, CopierUpdateInspection)
        write_copier_update_inspection(result, inspect_output)
        sys.exit(result.exit_code)

    exit_code = run_copier_update(
        dry_run=dry_run,
        project_filter=project,
        isolate=not no_isolate,
        push=not no_push,
    )
    # inspect=False (default), so return type is int
    sys.exit(cast(int, exit_code))


class _LayoutGroup(HelpGroup):
    """``ai layout NAME`` applies the layout NAME unless NAME is one of the group's commands."""

    _PUBLIC_COMMANDS = frozenset({"list", "profiles", "validate"})

    def resolve_command(self, ctx, args):
        if args and args[0] not in self._PUBLIC_COMMANDS and not args[0].startswith("-"):
            return "_apply", self.commands["_apply"], args
        return super().resolve_command(ctx, args)


@_cli_group.group(
    "layout",
    cls=_LayoutGroup,
    subcommand_metavar="NAME | COMMAND [ARGS]...",
    help="Apply an iTerm2 pane layout. `ai layout NAME` applies the layout file NAME "
    "(requires the optional `iterm2` Python package); "
    "the commands below list, validate or regenerate profiles for a layout instead.",
)
def cmd_layout():
    pass


def _run_layout(args: list[str]) -> None:
    from .layout import run_layout_command

    sys.exit(run_layout_command(args))


@cmd_layout.command("_apply", hidden=True)
@click.argument("name")
def cmd_layout_apply(name):
    _run_layout([name])


@cmd_layout.command("list", help="List the available layout files")
def cmd_layout_list():
    _run_layout(["list"])


@cmd_layout.command("validate", help="Check a layout file against the layout schema without applying it")
@click.argument("name")
def cmd_layout_validate(name):
    _run_layout(["validate", name])


@cmd_layout.command("profiles", help="Regenerate a layout's iTerm2 Dynamic Profiles without relaunching it")
@click.argument("name")
def cmd_layout_profiles(name):
    _run_layout(["profiles", name])


@_cli_group.group("iterm2", help="iTerm2 session tracking")
def cmd_iterm2_group():
    pass


def _describe_session_record(record: dict) -> str:
    position = record.get("iterm2")
    where = (
        f"window {position['window']} tab {position['tab']} pane {position['pane']}"
        if isinstance(position, dict)
        else "not in iTerm2"
    )
    remote = record.get("remote")
    host = f" on {remote.get('alias') or 'default remote'}" if isinstance(remote, dict) else ""
    ended = "  ended" if record.get("ended_at") else ""
    return f"{record.get('name')}  {record.get('kind')}{host}  {where}  refreshed {record.get('refreshed_at')}{ended}"


def _parse_claude_launch_args(args: list[str]) -> dict:
    """Parse ``ai c`` arguments with ``ai c``'s own option parser; ValueError when they do not parse."""
    # --help is eager: parsing it prints the help and ends the parse, and no launcher runs with it.
    if any(arg in ("-h", "--help") for arg in args):
        raise ValueError("it asks for --help")
    try:
        # Not resilient: a launcher argv the real parser rejects (``-p`` with no value)
        # must surface as unparseable rather than parse as if the option were absent.
        ctx = cmd_c.make_context("c", list(args))
    except click.ClickException as exc:
        raise ValueError(exc.format_message()) from exc
    return {**ctx.params, "extra_args": list(ctx.args)}


def _describe_adopt_line(line: "_session_registry.AdoptLine", dry_run: bool) -> str:
    if line.verdict == "skipped":
        return f"skipped {line.label} ({line.reason})"
    record = line.record or {}
    verb = "would adopt" if dry_run and line.verdict == "adopted" else line.verdict
    position = record.get("iterm2")
    where = _iterm2_restore._where(position) if isinstance(position, dict) else "no iTerm2 position"
    remote = record.get("remote")
    kind = f"remote on {remote.get('alias') or 'default remote'}" if isinstance(remote, dict) else "local"
    pid = f"  pid {record['launcher_pid']}" if record.get("launcher_pid") else ""
    note = f"  ({line.note})" if line.note else ""
    relaunch = shlex.join(str(part) for part in record.get("relaunch_argv") or [])
    return f"{verb} {line.label}  {kind}{pid}  {where}  relaunch: {relaunch}{note}"


def _adopt_sessions(dry_run: bool) -> None:
    try:
        outcome = _session_registry.adopt(
            parse_launch=_parse_claude_launch_args, remote_config=_config.load_config(), dry_run=dry_run
        )
    except _session_registry.AdoptRefused as exc:
        raise click.ClickException(f"adopt refused: {exc}") from exc
    except (_iterm2.PersistenceConfigError, _session_registry.RegistryError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    for note in outcome.notes:
        _out.emit(Tag.SESSIONS, "adopt", note)
    for line in outcome.lines:
        _out.emit(Tag.SESSIONS, "adopt", _describe_adopt_line(line, dry_run))
    adopted = outcome.count("adopted")
    counts = (
        f"{adopted} to adopt" if dry_run else f"{adopted} adopted",
        f"{outcome.count('already recorded')} already recorded",
        f"{outcome.count('skipped')} skipped",
    )
    _out.emit(Tag.SESSIONS, "adopt", ", ".join(counts) + (" (dry run: registry not written)" if dry_run else ""))


def _record_session_exit(name: str | None, cause: str | None, evidence: str | None, *, combined: bool) -> None:
    if name is None:
        raise click.UsageError("-c/--cause and -e/--evidence require -x/--record-exit")
    if cause is None:
        raise click.UsageError("-x/--record-exit requires -c/--cause")
    if combined:
        raise click.UsageError("-x/--record-exit cannot be combined with --prune, --refresh, --json or --adopt")
    try:
        parsed = json.loads(evidence) if evidence is not None else {}
    except json.JSONDecodeError as exc:
        raise click.UsageError(f"-e/--evidence is not valid JSON ({exc.msg})") from exc
    if not isinstance(parsed, dict):
        raise click.UsageError("-e/--evidence must be a JSON object")
    try:
        marked = _session_registry.record_exit(name, cause=cause, evidence=parsed)
    except (_session_registry.RegistryError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    if not marked:
        raise click.ClickException(f"no recorded session named {name} in {_session_registry.registry_path()}")
    for record in marked:
        _out.emit(Tag.SESSIONS, "exit", f"{record.get('name')}: exit recorded (cause={cause})")


@cmd_iterm2_group.command("sessions", help="List the sessions recorded for iTerm2 restore; prune or refresh them")
@click.option("-p", "--prune", is_flag=True, help="Remove records whose session is proved gone")
@click.option(
    "-P",
    "--probe-remote",
    is_flag=True,
    help="With --prune, ask each remote host over ssh whether its tmux session still exists",
)
@click.option("-r", "--refresh", is_flag=True, help="Recompute each record's iTerm2 window/tab/pane (macOS)")
@click.option("-j", "--json", "as_json", is_flag=True, help="Print the registry as JSON (status lines go to stderr)")
@click.option(
    "-a",
    "--adopt",
    is_flag=True,
    help="Record live ai c sessions (local tmux, remote ai c -R launchers) that have no record yet",
)
@click.option("-d", "--dry-run", is_flag=True, help="With --adopt, print what would be adopted and write nothing")
@click.option(
    "-x",
    "--record-exit",
    "record_exit",
    default=None,
    metavar="NAME",
    help="Record why the session NAME (or record id) ended; needs --cause",
)
@click.option(
    "-c",
    "--cause",
    type=click.Choice(_session_registry.EXIT_CAUSES),
    default=None,
    help="With --record-exit, the exit cause",
)
@click.option(
    "-e",
    "--evidence",
    default=None,
    metavar="JSON",
    help="With --record-exit, a JSON object stored as the exit's evidence",
)
def cmd_iterm2_sessions(prune, probe_remote, refresh, as_json, adopt, dry_run, record_exit, cause, evidence):
    if probe_remote and not prune:
        raise click.UsageError("-P/--probe-remote requires -p/--prune")
    if dry_run and not adopt:
        raise click.UsageError("-d/--dry-run requires -a/--adopt")
    if record_exit is not None or cause is not None or evidence is not None:
        _record_session_exit(record_exit, cause, evidence, combined=prune or refresh or as_json or adopt)
        return
    if adopt:
        if prune or refresh or as_json:
            raise click.UsageError("-a/--adopt cannot be combined with --prune, --refresh or --json")
        _adopt_sessions(dry_run)
        return
    try:
        if prune:
            removed = _session_registry.prune(
                probe_remote=probe_remote, remote_config=_config.load_config() if probe_remote else None
            )
            for record, reason in removed:
                _out.emit(Tag.SESSIONS, "prune", f"removed {record.get('name')} ({reason})", err=as_json)
            if not removed:
                _out.emit(Tag.SESSIONS, "prune", "nothing to prune", err=as_json)
        if refresh:
            _out.emit(Tag.SESSIONS, "refresh", _session_registry.refresh().summary(), err=as_json)
        doc = _session_registry.load_registry()
    except (_session_registry.RegistryError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        _out.raw(Untagged.JSON, json.dumps(doc, indent=2))
        return
    if not doc["sessions"]:
        _out.emit(Tag.SESSIONS, "list", "no sessions recorded")
    for record in doc["sessions"]:
        _out.emit(Tag.SESSIONS, "list", _describe_session_record(record))


@cmd_iterm2_group.command("restore", help="Re-attach the recorded sessions in iTerm2 (macOS)")
@click.option(
    "-s",
    "--startup",
    is_flag=True,
    help="Run as iTerm2's startup hook: honour on_startup, open the arrangement only if no session survived, never ask",
)
@click.option("-d", "--dry-run", is_flag=True, help="Print the plan; change neither iTerm2 nor the registry")
@click.option("-o", "--only", type=click.Choice(["local", "remote"]), default=None, help="Restore one kind only")
@click.option(
    "-a", "--arrangement", default=None, metavar="NAME", help="Saved arrangement to open instead of default_arrangement"
)
def cmd_iterm2_restore(startup, dry_run, only, arrangement):
    try:
        code = _iterm2_restore.restore(
            startup=startup,
            dry_run=dry_run,
            only=only,
            arrangement=arrangement,
            echo=lambda line: _out.emit(Tag.RESTORE, "restore", line),
            ask=lambda question: _out.confirm(Tag.RESTORE, "restore", question),
        )
    except (_iterm2.PersistenceConfigError, _session_registry.RegistryError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    sys.exit(code)


@_cli_group.command("color", help="Reassign iTerm2 color for the current ai session")
@click.argument("color_arg")
def cmd_color(color_arg):
    _do_color(color_arg)


@_cli_group.command(
    "migrate-transcript",
    help="Move a Claude Code session transcript from one project root to another, such as from a repo root to its worktree",
)
@click.argument("dest", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("-t", "--title", default="", help="Select the source session by its customTitle (session name)")
@click.option("-u", "--uuid", "session_id", default="", help="Select the source session by UUID (transcript filename)")
@click.option(
    "-s",
    "--source",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Source project root the session ran in (default: current directory)",
)
@click.option("-k", "--keep-source", is_flag=True, help="Copy instead of move — leave the source transcript in place")
@click.option("-p", "--preserve-cwd", is_flag=True, help="Do not rewrite recorded cwd fields to the destination root")
@click.option("-d", "--dry-run", is_flag=True, help="Show what would happen without writing anything")
@click.option("-f", "--force", is_flag=True, help="Overwrite an existing destination transcript")
def cmd_migrate_transcript(dest, title, session_id, source, keep_source, preserve_cwd, dry_run, force):
    """Migrate a CC session so ``ai c <n>`` in DEST resumes it.

    Typical use: a session was launched at the repo root (``claude --name
    myproject-2``) instead of through ``ai c 2``, so its transcript lives in
    the repo root's ~/.claude/projects directory where the worktree launch
    cannot see it. From the repo root, run:

        ai migrate-transcript .worktrees/myproject-2 --title myproject-2

    then ``ai c 2`` resumes the migrated conversation.
    """
    from .cc_migrate import migrate_session

    source_root = (source or Path.cwd()).resolve()
    try:
        result = migrate_session(
            source_root,
            dest.resolve(),
            title=title or None,
            session_id=session_id or None,
            keep_source=keep_source,
            preserve_cwd=preserve_cwd,
            dry_run=dry_run,
            force=force,
        )
    except ValueError as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        sys.exit(1)

    verb = "Would migrate" if result.dry_run else ("Copied" if not result.moved else "Migrated")
    _out.emit(Tag.MIGRATE, "migrate", f"{verb} {result.source_jsonl}")
    _out.emit(Tag.MIGRATE, "migrate", f"  -> {result.dest_jsonl}")
    _out.emit(Tag.MIGRATE, "migrate", f"  {result.lines} lines, {result.rewritten} cwd rewrites")
    if result.sidecar_moved is not None:
        _out.emit(Tag.MIGRATE, "migrate", f"  sidecar dir -> {result.sidecar_moved}")
    for warning in result.warnings:
        _out.emit(Tag.MIGRATE, "migrate", f"  warning: {warning}", err=True)
    sys.exit(0)


def _print_adoption(result, out=None) -> None:
    """Report one adoption outcome (or its dry-run plan) to stdout."""
    stream = out
    if result.already_adopted:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"{result.ai_name}: already adopted — {result.resolved} resolves in {result.dest_root}",
            file=stream,
        )
        return
    verb = "Would adopt" if result.dry_run else "Adopted"
    _out.emit(Tag.ADOPT, "adopt", f"{verb} {result.ai_name} -> {result.dest_root}", file=stream)
    if result.retitled_from:
        _out.emit(Tag.ADOPT, "adopt", f"  retitled {result.retitled_from!r} -> {result.dest_root.name!r}", file=stream)
    if result.worktree_created:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  worktree {'to create' if result.dry_run else 'created'}: {result.dest_root}",
            file=stream,
        )
    if result.migration is not None:
        _out.emit(Tag.ADOPT, "adopt", f"  transcript: {result.migration.source_jsonl}", file=stream)
        _out.emit(Tag.ADOPT, "adopt", f"           -> {result.migration.dest_jsonl}", file=stream)
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  {result.migration.lines} lines, {result.migration.rewritten} cwd rewrites",
            file=stream,
        )
    elif result.source_jsonl is not None:
        _out.emit(Tag.ADOPT, "adopt", f"  transcript: {result.source_jsonl} ({result.source_lines} lines)", file=stream)
    if result.worktree_records_cleared:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  worktree binding: {result.worktree_records_cleared} stale record(s) cleared "
            f"(Claude Code would otherwise move the transcript back out)",
            file=stream,
        )
    renumbered = [m for m in result.tasks_moved if m.renumbered_from]
    _out.emit(
        Tag.ADOPT, "adopt", f"  tasks: {len(result.tasks_moved)} moved, {len(renumbered)} renumbered", file=stream
    )
    for move in renumbered:
        _out.emit(
            Tag.ADOPT, "adopt", f"    task {move.renumbered_from} -> {move.dest.stem} ({move.dest.parent})", file=stream
        )
    _out.emit(
        Tag.ADOPT,
        "adopt",
        f"  memory: {len(result.memory_copied)} copied, {len(result.memory_conflicts)} left alone",
        file=stream,
    )
    for conflict in result.memory_conflicts:
        _out.emit(Tag.ADOPT, "adopt", f"    kept existing {conflict}", file=stream)
    if result.resume_moves:
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"  resume: {len(result.resume_moves)} artifact(s)",
            file=stream,
        )
        for move in result.resume_moves:
            _out.emit(Tag.ADOPT, "adopt", f"    {move.describe()}", file=stream)
    for line in result.rename_lines:
        _out.emit(Tag.ADOPT, "adopt", f"  {line}", file=stream)
    for line in result.hook_lines:
        _out.emit(Tag.ADOPT, "adopt", f"  {line}", file=stream)
    if result.resolved is not None:
        _out.emit(Tag.ADOPT, "adopt", f"  resolve probe: `ai c` finds {result.resolved}", file=stream)


def _print_collision(exc, out=None) -> None:
    """Print both collision candidates and the retitle remedy, for a human."""
    stream = out
    _out.error(Tag.ADOPT, "adopt", f"{exc}", file=stream)
    _out.emit(Tag.ADOPT, "adopt", "Candidates:", err=True, file=stream)
    for candidate in exc.candidates:
        _out.emit(Tag.ADOPT, "adopt", f"  {candidate.describe()}", err=True, file=stream)
    if exc.prefix and exc.free_index:
        proposed = f"{exc.prefix}-{exc.free_index}"
        _out.emit(
            Tag.ADOPT,
            "adopt",
            f"Proposed remedy — retitle the session you are adopting to {proposed!r} "
            f"(lowest index claimed by neither a worktree nor a transcript title) and adopt it there:",
            err=True,
            file=stream,
        )
        _out.emit(Tag.ADOPT, "adopt", f"  ai adopt-session {exc.title} -c retitle -T {proposed}", err=True, file=stream)
        _out.emit(
            Tag.ADOPT, "adopt", f"  ai adopt-session {exc.title} -c retitle -I {exc.free_index}", err=True, file=stream
        )
    _out.emit(
        Tag.ADOPT,
        "adopt",
        "This gate is unconditional: -y/--yes does not cover it, and there is no automatic mode. "
        "Confirm the new index yourself before anything is written.",
        err=True,
        file=stream,
    )


def _adoption_title(repo_root: Path, name: str, human: str):
    """The human-named title an adoption retitles to, and a callable that reserves it.

    The callable runs only once the adoption's own preflight has passed, and returns
    another that releases the reservation if the adoption then fails.
    """
    from . import name_registry as _names
    from .session_adopt import split_ai_name

    stem = _migration_stem(repo_root)
    split = split_ai_name(name)
    prefix = split[0] if split else name
    label = (prefix[len(stem) + 1 :] or None) if prefix.startswith(f"{stem}-") else None
    slot = _names.Slot(
        repo=repo_root.name,
        repo_alias=stem.rsplit("-", 1)[0],
        host_alias=stem.rsplit("-", 1)[-1],
        label=label,
        machine=_session_naming.host_id(),
        client="claude-code",
    )
    title = slot.title_for(human)

    def reserve():
        registry = _names_registry_or_exit()
        try:
            words = _names.common_words(registry.snapshot().policy)
            _names.reserve_hand_chosen(
                registry, human, slot, add=False, via="adopt", added_by=f"adopt@{slot.machine}", words=words
            )
        except _names.RegistryError as exc:
            _out.error(Tag.ADOPT, "adopt", f"{human} could not be reserved, so nothing was adopted: {exc}")
            sys.exit(2 if isinstance(exc, _names.WriteRefusedError) else 1)

        def release():
            def build(snapshot):
                row = snapshot.rows.get(human)
                if (
                    row is None
                    or row.get("title") != title
                    or not _session_naming.machine_identity(slot.machine).holds(row)
                ):
                    return None
                return _names.Change(
                    {_names.row_path(human): None}, f"session-names: release {human} (adoption failed)"
                )

            registry.transact(build)

        return release

    return title, reserve


def _adopt_agy(name, repo, source, conversation, pid, tmux_session, paired_host, stopped, dry_run, yes):
    from . import agy_adopt
    from .session_adopt import AdoptionError

    if not name or sum(value is not None for value in (conversation, pid, tmux_session)) != 1:
        raise click.UsageError("Antigravity adoption requires NAME and one of --conversation, --pid or --tmux-session")
    try:
        with _config.inspection_only():
            repo_root = repo or _session.detect_repo_root()
            if repo_root is None:
                raise AdoptionError("specify the owning Git repository with --repo")
            adoption = agy_adopt.plan(
                Path(repo_root).resolve(),
                name,
                conversation=conversation,
                source=source,
                pid=pid,
                tmux=tmux_session,
                paired_host=paired_host,
                stopped=stopped,
            )
            agy_adopt.register_name(adoption, dry_run=True)
            agy_cfg = _config.load_config(read_only=True)
            command = agy_cfg.get("agy", {}).get("command") or "agy"
            agy_perms = _launch_permissions.resolve_launch_permissions("g", agy_cfg)
        if dry_run or not yes:
            action = "create" if adoption.create_worktree else "reuse"
            _out.emit(Tag.ADOPT, "adopt", f"{adoption.conversation} in {adoption.workspace}")
            _out.emit(Tag.ADOPT, "adopt", f"  {action} worktree {adoption.worktree} and register {adoption.title}")
            _out.emit(Tag.ADOPT, "adopt", f"  bind {adoption.target} in {adoption.record}")
        if not dry_run:
            if not yes and not adoption.already_adopted and not _out.confirm(Tag.ADOPT, "adopt", f"Adopt {name}?"):
                raise click.ClickException("Adoption canceled.")
            agy_adopt.apply(adoption, stopped=stopped, command=command)
            status = "Already adopted" if adoption.already_adopted else "Adopted"
            _out.emit(Tag.ADOPT, "adopt", f"{status} {name} ({adoption.conversation})")
        _session_launch._print_agy_tmux_launch(
            adoption.record,
            adoption.worktree,
            adoption.target,
            adoption.title,
            command,
            sandbox=agy_perms.agy_sandbox,
            extra_args=agy_perms.agy_extra_args(),
        )
    except (AdoptionError, OSError, ValueError, RuntimeError, portalocker.exceptions.LockException) as exc:
        raise click.ClickException(str(exc)) from exc


def _adopt_unmanaged(tag, engine, selector, repo, first_name, source, dry_run, yes):
    from . import adopt_migrate
    from .session_adopt import AdoptionError

    if not repo or not selector or not first_name:
        raise click.UsageError("Unmanaged adoption requires a session selector, --repo and an explicit first name")
    adapter = adopt_migrate.ADAPTERS.get(engine)
    if adapter is None:
        raise click.UsageError(f"no unmanaged-session adapter is available for --engine {engine}")

    def show(plan, preview):
        action = "Would adopt" if preview else "Adopted"
        _out.emit(tag, "adopt", f"{action} {selector} from {plan.transfer.workspace} into {plan.destination.worktree}")
        if preview:
            name_action = "Keep" if plan.reserved else "Reserve"
            slot_action = "Create" if plan.create else "Reuse"
            _out.emit(tag, "adopt", f"  {name_action} first name {plan.first_name}")
            _out.emit(tag, "adopt", f"  {slot_action} slot {plan.destination.title}")
        for line in (*plan.transfer.moves, *(move.describe() for move in plan.result.moves)):
            _out.emit(tag, "adopt", f"  {line}")
        for warning in plan.result.warnings:
            _out.emit(tag, "adopt", f"  {warning}", err=True)

    def confirm(plan):
        show(plan, True)
        return _out.confirm(tag, "adopt", f"Adopt {selector} into {plan.destination.title}?")

    try:
        plan = adopt_migrate.adopt(
            repo,
            first_name.lower(),
            adapter,
            selector,
            source,
            dry_run=dry_run,
            confirm=None if yes else confirm,
        )
    except (AdoptionError, OSError, RuntimeError, ValueError, portalocker.exceptions.LockException) as exc:
        raise click.ClickException(str(exc)) from exc
    show(plan, dry_run)
    if plan.result.failed:
        raise click.ClickException("Adoption is partial. Repeat the same command to retry the Beads re-key.")


@_cli_group.command(
    "adopt-session",
    help=(
        "Register a session started outside `ai` for managed resume.\n\n"
        "Antigravity adoption is explicit and owner-approved. Select `-e agy` with a conversation UUID, "
        "an agy PID or a tmux session name, and stop the conversation before applying the plan.\n\n"
        "For clients with an unmanaged-session adapter, use `ai adopt-session SELECTOR -e CLIENT "
        "-r REPO -m FIRST_NAME -n` from any directory. Remove -n to apply the plan.\n\n"
        "For a stopped Claude Code session from any directory, use `ai adopt-session NAME_OR_UUID "
        "-e claude -r REPO -m FIRST_NAME -n`. Remove -n to apply, then run `ai c FIRST_NAME -r` "
        "in the target repo. Use -s to narrow the search to its original workspace.\n\n"
        "For Codex CLI, desktop or app-server sessions, quit Codex and use -e cx with the "
        "exact thread ID or a unique name. Resume in the target repo with `ai cx FIRST_NAME -r`.\n\n"
        "For a stopped Antigravity conversation, use its UUID as SELECTOR with -e agy, "
        "then resume with `ai g FIRST_NAME -r`.\n\n"
        "For Pi (-e pi), exit the session and pass its ID, exact title or JSONL path as SELECTOR. "
        "Resume with `ai p FIRST_NAME -r` from the target repo.\n\n"
        "\b\nTo rename a session already in an `ai` slot, use `ai migrate-session`."
    ),
)
@click.argument("name", required=False, default="")
@click.option(
    "-s",
    "--source",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Workspace the session ran in (legacy Claude Code default: the repo root)",
)
@click.option(
    "-r",
    "--repo",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Repo root that owns .worktrees/ (required with an unmanaged-session adapter)",
)
@click.option(
    "-c",
    "--on-collision",
    type=click.Choice(["gate", "retitle"]),
    default="gate",
    help="Duplicate-title handling: gate (stop for a human) or retitle (apply a human-supplied title)",
)
@click.option("-T", "--new-title", default="", help="With -c retitle: the confirmed new title")
@click.option("-I", "--new-index", type=int, default=None, help="With -c retitle: the confirmed new index")
@click.option("-N", "--task-namespace", default="", help="Source CC task namespace (default: derived from the UUID)")
@click.option(
    "-t",
    "--transcript",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    default=None,
    help="Adopt this transcript file, for a session whose source directory no longer exists",
)
@click.option("-a", "--all", "adopt_every", is_flag=True, help="Bulk mode: adopt every titled session in the source")
@click.option("-n", "--dry-run", is_flag=True, help="Show what would happen without writing anything")
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation prompt (never covers a title collision)")
@click.option(
    "-m", "--name", "human_name", default="", help="Adopt into a slot named with this first name, reserved first"
)
@click.option(
    "-e", "--engine", default="claude", help="Session client (claude, agy, pi, or an installed adoption adapter)"
)
@click.option("-u", "--conversation", help="Exact Antigravity conversation UUID")
@click.option("-P", "--pid", type=click.IntRange(min=1), help="Discover the Antigravity conversation from an agy PID")
@click.option("-M", "--tmux-session", help="Discover the Antigravity conversation from a tmux session")
@click.option("-R", "--paired-host", is_flag=True, help="Adopt on the paired host for a g-r- tmux slot")
@click.option("-S", "--stopped", is_flag=True, help="Confirm Antigravity has stopped when liveness cannot be checked")
def cmd_adopt_session(
    name,
    source,
    repo,
    on_collision,
    new_title,
    new_index,
    task_namespace,
    transcript,
    adopt_every,
    dry_run,
    yes,
    human_name,
    engine,
    conversation,
    pid,
    tmux_session,
    paired_host,
    stopped,
):
    """Adopt a session's transcript, tasks, memory and worktree in one pass.

    A session started as a plain ``claude`` in a repo root is invisible to
    ``ai c <n>``, which scans the *worktree's* project directory by title. This
    command moves everything that is keyed by the project slug into the pinned
    slot and then verifies that ``ai c`` really does resolve the result.

    Use this for a session started outside ``ai``; to rename a session already
    registered in an ``ai`` slot, use ``ai migrate-session``.
    """
    from .adopt_migrate import ADAPTERS
    from .cc_migrate import find_transcript
    from .session_adopt import AdoptionError, TitleCollision, adopt_all, adopt_session, split_ai_name

    legacy_claude_options = (
        transcript,
        adopt_every,
        on_collision != "gate",
        new_title,
        new_index is not None,
        task_namespace,
    )
    if engine == "agy" and not human_name:
        if adopt_every or transcript is not None or on_collision != "gate" or new_title or new_index is not None:
            raise click.UsageError("Claude Code transcript, bulk and retitle options require -e claude")
        if task_namespace:
            raise click.UsageError("Claude Code task namespace and retitle options require -e claude")
        _adopt_agy(name, repo, source, conversation, pid, tmux_session, paired_host, stopped, dry_run, yes)
        return
    named_claude = engine == "claude" and repo is not None and human_name and not any(legacy_claude_options)
    if named_claude or (engine != "claude" and (engine in ADAPTERS or engine != "agy")):
        if any((*legacy_claude_options, conversation, pid, tmux_session, paired_host, stopped)):
            raise click.UsageError("Adapter adoption takes SELECTOR, --repo, --name and optional --source")
        _adopt_unmanaged(Tag.ADOPT, engine, name, repo, human_name, source, dry_run, yes)
        return
    if conversation is not None or pid is not None or tmux_session is not None or paired_host or stopped:
        raise click.UsageError("Antigravity adoption options require -e agy")

    repo_root = (repo or _session.detect_repo_root() or Path.cwd()).resolve()

    # -t names the transcript's project directory outright, and -s names the root that
    # directory is derived from: two answers to one question, so both at once is refused
    # rather than one silently winning.
    if transcript is not None and source is not None:
        _out.error(Tag.ADOPT, "adopt", "-t/--transcript and -s/--source both name the session's source; pass one")
        sys.exit(1)
    if transcript is not None and adopt_every:
        _out.error(Tag.ADOPT, "adopt", "-t/--transcript adopts one session; it cannot be combined with -a/--all")
        sys.exit(1)

    if adopt_every:
        outcomes = adopt_all(repo_root, source_root=source, dry_run=dry_run)
        if not outcomes:
            _out.emit(Tag.ADOPT, "adopt", "No titled sessions found — nothing to adopt.")
            sys.exit(0)
        failures = 0
        for title, outcome in outcomes:
            if isinstance(outcome, TitleCollision):
                failures += 1
                _print_collision(outcome)
                _out.emit(Tag.ADOPT, "adopt", f"Paused on {title} — continuing with the rest.", err=True)
            elif isinstance(outcome, AdoptionError):
                failures += 1
                _out.emit(Tag.ADOPT, "adopt", f"Skipped {title}: {outcome}", err=True)
            else:
                _print_adoption(outcome)
        _out.emit(Tag.ADOPT, "adopt", f"\n{len(outcomes) - failures} adopted, {failures} skipped.")
        sys.exit(1 if failures else 0)

    if not name:
        _out.error(Tag.ADOPT, "adopt", "NAME is required (or use -a/--all)")
        sys.exit(1)

    reserve_human = None
    if human_name:
        if new_title or new_index is not None:
            _out.error(Tag.ADOPT, "adopt", "-m/--name sets the new title; it cannot be combined with -T or -I")
            sys.exit(1)
        new_title, reserve_human = _adoption_title(repo_root, name, human_name.lower())
        on_collision = "retitle"

    if new_index is not None and not new_title:
        split = split_ai_name(name)
        if not split:
            _out.error(Tag.ADOPT, "adopt", f"cannot derive a prefix from {name!r} — pass -T/--new-title instead")
            sys.exit(1)
        new_title = f"{split[0]}-{new_index}"

    if on_collision == "retitle" and not new_title:
        _out.error(
            Tag.ADOPT,
            "adopt",
            "-c/--on-collision retitle needs the human-confirmed title (-T/--new-title) "
            "or index (-I/--new-index). Run without -c first to see the candidates and the "
            "proposed free index.",
        )
        sys.exit(1)

    if transcript is not None:
        transcript = transcript.resolve()
        # Adoption finds a transcript by title, so make sure that lookup picks this file:
        # a title the file does not carry, or a sibling that wins the lookup, would
        # adopt something other than what was named.
        found = find_transcript(transcript.parent, title=name)
        if found is None or found.resolve() != transcript:
            _out.error(
                Tag.ADOPT,
                "adopt",
                f"{transcript} is not the session titled {name!r} in its directory"
                + (f" (that title resolves to {found})" if found is not None else ""),
            )
            sys.exit(1)

    def _run(preview: bool):
        return adopt_session(
            repo_root,
            name,
            source_root=source,
            source_project_dir=transcript.parent if transcript is not None else None,
            task_namespace=task_namespace or None,
            new_title=new_title or None,
            on_collision=on_collision,
            dry_run=preview,
        )

    # Every refusal — collision, live session, insufficient space — is raised by
    # the dry run too, so preflighting here means the human is never prompted to
    # confirm an adoption that was going to be rejected anyway, and a collision
    # is reported before a `-y`-less prompt can obscure it.
    try:
        result = _run(True)
        if not dry_run:
            if not yes and not result.already_adopted:
                _print_adoption(result)
                if not _out.confirm(Tag.ADOPT, "adopt", f"Adopt {name} into {result.dest_root}?"):
                    _out.emit(Tag.ADOPT, "adopt", "Aborted.", err=True)
                    sys.exit(1)
            release = reserve_human() if reserve_human else None
            try:
                result = _run(False)
            except BaseException:
                if release is not None:
                    release()
                raise
    except TitleCollision as exc:
        _print_collision(exc)
        sys.exit(1)
    except (AdoptionError, ValueError) as exc:
        _out.error(Tag.ADOPT, "adopt", f"{exc}")
        sys.exit(1)

    _print_adoption(result)
    for warning in result.warnings:
        _out.emit(Tag.ADOPT, "adopt", f"  warning: {warning}", err=True)
    sys.exit(1 if result.incomplete or any("FAILED" in w for w in result.warnings) else 0)


def _print_migration(result) -> None:
    """Every planned (or performed) move of a ``migrate-session`` run, then its warnings."""
    if result.no_op:
        _out.emit(Tag.MIGRATE, "migrate", f"{result.old} -> {result.new}: {result.no_op}")
        return
    if not result.parts:
        from .session_migrate_resume import summarize

        summarize(result, resumed=not result.old_worktree.exists())
    verb = "would migrate" if result.dry_run else "migrated"
    _out.emit(Tag.MIGRATE, "migrate", f"{result.old} -> {result.new}: {verb}")
    for move in result.moves:
        _out.emit(Tag.MIGRATE, "migrate", f"  {move.describe()}")
    for task in result.task_moves:
        renumbered = f" (renumbered from {task.renumbered_from})" if task.renumbered_from else ""
        _out.emit(Tag.MIGRATE, "migrate", f"  task: {task.source} -> {task.dest}{renumbered}")
    for move in result.resume_moves:
        _out.emit(Tag.MIGRATE, "migrate", f"  resume: {move.describe()}")
    if result.resolved is not None:
        _out.emit(Tag.MIGRATE, "migrate", f"  resolve probe: `ai c` finds {result.resolved}")
    for warning in result.warnings:
        _out.emit(Tag.MIGRATE, "migrate", f"  warning: {warning}", err=True)

    if result.parts:
        _out.emit(Tag.MIGRATE, "migrate", "part | status")
        for part, status in result.parts.items():
            _out.emit(Tag.MIGRATE, "migrate", f"{part} | {status}")
    _print_references(result)


def _print_references(result) -> None:
    """The references step of a completed migration, then whether it finished clean or with leftovers."""
    if not result.references_checked:
        return
    from .session_migrate_status import finish_command

    for note in result.reference_notes:
        _out.emit(Tag.MIGRATE, "migrate", f"  {note}")
    for left in result.references_left:
        _out.emit(Tag.MIGRATE, "migrate", f"  reference left: {left}", err=True)
    pair = f"{result.old} -> {result.new}"
    if not result.references_left:
        _out.emit(Tag.MIGRATE, "migrate", f"{pair}: finished")
        return
    repo = result.new_worktree.parent.parent
    _out.emit(
        Tag.MIGRATE,
        "migrate",
        f"{pair}: finished with leftovers ({len(result.references_left)} left); rewrite each, then re-check "
        f"with `{finish_command(result.old, result.new, repo)}`",
        err=True,
    )


def _print_migration_refusal(reason: str, *, partial: bool = False) -> None:
    from .session_migrate_resume import PARTS

    _out.emit(Tag.MIGRATE, "migrate", "part | status")
    status = "completion unverified after partial failure" if partial else "preflight refused"
    for part in PARTS:
        _out.emit(Tag.MIGRATE, "migrate", f"{part} | skipped: {status}")
    _out.emit(Tag.MIGRATE, "migrate", f"migration | failed: {reason}")


def _migration_stem(repo_root: Path) -> str:
    """``{repo-alias}-{host-alias}`` for the repo a migration renames sessions in."""
    return _session_naming.naming_prefix(
        _config.resolve_project_prefix(repo_root), _session_naming.resolve_host_alias()
    )


def _own_name_relabel(repo_root: Path, old: str, new: str) -> tuple[str, str] | None:
    """``(first name, new label)`` when NEW only relabels OLD and keeps its first name; else None.

    Such a rename goes through the name registry like ``--to-name``, so the row OLD holds
    is retitled rather than refused as a hand-typed first name.
    """
    from . import migrate_names

    try:
        stem = _migration_stem(repo_root)
    except (_session_naming.HostAliasError, _config.ProjectPrefixError):
        return None
    before, after = migrate_names.split_title(old, stem), migrate_names.split_title(new, stem)
    if before is None or after is None or after.stem != stem or not after.label:
        return None
    if before.tail != after.tail or not after.tail.isalpha() or before.label == after.label:
        return None
    return after.tail, after.label


def _migrate_progress(line: str) -> None:
    """One progress line of a slow ``ai migrate-session`` step, on stderr at default verbosity."""
    _out.emit(Tag.MIGRATE, "migrate", line, err=True)


def _migrate_session_for_names(repo_root: Path, old: str, new: str, **kwargs):
    from .session_migrate import migrate_session

    if kwargs.get("regenerate_script") is None:
        kwargs["regenerate_script"] = _engine_command._engine_script_from_meta
    kwargs.setdefault("progress", _migrate_progress)
    return migrate_session(repo_root, old, new, **kwargs)


def _complete_migration_for_names(registry, old: str, machine: str) -> bool:
    from . import name_registry as _names

    return _names.complete_migration(registry, old, machine)


def _names_registry_or_exit(*, read_only: bool = False):
    from . import name_commands

    return name_commands.open_registry(read_only=read_only)


def _migrate_one_to_name(
    repo_root: Path,
    old: str,
    name: str | None,
    *,
    max_length: int | None,
    dry_run: bool,
    yes: bool = False,
    label: str | None = None,
) -> int:
    """``ai migrate-session OLD --to-name [NAME]``: reserve, rename, complete; 0 on success.

    ``label`` replaces OLD's label in the new title, for a session keeping its first name.
    """
    from . import migrate_names, session_clients
    from . import name_registry as _names
    from . import session_title as _session_title
    from .session_adopt import AdoptionError
    from .session_migrate import PartialMigrationError

    try:
        registry = _names_registry_or_exit(read_only=True)
    except SystemExit:
        _print_migration_refusal("name registry unavailable; see error above")
        return 2
    try:
        stem = _migration_stem(repo_root)
        host = _session_naming.host_id()
        parts = migrate_names.split_title(old, stem)
        slot = _names.Slot(
            repo=repo_root.name,
            repo_alias=stem.rsplit("-", 1)[0],
            host_alias=stem.rsplit("-", 1)[-1],
            label=parts.label if parts else None,
            machine=host,
            client="claude-code",
        )
        # Preview the current holds too: a cached list can omit a confusable name
        # that the writing run would fetch and refuse before reserving anything.
        snapshot = registry.snapshot()
        notes: list[str] = []
        if dry_run:
            snapshot, notes = _names.dry_run_snapshot(registry, snapshot)
        own = snapshot.rows.get(old.rsplit("-", 1)[-1])
        if own and own.get("title") == old and _session_naming.machine_identity(host).holds(own):
            slot = replace(slot, label=own.get("label"))
        if label is not None:
            slot = replace(slot, label=label)
        migrate_names.bounded_max_length(max_length, snapshot.policy)
    except (_session_naming.HostAliasError, _config.ProjectPrefixError, _names.RegistryError) as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        _print_migration_refusal(str(exc))
        return 2
    except ValueError as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        _print_migration_refusal(str(exc))
        return 2
    adapters = session_clients.all_adapters()
    name = name.lower() if name else None
    try:
        pending = snapshot.migrations.get(old)
        if pending and _session_naming.machine_identity(host).holds(pending):
            new = str(pending["new_title"])
            if name and new != slot.title_for(name):
                raise AdoptionError(f"{old} already has a migration to {new}; refusing a different target")
            result = _migrate_session_for_names(
                repo_root, old, new, dry_run=True, new_is_reserved=True, pair_recorded=True
            )
            if not dry_run:
                if not yes and not _out.confirm(Tag.MIGRATE, "migrate", f"Finish migrating {old} to {new}?"):
                    return 2
                result = _migrate_session_for_names(
                    repo_root, old, new, dry_run=False, new_is_reserved=True, pair_recorded=True
                )
            if result.failed:
                if not dry_run:
                    try:
                        _names.mark_migration_incomplete(
                            registry, old, host, migrate_names.artifacts_under(new, repo_root, adapters)
                        )
                    except _names.RegistryError as exc:
                        result.warnings.append(f"name registry FAILED to record incomplete migration: {exc}")
                result.parts["name registry"] = "failed: migration remains incomplete"
                _print_migration(result)
                return 1
            if not dry_run:
                try:
                    _complete_migration_for_names(registry, old, host)
                except _names.RegistryError as exc:
                    result.warnings.append(f"name registry completion FAILED: {exc}; repeat the same command")
                    result.parts["name registry"] = "failed: completion was not published"
                    _print_migration(result)
                    return 1
            result.parts["name registry"] = (
                "done earlier" if pending.get("status") == "complete" else "would do" if dry_run else "done now"
            )
            _print_migration(result)
            return 1 if result.references_left else 0
        reserved_names = _session_title.resolve_reserved_names()
        words = _names.common_words(snapshot.policy) if name or snapshot.manual else frozenset()
        if name:
            verdict, reason = _names.check_hand_chosen(snapshot, name, slot, words, session=old)
            if verdict not in ("ok", "spare"):
                if verdict == "unknown":
                    reason += f"; add it with `ai add-name {name}` first"
                raise AdoptionError(reason)
            planned = name
        else:
            request, _warnings = _names.pick_request(
                registry,
                snapshot,
                slot,
                max_length=max_length,
                words=words,
                session=old,
                reserved_names=reserved_names,
            )
            planned = _session_naming.pick_name(request).name
        preview = _migrate_session_for_names(
            repo_root, old, slot.title_for(planned), dry_run=True, new_is_reserved=True
        )
        if dry_run:
            for note in notes:
                _out.emit(Tag.MIGRATE, "migrate", f"dry run: {note}")
            _out.emit(
                Tag.MIGRATE, "migrate", f"dry run: {old} would become {slot.title_for(planned)}; nothing was reserved"
            )
            preview.parts["name registry"] = "would do"
            _print_migration(preview)
            return 1 if preview.failed else 0
        if not yes:
            _print_migration(preview)
            if not _out.confirm(Tag.MIGRATE, "migrate", f"Migrate {old} to {slot.title_for(planned)}?"):
                return 2
        done = migrate_names.migrate_to_name(
            registry,
            repo_root,
            old,
            slot,
            name=name,
            max_length=max_length,
            words=words,
            adapters=adapters,
            migrate=_migrate_session_for_names,
            complete=_complete_migration_for_names,
            reserved_names=reserved_names,
        )
    except PartialMigrationError as exc:
        _out.error(Tag.MIGRATE, "migrate", str(exc))
        _print_migration_refusal(str(exc), partial=True)
        return 1
    except (AdoptionError, RuntimeError, _session_naming.NamePoolExhaustedError, _session_title.TitleError) as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        _print_migration_refusal(str(exc))
        return 2
    if done.result is not None:
        done.result.parts["name registry"] = (
            "failed: migration remains incomplete" if done.result.failed else "done now"
        )
        _print_migration(done.result)
    _out.emit(Tag.MIGRATE, "migrate", f"migrated {old} to {done.new}")
    return 1 if done.result is not None and (done.result.failed or done.result.references_left) else 0


def _migrate_all_to_names(
    repo_root: Path, *, write: bool, dry_run: bool, max_length: int | None, over_limit: bool
) -> int:
    """``ai migrate-session --all --to-names [-y]``: list, then migrate every stopped session to a name."""
    from . import migrate_names, session_clients
    from . import name_list as _name_list
    from . import name_registry as _names
    from . import session_title as _session_title
    from .session_adopt import AdoptionError

    registry = _names_registry_or_exit()
    adapters = session_clients.all_adapters()
    try:
        stem = _migration_stem(repo_root)
        host = _session_naming.host_id()
        snapshot = registry.snapshot()
        notes: list[str] = []
        if dry_run:
            snapshot, notes = _names.dry_run_snapshot(registry, snapshot)
        high = migrate_names.bounded_max_length(max_length, snapshot.policy)
    except (_session_naming.HostAliasError, _config.ProjectPrefixError, _names.RegistryError) as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        return 1
    except ValueError as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        return 2
    if over_limit:
        limit = _name_list.limits(snapshot.policy)[1]
        here = _session_naming.machine_identity(host)
        over = {
            row["title"]
            for row in snapshot.rows.values()
            if row["kind"] == "session"
            and here.holds(row)
            and len(row["token"]) > limit
            and row.get("repo") == repo_root.name
        }
        found = migrate_names.inventory(repo_root, stem, adapters=adapters, select=lambda title: title in over)
        for title in sorted(over - {entry.title for entry in found.items}):
            found.items.append(
                migrate_names.InventoryItem(title=title, kinds=["registry row"], running=False, worktree=None)
            )
    else:
        found = migrate_names.inventory(repo_root, stem, adapters=adapters)
    for problem in found.blocking:
        _out.error(Tag.MIGRATE, "migrate", f"cannot inventory: {problem}")
    if found.blocking:
        return 1
    lines = []
    for entry in found.items:
        state = "running" if entry.running else ("stopped" if entry.worktree else "transcript only")
        lines.append(f"  {entry.title}  [{state}; {', '.join(entry.kinds)}]")
    _out.emit(
        Tag.MIGRATE,
        "migrate",
        "\n".join([f"{len(found.items)} session(s) to name in {repo_root}:", *lines])
        if lines
        else f"no index-named session in {repo_root}",
    )
    for note in notes:
        _out.emit(Tag.MIGRATE, "migrate", f"dry run: {note}")
    if not write:
        _out.emit(Tag.MIGRATE, "migrate", "nothing was written; run again with -y to migrate the stopped ones")
        return 0
    try:
        reserved_names = _session_title.resolve_reserved_names()
    except _session_title.TitleError as exc:
        _out.error(Tag.MIGRATE, "migrate", str(exc))
        return 2
    refused = 0
    for entry in found.items:
        if entry.running:
            refused += 1
            _out.error(Tag.MIGRATE, "migrate", f"{entry.title} is running; exit it and run again")
            continue
        parts = migrate_names.split_title(entry.title, stem)
        client = entry.records[0].client if entry.records else "claude-code"
        slot = _names.Slot(
            repo=repo_root.name,
            repo_alias=stem.rsplit("-", 1)[0],
            host_alias=stem.rsplit("-", 1)[-1],
            label=parts.label if parts else None,
            machine=host,
            client=client,
            worktree=entry.worktree is not None,
        )
        try:
            if entry.worktree is not None:
                done = migrate_names.migrate_to_name(
                    registry,
                    repo_root,
                    entry.title,
                    slot,
                    name=None,
                    max_length=high,
                    words=frozenset(),
                    adapters=adapters,
                    migrate=_migrate_session_for_names,
                    complete=_complete_migration_for_names,
                    reserved_names=reserved_names,
                )
            else:
                done = migrate_names.migrate_transcript_only(
                    registry, entry, slot, max_length=high, words=frozenset(), reserved_names=reserved_names
                )
        except (
            AdoptionError,
            RuntimeError,
            _session_naming.NamePoolExhaustedError,
            _session_title.TitleError,
        ) as exc:
            refused += 1
            _out.error(Tag.MIGRATE, "migrate", f"{entry.title}: {exc}")
            continue
        if done.result is not None:
            _print_migration(done.result)
            if done.result.failed or done.result.references_left:
                refused += 1
        _out.emit(Tag.MIGRATE, "migrate", f"migrated {entry.title} to {done.new}")
    return 1 if refused else 0


#: Seconds the installed ``ai`` may take to answer the migration-format probe or to update itself.
_INSTALLED_PROBE_TIMEOUT_SECONDS = 60
_INSTALLED_UPDATE_TIMEOUT_SECONDS = 15 * 60
_INSTALLED_UPDATE_COMMAND = "ai update --force"


def _installed_migration_format() -> tuple[str | None, int | None]:
    """The ``ai`` on ``PATH``, which a session wrapper runs, and the migration format it reads.

    A build from before ``ai internal get-migration-format`` answers "unknown action", which
    reads as format 0. The format is ``None`` when the probe cannot tell: no ``ai`` on
    ``PATH``, a timeout, or any other failure.
    """
    ai_bin = shutil.which("ai")
    if ai_bin is None:
        return None, None
    try:
        done = subprocess.run(
            [ai_bin, "internal", "get-migration-format"],
            capture_output=True,
            text=True,
            timeout=_INSTALLED_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ai_bin, None
    answer = done.stdout.strip()
    if done.returncode == 0 and answer.isdigit():
        return ai_bin, int(answer)
    if "unknown action: get-migration-format" in done.stderr:
        return ai_bin, 0
    return ai_bin, None


def _require_current_installed_build(*, dry_run: bool, accepting_hold: bool = False) -> None:
    """Update an installed ``ai`` that cannot read the required format, or exit 2 before writing.

    The migrated session relaunches under the installed build, so one that predates a step
    this migration writes reads stale state. A dry run only names the skew.
    """
    from .session_migrate import BASE_MIGRATION_FORMAT, MIGRATION_FORMAT

    required = MIGRATION_FORMAT if accepting_hold else BASE_MIGRATION_FORMAT
    ai_bin, found = _installed_migration_format()
    if found is not None and found >= required:
        return
    if found is None:
        what = f"could not read the migration format of the installed `ai` ({ai_bin or 'none on PATH'})"
    else:
        what = (
            f"the installed `ai` ({ai_bin}) reads migration format {found}, "
            f"older than format {required} this migration writes"
        )
    if dry_run:
        _out.emit(
            Tag.MIGRATE, "migrate", f"dry run: {what}; a real run updates it first (`{_INSTALLED_UPDATE_COMMAND}`)"
        )
        return
    if ai_bin is not None and found is not None:
        _out.emit(Tag.MIGRATE, "migrate", f"{what}; updating it with `{_INSTALLED_UPDATE_COMMAND}`")
        project_path = _find_aicli_project_path(_config.load_config())
        try:
            updated = subprocess.run(
                [ai_bin, "update", "--force", "--quiet"],
                cwd=project_path,
                capture_output=True,
                text=True,
                timeout=_INSTALLED_UPDATE_TIMEOUT_SECONDS,
                check=False,
                env=_out.record_relay_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            what = f"{what}; the update did not run: {exc}"
        else:
            ai_bin, found = _installed_migration_format()
            if updated.returncode == 0 and found is not None and found >= required:
                _out.emit(Tag.MIGRATE, "migrate", f"updated the installed `ai` to migration format {found}")
                return
            said = (updated.stderr or updated.stdout).strip().splitlines()[-1:]
            what = (
                f"{what}; the update exited {updated.returncode}"
                + (f" ({said[0]})" if said else "")
                + f" and the installed build reads format {found}"
            )
    reason = (
        f"{what}. The migrated session relaunches under that build; run `{_INSTALLED_UPDATE_COMMAND}` "
        "and repeat this command"
    )
    _out.error(Tag.MIGRATE, "migrate", reason)
    _print_migration_refusal(reason)
    sys.exit(2)


def _first_name(title: str, repo_root: Path) -> str | None:
    """The first name ending ``title`` (``ivy`` in ``myrepo-box-ivy``), read under the repo's stem."""
    from . import migrate_names

    try:
        parts = migrate_names.split_title(title, _migration_stem(repo_root))
    except (_session_naming.HostAliasError, _config.ProjectPrefixError):
        return None
    return parts.tail if parts else None


def _names_pair(name: str, pair: tuple[str, str, Path]) -> bool:
    """Whether ``name`` is the recorded pair's OLD, its NEW or the first name of its NEW."""
    return name in pair[:2] or name == _first_name(pair[1], pair[2])


def _resolve_finish(old: str, new: str, to_name: str | None, repo: Path | None) -> tuple[str, str, Path | None]:
    """The recorded ``(old, new, repo)`` a ``--finish`` given one name, or both, refers to.

    One name matches a pair this host's ledger records when it is the pair's OLD, its NEW
    or the first name of its NEW; ``-t NAME`` and a positional name must both match. When
    several recorded pairs match, already-verified pairs are skipped if exactly one
    unfinished pair remains. Both names given positionally keep the cwd's repo when the
    ledger does not record them, so a migration from before the ledger still finishes.
    ``-r`` always wins over the record's repo. Zero or several unresolved matches exit 2
    with what was searched.
    """
    from .session_migrate import MIGRATION_LEDGER, recorded_migrations
    from .session_migrate_status import finish_state

    state = _config.get_xdg_state_home()
    pairs = recorded_migrations(state)
    if old and new:
        hits = [pair for pair in pairs if pair[:2] == (old, new)]
        return old, new, repo or (hits[-1][2] if hits else None)
    names = [name for name in (old, to_name) if name]
    hits = [pair for pair in pairs if all(_names_pair(name, pair) for name in names)]
    if len(hits) == 1:
        return hits[0][0], hits[0][1], repo or hits[0][2]
    searched = " and ".join(names)
    ledger = state / MIGRATION_LEDGER
    if not hits:
        reason = f"no migration this host records matches {searched} (OLD, NEW or NEW's first name in {ledger})"
        _out.error(Tag.MIGRATE, "migrate", reason)
        _print_migration_refusal(reason)
        sys.exit(2)
    unfinished = [pair for pair in hits if finish_state(pair[0], pair[1], state) != "verified"]
    if len(unfinished) == 1:
        skipped = len(hits) - 1
        picked = unfinished[0]
        noun = "match" if skipped == 1 else "matches"
        _out.emit(
            Tag.MIGRATE,
            "migrate",
            f"{searched} matches {len(hits)} recorded migrations; skipping {skipped} finished {noun} and "
            f"finishing {picked[0]} -> {picked[1]}",
        )
        return picked[0], picked[1], repo or picked[2]
    ambiguous = unfinished if len(unfinished) > 1 else hits
    lines = [f"{searched} matches {len(ambiguous)} recorded migrations in {ledger}; run the one you mean:"]
    lines += [f"  ai migrate-session {o} {n} --finish -r {r}" for o, n, r in ambiguous]
    _out.error(Tag.MIGRATE, "migrate", "\n".join(lines))
    _print_migration_refusal(f"{searched} names more than one recorded migration")
    sys.exit(2)


_STATUS_HEADER = "old | new | repo | state | parts left | finish with"


def _recorded_pairs(names: list[str]) -> list[tuple[str, str, Path]] | None:
    """Each pair this host records, narrowed to those every one of ``names`` matches; ``None`` after an error."""
    from .session_migrate import MIGRATION_LEDGER, recorded_migrations

    pairs = recorded_migrations()
    if names:
        pairs = [pair for pair in pairs if all(_names_pair(name, pair) for name in names)]
        if not pairs:
            searched = " and ".join(names)
            _out.error(
                Tag.MIGRATE,
                "migrate",
                f"no migration this host records matches {searched} (OLD, NEW or NEW's first name in "
                f"{_config.get_xdg_state_home() / MIGRATION_LEDGER})",
            )
            return None
    return pairs


def _replan_recorded(old: str, new: str, repo: Path) -> tuple[dict[str, str], str, bool]:
    """``(parts left, live refusal or "", whether the plan ran)`` for one recorded pair, read-only."""
    from .session_migrate_status import judge_pair

    return judge_pair(repo, old, new, progress=_migrate_progress)


def _migration_row(old: str, new: str, repo: Path, state: str, left: dict[str, str]) -> str:
    from .session_migrate import MIGRATION_LEDGER
    from .session_migrate_status import finish_command, moved_on

    if not left and state == "complete":
        onward = moved_on(new, repo, _config.get_xdg_state_home())
        note = (
            f"- (slot moved on to {onward[0]} ({onward[1]}), per {_config.get_xdg_state_home() / MIGRATION_LEDGER})"
            if onward
            else "-"
        )
        return f"{old} | {new} | {repo} | complete | {note} | -"
    parts = "; ".join(f"{part} ({status})" for part, status in left.items()) or "-"
    return f"{old} | {new} | {repo} | {state} | {parts} | {finish_command(old, new, repo)}"


def _migration_status(names: list[str], *, every: bool) -> int:
    """``ai migrate-session -s/--status [NAME]``: each recorded pair, re-planned read-only; 1 if any is partial.

    Without ``every`` a verified pair is listed only if it recorded a kept-hold acceptance.
    """
    from .session_migrate import MIGRATION_LEDGER, kept_hold_acceptances
    from .session_migrate_status import finish_state

    state = _config.get_xdg_state_home()
    pairs = _recorded_pairs(names)
    if pairs is None:
        return 2
    listed = [
        (old, new, repo)
        for old, new, repo in pairs
        if every or finish_state(old, new, state) != "verified" or kept_hold_acceptances(state, old, new, repo)
    ]
    if not listed:
        _out.emit(
            Tag.MIGRATE,
            "migrate",
            f"{len(pairs)} recorded migration(s), each verified finished; -a/--all re-plans them too"
            if pairs
            else f"no migration recorded in {state / MIGRATION_LEDGER}",
        )
        return 0
    partial = 0
    _out.emit(Tag.MIGRATE, "migrate", _STATUS_HEADER)
    for old, new, repo in listed:
        left, _live, _planned = _replan_recorded(old, new, repo)
        partial += bool(left)
        _out.emit(Tag.MIGRATE, "migrate", _migration_row(old, new, repo, "partial" if left else "complete", left))
    return 1 if partial else 0


def _finish_all_recorded(*, dry_run: bool, yes: bool) -> int:
    """``ai migrate-session --finish -a/--all``: finish every stopped partial migration this host records.

    Every recorded pair is re-planned read-only, a verified ``finished`` row or not. A partial
    pair whose sessions are stopped is finished through :func:`finish_session`'s writing run,
    then re-planned again for its row. A live pair, or one that cannot be planned, is skipped
    and named. One summary row per pair; 1 if any pair is left partial or skipped.
    """
    from .session_adopt import AdoptionError, LiveSessionError
    from .session_migrate import MIGRATION_LEDGER, _one_line, finish_session

    pairs = _recorded_pairs([]) or []
    if not pairs:
        _out.emit(Tag.MIGRATE, "migrate", f"no migration recorded in {_config.get_xdg_state_home() / MIGRATION_LEDGER}")
        return 0
    rows: dict[tuple[str, str, Path], tuple[str, dict[str, str]]] = {}
    for old, new, repo in pairs:
        left, live, planned = _replan_recorded(old, new, repo)
        if not left:
            rows[(old, new, repo)] = ("complete", left)
        elif not planned:
            rows[(old, new, repo)] = ("skipped: could not plan", left)
        elif live:
            rows[(old, new, repo)] = (f"skipped: live ({_one_line(live)})", left)
        else:
            rows[(old, new, repo)] = ("would finish", left)
    todo = [pair for pair, (state, _left) in rows.items() if state == "would finish"]

    def _summary() -> int:
        _out.emit(Tag.MIGRATE, "migrate", _STATUS_HEADER)
        for (old, new, repo), (state, left) in rows.items():
            _out.emit(Tag.MIGRATE, "migrate", _migration_row(old, new, repo, state, left))
        return 1 if any(state != "complete" for state, _left in rows.values()) else 0

    if not todo or dry_run:
        if todo:
            _require_current_installed_build(dry_run=True)
            _out.emit(Tag.MIGRATE, "migrate", f"dry run: {len(todo)} migration(s) would be finished; nothing written")
        return _summary()
    _require_current_installed_build(dry_run=False)
    if not yes:
        _summary()
        if not _out.confirm(Tag.MIGRATE, "migrate", f"Finish {len(todo)} migration(s)?"):
            _out.emit(Tag.MIGRATE, "migrate", "Aborted.", err=True)
            return 1
    for old, new, repo in todo:
        try:
            result = finish_session(
                repo, old, new, regenerate_script=_engine_command._engine_script_from_meta, progress=_migrate_progress
            )
        except LiveSessionError as exc:
            left, _live, _planned = _replan_recorded(old, new, repo)
            rows[(old, new, repo)] = (f"skipped: live ({_one_line(str(exc))})", left)
            continue
        except (AdoptionError, RuntimeError) as exc:
            _out.error(Tag.MIGRATE, "migrate", f"{old} -> {new}: {exc}")
            rows[(old, new, repo)] = ("partial", {"migration": f"failed: {_one_line(str(exc))}"})
            continue
        _print_migration(result)
        left, _live, _planned = _replan_recorded(old, new, repo)
        state = "partial" if left else "finished with leftovers" if result.references_left else "complete"
        rows[(old, new, repo)] = (state, left)
    return _summary()


def _remote_ai_command(remote: dict, argv: list[str]) -> list[str]:
    """The ssh command that runs ``argv`` non-interactively under the ``remote`` machine's login shell."""
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", str(remote.get("port", 22))]
    if remote.get("identity_file"):
        ssh += ["-i", str(Path(remote["identity_file"]).expanduser())]
    ssh += [f"{remote.get('user', 'user')}@{remote['host']}"]
    shell = _remote_launch._resolve_remote_shell(ssh)
    return [*ssh, f"{shell} -l -c {shlex.quote(shlex.join(argv))}"]


def _remote_migration_status(names: list[str], *, every: bool) -> int:
    """``ai migrate-session -s -R``: the same status on the default remote machine, its output relayed."""
    try:
        remote = _config.get_remote_machine(_config.load_config())
    except _config.RemoteMachineError as exc:
        _out.error(Tag.MIGRATE, "migrate", str(exc))
        return 2
    if not remote.get("host"):
        _out.error(Tag.MIGRATE, "migrate", "-R/--remote needs a remote machine; none is configured")
        return 2
    argv = ["ai", "migrate-session", "--status", *names, *(["--all"] if every else [])]
    try:
        done = subprocess.run(_remote_ai_command(remote, argv), capture_output=True, text=True, check=False)
    except OSError as exc:
        _out.error(Tag.MIGRATE, "migrate", f"could not start ssh to {remote['host']}: {exc}")
        return 2
    _out.relay(Tag.MIGRATE, "migrate", done.stdout, err=False)
    _out.relay(Tag.MIGRATE, "migrate", done.stderr, err=True)
    if done.returncode in (0, 1, 2):
        return done.returncode
    _out.error(
        Tag.MIGRATE, "migrate", f"`{shlex.join(argv)}` on {remote['host']} exited {done.returncode}; no status read"
    )
    return 2


@_cli_group.command(
    "migrate-session",
    help=(
        "Rename a managed session or adopt an unmanaged session into a named slot.\n\n"
        "For clients with an unmanaged-session adapter, use `ai migrate-session SELECTOR -e CLIENT "
        "-r REPO -t FIRST_NAME -n` from any directory. Remove -n to apply the plan.\n\n"
        "For a stopped Claude Code session from any directory, use `ai migrate-session NAME_OR_UUID "
        "-e claude -r REPO -t FIRST_NAME -n`. Remove -n to apply, then run `ai c FIRST_NAME -r` "
        "in the target repo. Use -C to narrow the search to its original workspace.\n\n"
        "For Codex CLI, desktop or app-server sessions, quit Codex and use -e cx with the "
        "exact thread ID or a unique name. Resume in the target repo with `ai cx FIRST_NAME -r`.\n\n"
        "For Pi (-e pi), exit the session and pass its ID, exact title or JSONL path as SELECTOR. "
        "Resume with `ai p FIRST_NAME -r` from the target repo.\n\n"
        "Afterwards it cleans up the old name in every other repo: a clean, landed "
        "`.worktrees/OLD` slot is retired (tips anchored, checkout removed) and an empty "
        "`OLD-agents` container removed; anything kept is named with its reason and the "
        "command exits 1. On a repo whose OLD slot is such a leftover, it does only that "
        "cleanup, even while NEW is live elsewhere.\n\n"
        "Every Beads issue assigned to exactly OLD and not closed, in each store under the "
        "projects dir, is re-keyed to NEW with `bd --actor OLD update --if-assignee OLD` and a "
        "comment; a store bd cannot read is named and the command exits 1, and each changed "
        "store is named as needing its publish step. With --finish it re-keys only when this "
        "host records that OLD was migrated to NEW; --beads-only does just that re-key, and "
        "runs while NEW is live.\n\n"
        "--finish given one name (OLD, NEW or NEW's first name, positionally or with -t) finds the "
        "pair and its repo in this host's migration record, from any directory; a name matching no "
        "pair, or several, is refused with exit 2 and what it matched.\n\n"
        "Every symlink inside the slot and the moved agent worktrees that names the old slot or an "
        "OLD-agents container, `.venv` included, is repointed at the same path under NEW, a relative "
        "link staying relative. A link outside those worktrees is never changed: one a link inside "
        "resolves through that names an old-name path is listed as NOT fixed, and the run exits 1.\n\n"
        "Every writing run ends with a read-only re-plan of the pair. Only a re-plan that finds "
        "nothing left records the migration finished (verified); otherwise the run names each part "
        "left as NOT finished and exits 1. A hook is done only when its --dry-run prints "
        "`migrate-status: done`.\n\n"
        "A run that finishes then looks for references to OLD left behind. It runs the "
        "`[migrate_session] references_command` from config.toml, if one is set, with `--old OLD --new NEW`, "
        "and scans the repo's tracked files for OLD and its tmux session names as whole words. Each "
        "reference left is listed as file:line and the run reports `finished with leftovers` and exits 1; "
        "a path matching `references_allow` is not a leftover. Nothing in the scan is rewritten.\n\n"
        "-s/--status [NAME] lists, read-only, each migration this host records that is not verified "
        "finished or has an accepted kept hold (-a/--all: every one), re-planned as complete or partial with the parts left and "
        "the --finish command; NAME narrows it to one pair. It runs while NEW is live, writes nothing, "
        "and exits 1 if any pair is partial, 2 on a usage error. -R/--remote runs it on the default "
        "remote machine.\n\n"
        "-f/--finish -a/--all re-plans every recorded migration on this host, verified or not, and "
        "finishes each partial one whose sessions are stopped, so a migration recorded before a fix "
        "(or stuck on a refusal since fixed) needs no hand run. A live pair, or one it cannot plan, "
        "is skipped and named. It checks the installed `ai` once, lists what it would finish and asks "
        "unless -y is given, and with -n/--dry-run writes nothing. It prints one row per pair and "
        "exits 1 if any pair is left partial or skipped.\n\n"
        "A NEW that only changes OLD's label and keeps its first name (`myrepo-box-chief-ada` to "
        "`myrepo-box-fm-ada`) is retitled in the name registry like -t/--to-name.\n\n"
        "With -t/--to-name [NAME], reserve a first name (NAME, or the shortest free one) and migrate "
        "OLD to it; with -a/--all -T/--to-names, list every index-named session of the repo on this "
        "host, and with -y migrate each stopped one. -L/--max-length N picks names of at most N "
        "letters, within the configured limits; -O/--over-limit selects this host's sessions whose "
        "name is longer than max_name_length.\n\n"
        "From any directory, migrate a stopped Antigravity conversation with "
        "`ai migrate-session UUID -e agy -r REPO -t FIRST_NAME -n`. Remove -n and approve the plan, "
        "then resume with `ai g FIRST_NAME -r`.\n\n"
        "\b\nFor legacy Claude Code and Antigravity adoption, see `ai adopt-session`."
    ),
)
@click.argument("old", required=False, default="")
@click.argument("new", required=False, default="")
@click.option(
    "-r",
    "--repo",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Repo root that owns .worktrees/ (default: detected from the current directory)",
)
@click.option("-n", "--dry-run", is_flag=True, help="Print every planned move without writing anything")
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation prompt")
@click.option(
    "-f",
    "--finish",
    is_flag=True,
    help=(
        "The slot already moved to NEW: carry or clean up every leftover still named OLD, hooks included; "
        "with -n/--dry-run it plans even while a session is live and names it. While NEW runs it does every "
        "step except those writing NEW's open transcript and task files, which it defers and names; a "
        "running OLD refuses it"
    ),
)
@click.option(
    "-k",
    "--accept-kept-hold",
    multiple=True,
    metavar="SLOT",
    help=(
        "With --finish: acknowledge a collision between two registered agent worktrees and keep both. "
        "Records their paths, HEADs and container entries; changes require fresh acknowledgement. "
        "Repeat for multiple slots or use the old worktree path if a name is ambiguous."
    ),
)
@click.option(
    "-b",
    "--beads-only",
    is_flag=True,
    help="Only re-key the Beads issues still on OLD, for a migration this host records; NEW may be running",
)
@click.option(
    "-t",
    "--to-name",
    "to_name",
    is_flag=False,
    flag_value="",
    default=None,
    help="Reserve a first name (this one, or the shortest free one) and migrate OLD to it",
)
@click.option(
    "-s",
    "--status",
    is_flag=True,
    help="List unverified migrations and those with accepted kept holds as complete or partial, read-only",
)
@click.option("-R", "--remote", is_flag=True, help="With -s/--status: run it on the default remote machine")
@click.option(
    "-a",
    "--all",
    "sweep",
    is_flag=True,
    help=(
        "With -T/--to-names: every index-named session here; with -s/--status: every recorded migration; "
        "with -f/--finish: finish every stopped partial migration this host records"
    ),
)
@click.option("-T", "--to-names", is_flag=True, help="With -a/--all: migrate each one to a picked first name")
@click.option("-L", "--max-length", type=int, default=None, help="Pick names of at most this many letters")
@click.option("-O", "--over-limit", is_flag=True, help="With -a -T: only names longer than max_name_length")
@click.option("-e", "--engine", help="Adopt an unmanaged session using this client's adapter")
@click.option("-C", "--source", type=click.Path(file_okay=False, path_type=Path), help="Unmanaged session workspace")
def cmd_migrate_session(
    old,
    new,
    repo,
    dry_run,
    yes,
    finish,
    accept_kept_hold,
    beads_only,
    to_name,
    status,
    remote,
    sweep,
    to_names,
    max_length,
    over_limit,
    engine,
    source,
):
    """Move the session in slot OLD (``.worktrees/OLD``) to NEW, losing nothing.

    Renames a session already registered in an ``ai c`` slot: worktree, branch,
    transcript, tasks, memory and resume state. One started outside ``ai`` is
    registered with ``ai adopt-session`` instead. The session must not be
    running: exit it and end its tmux session first. Every refusal is checked
    before the first write, ``--dry-run`` included. ``--finish`` repeats every
    step keyed by the old name for a slot that already moved, so a migration
    run before a step existed, or one a live process held back, completes.

    The firstmate registration ``ai c -F`` wrote, when it names OLD, and OLD's
    launch logs follow NEW too; a registration whose tmux target is live is kept,
    named, and the command exits 1.

    Every run also cleans up the old name in the other repos under the projects
    dir: a ``.worktrees/OLD`` slot is retired like ``ai retire-session`` (tips
    anchored, checkout removed) when it is clean and landed, and kept and named,
    exiting 1, when it is not; an empty ``OLD-agents`` container is removed and a
    full one named. Run with ``-r`` on a repo whose OLD slot is such a leftover
    (branch already ``wt/NEW/...``, no transcript), it does only that cleanup, so
    it works while NEW is live in its own slot elsewhere.

    Every run re-keys the Beads issues assigned to OLD to NEW in each store under the
    projects dir; ``--finish`` does so only when this host records the migration.
    """
    from .session_adopt import AdoptionError
    from .session_migrate import finish_session, migrate_session, rekey_beads

    if engine is not None:
        if any(
            (
                new,
                finish,
                accept_kept_hold,
                beads_only,
                status,
                remote,
                sweep,
                to_names,
                max_length is not None,
                over_limit,
            )
        ):
            raise click.UsageError("--engine takes SELECTOR, --repo, --to-name and optional --source")
        _adopt_unmanaged(Tag.MIGRATE, engine, old, repo, to_name, source, dry_run, yes)
        return
    if source is not None:
        raise click.UsageError("--source requires --engine")
    if accept_kept_hold and (not finish or beads_only or status or remote or sweep or to_names or over_limit):
        raise click.UsageError("--accept-kept-hold requires --finish for one migration")
    if remote or status:
        # Exit 2, not the CLI's usage exit 1, which --status already means "a pair is partial".
        others = (repo, dry_run, yes, finish, beads_only, to_name is not None, to_names, max_length, over_limit)
        if not status or any(other not in (None, False) for other in others):
            _out.error(Tag.MIGRATE, "migrate", "-s/--status takes NAME, -a/--all and -R/--remote only")
            sys.exit(2)
        names = [name for name in (old, new) if name]
        sys.exit(_remote_migration_status(names, every=sweep) if remote else _migration_status(names, every=sweep))
    if finish and sweep and not to_names:
        others = (old, new, repo, beads_only, to_name is not None, max_length, over_limit)
        if any(other not in (None, False, "") for other in others):
            _out.error(Tag.MIGRATE, "migrate", "-f/--finish -a/--all takes -n/--dry-run and -y/--yes only")
            sys.exit(2)
        sys.exit(_finish_all_recorded(dry_run=dry_run, yes=yes))
    if finish and not (sweep or to_names or over_limit) and (old or to_name):
        if to_name and new:
            raise click.UsageError("--finish takes OLD and NEW, or one of them, or -t/--to-name NAME")
        old, new, repo = _resolve_finish(old, new, to_name, repo)
        to_name = None
    repo_root = (repo or _session.detect_repo_root() or Path.cwd()).resolve()
    if sweep or to_names or over_limit:
        if not (sweep and to_names):
            raise click.UsageError("-a/--all and -T/--to-names go together")
        _require_current_installed_build(dry_run=dry_run or not yes)
        sys.exit(
            _migrate_all_to_names(
                repo_root, write=yes and not dry_run, dry_run=dry_run, max_length=max_length, over_limit=over_limit
            )
        )
    if to_name is not None:
        if not old or new:
            raise click.UsageError("--to-name takes OLD and no NEW: `ai migrate-session OLD --to-name [NAME]`")
        _require_current_installed_build(dry_run=dry_run)
        sys.exit(_migrate_one_to_name(repo_root, old, to_name or None, max_length=max_length, dry_run=dry_run, yes=yes))
    if not old or not new:
        raise click.UsageError("OLD and NEW are both required, or use --to-name or --all --to-names")
    relabel = None if (finish or beads_only or accept_kept_hold) else _own_name_relabel(repo_root, old, new)
    if relabel is not None:
        _require_current_installed_build(dry_run=dry_run)
        name, label = relabel
        sys.exit(_migrate_one_to_name(repo_root, old, name, max_length=None, dry_run=dry_run, yes=yes, label=label))
    if not beads_only and not accept_kept_hold:
        _require_current_installed_build(dry_run=dry_run)

    def _run(preview: bool):
        if beads_only:
            return rekey_beads(repo_root, old, new, dry_run=preview, progress=_migrate_progress)
        run = finish_session if finish else migrate_session
        return run(
            repo_root,
            old,
            new,
            dry_run=preview,
            regenerate_script=_engine_command._engine_script_from_meta,
            progress=_migrate_progress,
            **({"accept_kept_hold": accept_kept_hold} if accept_kept_hold else {}),
        )

    try:
        result = _run(True)
        if accept_kept_hold and not result.no_op:
            _require_current_installed_build(dry_run=dry_run, accepting_hold=True)
        if not dry_run and not result.no_op:
            # A live session refuses the writing run, so there is nothing to confirm, unless the
            # finish defers only NEW's own files and writes the rest.
            if not yes and (not result.live or result.deferred):
                _print_migration(result)
                if not _out.confirm(Tag.MIGRATE, "migrate", f"Migrate {old} to {new}?"):
                    _out.emit(Tag.MIGRATE, "migrate", "Aborted.", err=True)
                    sys.exit(1)
            result = _run(False)
    except (AdoptionError, RuntimeError) as exc:
        _out.error(Tag.MIGRATE, "migrate", f"{exc}")
        _print_migration_refusal(str(exc))
        sys.exit(2)

    _print_migration(result)
    sys.exit(1 if result.failed or result.references_left else 0)


def _print_retirement(result) -> None:
    """What a ``retire-session`` run removed (or would), what it preserved and what it left."""
    verb = "would retire" if result.dry_run else "retired"
    _out.emit(Tag.RETIRE, "retire", f"{result.name}: {verb} {result.worktree}")
    checked_out = result.branch or "detached HEAD"
    removal = (
        "git worktree remove --force --force (interrupted checkout: locked `initializing`, only HEAD's bytes on disk)"
        if result.dead_checkout
        else "git worktree remove"
    )
    _out.emit(Tag.RETIRE, "retire", f"  checkout: {result.worktree} ({checked_out} at {result.head}) -- {removal}")
    for anchor in result.anchors:
        state = "already in place" if anchor.exists else "write"
        _out.emit(
            Tag.RETIRE, "retire", f"  anchor: {anchor.ref} -> {anchor.tip} ({state}); branch {anchor.branch} stays"
        )
    if result.registry_entries:
        _out.emit(
            Tag.RETIRE,
            "retire",
            f"  canonical registry: drop {result.registry_entries} entry(ies) for {result.worktree}",
        )
    if result.session_rows:
        _out.emit(Tag.RETIRE, "retire", f"  session registry: drop {result.session_rows} row(s) for {result.name}")
    _out.emit(Tag.RETIRE, "retire", f"  ledger: append to {result.ledger}")
    if result.project_dir is not None:
        _out.emit(Tag.RETIRE, "retire", f"  Claude Code project dir left in place: {result.project_dir}")
    for warning in result.warnings:
        _out.emit(Tag.RETIRE, "retire", f"  warning: {warning}", err=True)


@_cli_group.command(
    "retire-session",
    help=(
        "Retire a dead session's worktree (its home slot `.worktrees/NAME`, or a probe's): anchor its "
        "branch tips, then remove the checkout and its registry entry.\n\n"
        "\b\nTo rename a slot instead, use `ai migrate-session`."
    ),
)
@click.argument("name")
@click.option(
    "-r",
    "--repo",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Repo root that owns .worktrees/ (default: detected from the current directory)",
)
@click.option("-n", "--dry-run", is_flag=True, help="Print what would be removed and preserved without writing")
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation prompt")
def cmd_retire_session(name, repo, dry_run, yes):
    """Retire session NAME's worktree, losing no commit.

    The worktree is the one NAME's run-state record names (a probe's lives outside the
    repository), else the slot ``.worktrees/NAME``.

    Refused, before anything is written and with ``--dry-run`` too, while the
    session is running (a Claude Code process, its tmux session or a fresh
    heartbeat), while the checkout has uncommitted or untracked work, or while
    its checked-out commit is in neither its upstream nor ``origin/main``. The
    branch tips are anchored under ``refs/preserved/retire-session/`` and the
    branches kept; the Claude Code project directory is left in place. A locked
    checkout is removed only when it proves to be an interrupted, never-started
    ``git worktree add`` (locked ``initializing``, quiet, unused, and holding only
    HEAD's bytes or cut-off prefixes of them).
    """
    from .session_adopt import AdoptionError
    from .session_retire import retire_session

    repo_root = (repo or _session.detect_repo_root() or Path.cwd()).resolve()
    try:
        result = retire_session(repo_root, name, dry_run=True)
        if not dry_run:
            if not yes:
                _print_retirement(result)
                if not _out.confirm(Tag.RETIRE, "retire", f"Retire {name}?"):
                    _out.emit(Tag.RETIRE, "retire", "Aborted.", err=True)
                    sys.exit(1)
            result = retire_session(repo_root, name, dry_run=False)
    except (AdoptionError, RuntimeError) as exc:
        _out.error(Tag.RETIRE, "retire", f"{exc}")
        sys.exit(1)

    _print_retirement(result)
    if not dry_run:
        from .name_commands import reconcile_title

        _out.emit(Tag.RETIRE, "retire", f"  {reconcile_title(name)}")
    sys.exit(1 if result.warnings else 0)


def _print_deletion(report) -> None:
    """Each step of a ``delete-session`` run, what it kept, where it archived, and where it stopped."""
    where = f"owning host {report.owning_host}: " if report.remote else ""
    verb = "plan" if report.dry_run else "delete"
    _out.emit(Tag.DELETE, "delete", f"{where}{report.name}: {verb}")
    for step in report.steps:
        detail = f"skipped: {step.detail}" if step.status == "skipped" else step.detail
        _out.emit(Tag.DELETE, "delete", f"  {step.step}: {detail}")
    for kept in report.kept:
        _out.emit(Tag.DELETE, "delete", f"  kept: {kept}")
    if report.archive:
        _out.emit(Tag.DELETE, "delete", f"  archive: {report.archive}")
    for command in report.restore:
        _out.emit(Tag.DELETE, "delete", f"  restore: {command}")
    for warning in report.warnings:
        _out.warning(Tag.DELETE, "delete", warning)
    if report.refused:
        step, message = report.refused.get("step"), report.refused.get("message")
        _out.error(Tag.DELETE, "delete", f"{step}: refused: {message}")
        done = [s.step for s in report.steps if s.status == "done"]
        _out.emit(Tag.DELETE, "delete", f"stopped at {step}; done: {', '.join(done) or 'none'}", err=True)


@_cli_group.command(
    "delete-session",
    help=(
        "Delete every artifact of a session and free its name: stop it, retire its worktree, delete its "
        "merged branches, archive then remove its transcript, and release its name.\n\n"
        "Each step keeps its own refusal, and the first refusal stops the chain; a re-run continues from the "
        "first step not yet done. Run on another host, a recorded remote mirror routes it to the owning host."
    ),
)
@click.argument("name")
@click.option(
    "-r",
    "--repo",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Repo root that owns the session's worktree (default: the name row's repository, else the current one)",
)
@click.option("-n", "--dry-run", is_flag=True, help="Print every artifact, the step that removes it and what is kept")
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation prompt")
@click.option(
    "-t", "--timeout", default=5.0, type=click.FloatRange(min=0), show_default=True, help="Seconds per teardown wait"
)
@click.option(
    "--receipt", is_flag=True, hidden=True, help="Print the result as one JSON receipt, for a routed deletion"
)
def cmd_delete_session(name, repo, dry_run, yes, timeout, receipt):
    """Delete session NAME's processes, worktree, merged branches, transcript and name row.

    Branch tips are anchored by ``retire-session`` first, and the transcript is copied into
    ``<state>/session-deletions/`` and read back before it is removed; the archive path is
    printed with a restore command. An unmerged branch is kept and named.
    """
    import math

    from .session_delete import delete_session

    if not math.isfinite(timeout):
        raise click.BadParameter("must be finite", param_hint="--timeout")
    if receipt:
        report = delete_session(name, repo=repo, dry_run=dry_run, timeout=timeout, local=True)
        _out.raw(Untagged.JSON, json.dumps(report.receipt(), sort_keys=True))
        sys.exit(report.exit_code)
    if dry_run or not yes:
        plan = delete_session(name, repo=repo, dry_run=True, timeout=timeout)
        _print_deletion(plan)
        if dry_run or plan.refused:
            sys.exit(plan.exit_code)
        if not _out.confirm(Tag.DELETE, "delete", f"Delete {name} and every artifact above?"):
            _out.emit(Tag.DELETE, "delete", "Aborted.", err=True)
            sys.exit(1)
    report = delete_session(name, repo=repo, dry_run=False, timeout=timeout)
    _print_deletion(report)
    sys.exit(report.exit_code)


def _print_audit(report, ready, skipped, out=None) -> None:
    """Print the survey: collisions first, then every session, then the triage."""
    stream = out
    _out.emit(
        Tag.AUDIT,
        "audit",
        f"Scanned {report.scanned_transcripts} transcripts in {report.scanned_project_dirs} project "
        f"directories — {len(report.sessions)} titled session(s) across {len(report.repos)} repo(s).",
        file=stream,
    )

    if report.collisions:
        _out.emit(
            Tag.AUDIT, "audit", f"\nTitle collisions ({len(report.collisions)}) — a human must choose:", file=stream
        )
        for title, group in report.collisions.items():
            _out.emit(Tag.AUDIT, "audit", f"  {title!r} claimed by {len(group)} transcripts:", file=stream)
            for record in group:
                _out.emit(
                    Tag.AUDIT,
                    "audit",
                    f"    {record.transcript} ({record.lines} lines, cwd={record.cwd or '<unrecorded>'})",
                    file=stream,
                )

    if report.sessions:
        _out.emit(Tag.AUDIT, "audit", "\nSessions:", file=stream)
        for record in report.sessions:
            _out.emit(Tag.AUDIT, "audit", f"  {record.describe()}", file=stream)

    bound = [record for record in report.sessions if record.binding is not None]
    if bound:
        _out.emit(Tag.AUDIT, "audit", f"\nWorktree bindings ({len(bound)}):", file=stream)
        for record in bound:
            state = "LIVE, left alone" if record.binding.live else "stale, clear with -b/--clear-stale-bindings"
            _out.emit(
                Tag.AUDIT,
                "audit",
                f"  {record.title}: worktree={record.binding.worktree_path} "
                f"returns-to={record.binding.original_cwd or '<unrecorded>'} [{state}]",
                file=stream,
            )

    if ready:
        _out.emit(Tag.AUDIT, "audit", f"\nAdoptable ({len(ready)}):", file=stream)
        for record in ready:
            _out.emit(Tag.AUDIT, "audit", f"  {record.title} -> {record.slot}", file=stream)
    if skipped:
        _out.emit(Tag.AUDIT, "audit", f"\nSkipped ({len(skipped)}):", file=stream)
        for record, reason in skipped:
            _out.emit(Tag.AUDIT, "audit", f"  {record.title}: {reason}", file=stream)


@_cli_group.command(
    "audit-sessions",
    help="Survey titled Claude Code sessions fleet-wide and report which `ai c <n>` cannot resume",
)
@click.option(
    "-r",
    "--repo",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Report only sessions owned by this repo root (default: every repo found)",
)
@click.option("-t", "--title", default="", help="Report only the session with this exact title")
@click.option("-a", "--adopt", "run_adopt", is_flag=True, help="Adopt every session that is safe to adopt")
@click.option("-n", "--dry-run", is_flag=True, help="With -a: show what would be adopted without writing anything")
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation prompt (never covers a title collision)")
@click.option(
    "-N",
    "--naming",
    "naming_audit",
    is_flag=True,
    help="Read-only naming census across slots, registry and launch artifacts",
)
@click.option(
    "-b",
    "--clear-stale-bindings",
    "clear_bindings",
    is_flag=True,
    help="Clear stale worktree bindings in place, without adopting (live bindings are left alone)",
)
def cmd_audit_sessions(repo, title, run_adopt, dry_run, yes, naming_audit=False, clear_bindings=False):
    """Survey every titled CC session, then optionally drive their adoption.

    The survey scans outward from ``~/.claude/projects/`` rather than inward from
    a list of repos, so a session that ran in an agent worktree under
    ``<repo>/.claude/worktrees/<id>`` is found and attributed without anyone
    supplying its path. Adoption itself is delegated to ``ai adopt-session``'s
    module, so the duplicate-title and live-session gates apply unchanged.
    """
    if naming_audit:
        if run_adopt:
            raise click.UsageError("--naming is read-only and cannot be combined with --adopt")
        from .session_audit import audit_naming

        findings = audit_naming(repos=[repo.resolve()] if repo else None)
        if title:
            findings = [finding for finding in findings if finding.name == title]
        for finding in findings:
            _out.emit(Tag.AUDIT, "audit", f"{finding.rule}: {finding.name}: {finding.artifact}: {finding.detail}")
        _out.emit(Tag.AUDIT, "audit", f"Naming audit: {len(findings)} violation(s); read-only local snapshot.")
        sys.exit(1 if findings else 0)

    if clear_bindings:
        if run_adopt or naming_audit or dry_run:
            raise click.UsageError(
                "--clear-stale-bindings cannot be combined with --adopt, --naming or --dry-run; "
                "the survey without it is the preview"
            )
        from .session_audit import clear_stale_bindings, survey

        repairs = clear_stale_bindings(survey(repo=repo, title=title or None))
        cleared = sum(repair.cleared for repair in repairs)
        for repair in repairs:
            if repair.refused:
                _out.emit(Tag.AUDIT, "audit", f"Left {repair.transcript}: {repair.refused}")
            elif repair.cleared and repair.binding is not None:
                _out.emit(
                    Tag.AUDIT,
                    "audit",
                    f"Cleared {repair.cleared} worktree-state record(s) in {repair.transcript} "
                    f"(was bound to {repair.binding.worktree_path})",
                )
        repaired = sum(1 for repair in repairs if repair.cleared)
        _out.emit(
            Tag.AUDIT,
            "audit",
            f"Worktree bindings: {cleared} record(s) cleared in {repaired} session(s), "
            f"{len(repairs) - repaired} left unchanged.",
        )
        sys.exit(1 if any(repair.failed for repair in repairs) else 0)

    from .session_adopt import AdoptionError, TitleCollision
    from .session_audit import adopt_ready, survey, triage

    report = survey(repo=repo, title=title or None)
    ready, skipped = triage(report)

    if not report.sessions:
        scope = " matching the filters" if (repo or title) else ""
        _out.emit(Tag.AUDIT, "audit", f"No titled sessions found{scope} — nothing to audit.")
        sys.exit(0)

    if not run_adopt:
        _print_audit(report, ready, skipped)
        sys.exit(0)

    _print_audit(report, ready, skipped)
    if not ready:
        _out.emit(Tag.AUDIT, "audit", "\nNothing safe to adopt.")
        sys.exit(1 if skipped else 0)

    if not dry_run and not yes and not _out.confirm(Tag.ADOPT, "adopt", f"Adopt {len(ready)} session(s)?"):
        _out.emit(Tag.AUDIT, "adopt", "Aborted.", err=True)
        sys.exit(1)

    outcomes, _ = adopt_ready(report, dry_run=dry_run)
    failures = 0
    for record, outcome in outcomes:
        if isinstance(outcome, TitleCollision):
            failures += 1
            _print_collision(outcome)
            _out.emit(Tag.AUDIT, "adopt", f"Paused on {record.title} — continuing with the rest.", err=True)
        elif isinstance(outcome, AdoptionError):
            failures += 1
            _out.emit(Tag.AUDIT, "adopt", f"Skipped {record.title}: {outcome}", err=True)
        else:
            _print_adoption(outcome)
    _out.emit(Tag.AUDIT, "adopt", f"\n{len(outcomes) - failures} adopted, {failures + len(skipped)} skipped.")
    sys.exit(1 if (failures or skipped) else 0)


# --- tunnel group ---


@_cli_group.group("tunnel", help="autossh SSH tunnels to the remote server")
def cmd_tunnel_group():
    pass


@cmd_tunnel_group.command("start", help="Start an SSH tunnel")
@click.argument("local_port", type=int)
@click.argument("remote_port", type=int, required=False, default=None)
@click.option("-L", "--forward", is_flag=True, help="Create a forward tunnel (default: reverse)")
def cmd_tunnel_start(local_port, remote_port, forward):
    config = _config.load_config()
    if remote_port is None:
        remote_port = local_port
    _tunnel._cmd_tunnel_start(local_port, remote_port, forward=forward, config=config)
    sys.exit(0)


@cmd_tunnel_group.command("stop", help="Stop an SSH tunnel")
@click.argument("port", type=int)
def cmd_tunnel_stop(port):
    _tunnel._cmd_tunnel_stop(port)
    sys.exit(0)


@cmd_tunnel_group.command("status", help="Show running SSH tunnels")
def cmd_tunnel_status():
    _tunnel._cmd_tunnel_status()
    sys.exit(0)


# --- cdp group ---


@_cli_group.group("cdp", help="Chrome DevTools Protocol browser management")
def cmd_cdp_group():
    pass


@cmd_cdp_group.command("start", help="Launch Chrome with a CDP port")
@click.option("-p", "--port", type=int, default=None, help="CDP port (default: [cdp].port in config)")
@click.option("-I", "--no-incognito", is_flag=True, help="Use a normal (persistent) profile")
@click.option("-t", "--tunnel", is_flag=True, help="Start an SSH tunnel alongside Chrome")
@click.option("-L", "--forward", is_flag=True, help="Use forward tunnel (default: reverse)")
def cmd_cdp_start(port, no_incognito, tunnel, forward):
    config = _config.load_config()
    _default_port = config.get("cdp", {}).get("port", 9222)
    if port is None:
        port = _default_port
    _tunnel._cmd_cdp_start(port, not no_incognito, config, tunnel=tunnel, forward=forward)
    sys.exit(0)


@cmd_cdp_group.command("stop", help="Stop a CDP-launched Chrome instance")
@click.option("-p", "--port", type=int, default=None, help="CDP port")
@click.option("-t", "--tunnel", is_flag=True, help="Also stop the SSH tunnel for this port")
def cmd_cdp_stop(port, tunnel):
    config = _config.load_config()
    _default_port = config.get("cdp", {}).get("port", 9222)
    if port is None:
        port = _default_port
    _tunnel._cmd_cdp_stop(port, tunnel=tunnel)
    sys.exit(0)


@cmd_cdp_group.command("status", help="Show CDP Chrome status")
def cmd_cdp_status():
    _tunnel._cmd_cdp_status()
    sys.exit(0)


# --- watch-vpn / ps / sync / reconnect / update / deploy / attach / ls ---


@_cli_group.command("watch-vpn", help="Run the VPN watch daemon")
def cmd_watch_vpn():
    from .vpn_watch import run_vpn_watch

    run_vpn_watch(_config.load_config())
    sys.exit(0)


def _ps_options(func):
    func = click.option(
        "-r", "--refresh", is_flag=True, help="Re-check the remote host over SSH instead of using the cached result"
    )(func)
    return click.option(
        "-f", "--force", is_flag=True, help="With clean: also kill suspect processes, and do not prompt"
    )(func)


def _run_ps(action: list[str], force: bool, refresh: bool) -> None:
    from .process_hygiene import cmd_ps as _cmd_ps

    args = [*action, *(["--force"] if force else []), *(["--refresh"] if refresh else [])]
    sys.exit(_cmd_ps(args, _config.load_config()))


@_cli_group.group(
    "ps",
    invoke_without_command=True,
    help="Process hygiene — show/kill stale ai-cli processes. With no command, list every managed "
    "process on this machine and the configured remote host, with its orphan score.",
)
@_ps_options
@click.pass_context
def cmd_ps(ctx, force, refresh):
    if ctx.invoked_subcommand is None:
        _run_ps([], force, refresh)
    if force or refresh:
        raise click.UsageError(f"put -f/--force and -r/--refresh after the command: ai ps {ctx.invoked_subcommand} -f")


@cmd_ps.command(
    "clean",
    help="Kill orphaned processes after a confirmation prompt; suspect ones only with -f/--force",
)
@_ps_options
def cmd_ps_clean(force, refresh):
    _run_ps(["clean"], force, refresh)


@cmd_ps.command(
    "cron",
    help="Non-destructive maintenance: remove stale transport files and refresh the remote cache. "
    "Never kills a process.",
)
@_ps_options
def cmd_ps_cron(force, refresh):
    _run_ps(["cron"], force, refresh)


@_cli_group.group("sync", help="Sync CC session data (JSONL + memory files) across machines")
def cmd_sync():
    pass


def _sync_flags(**flags: bool) -> list[str]:
    return [f"--{name.replace('_', '-')}" for name, given in flags.items() if given]


def _memories_only_option(func):
    return click.option("-m", "--memories-only", is_flag=True, help="Sync memory files only, not session transcripts")(
        func
    )


def _dry_run_option(func):
    return click.option("-n", "--dry-run", is_flag=True, help="Report what would change without writing anything")(func)


def _verbose_option(func):
    return click.option("-v", "--verbose", is_flag=True, help="Print each file as it is processed")(func)


def _force_option(func):
    return click.option("-f", "--force", is_flag=True, help="Overwrite the other side's changes instead of stopping")(
        func
    )


@cmd_sync.command(
    "push",
    help="Push local CC data to the staging repo and server. Exits 2 when conflicts were preserved.",
)
@_memories_only_option
@_dry_run_option
@_verbose_option
@_force_option
def cmd_sync_push(memories_only, dry_run, verbose, force):
    from .sync import sync_push

    sys.exit(sync_push(_sync_flags(memories_only=memories_only, dry_run=dry_run, verbose=verbose, force=force)))


@cmd_sync.command(
    "pull",
    help="Pull from the staging repo and apply it to the local CC projects dir. Exits 2 when conflicts were preserved.",
)
@_memories_only_option
@_dry_run_option
@_verbose_option
@_force_option
@click.option(
    "-p", "--prefer-remote", is_flag=True, help="When a memory file differs on both sides, apply the remote copy"
)
def cmd_sync_pull(memories_only, dry_run, verbose, force, prefer_remote):
    from .sync import sync_pull

    flags = _sync_flags(
        memories_only=memories_only, dry_run=dry_run, verbose=verbose, force=force, prefer_remote=prefer_remote
    )
    sys.exit(sync_pull(flags))


@cmd_sync.command("conflicts", help="List unresolved conflict files and recent conflict log entries")
def cmd_sync_conflicts():
    from .sync import sync_conflicts

    sys.exit(sync_conflicts([]))


@cmd_sync.command(
    "resolve",
    help="Resolve accumulated conflict files: delete transcript conflict backups and merge memory "
    "conflicts. Exits 1 when a memory file could not be merged automatically.",
)
@_dry_run_option
@_verbose_option
def cmd_sync_resolve(dry_run, verbose):
    from .sync import sync_resolve

    sys.exit(sync_resolve(_sync_flags(dry_run=dry_run, verbose=verbose)))


@cmd_sync.command(
    "watch",
    help="Listen for pull requests from other machines and run `ai sync pull --force` on each. "
    "Exits 2 when a watcher is already running.",
)
@click.option(
    "-a",
    "--auto",
    is_flag=True,
    help="Started by a session launch: exit quietly when [sync] auto_watch is off for this machine",
)
@_verbose_option
def cmd_sync_watch(auto, verbose):
    from .sync import sync_watch

    sys.exit(sync_watch(_sync_flags(auto=auto, verbose=verbose)))


@cmd_sync.command("cleanup", help="Remove stale transcript copies and orphan lock dirs from worktree CC dirs")
@_dry_run_option
@_verbose_option
def cmd_sync_cleanup(dry_run, verbose):
    from .sync import _cc_projects_dir, clean_worktree_cc_dirs, get_local_prefix

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(
        _cc_projects_dir(),
        get_local_prefix(),
        dry_run=dry_run,
        verbose=verbose,
    )
    verb = "Would remove" if dry_run else "Removed"
    _out.emit(Tag.SYNC, "cleanup", f"{verb}: {removed_jsonl} stale JSONL copies, {removed_lock} orphan lock dirs")
    sys.exit(0)


@cmd_sync.command(
    "repair-worktree",
    help="Copy every conversation from a project's main CC dir into a worktree's CC dir, so the "
    "worktree session can resume them. Example: ai sync repair-worktree myproject wt-1",
)
@click.argument("project")
@click.argument("worktree")
@_dry_run_option
@_verbose_option
def cmd_sync_repair_worktree(project, worktree, dry_run, verbose):
    from .sync import _cc_projects_dir, get_local_prefix, repair_worktree_cc_dir

    copied = repair_worktree_cc_dir(
        project_name=project,
        wt_name=worktree,
        cc_projects_dir=_cc_projects_dir(),
        local_prefix=get_local_prefix(),
        dry_run=dry_run,
        verbose=verbose,
    )
    sys.exit(0 if copied >= 0 else 1)


@_cli_group.group("ws", help="Workspace-wide operations across all repos")
def cmd_ws_group():
    pass


@cmd_ws_group.command("pull", help="Pull/rebase all repos and worktrees in a VS Code workspace file")
@click.option("--workspace", "-w", "workspace_path", default=None, help="Path to .code-workspace file")
@click.option("--remote", "-r", "use_remote", is_flag=True, default=False, help="Use remote workspace file")
@click.option("--dry-run", "-d", is_flag=True, default=False, help="Print plan without touching git")
@click.option("--verbose", "-v", is_flag=True, default=False, help="Show full git output per repo/worktree")
def cmd_ws_pull(workspace_path, use_remote, dry_run, verbose):
    from pathlib import Path

    from .workspace import ws_pull

    cfg = _config.load_config().get("workspace", {})

    if workspace_path:
        ws_path = Path(workspace_path).expanduser().resolve()
    elif use_remote:
        remote = cfg.get("remote_path", "")
        if not remote:
            _out.error(
                Tag.WORKSPACE,
                "pull",
                "[workspace] remote_path not configured in config.toml. Set it or use --workspace PATH.",
            )
            sys.exit(1)
        ws_path = Path(remote).expanduser().resolve()
    else:
        local = cfg.get("local_path", "")
        if not local:
            _out.error(
                Tag.WORKSPACE,
                "pull",
                "[workspace] local_path not configured in config.toml. Set it or use --workspace PATH.",
            )
            sys.exit(1)
        ws_path = Path(local).expanduser().resolve()

    sys.exit(ws_pull(ws_path, dry_run=dry_run, verbose=verbose))


@_cli_group.command("reconnect", help="Print reconnect commands for remote tmux sessions")
@click.argument("sessions", nargs=-1)
def cmd_reconnect(sessions):
    config = _config.load_config()
    requested = [int(x) for x in sessions if x.isdigit()] if sessions else None
    _do_reconnect(requested, config)


@_cli_group.command(
    "list-machines",
    help="List configured and SSH-discovered remote machines grouped with their aliases",
)
@click.option("-j", "--json", "as_json", is_flag=True, help="Print machines as JSON")
def cmd_list_machines(as_json):
    """Show configured and SSH-discovered remote machines grouped with their aliases."""
    _remote_machines.run_list_machines(_config.load_config(read_only=True), as_json=as_json)


@_cli_group.command("ssh", help="Open an interactive SSH shell on ALIAS, or the configured default when omitted")
@click.argument("alias", required=False, default="", metavar="[ALIAS]")
def cmd_ssh(alias):
    """Connect to ALIAS, or the configured default remote machine."""
    config = _config.load_config()
    try:
        _, remote_cfg, _, _ = _remote_machines.resolve_or_pick_remote_machine(
            config,
            alias,
            interactive=_config._can_prompt(),
        )
    except _remote_machines.RemoteMachineCancelledError as exc:
        _out.error(Tag.REMOTE, "connect", str(exc))
        sys.exit(130)
    except _config.RemoteMachineError as exc:
        _out.error(Tag.REMOTE, "connect", str(exc))
        sys.exit(1)

    host = remote_cfg.get("host", "")
    if not host:
        _out.error(Tag.REMOTE, "connect", "[remote] host not set in ~/.config/ai-cli-utils/config.toml")
        sys.exit(1)
    user = remote_cfg.get("user", "ubuntu")
    port = str(remote_cfg.get("port", 22))
    ssh_args = ["ssh", "-p", port]
    if id_file := remote_cfg.get("identity_file", ""):
        ssh_args += ["-i", str(Path(id_file).expanduser())]
    ssh_args.append(f"{user}@{host}")
    if shutil.which("ssh") is None:
        _out.error(Tag.REMOTE, "connect", _remote_launch._missing_ssh_message("ssh"))
        sys.exit(127)
    _terminal._exec_handoff("ssh", ssh_args)


@_cli_group.command("update", help="Update ai-cli-utils from the source tree (git pull + uv tool install)")
@click.option(
    "-f",
    "--force",
    is_flag=True,
    help="Reinstall with uv's --reinstall: bypass its cache and reinstall every dependency, repairing them",
)
@click.option("-q", "--quiet", is_flag=True, help="Capture git/uv output; report one line naming the new version")
@click.option("-v", "--verbose", is_flag=True, help="Show the full git/uv transcript even when --quiet is passed")
@click.option(
    "--package-only",
    is_flag=True,
    hidden=True,
    help="Internal: the launch-time update; reinstall this package alone, not its dependencies",
)
def cmd_update(force, quiet, verbose, package_only):
    config = _config.load_config()
    _do_update_or_deploy(force_reinstall=force, config=config, quiet=quiet and not verbose, package_only=package_only)


@_cli_group.command("deploy", help="Alias for update (historical)")
@click.option(
    "-f",
    "--force",
    is_flag=True,
    help="Reinstall with uv's --reinstall: bypass its cache and reinstall every dependency, repairing them",
)
@click.option("-q", "--quiet", is_flag=True, help="Capture git/uv output; report one line naming the new version")
@click.option("-v", "--verbose", is_flag=True, help="Show the full git/uv transcript even when --quiet is passed")
@click.option(
    "--package-only",
    is_flag=True,
    hidden=True,
    help="Internal: the launch-time update; reinstall this package alone, not its dependencies",
)
def cmd_deploy(force, quiet, verbose, package_only):
    config = _config.load_config()
    _do_update_or_deploy(force_reinstall=force, config=config, quiet=quiet and not verbose, package_only=package_only)


@_cli_group.command(
    "backfill-trust",
    help="Register Claude Code workspace trust for every repo under a root "
    "(fixes 'workspace has not been trusted' permission drops, GH #72896)",
)
@click.option(
    "--root",
    "-r",
    default=None,
    help="Root to scan for git repos (default: the configured [project] projects_dir)",
)
def cmd_backfill_trust(root):
    from .trust import backfill_projects_trust

    # Resolved at invocation rather than declared as the literal "~/projects": a click
    # default is evaluated at import time and cannot read configuration, so a machine whose
    # projects live elsewhere silently backfilled nothing.
    added = backfill_projects_trust(Path(root).expanduser() if root else _get_projects_dir())
    if added:
        _out.emit(Tag.TRUST, "register", f"Registered workspace trust for {len(added)} workspace(s) in ~/.claude.json:")
        for key in added:
            _out.emit(Tag.TRUST, "register", f"  + {key}")
    else:
        _out.emit(Tag.TRUST, "register", "All workspaces under the root are already trusted — nothing to change.")


@_cli_group.command("attach", help="Attach to a tmux session by name")
@click.argument("session_name")
def cmd_attach(session_name):
    _do_attach(session_name)


@_cli_group.command("ls", help="List tmux sessions (fzf picker when available)")
@click.option("-a", "--all", "show_all", is_flag=True, help="Show all tmux sessions (not just ai-cli ones)")
def cmd_ls(show_all):
    _do_ls(show_all)


# --- Public entry points ---


def _windows_expand_args(argv: "list[str]") -> bool:
    """Whether Click may expand ``~`` and globs in ``argv`` on Windows (it never does elsewhere).

    Off for the session-launch commands only. Their arguments are a session name, a project,
    engine passthrough text and the chief's ``-H/--fm-home``; with ``-R`` that home belongs
    to the REMOTE machine, so it must reach the remote ``ai`` exactly as typed -- a Windows
    launcher expanding ``~/chief`` to ``C:\\Users\\me/chief`` before forwarding it to a Linux
    host is a wrong path. A local chief launch still expands it, in ``resolve_chief_home``.
    Every other command keeps Click's expansion, which its ``click.Path`` arguments rely on.
    """
    command = next((arg for arg in argv if not arg.startswith("-")), "")
    session_commands = {name for name, cmd in _cli_group.commands.items() if cmd.context_settings == SESSION_CONTEXT}
    if not command or command in _cli_group.commands:
        return command not in session_commands
    return True


def cli() -> None:
    """Top-level CLI entry point.

    Handles the ``ai internal`` machine-to-machine fast path directly (sub-
    millisecond startup for bash-hook callers) and delegates everything else
    to the Click command group. Click usage errors exit with code 1 so the
    exit contract matches the argparse/sys.argv dispatcher it replaces.

    An ``ai_cli`` module that fails to import mid-command (the install was replaced
    under a running launch) is reported as one line with a retry hint and a nonzero
    exit, for every lazy import at once; see :mod:`ai_cli.launch_imports`.
    """
    try:
        _dispatch_cli()
    except ImportError as exc:
        message = _launch_imports.install_changed_message(exc)
        if message is None:
            raise
        _out.error(Tag.CLI, "install", message)
        sys.exit(_launch_imports.INSTALL_CHANGED_EXIT)


def _dispatch_cli() -> None:
    """Run the ``ai internal`` fast path or the Click group, mapping their failures to exit codes."""
    if len(sys.argv) > 1 and sys.argv[1] == "internal":
        try:
            _handle_internal(sys.argv[2:])
        except KeyboardInterrupt:
            # `_handle_internal` always calls sys.exit (raising SystemExit, not
            # caught here), so this only fires when Ctrl+C lands mid-startup --
            # e.g. during module import or config load. Bash callers invoke this
            # path many times per launch (session_script.py); an unhandled
            # KeyboardInterrupt here would print a raw traceback on every one of
            # them instead of exiting quietly like the Click path below already
            # does.
            sys.exit(1)
        return
    try:
        _cli_group(prog_name="ai", standalone_mode=False, windows_expand_args=_windows_expand_args(sys.argv[1:]))
    except click.exceptions.UsageError as exc:
        _out.click_failure(exc)
        sys.exit(1)
    except click.exceptions.ClickException as exc:
        _out.click_failure(exc)
        sys.exit(exc.exit_code)
    except click.exceptions.Abort:
        sys.exit(1)
    except KeyboardInterrupt:
        # standalone_mode=False means Click does not convert a raw Ctrl-C
        # (e.g. from an interactive input() prompt like registry sync) into
        # click.exceptions.Abort itself — without this handler it propagates
        # as an unhandled KeyboardInterrupt and prints a Python traceback.
        sys.exit(1)
    sys.exit(0)


def main() -> None:
    """uv-tool console-script entry. Alias for :func:`cli`."""
    cli()


if __name__ == "__main__":  # pragma: no cover
    main()
