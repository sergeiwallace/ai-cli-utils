"""Read-only census of launcher-managed Codex sessions."""

import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import TypedDict

import psutil


class LiveCodexSession(TypedDict):
    thread_id: str
    registry_record_id: str


def _interactive_codex(process: psutil.Process) -> bool:
    """Recognize the launcher TUI, excluding services and headless invocations."""
    executable = Path(process.exe()).stem
    if not re.fullmatch(
        r"codex(?:-(?:aarch64|x86_64)-(?:apple-darwin|unknown-linux-(?:gnu|musl)|pc-windows-msvc))?", executable
    ):
        return False
    command = process.cmdline()
    if not command or process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD} or not process.is_running():
        return False
    args = iter(command[1:])
    for arg in args:
        if arg in {"-c", "--config"}:
            next(args, None)
        elif arg == "--":
            break
        elif not arg.startswith("-"):
            return arg not in {"app-server", "exec", "e", "review"}
    return True


def live_codex_sessions() -> list[LiveCodexSession] | None:
    """Return verified thread and registry IDs for live interactive Codex sessions.

    An empty list is a successful census with no matches. None means a required
    source could not be read. Dead or ambiguous sessions are omitted.
    """
    from . import codex_session, config, session_registry, tmux_binary
    from .session import _session_slot_name

    home = codex_session.codex_home()
    try:
        paths = sorted((home / codex_session.BINDINGS_DIR).iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        return None
    try:
        with config.inspection_only():
            registry = session_registry.load_registry()["sessions"]
            result = codex_session._tmux(
                "list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{pane_pid}\t#{pane_dead}"
            )
        index = (home / codex_session.INDEX_FILE).read_text(encoding="utf-8")
        names = dict(codex_session._current_thread_names(codex_session._parse_index(index, strict=True)))
        bindings = {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in paths
            if path.suffix == ".json" and codex_session._thread_id(path.stem)
        }
    except (OSError, ValueError, session_registry.RegistryError):
        return None
    if result is None:
        return None
    if result.returncode:
        if (
            result.returncode == 1
            and tmux_binary.stderr_text(result.stderr)
            and tmux_binary.is_no_server_error(result.stderr)
        ):
            return []
        return None

    panes: dict[str, list[tuple[str, int, bool]]] = defaultdict(list)
    pane_uses: Counter[str] = Counter()
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 4:
            return None
        session, pane, pid, dead = fields
        if not session or not re.fullmatch(r"%[0-9]+", pane) or dead not in {"0", "1"}:
            return None
        if dead == "0" and (not re.fullmatch(r"[0-9]{1,10}", pid) or not 0 < int(pid) <= 0xFFFFFFFF):
            return None
        panes[session].append((pane, int(pid) if dead == "0" else 0, dead == "1"))
        pane_uses[pane] += 1

    records: dict[str, list[str | None]] = defaultdict(list)
    for record in registry:
        if not isinstance(record, dict) or not isinstance(record.get("name"), str):
            return None
        if record.get("kind") == "local":
            identifier = record.get("id")
            records[record["name"]].append(identifier if isinstance(identifier, str) and identifier else None)

    name_uses = Counter(names.values())
    census: list[LiveCodexSession] = []
    for thread, binding in bindings.items():
        if not isinstance(binding, dict) or binding.get("thread_id") != thread:
            continue
        session = binding.get("tmux_session")
        name = names.get(thread)
        written_at = binding.get("written_at")
        if (
            not isinstance(session, str)
            or not session.startswith("cx-")
            or not name
            or name != _session_slot_name("cx", session)
            or name_uses[name] != 1
            or isinstance(written_at, bool)
            or not isinstance(written_at, (int, float))
            or not 0 < written_at < math.inf
        ):
            continue
        session_panes = panes.get(session, [])
        identifiers = records.get(session, [])
        if len(session_panes) != 1 or len(identifiers) != 1 or identifiers[0] is None:
            continue
        pane, pid, dead = session_panes[0]
        if dead or pane != binding.get("pane_id") or pane_uses[pane] != 1:
            continue
        try:
            root = psutil.Process(pid)
            codex_count = 0
            for process in [root, *root.children(recursive=True)]:
                try:
                    if _interactive_codex(process):
                        codex_count += 1
                except psutil.NoSuchProcess:
                    continue
            if codex_count == 1 and root.is_running():
                census.append({"thread_id": thread, "registry_record_id": identifiers[0]})
        except psutil.NoSuchProcess:
            continue
        except (OSError, psutil.Error, SystemError):
            return None
    return census
