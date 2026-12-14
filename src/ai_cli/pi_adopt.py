"""Transfer a saved Pi conversation into the store read by Pi's --continue."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

import psutil

from .session_adopt import AdoptionError
from .session_clients import Pi, Record, pi_directory

if TYPE_CHECKING:
    from .adopt_migrate import Destination, Transfer


def _agent_directory(workspace: Path) -> Path:
    configured = os.environ.get("PI_CODING_AGENT_DIR")
    directory = Path(configured).expanduser() if configured else Path.home() / ".pi" / "agent"
    return (workspace / directory).resolve()


def _session_directory(workspace: Path, agent: Path) -> tuple[Path, bool]:
    default = agent / "sessions" / pi_directory(str(workspace))
    configured = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    if not configured:
        for settings in (workspace / ".pi" / "settings.json", agent / "settings.json"):
            try:
                values = json.loads(settings.read_bytes())
            except FileNotFoundError:
                continue
            except ValueError as exc:
                raise AdoptionError(f"cannot read Pi settings {settings}") from exc
            configured = values.get("sessionDir") if isinstance(values, dict) else None
            if configured:
                if not isinstance(configured, str):
                    raise AdoptionError(f"invalid Pi sessionDir in {settings}")
                break
    directory = (workspace / Path(configured).expanduser()).resolve() if configured else default
    return directory, directory != default


def _is_pi_process(name: str, argv: list[str]) -> bool:
    launchers = [Path(arg.replace("\\", "/")).stem.lower() for arg in argv[:2]]
    is_pi = Path(name or "").stem.lower() == "pi" or "pi" in launchers
    if len(argv) > 1 and launchers[0] in {"node", "nodejs"}:
        is_pi |= "/pi-coding-agent/" in argv[1].replace("\\", "/")
    return is_pi


def _argv_session_name(argv: list[str]) -> str | None:
    for index, arg in enumerate(argv[1:], start=1):
        if arg == "--name" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--name="):
            return arg.partition("=")[2]
    return None


def find_live_pi_pids(*workspaces: Path, session_name: str = "") -> list[int]:
    """Return sorted PIDs of live Pi processes in ``workspaces`` or carrying ``--name session_name``."""
    targets: set[Path] = set()
    for workspace in workspaces:
        try:
            targets.add(workspace.resolve())
        except OSError:
            continue
    wanted_name = session_name.casefold() if session_name else ""
    pids: list[int] = []
    current_pid = os.getpid()
    try:
        iterator = psutil.process_iter()
    except (psutil.Error, OSError, SystemError):
        return []
    for process in iterator:
        try:
            if process.pid == current_pid:
                continue
            if process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                continue
            name = process.name() or ""
            argv = process.cmdline() or []
            if not _is_pi_process(name, argv):
                continue
            if wanted_name:
                proc_name = _argv_session_name(argv)
                if proc_name and proc_name.casefold() == wanted_name:
                    pids.append(process.pid)
                    continue
            if targets:
                cwd = Path(process.cwd()).resolve()
                if cwd in targets:
                    pids.append(process.pid)
        except (psutil.Error, OSError, SystemError):
            continue
    return sorted(pids)


def _require_stopped(path: Path, identity: str, *workspaces: Path) -> None:
    """Pi may also open an exact record from a different working directory."""
    try:
        for process in psutil.process_iter(["name", "status", "cmdline"]):
            info = process.info
            if info["status"] in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                continue
            argv = info["cmdline"] or []
            if not _is_pi_process(info["name"] or "", argv):
                continue
            if not argv:
                raise AdoptionError(
                    f"cannot verify Pi session {path} is stopped: pid {process.pid} has unreadable arguments"
                )
            try:
                cwd = Path(process.cwd()).resolve()
            except psutil.NoSuchProcess:
                continue
            for arg in argv[1:]:
                value = arg.removeprefix("--session=")
                if value == identity or (value.endswith(".jsonl") and (cwd / value).resolve() == path):
                    break
            else:
                if cwd not in workspaces:
                    continue
            raise AdoptionError(f"Pi session {path} may be live in pid {process.pid}; stop Pi before transferring it")
    except (psutil.Error, OSError, SystemError) as exc:
        raise AdoptionError(f"cannot verify Pi session {path} is stopped: process inspection failed") from exc


class PiAdoption(Pi):
    engine = "p"

    def _read_at(self, path: Path) -> Record:
        header = self._header(path)
        return header if isinstance(header, Record) else self._record(path, header)

    def _find(self, selector: str, source: Path | None, destination: Path, agent: Path) -> Record:
        selected = Path(selector).expanduser()
        if selected.suffix == ".jsonl":
            path = selected.resolve()
            if not path.is_file():
                raise AdoptionError(f"missing Pi session record {path}")
            record = self._read_at(path)
            if record.problem:
                raise AdoptionError(f"cannot read Pi session record {path}: {record.problem}")
            matches = [record]
        else:
            custom, _ = _session_directory(source or Path.cwd(), agent)
            paths = sorted(set((agent / "sessions").glob("*/*.jsonl")) | set(custom.glob("*.jsonl")))
            matches = []
            for path in paths:
                record = self._read_at(path)
                if selector in (record.session_id, record.title) and record.cwd != str(destination):
                    matches.append(record)
        if source is not None:
            matches = [
                record for record in matches if isinstance(record.cwd, str) and Path(record.cwd).resolve() == source
            ]
        if not matches:
            where = f" in workspace {source}" if source else ""
            raise AdoptionError(
                f"no Pi session record for {selector!r}{where} under {agent / 'sessions'}; supply its JSONL path"
            )
        if len(matches) != 1:
            raise AdoptionError(f"ambiguous Pi session {selector!r}; supply its exact JSONL path")
        return matches[0]

    def plan(self, selector: str, source: Path | None, destination: Destination) -> Transfer:
        from .adopt_migrate import Transfer
        from .session_migrate import _write_migration_file

        source_agent = _agent_directory(source or Path.cwd())
        target_agent = _agent_directory(destination.worktree)
        record = PiAdoption()._find(selector, source, destination.worktree, source_agent)
        if (
            record.problem
            or not isinstance(record.session_id, str)
            or not record.session_id
            or not isinstance(record.cwd, str)
            or not Path(record.cwd).is_absolute()
        ):
            raise AdoptionError(f"Pi session record {record.path} needs a readable header with an ID and absolute cwd")
        workspace = Path(record.cwd).resolve()
        path = record.path.resolve()
        identity = record.session_id
        _require_stopped(path, identity, workspace, destination.worktree)
        original = path.read_bytes()
        header, _, entries = original.partition(b"\n")
        metadata = json.loads(header)
        if (
            not isinstance(metadata, dict)
            or metadata.get("type") != "session"
            or metadata.get("id") != identity
            or metadata.get("cwd") != record.cwd
        ):
            raise AdoptionError(f"Pi session record {path} changed while planning")
        data = json.dumps({**metadata, "cwd": str(destination.worktree)}, ensure_ascii=False).encode() + b"\n" + entries

        def check_destination() -> tuple[Path, bool]:
            directory, filter_cwd = _session_directory(destination.worktree, target_agent)
            name = f"{path.stem}-{destination.title}.jsonl" if directory == path.parent else path.name
            target = directory / name
            installed = False
            for candidate in directory.glob("*.jsonl"):
                if candidate == target:
                    if candidate.is_symlink() or not candidate.is_file() or not candidate.read_bytes().startswith(data):
                        raise AdoptionError(f"Pi destination record already exists at {candidate}")
                    installed = True
                else:
                    header = self._header(candidate)
                    if isinstance(header, dict) and (not filter_cwd or header.get("cwd") == str(destination.worktree)):
                        raise AdoptionError(f"Pi --continue already has a record at {candidate}")
            return target, installed

        check_destination()

        def apply():
            """Keep the original as the retry source if Beads re-keying is interrupted."""
            _require_stopped(path, identity, workspace, destination.worktree)
            if path.read_bytes() != original:
                raise AdoptionError(f"Pi session record {path} changed after planning")
            target, installed = check_destination()
            if not installed:
                target.parent.mkdir(parents=True, exist_ok=True)
                _write_migration_file(target, data)

        assignee = record.title if isinstance(record.title, str) else None
        return Transfer(identity, workspace, (f"Copy Pi record and its history from {path}",), apply, assignee)
