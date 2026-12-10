"""``ai update`` and ``ai deploy``, and the session-launch auto-update.

Pulls the source checkout, reinstalls the package into the environment it runs
from, and refreshes the live session templates. The launch-time auto-update
reinstalls only when the packaged source has changed, backs off after a failed
attempt, and serializes concurrent launchers on an OS lock.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import portalocker

from . import config as _config
from . import launch_reporter as _launch_reporter
from . import output as _out
from . import tmux_binary
from .git_repair import GitProbeError, _git_env, pull_rebase_autostash, unmerged_paths
from .output import Tag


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
    from .main import _sync_stable_session_script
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
