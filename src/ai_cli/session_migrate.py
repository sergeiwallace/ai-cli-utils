"""Migrate a registered ``ai`` session to a new name (``ai migrate-session OLD NEW``).

``ai adopt-session`` brings in a session that was started *outside* ``ai c``. This
module moves one that already lives in a slot -- ``<repo>/.worktrees/<old>`` -- to
``<repo>/.worktrees/<new>``, carrying everything keyed by the old name or by the
old worktree path, so ``ai c <new>`` resumes the same conversation with the same
tasks, memory and resume hand-off:

* the worktree (``git worktree move``), its ``wt-<old>`` branch whether checked
  out or parked behind a topic branch (anchored first, see
  :mod:`ai_cli.branch_rename`), and every ``branch.*.<prefix>-session-home`` marker
  naming the old path;
* the canonical-session registry entry for the old path;
* the Claude Code project directory (transcripts, sidecars, worktree-slug
  memory), with each transcript's recorded cwd repointed, its ``customTitle`` and
  ``agentName`` renamed and its stale worktree binding cleared;
* each moved transcript's Claude Code job record (``jobs/<short id>/state.json``),
  whose ``name`` Claude Code restores on resume, renamed; and every job record of the
  session, or with its cwd in a moved worktree, with ``cwd`` and ``linkScanPath`` repointed;
* each Agent-tool sub-agent record under the session's transcripts
  (``<session id>/subagents/agent-<id>.meta.json`` and ``.jsonl``) naming a moved worktree,
  repointed at it, so a sub-agent launched before the migration resumes from the new name;
* the ``memory/.held-output-<old>-NN-<slug>.md`` replay files in the main tree's
  and the slot's project directories (filename prefix only), and the memory files
  named for the session there (``active-work-<old>.md``, ``.resume-<old>-N.md``) with
  the links to them in ``MEMORY.md``;
* the old name's locks, ``.worktrees/.<old>.lock`` and ``ai-watcher-lock-*-<old>``,
  removed once no process holds them, and an emptied ``<old>-agents`` container;
* the task namespace and the resume tree, through
  :func:`ai_cli.session_adopt.rekey_name_artifacts`, the executor ``adopt-session``
  uses for the same two; the old namespace directory is removed once only its
  bookkeeping remains. A resume artifact NEW already holds its own copy of keeps NEW's
  copy: OLD's moves into the dated archive (:func:`archive_dir`), recorded in the ledger;
* the launcher's own state: session metadata, the wrapper script (regenerated, so
  ``CLAUDE_CODE_TASK_LIST_ID`` and ``--name`` follow), the resume prompt, the
  session maps, the iTerm2 restore registry and the ``launch-logs/`` files of a launch
  named for the session;
* the firstmate registration ``ai c -F`` wrote, when it names the old session
  (``state/chief-session.json`` and ``registry.json``'s chief fields), unless its tmux
  target is live;
* the session's agent worktrees under ``<repo>/.worktrees/<old>-agents/`` or
  ``<host>--<old>-agents/``, their Claude Code project directories (a reaped worktree's
  included) and its ``wt/<old>/*`` branches in every repo under ``projects_dir``
  (:mod:`ai_cli.session_migrate_agents`), except one a live process is working in; an
  entry of an ``<old>-agents`` container no registered worktree accounts for is archived
  by rename into :data:`MIGRATION_ARCHIVE`, unless some process works in it;
* every symlink inside the slot and the moved agent worktrees that names an old-name path,
  repointed at the new one; one resolving through a link outside them that names such a path
  is named as ``NOT fixed`` and fails the run (:mod:`ai_cli.session_migrate_links`);
* every slot still named ``<repo>/.worktrees/<old>`` in another repo, retired through
  :func:`ai_cli.session_retire.retire_session` (tips anchored, checkout removed) once
  that proves it clean and landed, and kept and named, failing the run, otherwise; and
  every ``<old>-agents`` container left holding a file is named;
* every Beads issue assigned to exactly ``<old>`` and not closed, in the slot's repo and
  every directory under ``projects_dir`` with a ``.beads/`` store, re-keyed to ``<new>``
  through ``bd update --if-assignee`` and given a comment; bd runs with ``--sandbox``, so
  each changed store is named as needing its publish step, and a store bd cannot read is
  named and fails the run. Each completed migration is appended to
  :data:`MIGRATION_LEDGER`, the record a later ``--finish`` needs before it re-keys;
  every writing run then re-plans the pair read-only, and only one whose re-plan finds
  nothing left appends a ``finished`` row (``verified: true``) for it
  (:mod:`ai_cli.session_migrate_status`); otherwise it names each part left and fails.
  ``ai c <new>`` runs the finish of any recorded pair without one (:func:`pending_finishes`).
  The ledger also names the transcripts each migration moved (:func:`moved_transcripts`),
  so a resume of ``<new>`` takes the moved one over a later transcript a relaunch started
  under ``<new>``;
* whatever the external hooks in ``migrate-session.d/`` declare
  (:mod:`ai_cli.session_migrate_hooks`), each planned with ``--dry-run`` before
  the first write and run after the core moves;
* once a writing run's re-plan finds nothing left, the references step
  (:mod:`ai_cli.session_migrate_references`): the configured references command, then a scan of
  the repository's tracked files that names every reference to the old name still there.

Every refusal is checked before the first write, in ``--dry-run`` too: the slot
must be a registered worktree, nothing may already exist at the new slot or its
project directory, no nested worktree may live inside the old slot, and the
session must not be running -- neither a Claude Code process nor the tmux session
whose wrapper would restart it.

A slot that is a migrated session's leftover is cleaned up instead of migrated: its
branch already carries the ``wt/<new>/`` prefix, it has no Claude Code project
directory, and another repo holds the registered ``.worktrees/<new>``. That run, with
or without ``--finish``, touches only the old-name slots and empty ``<old>-agents``
containers in every repo (:func:`clean_leftovers`), so it proceeds while ``<new>`` is
live elsewhere. It still refuses while a process named ``<old>`` runs or any process
works inside the slot. A ``--finish`` dry run, of either kind, never refuses a live
session: it plans as usual and names the live session, so a running session can be
checked read-only; only its writing run refuses.

An existing destination is preserved. Finish archives superseded launcher files
when the destination's launch can be verified. Unresolved collisions are reported,
and locks are never carried to the new name.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import mmap
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Container
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import config as _config
from . import session_migrate_agents as _agents
from . import session_migrate_hooks as _hooks
from . import session_migrate_links as _links
from . import session_registry as _session_registry
from .atomic_file import replace_file
from .background_attach import is_copy_title
from .branch_rename import rename_branch_anchored
from .canonical_worktrees import (
    CanonicalWorktreeRegistryError,
    get_canonical_worktree_registry_path,
    move_canonical_worktree,
)
from .cc_migrate import _rewrite_line, cc_project_dir, transcript_agent_names, transcript_titles
from .git_repair import _git_env
from .git_transport import remote_refuses_writes
from .session_adopt import (
    AdoptionError,
    LiveSessionError,
    ResumeMove,
    TaskMove,
    live_sessions,
    neutralise_worktree_state,
    probe_resolves,
    rekey_name_artifacts,
    retitle_transcript,
)
from .session_migrate_progress import Progress, timed
from .venv_relocate import relocate_venv, repoint_checkout_record, stale_checkout_record
from .worktree_move import move_worktree

ENGINES = ("c", "g", "p", "cx")

#: State files named ``<stem><tmux session>``, each a record of that session.
_STATE_FILE_STEMS = (
    "cc-resume-prompt-",
    "gg-resume-prompt-",
    "gg-reload-",
    "gg-restart-",
    "session-agent-exits-",
)


class MigrationError(AdoptionError):
    """A refusal raised before ``migrate-session`` writes anything."""


class PartialMigrationError(MigrationError):
    """A failure after some migration artifacts became durable."""


@dataclass
class PlannedMove:
    """One artifact the migration moves or rewrites, or deliberately leaves."""

    kind: str
    source: str
    dest: str
    action: str = "move"

    @property
    def accepted_hold(self) -> bool:
        return self.action.startswith(("kept (accepted: ", "kept (would accept: "))

    def describe(self) -> str:
        if self.action == "move":
            return f"{self.kind}: {self.source} -> {self.dest}"
        if self.action == "conflict":
            return f"{self.kind}: {self.source} -> {self.dest} SKIPPED (target exists)"
        if self.action == "report":
            return f"{self.kind}: {self.source}"
        return f"{self.kind}: {self.source} ({self.action}{': ' + self.dest if self.dest else ''})"


@dataclass
class MigrationResult:
    """What a migration did, or would do under ``dry_run``."""

    old: str
    new: str
    old_worktree: Path
    new_worktree: Path
    moves: list[PlannedMove] = field(default_factory=list)
    task_moves: list[TaskMove] = field(default_factory=list)
    resume_moves: list[ResumeMove] = field(default_factory=list)
    resolved: Path | None = None
    dry_run: bool = False
    no_op: str = ""
    warnings: list[str] = field(default_factory=list)
    #: Each old-name slot in another repo left in place, as ``<path>: <reason>``; any makes the run fail.
    kept: list[str] = field(default_factory=list)
    parts: dict[str, str] = field(default_factory=dict)
    task_intent: dict = field(default_factory=dict, repr=False)
    #: Under ``dry_run``, the refusal a writing run would raise because a session is live, else empty.
    #: When only NEW is live, a ``--finish`` sets it on a writing run too, beside :attr:`deferred`.
    live: str = ""
    #: The NEW session a ``--finish`` found running, so it left each step that writes the live
    #: session's own files (:data:`LIVE_SESSION_KINDS`) as :data:`DEFERRED`; empty when none was.
    deferred: str = ""
    #: Whether the references step ran (:mod:`ai_cli.session_migrate_references`), after a completed run.
    references_checked: bool = False
    #: What the references step did, one line each.
    reference_notes: list[str] = field(default_factory=list)
    #: Each reference to the old name that step left; any makes the run "finished with leftovers".
    references_left: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        """Whether the run left work undone: a kept slot or a ``FAILED`` warning."""
        return (
            bool(self.kept)
            or any("FAILED" in w or "NOT " in w for w in self.warnings)
            or any(
                not move.accepted_hold
                and (
                    move.action in ("conflict", DEFERRED)
                    or move.action.startswith(("left alone", "left in place", "kept"))
                )
                for move in self.moves
            )
        )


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


def _tmux_names() -> list[str]:
    try:
        from .session import _tmux_session_names

        return _tmux_session_names()
    except OSError:
        return []


def _session_variants(name: str) -> list[str]:
    """Every tmux session name ``ai`` gives the session ``name``: ``c-<name>``, ``c-r-<name>``, ..."""
    return [f"{engine}{remote}-{name}" for engine in ENGINES for remote in ("", "-r")]


def _refuse_live(
    old: str,
    new: str,
    old_wt: Path,
    new_wt: Path,
    home: Path,
    proc_dir: Path | None,
    tmux: list[str],
    *,
    verb: str = "migrated",
) -> None:
    for session in live_sessions(home, proc_dir):
        cwd = Path(session.cwd).resolve(strict=False) if session.cwd else None
        inside = cwd is not None and any(cwd == root or root in cwd.parents for root in (old_wt, new_wt))
        if session.name in {old, new} or inside:
            raise LiveSessionError(
                f"session {session.name or '<unnamed>'} (pid {session.pid}, cwd {session.cwd}) is still "
                f"running in the slot being {verb} -- its transcript and task files are open. Stop it first "
                f"with `ai sessions stop {session.name or old}`."
            )
    hosting = sorted(set(tmux) & set(_session_variants(old) + _session_variants(new)))
    if hosting:
        hosted = list(dict.fromkeys(name for name in (old, new) if set(hosting) & set(_session_variants(name))))
        raise LiveSessionError(
            f"tmux session {', '.join(hosting)} still hosts {', '.join(hosted)}, and its wrapper restarts the "
            f"agent on exit. Stop it first with `ai sessions stop {hosted[0]}`."
        )


#: The report line of a run that only cleans up a leftover of a session migrated to another repo.
ALREADY_MIGRATED = "session already migrated"

#: The report line a dry run adds, in place of the refusal, when a session it plans for is live.
LIVE_SESSION = "live session"


#: The action of a ``--finish`` step left for later because it writes the files of the live NEW session.
DEFERRED = "deferred while live"

#: The parts a ``--finish`` defers while NEW runs: the live session's Claude Code project directory
#: and transcripts, its sub-agent and background-job records, and its task namespace. Each is a
#: file the running session holds open or writes. Every other part runs while NEW is live.
LIVE_SESSION_KINDS = frozenset(
    {"project dir", "transcript title", "job name", "sub-agent record", "job record", "task namespace"}
)


def _live_note(result: MigrationResult, refusal: LiveSessionError, *, deferring: bool = False) -> None:
    """Record on ``result`` that a session is live: a writing run refuses or, when ``deferring``, defers."""
    result.live = str(refusal)
    then = (
        f"a writing run does every other step and defers {', '.join(sorted(LIVE_SESSION_KINDS))} until it is stopped"
        if deferring
        else "a writing run refuses until it is stopped"
    )
    result.moves.insert(0, PlannedMove(LIVE_SESSION, f"{_one_line(str(refusal))}; {then}", "", "report"))


def deferred_parts(result: MigrationResult) -> list[str]:
    """The parts ``result`` deferred because NEW was running, sorted."""
    kinds = {move.kind for move in result.moves if move.action == DEFERRED}
    if result.deferred and result.task_moves:
        kinds.add("task namespace")
    return sorted(kinds)


def noted_deferral(old: str, new: str, state_dir: Path | None = None) -> list[str] | None:
    """The parts this host's ledger last recorded deferred for the pair, or ``None``.

    Only a ``deferred_recorded`` row with no later migration or ``finished`` row of the pair
    counts: a new migration or a finish starts the pair afresh.
    """
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    noted: list[str] | None = None
    for row in _ledger_rows(state):
        if (row.get("old"), row.get("new")) != (old, new):
            continue
        if row.get("deferred_recorded") is True:
            parts = row.get("deferred")
            noted = [part for part in parts if isinstance(part, str)] if isinstance(parts, list) else []
        elif not bookkeeping_row(row):
            noted = None
    return noted


def _session_home_markers(repo: Path, old_wt: Path) -> list[tuple[str, str]]:
    """``(key, value)`` for every session-home marker naming ``old_wt``.

    The environment's session-start tooling records a session's home as
    ``branch.<branch>.<prefix>-session-home = <worktree path>``, ``<prefix>`` being
    ``[worktree] marker_prefix``; unset, there is no marker to find.
    """
    pattern = _agents.session_home_pattern()
    if pattern is None:
        return []
    res = _git(repo, "config", "--get-regexp", pattern)
    found: list[tuple[str, str]] = []
    for line in (res.stdout or "").splitlines():
        key, _, value = line.partition(" ")
        if value and Path(value).resolve(strict=False) == old_wt:
            found.append((key, value))
    return found


def _rewrite_transcript_cwd(path: Path, old_root: str, new_root: str) -> None:
    """Repoint ``path``'s recorded cwd fields from ``old_root`` to ``new_root``, in place.

    Uses the line rewriter ``migrate-transcript`` uses, so only top-level cwd fields change and
    conversation text keeps the paths it was written with. Atomic, mtime preserved.
    """
    temp = path.with_name(path.name + ".migrate-tmp")
    try:
        with path.open("r", encoding="utf-8") as src, temp.open("w", encoding="utf-8") as out:
            for raw in src:
                out.write(_rewrite_line(raw, old_root, new_root))
        stat = path.stat()
        os.utime(temp, (stat.st_atime, stat.st_mtime))
        replace_file(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _highwatermark(ns: Path) -> int:
    try:
        return int((ns / ".highwatermark").read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def _wrapper_launch_metadata(script: str, session: str) -> dict | None:
    names_session = False
    metadata = None
    for raw in script.splitlines():
        line = raw.lstrip()
        if line.startswith("tmux_session=") and shlex.split(line, comments=True) == [f"tmux_session={session}"]:
            names_session = True
        begin = re.match(r"(?:if\s+)?(?:\w+=\$\()?ai\s+sessions\s+_begin\s+", line)
        if begin is None:
            continue
        lexer = shlex.shlex(line[begin.end() :], posix=True, punctuation_chars=")")
        lexer.whitespace_split = True
        args = list(lexer)
        if args.count("--launch-metadata") != 1:
            return None
        index = args.index("--launch-metadata") + 1
        if index == len(args):
            return None
        embedded = json.loads(args[index])
        if not isinstance(embedded, dict) or (metadata is not None and embedded != metadata):
            return None
        metadata = embedded
    return metadata if names_session else None


def _launch_identity_matches(meta: object, session: str, new_wt: Path) -> bool:
    if not isinstance(meta, dict) or meta.get("probe"):
        return False
    if meta.get("session") != session or meta.get("ai_name") != new_wt.name:
        return False
    cwd = Path(meta["worktree_dir"])
    return cwd.is_absolute() and cwd.resolve() == new_wt.resolve()


def _fresh_launch_metadata(state: Path, session: str, new_wt: Path) -> int | None:
    """Return the timestamp of the destination artifact that attests to the launch."""
    meta_path = state / f"session-meta-{session}.json"
    script = state / "sessions" / f"{session}.sh"
    try:
        script_stat = script.lstat()
        if not stat.S_ISREG(script_stat.st_mode):
            return None
        embedded = _wrapper_launch_metadata(script.read_text(encoding="utf-8"), session)
        if embedded is None or not _launch_identity_matches(embedded, session, new_wt):
            return None
        try:
            metadata_stat = meta_path.lstat()
        except FileNotFoundError:
            return script_stat.st_mtime_ns
        if not stat.S_ISREG(metadata_stat.st_mode):
            return None
        meta = json.loads(meta_path.read_bytes())
        if not _launch_identity_matches(meta, session, new_wt):
            return None
        return metadata_stat.st_mtime_ns
    except (OSError, KeyError, RuntimeError, TypeError, ValueError):
        return None


def _predates_launch(path: Path, launched: int | None) -> bool:
    if launched is None or path.is_symlink() or not path.is_file():
        return False
    with contextlib.suppress(OSError):
        return path.stat().st_mtime_ns < launched
    return False


def _plan_state(
    old: str,
    new: str,
    state: Path,
    *,
    launch_home: Path | None = None,
) -> list[PlannedMove]:
    moves: list[PlannedMove] = []
    for old_session, new_session in zip(_session_variants(old), _session_variants(new), strict=True):
        pairs = [
            ("session meta", state / f"session-meta-{old_session}.json", state / f"session-meta-{new_session}.json"),
            ("wrapper script", state / "sessions" / f"{old_session}.sh", state / "sessions" / f"{new_session}.sh"),
            *(
                ("session state", state / f"{stem}{old_session}", state / f"{stem}{new_session}")
                for stem in _STATE_FILE_STEMS
            ),
        ]
        launched = None
        if launch_home is not None and any(source.exists() and dest.exists() for _, source, dest in pairs[:2]):
            launched = _fresh_launch_metadata(state, new_session, launch_home)
        for kind, source, dest in pairs:
            if source.exists():
                action = "conflict" if os.path.lexists(dest) else "move"
                if action == "conflict" and kind in {"session meta", "wrapper script"}:
                    if _predates_launch(source, launched):
                        action = ARCHIVE_PLANNED
                    elif kind == "session meta" and dest.is_file() and not dest.is_symlink():
                        with contextlib.suppress(OSError, ValueError, TypeError):
                            if json.loads(dest.read_bytes()) == _renamed_meta(source, old, new):
                                action = "finish source removal"
                moves.append(PlannedMove(kind, str(source), str(dest), action))
        lock = state / f"ai-watcher-lock-{old_session}"
        if lock.exists():
            holder = _watcher_holder(lock)
            if holder is None:
                moves.append(PlannedMove("watcher lock", str(lock), "", _STALE_LOCK))
            else:
                moves.append(PlannedMove("watcher lock", str(lock), "", f"left alone: {holder}"))
    return moves


#: The action of a stale lock the migration removes; never carried to the new name.
_STALE_LOCK = "removed: no live holder"


def _watcher_holder(lock: Path) -> str | None:
    """Why ``lock`` may still be held, or ``None`` when it provably is not.

    The wrapper's watcher writes its shell's pid into the file and removes the file on exit,
    so a file naming a pid that no longer runs is a leftover. Anything else, a live pid or a
    file that names no pid, is kept: a pid that answers may be the watcher itself.
    """
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return "it names no pid, so its holder cannot be ruled out"
    if pid <= 0:
        return f"it names pid {pid}"
    return f"its pid {pid} is running" if _config._pid_alive(pid) else None


def _plan_session_maps(old: str, new: str, home: Path, state: Path) -> list[PlannedMove]:
    moves: list[PlannedMove] = []
    for path in (home / "cc-sessions.json", state / "gemini_sessions.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError) as exc:
            raise MigrationError(f"session map {path} cannot be read; refusing before any write") from exc
        if isinstance(data, dict) and old in data:
            action = "conflict" if new in data else "move"
            moves.append(PlannedMove("session map", f"{path} [{old}]", f"[{new}]", action))
    return moves


def _plan_held_output(old: str, new: str, dirs: list[tuple[Path, Path | None]]) -> list[PlannedMove]:
    """Rename ``memory/.held-output-<old>-NN-<slug>.md`` replay files in each project dir.

    Each entry of ``dirs`` is ``(project dir, where it will live after the migration)``,
    ``None`` for a directory that stays put. Only the filename prefix changes: a
    replay file is replayed byte for byte, so its body is never touched.
    """
    pattern = re.compile(rf"\.held-output-{re.escape(old)}(-\d{{2,}}-.+\.md)")
    moves: list[PlannedMove] = []
    for project, after in dirs:
        memory = project / "memory"
        if not memory.is_dir():
            continue
        for source in sorted(memory.iterdir()):
            match = pattern.fullmatch(source.name)
            if not match or not source.is_file():
                continue
            name = f".held-output-{new}{match.group(1)}"
            action = "conflict" if (memory / name).exists() else "move"
            moves.append(PlannedMove("held output", str(source), str((after or project) / "memory" / name), action))
    return moves


def _memory_pattern(old: str) -> re.Pattern[str]:
    """``<prefix>-<old>.md`` or ``<prefix>-<old>-<N>.md``: a memory file keyed by the session name.

    The prefix is lowercase words (``active-work-``, ``.resume-``), so a ``.held-output-``
    replay file, whose suffix carries a slug, is never matched here.
    """
    return re.compile(rf"(?P<prefix>\.?[a-z]+(?:-[a-z]+)*-){re.escape(old)}(?P<suffix>(?:-\d+)?\.md)")


def _names_another_session(prefix: str, old: str, others: set[str]) -> bool:
    """Whether ``<prefix><old>`` ends in a different session's name, e.g. ``kg-myproject-3`` for ``myproject-3``."""
    words = prefix.lstrip(".").rstrip("-").split("-")
    return any("-".join([*words[i:], old]) in others for i in range(len(words)))


def _plan_memory(
    old: str, new: str, dirs: list[tuple[Path, Path | None]], others: set[str]
) -> tuple[list[PlannedMove], list[PlannedMove]]:
    """``(renames, index rewrites)`` for the memory files named for the session in each project dir.

    A memory directory is shared by every session of a repo, so only a file whose name ends in
    exactly the old session's name is renamed, never one that ends in a longer session name
    that happens to contain it (``others``). Each ``MEMORY.md`` that names a renamed file has
    that file name rewritten, and nothing else in it.
    """
    pattern = _memory_pattern(old)
    renames: list[PlannedMove] = []
    rewrites: list[PlannedMove] = []
    for project, after in dirs:
        memory = project / "memory"
        if not memory.is_dir():
            continue
        here: list[PlannedMove] = []
        for source in sorted(memory.iterdir()):
            match = pattern.fullmatch(source.name)
            if not match or not source.is_file() or _names_another_session(match["prefix"], old, others):
                continue
            name = f"{match['prefix']}{new}{match['suffix']}"
            action = "conflict" if (memory / name).exists() else "move"
            here.append(PlannedMove("memory file", str(source), str((after or project) / "memory" / name), action))
        for target in sorted(memory.iterdir()):
            match = _memory_pattern(new).fullmatch(target.name)
            if not match or not target.is_file() or _names_another_session(match["prefix"], old, others):
                continue
            source = memory / f"{match['prefix']}{old}{match['suffix']}"
            if not source.exists():
                here.append(PlannedMove("memory file", str(source), str(target), "already done"))
        renames += here
        index = memory / "MEMORY.md"
        moved = {Path(m.source).name: Path(m.dest).name for m in here if m.action in {"move", "already done"}}
        if moved and index.is_file():
            text = index.read_text(encoding="utf-8")
            named = sorted(name for name in moved if _rewrite_index(text, {name: moved[name]})[1])
            if named:
                rewrites.append(PlannedMove("memory index", str(index), ", ".join(named), "rewrite"))
    return renames, rewrites


def _rewrite_index(text: str, renames: dict[str, str]) -> tuple[str, int]:
    """``text`` with each renamed file name, and its ``[[stem]]`` link, naming the new file."""
    count = 0
    for old_name, new_name in renames.items():
        for before, after in ((old_name, new_name), (f"[[{old_name[:-3]}]]", f"[[{new_name[:-3]}]]")):
            text, hits = re.subn(rf"(?<![\w.-]){re.escape(before)}(?![\w-])", after, text)
            count += hits
    return text, count


def _apply_memory(renames: list[PlannedMove], rewrites: list[PlannedMove], result: MigrationResult) -> None:
    """Rename the planned memory files, then rewrite each index that names them, in place."""
    for item in [m for m in renames if m.action == "move"]:
        source = Path(item.source)
        target = source.with_name(Path(item.dest).name)
        if target.exists():
            result.warnings.append(f"memory file {source} was NOT renamed: {target} appeared meanwhile")
            continue
        source.rename(target)
    for item in rewrites:
        index = Path(item.source)
        moved = {
            Path(m.source).name: Path(m.dest).name
            for m in renames
            if m.action in {"move", "already done"} and Path(m.source).parent == index.parent
        }
        before = index.read_text(encoding="utf-8")
        text, _hits = _rewrite_index(before, moved)
        temp = index.with_name(index.name + ".migrate-tmp")
        temp.write_text(text, encoding="utf-8")
        # Another live session may edit the shared index; replace it only if it is unchanged.
        if index.read_text(encoding="utf-8") != before:
            temp.unlink()
            result.warnings.append(f"memory index {index} FAILED: changed during the migration; re-run with --finish")
            continue
        replace_file(temp, index)


def _session_names(home: Path, repo_root: Path, *exclude: str) -> set[str]:
    """Every other session name this host knows: task namespaces and slot directories."""
    names: set[str] = set()
    for parent in (home / "tasks", repo_root / ".worktrees"):
        if parent.is_dir():
            names.update(p.name for p in parent.iterdir() if p.is_dir())
    return names - set(exclude)


def _plan_slot_lock(repo_root: Path, old: str) -> list[PlannedMove]:
    """The launcher's ``.worktrees/.<old>.lock``: removed when no process holds it."""
    lock = repo_root / ".worktrees" / f".{old}.lock"
    if not lock.is_file():
        return []
    action = _STALE_LOCK if _slot_lock_free(lock) else "left alone: a process holds it"
    return [PlannedMove("slot lock", str(lock), "", action)]


def _slot_lock_free(lock: Path) -> bool:
    """Whether a non-blocking exclusive lock on ``lock`` succeeds, i.e. no launcher holds it."""
    import portalocker

    try:
        with portalocker.Lock(str(lock), mode="a", timeout=0, fail_when_locked=True):
            return True
    except (portalocker.exceptions.LockException, OSError):
        return False


def _remove_stale_locks(moves: list[PlannedMove]) -> None:
    """Unlink each lock planned as stale, re-proving it free right before the unlink."""
    for item in [m for m in moves if m.action == _STALE_LOCK]:
        lock = Path(item.source)
        free = _slot_lock_free(lock) if item.kind == "slot lock" else _watcher_holder(lock) is None
        if free:
            lock.unlink(missing_ok=True)


#: Task-namespace bookkeeping that means nothing once the namespace's tasks have moved.
_NAMESPACE_BOOKKEEPING = (".highwatermark", ".lock")


#: The per-task watcher lock Claude Code leaves in a namespace: ``.<task id>.shadow-watcher.lock``.
_TASK_WATCHER_LOCK = re.compile(r"\.\d+\.shadow-watcher\.lock")


def _idle_task_watcher_lock(path: Path) -> bool:
    """Whether ``path`` is one of Claude Code's task watcher locks that nothing holds.

    The file is empty and carries no state, so it means nothing once the tasks have moved. It is
    treated as bookkeeping only while it is empty and a non-blocking lock on it succeeds; a held
    or non-empty one stays a leftover and keeps the namespace in place.
    """
    try:
        if not _TASK_WATCHER_LOCK.fullmatch(path.name) or not path.is_file() or path.stat().st_size:
            return False
        return _slot_lock_free(path)
    except OSError:
        return False


def _namespace_leftovers(ns: Path, moving: set[str]) -> list[str]:
    """Entries of ``ns`` that are neither bookkeeping nor among the task files in ``moving``."""
    return sorted(
        p.name
        for p in ns.iterdir()
        if p.name not in _NAMESPACE_BOOKKEEPING and p.name not in moving and not _idle_task_watcher_lock(p)
    )


def _plan_hooks(
    old: str,
    new: str,
    repo_root: Path,
    report: list[PlannedMove] | None,
    pending: MigrationResult | None = None,
    progress: Progress | None = None,
) -> list[_hooks.Hook]:
    """Run every external hook with ``--dry-run``; any refusal refuses the migration.

    The hooks' planned lines are appended to ``report`` when one is given. With
    ``pending``, a hook that refuses is left out of the plan and recorded on it as pending
    work instead, for a run whose slot has already moved.
    """
    refused: list[_hooks.HookRun] | None = [] if pending is not None else None
    try:
        hooks, runs = _hooks.plan_hooks(old, new, cwd=repo_root, refused=refused, progress=progress)
    except _hooks.HookRefusal as exc:
        raise MigrationError(str(exc)) from exc
    if pending is not None:
        for run in refused or []:
            pending.moves.append(PlannedMove(f"hook {run.hook.name}", "", "", "skipped: preflight refused"))
            pending.warnings.append(_hooks.refusal_warning(run))
    if report is not None:
        report += [PlannedMove(f"hook {run.hook.name}", line, "", "report") for run in runs for line in run.lines]
        report += [
            PlannedMove(f"hook {hook.name}", "", "", "already done" if hook.status == "done" else "rewrite")
            for hook in hooks
        ]
    if report is not None:
        for hook, run in zip(hooks, runs, strict=True):
            if not any(line.startswith("migrate-status: ") for line in run.lines):
                report.append(
                    PlannedMove(
                        f"hook {hook.name} preflight warning",
                        "no read-only completion status; idempotent apply will recheck remaining work",
                        "",
                        "report",
                    )
                )
            if hook.name == "agent-mail":
                report.append(
                    PlannedMove(
                        "agent-mail snapshot warning",
                        "snapshot freshness can expire before apply; it must be rechecked at hook time",
                        "",
                        "report",
                    )
                )
    return hooks


def _plan_iterm2(old: str, new: str, old_wt: Path) -> list[PlannedMove]:
    from .session_reconcile import reconcile
    from .session_run_state import run_state

    names = set(_session_variants(old))
    reconcile(names=names)
    try:
        doc = _session_registry.load_registry()
    except _session_registry.RegistryError:
        return []
    hits = [r for r in doc["sessions"] if _restore_record_needs_rename(r, old, new, old_wt)]
    for record in hits:
        if run_state(record) == "running":
            from .session_reconcile import liveness_blocker

            if (blocker := liveness_blocker(record)) is not None:
                raise MigrationError(f"session run state is still running: {blocker}")
    if not hits:
        return []
    return [PlannedMove("iTerm2 restore record", f"{_session_registry.registry_path()} ({len(hits)})", "", "rewrite")]


@dataclass
class _Leftover:
    """A slot ``<repo>/.worktrees/<old>`` outside the session's home, and whether it may go."""

    repo: Path
    slot: Path
    kept: str | None = None
    registered: bool = True
    dest: Path | None = None
    venv_record: Path | None = None
    links: list[_links.StaleLink] = field(default_factory=list)


def _without_progress(reason: str) -> str:
    reason = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[\u2800-\u28ff]+", "", reason)
    return "\n".join(line for line in reason.splitlines() if line.strip() not in {"", "|", "/", "-", "\\"})


def _one_line(reason: str) -> str:
    from .copier_pr import _redact

    reason = re.sub(r":\s*\n\s*", ": ", _redact(_without_progress(reason)).strip())
    line = "; ".join(part.strip() for part in reason.splitlines() if part.strip())
    return line if len(line) <= 1000 else f"{line[:744]} […] {line[-250:]}"


def _registered_slot(repo: Path, name: str) -> Path | None:
    from .session import _registered_worktree_at, registered_worktrees

    return _registered_worktree_at(repo / ".worktrees" / name, registered_worktrees(repo))


def _migrated_home(repo_root: Path, old_wt: Path, new: str, home: Path, projects_dir: Path) -> Path | None:
    """The registered ``.worktrees/<new>`` of another repo when ``old_wt`` is a migrated session's leftover.

    It is one when its checked-out branch already carries the new session's ``wt/<new>/``
    prefix, so the migration has reached it. A slot with a Claude Code project directory is a
    session home in its own right, so it is never a leftover: its transcripts move only with
    a full migration.
    """
    from .session import _current_branch

    if not (_current_branch(old_wt) or "").startswith(f"wt/{new}/") or cc_project_dir(old_wt, home).is_dir():
        return None
    for repo in _agents._repos(projects_dir, repo_root)[1:]:
        found = _registered_slot(repo, new)
        if found is not None:
            return found
    return None


def _stray_slot(repo: Path, old: str) -> _Leftover | None:
    """``<repo>/.worktrees/<old>`` when it is a folder git does not register: removable only while empty."""
    slot = repo / ".worktrees" / old
    if slot.is_symlink() or not slot.is_dir():
        return None
    item = _Leftover(repo, slot, registered=False)
    if entries := sum(1 for _ in slot.iterdir()):
        noun = "entry" if entries == 1 else "entries"
        item.kept = f"not a registered worktree and holds {entries} {noun}; it is never deleted, so check it by hand"
    elif (pid := _agents._holder(slot.resolve(), _process_cwds())) is not None:
        item.kept = f"not a registered worktree; pid {pid} works in it"
    return item


def _plan_slot_move(item: _Leftover, old: str, new: str) -> None:
    """Plan ``item``'s move to ``.worktrees/<new>`` in its repo, or add why it cannot move to its reason."""
    dest = item.repo / ".worktrees" / new
    if os.path.lexists(dest):
        item.kept = f"{item.kept}; it cannot move to {dest}, which already exists"
        return
    item.kept, item.dest = None, dest
    item.venv_record = stale_checkout_record(item.slot / ".venv", item.slot)
    item.links = _links.scan([(item.slot, dest)], _links.pairs_for([item.repo], item.repo, old, new))


def _move_slot(item: _Leftover) -> list[str]:
    """Move ``item`` to its planned destination with its venv, back-pointer and links; the warnings."""
    assert item.dest is not None
    moved, why = move_worktree(item.repo, item.slot, item.dest)
    if not moved:
        item.kept = f"it could not move to {item.dest}: {_one_line(why)}"
        return []
    warnings: list[str] = []
    if (item.dest / ".venv").is_dir():
        try:
            relocate_venv(item.dest / ".venv", item.slot, item.dest)
        except OSError as exc:
            warnings.append(f"virtual environment {item.dest / '.venv'} FAILED to relocate: {_one_line(str(exc))}")
    if item.venv_record is not None:
        try:
            repoint_checkout_record(item.venv_record, item.slot, item.dest)
        except (OSError, UnicodeDecodeError) as exc:
            warnings.append(f"venv back-pointer {item.venv_record} FAILED to name {item.dest}: {_one_line(str(exc))}")
    return warnings + _links.apply(item.links)


def _plan_leftovers(
    old: str,
    new: str,
    repos: list[Path],
    *,
    home: Path,
    state: Path,
    proc_dir: Path | None,
    tmux: list[str],
    strict: Path | None = None,
) -> list[_Leftover]:
    """Every ``<repo>/.worktrees/<old>`` in ``repos``, each proved removable or kept with its reason.

    The proof is ``ai retire-session``'s own, run as a preview: no live owner, nothing
    uncommitted or untracked, and the checked-out commit contained in, or landed on, its
    upstream or ``origin/main``. A live refusal for ``strict`` is raised instead of kept. A
    slot that proof refuses for any other reason, such as unlanded work, moves to
    ``.worktrees/<new>`` in its repo instead (:func:`_plan_slot_move`). A folder git does not
    register is removable only while empty (:func:`_stray_slot`).
    """
    from .session_retire import RetireError, retire_session

    found: list[_Leftover] = []
    for repo in repos:
        slot = _registered_slot(repo, old)
        if slot is None:
            if (stray := _stray_slot(repo, old)) is not None:
                found.append(stray)
            continue
        item = _Leftover(repo, slot)
        found.append(item)
        if cc_project_dir(slot, home).is_dir():
            item.kept = (
                f"it has a Claude Code project directory, so it is a session home; carry it with "
                f"`ai migrate-session {old} {new} -r {repo}`"
            )
            continue
        try:
            retire_session(
                repo, old, dry_run=True, claude_home=home, state_dir=state, proc_dir=proc_dir, tmux_names=lambda: tmux
            )
        except LiveSessionError as exc:
            if slot == strict:
                raise
            item.kept = _one_line(str(exc))
        except RetireError as exc:
            item.kept = _one_line(str(exc))
            _plan_slot_move(item, old, new)
    return found


def _describe_leftovers(leftovers: list[_Leftover], dry_run: bool) -> list[PlannedMove]:
    verb = "would be removed" if dry_run else "removed"
    moving = [i for i in leftovers if i.dest is not None and not i.kept]
    return [PlannedMove("leftover slot", str(i.slot), str(i.dest)) for i in moving] + [
        PlannedMove(
            "leftover slot",
            str(item.slot),
            item.kept
            or (
                "tips anchored under refs/preserved/retire-session/"
                if item.registered
                else "empty, not a registered worktree"
            ),
            "kept" if item.kept else verb,
        )
        for item in leftovers
        if item not in moving
    ]


def _apply_leftovers(
    old: str, leftovers: list[_Leftover], *, home: Path, state: Path, proc_dir: Path | None, tmux: list[str]
) -> list[str]:
    """Retire each removable leftover; one whose retirement now refuses is kept with that reason."""
    from .session_retire import RetireError, retire_session

    warnings: list[str] = []
    for item in [i for i in leftovers if i.kept is None]:
        if item.dest is not None:
            warnings += _move_slot(item)
            continue
        if not item.registered:
            try:
                item.slot.rmdir()
            except OSError as exc:
                item.kept = f"not a registered worktree; it could not be removed: {exc}"
            continue
        try:
            done = retire_session(
                item.repo,
                old,
                claude_home=home,
                state_dir=state,
                proc_dir=proc_dir,
                tmux_names=lambda: tmux,
            )
        except (RetireError, LiveSessionError) as exc:
            item.kept = _one_line(str(exc))
            continue
        warnings += done.warnings
    return warnings


def _record_kept(leftovers: list[_Leftover], result: MigrationResult) -> None:
    for item in leftovers:
        if item.kept:
            result.kept.append(f"{item.slot}: {item.kept}")
            result.warnings.append(f"leftover slot {item.slot} was NOT removed: {item.kept}")


def _containers(old: str, repos: list[Path]) -> list[Path]:
    return [c for c in ((r / ".worktrees" / f"{old}-agents").resolve() for r in repos) if c.is_dir()]


def _holds_a_file(path: Path, moving: Container[Path] = ()) -> bool:
    if path in moving:
        return False
    if path.is_symlink() or not path.is_dir():
        return True
    return any(_holds_a_file(child, moving) for child in path.iterdir())


#: The part an entry of an old agent container that no registered worktree accounts for is archived under.
CONTAINER_ENTRY = "agent container entry"


def _unregistered_entries(container: Path, moving: Container[Path]) -> list[Path]:
    """Each directory in ``container`` holding a file that is not, and holds no, registered worktree.

    Its registration was pruned (a ``.git`` file naming a ``.git/worktrees/<name>`` that is gone)
    or never made. Empty when the repo's ``git worktree list`` cannot be read, so a listing failure
    never makes a live worktree look unregistered.
    """
    listed = _git(container.parent.parent, "worktree", "list", "--porcelain")
    if listed.returncode != 0:
        return []
    registered = [
        Path(line[len("worktree ") :]).resolve() for line in listed.stdout.splitlines() if line.startswith("worktree ")
    ]
    return [
        child
        for child in sorted(container.iterdir())
        if child.is_dir()
        and not child.is_symlink()
        and child not in moving
        and not any(path == child or child in path.parents for path in registered)
        and _holds_a_file(child, moving)
    ]


def _process_cwds() -> list[tuple[int, Path]]:
    """``(pid, cwd)`` of every process whose cwd this user may read, whatever program it runs."""
    import psutil

    found: list[tuple[int, Path]] = []
    for process in psutil.process_iter(["pid", "cwd"]):
        cwd = process.info.get("cwd")
        if cwd:
            found.append((process.info["pid"], Path(cwd)))
    return found


def _same_filesystem(path: Path, target: Path) -> bool:
    """Whether ``target``, or its nearest existing ancestor, is on ``path``'s filesystem."""
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return path.stat().st_dev == probe.stat().st_dev
    except OSError:
        return False


def _entry_archive(container: Path, state: Path, old: str, new: str, *, part: str = "agent-container") -> Path:
    """Where entries of ``container`` are archived, always by a rename on its own filesystem.

    The session-migration archive (:func:`archive_dir`) when it shares the container's
    filesystem; otherwise the same layout next to the container, since a move
    across filesystems would copy the entry and delete the original.
    """
    archive = archive_dir(state, old, new) / part
    if _same_filesystem(container, archive):
        return archive
    return container.parent / MIGRATION_ARCHIVE / archive.relative_to(state / MIGRATION_ARCHIVE)


def _archive_entries(
    container: Path, entries: list[Path], *, dry_run: bool, state: Path, old: str, new: str
) -> tuple[list[PlannedMove], list[dict]]:
    """Archive each unregistered ``entries`` of ``container`` by rename; a failed rename keeps it, named."""
    directory = _entry_archive(container, state, old, new)
    moves: list[PlannedMove] = []
    archived: list[dict] = []
    for entry in entries:
        target = _archive_target(directory, entry.name)
        if dry_run:
            moves.append(PlannedMove(CONTAINER_ENTRY, str(entry), str(target), "archive"))
            continue
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            entry.rename(target)
        except OSError as exc:
            moves.append(PlannedMove(CONTAINER_ENTRY, str(entry), f"archive failed: {_one_line(str(exc))}", "kept"))
            continue
        moves.append(PlannedMove(CONTAINER_ENTRY, str(entry), str(target), "archived"))
        archived.append({"part": CONTAINER_ENTRY, "source": str(entry), "archive": str(target)})
    return moves, archived


_ON_WINDOWS = sys.platform == "win32"


def _refuses_delete_access(path: Path) -> bool:
    """Whether Windows refuses delete access to ``path``, as it does while another handle lacks delete sharing."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    delete, share_all, open_existing = 0x00010000, 0x7, 3
    handle = kernel32.CreateFileW(str(path), delete, share_all, None, open_existing, 0, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        return True
    kernel32.CloseHandle(handle)
    return False


def _move_container_files(container: Path, new: str, dry_run: bool, moving: Container[Path]) -> list[PlannedMove]:
    """Carry loose regular files only, refusing occupied names and detectable open files."""
    import psutil

    # The existing agent cleanup removes empty directories and worktrees in ``moving``
    # before a writing sweep; the preview must inspect the same remaining entries.
    files = [
        child
        for child in sorted(container.iterdir())
        if child not in moving and (child.is_symlink() or not child.is_dir() or _holds_a_file(child, moving))
    ]
    if (
        container.is_symlink()
        or (container / ".git").exists()
        or not files
        or any(child.is_symlink() or not child.is_file() for child in files)
    ):
        return []

    # Best effort: some platforms or process permissions do not expose open descriptors.
    def is_open(process: psutil.Process) -> bool:
        try:
            return any(Path(item.path) in files for item in process.open_files())
        except (psutil.Error, OSError):
            return False

    if is_open(psutil.Process()):
        return []
    if _ON_WINDOWS:
        # psutil bounds each Windows handle query with a 100 ms thread, so scanning every
        # process takes minutes on a busy host. Asking for delete access to each file is the
        # exact condition the rename below needs, and costs one open per file.
        if any(_refuses_delete_access(child) for child in files):
            return []
    else:
        with contextlib.suppress(psutil.Error, OSError):
            if any(is_open(process) for process in psutil.process_iter()):
                return []
    target = container.with_name(f"{new}-agents")
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        return [
            PlannedMove("agent container file", str(child), str(target / child.name), "conflict") for child in files
        ]
    moves: list[PlannedMove] = []
    for child in files:
        dest = target / child.name
        action = "conflict" if os.path.lexists(dest) else "move"
        if action == "move" and not dry_run:
            try:
                target.mkdir(parents=True, exist_ok=True)
                if _ON_WINDOWS:
                    # Windows rename never replaces an existing name, and a file opened since the
                    # check refuses it whole, where a link would succeed and its unlink fail.
                    child.rename(dest)
                else:
                    # Link then unlink gives a same-filesystem move that cannot overwrite a
                    # destination created after the preview, unlike rename on POSIX.
                    os.link(child, dest, follow_symlinks=False)
                    if child.is_file() and not child.is_symlink() and child.samefile(dest):
                        child.unlink()
                    else:
                        action = "kept: source changed"
            except FileExistsError:
                action = "conflict"
            except OSError as exc:
                action = f"kept: move failed: {_one_line(str(exc))}"
        moves.append(PlannedMove("agent container file", str(child), str(dest), action))
    return moves


def _sweep_containers(
    containers: list[Path],
    live_cwds: list[tuple[int, Path]],
    *,
    dry_run: bool,
    state: Path,
    old: str,
    new: str,
    repo_root: Path,
    moving: Container[Path] = (),
    accepted: dict[Path, str] | None = None,
) -> list[PlannedMove]:
    """Remove each ``<old>-agents`` container that holds no file, and name each one that is kept.

    Each entry no registered worktree accounts for is archived first (:func:`_archive_entries`),
    unless some process works in one: then the container is kept, naming it. A container
    already gone is not listed: the agent plan's own line covers it. A preview passes the agent
    worktrees the run ``moving`` out, so it names the fate the run reaches.
    """
    moves: list[PlannedMove] = []
    archived: list[dict] = []
    for container in [c for c in containers if c.is_dir()]:
        holder = _agents._holder(container, live_cwds)
        file_moves = [] if holder is not None else _move_container_files(container, new, dry_run, moving)
        moves += file_moves
        entries = [] if holder is not None else _unregistered_entries(container, moving)
        cwds = _process_cwds() if entries else []
        busy = [(pid, entry.name) for entry in entries if (pid := _agents._holder(entry, cwds)) is not None]
        if busy:
            works = "; ".join(f"pid {pid} works in {name}" for pid, name in busy)
            moves.append(PlannedMove("agent container", str(container), works, "kept"))
            continue
        entry_moves, done = _archive_entries(container, entries, dry_run=dry_run, state=state, old=old, new=new)
        moves += entry_moves
        archived += done
        gone = {Path(move.source) for move in entry_moves if move.action in ("archive", "archived")}
        gone.update(Path(move.source) for move in file_moves if move.action == "move")
        held = sorted(child.name for child in container.iterdir() if child not in gone and _holds_a_file(child, moving))
        if holder is not None:
            moves.append(PlannedMove("agent container", str(container), f"pid {holder} works in it", "kept"))
            continue
        accepted_names = {
            name: accepted[container / name] for name in held if accepted and container / name in accepted
        }
        for action in accepted_names.values():
            moves.append(PlannedMove("agent container", str(container), "", action))
        held = [name for name in held if name not in accepted_names]
        if held:
            moves.append(PlannedMove("agent container", str(container), f"holds {', '.join(held)}", "kept"))
        elif accepted_names:
            continue
        elif dry_run:
            moves.append(PlannedMove("agent container", str(container), "empty", "would be removed"))
        else:
            _agents._remove_if_empty(container)
            moves.append(PlannedMove("agent container", str(container), "empty", "removed"))
    _record_archived(state, old, new, repo_root, archived)
    return moves


def clean_leftovers(
    repo_root: Path,
    old: str,
    new: str,
    old_wt: Path,
    home_slot: Path,
    *,
    dry_run: bool,
    home: Path,
    state: Path,
    proc_dir: Path | None,
    tmux: list[str],
    projects_dir: Path,
    progress: Progress | None = None,
) -> MigrationResult:
    """Clean up after a session already migrated to ``home_slot``: ``old_wt`` is one of its leftovers.

    Touches only what a live ``new`` session elsewhere cannot be relying on: every old-name slot
    proved landed (retired, tips anchored) and every empty ``<old>-agents`` container. A live
    process named ``old`` or working in ``old_wt`` refuses the run, as for a full migration.
    """
    refusal: LiveSessionError | None = None
    try:
        _refuse_live(old, old, old_wt, old_wt, home, proc_dir, tmux, verb="cleaned up")
    except LiveSessionError as exc:
        if not dry_run:
            raise
        refusal = exc
    repos = _agents._repos(projects_dir, repo_root)
    strict = None if dry_run else old_wt
    leftovers = _plan_leftovers(old, new, repos, home=home, state=state, proc_dir=proc_dir, tmux=tmux, strict=strict)
    live_cwds = [(s.pid, Path(s.cwd).resolve(strict=False)) for s in live_sessions(home, proc_dir) if s.cwd]
    result = MigrationResult(old=old, new=new, old_worktree=old_wt, new_worktree=home_slot, dry_run=dry_run)
    result.moves.append(PlannedMove(ALREADY_MIGRATED, str(home_slot), "", "report"))
    if refusal is not None:
        _live_note(result, refusal)
    beads = _plan_beads(old, new, _stores(projects_dir, repo_root), state, progress, projects_dir=projects_dir)
    _describe_beads(old, new, beads, result)
    if not dry_run:
        result.warnings += _apply_leftovers(old, leftovers, home=home, state=state, proc_dir=proc_dir, tmux=tmux)
    result.moves += _describe_leftovers(leftovers, dry_run)
    result.moves += _sweep_containers(
        _containers(old, repos), live_cwds, dry_run=dry_run, state=state, old=old, new=new, repo_root=repo_root
    )
    _record_kept(leftovers, result)
    if not dry_run:
        _apply_beads(old, new, beads, result, progress)
    return result


def _clean_other_repos(
    result: MigrationResult,
    leftovers: list[_Leftover],
    agent_plan: _agents.AgentPlan,
    live_cwds: list[tuple[int, Path]],
    *,
    home: Path,
    state: Path,
    proc_dir: Path | None,
    tmux: list[str],
    repo_root: Path,
) -> None:
    """After a home migration: retire the other repos' old-name slots and report every container's fate."""
    if not result.dry_run:
        result.warnings += _apply_leftovers(result.old, leftovers, home=home, state=state, proc_dir=proc_dir, tmux=tmux)
    result.moves += _describe_leftovers(leftovers, result.dry_run)
    moving = {e.worktree for e in agent_plan.entries if e.worktree and e.moves} if result.dry_run else set()
    result.moves += _sweep_containers(
        agent_plan.containers,
        live_cwds,
        dry_run=result.dry_run,
        state=state,
        old=result.old,
        new=result.new,
        repo_root=repo_root,
        moving=moving,
        accepted={e.worktree: e.keep_action for e in agent_plan.entries if e.worktree and e.keep_action},
    )
    _record_kept(leftovers, result)


#: Every completed migration on this host, one ``{"old", "new", ...}`` line each, beside
#: ``session-retirements.jsonl``: the record a later ``--finish`` reads before re-keying issues.
MIGRATION_LEDGER = "session-migrations.jsonl"

#: Format 1 covers ordinary migrations, including the boot-recipe rename. Format 2 adds kept-hold
#: acceptances to the same ledger. The launch guard must revalidate them, so only a reader that
#: supports format 2 can launch a session whose ledger holds one.
BASE_MIGRATION_FORMAT = 1
MIGRATION_FORMAT = 2

#: Where a migration files OLD's copy of an artifact NEW already holds its own copy of, under
#: the state directory: ``<archive>/<UTC date>/<old>-to-<new>/<part>/...``. NEW's copy is
#: authoritative, as the live session's; OLD's is neither merged into it nor deleted.
MIGRATION_ARCHIVE = "session-migration-archive"

#: The action of a planned archive, and of one done; the second is the part's evidence.
ARCHIVE_PLANNED = "archive OLD, keep NEW"
ARCHIVE_DONE = "archived OLD, NEW kept"

#: Seconds one ``bd`` call may take before its store counts as unreadable.
_BD_TIMEOUT = 120

#: The argv prefix that runs bd.
BD_COMMAND: tuple[str, ...] = ("bd",)


def _bd(store: Path, *args: str) -> subprocess.CompletedProcess:
    """``bd --sandbox <args>`` in ``store``, so bd opens that store and never pushes it.

    ``BEADS_DIR`` and ``BEADS_DB`` would point bd at another store whatever its cwd, so they
    are dropped. Publishing a store is a separate, serial step for whoever runs the migration.
    """
    env = {k: v for k, v in os.environ.items() if k not in ("BEADS_DIR", "BEADS_DB")}
    return subprocess.run(
        [*BD_COMMAND, "--sandbox", *args],
        cwd=store,
        capture_output=True,
        text=True,
        env=env,
        timeout=_BD_TIMEOUT,
        check=False,
    )


@dataclass
class _Store:
    """One Beads store's non-closed issues assigned to exactly the old name, or why it could not be read."""

    path: Path
    issues: list[str] = field(default_factory=list)
    error: str | None = None
    comments: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    state: Path | None = None
    #: Re-keyed by an earlier run of this pair that no publish has confirmed since.
    unpublished: bool = False
    no_bd: bool = False


def _stores(projects_dir: Path, repo_root: Path) -> list[Path]:
    """The slot's repo, then every directory under ``projects_dir``, that holds a ``.beads/`` store."""
    candidates = [repo_root, *(sorted(c.resolve() for c in projects_dir.iterdir()) if projects_dir.is_dir() else [])]
    found: list[Path] = []
    for path in candidates:
        if path not in found and (path / ".beads").is_dir():
            found.append(path)
    return found


def _held_by_store(path: Path, old: str) -> tuple[list[str], str | None, bool]:
    """Return ``(issues, error, no_bd)`` for ``path``."""
    try:
        listed = _bd(path, "list", "--assignee", old, "--all", "--brief", "--json", "--limit", "0")
    except FileNotFoundError as exc:
        if path.is_dir() and shutil.which(BD_COMMAND[0]) is None:
            return [], None, True
        return [], _one_line(str(exc)), False
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], _one_line(str(exc)), False
    if listed.returncode != 0:
        return [], _one_line(listed.stderr or f"bd exited {listed.returncode}"), False
    try:
        rows = json.loads(listed.stdout or "null")
    except json.JSONDecodeError as exc:
        return [], f"bd list printed no JSON ({exc})", False
    if not isinstance(rows, list):
        return [], "bd list printed no issue list", False
    return (
        [
            str(row["id"])
            for row in rows
            if isinstance(row, dict) and row.get("id") and row.get("assignee") == old and row.get("status") != "closed"
        ],
        None,
        False,
    )


def _held_by(path: Path, old: str) -> tuple[list[str], str | None]:
    """The store's non-closed issues assigned to exactly ``old``, or why they could not be read."""
    issues, error, no_bd = _held_by_store(path, old)
    if no_bd:
        return [], f"{BD_COMMAND[0]} is not installed on this host"
    return issues, error


def _plan_beads(
    old: str, new: str, stores: list[Path], state: Path, progress: Progress | None = None, *, projects_dir: Path
) -> list[_Store]:
    """Read each store's issues held by ``old``: exactly that name, any status but closed.

    Each store's read is reported through ``progress`` as it starts and ends.
    """
    from .copier_update import _load_archived_repos
    from .session_migrate_issues import inspect_comments, intents, unpublished

    recorded = intents(state, old, new)
    waiting = unpublished(state, old, new)
    excluded = _load_archived_repos(projects_dir, include_retired_stores=True) if stores or recorded else frozenset()
    planned: list[_Store] = []
    for path in dict.fromkeys([*stores, *recorded]):
        if path.name in excluded:
            continue
        store = _Store(path, state=state, unpublished=path in waiting)
        planned.append(store)
        with timed(progress, f"beads store {path}", f"reading issues on {old}") as step:
            store.issues, store.error, store.no_bd = _held_by_store(path, old)
            if store.no_bd:
                step.outcome = f"{BD_COMMAND[0]} not installed"
                continue
            if store.error is None:
                try:
                    inspect_comments(store, old, new, recorded.get(path, set()))
                except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                    store.error = _one_line(str(exc))
            step.outcome = f"read, {len(store.issues)} on {old}" if store.error is None else "unreadable"
    return planned


def _describe_beads(old: str, new: str, stores: list[_Store], result: MigrationResult, *, held: str = "") -> None:
    """Name every issue the run re-keys (or, with ``held``, leaves and why) and every unreadable store."""
    from .session_migrate_status import command_line

    pending_publish = result.dry_run and any(s.unpublished for s in stores) and _beads_publish() is not None
    for store in stores:
        if pending_publish and store.unpublished:
            result.moves.append(PlannedMove("beads store", str(store.path), "", "publish pending"))
        if store.no_bd:
            listing = command_line(["bd", "list", "--assignee", old, "--all"])
            updating = command_line(["bd", "update", "ID", "--assignee", new, "--if-assignee", old])
            result.moves.append(
                PlannedMove(
                    "beads store",
                    str(store.path),
                    f"`{listing}`, then `{updating}` with each issue it lists as ID",
                    f"not read: {BD_COMMAND[0]} is not installed on this host; to finish, run there",
                )
            )
            continue
        if store.error is not None:
            result.moves.append(PlannedMove("beads store", str(store.path), store.error, "unreadable"))
            result.warnings.append(
                f"beads store {store.path} FAILED to read, so its issues on {old} are not known: {store.error}"
            )
        for issue in store.issues:
            action = f"left alone: {held}" if held else "move"
            result.moves.append(PlannedMove("beads issue", f"{issue} [{old}] ({store.path})", new, action))
        for issue in store.comments:
            action = f"left alone: {held}" if held else "finish comment"
            result.moves.append(PlannedMove("beads issue", f"{issue} comment ({store.path})", new, action))
        for issue in store.completed:
            result.moves.append(PlannedMove("beads issue", f"{issue} ({store.path})", new, "already done"))
    if held and any(store.issues for store in stores):
        result.warnings.append(f"beads issues on {old} were NOT re-keyed to {new}: {held}")


def _rekey_store(old: str, new: str, store: _Store, result: MigrationResult) -> tuple[int, int, int]:
    """Return counts of updates, comments, and updates refused because the assignee changed."""
    from .session_migrate_issues import note

    changed = 0
    reassigned = 0
    comments = list(store.comments)
    for issue in store.issues:
        where = f"beads issue {issue} in {store.path}"
        try:
            done = _bd(store.path, "--actor", old, "update", issue, "--assignee", new, "--if-assignee", old)
        except (OSError, subprocess.TimeoutExpired) as exc:
            result.warnings.append(f"{where} FAILED to re-key: {_one_line(str(exc))}")
            continue
        if done.returncode == 13:
            reassigned += 1
            result.warnings.append(f"{where} was left alone: its assignee is no longer {old}")
            continue
        if done.returncode != 0:
            result.warnings.append(f"{where} FAILED to re-key: {_one_line(done.stderr or str(done.returncode))}")
            continue
        changed += 1
        comments.append(issue)
    commented = 0
    for issue in comments:
        where = f"beads issue {issue} in {store.path}"
        try:
            noted = _bd(store.path, "comments", "add", issue, note(old, new))
        except (OSError, subprocess.TimeoutExpired) as exc:
            noted = subprocess.CompletedProcess([], 1, "", str(exc))
        if noted.returncode != 0:
            result.warnings.append(f"{where} was re-keyed but its comment FAILED: {_one_line(noted.stderr)}")
        else:
            commented += 1
    return changed, commented, reassigned


def _beads_publish() -> _hooks.BeadsPublish | _hooks.HookConfigError | None:
    try:
        return _hooks.load_beads_publish()
    except _hooks.HookConfigError as exc:
        return exc


def _apply_beads(
    old: str, new: str, stores: list[_Store], result: MigrationResult, progress: Progress | None = None
) -> None:
    """Re-key each planned issue through ``bd update``, guarded on its assignee still being ``old``.

    bd runs as ``--actor <old>``: the holder hands its own claim over, so an in-progress issue
    moves without ``--force`` (which bd refuses beside ``--if-assignee`` anyway), and
    ``--if-assignee`` keeps it from touching an issue anyone else picked up meanwhile.
    """
    from .session_migrate_issues import remember, remember_publish_result

    publish = _beads_publish()
    for store in [
        s for s in stores if not s.no_bd and s.error is None and (s.issues or s.comments or (s.unpublished and publish))
    ]:
        if store.state is None:
            raise MigrationError(f"missing issue migration intent directory for {store.path}")
        remember(store.state, store.path, old, new, store.issues + store.comments, pending=store.unpublished)
        with timed(progress, f"beads store {store.path}", f"re-keying {len(store.issues)} issue(s) to {new}") as step:
            changed, commented, reassigned = _rekey_store(old, new, store, result)
            step.outcome = f"re-keyed {changed}"
        if not (changed or commented or store.unpublished):
            if reassigned == len(store.issues) and not store.comments:
                remember_publish_result(store.state, store.path, old, new, skipped="no changes")
            continue
        if publish is None:
            if changed or commented:
                result.moves.append(
                    PlannedMove(
                        "beads store",
                        str(store.path),
                        f"{changed} re-keyed, local until the store is published",
                        "publish needed",
                    )
                )
            continue
        with timed(progress, f"beads store {store.path}", "publishing") as published:
            published.outcome = _publish_store(publish, old, new, store, changed, result)


PUBLISH_CONVERGE_ROUNDS = 3


def _publish_store(
    publish: _hooks.BeadsPublish | _hooks.HookConfigError,
    old: str,
    new: str,
    store: _Store,
    changed: int,
    result: MigrationResult,
) -> str:
    """Publish ``store``, then re-read it for issues still on ``old``, re-keying newcomers.

    An issue on ``old`` that this run never tried to re-key appeared after its plan read the
    store, such as one a peer filed meanwhile: it is re-keyed and the store published again,
    up to :data:`PUBLISH_CONVERGE_ROUNDS` more times. A peer's burst of filings lands within a
    round or two; a store still gaining issues after three is being written steadily, and a
    later ``--finish`` re-keys what it holds then. If the remote refuses writes, the remaining
    rounds only re-key locally and resolve the publish intent once OLD has no issues left.
    A retryable or timed-out publish, an
    issue this run re-keyed that is back on ``old``, or newcomers still arriving after the last
    round, is a ``FAILED`` or ``NOT`` warning, so the run exits 1 and records no ``finished``
    row. The next run can retry the unfinished work.
    """
    from .session_migrate_issues import remember, remember_publish_result

    state = store.state
    if state is None:
        raise MigrationError(f"missing issue migration intent directory for {store.path}")
    where = f"beads store {store.path}"
    tried = set(store.issues)
    skipped = ""
    needs_publish = True
    for round_ in range(PUBLISH_CONVERGE_ROUNDS + 1):
        if needs_publish and not skipped:
            detail = _run_publish(publish, store, result)
            if detail is None:
                return "publish failed"
            skipped = detail
            if not skipped:
                remember_publish_result(state, store.path, old, new)
        local = "was left local" if skipped else "was published"
        left, error = _held_by(store.path, old)
        if error is not None:
            result.warnings.append(f"{where} {local} but FAILED to re-read: {error}")
            break
        if not left:
            if skipped:
                remember_publish_result(state, store.path, old, new, skipped="remote read-only")
            break
        fresh = [issue for issue in left if issue not in tried]
        if len(fresh) < len(left) or round_ == PUBLISH_CONVERGE_ROUNDS:
            result.warnings.append(f"{where} {local} but still holds {', '.join(left)} on {old}: NOT converged")
            break
        tried.update(fresh)
        remember(state, store.path, old, new, fresh, pending=bool(skipped))
        more, commented, reassigned = _rekey_store(old, new, _Store(store.path, issues=fresh), result)
        changed += more
        needs_publish = bool(more or commented)
        if not (skipped or needs_publish) and reassigned == len(fresh):
            remember_publish_result(state, store.path, old, new, skipped="no changes")
    outcome = "publish skipped" if skipped else "published"
    result.moves.append(PlannedMove("beads store", str(store.path), skipped or f"{changed} re-keyed", outcome))
    return outcome


def _run_publish(
    publish: _hooks.BeadsPublish | _hooks.HookConfigError, store: _Store, result: MigrationResult
) -> str | None:
    """Return empty text on success, a skip reason for read-only remotes, or None on failure.

    A timeout stops only the command itself: a process it started may still be publishing, and
    is left to finish, because the next run's publish is safe to repeat.
    """
    where = f"beads store {store.path}"
    if isinstance(publish, _hooks.HookConfigError):
        result.moves.append(PlannedMove("beads store", str(store.path), _one_line(str(publish)), "publish failed"))
        result.warnings.append(f"{where} publish FAILED: {_one_line(str(publish))}")
        return None
    env = {k: v for k, v in os.environ.items() if k not in ("BEADS_DIR", "BEADS_DB")}
    command = _hooks.publish_command(publish.argv, store.path)
    seconds = f"{publish.timeout_s:g} s"
    try:
        ran = subprocess.run(
            command,
            cwd=store.path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=publish.timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result.moves.append(PlannedMove("beads store", str(store.path), f"timed out after {seconds}", "publish failed"))
        result.warnings.append(
            f"{where} publish FAILED (timed out after {seconds}): {_one_line(' '.join(command))} -- a push it started may still"
            " be running; re-run the same migrate-session command once it ends, or raise timeout_s in the publish file"
        )
        return None
    except OSError as exc:
        result.moves.append(PlannedMove("beads store", str(store.path), "could not start", "publish failed"))
        result.warnings.append(f"{where} publish FAILED: could not start {command[0]}: {_one_line(str(exc))}")
        return None
    if ran.returncode != 0:
        output = _without_progress(f"{ran.stderr}\n{ran.stdout}")
        why = _one_line(output) or "(no output)"
        if remote_refuses_writes(output):
            return f"remote read-only or forbidden (exit {ran.returncode}): {why}"
        result.moves.append(PlannedMove("beads store", str(store.path), f"exit {ran.returncode}", "publish failed"))
        result.warnings.append(
            f"{where} publish FAILED (exit {ran.returncode}): {why} -- re-run the same migrate-session command"
        )
        return None
    return ""


def _append_ledger(state: Path, old: str, new: str, repo_root: Path, **fields: object) -> None:
    state.mkdir(parents=True, exist_ok=True)
    row = {
        "time": datetime.now(UTC).isoformat(),
        "old": old,
        "new": new,
        "repo": str(repo_root),
        "format": BASE_MIGRATION_FORMAT,
        **fields,
    }
    with (state / MIGRATION_LEDGER).open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps(row, sort_keys=True) + "\n")
        ledger.flush()
        os.fsync(ledger.fileno())


def archive_dir(state: Path, old: str, new: str) -> Path:
    """Today's archive directory for the pair: see :data:`MIGRATION_ARCHIVE`."""
    return state / MIGRATION_ARCHIVE / datetime.now(UTC).strftime("%Y-%m-%d") / f"{old}-to-{new}"


def _archive_target(directory: Path, name: str) -> Path:
    """``directory / name``, or the first ``name.N`` free there: an archived file is never replaced."""
    target = directory / name
    index = 1
    while os.path.lexists(target):
        target = directory / f"{name}.{index}"
        index += 1
    return target


def _archive_file(source: Path, directory: Path) -> Path:
    """Move ``source`` into ``directory`` under a free name; returns where it now is."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _archive_target(directory, source.name)
    shutil.move(str(source), str(target))
    return target


def _record_archived(state: Path, old: str, new: str, repo_root: Path, archived: list[dict]) -> None:
    """One bookkeeping row naming each file this run archived: ``{part, source, archive, kept}``."""
    if archived:
        _append_ledger(state, old, new, repo_root, archived=archived, archive_recorded=True)


def bookkeeping_row(row: dict) -> bool:
    """Whether a ledger row only records a migration's bookkeeping.

    None of them is a migration, so none makes a pair pending or recorded.
    """
    return "accepted_kept_holds" in row or any(
        row.get(key) is True
        for key in ("context_announced", "transcripts_recorded", "archive_recorded", "deferred_recorded")
    )


def _record_migration(
    state: Path, old: str, new: str, repo_root: Path, new_wt: Path, transcripts: list[str] | None = None
) -> None:
    _append_ledger(state, old, new, repo_root, worktree=str(new_wt), transcripts=transcripts or [])


def moved_transcripts(new: str, state_dir: Path | None = None, *, old: str | None = None) -> set[str]:
    """Session ids of the transcripts this host's ledger records as moved by a migration to ``new``.

    The migration's own row lists the transcripts it carried, and a ``--finish`` appends a
    ``transcripts_recorded`` row for each it retitles that no row names yet, so a pair migrated
    before the ledger named transcripts gains the record on its next finish.
    """
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    moved: set[str] = set()
    for row in _ledger_rows(state):
        if row.get("new") != new or (old is not None and row.get("old") != old):
            continue
        ids = row.get("transcripts")
        if isinstance(ids, list):
            moved.update(item for item in ids if isinstance(item, str))
    return moved


def utc_instant(value: object) -> datetime | None:
    """``value`` as an aware UTC datetime when it is an ISO-8601 string, else ``None``."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def transcript_started(path: Path) -> datetime | None:
    """When ``path``'s first timestamped record was written, or ``None`` when none is readable."""
    try:
        with path.open("rb") as fh:
            for raw in fh:
                try:
                    record = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(record, dict) and isinstance(record.get("timestamp"), str):
                    return utc_instant(record["timestamp"])
    except OSError:
        pass
    return None


def _started_before_migration(project: Path, old: str, new: str, state: Path) -> list[str]:
    """Session ids of the transcripts in ``project`` that began before the pair's first migration row.

    A migration refuses while NEW's project directory exists, so a transcript there that began
    before the migration was carried from OLD's, and one a relaunch under NEW started began after
    it. Unlike an old title or path, the start survives a completed retitle. A row written by hand
    names no ``worktree`` and is not used; a transcript whose start cannot be read is not counted.
    """
    times = [
        utc_instant(row.get("time"))
        for row in _ledger_rows(state)
        if (row.get("old"), row.get("new")) == (old, new) and isinstance(row.get("worktree"), str)
    ]
    known = [at for at in times if at is not None]
    if not known or not project.is_dir():
        return []
    migrated_at = min(known)
    started = {path.stem: transcript_started(path) for path in sorted(project.glob("*.jsonl"))}
    return [stem for stem, at in started.items() if at is not None and at < migrated_at]


def _record_moved_transcripts(state: Path, old: str, new: str, repo_root: Path, transcripts: list[str]) -> None:
    unrecorded = sorted(set(transcripts) - moved_transcripts(new, state, old=old))
    if unrecorded:
        _append_ledger(state, old, new, repo_root, transcripts=unrecorded, transcripts_recorded=True)


def _ledger_rows(state: Path) -> list[dict]:
    rows: list[dict] = []
    with contextlib.suppress(OSError):
        for line in (state / MIGRATION_LEDGER).read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(json.JSONDecodeError):
                row = json.loads(line)
                if isinstance(row, dict):
                    rows.append(row)
    return rows


def kept_hold_acceptances(state: Path, old: str, new: str, repo: Path) -> dict[str, dict]:
    """The latest acceptance for each old path, scoped to the recorded pair and its home repo."""
    found: dict[str, dict] = {}
    for row in _ledger_rows(state):
        if (row.get("old"), row.get("new"), row.get("repo")) != (old, new, str(repo)):
            continue
        records = row.get("accepted_kept_holds")
        if isinstance(records, list):
            for record in records:
                if isinstance(record, dict) and isinstance(record.get("old_path"), str):
                    found[record["old_path"]] = record
        elif not (row.get("finished") or bookkeeping_row(row)):
            found.clear()  # A later migration of the same pair starts fresh.
    return found


def _hold_inventory(container: Path, hold: Path) -> str:
    """Fingerprint the container's entries and the acknowledged checkout's own files."""
    digest = hashlib.sha256()
    pending = [container]
    while pending:
        directory = pending.pop()
        for child in sorted(directory.iterdir()):
            info = child.lstat()
            entry = (
                str(child.relative_to(container)),
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
            digest.update(json.dumps(entry).encode())
            if stat.S_ISDIR(info.st_mode) and (child == hold or directory != container):
                pending.append(child)
    return digest.hexdigest()


def _hold_snapshot(source: Path, dest: Path) -> dict | None:
    """Identify both linked checkouts and snapshot the contents relevant to the hold."""
    heads = []
    containers = []
    try:
        for path in (source, dest):
            if path.resolve(strict=True) != path or not (path / ".git").is_file():
                return None
            result = _git(path, "rev-parse", "--show-toplevel", "HEAD")
            lines = result.stdout.splitlines()
            if result.returncode or len(lines) != 2 or Path(lines[0]).resolve() != path:
                return None
            heads.append(lines[1])
            containers.append(_hold_inventory(path.parent, path))
    except (OSError, RuntimeError):
        return None
    return {
        "slot": source.name,
        "old_path": str(source),
        "new_path": str(dest),
        "old_head": heads[0],
        "new_head": heads[1],
        "old_container": containers[0],
        "new_container": containers[1],
    }


def _plan_kept_holds(
    plan: _agents.AgentPlan, result: MigrationResult, repo: Path, state: Path, requested: tuple[str, ...]
) -> tuple[list[dict] | None, dict[str, str]]:
    """Account for current ledger matches, and validate every newly requested slot before writing."""
    from .session_migrate_status import command_line, finish_command

    collisions = {
        e.worktree: e
        for e in plan.entries
        if e.worktree and e.dest and e.path_collision and e.worktree.parent in plan.containers
    }
    if requested and not collisions:
        return None, {}
    selected: set[Path] = set()
    for name in requested:
        matches = [path for path in collisions if name in (path.name, str(path))]
        if not matches:
            raise MigrationError(f"{name} is not colliding in this migration")
        if len(matches) > 1:
            raise MigrationError(f"{name} is ambiguous; give the old worktree path: {', '.join(map(str, matches))}")
        selected.add(matches[0])

    recorded = kept_hold_acceptances(state, result.old, result.new, repo)
    additions: list[dict] = []
    commands: dict[str, str] = {}
    kept_destinations: set[Path] = set()
    for source, entry in collisions.items():
        dest = entry.dest
        assert dest is not None
        snapshot = None
        if entry.registered_destination and entry.held_by is None:
            if source in selected or str(source) in recorded:
                snapshot = _hold_snapshot(source, dest)
            name = str(source) if sum(path.name == source.name for path in collisions) > 1 else source.name
            command = finish_command(result.old, result.new, repo)
            commands[str(source)] = f"{command} --accept-kept-hold {command_line([name])}"
        if source in selected and snapshot is None:
            raise MigrationError(
                f"cannot accept {source} -> {dest}; need two readable registered worktrees and no live old hold"
            )
        if snapshot is None:
            continue
        current = snapshot == recorded.get(str(source))
        if not current and source not in selected:
            continue
        if not current:
            additions.append(snapshot)
        verb = "would accept" if result.dry_run and not current else "accepted"
        entry.keep_action = f"kept ({verb}: {source.name})"
        kept_destinations.add(dest)

    # A destination can also have a recovery step for its branch, metadata or venv.
    plan.entries[:] = [e for e in plan.entries if e.worktree is not None or e.dest not in kept_destinations]
    plan.markers[:] = [m for m in plan.markers if Path(m.value) not in kept_destinations]
    return additions, commands


def migration_recorded(old: str, new: str, state_dir: Path | None = None) -> bool:
    """Whether this host already records a migration from ``old`` to ``new``."""
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    return any(
        row.get("old") == old and row.get("new") == new and not row.get("finished") and not bookkeeping_row(row)
        for row in _ledger_rows(state)
    )


def recorded_migrations(state_dir: Path | None = None) -> list[tuple[str, str, Path]]:
    """``(old, new, repo)`` for each pair this host's ledger records, with the pair's latest repo.

    A row without a string ``old``, ``new`` and ``repo`` names no slot and is skipped.
    """
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    pairs: dict[tuple[str, str], Path] = {}
    for row in _ledger_rows(state):
        old, new, repo = row.get("old"), row.get("new"), row.get("repo")
        if isinstance(old, str) and isinstance(new, str) and isinstance(repo, str):
            pairs[(old, new)] = Path(repo)
    return [(old, new, repo) for (old, new), repo in pairs.items()]


def _pending_context_rows(new: str, state: Path) -> list[dict]:
    """Initial migration rows for ``new`` without a later context-announcement row."""
    pending: dict[tuple[str, str], dict] = {}
    for row in _ledger_rows(state):
        old, repo = row.get("old"), row.get("repo")
        if row.get("new") != new or not isinstance(old, str) or not isinstance(repo, str):
            continue
        key = (old, repo)
        if row.get("context_announced") is True:
            pending.pop(key, None)
        elif isinstance(row.get("worktree"), str):
            pending[key] = row
    return list(pending.values())


def _migration_context(row: dict) -> str:
    old, new = str(row["old"]), str(row["new"])
    repo = Path(str(row["repo"]))
    old_wt = repo / ".worktrees" / old
    new_wt = Path(str(row.get("worktree") or repo / ".worktrees" / new))
    return (
        f"Your session name changed from {old} to {new}.\n"
        f"Your worktree moved from {old_wt} to {new_wt}.\n"
        f"Your branch changed from wt-{old} to wt-{new}.\n"
        f"Your task namespace changed from {old} to {new}.\n"
        "Continue using the new name and paths."
    )


def queue_migration_context(new: str, tmux_session: str, state_dir: Path | None = None) -> tuple[int, list[str]]:
    """Append each unannounced migration to the existing resume prompt, once.

    The prompt file is the channel the session supervisor already delivers after a
    resume. Failures are returned as warnings so launch remains available.
    """
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    rows = _pending_context_rows(new, state)
    if not rows:
        return 0, []
    prompt = state / f"cc-resume-prompt-{tmux_session}"
    warnings: list[str] = []
    try:
        current = prompt.read_text(encoding="utf-8") if prompt.is_file() else ""
        messages = [_migration_context(row) for row in rows]
        additions = [message for message in messages if message not in current]
        if additions:
            separator = "\n\n" if current and not current.endswith("\n\n") else ""
            content = current + separator + "\n\n".join(additions) + "\n"
            state.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=state, delete=False) as handle:
                handle.write(content)
                temp = Path(handle.name)
            try:
                replace_file(temp, prompt)
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
    except OSError as exc:
        return 0, [f"migration context for {new} was not queued: {exc}"]
    recorded = 0
    for row in rows:
        try:
            _append_ledger(state, str(row["old"]), new, Path(str(row["repo"])), context_announced=True)
            recorded += 1
        except OSError as exc:
            warnings.append(f"migration context for {row['old']} -> {new} was queued but not recorded: {exc}")
    return recorded, warnings


def pending_finishes(new: str, state_dir: Path | None = None) -> list[tuple[str, Path]]:
    """``(old, repo)`` for each migration to ``new`` this host records with no later ``finished`` row.

    The ledger is append-only: a completed ``--finish`` appends ``"finished": true`` for its
    pair rather than rewriting the migration's row, and a later migration of the same pair
    makes it pending again. A row without a ``repo`` names no slot to finish and is skipped.
    """
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    pending: dict[str, Path] = {}
    for row in _ledger_rows(state):
        old, repo = row.get("old"), row.get("repo")
        if row.get("new") != new or not isinstance(old, str) or not isinstance(repo, str):
            continue
        if bookkeeping_row(row):
            continue
        if row.get("finished") is True:
            pending.pop(old, None)
        else:
            pending[old] = Path(repo)
    return list(pending.items())


def _migration_evidence(old: str, new: str, state: Path) -> str | None:
    """This host's migration-ledger row naming exactly the pair ``(old, new)``, or ``None``.

    A Beads assignee carries no host, and other machines' sessions share the stores, so a
    ``--finish`` re-keys only on a record that names both names. Session metadata or a
    registry entry binding ``new`` to its slot never names ``old``, so neither counts: a
    migration run before the ledger existed gets its row written by hand, from the
    migrating session's own record.
    """
    if any((row.get("old"), row.get("new")) == (old, new) for row in _ledger_rows(state)):
        return f"{state / MIGRATION_LEDGER} records it"
    return None


def rekey_beads(
    repo_root: Path,
    old: str,
    new: str,
    *,
    dry_run: bool = False,
    state_dir: Path | None = None,
    projects_dir: Path | None = None,
    progress: Progress | None = None,
) -> MigrationResult:
    """Re-key only the Beads issues still on ``old``, for a migration this host records.

    The rest of :func:`finish_session` refuses while either session runs, because it moves
    their transcripts and task files. Re-keying touches neither, and ``--if-assignee`` keeps
    it from taking an issue someone picked up meanwhile, so this runs with ``new`` live.
    Without this host's ledger row for the pair it lists the issues and changes nothing.
    """
    repo_root = repo_root.resolve()
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    projects = (projects_dir if projects_dir is not None else _config._get_projects_dir()).resolve()
    result = MigrationResult(
        old=old,
        new=new,
        old_worktree=repo_root / ".worktrees" / old,
        new_worktree=repo_root / ".worktrees" / new,
        dry_run=dry_run,
    )
    evidence = _migration_evidence(old, new, state)
    if evidence:
        result.moves.append(PlannedMove("migration record", evidence, "", "report"))
    beads = _plan_beads(old, new, _stores(projects, repo_root), state, progress, projects_dir=projects)
    held = "" if evidence else f"this host holds no record that {old} was migrated to {new} here"
    _describe_beads(old, new, beads, result, held=held)
    if evidence and not dry_run:
        _apply_beads(old, new, beads, result, progress)
    return result


def _job_record(path: Path) -> dict | None:
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return job if isinstance(job, dict) else None


def plan_job_names(project: Path, old: str, new: str, home: Path) -> list[PlannedMove]:
    """Claude Code's job record of each transcript in ``project`` still naming ``old``.

    Claude Code keeps ``<home>/jobs/<first 8 characters of the session id>/state.json`` for a
    session it ran in the background, and renames a resumed session to that record's
    user-set name whatever ``--name`` the launch passed. A record left naming ``old`` therefore
    sends the migrated session back to ``old``. A record that names another session id is left
    alone, since two sessions can share the short id.
    """
    moves = []
    for path in sorted(project.glob("*.jsonl")) if project.is_dir() else []:
        record = home / "jobs" / path.stem[:8] / "state.json"
        job = _job_record(record)
        if job is None or path.stem not in (job.get("sessionId"), job.get("resumeSessionId")):
            continue
        name = job.get("name")
        if is_copy_title(name, old):
            moves.append(PlannedMove("job name", str(record), f"{name} -> {new}{name[len(old) :]}", "rewrite"))
    return moves


def apply_job_name(record: Path, old: str, new: str) -> str | None:
    """Rename the job record at ``record`` from ``old`` to ``new``; a warning when it is NOT renamed."""
    try:
        before = record.read_bytes()
        job = json.loads(before)
        name = job.get("name")
        if not is_copy_title(name, old):
            return None
        job["name"] = f"{new}{name[len(old) :]}"
        _write_migration_file(record, json.dumps(job, indent=2, ensure_ascii=False).encode(), expected=before)
    except (OSError, ValueError, AttributeError, MigrationError) as exc:
        return f"job name {record} was NOT renamed to {new}: {_one_line(str(exc))}"
    return None


#: The part each Agent-tool sub-agent record repointed at a moved worktree is reported under.
SUBAGENT_RECORD = "sub-agent record"
#: The part each Claude Code background-job record repointed at a moved worktree is reported under.
JOB_RECORD = "job record"
#: The fields of ``<session id>/subagents/agent-<id>.meta.json`` naming the sub-agent's worktree.
_SUBAGENT_PATH_KEYS = ("worktreePath", "inheritedWorktreePath")


def _under(value: str, root: str) -> bool:
    return value == root or (value.startswith(root) and value[len(root)] in ("/", "\\"))


@dataclass
class _MovedPaths:
    """Where each path this migration moves, or an earlier one moved, now lives.

    ``pairs`` are exact moves: the slot and each agent worktree this run moves. ``containers``
    pair each repo's ``<old>-agents`` with ``<new>-agents``: a path under a leaf the first no
    longer holds and the second does was moved by an earlier run. Anything else did not move.
    """

    pairs: list[tuple[str, str]]
    containers: list[tuple[Path, Path]]

    def root(self, value: object) -> tuple[str, str] | None:
        """``(old root, new root)`` of the move ``value`` lies under, or None when it did not move."""
        if not isinstance(value, str):
            return None
        for source, dest in self.pairs:
            if _under(value, source):
                return source, dest
        path = Path(value)
        for source, dest in self.containers:
            if source in path.parents:
                leaf = path.relative_to(source).parts[0]
                if (dest / leaf).is_dir() and not os.path.lexists(source / leaf):
                    return str(source / leaf), str(dest / leaf)
        return None

    def needles(self) -> list[bytes]:
        """Every moved root as a JSON file spells it, raw and escaped, for a byte search before any parse."""
        roots = [source for source, _dest in self.pairs] + [str(source) for source, _dest in self.containers]
        return list(dict.fromkeys(form.encode() for root in roots for form in (root, json.dumps(root)[1:-1])))

    def __call__(self, value: object) -> str | None:
        found = self.root(value)
        return found[1] + value[len(found[0]) :] if found and isinstance(value, str) else None


def _moved_paths(
    old: str, new: str, old_wt: Path, new_wt: Path, agent_plan: _agents.AgentPlan, repos: list[Path]
) -> _MovedPaths:
    pairs = [(str(e.worktree), str(e.dest)) for e in agent_plan.entries if e.worktree and e.dest and e.moves]
    containers = [(repo / ".worktrees" / f"{old}-agents", repo / ".worktrees" / f"{new}-agents") for repo in repos]
    return _MovedPaths([*pairs, (str(old_wt), str(new_wt))], containers)


@dataclass
class _RecordRewrite:
    """One Claude Code record still naming a moved path, and what it is rewritten to."""

    kind: str
    path: Path
    #: JSON fields set on a record file, ``{field: new value}``.
    fields: dict[str, str] = field(default_factory=dict)
    #: ``(old root, new root)`` of each cwd a transcript's lines record.
    roots: list[tuple[str, str]] = field(default_factory=list)
    indent: int | None = None

    def planned(self) -> PlannedMove:
        changes = [f"{key} = {value}" for key, value in self.fields.items()]
        changes += [f"cwd {source} -> {dest}" for source, dest in self.roots]
        return PlannedMove(self.kind, str(self.path), "; ".join(changes), "rewrite")


def _names_any(path: Path, needles: list[bytes]) -> bool:
    """Whether ``path``'s bytes hold any of ``needles``; a sub-agent transcript can run to hundreds of MB."""
    try:
        with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return any(data.find(needle) != -1 for needle in needles)
    except (OSError, ValueError):  # ValueError: an empty file cannot be mapped
        return False


def _transcript_roots(path: Path, moved: _MovedPaths) -> list[tuple[str, str]]:
    """The moves of every cwd ``path``'s lines record, in first-seen order."""
    needles = moved.needles()
    if not _names_any(path, needles):
        return []
    texts = [needle.decode() for needle in needles]
    found: dict[tuple[str, str], None] = {}
    with contextlib.suppress(OSError, UnicodeDecodeError), path.open(encoding="utf-8") as stream:
        for raw in stream:
            if not any(text in raw for text in texts):
                continue
            with contextlib.suppress(ValueError):
                record = json.loads(raw)
                if isinstance(record, dict):
                    for key in ("cwd", "originalCwd"):
                        root = moved.root(record.get(key))
                        if root:
                            found[root] = None
    return list(found)


def _plan_subagent_records(project: Path, moved: _MovedPaths) -> list[_RecordRewrite]:
    """Each Agent-tool sub-agent record under ``project``'s transcripts that names a moved path.

    Claude Code keeps ``<session id>/subagents/agent-<id>.meta.json``, whose ``worktreePath``
    or ``inheritedWorktreePath`` is the worktree a resume starts the sub-agent in, beside the
    sub-agent's transcript ``agent-<id>.jsonl``, whose lines record its cwd. A record naming a
    worktree that did not move is left alone.
    """
    if not project.is_dir():
        return []
    found: list[_RecordRewrite] = []
    for record in sorted(project.glob("*/subagents/agent-*.meta.json")):
        meta = _job_record(record)
        if meta is None:
            continue
        fields = {key: dest for key in _SUBAGENT_PATH_KEYS if (dest := moved(meta.get(key)))}
        if fields:
            found.append(_RecordRewrite(SUBAGENT_RECORD, record, fields=fields))
    for transcript in sorted(project.glob("*/subagents/agent-*.jsonl")):
        roots = _transcript_roots(transcript, moved)
        if roots:
            found.append(_RecordRewrite(SUBAGENT_RECORD, transcript, roots=roots))
    return found


def _plan_job_records(
    project: Path, old_pd: Path, new_pd: Path, moved: _MovedPaths, home: Path
) -> list[_RecordRewrite]:
    """Each Claude Code background-job record of the session still naming a moved path.

    A record ``jobs/<short id>/state.json`` is the session's when its ``sessionId`` or
    ``resumeSessionId`` is a transcript in ``project`` or its ``cwd`` lies in a moved worktree.
    Its ``cwd`` follows the move, and its ``linkScanPath``, the transcript Claude Code scans,
    follows the project directory the move renamed: OLD's own, or the one of the job's cwd.
    """
    sessions = {path.stem for path in project.glob("*.jsonl")} if project.is_dir() else set()
    found: list[_RecordRewrite] = []
    for record in sorted((home / "jobs").glob("*/state.json")):
        job = _job_record(record)
        if job is None:
            continue
        cwd = moved(job.get("cwd"))
        if cwd is None and not sessions & {job.get("sessionId"), job.get("resumeSessionId")}:
            continue
        fields = {"cwd": cwd} if cwd else {}
        link = job.get("linkScanPath")
        if isinstance(link, str):
            if _under(link, str(old_pd)):
                fields["linkScanPath"] = str(new_pd) + link[len(str(old_pd)) :]
            elif cwd and Path(link).parent == cc_project_dir(Path(job["cwd"]), home):
                fields["linkScanPath"] = str(cc_project_dir(Path(cwd), home) / Path(link).name)
        if fields:
            found.append(_RecordRewrite(JOB_RECORD, record, fields=fields, indent=2))
    return found


def _apply_record_rewrites(rewrites: list[_RecordRewrite], old_pd: Path, new_pd: Path, result: MigrationResult) -> None:
    """Rewrite each planned record, found under ``new_pd`` once OLD's project directory moved there."""
    for item in rewrites:
        path = item.path
        if not path.exists() and old_pd in path.parents:
            path = new_pd / path.relative_to(old_pd)
        try:
            for source, dest in item.roots:
                _rewrite_transcript_cwd(path, source, dest)
            if item.fields:
                before = path.read_bytes()
                record = json.loads(before)
                record.update(item.fields)
                separators = (",", ":") if item.indent is None else None
                data = json.dumps(record, indent=item.indent, ensure_ascii=False, separators=separators)
                _write_migration_file(path, data.encode(), expected=before)
        except (OSError, ValueError, AttributeError, MigrationError) as exc:
            result.warnings.append(f"{item.kind} {path} was NOT rewritten: {_one_line(str(exc))}")


def _start_session(
    repo_root: Path,
    old: str,
    new: str,
    *,
    dry_run: bool = False,
    claude_home: Path | None = None,
    state_dir: Path | None = None,
    proc_dir: Path | None = None,
    tmux_names: Callable[[], list[str]] | None = None,
    regenerate_script: Callable[[dict], str] | None = None,
    projects_dir: Path | None = None,
    new_is_reserved: bool = False,
    progress: Progress | None = None,
) -> MigrationResult:
    """Move the session in slot ``old`` to slot ``new``; see the module docstring.

    ``new`` ends in an index, or, with ``new_is_reserved``, in a human name the name
    registry already holds for it (``migrate-session --to-name`` reserves it first).

    ``regenerate_script`` turns a session-metadata dict into its wrapper script
    (the launcher's ``_engine_script_from_meta``); without it the old script is
    moved as-is and the next ``ai c`` rewrites it. Raises :class:`MigrationError`
    or :class:`LiveSessionError` before writing anything.
    """
    from .session import _current_branch, _registered_worktree_at, registered_worktrees

    repo_root = repo_root.resolve()
    home = claude_home if claude_home is not None else Path.home() / ".claude"
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()

    if old == new:
        raise MigrationError(f"{old!r} is already the session's name")
    from .session_naming import legacy_target_allowed, naming_refusal, validate_artifact_name, validate_session_text

    validate_session_text(new)
    registered = registered_worktrees(repo_root)
    old_wt = _registered_worktree_at(repo_root / ".worktrees" / old, registered)
    if old_wt is None:
        raise MigrationError(
            f"{repo_root / '.worktrees' / old} is not a registered worktree of {repo_root} -- nothing to "
            f"migrate. A session started outside `ai c` is brought into a slot with `ai adopt-session`."
        )
    new_wt = old_wt.parent / new
    if os.path.lexists(new_wt):
        raise MigrationError(f"{new_wt} already exists -- refusing to migrate onto it")
    nested = [w for w in registered if w != old_wt and old_wt in w.parents]
    if nested:
        raise MigrationError(
            f"{old_wt} contains other registered worktrees ({', '.join(str(w) for w in nested)}); moving it "
            f"would orphan their registrations. Move each out with `git worktree move` first."
        )
    projects = (projects_dir if projects_dir is not None else _config._get_projects_dir()).resolve()
    tmux = (tmux_names or _tmux_names)()
    home_slot = _migrated_home(repo_root, old_wt, new, home, projects)
    # Cleanup in another repository names the existing owning home, rather
    # than creating a home under the repository containing the leftover.
    validation_repo = _config._project_root(home_slot) if home_slot is not None else repo_root
    parsed = validate_artifact_name(
        new, validation_repo, reserved_name=new_is_reserved, allow_legacy=legacy_target_allowed(new, validation_repo)
    )
    if not parsed.suffix.isdigit() and not new_is_reserved:
        raise naming_refusal("session suffix", new, "a first name is reserved first: use --to-name instead")
    if home_slot is not None:
        return clean_leftovers(
            repo_root,
            old,
            new,
            old_wt,
            home_slot,
            dry_run=dry_run,
            home=home,
            state=state,
            proc_dir=proc_dir,
            tmux=tmux,
            projects_dir=projects,
        )
    _refuse_live(old, new, old_wt, new_wt, home, proc_dir, tmux)
    live_cwds = [(s.pid, Path(s.cwd).resolve(strict=False)) for s in live_sessions(home, proc_dir) if s.cwd]
    with timed(progress, "other repos", f"looking for slots and agent worktrees named {old}"):
        leftovers = _plan_leftovers(
            old, new, _agents._repos(projects, repo_root)[1:], home=home, state=state, proc_dir=proc_dir, tmux=tmux
        )
        agent_plan = _agents.plan_agents(
            old,
            new,
            projects_dir=projects,
            slot_repo=repo_root,
            old_wt=old_wt,
            new_wt=new_wt,
            live_cwds=live_cwds,
            claude_home=home,
        )
    old_pd, new_pd = cc_project_dir(old_wt, home), cc_project_dir(new_wt, home)
    if new_pd.exists():
        raise MigrationError(f"Claude Code project directory {new_pd} already exists -- refusing to merge into it")

    result = MigrationResult(old=old, new=new, old_worktree=old_wt, new_worktree=new_wt, dry_run=dry_run)
    moves = result.moves
    moves.append(PlannedMove("worktree", str(old_wt), str(new_wt)))
    has_venv = (old_wt / ".venv").is_dir()
    if has_venv:
        moves.append(PlannedMove("virtual environment", str(old_wt / ".venv"), str(new_wt / ".venv"), "rewrite"))
    slot_record = stale_checkout_record(old_wt / ".venv", old_wt)
    if slot_record is not None:
        moves.append(PlannedMove("venv back-pointer", str(slot_record), str(new_wt), "rewrite"))
    slot_links = _links.scan([(old_wt, new_wt)], agent_plan.link_pairs)
    moves += [PlannedMove(*line) for line in _links.describe(slot_links)]

    # The canonical branch is renamed whether the slot has it checked out or parks it
    # while a topic branch is checked out: either way it still names the old session.
    old_branch, new_branch = f"wt-{old}", f"wt-{new}"
    branch_plan = rename_branch_anchored(repo_root, old_branch, new_branch, dry_run=True)
    if not branch_plan.tip:
        new_branch = None
    elif not branch_plan.ok:
        keeper = "the worktree keeps branch" if _current_branch(old_wt) == old_branch else "it keeps the name"
        result.warnings.append(f"branch FAILED: {branch_plan.error}, so {keeper} {old_branch}")
        new_branch = None
    else:
        moves.append(PlannedMove("branch", old_branch, new_branch))
        moves.append(PlannedMove("branch anchor", branch_plan.anchor, branch_plan.tip, "write"))
    home_ownership = _agents.plan_worktree_ownership(
        repo_root,
        old_wt,
        new_wt,
        old,
        new,
        old_branch,
        new_branch,
    )
    moves += [PlannedMove(*line) for line in _agents.describe_worktree_ownership(home_ownership)]
    slot_renames = {**agent_plan.renames(repo_root), **({old_branch: new_branch} if new_branch else {})}
    markers = _session_home_markers(repo_root, old_wt)
    for key, _value in markers:
        moves.append(
            PlannedMove("session-home marker", key, f"{_agents.renamed_key(key, slot_renames)} = {new_wt}", "rewrite")
        )
    moves += [PlannedMove(*line) for line in _agents.describe(agent_plan)]

    try:
        registry_entries = move_canonical_worktree(old_wt, new_wt, old, new, dry_run=True)
    except CanonicalWorktreeRegistryError as exc:
        raise MigrationError(f"{exc} -- the moved worktree would lose its protection, so refusing") from exc
    if registry_entries:
        moves.append(
            PlannedMove("canonical registry", str(get_canonical_worktree_registry_path()), str(new_wt), "rewrite")
        )

    transcripts = sorted(old_pd.glob("*.jsonl")) if old_pd.is_dir() else []
    titled = [path for path in transcripts if old in transcript_titles(path)]
    named = [path for path in transcripts if path in titled or old in transcript_agent_names(path)]
    if old_pd.is_dir():
        moves.append(PlannedMove("project dir", str(old_pd), str(new_pd)))
        for path in named:
            moves.append(PlannedMove("transcript title", path.name, f"{old} -> {new}", "rewrite"))
    else:
        result.warnings.append(f"no Claude Code project directory at {old_pd}; there is no transcript to carry")
    job_moves = plan_job_names(old_pd, old, new, home)
    moves += job_moves
    moved = _moved_paths(old, new, old_wt, new_wt, agent_plan, _agents._repos(projects, repo_root))
    records = _plan_subagent_records(old_pd, moved) + _plan_job_records(old_pd, old_pd, new_pd, moved, home)
    moves += [record.planned() for record in records]

    state_moves = _plan_state(old, new, state)
    moves += state_moves
    map_moves = _plan_session_maps(old, new, home, state)
    moves += map_moves
    iterm2_moves = _plan_iterm2(old, new, old_wt)
    moves += iterm2_moves
    launcher_moves = _plan_launch_logs(old, new, state) + _plan_chief(old, new, tmux, result)
    moves += launcher_moves

    project_dirs = [(cc_project_dir(repo_root, home), None), (old_pd, new_pd)]
    held_moves = _plan_held_output(old, new, project_dirs)
    moves += held_moves
    memory_moves, index_moves = _plan_memory(old, new, project_dirs, _session_names(home, repo_root, old, new))
    moves += memory_moves + index_moves
    lock_moves = _plan_slot_lock(repo_root, old)
    moves += lock_moves

    _plan_task_rekey(old, new, home, result, state)
    hooks = _plan_hooks(old, new, repo_root, moves, progress=progress)
    beads = _plan_beads(old, new, _stores(projects, repo_root), state, progress, projects_dir=projects)
    _describe_beads(old, new, beads, result)
    others = {"home": home, "state": state, "proc_dir": proc_dir, "tmux": tmux, "repo_root": repo_root}
    if dry_run:
        _clean_other_repos(result, leftovers, agent_plan, live_cwds, **others)
        return result

    # Record intent before Git can move a topic-branch checkout. Its branch alone
    # cannot prove the original session after an interruption during the move.
    from .session_migrate_tasks import remember

    remember(result.task_intent, state)
    _record_migration(state, old, new, repo_root, new_wt, [path.stem for path in named])
    moved, why = move_worktree(repo_root, old_wt, new_wt)
    if not moved:
        if old_wt.exists() or not new_wt.exists():
            raise MigrationError(f"git worktree move failed, nothing was migrated: {why}")
        raise MigrationError(f"the worktree moved but is not usable yet, so nothing else was migrated: {why}")
    if has_venv:
        # A moved environment still names the old path in its scripts and config; rewriting the
        # path is offline and idempotent, unlike a reinstall, which fails on a pinned source path.
        # A failure here is a warning only: the worktree itself moved, and re-running relocates it.
        try:
            relocate_venv(new_wt / ".venv", old_wt, new_wt)
        except OSError as exc:
            result.warnings.append(
                f"virtual environment FAILED: {new_wt / '.venv'} still names the old path ({_one_line(str(exc))}); recreate it "
                f"with `uv sync --reinstall`"
            )
    if slot_record is not None:
        try:
            repoint_checkout_record(slot_record, old_wt, new_wt)
        except (OSError, UnicodeDecodeError) as exc:
            result.warnings.append(f"venv back-pointer {slot_record} FAILED to name {new_wt}: {_one_line(str(exc))}")
    result.warnings += _links.apply(slot_links)
    if new_branch:
        renamed = rename_branch_anchored(repo_root, old_branch, new_branch)
        if not renamed.ok:
            anchored = _git(repo_root, "rev-parse", "--verify", "--quiet", renamed.anchor).returncode == 0
            kept = f"; the tip stays anchored at {renamed.anchor}" if anchored else ""
            result.warnings.append(f"branch rename to {new_branch} FAILED: {renamed.error}{kept}")
            new_branch = None
    result.warnings += _agents.apply_worktree_ownership(home_ownership, new_branch or old_branch)
    agent_renames, agent_warnings = _agents.apply_agents(agent_plan)
    result.warnings += agent_warnings
    slot_renames = {**agent_renames.get(repo_root, {}), **({old_branch: new_branch} if new_branch else {})}
    for key, _value in markers:
        _git(repo_root, "config", _agents.renamed_key(key, slot_renames), str(new_wt))
    move_canonical_worktree(old_wt, new_wt, old, new, dry_run=False)

    # Renamed inside the old project dir, before it moves, so a held-output file of the
    # slot travels under its new name with the directory.
    for item in [m for m in held_moves if m.action == "move"]:
        source = Path(item.source)
        source.rename(source.with_name(Path(item.dest).name))
    _apply_memory(memory_moves, index_moves, result)
    _remove_stale_locks(lock_moves)

    if old_pd.is_dir():
        old_pd.rename(new_pd)
        for path in sorted(new_pd.glob("*.jsonl")):
            _rewrite_transcript_cwd(path, str(old_wt), str(new_wt))
            if path.name in {t.name for t in named}:
                retitle_transcript(path, old, new)
            neutralise_worktree_state(path, new_wt)
    for item in job_moves:
        warning = apply_job_name(Path(item.source), old, new)
        if warning:
            result.warnings.append(warning)
    _apply_record_rewrites(records, old_pd, new_pd, result)

    _apply_task_rekey(old, new, home, result, state, repo_root)
    _apply_state(state_moves, old, new, state, repo_root, regenerate_script, result)
    _remove_stale_locks(state_moves)
    _apply_session_maps(map_moves, old, new, home, state)
    if iterm2_moves:
        _apply_iterm2(old, new, old_wt, new_wt)
    _apply_launch_logs(launcher_moves, result)
    _apply_chief(launcher_moves, old, new)
    _run_live_hooks(hooks, old, new, repo_root, result, state, progress)
    _clean_other_repos(result, leftovers, agent_plan, live_cwds, **others)
    _apply_beads(old, new, beads, result, progress)
    result.warnings += _links.check([new_wt, *agent_plan.moved_trees()], agent_plan.link_pairs)

    if titled:
        result.resolved = probe_resolves(new_wt, new, home)
        if result.resolved is None:
            result.warnings.append(
                f"post-migrate check FAILED: `ai c` in {new_wt} resolves no transcript titled {new!r}"
            )
    return result


def _plan_task_rekey(
    old: str, new: str, home: Path, result: MigrationResult, state: Path, *, hold_commands: dict[str, str] | None = None
) -> None:
    """Plan the task-namespace and resume-tree rekey.

    A namespace conflict is a warning. A resume artifact NEW already holds its own copy of is
    planned as an archive of OLD's copy (:data:`ARCHIVE_PLANNED`), never a re-key over NEW's.
    """
    old_ns = home / "tasks" / old
    result.task_moves, result.resume_moves = rekey_name_artifacts(
        new, task_namespaces=[old], resume_keys=[old], claude_home=home, dry_run=True
    )
    from .session_migrate_tasks import plan

    result.task_moves, result.task_intent = plan(old, new, home, state, resuming=not result.old_worktree.exists())
    if old_ns.is_dir():
        leftover = _namespace_leftovers(old_ns, {m.source.name for m in result.task_moves})
        if leftover:
            result.moves.append(
                PlannedMove("task namespace", str(old_ns), f"holds {', '.join(leftover)}", "left in place")
            )
        else:
            result.moves.append(PlannedMove("task namespace", str(old_ns), "", "removed after rekey"))
    worktree_conflicts = []
    for item in result.moves:
        if item.action == "conflict":
            warning = f"{item.kind} {item.source} was NOT moved: {item.dest} already exists"
            if item.kind == "agent worktree":
                if command := (hold_commands or {}).get(item.source):
                    warning += f"; to keep both, run `{command}`"
                worktree_conflicts.append(warning)
            else:
                result.warnings.append(warning)
    if worktree_conflicts:
        result.warnings.append("; ".join(worktree_conflicts))
    archive = archive_dir(state, old, new) / "resume"
    for conflict in [m for m in result.resume_moves if m.action == "conflict"]:
        target = _archive_target(archive / conflict.source.parent.name, conflict.source.name)
        result.moves.append(PlannedMove("resume", str(conflict.source), str(target), ARCHIVE_PLANNED))
    result.resume_moves = [m for m in result.resume_moves if m.action != "conflict"]


def _apply_task_rekey(
    old: str, new: str, home: Path, result: MigrationResult, state: Path, repo_root: Path, *, tasks: bool = True
) -> None:
    """Re-key the resume tree and, unless ``tasks`` is false, merge OLD's task namespace into NEW's."""
    old_ns, new_ns = home / "tasks" / old, home / "tasks" / new
    hwm = _highwatermark(old_ns)
    from .session_migrate_tasks import apply

    if tasks:
        apply(result.task_moves, result.task_intent, state)
    _tasks, result.resume_moves = rekey_name_artifacts(
        new, task_namespaces=[], resume_keys=[old], claude_home=home, dry_run=False
    )
    archive = archive_dir(state, old, new) / "resume"
    archived = []
    for conflict in [m for m in result.resume_moves if m.action == "conflict"]:
        target = _archive_file(conflict.source, archive / conflict.source.parent.name)
        archived.append(
            {"part": "resume", "source": str(conflict.source), "archive": str(target), "kept": str(conflict.dest)}
        )
    result.resume_moves = [m for m in result.resume_moves if m.action != "conflict"]
    result.moves = [m for m in result.moves if (m.kind, m.action) != ("resume", ARCHIVE_PLANNED)]
    result.moves += [PlannedMove("resume", row["source"], row["archive"], ARCHIVE_DONE) for row in archived]
    _record_archived(state, old, new, repo_root, archived)
    if not tasks:
        return
    if result.task_moves or hwm:
        top = max([hwm, _highwatermark(new_ns), *(int(m.dest.stem) for m in result.task_moves)])
        new_ns.mkdir(mode=0o700, parents=True, exist_ok=True)
        (new_ns / ".highwatermark").write_text(str(top), encoding="utf-8")
    if old_ns.is_dir():
        leftover = _namespace_leftovers(old_ns, set())
        if leftover:
            result.warnings.append(f"task namespace {old_ns} left in place: it still holds {', '.join(leftover)}")
        else:
            for name in _NAMESPACE_BOOKKEEPING:
                (old_ns / name).unlink(missing_ok=True)
            for lock in [p for p in old_ns.iterdir() if _idle_task_watcher_lock(p)]:
                lock.unlink(missing_ok=True)
            old_ns.rmdir()


def _run_live_hooks(
    hooks: list[_hooks.Hook],
    old: str,
    new: str,
    repo_root: Path,
    result: MigrationResult,
    state: Path,
    progress: Progress | None = None,
) -> None:
    result.moves += [
        PlannedMove(f"hook {hook.name}", "", "", "already done") for hook in hooks if hook.status == "done"
    ]
    archived = []
    for run in _hooks.run_hooks(hooks, old, new, cwd=repo_root, progress=progress):
        kind = f"hook {run.hook.name}"
        result.moves.append(PlannedMove(kind, "", "", "apply"))
        paths = _hooks.archived_paths(run)
        result.moves += [PlannedMove(kind, line, "", "report") for line in run.lines if line not in paths.values()]
        result.moves += [PlannedMove(kind, path, "", ARCHIVE_DONE) for path in paths]
        archived += [{"part": kind, "archive": path} for path in paths]
        if not run.ok:
            result.warnings.append(_hooks.failure_warning(run))
    _record_archived(state, old, new, repo_root, archived)


def finish_session(
    repo_root: Path,
    old: str,
    new: str,
    *,
    dry_run: bool = False,
    claude_home: Path | None = None,
    state_dir: Path | None = None,
    proc_dir: Path | None = None,
    tmux_names: Callable[[], list[str]] | None = None,
    projects_dir: Path | None = None,
    regenerate_script: Callable[[dict], str] | None = None,
    record_finish: bool = True,
    progress: Progress | None = None,
    accept_kept_hold: tuple[str, ...] = (),
) -> MigrationResult:
    """Finish a migration whose slot already moved to ``new``: every leftover still named ``old``.

    For a session migrated before a step existed, or one whose agent worktree a live process
    held at the time. Runs every planner of :func:`migrate_session` that is keyed by the old
    name and is safe to repeat: agent worktrees, branches, containers and markers; the
    launcher's state, maps and locks; held-output and memory files in the repo's and the
    slot's project directories; the task namespace and resume tree; every external hook; and
    the Beads issues still on ``old``, only when :func:`_migration_evidence` finds this host's
    record of the migration. A live OLD session refuses a writing run, which raises
    :class:`LiveSessionError` before writing anything. A live NEW session (a process named NEW
    or inside NEW's slot, or a tmux session hosting NEW) does not: the run does every step
    except those of :data:`LIVE_SESSION_KINDS`, which write the files the running session holds
    open, and marks each of those :data:`DEFERRED`. On this host's record of the migration it
    then appends a ``deferred_recorded`` row naming the deferred parts, unless the latest such
    row already names exactly them, so a later launch reports
    them once (:func:`noted_deferral`), and the run fails so that a finish after NEW stops does
    the rest. A ``dry_run`` plans the same way and names the live session on its first line and
    in ``result.live``. Raises :class:`MigrationError` before writing anything.
    A hook that refuses its ``--dry-run`` does not refuse the finish: it is skipped and reported
    as pending, the rest still runs, and the run fails so that a re-run retries it. On this
    host's record of the migration, each transcript it retitles, or that began before the pair's
    migration row (:func:`_started_before_migration`), and that no ledger row names yet is
    recorded in a ``transcripts_recorded`` row, a finished pair included, so the resume prefers
    it. A writing run with ``record_finish`` then re-plans the pair
    (:func:`ai_cli.session_migrate_status.verify`): only an empty re-plan appends the pair's
    ``finished`` row, with ``verified: true``; anything left is named in a ``NOT finished``
    warning and the run fails. Each slow step (every hook's dry run and live run, every Beads
    store's read, re-key and publish, the scan of other repos and the verify re-plan) is
    reported through ``progress`` as it starts and ends.
    """
    from .session import _registered_worktree_at, registered_worktrees

    repo_root = repo_root.resolve()
    home = claude_home if claude_home is not None else Path.home() / ".claude"
    state = state_dir if state_dir is not None else _config.get_xdg_state_home()
    registered = registered_worktrees(repo_root)
    projects = (projects_dir if projects_dir is not None else _config._get_projects_dir()).resolve()
    tmux = (tmux_names or _tmux_names)()
    old_wt = repo_root / ".worktrees" / old
    still = _registered_worktree_at(old_wt, registered)
    if still is not None:
        if accept_kept_hold:
            raise MigrationError("--accept-kept-hold requires finishing in the migrated session's home repository")
        home_slot = _migrated_home(repo_root, still, new, home, projects)
        if home_slot is None:
            raise MigrationError(f"{old_wt} is still a registered slot -- migrate it without --finish first")
        return clean_leftovers(
            repo_root,
            old,
            new,
            still,
            home_slot,
            dry_run=dry_run,
            home=home,
            state=state,
            proc_dir=proc_dir,
            tmux=tmux,
            projects_dir=projects,
            progress=progress,
        )
    new_wt = _registered_worktree_at(repo_root / ".worktrees" / new, registered)
    if new_wt is None:
        raise MigrationError(f"{repo_root / '.worktrees' / new} is not a registered slot -- nothing to finish")
    refusal: LiveSessionError | None = None
    deferring = False
    try:
        # A live OLD refuses the whole finish; a live NEW defers only the parts that write its own files.
        resolved_old = old_wt.resolve(strict=False)
        _refuse_live(old, old, resolved_old, resolved_old, home, proc_dir, tmux, verb="finished")
    except LiveSessionError as exc:
        if not dry_run:
            raise
        refusal = exc
    if refusal is None:
        try:
            _refuse_live(old, new, old_wt.resolve(strict=False), new_wt, home, proc_dir, tmux, verb="finished")
        except LiveSessionError as exc:
            refusal, deferring = exc, True
    live_cwds = [(s.pid, Path(s.cwd).resolve(strict=False)) for s in live_sessions(home, proc_dir) if s.cwd]
    with timed(progress, "other repos", f"looking for slots and agent worktrees named {old}"):
        leftovers = _plan_leftovers(
            old, new, _agents._repos(projects, repo_root)[1:], home=home, state=state, proc_dir=proc_dir, tmux=tmux
        )
        agent_plan = _agents.plan_agents(
            old,
            new,
            projects_dir=projects,
            slot_repo=repo_root,
            old_wt=old_wt.resolve(strict=False),
            new_wt=new_wt,
            live_cwds=live_cwds,
            claude_home=home,
        )

    result = MigrationResult(old=old, new=new, old_worktree=old_wt, new_worktree=new_wt, dry_run=dry_run)
    accepted, hold_commands = _plan_kept_holds(agent_plan, result, repo_root, state, accept_kept_hold)
    if accepted is None:
        result.no_op = "no kept-hold collision to accept"
        return result
    if accepted and not _migration_evidence(old, new, state):
        raise MigrationError(f"this host holds no record that {old} was migrated to {new} here")
    if refusal is not None:
        _live_note(result, refusal, deferring=deferring)
    if deferring:
        result.deferred = new
    moves = result.moves
    from .session_migrate_resume import apply_home, plan_home

    with timed(progress, "resume", "planning resume logs, hand-offs and transcripts") as step:
        home_plan = plan_home(repo_root, old_wt, new_wt, old, new, home, state, link_pairs=agent_plan.link_pairs)
        step.outcome = "planned"
    moves += home_plan.moves
    markers = _session_home_markers(repo_root, old_wt.resolve(strict=False))
    home_renames = {f"wt-{old}": f"wt-{new}"} if any(move.kind == "branch" for move in home_plan.moves) else {}
    slot_renames = {**agent_plan.renames(repo_root), **home_renames}
    for key, _value in markers:
        moves.append(
            PlannedMove("session-home marker", key, f"{_agents.renamed_key(key, slot_renames)} = {new_wt}", "rewrite")
        )
    moves += [PlannedMove(*line) for line in _agents.describe(agent_plan)]
    recorded = (old, new, repo_root) in recorded_migrations(state)
    state_moves = _plan_state(old, new, state, launch_home=new_wt if recorded else None)
    map_moves = _plan_session_maps(old, new, home, state)
    old_pd, new_pd = cc_project_dir(old_wt, home), cc_project_dir(new_wt, home)
    moved = _moved_paths(
        old, new, old_wt.resolve(strict=False), new_wt, agent_plan, _agents._repos(projects, repo_root)
    )
    records_by_path = {}
    with timed(progress, "transcript records", "scanning sub-agent and job records for old paths") as step:
        for project in reversed(home_plan.projects):
            for record in _plan_subagent_records(project, moved) + _plan_job_records(
                project, old_pd, new_pd, moved, home
            ):
                path = new_pd / record.path.relative_to(old_pd) if old_pd in record.path.parents else record.path
                records_by_path[path] = record
        step.outcome = f"planned, {len(records_by_path)} to rewrite"
    records = list(records_by_path.values())
    moves += [record.planned() for record in records]
    memory_project = next((p for p in home_plan.projects if (p / "memory").is_dir()), home_plan.projects[0])
    project_dirs: list[tuple[Path, Path | None]] = [
        (cc_project_dir(repo_root, home), None),
        (memory_project, new_pd if memory_project == old_pd else None),
    ]
    held_moves = _plan_held_output(old, new, project_dirs)
    memory_moves, index_moves = _plan_memory(old, new, project_dirs, _session_names(home, repo_root, old, new))
    lock_moves = _plan_slot_lock(repo_root, old)
    iterm2_moves = _plan_iterm2(old, new, old_wt)
    launcher_moves = _plan_launch_logs(old, new, state) + _plan_chief(old, new, tmux, result)
    moves += state_moves + map_moves + iterm2_moves + launcher_moves + held_moves + memory_moves + index_moves
    moves += lock_moves
    _plan_task_rekey(old, new, home, result, state, hold_commands=hold_commands)
    if deferring:
        for move in moves:
            if move.kind in LIVE_SESSION_KINDS and move.action not in ("report", "already done"):
                move.action = DEFERRED
    hooks = _plan_hooks(old, new, repo_root, moves, pending=result, progress=progress)
    evidence = _migration_evidence(old, new, state)
    if evidence:
        moves.append(PlannedMove("migration record", evidence, "", "report"))
    beads = _plan_beads(old, new, _stores(projects, repo_root), state, progress, projects_dir=projects)
    held = "" if evidence else f"this host holds no record that {old} was migrated to {new} here"
    _describe_beads(old, new, beads, result, held=held)
    others = {"home": home, "state": state, "proc_dir": proc_dir, "tmux": tmux, "repo_root": repo_root}
    if dry_run:
        _clean_other_repos(result, leftovers, agent_plan, live_cwds, **others)
        return result

    if accepted:
        _append_ledger(state, old, new, repo_root, format=MIGRATION_FORMAT, accepted_kept_holds=accepted)
    agent_renames, agent_warnings = _agents.apply_agents(agent_plan)
    result.warnings += agent_warnings
    for item in [m for m in held_moves if m.action == "move"]:
        source = Path(item.source)
        source.rename(source.with_name(Path(item.dest).name))
    _apply_memory(memory_moves, index_moves, result)
    apply_home(home_plan, result, skip=LIVE_SESSION_KINDS if deferring else frozenset())
    if not deferring:
        _apply_record_rewrites(records, old_pd, new_pd, result)
    for key, _value in markers:
        _git(
            repo_root,
            "config",
            _agents.renamed_key(key, {**agent_renames.get(repo_root, {}), **home_renames}),
            str(new_wt),
        )
    _remove_stale_locks(lock_moves)
    _apply_task_rekey(old, new, home, result, state, repo_root, tasks=not deferring)
    _apply_state(state_moves, old, new, state, repo_root, regenerate_script, result)
    _remove_stale_locks(state_moves)
    _apply_session_maps(map_moves, old, new, home, state)
    if iterm2_moves:
        _apply_iterm2(old, new, old_wt, new_wt)
    _apply_launch_logs(launcher_moves, result)
    _apply_chief(launcher_moves, old, new)
    _run_live_hooks(hooks, old, new, repo_root, result, state, progress)
    _clean_other_repos(result, leftovers, agent_plan, live_cwds, **others)
    if evidence:
        _apply_beads(old, new, beads, result, progress)
        retitled = [
            Path(move.source).stem
            for move in home_plan.moves
            if move.kind == "transcript title" and move.action != DEFERRED
        ]
        carried = _started_before_migration(new_pd, old, new, state)
        _record_moved_transcripts(state, old, new, repo_root, retitled + carried)
        deferred = deferred_parts(result)
        if deferred and noted_deferral(old, new, state) != deferred:
            _append_ledger(
                state, old, new, repo_root, deferred=deferred, live=_one_line(result.live), deferred_recorded=True
            )
    result.warnings += _links.check([new_wt, *agent_plan.moved_trees()], agent_plan.link_pairs)
    if record_finish:
        from .session_migrate_status import verify

        verify(
            result,
            repo_root,
            state,
            claude_home=home,
            proc_dir=proc_dir,
            tmux_names=lambda: tmux,
            projects_dir=projects,
            regenerate_script=regenerate_script,
            progress=progress,
        )
    return result


def _write_migration_file(path: Path, data: bytes, *, expected: bytes | None = None, mode: int | None = None) -> None:
    """Publish a complete file after checking its destination; never expose a torn write."""
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if expected is None:
            if path.exists():
                raise MigrationError(f"destination {path} appeared during migration; refusing to overwrite")
        elif path.read_bytes() != expected:
            raise MigrationError(f"destination {path} changed during migration; refusing to overwrite")
        temporary.chmod(mode if mode is not None else path.stat().st_mode if path.exists() else 0o600)
        if expected is None:
            os.link(temporary, path)  # Atomic create-if-absent; supported by Git worktree filesystems.
        else:
            replace_file(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _renamed_meta(source: Path, old: str, new: str) -> dict:
    meta = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError(f"session metadata {source} must be an object")
    old_session = source.name[len("session-meta-") : -len(".json")]
    new_session = old_session[: -len(old)] + new
    meta.update(ai_name=new, session=new_session, prefix=new_session.rsplit("-", 1)[0] + "-")
    if meta.get("worktree_dir"):
        old_wt = Path(meta["worktree_dir"])
        if old_wt.name == old:
            meta["worktree_dir"] = str(old_wt.with_name(new))
    return meta


def _apply_state(
    moves: list[PlannedMove],
    old: str,
    new: str,
    state: Path,
    repo_root: Path,
    regenerate_script: Callable[[dict], str] | None,
    result: MigrationResult,
) -> None:
    for item in [m for m in moves if m.action == ARCHIVE_PLANNED]:
        source, dest = Path(item.source), Path(item.dest)
        session = dest.stem.removeprefix("session-meta-")
        launched = _fresh_launch_metadata(state, session, result.new_worktree)
        if not _predates_launch(source, launched):
            item.action = "conflict"
            result.warnings.append(f"{item.kind} {source} was NOT moved: could not verify launch state at {dest}")
            continue
        backup = _archive_file(source, archive_dir(state, old, new) / "launcher-state")
        item.dest, item.action = str(backup), ARCHIVE_DONE
        _record_archived(
            state,
            old,
            new,
            repo_root,
            [{"part": item.kind, "source": str(source), "archive": str(backup), "kept": str(dest)}],
        )
    metas: dict[str, dict] = {}
    for item in [m for m in moves if m.kind == "session meta" and m.action in {"move", "finish source removal"}]:
        source, dest = Path(item.source), Path(item.dest)
        meta = _renamed_meta(source, old, new)
        new_session = meta["session"]
        if item.action == "move":
            _write_migration_file(dest, json.dumps(meta).encode())
        elif json.loads(dest.read_text(encoding="utf-8")) != meta:
            raise MigrationError(f"metadata destination {dest} changed since planning")
        source.unlink()
        metas[new_session] = meta
    for item in [m for m in moves if m.action == "move" and m.kind != "session meta"]:
        source, dest = Path(item.source), Path(item.dest)
        meta = metas.get(dest.stem) if item.kind == "wrapper script" else None
        if item.kind == "wrapper script" and meta is None:
            meta_path = dest.parent.parent / f"session-meta-{dest.stem}.json"
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta is not None and regenerate_script is not None:
            try:
                _write_migration_file(dest, regenerate_script(meta).encode(), mode=0o700)
                source.unlink()
                continue
            except Exception as exc:
                result.warnings.append(f"wrapper script FAILED to regenerate {dest} ({exc}); re-run the same command")
                continue
        shutil.move(str(source), str(dest))


def _apply_session_maps(moves: list[PlannedMove], old: str, new: str, home: Path, state: Path) -> None:
    for item in [m for m in moves if m.action == "move"]:
        path = Path(item.source.rsplit(" [", 1)[0])
        before = path.read_bytes()
        data = json.loads(before)
        data[new] = data.pop(old)
        _write_migration_file(path, json.dumps(data, indent=2).encode(), expected=before)


def _apply_iterm2(old: str, new: str, old_wt: Path, new_wt: Path) -> None:
    renames = dict(zip(_session_variants(old), _session_variants(new), strict=True))
    new_names = set(renames.values())

    def change(doc: dict) -> bool:
        changed = False
        active_targets: set[tuple[object, str]] = set()
        for record in doc["sessions"]:
            name = record.get("name")
            if not isinstance(name, str):
                continue
            kind = record.get("kind")
            if name in new_names:
                active_targets.add((kind, name))
            elif name in renames and record.get("run_state") != "exited" and not record.get("ended_at"):
                active_targets.add((kind, renames[name]))
        kept = []
        for record in doc["sessions"]:
            name = record.get("name")
            is_exited_old = (
                isinstance(name, str)
                and name in renames
                and (record.get("run_state") == "exited" or bool(record.get("ended_at")))
            )
            if is_exited_old and (record.get("kind"), renames[name]) in active_targets:
                changed = True
                continue
            if _restore_record_needs_rename(record, old, new, old_wt):
                if name in renames:
                    record["name"] = renames[name]
                argv = record.get("relaunch_argv")
                if isinstance(argv, list) and argv:
                    record["relaunch_argv"] = _rename_relaunch_argv(argv, new, renames)
                if record.get("cwd") == str(old_wt):
                    record["cwd"] = str(new_wt)
                # A record renamed before boot recipes were renamed too still carries the old recipe; --finish repairs it.
                _rename_boot_recipe(record.get("boot_recipe"), renames, old_wt, new_wt)
                changed = True
            kept.append(record)
        if len(kept) != len(doc["sessions"]):
            doc["sessions"] = kept
        return changed

    _session_registry._mutate(change)


def _rename_relaunch_argv(argv: list[str], new: str, renames: dict[str, str]) -> list[str]:
    """Replace the declared session argument, preserving options on either side of it."""
    from .main import _cli_group

    command = _cli_group.commands.get(argv[1]) if len(argv) >= 2 else None
    if command is None:
        return argv
    with command.make_context(argv[1], argv[2:], resilient_parsing=True) as context:
        name = context.params.get("name")
    if not name or name == new or name in renames.values():
        return argv
    for index in range(2, len(argv)):
        if argv[index] != name:
            continue
        probe = [*argv]
        probe[index] = "migration-session-argument"
        with command.make_context(argv[1], probe[2:], resilient_parsing=True) as context:
            if context.params.get("name") == probe[index]:
                probe[index] = renames.get(name, new)
                return probe
    return argv


def _restore_record_needs_rename(record: dict, old: str, new: str, old_wt: Path) -> bool:
    """Include partially repaired records whose name moved but whose launch fields did not."""
    old_names = set(_session_variants(old))
    if _names_old_session(record, old_names):
        return True
    if not _names_old_session(record, set(_session_variants(new))):
        return False
    argv = record.get("relaunch_argv") or []
    recipe = record.get("boot_recipe") or {}
    renames = dict(zip(_session_variants(old), _session_variants(new), strict=True))
    return (
        record.get("cwd") == str(old_wt)
        or recipe.get("cwd") == str(old_wt)
        or _rename_relaunch_argv(argv, new, renames) != argv
    )


def _names_old_session(record: object, names: Container[str]) -> bool:
    """A restore record still keyed by, or still booting, one of the old session's tmux names."""
    if not isinstance(record, dict):
        return False
    recipe = record.get("boot_recipe")
    booted = recipe.get("session_name") if isinstance(recipe, dict) else None
    return any(isinstance(name, str) and name in names for name in (record.get("name"), booted))


def _rename_boot_recipe(recipe: object, renames: dict[str, str], old_wt: Path, new_wt: Path) -> None:
    """Point a record's boot recipe at the new name and worktree.

    ``ai sessions relaunch`` refuses a recipe whose ``session_name`` differs from its record's
    name, so a recipe left naming the old session made every migrated session unrelaunchable.
    """
    if not isinstance(recipe, dict):
        return
    if recipe.get("session_name") in renames:
        recipe["session_name"] = renames[recipe["session_name"]]
    if recipe.get("cwd") == str(old_wt):
        recipe["cwd"] = str(new_wt)
    argv = recipe.get("argv")
    if isinstance(argv, list):
        recipe["argv"] = [renames.get(arg, arg) if isinstance(arg, str) else arg for arg in argv]


#: ``<name>-<UTC stamp>-<pid>.log``, the name :func:`ai_cli.launch_logging.create_launch_log` gives.
_LAUNCH_LOG_TAIL = re.compile(r"-(\d{8}T\d{6}\.\d+Z-\d+\.log)")


def _plan_launch_logs(old: str, new: str, state: Path) -> list[PlannedMove]:
    """Each ``launch-logs/<name>-<stamp>-<pid>.log`` of a launch named for OLD, renamed for NEW.

    Kept per name and pruned only when that name launches again, so a log left under OLD is
    never pruned; under NEW it joins NEW's retention. A name only the slot number gives
    (``3-<stamp>``) names no session and stays.
    """
    from .launch_logging import _LOG_DIRECTORY, _safe_session_name

    logs = state / _LOG_DIRECTORY
    if not logs.is_dir():
        return []
    names = {
        _safe_session_name(o): _safe_session_name(n)
        for o, n in ((old, new), *zip(_session_variants(old), _session_variants(new), strict=True))
    }
    moves: list[PlannedMove] = []
    for source in sorted(logs.iterdir()):
        for old_name, new_name in names.items():
            tail = (
                _LAUNCH_LOG_TAIL.fullmatch(source.name[len(old_name) :]) if source.name.startswith(old_name) else None
            )
            if tail and source.is_file():
                dest = logs / f"{new_name}-{tail.group(1)}"
                moves.append(PlannedMove("launch log", str(source), str(dest), "conflict" if dest.exists() else "move"))
                break
    return moves


def _apply_launch_logs(moves: list[PlannedMove], result: MigrationResult) -> None:
    for item in [m for m in moves if m.kind == "launch log" and m.action == "move"]:
        try:
            Path(item.source).rename(item.dest)
        except OSError as exc:
            result.warnings.append(f"launch log {item.source} FAILED to move to {item.dest}: {exc}")


def _plan_chief(old: str, new: str, tmux: list[str], result: MigrationResult) -> list[PlannedMove]:
    """The firstmate registration ``ai c -F`` wrote naming OLD, and its registry's chief fields.

    Rewritten for NEW unless its tmux target is live, which leaves it named for ``--finish``
    and fails the run. A registration or registry that cannot be read refuses the migration.
    """
    from . import firstmate as _cos

    root = _cos.chief_homes_root()
    moves: list[PlannedMove] = []
    for home in sorted(p for p in root.iterdir() if p.is_dir()) if root is not None and root.is_dir() else []:
        try:
            registration = _cos.read_registration(home)
            registry = _cos._read_json_object(_cos.registry_path(home), "chief registry") or {}
        except _cos.FirstmateError as exc:
            raise MigrationError(f"{exc}; refusing before any write") from exc
        registry_old = (
            str(registry.get("firstmate_session", "")).startswith(f"{old}@")
            or (registry.get("chief_routes") or {}).get("native_agent_name") == old
        )
        if (not registration or registration.get("native_agent_name") != old) and not registry_old:
            continue
        path = str(_cos.registration_path(home))
        target = (registration or {}).get("tmux_target")
        if isinstance(target, str) and target in tmux:
            reason = f"its tmux target {target} is live, so the chief may be running"
            moves.append(PlannedMove("chief registration", path, reason, "kept"))
            result.kept.append(f"{path}: {reason}")
            result.warnings.append(f"chief registration {path} was NOT re-keyed: {reason}; re-run with --finish")
            continue
        moves.append(PlannedMove("chief registration", path, f"{old} -> {new}", "rewrite"))
    return moves


def _apply_chief(moves: list[PlannedMove], old: str, new: str) -> None:
    from . import firstmate as _cos

    tmux = dict(zip(_session_variants(old), _session_variants(new), strict=True))

    def renamed(session: object) -> object:
        return new + session[len(old) :] if isinstance(session, str) and session.startswith(f"{old}@") else session

    for item in [m for m in moves if m.kind == "chief registration" and m.action == "rewrite"]:
        home = Path(item.source).parent.parent
        registration = _cos.read_registration(home) or {}
        if registration.get("native_agent_name") == old:
            target = registration.get("tmux_target")
            registration.update(
                native_agent_name=new,
                session=renamed(registration.get("session")),
                tmux_target=tmux.get(target, target) if isinstance(target, str) else target,
            )
            _cos._write_private_json(_cos.registration_path(home), registration)
        registry = _cos._read_json_object(_cos.registry_path(home), "chief registry")
        if registry is None:
            continue
        registry["firstmate_session"] = renamed(registry.get("firstmate_session"))
        routes = registry.get("chief_routes")
        if isinstance(routes, dict) and routes.get("native_agent_name") == old:
            routes["native_agent_name"] = new
        _cos._write_private_json(_cos.registry_path(home), registry)


def migrate_session(
    repo_root: Path, old: str, new: str, *, preview: MigrationResult | None = None, **kwargs
) -> MigrationResult:
    """Start or resume the same migration; current artifacts decide which parts remain.

    ``preview``, a dry run of this pair made just before with nothing waiting between them,
    is the writing run's frozen plan instead of a second dry run (see the resume ``run``).
    """
    from .session_migrate_resume import run
    from .session_migrate_status import verify

    try:
        result = run(repo_root, old, new, preview=preview, **kwargs)
    except (OSError, ValueError) as exc:
        raise MigrationError(f"cannot inspect migration artifacts: {type(exc).__name__}: {exc}") from exc
    if not result.dry_run:
        state = kwargs.get("state_dir") or _config.get_xdg_state_home()
        verify(result, repo_root.resolve(), state, **kwargs)
    return result
