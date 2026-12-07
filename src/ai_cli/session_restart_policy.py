"""Resolve restart settings and record decisions without dispatching recovery."""

import json
import os
import uuid
from collections import deque
from itertools import pairwise
from pathlib import Path

import portalocker

from . import atomic_file, config, output, session_reconcile
from . import session_registry as registry
from . import session_run_state as state

MODES = ("never", "if_running", "always")
INTERRUPTIONS = ("machine_reboot", "terminal_quit_or_crash")
TRIGGERS = ("machine_start", "terminal_start", "on_demand")
_DEFAULTS = {"relaunch": "if_running", "reattach": "if_running", "if_running_after": list(INTERRUPTIONS)}
_LOG_MAX_BYTES = 1024 * 1024
_LOG_BACKUPS = 3
_HISTORY_LIMIT = 10

_STALE_KEYS = {
    "session_relaunch.on_boot": "session_restart.relaunch",
    "session_relaunch.causes": "session_restart.relaunch",
    "iterm2.persistence.restore.enabled": "session_restart.reattach",
    "iterm2.persistence.restore.on_startup": "session_restart.reattach",
    "iterm2.persistence.restore.on_demand": "session_restart.reattach",
    "iterm2.persistence.restore.relaunch.on_terminal_reopen": "session_restart.relaunch and session_restart.reattach",
    "iterm2.persistence.restore.relaunch.scenarios.*": "session_restart.relaunch and session_restart.reattach",
    "launch_resume.mode": "launch_resume.resume_prompt",
    "launch_resume.scenarios.*": "launch_resume.resume_prompt",
}


def _valid_setting(key: str, value: object) -> bool:
    if key != "if_running_after":
        return value in MODES
    return (
        isinstance(value, list)
        and 1 <= len(value) <= len(INTERRUPTIONS)
        and all(item in INTERRUPTIONS for item in value)
        and len(value) == len(set(value))
    )


def _settings(record: dict, cfg: dict) -> tuple[dict, str | None]:
    session = record.get("restart", {})
    machine = cfg.get("session_restart", {})
    values: dict = {}
    invalid = []
    for key in _DEFAULTS:
        for source, table in (("session", session), ("machine", machine), ("default", _DEFAULTS)):
            if isinstance(table, dict) and key not in table:
                continue
            value = table[key] if isinstance(table, dict) else table
            values[key] = {
                "value": list(value) if source == "default" and isinstance(value, list) else value,
                "source": source,
            }
            if not _valid_setting(key, value):
                invalid.append(f"{source} {key}={value!r}")
            break
    values["resume_prompt"] = {"value": None, "source": None}
    return values, "; ".join(invalid) if invalid else None


def _stale_keys(cfg: dict) -> dict[str, str]:
    keys = {}
    for path, replacement in _STALE_KEYS.items():
        table = cfg
        parts = path.split(".")
        for part in parts[:-1]:
            table = table.get(part, {}) if isinstance(table, dict) else {}
        if not isinstance(table, dict):
            continue
        if parts[-1] == "*":
            prefix = path[:-1]
            keys.update({prefix + key: replacement for key in table})
        elif parts[-1] in table:
            keys[path] = replacement
    return keys


def _find_session(doc: dict, name: str) -> dict:
    matches = [record for record in doc["sessions"] if isinstance(record, dict) and record.get("name") == name]
    local = [record for record in matches if record.get("kind") == "local"]
    if len(local or matches) == 1:
        return (local or matches)[0]
    if matches:
        raise ValueError(f"ambiguous session: {name}")
    raise ValueError(f"unknown session: {name}")


def _select(value: object, *keys: str) -> dict | None:
    if isinstance(value, dict):
        return {key: value.get(key) for key in keys}
    return None


def _decision(record: dict, cfg: dict, host: str, trigger: str, *, dry_run: bool) -> dict:
    settings, invalid = _settings(record, cfg)
    boot = registry.current_boot_id()
    record_boot = record.get("boot_id")
    previous_end = _select((record.get("last_start") or {}).get("previous_end"), "state", "kind", "at")
    end = record.get("supervisor_exit") or record.get("exit")
    if previous_end is None and (end or record.get("ended_at")):
        previous_end = {
            "state": state.run_state(record),
            "kind": (end or {}).get("cause"),
            "at": (end or {}).get("at") or record.get("ended_at"),
        }
    interruption = _select(record.get("interruption"), "event_id", "kind", "boundary", "witness_source", "at")
    if interruption is not None:
        interruption["witness_source"] = record["interruption"].get("source")
    rule = "invalid-setting" if invalid else "not-implemented"
    result = {"verdict": "refused" if invalid else "not-implemented", "rule": rule, "reason": invalid}
    return {
        "schema": 1,
        "at": registry._now(),
        "decision_id": str(uuid.uuid4()),
        "event": "check",
        "decided_by": "ai-cli-utils",
        "session": record["name"],
        "trigger": trigger,
        "host": host,
        "dry_run": dry_run,
        "boot_id": boot,
        "record_boot_id": record_boot,
        "boot_match": boot == record_boot if boot and record_boot else None,
        "process_alive": session_reconcile._process_alive(record) if record.get("kind") == "local" else None,
        "interruption": interruption,
        "recovery_attachment": _select(
            record.get("recovery_attachment"), "event_id", "replacement_generation", "terminal_lifetime_id", "status"
        ),
        "status": _select(
            record.get("status"), "value", "at", "source", "age_seconds_at_interruption", "refresh_seconds"
        ),
        "at_interruption": None,
        "recovery_eligibility": _select(
            record.get("recovery_eligibility"), "event_id", "generation", "evidence_source"
        ),
        "evidence": "no-status" if not record.get("status") else None,
        "validation": None,
        "previous_end": previous_end,
        "reported_end": _select(record.get("reported_end"), "reason", "deliberate", "at"),
        "settings": settings,
        "relaunch": result,
        "reattach": {**result, "pane": None},
        "action": {"taken": False, "detail": None},
        "conflict": None,
        "end_evidence_source": "registry" if previous_end else None,
        "incarnation_id": (record.get("agent") or {}).get("incarnation_id"),
        "interrupted_generation": (record.get("interruption") or {}).get("generation"),
        "reservation": _select(record.get("reservation"), "decision_id", "status", "expires_at"),
        "stale_keys": list(_stale_keys(cfg)),
    }


def _log_path() -> Path:
    return config.get_xdg_state_home() / "session-restart" / "decisions.jsonl"


def _log_files(path: Path) -> list[Path]:
    return [path, *(path.with_suffix(f".jsonl.{number}") for number in range(1, _LOG_BACKUPS + 1))]


def _append_decision(decision: dict) -> None:
    data = (json.dumps(decision, default=str) + "\n").encode("utf-8")
    try:
        path = _log_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with portalocker.Lock(path.with_suffix(".lock"), mode="a", timeout=2):
            size = path.stat().st_size if path.exists() else 0
            if size and size + len(data) > _LOG_MAX_BYTES:
                files = _log_files(path)
                for source, target in reversed(list(pairwise(files))):
                    if source.exists():
                        atomic_file.replace_file(source, target)
            with os.fdopen(os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600), "ab") as handle:
                handle.write(data)
    except (OSError, portalocker.exceptions.LockException) as exc:
        output.warning(output.Tag.SESSIONS, "session", f"Unable to write restart decision log: {exc}")


def _history(names: set[str]) -> dict[str, list[dict]]:
    recent = {name: deque(maxlen=_HISTORY_LIMIT) for name in names}
    for path in reversed(_log_files(_log_path())):
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    name = item.get("session") if isinstance(item, dict) else None
                    if isinstance(name, str) and name in recent:
                        recent[name].append(item)
        except FileNotFoundError:
            continue
    return {name: list(entries) for name, entries in sorted(recent.items())}


def _explain(session: str | None, trigger: str) -> dict:
    with config.inspection_only():
        doc = registry.load_registry()
        records = (
            [_find_session(doc, session)]
            if session is not None
            else [
                record for record in doc["sessions"] if isinstance(record, dict) and isinstance(record.get("name"), str)
            ]
        )
        cfg = config.load_config(validate_legacy_relaunch=False)
        host = cfg.get("machine", {}).get("host_id") or doc["machine"]
        return {
            "decisions": [_decision(record, cfg, host, trigger, dry_run=True) for record in records],
            "history": _history({record["name"] for record in records}),
            "stale_keys": _stale_keys(cfg),
        }


def decide_restart(session: str, *, trigger: str = "on_demand") -> dict:
    """Check a registered session, append its decision, and return the verdict and facts."""
    with config.inspection_only():
        doc = registry.load_registry()
        record = _find_session(doc, session)
        cfg = config.load_config(validate_legacy_relaunch=False)
        decision = _decision(
            record, cfg, cfg.get("machine", {}).get("host_id") or doc["machine"], trigger, dry_run=False
        )
        _append_decision(decision)
    return decision
