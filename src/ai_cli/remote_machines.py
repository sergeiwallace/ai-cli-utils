"""Remote machine discovery, alias resolution, grouped views, and interactive picking."""

from __future__ import annotations

import contextlib
import difflib
import fnmatch
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click

from . import output as _out
from .output import Tag, Untagged

_DIRECTIVE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]*)(?:\s*=\s*|\s+)(.*)$")
_SSH_OPTION_KEYS = frozenset({"hostname", "user", "port", "identityfile", "controlpath"})
_LEGACY_REMOTE_KEYS = frozenset(
    {
        "host",
        "user",
        "port",
        "identity_file",
        "transport",
        "project",
        "vpn_host",
        "host_id",
        "vscode_authority",
        "vpn_poll_interval",
    }
)
_CANCEL_WORDS = frozenset({"", "q", "quit", "cancel", "exit"})
_ESC = chr(27)
_KEY_UP = frozenset({_ESC + "[A", _ESC + "OA", "\xe0H", "\x00H", "k", "K"})
_KEY_DOWN = frozenset({_ESC + "[B", _ESC + "OB", "\xe0P", "\x00P", "j", "J"})
_KEY_ENTER = frozenset({"\r", "\n"})
_KEY_CANCEL = frozenset({_ESC, "\x03", "\x04", "q", "Q"})
_KEY_TYPED = frozenset({"/", "t", "T"})


class RemoteMachineError(ValueError):
    """Raised when a remote-machine alias cannot be resolved."""


class UnknownRemoteMachineError(RemoteMachineError):
    """Raised when a requested remote machine or alias does not match any known machine."""

    def __init__(
        self,
        message: str,
        *,
        requested: str,
        catalog: MachineCatalog,
        suggestions: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.requested = requested
        self.catalog = catalog
        self.suggestions = suggestions


class RemoteMachineConflictError(RemoteMachineError):
    """Raised when a requested alias is claimed by multiple machines."""

    def __init__(self, message: str, *, requested: str, machines: tuple[str, ...], catalog: MachineCatalog) -> None:
        super().__init__(message)
        self.requested = requested
        self.machines = machines
        self.catalog = catalog


class RemoteMachineCancelledError(RemoteMachineError):
    """Raised when interactive machine selection is cancelled by the user."""


@dataclass(frozen=True)
class SSHHostEntry:
    """One resolved concrete Host entry discovered from SSH configuration."""

    name: str
    aliases: tuple[str, ...] = ()
    host: str = ""
    has_explicit_hostname: bool = False
    user: str = ""
    port: int | None = None
    identity_file: str = ""
    control_path: str = ""
    source_path: str = ""

    @property
    def all_names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


@dataclass(frozen=True)
class AliasConflict:
    """An alias collision between machines or an SSH alias shadowed by explicit config."""

    alias: str
    machines: tuple[str, ...]
    kind: str
    detail: str


@dataclass(frozen=True)
class RemoteMachine:
    """One logical remote machine with all its aliases and merged connection details."""

    name: str
    aliases: tuple[str, ...] = ()
    host: str = ""
    user: str = ""
    port: int | None = None
    identity_file: str = ""
    source: str = "config"
    is_default: bool = False
    reachability: str = "unknown"
    config: dict[str, Any] = field(default_factory=dict)

    @property
    def all_names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


@dataclass(frozen=True)
class MachineCatalog:
    """Complete catalog of explicit and SSH-discovered remote machines."""

    machines: tuple[RemoteMachine, ...]
    by_name: dict[str, RemoteMachine]
    alias_to_machine: dict[str, RemoteMachine]
    conflicts: tuple[AliasConflict, ...]
    default_name: str = ""
    legacy_remote: dict[str, Any] | None = None
    has_machines_table: bool = False


@dataclass
class _SSHBlock:
    patterns: tuple[str, ...]
    options: dict[str, str]
    source_path: str


@dataclass
class _MutableMachine:
    name: str
    aliases: list[str]
    host: str
    user: str
    port: int | None
    identity_file: str
    control_path: str
    source: str
    config: dict[str, Any]
    explicit: bool
    has_explicit_hostname: bool = True


@dataclass(frozen=True)
class PickerIO:
    """I/O callbacks used by the interactive remote-machine picker."""

    terminal: bool
    supports_arrows: bool
    read_line: Callable[[str], str | None]
    read_key: Callable[[], str] | None
    write_table: Callable[[str], None]
    write_status: Callable[[str], None]
    say: Callable[[str], None]


def default_ssh_config_path() -> Path:
    """Return the user's default SSH client config path for this platform."""
    return Path.home() / ".ssh" / "config"


def _split_ssh_tokens(text: str) -> list[str]:
    """Split whitespace-delimited SSH directive values while respecting double quotes."""
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in text:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch.isspace() and not in_quotes:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _unquote_ssh_value(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        return stripped[1:-1]
    return stripped


def _parse_ssh_directive(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    match = _DIRECTIVE_RE.match(stripped)
    if not match:
        return None
    return match.group(1).lower(), match.group(2).strip()


def _expand_user_path(raw: str) -> Path:
    if raw == "~":
        return Path.home()
    if raw.startswith(("~/", "~\\")):
        return Path.home() / raw[2:]
    return Path(raw)


def _glob_path(target: Path) -> list[Path]:
    parts = target.parts
    if not parts:
        return []
    prefix_len = 0
    for part in parts:
        if any(ch in part for ch in ("*", "?", "[")):
            break
        prefix_len += 1
    if prefix_len == len(parts):
        return [target] if target.is_file() else []
    base = Path(*parts[:prefix_len]) if prefix_len > 0 else Path()
    pattern = str(Path(*parts[prefix_len:]))
    if not base.is_dir():
        return []
    try:
        return sorted(path for path in base.glob(pattern) if path.is_file())
    except OSError:
        return []


def _expand_include_pattern(pattern: str, *, ssh_dir: Path) -> list[Path]:
    candidate = _expand_user_path(pattern)
    if not candidate.is_absolute():
        candidate = ssh_dir / candidate
    return _glob_path(candidate)


def _parse_ssh_file(
    path: Path,
    *,
    ssh_dir: Path,
    blocks: list[_SSHBlock],
    active_files: frozenset[Path],
    enclosing_block: _SSHBlock | None = None,
) -> None:
    try:
        resolved = path.resolve()
    except OSError:
        return
    if resolved in active_files or not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return

    next_active = active_files | {resolved}
    current = enclosing_block
    in_match = False

    for line in text.splitlines():
        directive = _parse_ssh_directive(line)
        if directive is None:
            continue
        key, value = directive
        if key == "match":
            in_match = True
            current = None
            continue
        if key == "include":
            if in_match:
                continue
            for token in _split_ssh_tokens(value):
                for include_path in _expand_include_pattern(token, ssh_dir=ssh_dir):
                    _parse_ssh_file(
                        include_path,
                        ssh_dir=ssh_dir,
                        blocks=blocks,
                        active_files=next_active,
                        enclosing_block=current,
                    )
            continue
        if key == "host":
            in_match = False
            patterns = tuple(_split_ssh_tokens(value))
            if patterns:
                current = _SSHBlock(patterns=patterns, options={}, source_path=str(path))
                blocks.append(current)
            else:
                current = None
            continue
        if in_match or key not in _SSH_OPTION_KEYS:
            continue
        if current is None:
            current = _SSHBlock(patterns=("*",), options={}, source_path=str(path))
            blocks.append(current)
        cleaned = _unquote_ssh_value(value)
        if cleaned:
            current.options.setdefault(key, cleaned)


def _is_concrete_host_pattern(pattern: str) -> bool:
    return bool(pattern) and not pattern.startswith("!") and "*" not in pattern and "?" not in pattern


def _host_matches_patterns(alias: str, patterns: Sequence[str]) -> bool:
    positive_match = False
    for pattern in patterns:
        if not pattern:
            continue
        if pattern.startswith("!"):
            if fnmatch.fnmatchcase(alias, pattern[1:]):
                return False
        elif fnmatch.fnmatchcase(alias, pattern):
            positive_match = True
    return positive_match


def _parse_port(value: Any) -> int | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if 1 <= parsed <= 65535 else None


def _resolve_ssh_options_for_alias(alias: str, blocks: Sequence[_SSHBlock]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for block in blocks:
        if not _host_matches_patterns(alias, block.patterns):
            continue
        for key, value in block.options.items():
            resolved.setdefault(key, value)
    if "hostname" in resolved:
        resolved["hostname"] = resolved["hostname"].replace("%h", alias).replace("%n", alias)
    return resolved


def _endpoint_key(host: str, user: str, port: int | None, identity_file: str) -> tuple[str, str, int, str]:
    return (host.strip().lower(), user.strip(), port or 22, identity_file.strip())


def _stanza_endpoint(
    alias: str, block: _SSHBlock, blocks: Sequence[_SSHBlock]
) -> tuple[str, str, int | None, str, str]:
    inherited = _resolve_ssh_options_for_alias(alias, blocks)
    stanza_hostname = block.options.get("hostname", "")
    if stanza_hostname:
        stanza_hostname = stanza_hostname.replace("%h", alias).replace("%n", alias)
    host = stanza_hostname or inherited.get("hostname", "")
    user = block.options.get("user") or inherited.get("user", "")
    port = _parse_port(block.options.get("port")) or _parse_port(inherited.get("port"))
    identity_file = block.options.get("identityfile") or inherited.get("identityfile", "")
    control_path = block.options.get("controlpath") or inherited.get("controlpath", "")
    return host, user, port, identity_file, control_path


def discover_ssh_machines(ssh_config_path: Path | None = None) -> tuple[list[SSHHostEntry], list[AliasConflict]]:
    """Parse SSH config (including Include directives) into concrete host entries and conflicts."""
    root_path = default_ssh_config_path() if ssh_config_path is None else ssh_config_path
    if not root_path.is_file():
        return [], []

    blocks: list[_SSHBlock] = []
    _parse_ssh_file(root_path, ssh_dir=root_path.parent, blocks=blocks, active_files=frozenset())

    entries: list[_MutableMachine] = []
    alias_owners: dict[str, list[str]] = {}
    name_to_entry: dict[str, _MutableMachine] = {}
    endpoint_to_entry: dict[tuple[str, str, int, str], _MutableMachine] = {}

    for block in blocks:
        concrete = list(dict.fromkeys(pat for pat in block.patterns if _is_concrete_host_pattern(pat)))
        if not concrete:
            continue

        primary = concrete[0]
        resolved = _resolve_ssh_options_for_alias(primary, blocks)
        stanza_host, stanza_user, stanza_port, stanza_id, stanza_ctrl = _stanza_endpoint(primary, block, blocks)
        resolved_host = resolved.get("hostname", "")
        has_explicit_hostname = bool(resolved_host or stanza_host)
        effective_host = resolved_host or stanza_host or primary
        effective_user = resolved.get("user", "") or stanza_user
        effective_port = _parse_port(resolved.get("port")) or stanza_port
        effective_id = resolved.get("identityfile", "") or stanza_id
        effective_ctrl = resolved.get("controlpath", "") or stanza_ctrl

        if len(concrete) == 1 and primary in name_to_entry:
            continue

        stanza_key = _endpoint_key(stanza_host or primary, stanza_user, stanza_port, stanza_id)
        existing_same_endpoint = (
            endpoint_to_entry.get(stanza_key)
            if has_explicit_hostname and stanza_key in endpoint_to_entry and primary not in name_to_entry
            else None
        )
        if existing_same_endpoint is not None and not any(
            name in alias_owners and existing_same_endpoint.name not in alias_owners[name] for name in concrete
        ):
            for name in concrete:
                if name != existing_same_endpoint.name and name not in existing_same_endpoint.aliases:
                    existing_same_endpoint.aliases.append(name)
                alias_owners.setdefault(name, [])
                if existing_same_endpoint.name not in alias_owners[name]:
                    alias_owners[name].append(existing_same_endpoint.name)
                name_to_entry.setdefault(name, existing_same_endpoint)
            continue

        if primary in name_to_entry:
            owner_entry = name_to_entry[primary]
            owner_endpoint = _endpoint_key(
                owner_entry.host, owner_entry.user, owner_entry.port, owner_entry.identity_file
            )
            if not block.options.get("hostname") or stanza_key == owner_endpoint:
                for extra in concrete[1:]:
                    if extra != owner_entry.name and extra not in owner_entry.aliases:
                        owner_entry.aliases.append(extra)
                    alias_owners.setdefault(extra, [])
                    if owner_entry.name not in alias_owners[extra]:
                        alias_owners[extra].append(owner_entry.name)
                continue

        machine_name = next((name for name in concrete if name not in name_to_entry), primary)
        if machine_name in name_to_entry:
            suffix = 2
            while f"{primary}#{suffix}" in name_to_entry:
                suffix += 1
            machine_name = f"{primary}#{suffix}"

        entry = _MutableMachine(
            name=machine_name,
            aliases=[alias for alias in concrete if alias != machine_name],
            host=effective_host,
            user=effective_user,
            port=effective_port,
            identity_file=effective_id,
            control_path=effective_ctrl,
            source=block.source_path,
            config={},
            explicit=False,
            has_explicit_hostname=has_explicit_hostname,
        )
        entries.append(entry)
        name_to_entry[machine_name] = entry
        for name in concrete:
            alias_owners.setdefault(name, [])
            if machine_name not in alias_owners[name]:
                alias_owners[name].append(machine_name)
            name_to_entry.setdefault(name, entry)
        if has_explicit_hostname:
            endpoint_to_entry.setdefault(
                _endpoint_key(effective_host, effective_user, effective_port, effective_id), entry
            )

    conflicts: list[AliasConflict] = []
    conflicted_aliases: set[str] = set()
    for alias, owners in sorted(alias_owners.items()):
        if len(owners) > 1:
            clean_owners = tuple(sorted(owner.split("#", 1)[0] for owner in owners))
            conflicted_aliases.add(alias)
            conflicts.append(
                AliasConflict(
                    alias=alias,
                    machines=clean_owners,
                    kind="conflict",
                    detail=f"alias '{alias}' is defined in multiple SSH Host blocks ({', '.join(clean_owners)})",
                )
            )

    result: list[SSHHostEntry] = []
    for entry in entries:
        canonical = entry.name.split("#", 1)[0]
        if entry.name != canonical:
            continue
        aliases = tuple(alias for alias in entry.aliases if alias not in conflicted_aliases and alias != canonical)
        result.append(
            SSHHostEntry(
                name=canonical,
                aliases=aliases,
                host=entry.host,
                has_explicit_hostname=entry.has_explicit_hostname,
                user=entry.user,
                port=entry.port,
                identity_file=entry.identity_file,
                control_path=entry.control_path,
                source_path=entry.source,
            )
        )
    return result, conflicts


def _probe_reachability(
    host: str,
    *,
    name: str,
    user: str,
    port: int | None,
    control_path: str,
) -> str:
    if not host:
        return "unconfigured"
    if not control_path:
        return "unknown"
    expanded = (
        control_path.replace("%h", host).replace("%n", name).replace("%p", str(port or 22)).replace("%r", user or "")
    )
    if "%" in expanded:
        return "unknown"
    candidate = _expand_user_path(expanded)
    try:
        mode = candidate.stat().st_mode
    except OSError:
        return "unknown"
    return "connected" if stat.S_ISSOCK(mode) else "unknown"


def _extract_explicit_aliases(name: str, entry: dict[str, Any]) -> list[str]:
    raw = entry.get("aliases")
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = [item for item in raw if isinstance(item, str)]
    else:
        return []
    result: list[str] = []
    for item in items:
        cleaned = item.strip()
        if cleaned and cleaned != name and cleaned not in result:
            result.append(cleaned)
    return result


def _ssh_config_dict(entry: SSHHostEntry) -> dict[str, Any]:
    cfg: dict[str, Any] = {"host": entry.host or entry.name, "transport": "ssh"}
    if entry.user:
        cfg["user"] = entry.user
    if entry.port is not None:
        cfg["port"] = entry.port
    if entry.identity_file:
        cfg["identity_file"] = entry.identity_file
    return cfg


def build_machine_catalog(
    config: dict[str, Any],
    *,
    ssh_config_path: Path | None = None,
) -> MachineCatalog:
    """Build the unified catalog of explicit config machines and SSH-discovered machines."""
    remote = config.get("remote", {})
    if not isinstance(remote, dict):
        raise RemoteMachineError("[remote] must be a table")

    raw_machines = remote.get("machines")
    if raw_machines is not None and not isinstance(raw_machines, dict):
        raise RemoteMachineError("[remote.machines] must be a table")

    has_machines_table = raw_machines is not None
    legacy_remote: dict[str, Any] | None = None
    if not has_machines_table:
        legacy_remote = remote

    explicit_machines: dict[str, _MutableMachine] = {}
    explicit_claims: dict[str, list[str]] = {}
    if isinstance(raw_machines, dict):
        for name in sorted(raw_machines):
            entry = raw_machines[name]
            if not isinstance(name, str) or not isinstance(entry, dict):
                continue
            aliases = _extract_explicit_aliases(name, entry)
            host = str(entry.get("host") or "")
            user = str(entry.get("user") or "")
            port = _parse_port(entry.get("port"))
            identity_file = str(entry.get("identity_file") or "")
            mutable = _MutableMachine(
                name=name,
                aliases=aliases,
                host=host,
                user=user,
                port=port,
                identity_file=identity_file,
                control_path="",
                source="config",
                config=dict(entry),
                explicit=True,
                has_explicit_hostname=bool(host),
            )
            explicit_machines[name] = mutable
            for claim in (name, *aliases):
                explicit_claims.setdefault(claim, [])
                if name not in explicit_claims[claim]:
                    explicit_claims[claim].append(name)

    conflicts: list[AliasConflict] = []
    conflicted_aliases: set[str] = set()
    for alias, owners in sorted(explicit_claims.items()):
        if len(owners) > 1:
            conflicted_aliases.add(alias)
            sorted_owners = tuple(sorted(owners))
            conflicts.append(
                AliasConflict(
                    alias=alias,
                    machines=sorted_owners,
                    kind="conflict",
                    detail=f"alias '{alias}' is claimed by multiple configured machines ({', '.join(sorted_owners)})",
                )
            )

    explicit_unique_owner = {alias: owners[0] for alias, owners in explicit_claims.items() if len(owners) == 1}
    explicit_endpoints: dict[tuple[str, str, int, str], list[str]] = {}
    for name, mutable in explicit_machines.items():
        if mutable.host:
            key = _endpoint_key(mutable.host, mutable.user, mutable.port, mutable.identity_file)
            explicit_endpoints.setdefault(key, []).append(name)

    ssh_entries, ssh_conflicts = discover_ssh_machines(ssh_config_path)
    for ssh_conflict in ssh_conflicts:
        if ssh_conflict.alias not in explicit_unique_owner:
            conflicted_aliases.add(ssh_conflict.alias)
            conflicts.append(ssh_conflict)

    ssh_only_machines: dict[str, _MutableMachine] = {}
    ssh_alias_claims: dict[str, list[str]] = {}

    for ssh_entry in ssh_entries:
        matched_explicit = sorted(
            {explicit_unique_owner[alias] for alias in ssh_entry.all_names if alias in explicit_unique_owner}
        )
        if len(matched_explicit) == 1:
            target = explicit_machines[matched_explicit[0]]
            primary_matches_target = explicit_unique_owner.get(ssh_entry.name) == target.name
            different_hosts = (
                bool(target.host)
                and ssh_entry.has_explicit_hostname
                and bool(ssh_entry.host)
                and target.host.strip().lower() != ssh_entry.host.strip().lower()
            )
            if not primary_matches_target and different_hosts:
                matched_explicit = []
        if len(matched_explicit) == 1:
            target = explicit_machines[matched_explicit[0]]
            target.source = "config+ssh"
            if not target.host and ssh_entry.host:
                target.host = ssh_entry.host
                target.config.setdefault("host", ssh_entry.host)
            if not target.user and ssh_entry.user:
                target.user = ssh_entry.user
                target.config.setdefault("user", ssh_entry.user)
            if target.port is None and ssh_entry.port is not None:
                target.port = ssh_entry.port
                target.config.setdefault("port", ssh_entry.port)
            if not target.identity_file and ssh_entry.identity_file:
                target.identity_file = ssh_entry.identity_file
                target.config.setdefault("identity_file", ssh_entry.identity_file)
            if not target.control_path and ssh_entry.control_path:
                target.control_path = ssh_entry.control_path
            for extra in ssh_entry.all_names:
                if extra == target.name or extra in target.aliases:
                    continue
                if extra in explicit_claims:
                    owners = ", ".join(sorted(explicit_claims[extra]))
                    conflicts.append(
                        AliasConflict(
                            alias=extra,
                            machines=tuple(sorted({*explicit_claims[extra], target.name})),
                            kind="shadowed",
                            detail=f"SSH alias '{extra}' for '{target.name}' is shadowed by explicit config ({owners})",
                        )
                    )
                else:
                    ssh_alias_claims.setdefault(extra, []).append(target.name)
            continue

        if len(matched_explicit) > 1:
            for extra in ssh_entry.all_names:
                if extra in explicit_claims:
                    conflicts.append(
                        AliasConflict(
                            alias=extra,
                            machines=tuple(matched_explicit),
                            kind="shadowed",
                            detail=(
                                f"SSH Host block containing '{extra}' overlaps multiple explicit machines "
                                f"({', '.join(matched_explicit)}); explicit config kept"
                            ),
                        )
                    )
                else:
                    conflicted_aliases.add(extra)
                    conflicts.append(
                        AliasConflict(
                            alias=extra,
                            machines=tuple(matched_explicit),
                            kind="conflict",
                            detail=f"SSH alias '{extra}' overlaps multiple explicit machines ({', '.join(matched_explicit)})",
                        )
                    )
            continue

        ssh_key = _endpoint_key(ssh_entry.host, ssh_entry.user, ssh_entry.port, ssh_entry.identity_file)
        endpoint_matches = explicit_endpoints.get(ssh_key, []) if ssh_entry.has_explicit_hostname else []
        if len(endpoint_matches) == 1:
            target = explicit_machines[endpoint_matches[0]]
            target.source = "config+ssh"
            if not target.control_path and ssh_entry.control_path:
                target.control_path = ssh_entry.control_path
            for extra in ssh_entry.all_names:
                if extra == target.name or extra in target.aliases:
                    continue
                if extra in explicit_claims:
                    owners = ", ".join(sorted(explicit_claims[extra]))
                    conflicts.append(
                        AliasConflict(
                            alias=extra,
                            machines=tuple(sorted({*explicit_claims[extra], target.name})),
                            kind="shadowed",
                            detail=f"SSH alias '{extra}' is shadowed by explicit config ({owners})",
                        )
                    )
                else:
                    ssh_alias_claims.setdefault(extra, []).append(target.name)
            continue

        kept_aliases: list[str] = []
        for alias in ssh_entry.aliases:
            if alias in explicit_claims:
                owners = ", ".join(sorted(explicit_claims[alias]))
                conflicts.append(
                    AliasConflict(
                        alias=alias,
                        machines=tuple(sorted({*explicit_claims[alias], ssh_entry.name})),
                        kind="shadowed",
                        detail=f"SSH alias '{alias}' for '{ssh_entry.name}' is shadowed by explicit config ({owners})",
                    )
                )
            else:
                kept_aliases.append(alias)

        if ssh_entry.name in explicit_claims:
            owners = ", ".join(sorted(explicit_claims[ssh_entry.name]))
            conflicts.append(
                AliasConflict(
                    alias=ssh_entry.name,
                    machines=tuple(sorted(explicit_claims[ssh_entry.name])),
                    kind="shadowed",
                    detail=f"SSH Host '{ssh_entry.name}' is shadowed by explicit config ({owners})",
                )
            )
            continue

        ssh_machine = _MutableMachine(
            name=ssh_entry.name,
            aliases=kept_aliases,
            host=ssh_entry.host or ssh_entry.name,
            user=ssh_entry.user,
            port=ssh_entry.port,
            identity_file=ssh_entry.identity_file,
            control_path=ssh_entry.control_path,
            source="ssh",
            config=_ssh_config_dict(ssh_entry),
            explicit=False,
            has_explicit_hostname=ssh_entry.has_explicit_hostname,
        )
        ssh_only_machines[ssh_entry.name] = ssh_machine
        for alias in (ssh_entry.name, *kept_aliases):
            ssh_alias_claims.setdefault(alias, []).append(ssh_entry.name)

    for alias, owners in sorted(ssh_alias_claims.items()):
        unique_owners = sorted(set(owners))
        if len(unique_owners) > 1:
            conflicted_aliases.add(alias)
            conflicts.append(
                AliasConflict(
                    alias=alias,
                    machines=tuple(unique_owners),
                    kind="conflict",
                    detail=f"SSH alias '{alias}' matches multiple machines ({', '.join(unique_owners)})",
                )
            )
        elif len(unique_owners) == 1:
            owner_name = unique_owners[0]
            if owner_name in explicit_machines:
                target = explicit_machines[owner_name]
                if alias != target.name and alias not in target.aliases and alias not in conflicted_aliases:
                    target.aliases.append(alias)

    all_mutable: dict[str, _MutableMachine] = {**explicit_machines, **ssh_only_machines}
    preliminary_lookup: dict[str, str] = {}
    for name, mutable in all_mutable.items():
        if name not in conflicted_aliases:
            preliminary_lookup[name] = name
        for alias in mutable.aliases:
            if alias not in conflicted_aliases:
                preliminary_lookup[alias] = name

    raw_default = remote.get("default", "")
    default_name = ""
    if isinstance(raw_default, str) and raw_default:
        default_name = preliminary_lookup.get(raw_default, raw_default)
    elif has_machines_table and len(explicit_machines) == 1:
        default_name = next(iter(explicit_machines))

    final_machines: list[RemoteMachine] = []
    by_name: dict[str, RemoteMachine] = {}
    alias_to_machine: dict[str, RemoteMachine] = {}

    for name in sorted(all_mutable):
        mutable = all_mutable[name]
        clean_aliases = tuple(
            alias for alias in dict.fromkeys(mutable.aliases) if alias != name and alias not in conflicted_aliases
        )
        reachability = _probe_reachability(
            mutable.host,
            name=name,
            user=mutable.user,
            port=mutable.port,
            control_path=mutable.control_path,
        )
        machine = RemoteMachine(
            name=name,
            aliases=clean_aliases,
            host=mutable.host,
            user=mutable.user,
            port=mutable.port,
            identity_file=mutable.identity_file,
            source=mutable.source,
            is_default=(name == default_name),
            reachability=reachability,
            config=dict(mutable.config),
        )
        final_machines.append(machine)
        by_name[name] = machine
        if name not in conflicted_aliases:
            alias_to_machine[name] = machine
        for alias in clean_aliases:
            alias_to_machine[alias] = machine

    deduped_conflicts = tuple(dict.fromkeys(conflicts))
    return MachineCatalog(
        machines=tuple(final_machines),
        by_name=by_name,
        alias_to_machine=alias_to_machine,
        conflicts=deduped_conflicts,
        default_name=default_name,
        legacy_remote=legacy_remote,
        has_machines_table=has_machines_table,
    )


def suggest_machines(requested: str, catalog: MachineCatalog, *, limit: int = 3) -> tuple[str, ...]:
    """Return close-matching machine names or aliases for a likely typo."""
    if not requested or not catalog.alias_to_machine:
        return ()
    candidates = sorted(catalog.alias_to_machine)
    lowered_map: dict[str, list[str]] = {}
    for candidate in candidates:
        lowered_map.setdefault(candidate.lower(), []).append(candidate)

    ordered: list[str] = []
    for exact_ci in lowered_map.get(requested.lower(), []):
        if exact_ci not in ordered:
            ordered.append(exact_ci)
    for match in difflib.get_close_matches(requested, candidates, n=limit, cutoff=0.5):
        if match not in ordered:
            ordered.append(match)
    if len(ordered) < limit:
        for low_match in difflib.get_close_matches(requested.lower(), list(lowered_map), n=limit, cutoff=0.5):
            for candidate in lowered_map[low_match]:
                if candidate not in ordered:
                    ordered.append(candidate)
    return tuple(ordered[:limit])


def _format_aligned_rows(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def _render_row(cells: Sequence[str]) -> str:
        return "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(cells)).rstrip()

    lines = [_render_row(headers)]
    lines.extend(_render_row(row) for row in rows)
    return "\n".join(lines)


def format_machines_table(catalog: MachineCatalog, *, numbered: bool = False) -> str:
    """Render all machines grouped with their aliases as aligned plain text with no ANSI codes."""
    rows: list[list[str]] = []
    for index, machine in enumerate(catalog.machines, start=1):
        aliases_text = ", ".join(machine.aliases) if machine.aliases else "-"
        host_text = machine.host or "-"
        user_text = machine.user or "-"
        port_text = str(machine.port) if machine.port is not None else ("22" if machine.host else "-")
        source_text = f"{machine.source} (default)" if machine.is_default else machine.source
        row = [machine.name, aliases_text, host_text, user_text, port_text, source_text, machine.reachability]
        if numbered:
            row.insert(0, str(index))
        rows.append(row)

    if not rows and catalog.legacy_remote and catalog.legacy_remote.get("host"):
        legacy = catalog.legacy_remote
        legacy_port = _parse_port(legacy.get("port")) or 22
        row = [
            "(default)",
            "-",
            str(legacy.get("host") or "-"),
            str(legacy.get("user") or "-"),
            str(legacy_port),
            "config (legacy)",
            "unknown",
        ]
        if numbered:
            row.insert(0, "1")
        rows.append(row)

    if not rows:
        return ""

    headers = ["NAME", "ALIASES", "HOST", "USER", "PORT", "SOURCE", "REACHABILITY"]
    if numbered:
        headers.insert(0, "#")
    table = _format_aligned_rows(headers, rows)
    if not catalog.conflicts:
        return table
    conflict_lines = ["", "Conflicts:"]
    conflict_lines.extend(f"  {conflict.detail}" for conflict in catalog.conflicts)
    return "\n".join([table, *conflict_lines])


def format_unknown_machine_error(
    requested: str,
    catalog: MachineCatalog,
    suggestions: Sequence[str] = (),
) -> str:
    """Format an unknown-machine error with typo suggestions and the grouped machine table."""
    if catalog.machines:
        available = ", ".join(machine.name for machine in catalog.machines)
    elif not catalog.has_machines_table:
        available = "none (legacy [remote] is the default)"
    else:
        available = "none"
    lines = [f"Remote machine '{requested}' is not configured. Configured aliases: {available}"]
    if suggestions:
        lines.append(f"Did you mean: {', '.join(suggestions)}?")
    table = format_machines_table(catalog)
    if table:
        lines.append("")
        lines.append(table)
    return "\n".join(lines)


def format_launch_host_summary(
    machine: RemoteMachine | None,
    remote_cfg: dict[str, Any] | None,
    remote_alias: str,
    *,
    requested_alias: str = "",
    local_host: str,
    is_remote: bool = False,
) -> str:
    """Format the launch host phase line naming the local host, remote machine, and typed alias."""
    if remote_cfg is None:
        origin = "remote origin" if is_remote else "local"
        return f"launcher on {local_host}; session on {local_host} ({origin})"

    host = str(remote_cfg.get("host") or "")
    canonical = machine.name if machine is not None else remote_alias
    typed = requested_alias.strip()
    extra_aliases = machine.aliases if machine is not None else ()

    details: list[str] = []
    if typed and canonical and typed != canonical:
        details.append(f"alias {typed}")
    if host and canonical and host != canonical:
        details.append(host)
    if extra_aliases:
        details.append(f"aliases: {', '.join(extra_aliases)}")
    details.append("remote")

    target = canonical or host or "the default remote"
    return f"launcher on {local_host}; session on {target} ({', '.join(details)})"


def machines_to_json_dict(catalog: MachineCatalog) -> dict[str, Any]:
    """Serialize a MachineCatalog into a stable JSON-ready dictionary."""
    machines_payload = [
        {
            "name": machine.name,
            "aliases": list(machine.aliases),
            "host": machine.host,
            "user": machine.user,
            "port": machine.port if machine.port is not None else (22 if machine.host else None),
            "identity_file": machine.identity_file,
            "source": machine.source,
            "default": machine.is_default,
            "reachability": machine.reachability,
        }
        for machine in catalog.machines
    ]
    if not machines_payload and catalog.legacy_remote and catalog.legacy_remote.get("host"):
        legacy = catalog.legacy_remote
        machines_payload.append(
            {
                "name": "(default)",
                "aliases": [],
                "host": str(legacy.get("host") or ""),
                "user": str(legacy.get("user") or ""),
                "port": _parse_port(legacy.get("port")) or 22,
                "identity_file": str(legacy.get("identity_file") or ""),
                "source": "config (legacy)",
                "default": True,
                "reachability": "unknown",
            }
        )
    return {
        "default": catalog.default_name,
        "machines": machines_payload,
        "conflicts": [
            {
                "alias": conflict.alias,
                "kind": conflict.kind,
                "machines": list(conflict.machines),
                "detail": conflict.detail,
            }
            for conflict in catalog.conflicts
        ],
    }


def run_list_machines(
    config: dict[str, Any],
    *,
    as_json: bool = False,
    ssh_config_path: Path | None = None,
) -> None:
    """Execute the `ai list-machines` command."""
    catalog = build_machine_catalog(config, ssh_config_path=ssh_config_path)
    if as_json:
        _out.raw(Untagged.JSON, json.dumps(machines_to_json_dict(catalog), indent=2))
        return
    table = format_machines_table(catalog)
    if not table:
        _out.emit(Tag.REMOTE, "list", "No remote machines configured or discovered in ~/.ssh/config.")
        return
    _out.raw(Untagged.TABLE, table)


def resolve_machine(
    config: dict[str, Any],
    alias: str = "",
    *,
    ssh_config_path: Path | None = None,
) -> tuple[RemoteMachine | None, dict[str, Any], str]:
    """Resolve *alias* (or default) into ``(machine, config_dict, canonical_alias)``."""
    catalog = build_machine_catalog(config, ssh_config_path=ssh_config_path)
    requested = alias.strip() if isinstance(alias, str) else alias

    if not requested:
        if catalog.legacy_remote is not None and not catalog.default_name:
            return None, catalog.legacy_remote, ""
        if catalog.default_name and catalog.default_name in catalog.by_name:
            machine = catalog.by_name[catalog.default_name]
            return machine, dict(machine.config), machine.name
        if catalog.default_name:
            suggestions = suggest_machines(catalog.default_name, catalog)
            raise UnknownRemoteMachineError(
                format_unknown_machine_error(catalog.default_name, catalog, suggestions),
                requested=catalog.default_name,
                catalog=catalog,
                suggestions=suggestions,
            )
        available = ", ".join(machine.name for machine in catalog.machines) or "none"
        message = f"No default remote machine is configured. Configured aliases: {available}"
        table = format_machines_table(catalog)
        if table:
            message = f"{message}\n\n{table}"
        raise RemoteMachineError(message)

    if not isinstance(requested, str):
        raise RemoteMachineError(f"Remote machine '{requested}' is not configured.")

    conflict_map = {conflict.alias: conflict for conflict in catalog.conflicts if conflict.kind == "conflict"}
    if requested in conflict_map:
        conflict = conflict_map[requested]
        table = format_machines_table(catalog)
        message = f"Remote machine alias '{requested}' is ambiguous ({conflict.detail})."
        if table:
            message = f"{message}\n\n{table}"
        raise RemoteMachineConflictError(
            message,
            requested=requested,
            machines=conflict.machines,
            catalog=catalog,
        )

    matched = catalog.alias_to_machine.get(requested)
    if matched is not None:
        return matched, dict(matched.config), matched.name

    suggestions = suggest_machines(requested, catalog)
    raise UnknownRemoteMachineError(
        format_unknown_machine_error(requested, catalog, suggestions),
        requested=requested,
        catalog=catalog,
        suggestions=suggestions,
    )


def get_remote_machine(
    config: dict[str, Any],
    alias: str = "",
    *,
    ssh_config_path: Path | None = None,
) -> dict[str, Any]:
    """Return the resolved connection dictionary for *alias* or the default remote machine."""
    _, cfg, _ = resolve_machine(config, alias, ssh_config_path=ssh_config_path)
    return cfg


def resolve_remote_machine_alias(
    config: dict[str, Any],
    alias: str = "",
    *,
    ssh_config_path: Path | None = None,
) -> str:
    """Return the canonical machine name for *alias*, or ``""`` for legacy flat ``[remote]``."""
    _, _, canonical = resolve_machine(config, alias, ssh_config_path=ssh_config_path)
    return canonical


def _supports_raw_key_input() -> bool:
    if not (_out.stdin_is_tty() and _out.stream_is_tty(err=True)):
        return False
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    return os.isatty(fd)


def _default_read_line(prompt: str) -> str | None:
    line = _out.ask(Tag.REMOTE, "resolve", prompt, err=True)
    return None if line == "" else line.rstrip("\r\n")


def _default_read_key() -> str:
    return click.getchar(echo=False)


def default_picker_io(*, terminal: bool) -> PickerIO:
    """Build default interactive picker I/O bound to ``ai_cli.output``."""
    supports_arrows = terminal and _supports_raw_key_input()
    return PickerIO(
        terminal=terminal,
        supports_arrows=supports_arrows,
        read_line=_default_read_line,
        read_key=_default_read_key if supports_arrows else None,
        write_table=lambda text: _out.raw(Untagged.TABLE, text, err=True),
        write_status=lambda text: _out.raw(Untagged.TERMINAL_CONTROL, text, err=True, nl=False),
        say=lambda message: _out.warning(Tag.REMOTE, "resolve", message),
    )


def _match_typed_selection(answer: str, catalog: MachineCatalog) -> tuple[RemoteMachine, str] | None:
    stripped = answer.strip()
    if stripped.isdigit():
        index = int(stripped)
        if 1 <= index <= len(catalog.machines):
            chosen = catalog.machines[index - 1]
            return chosen, chosen.name
        return None
    chosen = catalog.alias_to_machine.get(stripped)
    if chosen is not None:
        return chosen, stripped
    return None


def _run_arrow_picker(catalog: MachineCatalog, io: PickerIO) -> tuple[RemoteMachine, str] | str | None:
    """Interactive arrow-key loop; returns ``(machine, alias)``, ``"typed"`` to switch modes, or ``None``."""
    if io.read_key is None:
        return "typed"
    machines = catalog.machines
    index = 0
    previous_width = 0

    def _render_status() -> None:
        nonlocal previous_width
        current = machines[index]
        host_part = f" ({current.host})" if current.host and current.host != current.name else ""
        text = f"Select machine [Up/Down Enter, / type, q cancel]: > {index + 1}. {current.name}{host_part}"
        pad = max(0, previous_width - len(text))
        io.write_status(f"\r{text}{' ' * pad}")
        previous_width = len(text)

    def _clear_status() -> None:
        if previous_width:
            io.write_status(f"\r{' ' * previous_width}\r")

    _render_status()
    try:
        while True:
            try:
                key = io.read_key()
            except (OSError, ValueError, AttributeError):
                _clear_status()
                return "typed"
            if key in _KEY_UP:
                index = (index - 1) % len(machines)
                _render_status()
            elif key in _KEY_DOWN:
                index = (index + 1) % len(machines)
                _render_status()
            elif key in _KEY_ENTER:
                _clear_status()
                chosen = machines[index]
                return chosen, chosen.name
            elif key in _KEY_CANCEL:
                _clear_status()
                return None
            elif key in _KEY_TYPED:
                _clear_status()
                return "typed"
            elif key.isdigit() and 1 <= int(key) <= len(machines):
                _clear_status()
                chosen = machines[int(key) - 1]
                return chosen, chosen.name
    except KeyboardInterrupt:
        _clear_status()
        return None


def _run_typed_picker(catalog: MachineCatalog, io: PickerIO) -> tuple[RemoteMachine, str] | None:
    prompt = f"Select machine (1-{len(catalog.machines)}, name/alias, or 'q' to cancel):"
    try:
        while True:
            answer = io.read_line(prompt)
            if answer is None:
                return None
            cleaned = answer.strip()
            if cleaned.lower() in _CANCEL_WORDS:
                return None
            matched = _match_typed_selection(cleaned, catalog)
            if matched is not None:
                return matched
            io.say(
                f"Unknown selection '{cleaned}'. Enter a number (1-{len(catalog.machines)}), "
                "a machine name/alias, or 'q' to cancel."
            )
    except (KeyboardInterrupt, EOFError):
        return None


def pick_machine_interactive(
    requested: str,
    catalog: MachineCatalog,
    *,
    suggestions: Sequence[str] = (),
    io: PickerIO | None = None,
) -> tuple[RemoteMachine, str] | None:
    """Display the grouped machine table and let the user pick one interactively."""
    if not catalog.machines:
        return None
    active_io = default_picker_io(terminal=True) if io is None else io
    if not active_io.terminal:
        return None

    intro = f"Remote machine '{requested}' is not configured."
    if suggestions:
        intro = f"{intro} Did you mean: {', '.join(suggestions)}?"
    active_io.say(intro)
    table = format_machines_table(catalog, numbered=True)
    if table:
        active_io.write_table(table)

    if active_io.supports_arrows and active_io.read_key is not None:
        arrow_result = _run_arrow_picker(catalog, active_io)
        if not isinstance(arrow_result, str):
            return arrow_result

    return _run_typed_picker(catalog, active_io)


def resolve_or_pick_remote_machine(
    config: dict[str, Any],
    alias: str = "",
    *,
    interactive: bool = False,
    ssh_config_path: Path | None = None,
    io: PickerIO | None = None,
) -> tuple[RemoteMachine | None, dict[str, Any], str, str]:
    """Resolve a remote machine, or prompt interactively when unknown on a terminal.

    Returns ``(machine, config_dict, canonical_alias, typed_alias)``.
    """
    typed = alias.strip() if isinstance(alias, str) else ""
    try:
        machine, cfg, canonical = resolve_machine(config, alias, ssh_config_path=ssh_config_path)
        return machine, cfg, canonical, typed
    except UnknownRemoteMachineError as exc:
        if not interactive or not exc.catalog.machines:
            raise
        active_io = default_picker_io(terminal=True) if io is None else io
        picked = pick_machine_interactive(
            exc.requested,
            exc.catalog,
            suggestions=exc.suggestions,
            io=active_io,
        )
        if picked is None:
            raise RemoteMachineCancelledError("Remote machine selection cancelled.") from None
        chosen_machine, chosen_alias = picked
        return chosen_machine, dict(chosen_machine.config), chosen_machine.name, chosen_alias


def load_machine_catalog_safe(
    config: dict[str, Any],
    *,
    ssh_config_path: Path | None = None,
) -> MachineCatalog | None:
    """Return a MachineCatalog when valid, or None when config is malformed."""
    with contextlib.suppress(RemoteMachineError):
        return build_machine_catalog(config, ssh_config_path=ssh_config_path)
    return None
