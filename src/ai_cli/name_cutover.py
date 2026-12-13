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


def reconcile_quarantine(registry: reg.Registry, inventory: Inventory, *, dry_run: bool = False) -> ReconcileReport:
    """Turn each quarantine ``inventory`` accounts for into the spare or activation it proves (T35).

    A quarantined row is this inventory's when it equals one of the inventory's cached
    spares apart from its state. With a pending activation for the token it becomes that
    session; otherwise it becomes the unactivated spare again. Every other quarantine
    stays held. Runs while ordinary writes are off, as the cutover does. A dry run
    computes the same report from one snapshot and writes nothing.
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

    if dry_run:
        build(registry.snapshot())
        return report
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
        writes: dict[str, bytes | None] = {schema.meta_path(key): value.encode() for key, value in record.items()}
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


@dataclass
class CutoverCheck:
    problems: list[str] = field(default_factory=list)
    counts: dict[str, object] = field(default_factory=dict)


def _seed_attestation(repo: Path, snapshot: reg.Snapshot) -> str | None:
    """Why the database's seed is not the one the cutover record pins, or None when it is."""
    import tomllib

    from .name_import import CUTOVER_RECORD

    applied = {key: snapshot.meta.get(key) for key in ("seed_revision", "seed_sha256", "seed_oracle")}
    if not all(applied.values()):
        return "no seed is recorded in the registry database; run `ai seed-name-verdicts`"
    try:
        record = tomllib.loads((repo / CUTOVER_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"cannot read the cutover record {CUTOVER_RECORD.as_posix()}: {exc}"
    pinned = f"{record.get('oracle_commit')} {record.get('oracle_sha256')}"
    if applied["seed_oracle"] != pinned:
        return f"the seed was checked against the oracle {applied['seed_oracle']}, not the pinned {pinned}"
    return None


def cutover_check(database: reg.FleetRegistry) -> CutoverCheck:
    """Whether the database holds exactly the frozen tree, the attested seed and the cache-only quarantines."""
    check = CutoverCheck()
    snapshot = database.snapshot()
    frozen = frozen_record(snapshot)
    if frozen is None:
        check.problems.append("the registry database records no frozen tip of the old ref")
        return check
    source = old_store_of(database, frozen[0])
    tree = source.snapshot()
    if tree.tip != frozen[1]:
        check.problems.append(f"{frozen[0]} is at {tree.tip}, not its frozen tip {frozen[1]}")
        return check
    for token, row in sorted(tree.rows.items()):
        found = snapshot.rows.get(token)
        if found is None:
            check.problems.append(f"{token} is held at the frozen tip but not in the database")
        elif found != row:
            check.problems.append(f"{token} differs from its row at the frozen tip")
    extra = sorted(set(snapshot.rows) - set(tree.rows))
    quarantined = [token for token in extra if snapshot.rows[token].get("state") == reg.QUARANTINED]
    check.problems += [
        f"{token} is held in the database, not at the frozen tip, and is not quarantined"
        for token in extra
        if token not in quarantined
    ]
    if snapshot.migrations != tree.migrations:
        differing = sorted(set(snapshot.migrations) ^ set(tree.migrations)) or sorted(
            title for title in tree.migrations if snapshot.migrations.get(title) != tree.migrations[title]
        )
        check.problems.append(f"the renames differ from the frozen tip's: {', '.join(differing)}")
    seeded = {name for name, record in snapshot.manual.items() if record.get("via") == "seed"}
    for name, record in sorted(tree.manual.items()):
        if snapshot.manual.get(name) != record:
            check.problems.append(f"the manual name {name} differs from the frozen tip's")
    unexplained = sorted(snapshot.available - tree.available - seeded)
    missing = sorted(tree.available - snapshot.available)
    if unexplained:
        check.problems.append(
            f"the pool holds names neither the frozen tip nor the seed added: {', '.join(unexplained)}"
        )
    if missing:
        check.problems.append(f"the pool lacks names the frozen tip holds: {', '.join(missing)}")
    seed = _seed_attestation(database.repo, snapshot)
    if seed:
        check.problems.append(seed)
    held: dict[str, int] = {}
    for row in tree.rows.values():
        held[row["kind"]] = held.get(row["kind"], 0) + 1
    statuses = [entry["status"] for entry in (snapshot.statuses or {}).values()]
    check.counts = {
        "frozen_tip": frozen[1],
        "frozen_held": held,
        "quarantined": quarantined,
        "held": len(snapshot.rows),
        "names": len(snapshot.available),
        "seed_added": sorted(seeded),
        "approved": statuses.count("approved"),
        "rejected": statuses.count("rejected"),
        "scoped_verdicts": len(snapshot.verdicts or {}),
        "seed_revision": snapshot.meta.get("seed_revision"),
    }
    return check


_MIGRATION_FIELDS = frozenset(reg.migration_record("a", "a", "a", "a"))


def migration_problem(record: dict) -> str | None:
    """Why the old store cannot keep the rename ``record``, or None when it can."""
    if set(record) != _MIGRATION_FIELDS:
        return f"fields {sorted(set(record) ^ _MIGRATION_FIELDS)} are missing or unknown"
    if record["schema"] != 1:
        return f"schema {record['schema']!r} is not 1"
    if record["status"] not in ("intent", "complete"):
        return f"status {record['status']!r} is not intent or complete"
    if (record["status"] == "complete") != bool(record["completed_at"]):
        return "completed_at is set exactly while the rename is complete"
    for key in ("old_title", "new_title", "machine"):
        if not isinstance(record[key], str) or not record[key] or reg._is_absolute(record[key]):
            return f"{key} {record[key]!r} is not a relative name"
    return None


@dataclass
class RollbackReport:
    exported: list[dict] = field(default_factory=list)
    migrations: list[dict] = field(default_factory=list)
    recreated: bool = False
    restored_policy: bool = False
    kept_frozen: bool = False


ROLLBACK_SUBJECT = "session-names: recreate"


def _policy_names_old_store(database: reg.FleetRegistry) -> bool:
    """Whether the local policy file names the git-tree store at its supported schema."""
    policy = reg.read_policy_file(database.policy_file)
    return policy.get("registry_backend") in (None, "git") and policy.get("schema") == reg.POLICY_SCHEMA


def _only_rollbacks_since(source: reg.GitRegistry, frozen_tip: str, tip: str) -> bool:
    """Whether ``tip`` descends from ``frozen_tip`` through commits rollback made and no others."""
    if source._git("merge-base", "--is-ancestor", frozen_tip, tip, check=False).returncode != 0:
        return False
    listed = source._git("log", "--format=%s", f"{frozen_tip}..{tip}", check=False)
    subjects = listed.stdout.decode().splitlines()
    return listed.returncode == 0 and bool(subjects) and all(line.startswith(ROLLBACK_SUBJECT) for line in subjects)


def _restored_generation(tree: reg.Snapshot) -> bytes:
    generation = json.loads(json.dumps(tree.generation))
    generation["policy"]["schema"] = reg.POLICY_SCHEMA
    return name_list.render_record(generation).encode("utf-8")


def rollback(database: reg.FleetRegistry, *, dry_run: bool = False) -> RollbackReport:
    """Recreate on the frozen old store every database hold and rename record it does not hold as it is.

    When the local policy file names the old store at schema 1 again, the same commit sets
    the old store's policy back to schema 1, so it allocates again. While the file still
    names Dolt the old store stays frozen, and a rerun after the switch only restores the
    policy. Refuses, writing nothing to either store, while database writes are on, when
    the old ref moved from its frozen tip other than by rollback's own commits, or when a
    hold or rename cannot be kept on the old store (a quarantine, a row the old store's
    validator refuses, or a malformed rename). Both stores then keep refusing ordinary
    allocation.
    """
    snapshot = database.snapshot()
    if snapshot.meta.get("writes_enabled") != "0":
        raise reg.WriteRefusedError(
            "the registry database still accepts writes; run `ai set-name-writes off` first; nothing was recreated"
        )
    frozen = frozen_record(snapshot)
    if frozen is None:
        raise reg.WriteRefusedError("the registry database records no frozen tip of the old ref; nothing was recreated")
    ref, frozen_tip = frozen
    source = old_store_of(database, ref)
    tree = source.snapshot()
    tip = remote_tip(source)
    if tip != tree.tip or (tip != frozen_tip and not _only_rollbacks_since(source, frozen_tip, tip or "")):
        raise reg.WriteRefusedError(
            f"{ref} is at {tip}, not its frozen tip {frozen_tip}: the old branch changed after the freeze"
        )
    report = RollbackReport(
        exported=[row for token, row in sorted(snapshot.rows.items()) if tree.rows.get(token) != row],
        migrations=[
            record for title, record in sorted(snapshot.migrations.items()) if tree.migrations.get(title) != record
        ],
    )
    unrepresentable = []
    for row in report.exported:
        problem = "it is cutover-quarantined" if row.get("state") == reg.QUARANTINED else reg.row_problem(row)
        if problem:
            unrepresentable.append(f"{row['token']} ({problem})")
    for record in report.migrations:
        problem = migration_problem(record)
        if problem:
            unrepresentable.append(f"the rename of {record.get('old_title')} ({problem})")
    if unrepresentable:
        raise reg.WriteRefusedError(
            f"the old store cannot hold {', '.join(unrepresentable)}; nothing was recreated and both stores still "
            "refuse allocation"
        )
    frozen_policy = _schema_of(tree) != reg.POLICY_SCHEMA
    restore = frozen_policy and _policy_names_old_store(database)
    report.kept_frozen = frozen_policy and not restore
    if dry_run or not (report.exported or report.migrations or restore):
        report.restored_policy = dry_run and restore
        return report
    checked_tip = tree.tip

    def build(current: reg.Snapshot) -> reg.Change:
        if current.tip != checked_tip:
            raise reg.WriteRefusedError(
                f"{ref} is at {current.tip}, not {checked_tip}: the old branch changed after the freeze; "
                "nothing was recreated"
            )
        writes: dict[str, bytes | None] = {reg.row_path(row["token"]): reg.checked_row(row) for row in report.exported}
        for record in report.migrations:
            writes[reg.migration_path(record["old_title"])] = reg.encode_json(record)
        restoring = ""
        if restore:
            writes[reg.GENERATION_JSON] = _restored_generation(current)
            restoring = f" and restore policy schema {reg.POLICY_SCHEMA}"
        return reg.Change(
            writes,
            f"{ROLLBACK_SUBJECT} {len(report.exported)} holds and {len(report.migrations)} renames "
            f"from the Dolt registry{restoring} (rollback)",
        )

    report.recreated = source.transact(build, exempt=True) is not None
    report.restored_policy = report.recreated and restore
    return report
