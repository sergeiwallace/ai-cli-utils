"""Find the Claude Code (and Pi) session a launch resumes, and refuse one that is already live."""

import contextlib
import json
import re
import subprocess
import time
import uuid as uuid_module
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

from .. import background_attach as _background_attach
from .. import config as _config
from .. import output as _out
from .. import session as _session
from .. import suspended_session as _suspended_session
from .. import tmux_binary
from .. import transcript_restore as _transcript_restore
from ..cc_migrate import transcript_title as _cc_transcript_current_title
from ..output import Tag
from ..process_probe import StartTimeMatch, normalize_proc_start, probe_for
from . import terminal as _terminal


def _cc_project_dir(cwd: Path) -> Path:
    """Return the ``~/.claude/projects`` directory Claude Code uses for ``cwd``.

    Claude Code slugifies the absolute cwd by replacing every **non-alphanumeric**
    character with ``-`` (``/home/me/my_proj`` -> ``-home-me-my-proj``).  Note the
    underscore: an earlier version of this logic used a ``sed 's|[/.]|-|g'``
    equivalent that replaced only ``/`` and ``.``, which silently computed the
    wrong directory for any path containing ``_`` and made session resume miss.
    """
    return Path.home() / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))


def _cc_registered_kind(session_id: str) -> str | None:
    """Return the ``kind`` Claude Code recorded for ``session_id`` (e.g. ``"bg"``
    or ``"interactive"``), or ``None`` if no registry entry names it.

    Best-effort like :func:`_cc_session_is_live` — a missing or unreadable
    registry must not block resolution, so callers only act on a positive
    match and never treat ``None`` as meaning "not a background session".
    """
    sessions_dir = Path.home() / ".claude" / "sessions"
    if not sessions_dir.is_dir():
        return None
    try:
        for entry in sessions_dir.glob("*.json"):
            try:
                with entry.open(encoding="utf-8") as fh:
                    record = json.load(fh)
            except (OSError, json.JSONDecodeError, ValueError, TypeError, AttributeError):
                continue
            if not isinstance(record, dict):
                continue
            if record.get("sessionId") == session_id:
                kind = record.get("kind")
                return kind if isinstance(kind, str) else None
    except OSError:
        pass
    return None


def _find_cc_session_candidates_by_title(cwd: Path, title: str) -> list[Path]:
    """Return every transcript under ``cwd`` currently titled ``title``, newest first.

    Excludes any transcript whose registered session ``kind`` is ``"bg"``
    (background — e.g. a Remote Control computer-use bridge forked from an
    interactive session via ``--fork-session``).  A fork inherits its
    parent's ``customTitle`` at fork time, so without this exclusion a
    long-lived background bridge can shadow the real interactive session it
    was forked from: it keeps writing to its own transcript and can end up
    with a newer mtime than the actual interactive session, so a naive
    "newest transcript with this title" pick lands on the bridge instead
    (the root cause of ``ai c`` attaching to an unfamiliar
    transcript when a ``/remote-control`` bridge shared the session name).

    A transcript titled ``title (N)`` also matches: it is a background copy
    Claude Code numbered because the original still held the bare name. Once
    that copy is stopped it is usually the newest transcript, so it is the one
    resumed, not the stale original it forked from.
    """
    project_dir = _cc_project_dir(cwd)
    if not project_dir.is_dir():
        return []
    try:
        candidates = sorted(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    matches = []
    for path in candidates:
        if not _background_attach.is_copy_title(_cc_transcript_current_title(path), title):
            continue
        if _cc_registered_kind(path.stem) == "bg":
            continue
        matches.append(path)
    return matches


def _cc_session_id(transcript: Path) -> str:
    """Return ``transcript``'s session UUID, rejecting unexpected filenames."""
    try:
        session_id = uuid_module.UUID(transcript.stem)
    except ValueError as exc:
        raise RuntimeError(f"Matched Claude Code transcript has an invalid session UUID: {transcript}") from exc
    if str(session_id) != transcript.stem:
        raise RuntimeError(f"Matched Claude Code transcript has an invalid session UUID: {transcript}")
    return transcript.stem


def _cc_record_liveness(record: dict, proc_dir: Path | None = None) -> str:
    """Classify a session record as ``"live"``, ``"abandoned"``, ``"gone"``, or ``"unproven"``.

    Deliberately fails OPEN: a pid that cannot be verified counts as ``"unproven"``
    and does not block a launch, matching this registry's best-effort contract
    (see :func:`_cc_session_is_live`) -- a dead or unverifiable process is the same
    class of unreliability as a missing or malformed directory.  Note the
    asymmetry with the fleet's *worktree* liveness probe, which fails CLOSED
    (unreadable => live) because it guards a deletion; this one only decides
    whether a transcript may be reused, so the safe default is the opposite.  Do
    not "harmonize" the two.

    ``"abandoned"`` is the answer for a process that is *present but not running
    this session*, which pid existence alone cannot distinguish from a session
    the operator is using: exiting Claude Code does not reliably end its
    process, and one observed on a real host sat in state ``T`` (stopped) with
    ``/proc/<pid>`` fully populated after a ``SIGTERM`` that returned 0.  A
    stopped process never resumes on its own, so calling it live reserved the
    session name forever.  See :func:`_reclaim_abandoned_cc_session`.

    Every question about the process itself goes through
    :func:`ai_cli.process_probe.probe_for`, which is what makes this work off
    Linux: reading ``/proc`` here directly could answer neither the state nor the
    identity question on macOS or Windows, so no session was ever classified
    ``"abandoned"`` there and a recycled pid still blocked its name.

    The deferred import below is guarded for the same fail-open reason.  ``ai c``
    can replace this process's own installation mid-run (``ai update --force`` ->
    ``uv tool install`` rewrites ``site-packages/ai_cli``), so a lazily-imported
    module can vanish between interpreter start and this call.  A missing module
    is exactly the "cannot verify" case this function already promises to tolerate,
    so it must cost a liveness check rather than the whole command -- a
    regression where two launches died here while three siblings survived only because they
    never reached this branch.  The real defect is the mid-run reinstall, fixed
    separately in :func:`_auto_update_if_stale`; this guard keeps a future window
    from being fatal.
    """
    try:
        from ..session_adopt import _pid_is_live
    except ImportError:
        return "unproven"

    try:
        pid = int(cast(Any, record.get("pid")))
    except (TypeError, ValueError):
        return "unproven"
    if pid <= 0:
        return "unproven"
    if not _pid_is_live(pid, proc_dir):
        return "gone"
    probe = probe_for(proc_dir)
    # Checked before ``procStart``: a stopped process is abandoned whether or not
    # the record carries enough to identify it.
    if probe.is_abandoned(pid):
        return "abandoned"
    match = probe.start_time_match(pid, normalize_proc_start(record.get("procStart")))
    if match is StartTimeMatch.UNRECORDED:
        # The pid runs and nothing refutes its identity; keep the historical refusal.
        return "live"
    if match is StartTimeMatch.MATCH:
        return "live"
    # A recycled pid, or a start time this platform cannot read: the recorded process
    # may well be gone, but the record is NOT pruned -- a `procStart` in some unit
    # this code does not recognise would fail to match too, and deleting a live
    # session's record misleads every other tool that reads this registry.  Not
    # blocking the launch is enough to fix the bug.
    return "unproven"


def _prune_dead_cc_session_record(entry: Path) -> None:
    """Remove a session record whose process is provably gone.

    Claude Code does not reliably delete its own ``<pid>.json`` on kill or crash
    and nothing ages the file out, so without this every abandoned record made its
    session name unusable until a human found and deleted the file.  A losing race
    with another process, or a read-only file, must not affect the caller.
    """
    with contextlib.suppress(OSError):
        entry.unlink()


def _reclaim_abandoned_cc_session(entry: Path, record: dict) -> bool:
    """End a session process that stopped instead of exiting, and prune its record.

    What it found and what it did are always reported: silently launching a
    differently-named session is the defect this exists to fix, so silently
    reclaiming one would only move the surprise.

    The process is signalled only when the record can prove *which* process it
    is -- ``procStart`` must match the process now holding the pid.  Killing on a
    pid alone would eventually kill a stranger that inherited a recycled pid, and
    a record outliving its process is this registry's known failure mode.

    The probe is resolved with no injected ``/proc`` directory: the termination is
    real, so reading anything but the real system would only make the confirmation
    dishonest.
    """
    probe = probe_for()
    pid = int(record.get("pid", 0))
    state = probe.state(pid) or "?"
    name = str(record.get("name") or "")
    label = f"'{name}'" if name else (str(record.get("sessionId") or "")[:8] or "<unnamed>")
    identified = probe.start_time_match(pid, normalize_proc_start(record.get("procStart"))) is StartTimeMatch.MATCH
    if not identified:
        _out.emit(
            Tag.LAUNCH,
            "resume",
            f"Claude Code session {label} recorded pid {pid}, which is present but not running "
            f"(state {state}). The record cannot prove that process is this session, so it is left "
            f"alone -- the name is not treated as in use.",
            err=True,
        )
        return False
    if probe.end_process(pid, normalize_proc_start(record.get("procStart"))):
        _prune_dead_cc_session_record(entry)
        _out.emit(
            Tag.LAUNCH,
            "resume",
            f"Claude Code session {label} did not exit: pid {pid} was present in state {state}, "
            f"not gone. Ended it and everything it wrapped, pruned the stale record, and resuming "
            f"this session.",
            err=True,
        )
        return True
    _out.emit(
        Tag.LAUNCH,
        "resume",
        f"Claude Code session {label} did not exit: pid {pid} is present in state {state} and "
        f"could not be ended. Resuming the session anyway; end that process by hand with "
        f"{probe.manual_end_hint(pid)}.",
        err=True,
    )
    return False


def _settle_stopped_cc_session(entry: Path, record: dict) -> bool:
    """Resume, leave, or reclaim this session's process found stopped; return whether it is in use.

    State ``T`` covers two different things. A process stopped with
    nothing attached is abandoned, and :func:`_reclaim_abandoned_cc_session` ends it.
    A process stopped while its group still owns its terminal's foreground is a
    session the operator suspended in place -- in an ``ai c`` pane, by an accidental
    Ctrl+Z -- and ending that one throws away every agent and shell it owns. It is
    resumed and stays in use.

    The stopped reading that routed here is an earlier one, and the in-pane watchdog
    continues a suspended group on its own schedule. Deciding on that reading ended a
    process that had already been resumed, so the state is read once more and that
    one reading decides: running now means in use, unreadable means left alone, and
    only a process that is still stopped and was not suspended in place is reclaimed.
    """
    try:
        pid = int(cast(Any, record.get("pid")))
    except (TypeError, ValueError):
        return False
    probe = probe_for()
    if probe.start_time_match(pid, normalize_proc_start(record.get("procStart"))) is not StartTimeMatch.MATCH:
        # Unidentified: reclamation reports that and leaves the process alone.
        _reclaim_abandoned_cc_session(entry, record)
        return False
    state = probe.state(pid)
    if state is None:
        return False
    if state not in probe.abandoned_states:
        return True
    group = _suspended_session.resume_if_suspended_in_terminal(pid, state)
    if group is None:
        _reclaim_abandoned_cc_session(entry, record)
        return False
    name = str(record.get("name") or "")
    label = f"'{name}'" if name else (str(record.get("sessionId") or "")[:8] or "<unnamed>")
    _out.emit(
        Tag.LAUNCH,
        "resume",
        f"Claude Code session {label} was suspended (Ctrl+Z) in its own terminal, not abandoned: "
        f"resumed process group {group}. It is in use, so it was not ended.",
        err=True,
    )
    return True


def _resume_suspended_panes(session: str, *, socket: str | None = None) -> None:
    """Continue any pane of ``session`` that Ctrl+Z left stopped, before attaching to it.

    A session whose pane foreground is stopped cannot respond to anything typed into
    it, so attaching alone would hand the operator a frozen pane.
    """
    listed = subprocess.run(
        tmux_binary.argv_for_socket(socket, "list-panes", "-s", "-t", session, "-F", "#{pane_pid}"),
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        return
    pane_pids = [int(token) for token in listed.stdout.split() if token.isdigit()]
    for group in _suspended_session.resume_suspended_panes(pane_pids):
        _out.emit(
            Tag.LAUNCH, "resume", f"'{session}' was suspended (Ctrl+Z); resumed its process group {group}.", err=True
        )


def _cc_session_is_live(transcript: Path, proc_dir: Path | None = None) -> tuple[bool, int | str | None]:
    """Return whether Claude Code currently has ``transcript``'s UUID registered.

    Claude Code records each running local session in
    ``~/.claude/sessions/<pid>.json``.  The registry is best-effort: a missing,
    unreadable, or malformed directory must preserve the historical launch
    behavior rather than block a session launch.  A record only counts as live
    when its pid is still running *and* that process's start time matches the
    record's -- an abandoned record otherwise blocked its session name forever.
    Records for dead pids are pruned as the directory is walked.

    A pid that is present but *stopped* is not live either: it is reclaimed (this
    session's own record only) so the resume can proceed, because a stopped
    process never ends by itself and would otherwise hold the name for good.
    """
    sessions_dir = Path.home() / ".claude" / "sessions"
    if not sessions_dir.is_dir():
        return False, None
    live: tuple[bool, int | str | None] = (False, None)
    try:
        entries = sorted(sessions_dir.glob("*.json"))
        for entry in entries:
            try:
                with entry.open(encoding="utf-8") as fh:
                    record = json.load(fh)
            except (OSError, json.JSONDecodeError, ValueError, TypeError, AttributeError):
                continue
            if not isinstance(record, dict):
                continue
            state = _cc_record_liveness(record, proc_dir)
            if state == "gone":
                _prune_dead_cc_session_record(entry)
                continue
            this_session = record.get("sessionId") == transcript.stem
            if state == "abandoned":
                # Scoped to the session being resumed: this walk visits every
                # record, so ending someone else's abandoned process here would
                # turn each launch into a fleet-wide reaper.
                if this_session and _settle_stopped_cc_session(entry, record) and not live[0]:
                    live = (True, record.get("pid"))
                continue
            if state == "live" and this_session and not live[0]:
                live = (True, record.get("pid"))
    except OSError:
        pass
    return live


def _pick_with_archive_restore(project_dir: Path, pick: Callable[[], Path | None]) -> tuple[Path | None, set[str]]:
    """Pick from the live transcripts; restore archived ones and pick again only when that fails.

    Resuming a live session therefore runs no ``[resume_restore]`` command for the archives
    beside it, which would otherwise be restored, and archived again, on every launch. A
    restart whose recorded transcript was archived refuses on the first pick, so it is
    retried the same way. Returns the pick and the session ids restored.
    """
    try:
        matched = pick()
    except _ClaudeRestartTranscriptError:
        restored = _transcript_restore.restore_archived(project_dir)
        if not restored:
            raise
        return pick(), restored
    if matched is not None:
        return matched, set()
    restored = _transcript_restore.restore_archived(project_dir)
    return (pick() if restored else None), restored


class _LiveClaudeSessionError(RuntimeError):
    """A bare launch found a live Claude Code process it cannot reattach to."""

    def __init__(self, title: str, pid: int | str | None, transcript: Path):
        self.title = title
        self.pid = pid
        self.transcript = transcript


class _LivePiSessionError(RuntimeError):
    """A launch found a live Pi process it cannot reattach to."""

    def __init__(self, title: str, pids: list[int], workspace: Path):
        self.title = title
        self.pids = pids
        self.workspace = workspace


def _find_live_pi_tmux_session(session_id: str, ai_name: str) -> str | None:
    """Return a live tmux session matching this Pi slot (exact, local, or remote form)."""
    if not tmux_binary.which():
        return None
    live_names = _session._tmux_session_names()
    by_folded = {name.casefold(): name for name in live_names}
    candidates: list[str] = []
    seen: set[str] = set()
    for raw in (session_id, f"p-{ai_name}", f"p-r-{ai_name}"):
        resolved = by_folded.get(raw.casefold(), raw)
        key = resolved.casefold()
        if resolved and key not in seen:
            seen.add(key)
            candidates.append(resolved)
    for candidate in candidates:
        if _terminal._tmux_session_has_live_pane(candidate):
            return candidate
    return None


def _tmux_session_hosting_pids(pids: Sequence[int]) -> str | None:
    """Best-effort lookup of the tmux session hosting any of ``pids``."""
    if not pids or not tmux_binary.which():
        return None
    res = subprocess.run(
        tmux_binary.argv("list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}"),
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout:
        return None
    pane_to_session: dict[int, str] = {}
    for line in res.stdout.splitlines():
        session_name, sep, pane_pid_raw = line.partition("\t")
        if sep and session_name and pane_pid_raw.isdigit():
            pane_to_session[int(pane_pid_raw)] = session_name
    if not pane_to_session:
        return None
    try:
        import psutil
    except Exception:
        return None
    for pid in pids:
        if pid in pane_to_session:
            return pane_to_session[pid]
        try:
            for parent in psutil.Process(pid).parents():
                if parent.pid in pane_to_session:
                    return pane_to_session[parent.pid]
        except (psutil.Error, OSError, SystemError):
            continue
    return None


def _live_pi_refusal_message(title: str, pids: Sequence[int], workspace: Path, *, bare: bool) -> str:
    pid_label = "pid " + ", ".join(str(pid) for pid in pids) if pids else "unknown pid"
    hosting_tmux = _tmux_session_hosting_pids(pids)
    mode_detail = "bare mode cannot reattach" if bare else "cannot attach to a Pi process outside its tmux session"
    if hosting_tmux:
        next_step = (
            f"It is running inside tmux session '{hosting_tmux}'. "
            f"Attach with `tmux attach -t {hosting_tmux}`, or stop the existing Pi process ({pid_label}) "
            "before relaunching."
        )
    else:
        next_step = (
            f"Return to the terminal running the existing Pi process ({pid_label}), or stop it before relaunching."
        )
    return (
        f"Pi session '{title}' is already running ({pid_label}) in {workspace}; {mode_detail}.\n"
        f"Launch aborted to avoid starting a duplicate Pi process. {next_step}"
    )


def _find_lone_mismatched_cc_session(cwd: Path, title: str) -> "Path | None":
    """Return ``cwd``'s one eligible transcript when no candidate matches ``title``.

    Scoped deliberately narrow: only returns a candidate when exactly one
    non-background transcript exists for ``cwd`` and its current title differs
    from ``title`` (an exact match is already handled by
    :func:`_find_cc_session_candidates_by_title`). Two or more eligible
    transcripts is the ambiguous case that warning already covers, so this
    returns ``None`` rather than guessing among them.
    """
    project_dir = _cc_project_dir(cwd)
    if not project_dir.is_dir():
        return None
    try:
        transcripts = list(project_dir.glob("*.jsonl"))
    except OSError:
        return None
    eligible = [path for path in transcripts if _cc_registered_kind(path.stem) != "bg"]
    if len(eligible) != 1:
        return None
    candidate = eligible[0]
    if _cc_transcript_current_title(candidate) == title:
        return None
    return candidate


def _find_migrated_cc_session(cwd: Path, title: str, candidates: list[Path]) -> "Path | None":
    """The transcript a recorded migration to ``title`` left under its old name, when it should be resumed.

    ``ai migrate-session OLD NEW`` retitles the session's transcript to NEW, but a session still
    running at that moment writes its old title again on its next turn, so the transcript it lives
    in ends up titled OLD and the lookup by NEW misses it. A relaunch then starts a fresh session
    titled NEW, which shadows the real one on every later relaunch.

    Returns the newest non-background transcript under ``cwd`` currently titled OLD (or a numbered
    copy of it) for a migration to ``title`` this host's ledger records, provided every one of
    ``candidates`` (the transcripts titled ``title``) was started after that migration. A candidate
    started before it, or whose start cannot be read, is the session's own retitled history and
    keeps winning, so ``None`` is returned.
    """
    from ..session_migrate import _ledger_rows, transcript_started, utc_instant

    migrated_at: dict[str, Any] = {}
    for row in _ledger_rows(_config.get_xdg_state_home()):
        old, at = row.get("old"), utc_instant(row.get("time"))
        # Only the migration's own row carries ``worktree``; finish and announce rows do not.
        if row.get("new") != title or not isinstance(old, str) or old == title or at is None:
            continue
        if isinstance(row.get("worktree"), str) and (old not in migrated_at or at > migrated_at[old]):
            migrated_at[old] = at
    if not migrated_at:
        return None
    project_dir = _cc_project_dir(cwd)
    try:
        transcripts = sorted(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in transcripts:
        current = _cc_transcript_current_title(path)
        old = next((name for name in migrated_at if _background_attach.is_copy_title(current, name)), None)
        if old is None or _cc_registered_kind(path.stem) == "bg":
            continue
        for candidate in candidates:
            started = transcript_started(candidate)
            if started is None or started <= migrated_at[old]:
                return None
        return path
    return None


def _find_moved_cc_session(title: str, candidates: list[Path]) -> "Path | None":
    """The newest of ``candidates`` this host's ledger records a migration to ``title`` as having moved.

    A session relaunched under ``title`` before its migration finished starts a transcript titled
    ``title`` from its first record. That stray can be more recently active than the transcript the
    migration moved, so the recorded one is preferred over it. ``None`` when the ledger names none.
    """
    from ..session_migrate import moved_transcripts

    if not candidates:
        return None
    moved = moved_transcripts(title)
    return next((path for path in candidates if path.stem in moved), None)


def _pick_cc_resume_transcript(cwd: Path, title: str, tag: Tag | None) -> "Path | None":
    """The transcript a resume of ``title`` in ``cwd`` should take, noting on stderr when several qualify.

    In order: the transcript a recorded migration moved (:func:`_find_moved_cc_session`), the one
    a recorded migration left under its old title (:func:`_find_migrated_cc_session`), then the
    most recently active transcript titled ``title``. ``None`` when none applies.
    """
    candidates = _find_cc_session_candidates_by_title(cwd, title)
    moved = _find_moved_cc_session(title, candidates)
    reverted = None if moved else _find_migrated_cc_session(cwd, title, candidates)
    if tag is not None and len(candidates) > 1:
        _out.emit(tag, "resume", _cc_multi_candidate_warning(title, candidates, moved, reverted), err=True)
    return moved or reverted or (candidates[0] if candidates else None)


class _ClaudeRestartTranscriptError(RuntimeError):
    """The evidence is insufficient to restart a Claude Code conversation safely."""


def _confirm_mismatched_title_resume(title: str, candidate: Path) -> bool:
    """Ask whether to resume into a lone transcript whose title doesn't match.

    The prompt and its answer must never touch stdout: callers of ``ai internal
    resolve-continue-target`` capture stdout via command substitution, so a
    prompt written there would be swallowed into the resolved path instead of
    shown to the user. Defaults to "no" whenever stdin is not an interactive
    terminal — an unattended auto-restart cycle must never silently attach to a
    transcript the caller never confirmed.
    """
    current_title = _cc_transcript_current_title(candidate) or "(untitled)"
    _out.emit(
        Tag.LAUNCH,
        "resume",
        f"Note: this worktree has one Claude Code transcript ({candidate.stem}), "
        f"but its current title is '{current_title}', not '{title}'.",
        err=True,
    )
    if not _out.stdin_is_tty():
        _out.emit(Tag.LAUNCH, "resume", "Non-interactive session — starting fresh instead of resuming it.", err=True)
        return False
    try:
        answer = _out.ask(Tag.LAUNCH, "resume", "Resume into it anyway? [y/N]", err=True)
    except (EOFError, KeyboardInterrupt):
        answer = ""
    return answer.strip().lower() in ("y", "yes")


def _cc_multi_candidate_warning(
    title: str, candidates: list[Path], moved: "Path | None" = None, reverted: "Path | None" = None
) -> str:
    """Warn that more than one eligible transcript currently carries ``title``.

    Without ``moved``, ``ai c`` resolves to ``candidates[0]`` (the newest by mtime — see
    :func:`_find_cc_session_candidates_by_title`). ``moved`` is the transcript a recorded
    migration moved, which is resumed instead, and every candidate no migration moved is named
    as skipped. ``reverted`` is the transcript a recorded migration left under its old title
    (:func:`_find_migrated_cc_session`), resumed instead of every candidate. This is informational,
    not a block: it makes the same-title ambiguity visible instead of silently picking one of
    several same-titled transcripts.
    """
    lines = [f"Note: {len(candidates)} Claude Code transcripts are currently titled '{title}':"]
    for path in candidates:
        is_live, pid = _cc_session_is_live(path)
        status = f"live (pid {pid})" if is_live else "not live"
        mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))
        lines.append(f"  {path.stem}  last active {mtime}  {status}")
    if moved is None and reverted is not None:
        lines.append(f"Resuming {reverted.stem}, which the migration to '{title}' left under its old title")
        return "\n".join(lines)
    if moved is None:
        lines.append(f"Resuming the most recently active one: {candidates[0].stem}")
        return "\n".join(lines)
    from ..session_migrate import moved_transcripts

    recorded = moved_transcripts(title)
    strays = [path.stem for path in candidates if path.stem not in recorded]
    skipped = f"; skipped {', '.join(strays)}, which the migration did not move" if strays else ""
    lines.append(f"Resuming {moved.stem}, the transcript migrated to '{title}'{skipped}")
    return "\n".join(lines)
