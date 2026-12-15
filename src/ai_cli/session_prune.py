"""Local session evidence for inventory and reversible registry retirement."""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import (
    canonical_worktrees,
    config,
    launch_lock,
    name_registry,
    session_clients,
    session_naming,
    session_reconcile,
)
from . import session_registry as registry
from . import session_retire as retire
from . import session_run_state as state
from .name_sqlite import SqliteRegistry
from .session_migrate import _session_variants
from .stale_session_reaper import current_boot_generation, read_reaper_config

_CLIENTS = {"claude": "claude-code", "codex": "codex", "antigravity": "antigravity", "pi": "pi"}
_ENGINES = {"claude-code": "c", "codex": "cx", "pi": "p", "agy": "g", "antigravity": "g", "gemini": "g"}


def _recipe(record: dict) -> dict:
    recipe = record.get("boot_recipe")
    return recipe if isinstance(recipe, dict) else {}


def _normalize_client_token(value: object) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip().lower()
    if not raw:
        return ""
    mapped = _CLIENTS.get(state.FAMILIES.get(raw, raw), raw)
    if mapped == "agy":
        return "antigravity"
    if mapped in _ENGINES:
        return mapped
    for prefix, target in (
        ("claude", "claude-code"),
        ("codex", "codex"),
        ("antigravity", "antigravity"),
        ("agy", "antigravity"),
        ("gemini", "antigravity"),
        ("pi-", "pi"),
    ):
        if raw.startswith(prefix):
            return target
    return ""


def client_for(name: str, record: dict) -> str:
    recipe = _recipe(record)
    for value in (record.get("client"), record.get("family"), record.get("engine"), recipe.get("engine")):
        client = _normalize_client_token(value)
        if client:
            return client
    return _CLIENTS.get(state.family_for(name) or "", "")


def identity_name(entry: dict) -> str:
    title, client = entry.get("title"), entry.get("client")
    if entry.get("kind") not in ("session", "label") or not isinstance(title, str) or not title:
        return ""
    engine = _ENGINES.get(client) if isinstance(client, str) else None
    return f"{engine}-{title}" if engine else title


def catalog_snapshot(catalog, *, refresh: bool):
    if isinstance(catalog, SqliteRegistry):
        return catalog.inspect()
    return catalog.snapshot(fetch=refresh) if refresh else catalog.inspect()


@dataclass
class Sources:
    records: list[dict] = field(default_factory=list)
    worktrees: list[dict] = field(default_factory=list)
    identities: list[tuple[str, dict]] = field(default_factory=list)


@dataclass
class Evidence:
    classification: str
    client: str
    tmux: str
    checkout: str
    transcript: str
    heartbeat: str
    identity: str


class Inventory:
    def __init__(self, here, cfg, records, worktrees, snapshot, *, quick=False):
        self.here = here
        self.cfg = cfg
        self.quick = quick
        self.sources = defaultdict(Sources)
        self.roots = session_naming._projects_roots()
        self.slots = defaultdict(list)
        self.adapters = {}
        self.state_dir = config.get_xdg_state_home()
        self.heartbeat_paths = list((self.state_dir / "session-heartbeats").glob("*.json"))
        self.boot = current_boot_generation() if self.heartbeat_paths else None
        reaper = read_reaper_config(cfg)
        self.threshold = reaper.stale_after_seconds if reaper else retire.DEFAULT_STALE_AFTER_SECONDS
        self.tmux = None if quick else registry.local_tmux_inventory()
        for row in records:
            if (
                isinstance(row, dict)
                and isinstance(row.get("name"), str)
                and row.get("kind") == "local"
                and here.matches(row.get("owning_host") or here.host)
            ):
                self.sources[row["name"]].records.append(row)
        for row in worktrees:
            if isinstance(name := row.get("session_name"), str) and name:
                self.sources[name].worktrees.append(row)
        if snapshot is not None:
            for token, row in snapshot.rows.items():
                if here.holds(row) and (name := identity_name(row)):
                    self.sources[name].identities.append((token, row))
        self.by_title = defaultdict(list)
        for name, source in self.sources.items():
            self.by_title[state.canonical_name(name)].append(source)
        if not quick:
            for root in self.roots:
                for slot in root.glob("*/.worktrees/*"):
                    self.slots[slot.name].append(slot)
            for slot in self.state_dir.glob("probe-worktrees/*/*"):
                self.slots[slot.name].append(slot)

    def paths(self, title, sources):
        paths: dict[Path, None] = dict.fromkeys(self.slots.get(title, ()))
        for source in sources:
            for row in source.records:
                recipe = _recipe(row)
                for cwd in (row.get("cwd"), recipe.get("cwd")):
                    if isinstance(cwd, str) and Path(cwd).is_absolute():
                        paths[Path(cwd)] = None
                if isinstance(project := recipe.get("project"), str) and project:
                    for root in self.roots:
                        paths[root / project / ".worktrees" / title] = None
            for row in source.worktrees:
                paths[Path(row["path"])] = None
            for _, row in source.identities:
                for root in self.roots:
                    if (path := name_registry.worktree_path(row, root)) is not None:
                        paths[path] = None
        return list(paths)

    def transcript(self, client, paths, title):
        adapter_key = "agy" if client == "antigravity" else client
        if not client or (self.quick and (client != "claude-code" or not paths)):
            return "unknown"
        if adapter_key not in self.adapters:
            adapter = session_clients.adapter(adapter_key)
            adapter.write_index = False
            self.adapters[adapter_key] = adapter
        adapter = self.adapters[adapter_key]
        if self.quick:
            probes = [adapter.project_transcript_state(path) for path in paths]
        else:
            probes = [adapter.probe_transcript(path.resolve(), title).state for path in paths]
        if not probes:
            probes.append(adapter.probe_transcript(None, title).state)
        return next((status for status in ("present", "unknown") if status in probes), "absent")

    def evidence(self, name: str) -> Evidence:
        source = self.sources[name]
        title = state.canonical_name(name)
        family = self.by_title[title]
        client = next(
            (
                value
                for row in [*source.records, *source.worktrees, *(row for _, row in source.identities)]
                if (value := client_for("", row))
            ),
            client_for(name, {}),
        )
        paths = self.paths(title, family)
        checkout = "absent"
        for path in paths:
            try:
                path.stat()
            except FileNotFoundError:
                continue
            except OSError:
                checkout = "unknown"
            else:
                if (
                    path.parent.name == ".worktrees"
                    or path.name == title
                    or any(row["path"] == str(path) for item in family for row in item.worktrees)
                ):
                    checkout = "present"
                    break
        seen, fresh = retire._heartbeat_evidence(
            title, self.state_dir, self.threshold, self.boot, time.monotonic(), paths=self.heartbeat_paths
        )
        heartbeat = "fresh" if fresh else "stale" if seen else "absent"
        identity_rows = [row for item in family for _, row in item.identities]
        held = any(row.get("source") in name_registry.RETIREMENT_SOURCES for row in identity_rows)
        identity = "held" if held else ("registered" if identity_rows else "absent")
        probe = any(row.get("probe") for row in source.records) or bool(
            {"probe", "test"} & set(title.lower().split("-"))
        )
        sibling = next((f"{engine}-r-{title}" for engine in _ENGINES.values() if name == f"{engine}-{title}"), "")
        transcript = (
            "unchecked" if self.quick and (checkout != "absent" or held) else self.transcript(client, paths, title)
        )
        if self.quick and (transcript != "absent" or heartbeat != "absent"):
            return Evidence("UNVERIFIED", client, "unchecked", checkout, transcript, heartbeat, identity)
        if self.tmux is None:
            self.tmux = registry.local_tmux_inventory()
        live, complete = self.tmux
        aliases = {name, title, *_session_variants(title)}
        tmux = ", ".join(sorted(live & aliases)) or ("absent" if complete else "unknown")
        classification = "UNVERIFIED"
        if held:
            classification = "HELD"
        elif (
            sibling in live
            and name not in live
            and all(state.run_state(row) not in {"running", "relaunched"} for row in source.records)
        ):
            classification = "CANONICAL-DUPLICATE"
        elif tmux not in {"absent", "unknown"} or heartbeat == "fresh":
            classification = "LIVE"
        elif probe and tmux == "absent":
            classification = "PROBE/TEST"
        elif checkout == "present" or transcript == "present":
            classification = "LIVE"
        elif tmux == checkout == transcript == heartbeat == "absent":
            classification = "GONE"
        return Evidence(classification, client, tmux, checkout, transcript, heartbeat, identity)

    def can_apply(self, name):
        evidence = self.evidence(name)
        if evidence.classification not in {"GONE", "PROBE/TEST"} or evidence.checkout == "unknown":
            return False
        for source in self.by_title[state.canonical_name(name)]:
            if any(
                session_reconcile._process_alive(row) is not False or state.full_exit(row) for row in source.records
            ):
                return False
        return True


@launch_lock.released_on_return
def apply(name, before, cfg, catalog, here):
    """Reconfirm the exact rows under launch locks before retiring them.

    Git refs and the retirement ledger preserve recovery data across an interruption.
    The run-state recipe moves to the archive atomically within its existing private file.
    """
    title = state.canonical_name(name)
    try:
        session_naming.validate_session_text(name)
        session_naming.validate_session_text(title)
    except session_naming.NamingConventionError as exc:
        raise retire.RetireError(f"{name} is not a valid session key") from exc
    for key in sorted({name, title, *_session_variants(title)}):
        try:
            launch_lock.acquire(key, timeout=config.get_launch_lock_timeout(cfg))
        except launch_lock.LaunchLockTimeout as exc:
            raise retire.RetireError(f"{name} has a launch in progress") from exc
    snapshot = catalog_snapshot(catalog, refresh=True) if catalog else None
    inventory = Inventory(
        here, cfg, registry.load_registry()["sessions"], canonical_worktrees.session_entries(), snapshot
    )
    current = inventory.sources[name]
    if current != before or not inventory.can_apply(name):
        raise retire.RetireError(f"{name} changed or its absence could not be reconfirmed")

    for _, row in current.identities:
        if snapshot is None:
            raise retire.RetireError(f"{name} has a name identity but no name catalog snapshot was read")
        name_registry.retirement_hold(snapshot, row["title"])

    from .session import _current_branch

    anchors = {}
    for path in inventory.paths(title, [current]):
        linked_checkout = (path / ".git").is_file()
        repo = (
            path
            if linked_checkout
            else next((parent.parent for parent in path.parents if parent.name == ".worktrees"), None)
        )
        if repo is None:
            recipe = next((_recipe(row) for row in current.records), {})
            project = recipe.get("project")
            if isinstance(project, str) and project:
                repo = next((root / project for root in inventory.roots if (root / project).is_dir()), None)
        if repo is not None and repo.is_dir():
            root = retire._git(repo, "rev-parse", "--show-toplevel")
            if root.returncode != 0 or Path(root.stdout.strip()).resolve() != repo.resolve():
                repo = None
        if repo is None or not repo.is_dir():
            if path.exists() and any(row["path"] == str(path) for row in current.worktrees):
                raise retire.RetireError(f"cannot identify the repository for {name}")
            continue
        branch = _current_branch(path) if linked_checkout else None
        planned = retire._plan_anchors(repo, title, branch, probe=True)
        if linked_checkout:
            head = retire._resolve(path, "HEAD")
            if not head:
                raise retire.RetireError(f"cannot resolve the checkout commit for {name}")
            if not any(anchor.tip == head for anchor in planned):
                ref = f"refs/preserved/retire-session/checkout-{head}"
                planned.append(retire.Anchor("HEAD", ref, head, retire._resolve(repo, ref) == head))
        retire._write_anchors(repo, planned)
        anchors.update({anchor.ref: anchor.tip for anchor in planned})

    live, complete = registry.local_tmux_inventory()
    if (
        not complete
        or live.intersection({name, title, *_session_variants(title)})
        or retire._fresh_heartbeats(
            title, inventory.state_dir, inventory.threshold, current_boot_generation(), time.monotonic()
        )
    ):
        raise retire.RetireError(f"{name} may still be running; no rows were removed")
    retire._record_retirement(
        inventory.state_dir,
        {
            "time": datetime.now(UTC).isoformat(),
            "name": name,
            "anchors": anchors,
            "registry_entries": current.worktrees,
        },
    )
    if current.records:
        retire._drop_session_rows(name, dry_run=False, expected=current.records, exact=True, archive=True)
    for row in current.worktrees:
        canonical_worktrees.unregister_canonical_worktree(Path(row["path"]), dry_run=False, expected=row)
    for token, row in current.identities:
        name_registry.mark_identity_retirement(catalog, token, row, name_registry.RETIRED)
