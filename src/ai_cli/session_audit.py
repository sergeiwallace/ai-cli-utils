"""Survey every titled Claude Code session on this machine, and optionally adopt them.

Why this exists
---------------
``ai adopt-session`` fixes *one* session whose name and location you already
know. Answering "which titled sessions exist, where do they really live, and
which ones will ``ai c <n>`` fail to resume" was, until now, a set of throwaway
one-liners — and the two defects that motivated this command are both cases where
the answer a human *believed* was wrong:

1. A session recorded as living at a repo root actually lived in a Claude Code
   *agent* worktree under ``<repo>/.claude/worktrees/<id>``. Adopting it by title
   from the repo root failed with "no transcript titled X" until the real source
   directory was supplied by hand. Nothing had to be supplied: the transcript
   records its own cwd, so the survey can find it and hand it to the adopter.
2. Two transcripts claimed the same title. The adoption gate refused, correctly,
   but only at the moment of writing — nothing surfaced the collision in advance.

Discovery direction matters
---------------------------
This module scans **outward from ``~/.claude/projects/``**, not inward from a list
of repositories. That is deliberate. Walking known repos means enumerating every
place a session may sit (repo root, ``<repo>/.worktrees/<name>``,
``<repo>/.claude/worktrees/<id>``, and whatever convention appears next), and a
place nobody thought to enumerate is silently missing from the report — the exact
shape of defect 1. Every session, wherever it ran, has a project directory under
``~/.claude/projects/``, and each transcript records the working directory it ran
in. So the transcripts are the census, and the repo is *derived* from the cwd
rather than assumed.

The slug is a one-way function
------------------------------
``cc_project_dir`` maps a cwd to a directory name by replacing every
non-alphanumeric character with ``-``, so ``/home/user/my_proj`` and
``/home/user/my-proj`` slugify identically and the mapping cannot be inverted.
The recorded cwd is therefore the only reliable source of a session's real path.
It is *checked* against the containing directory by re-slugifying it: a match
proves the pair is consistent, and a mismatch is reported rather than hidden,
because it means the transcript was moved without its cwd fields being rewritten.

Refusals are reported, never routed around
------------------------------------------
The live-session and duplicate-title refusals belong to
:mod:`ai_cli.session_adopt` and stay there. This module classifies a session as
un-adoptable for those reasons *before* calling the adopter, so a bulk run reports
them as expected skips and keeps going; the adopter's own gates remain the
authority and still fire. Nothing here weakens them, and ``--yes`` covers only the
interactive confirmation.

Depends only on the standard library and the shipped adoption module.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .cc_migrate import cc_project_dir
from .config import _has_valid_git_marker
from .git_repair import _git_env
from .session_adopt import (
    AdoptionError,
    AdoptionResult,
    BindingRepair,
    WorktreeBinding,
    adopt_session,
    clear_stale_worktree_binding,
    describe_candidate,
    live_sessions,
    probe_resolves,
    read_worktree_binding,
    split_ai_name,
    split_human_name,
)

#: Directory holding a repo's ``ai c`` session worktrees.
WORKTREES = ".worktrees"

#: Directory holding Claude Code's own agent worktrees, relative to a repo root.
AGENT_WORKTREES = (".claude", "worktrees")

#: How a session's working directory relates to the repo that owns it.
REPO_ROOT = "repo-root"
SESSION_WORKTREE = "session-worktree"
AGENT_WORKTREE = "agent-worktree"
REPO_SUBDIR = "repo-subdir"
UNKNOWN = "unknown"


@dataclass
class SessionRecord:
    """One titled transcript, described well enough to decide what to do with it.

    ``in_correct_slot`` is a fact about **where the transcript file sits** — whether
    its project directory is the one the worktree slot slugifies to — and never
    about what any record's ``cwd`` says. That distinction is the whole bug this
    field once had: an adoption moves the transcript (which is what makes ``ai c``
    resolve it) and rewrites the cwd fields it needs to, but a long transcript
    legitimately keeps thousands of historical cwds pointing at the old location,
    including sub-agent paths. Deciding residency from the recorded cwd therefore
    reported fully-adopted sessions as still needing adoption. ``slug_matches``
    keeps that cwd-vs-directory comparison, as information only.
    """

    title: str
    transcript: Path
    project_dir: Path
    lines: int
    size: int
    cwd: str
    repo_root: Path | None
    location: str
    in_correct_slot: bool
    slug_matches: bool
    live_pid: int | None
    resolves: Path | None
    index: int | None
    claimants: int = 1
    name: str | None = None
    label: str | None = None
    binding: WorktreeBinding | None = None

    @property
    def live(self) -> bool:
        return self.live_pid is not None

    @property
    def collides(self) -> bool:
        return self.claimants > 1

    @property
    def slot(self) -> Path | None:
        """Where ``ai c <index>`` would look for this session, if a repo is known."""
        if self.repo_root is None:
            return None
        return self.repo_root / WORKTREES / self.title

    def describe(self) -> str:
        flags = [self.location]
        if self.live:
            flags.append(f"LIVE pid={self.live_pid}")
        if self.collides:
            flags.append(f"COLLIDES x{self.claimants}")
        if not self.slug_matches:
            flags.append("slug-mismatch")
        if self.binding is not None:
            flags.append("LIVE-worktree-binding" if self.binding.live else "stale-worktree-binding")
        flags.append("in-slot" if self.in_correct_slot else "not-in-slot")
        flags.append("resolvable" if self.resolves else "NOT-resolvable")
        if self.name:
            flags.append(f"name={self.name}" + (f" label={self.label}" if self.label else ""))
        return (
            f"{self.title}\n"
            f"    transcript={self.transcript} lines={self.lines} size={self.size / 1_000_000:.2f} MB\n"
            f"    cwd={self.cwd or '<unrecorded>'}\n"
            f"    repo={self.repo_root or '<none>'} [{', '.join(flags)}]"
        )


@dataclass
class AuditReport:
    """Every titled session found, plus the titles more than one of them claims."""

    sessions: list[SessionRecord] = field(default_factory=list)
    collisions: dict[str, list[SessionRecord]] = field(default_factory=dict)
    scanned_project_dirs: int = 0
    scanned_transcripts: int = 0

    @property
    def repos(self) -> list[Path]:
        seen: list[Path] = []
        for record in self.sessions:
            if record.repo_root is not None and record.repo_root not in seen:
                seen.append(record.repo_root)
        return seen


def _is_repo_root(path: Path) -> bool:
    """True when ``path`` looks like the top of a repository.

    ``.git`` may be a directory (ordinary clone) or a file (a git worktree), so
    ``exists`` rather than ``is_dir``. A directory holding ``.worktrees`` also
    counts: that is the structure this tool is about, and it lets a repo whose
    ``.git`` has not been created yet still be attributed rather than dropped.
    """
    return _has_valid_git_marker(path) or (path / WORKTREES).is_dir()


def owning_repo(cwd: Path) -> tuple[Path | None, str]:
    """Map a session's working directory to the repo that owns it, and how.

    Path *shape* is decisive for the two worktree conventions: anything under
    ``<repo>/.worktrees/`` or ``<repo>/.claude/worktrees/`` belongs to ``<repo>``
    by construction, whether or not that directory still exists on disk — a
    cleaned-up worktree must still be attributed, since its transcript survives it.
    Only when neither convention appears does this fall back to walking up for a
    repository marker.
    """
    parts = cwd.parts
    for index in range(len(parts) - 1, 0, -1):
        if parts[index] == WORKTREES:
            return Path(*parts[:index]), SESSION_WORKTREE
        if parts[index - 1 : index + 1] == AGENT_WORKTREES:
            return Path(*parts[: index - 1]), AGENT_WORKTREE

    probe = cwd
    while True:
        if _is_repo_root(probe):
            return probe, REPO_ROOT if probe == cwd else REPO_SUBDIR
        if probe == probe.parent:
            return None, UNKNOWN
        probe = probe.parent


def _live_pid_for(transcript: Path, title: str, cwd: str, live: list) -> int | None:
    """The pid of the running session this transcript belongs to, if any.

    Matched by session UUID first (the transcript's filename — exact), then by
    name, then by working directory. All three are needed: a session record may
    omit the UUID, a session may have been renamed, and a session started without
    a name is identifiable only by where it runs.
    """
    uuid = transcript.stem
    for session in live:
        if (
            (session.session_id and session.session_id == uuid)
            or (session.name and session.name == title)
            or (cwd and session.cwd == cwd)
        ):
            return session.pid
    return None


def survey(
    *,
    claude_home: Path | None = None,
    proc_dir: Path | None = None,
    repo: Path | None = None,
    title: str | None = None,
) -> AuditReport:
    """Build an :class:`AuditReport` for every titled session under ``~/.claude``.

    ``repo`` and ``title`` narrow what is *reported*, but collisions are always
    computed over the whole census first: a title claimed by a transcript outside
    the filter is still a title claimed twice, and hiding it would make a narrowed
    run look safe when it is not.
    """
    home = claude_home if claude_home is not None else Path.home() / ".claude"
    projects = home / "projects"
    live = live_sessions(home, proc_dir)

    records: list[SessionRecord] = []
    scanned_dirs = 0
    scanned_transcripts = 0
    if projects.is_dir():
        for project_dir in sorted(projects.iterdir()):
            if not project_dir.is_dir():
                continue
            scanned_dirs += 1
            for path in sorted(project_dir.glob("*.jsonl")):
                scanned_transcripts += 1
                candidate = describe_candidate(path)
                if not candidate.title:
                    continue
                records.append(_build_record(candidate, project_dir, home, live))

    groups: dict[str, list[SessionRecord]] = {}
    for record in records:
        groups.setdefault(record.title, []).append(record)
    for group in groups.values():
        for record in group:
            record.claimants = len(group)

    kept = [
        record
        for record in records
        if (title is None or record.title == title) and (repo is None or record.repo_root == repo.resolve())
    ]
    collisions = {
        name: group for name, group in sorted(groups.items()) if len(group) > 1 and any(r in kept for r in group)
    }
    kept.sort(key=lambda r: (str(r.repo_root or ""), r.title))
    return AuditReport(
        sessions=kept,
        collisions=collisions,
        scanned_project_dirs=scanned_dirs,
        scanned_transcripts=scanned_transcripts,
    )


def _recorded_cwds(path: Path) -> list[str]:
    """Every distinct cwd the transcript records, ordered by its LAST occurrence.

    Streamed line by line, and only lines naming a cwd are parsed, because live
    transcripts exceed 1 GB.
    """
    last_seen: dict[str, int] = {}
    try:
        with path.open("rb") as fh:
            for number, raw in enumerate(fh):
                if b'"cwd"' not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(record, dict) and record.get("cwd"):
                    last_seen[str(record["cwd"])] = number
    except OSError:
        return []
    return sorted(last_seen, key=last_seen.__getitem__)


def _session_cwd(path: Path, project_dir: Path, home: Path) -> str:
    """The cwd to judge this session by: the most recent one that exists on this host.

    A session that moved hosts, or was migrated, keeps its old cwd on its early
    records, so the first recorded cwd can name a path that is gone. Among the
    cwds that exist, one that slugifies to the transcript's own project directory
    wins over a subdirectory the session merely ``cd``-ed into. When none exists
    the most recent recorded cwd is returned, and :func:`triage` reports it.
    """
    cwds = _recorded_cwds(path)
    existing = [cwd for cwd in cwds if Path(cwd).is_dir()]
    for cwd in reversed(existing):
        if cc_project_dir(Path(cwd), home) == project_dir:
            return cwd
    if existing:
        return existing[-1]
    return cwds[-1] if cwds else ""


def _build_record(candidate, project_dir: Path, home: Path, live: list) -> SessionRecord:
    """Turn one titled transcript into a :class:`SessionRecord`."""
    cwd = _session_cwd(candidate.path, project_dir, home)
    repo_root: Path | None = None
    location = UNKNOWN
    slug_matches = False
    if cwd:
        repo_root, location = owning_repo(Path(cwd))
        slug_matches = cc_project_dir(Path(cwd), home) == project_dir

    split = split_ai_name(candidate.title)
    human = None if split else split_human_name(candidate.title, _session_names())
    slot = repo_root / WORKTREES / candidate.title if repo_root is not None and repo_root.is_dir() else None
    return SessionRecord(
        title=candidate.title,
        transcript=candidate.path,
        project_dir=project_dir,
        lines=candidate.lines,
        size=candidate.size,
        cwd=cwd,
        repo_root=repo_root,
        location=location,
        in_correct_slot=slot is not None and project_dir == cc_project_dir(slot, home),
        slug_matches=slug_matches,
        live_pid=_live_pid_for(candidate.path, candidate.title, cwd, live),
        resolves=probe_resolves(slot, candidate.title, home) if slot is not None else None,
        index=split[1] if split else None,
        name=human[1] if human else None,
        label=_label_of(human[0], repo_root) if human else None,
        binding=_binding_of(candidate.path),
    )


def _binding_of(path: Path) -> WorktreeBinding | None:
    try:
        return read_worktree_binding(path)
    except OSError:
        return None


def clear_stale_bindings(report: AuditReport) -> list[BindingRepair]:
    """Clear every stale worktree binding among the reported sessions.

    Only sessions the survey found carrying a binding are touched, and each is
    re-read at write time rather than trusted from the survey. A running session
    or a live binding is a reported refusal, never a write. An unreadable or
    unwritable transcript is reported as a refusal and the batch continues.
    """
    repairs: list[BindingRepair] = []
    for record in report.sessions:
        if record.binding is None:
            continue
        try:
            repairs.append(clear_stale_worktree_binding(record.transcript, running=record.live))
        except OSError as exc:
            repairs.append(
                BindingRepair(record.transcript, record.binding, refused=f"write failed: {exc}", failed=True)
            )
    return repairs


def _session_names() -> frozenset[str]:
    from .name_registry import RegistryError, discover, known_names

    try:
        registry = discover().registry
    except RegistryError:
        registry = None
    return known_names(registry)


def _label_of(prefix: str, repo_root: Path | None) -> str | None:
    """What stands between the repo's stem and the name, when the stem can be read."""
    from . import config as _config
    from .session_naming import HostAliasError, naming_prefix, resolve_host_alias

    if repo_root is None:
        return None
    try:
        stem = naming_prefix(_config.resolve_project_prefix(repo_root), resolve_host_alias())
    except (HostAliasError, _config.ProjectPrefixError, OSError):
        return None
    if not prefix.startswith(f"{stem}-"):
        return None
    return prefix[len(stem) + 1 :] or None


def triage(report: AuditReport) -> tuple[list[SessionRecord], list[tuple[SessionRecord, str]]]:
    """Split the survey into what is safe to adopt and what must be skipped, with reasons.

    A duplicate title is skipped wherever it occurs, not only within one repo.
    Titles double as worktree directory names and as the argument to ``ai c``, so
    a duplicate anywhere is a human decision about which conversation keeps the
    name — and auto-adopting one of the two would settle that decision silently.
    The adopter's own unconditional gate would refuse a same-repo duplicate
    regardless; this makes the cross-repo case a reported skip rather than a
    surprise.
    """
    ready: list[SessionRecord] = []
    skipped: list[tuple[SessionRecord, str]] = []
    for record in report.sessions:
        if record.collides:
            skipped.append(
                (
                    record,
                    f"title collision — {record.claimants} transcripts claim {record.title!r}; a human must choose",
                )
            )
        elif record.live:
            skipped.append(
                (
                    record,
                    f"live session (pid {record.live_pid}) — adopting it would move its transcript "
                    f"out from under a running process",
                )
            )
        elif not record.cwd:
            skipped.append((record, "transcript records no cwd — cannot tell which directory it ran in"))
        elif record.repo_root is None:
            skipped.append((record, f"no owning repo found above {record.cwd} — nothing to adopt it into"))
        elif not record.repo_root.is_dir():
            skipped.append(
                (record, f"owning repo {record.repo_root} does not exist on this host — nothing to adopt it into")
            )
        elif record.index is None and record.name is None:
            skipped.append(
                (
                    record,
                    f"title {record.title!r} is not <prefix>-<index> or <prefix>-<session name>, "
                    "so `ai c` cannot address it",
                )
            )
        elif record.in_correct_slot and record.resolves is not None:
            skipped.append((record, "already adopted — it is in its worktree slot and `ai c` resolves it"))
        else:
            ready.append(record)
    return ready, skipped


def adopt_ready(
    report: AuditReport,
    *,
    dry_run: bool = False,
    claude_home: Path | None = None,
    proc_dir: Path | None = None,
) -> tuple[list[tuple[SessionRecord, AdoptionResult | AdoptionError]], list[tuple[SessionRecord, str]]]:
    """Adopt everything :func:`triage` cleared, delegating entirely to ``session_adopt``.

    ``source_root`` remains the working directory the transcript recorded so
    migration can rewrite matching cwd fields. ``source_project_dir`` is the
    physical directory the audit found the transcript in; it is authoritative
    for locating the transcript when its historical cwd is stale or uses a
    legacy slug. A refusal is recorded against its session and the batch
    continues.
    """
    ready, skipped = triage(report)
    outcomes: list[tuple[SessionRecord, AdoptionResult | AdoptionError]] = []
    for record in ready:
        assert record.repo_root is not None
        try:
            outcomes.append(
                (
                    record,
                    adopt_session(
                        record.repo_root,
                        record.title,
                        source_root=Path(record.cwd),
                        source_project_dir=record.project_dir,
                        dry_run=dry_run,
                        claude_home=claude_home,
                        proc_dir=proc_dir,
                    ),
                )
            )
        except AdoptionError as exc:
            outcomes.append((record, exc))
    return outcomes, skipped


@dataclass(frozen=True)
class NamingViolation:
    """One read-only observation; no cleanup or adoption is implied."""

    rule: str
    name: str
    artifact: str
    detail: str


def audit_naming(
    *,
    repos: list[Path] | None = None,
    snapshot=None,
    state: Path | None = None,
    claude_home: Path | None = None,
    tmux_names: list[str] | None = None,
) -> list[NamingViolation]:
    """Cross-check independent artifact inventories, including transcript-free slots.

    Reads the local registry tip only. Missing/unreadable sources are observations,
    never evidence that something is safe to remove. No locks or directories are
    created, and no registry fetch, seed, adoption or repair runs.
    """
    from . import config

    with config.inspection_only():
        return _audit_naming(
            repos=repos, snapshot=snapshot, state=state, claude_home=claude_home, tmux_names=tmux_names
        )


def _audit_naming(*, repos, snapshot, state, claude_home, tmux_names):
    import subprocess

    from . import canonical_worktrees
    from . import config as config
    from . import session_naming as naming
    from .cc_migrate import transcript_title
    from .name_registry import RegistryError
    from .session import _tmux_session_names

    findings: list[NamingViolation] = []

    def add(rule, name, artifact, detail):
        findings.append(NamingViolation(rule, name, str(artifact), detail))

    state = state if state is not None else config.get_xdg_state_home()
    home = claude_home if claude_home is not None else Path.home() / ".claude"
    machine = naming.host_id()
    try:
        host = naming._resolve_from(machine, naming.alias_sources())
    except naming.HostAliasError as exc:
        host = ""
        add("host-alias", machine, "host registry", str(exc))
    if snapshot is None:
        try:
            snapshot = naming.naming_snapshot()
        except (RegistryError, naming.HostAliasError, OSError) as exc:
            add("registry-unavailable", "registry", "name registry", str(exc))
    rows = list(snapshot.rows.values()) if snapshot is not None else []
    names = (snapshot.available if snapshot is not None else frozenset()) | {
        str(row["name"]) for row in rows if row.get("name")
    }
    here = naming.machine_identity(machine)
    local_rows = [row for row in rows if here.holds(row)]
    canonical_path = canonical_worktrees.get_canonical_worktree_registry_path()
    try:
        canonical_rows = canonical_worktrees._load_registry(canonical_path)["worktrees"]
    except canonical_worktrees.CanonicalWorktreeRegistryError as exc:
        canonical_rows = []
        add("registry-unavailable", "canonical worktrees", canonical_path, str(exc))
    canonical_paths = {Path(row["path"]).resolve(): row for row in canonical_rows}
    canonical_titles = {path.name for path in canonical_paths if path.parent.name == WORKTREES}
    if repos is None:
        repos = []
        for root in naming._projects_roots():
            if root.is_dir():
                repos.extend(repo for repo in root.iterdir() if (repo / WORKTREES).is_dir())
        repos.extend(Path(root) for root in config._registry_entries())
    repos = sorted({repo.resolve() for repo in repos})
    slots: dict[str, Path] = {}
    native_names: set[str] = set()

    def check(title, repo, artifact, *, label_only=False, machine_id=None):
        try:
            alias = naming.registered_repo_alias(repo)
            owner_host = host if machine_id is None else naming._resolve_from(machine_id, naming.alias_sources())
            parsed = naming.validate_session_name(
                title, repo_alias=alias, host_alias=owner_host, names=names, label_only=label_only
            )
            if not parsed.canonical:
                add("noncanonical", title, artifact, "diagnostic or label title; excluded from canonical homes")
            return parsed
        except (naming.HostAliasError, config.ProjectPrefixError, OSError) as exc:
            rule = (
                str(exc).split(" rule refused", 1)[0].replace(" ", "-") if " rule refused" in str(exc) else "host-alias"
            )
            add(rule, title, artifact, str(exc))

    for repo in repos:
        base = repo / WORKTREES
        if not base.is_dir():
            continue
        try:
            entries = sorted(base.iterdir())
        except OSError as exc:
            add("inventory-unavailable", repo.name, base, str(exc))
            continue
        for path in entries:
            title = path.name
            if not path.is_dir() or title.startswith("."):
                continue
            container = title.endswith("-agents")
            if container:
                # A cross-repo agent container is owned by its session's repo,
                # not necessarily by the repository containing this copy.
                owner_title = title.removesuffix("-agents")
                try:
                    owner_machine, owner_title = naming.split_host_qualified(owner_title)
                except naming.HostAliasError as exc:
                    add("host-alias", owner_title, path, str(exc))
                    continue
                owner_row = next(
                    (
                        r
                        for r in rows
                        if r.get("title") == owner_title
                        and (owner_machine is None or naming.machine_identity(owner_machine).holds(r))
                    ),
                    None,
                )
                if owner_row is None and not (
                    (owner_machine is None or here.matches(owner_machine)) and owner_title in canonical_titles
                ):
                    add(
                        "unregistered-container",
                        owner_title,
                        path,
                        "agent container has no owning session registry row",
                    )
                continue
            slots[title] = path
            matching = [row for row in local_rows if row.get("title") == title and row.get("repo") == repo.name]
            canonical_row = canonical_paths.get(path.resolve())
            label_only = any(row.get("kind") == "label" for row in matching)
            parsed = check(title, repo, path, label_only=label_only)
            diagnostic = parsed is not None and not parsed.canonical
            if not matching and canonical_row is None and not diagnostic and not label_only:
                add("missing-registry-row", title, path, "slot exists without a session row on this machine")
            if canonical_row is not None:
                engine = canonical_row.get("engine", "")
                session = canonical_row.get("session_name", "")
                try:
                    # Session-start enrolment records a custom title, not a tmux
                    # name. Other producers record the derived engine identity.
                    if not (engine == "claude-session-start" and session == title):
                        naming.validate_artifact_agreement(
                            title,
                            engine=engine,
                            session=session,
                            remote=session.startswith(f"{engine}-r-"),
                            worktree=path,
                        )
                except naming.HostAliasError as exc:
                    add("tmux-agreement", title, canonical_path, str(exc))
            # Inspect the branch without any repair-capable worktree helpers.
            result = subprocess.run(
                ["git", "-C", str(path), "symbolic-ref", "--quiet", "--short", "HEAD"],
                capture_output=True,
                text=True,
                env=_git_env(),
                check=False,
            )
            branch = result.stdout.strip()
            if result.returncode == 0 and branch != f"wt-{title}" and not branch.startswith(f"wt/{title}/"):
                add("branch-agreement", title, path, f"branch is {branch!r}; expected wt-{title} or wt/{title}/...")
            elif result.returncode and (path / ".git").exists():
                add("branch-unavailable", title, path, "cannot read attached branch (detached or unreadable checkout)")
        for lock in base.glob(".*.lock"):
            title = lock.name[1:-5]
            if not (base / title).exists():
                add("orphan-lock", title, lock, "no corresponding slot; lock ownership was not tested")

    for project in sorted((home / "projects").glob("*")):
        if not project.is_dir():
            continue
        for transcript in sorted(project.glob("*.jsonl")):
            from .session_adopt import task_namespace_candidates

            native_names.update(task_namespace_candidates(transcript.stem))
            title = transcript_title(transcript)
            if not title:
                continue
            cwd = _session_cwd(transcript, project, home)
            repo, _location = owning_repo(Path(cwd)) if cwd else (None, UNKNOWN)
            if repo is None or repo.resolve() not in repos:
                continue
            label_only = any(row.get("title") == title and row.get("kind") == "label" for row in rows)
            check(title, repo, transcript, label_only=label_only)
            if WORKTREES in Path(cwd).parts:
                parts = Path(cwd).parts
                offset = parts.index(WORKTREES) + 1
                if len(parts) > offset and parts[offset] != title and not parts[offset].endswith("-agents"):
                    add("title-agreement", title, transcript, f"recorded slot is {parts[offset]!r}")

    for row in rows:
        title = row.get("title")
        if not title:
            continue
        repo = next((repo for repo in repos if repo.name == row.get("repo")), None)
        if repo is None:
            continue
        check(title, repo, "name registry", label_only=row.get("kind") == "label", machine_id=row.get("machine"))
        try:
            alias = naming.registered_repo_alias(repo)
        except naming.HostAliasError:
            continue
        if row.get("repo_alias") != alias:
            add(
                "repo-alias",
                title,
                "name registry",
                f"row alias {row.get('repo_alias')!r} differs from current {alias!r}",
            )
        try:
            expected_host = naming._resolve_from(str(row.get("machine")), naming.alias_sources())
            if row.get("host_alias") != expected_host:
                add("host-alias", title, "name registry", f"row host alias differs from {expected_host!r}")
        except naming.HostAliasError as exc:
            add("host-alias", title, "name registry", str(exc))
        if row.get("worktree") and row["worktree"] != f".worktrees/{title}":
            add("worktree-agreement", title, "name registry", f"row worktree is {row['worktree']!r}")
    identities = {str(row.get("machine")): naming.machine_identity(str(row.get("machine"))) for row in rows}
    for index, row in enumerate(rows):
        for other in rows[index + 1 :]:
            if (
                row.get("name")
                and other.get("name")
                and identities[str(row.get("machine"))].holds(other)
                and naming.one_edit_apart(row["name"], other["name"])
            ):
                add(
                    "name-distance",
                    str(row.get("title") or row["name"]),
                    "name registry",
                    f"within one edit of {other['name']!r} on {row.get('machine')!r}",
                )

    scripts = state / "sessions"
    for script in sorted(scripts.glob("*.sh")):
        tmux = script.stem
        title = tmux.removeprefix("cx-") if tmux.startswith("cx-") else tmux[2:]
        title = title.removeprefix("r-")
        if title not in slots and not any(row.get("title") == title for row in local_rows):
            add("orphan-script", title, script, "no slot or local registry row")
        try:
            for line in script.read_text(encoding="utf-8").splitlines():
                assignment = re.match(r"\s*(ai_name|tmux_session)=([^;]+)$", line)
                if not assignment:
                    continue
                key, raw = assignment.groups()
                values = shlex.split(raw)
                if len(values) != 1 or "$" in values[0]:
                    continue
                expected = title if key == "ai_name" else tmux
                if values[0] != expected:
                    add("script-agreement", title, script, f"{key} is {values[0]!r}; expected {expected!r}")
        except (OSError, UnicodeError, ValueError) as exc:
            add("script-unreadable", title, script, str(exc))
    for lock in state.glob("ai-watcher-lock-*"):
        tmux = lock.name.removeprefix("ai-watcher-lock-")
        title = re.sub(r"^(?:cx|c|g|p)(?:-r)?-", "", tmux)
        if title not in slots and not any(row.get("title") == title for row in local_rows):
            add("orphan-lock", title, lock, "no slot or local registry row; lock ownership was not tested")
    for meta_path in sorted(state.glob("session-meta-*.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                raise ValueError("metadata is not an object")
            title = meta["ai_name"]
            worktree = Path(meta["worktree_dir"]) if meta.get("worktree_dir") else None
            if worktree:
                owner_repo, _location = owning_repo(worktree)
                if owner_repo is not None and owner_repo in repos:
                    check(title, owner_repo, meta_path)
            naming.validate_artifact_agreement(
                title,
                engine=meta["engine"],
                session=meta["session"],
                remote=meta.get("is_remote", False),
                worktree=worktree if worktree and WORKTREES in worktree.parts else None,
            )
            if meta_path.name != f"session-meta-{meta['session']}.json":
                add("script-agreement", title, meta_path, "metadata filename differs from its tmux identity")
            if worktree and title in slots and worktree != slots[title]:
                add("worktree-agreement", title, meta_path, "launcher worktree differs from the discovered slot")
        except naming.NamingConventionError as exc:
            add(
                str(exc).split(" rule refused", 1)[0].replace(" ", "-"),
                str(meta.get("ai_name", "unknown")),
                meta_path,
                str(exc),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            add("metadata-unreadable", meta_path.name, meta_path, str(exc))
    try:
        live_names = _tmux_session_names() if tmux_names is None else tmux_names
    except OSError as exc:
        live_names = []
        add("tmux-unavailable", "tmux", "tmux", str(exc))
    for tmux in live_names:
        parts = tmux.split("-", 1)
        if len(parts) != 2 or parts[0] not in ("c", "g", "p", "cx"):
            continue
        title = parts[1].removeprefix("r-")
        if title not in slots and not any(row.get("title") == title for row in local_rows):
            add("orphan-tmux", title, tmux, "no slot or local registry row")
    for namespace in sorted((home / "tasks").glob("*")):
        # UUID namespaces belong to sessions started outside this launcher.
        if (
            namespace.is_dir()
            and namespace.name not in slots
            and not any(row.get("title") == namespace.name for row in local_rows)
            and namespace.name not in native_names
            and not re.fullmatch(r"[0-9a-f-]{36}", namespace.name)
        ):
            add("orphan-task-namespace", namespace.name, namespace, "no slot or local registry row")
    return sorted(set(findings), key=lambda item: (item.rule, item.name, item.artifact))
