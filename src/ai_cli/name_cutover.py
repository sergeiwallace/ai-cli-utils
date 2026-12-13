"""The fleet cutover from the git-tree registry to the Dolt database (design Phase 4).

A host inventory is the JSON each host captures while it is locked for the freeze::

    {"host": "host-1", "pending": [], "cached_spares": [<spare row>, ...]}

``cached_spares`` are the spare rows of that host in its last-fetched copy of the old
registry; ``pending`` are its offline activations not yet published, each the spool
entry itself (a row plus ``"op"``). The import quarantines every cached token the old
store does not hold, so an old offline client cannot activate a name nobody else sees
as held; reconciling a quarantine turns it back into the spare, or the activation,
that inventory proves.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import name_list
from . import name_registry as reg
from . import name_schema as schema


@dataclass(frozen=True)
class Inventory:
    host: str
    cached_spares: dict[str, dict]
    activations: dict[str, dict]
    source: str


def read_inventory(path: Path) -> Inventory:
    """The inventory in ``path``; refuses one that is not a host's spare rows and spool entries."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise reg.WriteRefusedError(f"cannot read the inventory {path}: {exc}; nothing was written") from exc
    return parse_inventory(document, str(path))


def parse_inventory(document: object, source: str) -> Inventory:
    if not isinstance(document, dict) or not isinstance(document.get("host"), str) or not document["host"]:
        raise reg.WriteRefusedError(f"the inventory {source} names no host; nothing was written")
    host = document["host"]
    spares: dict[str, dict] = {}
    for row in document.get("cached_spares") or []:
        problem = reg.row_problem(row) if isinstance(row, dict) else "it is not a row"
        if problem is None and (row["kind"] != "spare" or row["state"] != "active"):
            problem = f"it is a {row['kind']} row in state {row['state']}, not an unactivated spare"
        if problem:
            token = row.get("token") if isinstance(row, dict) else None
            raise reg.WriteRefusedError(
                f"the inventory {source} lists a cached spare {token!r} that fails the row validator ({problem}); "
                "nothing was written"
            )
        spares[row["token"]] = row
    activations: dict[str, dict] = {}
    for entry in document.get("pending") or []:
        if not isinstance(entry, dict):
            raise reg.WriteRefusedError(
                f"the inventory {source} lists the pending activation {entry!r} by name only; "
                "capture each spool entry itself; nothing was written"
            )
        row = {key: value for key, value in entry.items() if key != "op"}
        problem = reg.row_problem(row)
        if problem:
            raise reg.WriteRefusedError(
                f"the inventory {source} lists a pending activation {row.get('token')!r} that fails the row "
                f"validator ({problem}); nothing was written"
            )
        activations[row["token"]] = row
    return Inventory(host, spares, activations, source)


def cached_union(inventories: list[Inventory]) -> dict[str, tuple[dict, str]]:
    """Every cached spare token across ``inventories`` with its row and the host that cached it.

    Two inventories that cache one token as different rows are refused: which machine
    may activate it is exactly what the quarantine has to keep, so neither is guessed.
    """
    union: dict[str, tuple[dict, str]] = {}
    for inventory in sorted(inventories, key=lambda item: item.host):
        for token, row in sorted(inventory.cached_spares.items()):
            seen = union.get(token)
            if seen is not None and seen[0] != row:
                raise reg.WriteRefusedError(
                    f"the inventories of {seen[1]} and {inventory.host} cache {token} as different spare rows; "
                    "nothing was written"
                )
            union.setdefault(token, (row, inventory.host))
    return union


def quarantined_row(row: dict) -> dict:
    return {**row, "state": reg.QUARANTINED}


@dataclass
class QuarantinePlan:
    quarantined: list[str] = field(default_factory=list)
    already_held: list[str] = field(default_factory=list)
    writes: dict[str, bytes | None] = field(default_factory=dict)


def quarantine_plan(held: dict[str, dict], inventories: list[Inventory]) -> QuarantinePlan:
    """The quarantine holds for every cached token no row in ``held`` already holds (T33, T34).

    A token ``held`` has keeps that row exactly as it is, whatever its kind or state.
    """
    plan = QuarantinePlan()
    for token, (row, _host) in sorted(cached_union(inventories).items()):
        if token in held:
            plan.already_held.append(token)
            continue
        plan.quarantined.append(token)
        plan.writes[reg.row_path(token)] = reg.checked_row(quarantined_row(row))
    return plan


@dataclass
class ReconcileReport:
    spares: list[str] = field(default_factory=list)
    activated: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    written: bool = False


def reconcile_quarantine(registry: reg.Registry, inventory: Inventory) -> ReconcileReport:
    """Turn each quarantine ``inventory`` accounts for into the spare or activation it proves (T35).

    A quarantined row is this inventory's when it equals one of the inventory's cached
    spares apart from its state. With a pending activation for the token it becomes that
    session; otherwise it becomes the unactivated spare again. Every other quarantine
    stays held. Runs while ordinary writes are off, as the cutover does.
    """
    report = ReconcileReport()

    def build(snapshot: reg.Snapshot) -> reg.Change | None:
        report.spares, report.activated, report.unresolved = [], [], []
        writes: dict[str, bytes | None] = {}
        for token, row in sorted(snapshot.rows.items()):
            if row.get("state") != reg.QUARANTINED:
                continue
            cached = inventory.cached_spares.get(token)
            if cached is None or quarantined_row(cached) != row:
                report.unresolved.append(token)
                continue
            activation = inventory.activations.get(token)
            if activation is None:
                writes[reg.row_path(token)] = reg.checked_row(cached)
                report.spares.append(token)
                continue
            changed = {key for key in reg.ROW_FIELDS if cached[key] != activation[key]}
            if activation["kind"] != "session" or not changed <= reg.SPARE_ACTIVATION_FIELDS:
                raise reg.WriteRefusedError(
                    f"the pending activation of {token} in {inventory.source} changes {sorted(changed)}, "
                    "not only the activation; nothing was written"
                )
            writes[reg.row_path(token)] = reg.checked_row(activation)
            report.activated.append(token)
        if not writes:
            return None
        return reg.Change(writes, f"session-names: reconcile cutover quarantines from {inventory.host}")

    report.written = registry.transact(build, exempt=True) is not None
    return report


FROZEN_REF, FROZEN_TIP, PRE_FREEZE_TIP = "frozen_ref", "frozen_tip", "pre_freeze_tip"


def remote_tip(source: reg.GitRegistry) -> str | None:
    """The old ref's tip on the remote now, read with ``ls-remote`` rather than any local copy."""
    listed = source._git("ls-remote", source.remote, source.ref, timeout=source.fetch_timeout_s(), check=False)
    if listed.returncode != 0:
        raise reg.RegistryUnreachableError(
            f"could not read {source.ref} from {source.remote}: {listed.stderr.decode(errors='replace').strip()}"
        )
    lines = listed.stdout.decode().split()
    return lines[0] if lines else None


def _schema_of(snapshot: reg.Snapshot) -> object:
    return ((snapshot.generation or {}).get("policy") or {}).get("schema", reg.POLICY_SCHEMA)


def _is_freeze_of(source: reg.GitRegistry, snapshot: reg.Snapshot, pre_freeze_tip: str) -> bool:
    """Whether ``snapshot`` is the freeze commit made directly on ``pre_freeze_tip``."""
    if snapshot.tip is None or _schema_of(snapshot) != reg.DOLT_POLICY_SCHEMA:
        return False
    parent = source._git("rev-parse", "--verify", "--quiet", f"{snapshot.tip}^", check=False).stdout.decode().strip()
    return parent == pre_freeze_tip


@dataclass
class FreezeReport:
    frozen_tip: str
    published: bool


def freeze(source: reg.GitRegistry, database: reg.Registry, pre_freeze_tip: str) -> FreezeReport:
    """Publish the schema-2 policy snapshot on the old ref and record the frozen tip in the database.

    The snapshot is one fast-forward commit on ``pre_freeze_tip`` that changes only the
    policy's schema, so every client refuses ordinary allocation on the old store. A
    ref that moved since ``pre_freeze_tip`` is refused. Run again after a freeze that
    published but was not recorded, it records the same tip.
    """
    published = False

    def build(snapshot: reg.Snapshot) -> reg.Change | None:
        nonlocal published
        if snapshot.tip != pre_freeze_tip:
            if _is_freeze_of(source, snapshot, pre_freeze_tip):
                return None
            raise reg.WriteRefusedError(
                f"{source.ref} is at {snapshot.tip}, not the recorded pre-freeze tip {pre_freeze_tip}: "
                "the old branch moved; nothing was published"
            )
        if snapshot.generation is None or not isinstance(snapshot.generation.get("policy"), dict):
            raise reg.WriteRefusedError(f"{source.ref} has no {reg.GENERATION_JSON} to freeze; nothing was published")
        generation = json.loads(json.dumps(snapshot.generation))
        generation["policy"]["schema"] = reg.DOLT_POLICY_SCHEMA
        published = True
        return reg.Change(
            {reg.GENERATION_JSON: name_list.render_record(generation).encode("utf-8")},
            "session-names: freeze the git-tree registry for the Dolt cutover",
        )

    source.transact(build, exempt=True)
    tip = remote_tip(source)
    if tip is None:
        raise reg.RegistryError(f"{source.ref} is gone from {source.remote} after the freeze")
    record = {FROZEN_REF: source.ref, FROZEN_TIP: tip, PRE_FREEZE_TIP: pre_freeze_tip}

    def note(snapshot: reg.Snapshot) -> reg.Change | None:
        recorded = {key: snapshot.meta.get(key) for key in record}
        if recorded == record:
            return None
        if recorded[FROZEN_TIP] not in (None, tip):
            raise reg.WriteRefusedError(
                f"the registry database already records the frozen tip {recorded[FROZEN_TIP]}, not {tip}; "
                "nothing was recorded"
            )
        writes = {schema.meta_path(key): value.encode() for key, value in record.items()}
        return reg.Change(writes, f"session-names: record the frozen tip {tip} of {source.ref}")

    database.transact(note, exempt=True)
    return FreezeReport(tip, published)


def frozen_record(snapshot: reg.Snapshot) -> tuple[str, str] | None:
    """The frozen ``(ref, tip)`` the database records, or None before the freeze."""
    ref, tip = snapshot.meta.get(FROZEN_REF), snapshot.meta.get(FROZEN_TIP)
    return (ref, tip) if ref and tip else None


def require_unmoved(source: reg.GitRegistry, frozen_tip: str) -> None:
    """Refuse unless the old ref on the remote still equals ``frozen_tip``."""
    tip = remote_tip(source)
    if tip != frozen_tip:
        raise reg.WriteRefusedError(
            f"{source.ref} is at {tip}, not its frozen tip {frozen_tip}: the old branch changed after the freeze"
        )


def old_store_of(database: reg.FleetRegistry, ref: str) -> reg.GitRegistry:
    """The old git-tree registry on ``ref`` of the database's own fleet repository and remote."""
    return reg.GitRegistry(
        database.repo,
        ref=ref,
        remote=database.remote,
        policy_file=database.policy_file,
        timeout_s=database.timeout_s,
        attempts=database.attempts,
    )


def enable_problems(database: reg.FleetRegistry, snapshot: reg.Snapshot) -> list[str]:
    """Every T-4.3 precondition of the enabling commit this host can check that does not hold."""
    problems = []
    policy = reg.read_policy_file(database.policy_file)
    if policy.get("schema") != reg.DOLT_POLICY_SCHEMA or policy.get("registry_backend") != "dolt":
        problems.append(
            f'{database.policy_file} is not schema = {reg.DOLT_POLICY_SCHEMA} with registry_backend = "dolt" '
            f"(it has schema {policy.get('schema')!r}, registry_backend {policy.get('registry_backend')!r})"
        )
    frozen = frozen_record(snapshot)
    if frozen is None:
        problems.append("the registry database records no frozen tip of the old ref; run `ai freeze-names` first")
    else:
        try:
            require_unmoved(old_store_of(database, frozen[0]), frozen[1])
        except reg.WriteRefusedError as exc:
            problems.append(str(exc))
    return problems


def set_writes(database: reg.FleetRegistry, enabled: bool) -> bool:
    """Set ``meta.writes_enabled`` in one Dolt commit; whether it changed. Enabling checks T-4.3 first."""
    value = "1" if enabled else "0"
    if enabled:
        problems = enable_problems(database, database.snapshot())
        if problems:
            raise reg.WriteRefusedError("the enabling commit refuses: " + "; ".join(problems) + "; writes stay off")
    seen = frozen_record(database.snapshot()) if enabled else None

    def build(snapshot: reg.Snapshot) -> reg.Change | None:
        if enabled and frozen_record(snapshot) != seen:
            raise reg.WriteRefusedError("the recorded frozen tip changed while it was checked; writes stay off")
        if snapshot.meta.get("writes_enabled") == value:
            return None
        verb = "enable" if enabled else "disable"
        return reg.Change({schema.meta_path("writes_enabled"): value.encode()}, f"session-names: {verb} Dolt writes")

    return database.transact(build, exempt=True) is not None
