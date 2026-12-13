"""The fleet cutover from the git-tree registry to the Dolt database (design Phase 4)."""

from __future__ import annotations

import json
from dataclasses import dataclass

from . import name_list
from . import name_registry as reg
from . import name_schema as schema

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
