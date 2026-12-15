"""Delete every artifact of one session and free its name (``ai delete-session NAME``).

The command runs the steps that already exist, in a fixed order, and gives none of
them a bypass:

1. ``stop``: a session the run-state registry records is stopped through
   ``exit-session``'s path, by its recorded identities. A session it does not record is
   stopped only by killing a tmux session whose name is exactly one of NAME's, and only
   while this host holds NAME's name row and no other run-state record names that tmux
   session. On a host without tmux there is nothing to kill, and the step says so.
2. ``retire``: ``retire-session``, unchanged. It anchors the branch tips under
   ``refs/preserved/retire-session/``, then removes the checkout (its venv inside it),
   its canonical-registry entry and this machine's run-state rows.
3. ``branch``: each branch tip ``retire-session`` anchored is deleted when the branch
   still points at it, is checked out nowhere, and its tip is contained in its upstream
   or ``origin/main``, by ancestry or by ``retire-session``'s line-by-line content
   proof. Any other branch is kept and named in the report.
4. ``transcript``: the client adapter names the files that hold the session's
   transcript. Each is copied into ``<state>/session-deletions/<NAME>-<stamp>/``, read
   back and compared, and only then removed. The archive path is printed with a restore
   command for each copy.
5. ``release``: the name registry's ``reconcile`` for NAME's title, whose worktree and
   transcript tests now pass.

The first refusal stops the chain, naming that step's own message and the steps
already done. Every step reads current state, so a re-run resumes at the first step
not yet done. A dry run walks the same chain and writes nothing.

Run on a host where the session does not live, a recorded remote mirror routes the
whole command to the owning host over the channel ``exit-session --remote`` uses, and
the owning host's result is reported; the mirror is dropped once the owning host
acknowledges a completed deletion. A name row held by another host with no mirror is
refused with the command to run there.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import psutil
from portalocker.exceptions import LockException

from . import config as _config
from . import name_registry as reg
from . import session_exit, session_naming, tmux_binary
from . import session_migrate as _session_migrate
from . import session_registry as run_registry
from . import session_run_state as run_state
from .session_adopt import AdoptionError
from .session_migrate import _session_variants
from .session_retire import (
    LEDGER_FILENAME,
    RetireError,
    RetireResult,
    _containment_bases,
    _git,
    _resolve,
    _unlanded_lines,
    retire_session,
    session_worktree,
)

STEPS = ("stop", "retire", "branch", "transcript", "release")
ARCHIVE_DIRNAME = "session-deletions"
MANIFEST_FILENAME = "manifest.json"
REMOTE_TIMEOUT_SECONDS = 900
EXIT_REFUSED = 2


class DeleteRefused(Exception):
    """A step's refusal; the chain stops here, with every earlier step already done."""

    def __init__(self, step: str, message: str) -> None:
        super().__init__(message)
        self.step = step
        self.message = message


@dataclass
class Step:
    step: str
    status: str
    detail: str


@dataclass
class DeleteReport:
    """What a deletion did, or would do under ``dry_run``; also the receipt an owning host returns."""

    name: str
    dry_run: bool
    owning_host: str
    remote: bool = False
    steps: list[Step] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    archive: str | None = None
    restore: list[str] = field(default_factory=list)
    refused: dict | None = None

    @property
    def exit_code(self) -> int:
        if self.refused:
            return EXIT_REFUSED
        return 1 if self.warnings else 0

    def receipt(self) -> dict:
        return asdict(self)


@dataclass
class _Session:
    name: str
    repo: Path
    state: Path
    host: str
    projects_root: Path
    registry: reg.Registry | None
    registry_note: str
    name_token: str | None
    name_row: dict | None
    adapters: dict[str, object]
    timeout: float
    stopping: set[str] = field(default_factory=set)
    retired: RetireResult | None = None
    report: DeleteReport | None = None


def _name_row(registry: reg.Registry, title: str) -> tuple[str | None, dict | None]:
    rows = [(token, row) for token, row in registry.snapshot().rows.items() if row.get("title") == title]
    rows = [(token, row) for token, row in rows if row.get("kind") != "spare"]
    if len(rows) > 1:
        raise DeleteRefused(
            "route", f"several name rows hold the title {title} ({', '.join(t for t, _ in rows)}); release each by hand"
        )
    return rows[0] if rows else (None, None)


def _open(name: str, repo: Path | None, timeout: float) -> _Session:
    from . import name_commands

    registry, note = name_commands.existing_registry()
    token, row = None, None
    host = name_commands._host()
    projects_root = name_commands._projects_root()
    if registry is not None:
        try:
            token, row = _name_row(registry, name)
        except reg.RegistryError as exc:
            raise DeleteRefused("route", f"the name registry cannot be read: {exc}") from exc
    if row is not None and not session_naming.machine_identity(host).holds(row):
        owner = row.get("machine")
        raise DeleteRefused(
            "route",
            f"{name} is held by {owner}, and this host has no remote mirror of it to route the deletion through; "
            f"run this on {owner}: ai delete-session {name}",
        )
    if repo is None and row is not None and row.get("repo") and (projects_root / str(row["repo"])).is_dir():
        repo = projects_root / str(row["repo"])
    if repo is None:
        from .session import detect_repo_root

        repo = detect_repo_root() or Path.cwd()
    return _Session(
        name=name,
        repo=Path(repo).resolve(),
        state=_config.get_xdg_state_home(),
        host=host,
        projects_root=projects_root,
        registry=registry,
        registry_note=note,
        name_token=token,
        name_row=row,
        adapters=name_commands._adapters(),
        timeout=timeout,
    )


def _record_names(record: dict) -> set[str]:
    recipe = record.get("boot_recipe")
    remote = record.get("remote")
    names = (
        record.get("name"),
        recipe.get("session_name") if isinstance(recipe, dict) else None,
        remote.get("session") if isinstance(remote, dict) else None,
    )
    return {name for name in names if isinstance(name, str)}


def _stop(s: _Session, dry_run: bool) -> Step:
    try:
        doc = run_registry.load_registry()
        rs_host = _config.load_config(read_only=True).get("machine", {}).get("host_id") or doc["machine"]
        key = session_exit._registry_name(doc, s.name, session_naming.machine_identity(rs_host))
    except (ValueError, OSError, KeyError, TypeError, run_registry.RegistryError) as exc:
        raise DeleteRefused("stop", str(exc)) from exc
    row = next((r for r in doc["sessions"] if r.get("kind") == "local" and r.get("name") == key), None)
    has_tmux = tmux_binary.which() is not None
    live = sorted(set(_session_migrate._tmux_names()) & {s.name, *_session_variants(s.name)}) if has_tmux else []
    if row is not None:
        return _stop_registered(s, key, row, live, dry_run)
    if not has_tmux:
        return Step("stop", "skipped", f"no run-state record names {s.name}, and tmux is not installed on this host")
    if not live:
        return Step("stop", "skipped", f"no run-state record and no tmux session names {s.name}")
    if s.name_row is None or not session_naming.machine_identity(s.host).holds(s.name_row):
        raise DeleteRefused(
            "stop",
            f"tmux session {', '.join(live)} is in no run-state record, and this host holds no name row for "
            f"{s.name}, so nothing proves it is this session",
        )
    for target in live:
        others = sorted({str(r.get("name")) for r in doc["sessions"] if target in _record_names(r)})
        if others:
            raise DeleteRefused(
                "stop", f"tmux session {target} is named in the run-state record of {', '.join(others)}; stop that"
            )
    s.stopping.update(live)
    if dry_run:
        return Step("stop", "would", f"would kill tmux session {', '.join(live)} by its exact name")
    for target in live:
        try:
            session_exit._tmux(["kill-session", "-t", f"={target}"])
        except ValueError as exc:
            raise DeleteRefused("stop", f"tmux kill-session {target} failed: {exc}") from exc
    left = sorted(set(_session_migrate._tmux_names()) & set(live))
    if left:
        raise DeleteRefused("stop", f"tmux session {', '.join(left)} is still running after kill-session")
    return Step("stop", "done", f"killed tmux session {', '.join(live)}")


def _stop_registered(s: _Session, key: str, row: dict, live: list[str], dry_run: bool) -> Step:
    if row.get("run_state") != "running" and not live:
        return Step("stop", "skipped", f"{key} is not running (run state {row.get('run_state')})")
    try:
        row, targets, self_exit = session_exit.resolve_exit(key)
    except (ValueError, OSError, KeyError, TypeError, psutil.Error, run_registry.RegistryError, LockException) as exc:
        raise DeleteRefused("stop", str(exc)) from exc
    if self_exit:
        raise DeleteRefused(
            "stop", f"{key} is the session running this command; run `ai delete-session {s.name}` from another one"
        )
    s.stopping.update(live)
    if dry_run:
        return Step("stop", "would", f"would exit {key} through exit-session; verified targets: {targets}")
    result = session_exit.exit_session(
        key,
        host=row["owning_host"],
        generation=row["generation"],
        timeout=s.timeout,
        agent=session_exit.ProcessIdentity(**targets["agent"]) if targets.get("agent") else None,
        supervisor=session_exit.ProcessIdentity(**targets["supervisor"]) if targets.get("supervisor") else None,
        tmux=session_exit.TmuxIdentity(**targets["tmux"]) if targets.get("tmux") else None,
    )
    if not result.complete:
        detail = "registry committed; cleanup incomplete" if result.registry_committed else "nothing signalled"
        raise DeleteRefused("stop", f"{key}: {detail}: {'; '.join(result.errors)}")
    return Step("stop", "done", f"exited {key}; verified process cleanup complete")


def _retire(s: _Session, dry_run: bool) -> Step:
    from .session import registered_worktrees

    slot = s.repo / ".worktrees" / s.name
    try:
        session_worktree(s.repo, s.name, registered_worktrees(s.repo))
    except RetireError as exc:
        if str(exc).startswith(f"{slot} is not a registered worktree") and not slot.exists():
            return Step("retire", "skipped", f"no worktree of {s.repo} belongs to {s.name}")
        raise DeleteRefused("retire", str(exc)) from exc
    except OSError as exc:
        raise DeleteRefused("retire", f"the worktrees of {s.repo} cannot be listed: {exc}") from exc

    def after_stop() -> list[str]:
        return [name for name in _session_migrate._tmux_names() if name not in s.stopping]

    try:
        result = retire_session(s.repo, s.name, dry_run=dry_run, tmux_names=after_stop if dry_run else None)
    except (AdoptionError, RuntimeError) as exc:
        raise DeleteRefused("retire", str(exc)) from exc
    s.retired = result
    if s.report is not None:
        s.report.warnings.extend(result.warnings)
    anchored = ", ".join(f"{a.branch} at {a.ref}" for a in result.anchors) or "no branch"
    verb = "would retire" if dry_run else "retired"
    return Step(
        "retire",
        "would" if dry_run else "done",
        f"{verb} {result.worktree} ({result.branch or 'detached HEAD'} at {result.head[:12]}); anchors {anchored}",
    )


def _ledger_tips(s: _Session) -> tuple[dict[str, str], dict[str, str]]:
    """The branch tips and anchors of NAME's latest recorded retirement from this repository."""
    if s.retired is not None:
        return {a.branch: a.tip for a in s.retired.anchors}, {a.ref: a.tip for a in s.retired.anchors}
    path = s.state / LEDGER_FILENAME
    latest: dict = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    except OSError as exc:
        raise DeleteRefused("branch", f"the retirement ledger {path} cannot be read: {exc}") from exc
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("name") == s.name and row.get("repo") == str(s.repo):
            latest = row
    tips, anchors = latest.get("branch_tips"), latest.get("anchors")
    return (tips if isinstance(tips, dict) else {}), (anchors if isinstance(anchors, dict) else {})


def _checked_out(repo: Path) -> dict[str, str]:
    listing = _git(repo, "worktree", "list", "--porcelain")
    if listing.returncode != 0:
        raise DeleteRefused("branch", f"git worktree list failed in {repo}: {(listing.stderr or '').strip()}")
    found: dict[str, str] = {}
    current = ""
    for line in listing.stdout.splitlines():
        if line.startswith("worktree "):
            current = line[len("worktree ") :]
        elif line.startswith("branch refs/heads/"):
            found[line[len("branch refs/heads/") :]] = current
    return found


def _contained(repo: Path, branch: str, tip: str) -> str | None:
    """Why ``tip`` is not contained in its upstream or ``origin/main``, or None when it is."""
    bases = _containment_bases(repo, branch)
    if not bases:
        return "there is no upstream and no origin/main to prove its tip is contained in"
    for base in bases:
        if (
            _git(repo, "merge-base", "--is-ancestor", tip, base).returncode == 0
            or _unlanded_lines(repo, tip, base) == {}
        ):
            return None
    return f"its tip {tip[:12]} is in neither its upstream nor origin/main"


def _branch(s: _Session, dry_run: bool) -> Step:
    tips, anchors = _ledger_tips(s)
    if not tips:
        return Step("branch", "skipped", f"no retirement of {s.name} from {s.repo} is recorded, so no tip is anchored")
    checked_out = _checked_out(s.repo)
    planned = s.retired is not None and s.retired.dry_run
    if planned and s.retired is not None:
        retiring = s.retired.worktree.as_posix()
        checked_out = {branch: path for branch, path in checked_out.items() if Path(path).as_posix() != retiring}
    delete: list[tuple[str, str]] = []
    for branch, tip in sorted(tips.items()):
        current = _resolve(s.repo, f"refs/heads/{branch}")
        if current is None:
            continue
        refs = [ref for ref, anchored in anchors.items() if anchored == tip]
        if current != tip:
            reason = f"it moved to {current[:12]} after its tip {tip[:12]} was anchored"
        elif branch in checked_out:
            reason = f"it is checked out in {checked_out[branch]}"
        elif not planned and not any(_resolve(s.repo, ref) == tip for ref in refs):
            reason = f"no anchor holds its tip {tip[:12]}"
        else:
            reason = _contained(s.repo, branch, tip)
        if reason:
            where = f"; anchored at {', '.join(refs)}" if refs else ""
            if s.report is not None:
                s.report.kept.append(f"branch {branch} ({reason}){where}")
        else:
            delete.append((branch, tip))
    if not delete:
        return Step("branch", "done", "no branch to delete")
    names = ", ".join(branch for branch, _ in delete)
    if dry_run:
        return Step("branch", "would", f"would delete {names}")
    for branch, tip in delete:
        removed = _git(s.repo, "update-ref", "-m", "delete-session", "-d", f"refs/heads/{branch}", tip)
        if removed.returncode != 0:
            raise DeleteRefused("branch", f"could not delete {branch}: {(removed.stderr or '').strip()}")
        _git(s.repo, "config", "--remove-section", f"branch.{branch}")
    return Step("branch", "done", f"deleted {names}; their tips stay anchored")


def _digests(path: Path) -> dict[str, str]:
    """Each file's SHA-256 under ``path`` (or of ``path`` itself), keyed by its relative path; a symlink by its target."""
    if path.is_symlink():
        return {"": f"link:{path.readlink()}"}
    if path.is_file():
        return {"": hashlib.sha256(path.read_bytes()).hexdigest()}
    found: dict[str, str] = {}
    for root, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            entry = Path(root, name)
            rel = entry.relative_to(path).as_posix()
            if entry.is_symlink():
                found[rel] = f"link:{entry.readlink()}"
            elif entry.is_file():
                found[rel] = hashlib.sha256(entry.read_bytes()).hexdigest()
            else:
                found[rel] = "dir"
    return found


def _restore_command(archived: Path, original: Path) -> str:
    if sys.platform == "win32":
        return f"Copy-Item -Recurse -LiteralPath '{archived}' -Destination '{original}'"
    return f"cp -a {shlex.quote(str(archived))} {shlex.quote(str(original))}"


def _session_worktree(s: _Session) -> Path:
    if s.name_row is not None and reg.worktree_path(s.name_row, s.projects_root) is not None:
        return reg.worktree_path(s.name_row, s.projects_root)  # type: ignore[return-value]
    if s.retired is not None:
        return s.retired.worktree
    return s.repo / ".worktrees" / s.name


def _transcript(s: _Session, dry_run: bool) -> Step:
    from . import session_clients

    worktree = _session_worktree(s).resolve(strict=False)
    client = s.name_row.get("client") if s.name_row is not None else None
    clients = [str(client)] if client else list(s.adapters)
    found: list[tuple[str, Path]] = []
    for name in clients:
        try:
            adapter = s.adapters.get(name) or session_clients.adapter(name)
            paths = adapter.transcript_paths(worktree, s.name)  # type: ignore[attr-defined]
        except (KeyError, OSError, ValueError) as exc:
            raise DeleteRefused(
                "transcript", f"the {name} store cannot say what holds {s.name}'s transcript: {exc}"
            ) from exc
        found.extend((name, path) for path in paths)
    if not found:
        return Step("transcript", "skipped", f"no {' or '.join(clients)} store holds a transcript of {worktree}")
    listed = ", ".join(str(path) for _, path in found)
    if dry_run:
        return Step("transcript", "would", f"would archive and remove {listed}")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    archive = s.state / ARCHIVE_DIRNAME / f"{s.name}-{stamp}"
    entries: list[dict] = []
    try:
        archive.mkdir(parents=True)
        for index, (name, path) in enumerate(found):
            archived = archive / name / f"{index}-{path.name}"
            archived.parent.mkdir(parents=True, exist_ok=True)
            if path.is_dir() and not path.is_symlink():
                shutil.copytree(path, archived, symlinks=True, copy_function=shutil.copy2)
            else:
                shutil.copy2(path, archived, follow_symlinks=False)
            entries.append({"client": name, "original": str(path), "archived": str(archived)})
        for entry in entries:
            if _digests(Path(entry["original"])) != _digests(Path(entry["archived"])):
                raise DeleteRefused(
                    "transcript",
                    f"the archive copy of {entry['original']} does not read back the same, so nothing was "
                    f"removed; the partial archive is {archive}",
                )
        (archive / MANIFEST_FILENAME).write_text(
            json.dumps({"name": s.name, "worktree": str(worktree), "artifacts": entries}, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise DeleteRefused("transcript", f"archiving into {archive} failed, so nothing was removed: {exc}") from exc
    if s.report is not None:
        s.report.archive = str(archive)
        s.report.restore = [_restore_command(Path(e["archived"]), Path(e["original"])) for e in entries]
    for entry in entries:
        original = Path(entry["original"])
        try:
            if original.is_dir() and not original.is_symlink():
                shutil.rmtree(original)
            else:
                original.unlink()
        except OSError as exc:
            raise DeleteRefused("transcript", f"{original} was archived but could not be removed: {exc}") from exc
    return Step("transcript", "done", f"archived and removed {listed}")


def _release(s: _Session, dry_run: bool) -> Step:
    if s.registry is None:
        return Step("release", "skipped", f"no name registry on this host: {s.registry_note}")
    if s.name_row is None or s.name_token is None:
        return Step("release", "skipped", f"no name row holds the title {s.name}")
    if dry_run:
        return Step("release", "would", f"would release {s.name_token} once its worktree and transcript are gone")
    try:
        report = reg.reconcile(
            s.registry,
            s.host,
            projects_root=s.projects_root,
            adapters=s.adapters,
            host_alias=session_naming.resolve_host_alias(),
            title=s.name,
        )
    except (reg.RegistryError, session_naming.HostAliasError) as exc:
        raise DeleteRefused("release", str(exc)) from exc
    if s.name_token in report.released:
        return Step("release", "done", f"released {s.name_token}")
    why = report.held.get(s.name_token, "the reconcile did not release it")
    raise DeleteRefused("release", f"{s.name_token} is still held: {why}")


RUNNERS: dict[str, Callable[[_Session, bool], Step]] = {
    "stop": _stop,
    "retire": _retire,
    "branch": _branch,
    "transcript": _transcript,
    "release": _release,
}


def _mirror(name: str) -> dict | None:
    found: list[dict] = []
    for candidate in (name, *_session_variants(name)):
        try:
            mirror = session_exit.remote_mirror(candidate)
        except (ValueError, run_registry.RegistryError) as exc:
            raise DeleteRefused("route", str(exc)) from exc
        if mirror is not None and mirror not in found:
            found.append(mirror)
    if len(found) > 1:
        names = ", ".join(str(m.get("name")) for m in found)
        raise DeleteRefused("route", f"several remote mirrors name {name} ({names}); delete it on its owning host")
    return found[0] if found else None


def _remote(mirror: dict, name: str, *, dry_run: bool, timeout: float) -> DeleteReport:
    title = run_state.canonical_name(str((mirror.get("remote") or {}).get("session") or ""))
    command = ["ai", "delete-session", title, "-y", "--receipt", "-t", str(timeout), *(["-n"] if dry_run else [])]
    try:
        done = subprocess.run(
            session_exit.owning_host_command(mirror, command),
            capture_output=True,
            text=True,
            check=False,
            timeout=REMOTE_TIMEOUT_SECONDS + 2 * timeout,
        )
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise DeleteRefused("route", f"the owning host could not be reached: {exc}") from exc
    receipt = next(
        (line for line in reversed((done.stdout or "").splitlines()) if line.startswith("{")),
        None,
    )
    try:
        data = json.loads(receipt) if receipt else None
    except ValueError:
        data = None
    owner = mirror.get("owning_host")
    if (
        not isinstance(data, dict)
        or data.get("name") != title
        or data.get("dry_run") is not dry_run
        or not isinstance(data.get("owning_host"), str)
        or not data["owning_host"]
        or not isinstance(data.get("steps"), list)
        or (owner and not session_naming.machine_identity(str(owner)).matches(data["owning_host"]))
    ):
        raise DeleteRefused("route", f"the owning host did not acknowledge the deletion (exit {done.returncode})")
    report = DeleteReport(
        name=name,
        dry_run=dry_run,
        owning_host=data["owning_host"],
        remote=True,
        steps=[Step(**step) for step in data["steps"] if isinstance(step, dict)],
        kept=list(data.get("kept") or []),
        warnings=list(data.get("warnings") or []),
        archive=data.get("archive"),
        restore=list(data.get("restore") or []),
        refused=data.get("refused"),
    )
    if not dry_run and not report.refused:
        _drop_mirror(mirror, report)
    return report


def _drop_mirror(mirror: dict, report: DeleteReport) -> None:
    def drop(doc: dict) -> bool:
        kept = [row for row in doc["sessions"] if row.get("id") != mirror.get("id")]
        changed = len(kept) != len(doc["sessions"])
        doc["sessions"] = kept
        return changed

    try:
        run_registry._mutate(drop, timeout=2)
    except (OSError, run_registry.RegistryError, LockException) as exc:
        report.warnings.append(f"the session is deleted, but this host's remote mirror of it stays: {exc}")


def delete_session(name: str, *, repo: Path | None, dry_run: bool, timeout: float, local: bool = False) -> DeleteReport:
    """Run the chain for ``name``; see the module docstring. Never raises a step's refusal: the report holds it."""
    try:
        mirror = None if local else _mirror(name)
        if mirror is not None:
            return _remote(mirror, name, dry_run=dry_run, timeout=timeout)
        s = _open(name, repo, timeout)
    except DeleteRefused as exc:
        from . import name_commands

        report = DeleteReport(name=name, dry_run=dry_run, owning_host=name_commands._host())
        report.refused = {"step": exc.step, "message": exc.message}
        return report
    report = DeleteReport(name=name, dry_run=dry_run, owning_host=s.host)
    s.report = report
    for step in STEPS:
        try:
            report.steps.append(RUNNERS[step](s, dry_run))
        except DeleteRefused as exc:
            report.refused = {"step": exc.step, "message": exc.message}
            break
    return report
