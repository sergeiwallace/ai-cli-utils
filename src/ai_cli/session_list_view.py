"""Which rows and columns ``ai sessions list`` prints, in what order and grouping, and its ``[sessions_list]`` defaults.

Depends on: config.py, session_run_state.py
"""

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from . import config

#: The built-in ``[sessions_list]`` values; docs/reference/sessions-list-defaults.toml documents them.
STALE = "stale"
STALE_CAUSE = "host_reboot"
#: Active sessions first; a state not listed here sorts after ``unknown``.
STATUS_ORDER = ("running", "relaunched", STALE, "exited", "stopped", "unknown")
STATUSES = STATUS_ORDER
ACTIVE = frozenset({"running", "relaunched"})
DEFAULT_STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "active": ("running", "relaunched"),
    "inactive": (STALE, "exited", "stopped", "unknown"),
}
DEFAULTS = {
    "group_by": ["activity", "host"],
    "sort_by": ["host", "client", "status", "repo", "name"],
    "scope": "group",
    "group_host": "",
    "columns": ["host", "client", "repo", "name", "status", "cause", "changed", "relaunch"],
    "filter": "",
    "status_groups": {name: list(states) for name, states in DEFAULT_STATUS_GROUPS.items()},
}
FIELDS = ("host", "client", "repo", "name", "status", "cause", "changed", "relaunch")
FIELD_ALIASES = {"session": "name", "repo_alias": "repo"}
HEADERS = {
    "activity": "ACTIVITY",
    "host": "HOST",
    "client": "CLIENT",
    "repo": "REPO",
    "name": "SESSION",
    "status": "STATUS",
    "cause": "CAUSE",
    "changed": "CHANGED",
    "relaunch": "RELAUNCH",
}
GROUP_KEYS = ("activity", "host", "status", "relaunch", "client", "repo", "none")
SORT_KEYS = ("activity", "host", "client", "status", "repo", "name", "changed", "relaunch", "cause")
DIRECTIONS = ("asc", "desc")
CLIENTS = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity", "pi": "Pi"}
SCOPES = ("host", "group", "fleet")
#: Retired ``[sessions_list]`` keys and the key that replaced each; refused, never read as an alias.
RENAMED = {"pair_host": "group_host"}
RETIRED = {
    "show_all": "Delete the line, or set filter = \"status = 'active'\" to list running sessions only.",
}


@dataclass(frozen=True)
class Row:
    host: str
    name: str
    status: str
    cause: str
    changed: str
    relaunch: str
    client_id: str = ""
    repo: str = ""

    @property
    def client(self) -> str:
        """Display the recorded client, falling back to the engine prefix."""
        from . import session_run_state

        family = self.client_id if self.client_id != "claude-code" else "claude"
        return CLIENTS.get(family) or CLIENTS.get(session_run_state.family_for(self.name) or "", "")


class ViewError(ValueError):
    """A ``[sessions_list]`` value or a flag value the list cannot use."""


def _items(value: object) -> list:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",")]
    return list(value) if isinstance(value, list | tuple) else [value]


def parse_group_by(value: str | Sequence[str], source: str) -> list[str]:
    """Ordered grouping keys from a string, comma-separated flag value, or config list."""
    raw_items = [FIELD_ALIASES.get(item, item) if isinstance(item, str) else item for item in _items(value)]
    if not raw_items or any(not isinstance(item, str) or item not in GROUP_KEYS for item in raw_items):
        raise ViewError(f"{source}: group_by must be one or more of {', '.join(GROUP_KEYS)}; got {value!r}")
    if len(set(raw_items)) != len(raw_items):
        raise ViewError(f"{source}: group_by keys must be distinct; got {value!r}")
    if "none" in raw_items and len(raw_items) > 1:
        raise ViewError(f"{source}: group_by cannot combine 'none' with other keys; got {value!r}")
    return raw_items


def parse_status_groups(value: object, source: str) -> dict[str, list[str]]:
    """Validate an ordered mapping of status-group bucket names to status lists."""
    if not isinstance(value, Mapping) or not value:
        raise ViewError(f"{source}: status_groups must be a non-empty table mapping group names to status lists")
    groups: dict[str, list[str]] = {}
    for bucket, members in value.items():
        if not isinstance(bucket, str) or not bucket.strip():
            raise ViewError(f"{source}: status_groups keys must be non-empty strings; got {bucket!r}")
        if not isinstance(members, list | tuple) or not members:
            raise ViewError(f"{source}: status_groups.{bucket} must be a non-empty list of statuses")
        cleaned: list[str] = []
        for item in members:
            if not isinstance(item, str) or item not in STATUSES:
                raise ViewError(
                    f"{source}: status_groups.{bucket} items must be one of {', '.join(STATUSES)}; got {item!r}"
                )
            cleaned.append(item)
        groups[bucket.strip()] = cleaned
    return groups


def status_group_for(status: str, status_groups: Mapping[str, Sequence[str]] | None = None) -> str:
    """Return the configured status-group bucket name for ``status``."""
    groups = status_groups or DEFAULT_STATUS_GROUPS
    for bucket, members in groups.items():
        if status in members:
            return bucket
    return next(reversed(groups))


def _status_group_rank(bucket: str, status_groups: Mapping[str, Sequence[str]] | None = None) -> int:
    groups = list((status_groups or DEFAULT_STATUS_GROUPS).keys())
    return groups.index(bucket) if bucket in groups else len(groups)


def parse_sort(value: str | Sequence[str], source: str) -> list[tuple[str, bool]]:
    """``(key, descending)`` pairs from ``KEY[:asc|:desc]`` items in a flag value or a config list.

    A key without a direction sorts ``changed`` newest first and every other key ascending.
    """
    keys = []
    for item in _items(value):
        raw_key, _, direction = item.partition(":") if isinstance(item, str) else ("", "", "")
        key = FIELD_ALIASES.get(raw_key, raw_key)
        if key not in SORT_KEYS or direction not in ("", *DIRECTIONS):
            raise ViewError(
                f"{source}: sort keys must be one or more of {', '.join(SORT_KEYS)}, each optionally "
                f"followed by :asc or :desc; got {value!r}"
            )
        keys.append((key, direction == "desc" if direction else key == "changed"))
    if not keys:
        raise ViewError(f"{source}: give at least one sort key of {', '.join(SORT_KEYS)}")
    return keys


def parse_columns(value: object, source: str) -> list[str]:
    """Column keys, in display order, from a comma-separated flag value or a config list."""
    columns = [FIELD_ALIASES.get(item, item) if isinstance(item, str) else item for item in _items(value)]
    if not columns or any(column not in FIELDS for column in columns) or len(set(columns)) != len(columns):
        raise ViewError(
            f"{source}: columns must be one or more distinct keys of {', '.join((*FIELDS, *FIELD_ALIASES))}; "
            f"got {value!r}"
        )
    return columns


def effective_scope(machine: dict, requested: str) -> tuple[str, str]:
    """Apply the machine profile's visibility limit to the requested table scope.

    Returns the scope and, when the limit narrowed ``requested``, one line naming the reason and the key to set.
    """
    limit = machine.get("sessions_list_scope", "group")
    if limit not in SCOPES:
        raise ViewError(f"[machine] sessions_list_scope must be one of {', '.join(SCOPES)}")
    profile = machine.get("profile_class")
    if profile != "personal":
        if requested == "host":
            return "host", ""
        shown = f'"{profile}"' if profile else "unset"
        return "host", (
            f'scope {requested} narrowed to host: [machine] profile_class is {shown}, not "personal"; '
            'set [machine] profile_class = "personal" to list other hosts'
        )
    scope = min(requested, limit, key=SCOPES.index)
    if scope == requested:
        return scope, ""
    return scope, (
        f'scope {requested} narrowed to {scope}: [machine] sessions_list_scope is "{limit}"; '
        f'set [machine] sessions_list_scope = "{requested}" to widen it'
    )


def settings(cfg: dict) -> dict:
    """``[sessions_list]`` over the built-in defaults for this invocation."""
    table = cfg.get("sessions_list", {})
    where = f"[sessions_list] in {config.config_file_text()}"
    if not isinstance(table, dict):
        raise ViewError(f"{where} must be a table")
    renamed = sorted(set(table) & set(RENAMED))
    if renamed:
        old_key, new_key = renamed[0], RENAMED[renamed[0]]
        raise ViewError(
            f"{where}: {old_key} was renamed to {new_key}; rename the line to {new_key} = {json.dumps(table[old_key])}"
        )
    table = dict(table)
    for key, replacement in RETIRED.items():
        if key in table:
            del table[key]
            from . import output

            output.warning(
                output.Tag.SESSIONS,
                "list",
                f"{where}: {key} is retired and ignored; every session is listed by default. {replacement}",
            )
    unknown = sorted(set(table) - set(DEFAULTS))
    if unknown:
        raise ViewError(f"{where}: unknown key {', '.join(unknown)}; known keys: {', '.join(DEFAULTS)}")
    result = DEFAULTS | table
    if result["scope"] not in SCOPES:
        raise ViewError(f"{where}: scope must be one of {', '.join(SCOPES)}; got {result['scope']!r}")
    if not isinstance(result["group_host"], str):
        raise ViewError(f"{where}: group_host must be a string")
    if not isinstance(result["filter"], str):
        raise ViewError(f"{where}: filter must be a string")
    if not isinstance(result["columns"], list):
        raise ViewError(f"{where}: columns must be a list of column keys")
    result["group_by"] = parse_group_by(result["group_by"], f"{where}: group_by")
    result["sort_by"] = parse_sort(result["sort_by"], f"{where}: sort_by")
    result["columns"] = parse_columns(result["columns"], f"{where}: columns")
    result["status_groups"] = parse_status_groups(result["status_groups"], f"{where}: status_groups")
    return result


def _status_rank(status: str) -> int:
    return STATUS_ORDER.index(status) if status in STATUS_ORDER else len(STATUS_ORDER)


def _field_value(row: Row, key: str, status_groups: Mapping[str, Sequence[str]] | None = None) -> str:
    if key == "activity":
        return status_group_for(row.status, status_groups)
    return str(getattr(row, key))


def _ordered(
    rows: list[Row],
    sort_by: Sequence[tuple[str, bool]],
    local_host: str,
    status_groups: Mapping[str, Sequence[str]] | None = None,
) -> list[Row]:
    from . import session_naming

    here = session_naming.machine_identity(local_host)
    keys = {
        "activity": lambda r: _status_group_rank(status_group_for(r.status, status_groups), status_groups),
        "status": lambda r: _status_rank(r.status),
        "name": lambda r: r.name,
        "host": lambda r: (not here.matches(r.host), r.host),
        "relaunch": lambda r: r.relaunch,
        "changed": lambda r: r.changed,
        "client": lambda r: (not r.client, r.client),
        "repo": lambda r: (not r.repo, r.repo),
        "cause": lambda r: r.cause,
    }
    # One stable pass per key, last key first, so the first key decides and later keys break ties.
    for key, descending in reversed(sort_by):
        rows = sorted(rows, key=keys[key], reverse=descending)
    return rows


def _group_order(
    group_by: str,
    value: str,
    local_host: str,
    status_groups: Mapping[str, Sequence[str]] | None = None,
) -> tuple:
    if group_by == "activity":
        return (_status_group_rank(value, status_groups), value)
    if group_by == "host":
        from . import session_naming

        return (not session_naming.machine_identity(local_host).matches(value), value)
    if group_by == "status":
        return (_status_rank(value), value)
    if group_by in ("client", "repo"):
        return (not value, value)
    return (value,)


def _normalize_group_keys(group_by: str | Sequence[str]) -> list[str]:
    return parse_group_by(group_by, "group_by") if isinstance(group_by, str) else list(group_by)


def arrange(
    rows: Iterable[Row],
    *,
    local_host: str,
    group_by: str | Sequence[str],
    sort_by: Sequence[tuple[str, bool]],
    keep: Callable[[Row], bool] | None = None,
    status_groups: Mapping[str, Sequence[str]] | None = None,
) -> list[list[Row]]:
    """The rows to print, filtered by ``keep``, sorted and split into groups in display order."""
    kept = [row for row in rows if keep is None or keep(row)]
    ordered = _ordered(kept, sort_by, local_host, status_groups)
    group_keys = _normalize_group_keys(group_by)
    if group_keys == ["none"]:
        return [ordered] if ordered else []
    groups: dict[tuple[str, ...], list[Row]] = {}
    for row in ordered:
        bucket = tuple(_field_value(row, key, status_groups) for key in group_keys)
        groups.setdefault(bucket, []).append(row)
    return [
        groups[bucket]
        for bucket in sorted(
            groups,
            key=lambda b: tuple(
                _group_order(k, v, local_host, status_groups) for k, v in zip(group_keys, b, strict=True)
            ),
        )
    ]


@dataclass(frozen=True)
class Table:
    """What ``output.table`` prints: headers, each group's cells, the identity column and group titles."""

    headers: list[str]
    cells: list[list[list[str]]]
    identity: int | None
    titles: list[str] | None


def _format_title(hidden_keys: Sequence[str], values: Sequence[str]) -> str:
    if len(hidden_keys) == 1 and hidden_keys[0] == "activity":
        return values[0].upper()
    return " · ".join(f"{HEADERS[k]}: {v or '-'}" for k, v in zip(hidden_keys, values, strict=True))


def table(
    groups: list[list[Row]],
    group_by: str | Sequence[str],
    columns: Sequence[str] = FIELDS,
    status_groups: Mapping[str, Sequence[str]] | None = None,
) -> Table:
    """The table for ``groups``, with exactly ``columns`` in their order.

    Shown grouping columns name their group on the group's first row only. Grouping keys left
    out of ``columns`` emit a section title whenever their value changes.
    """
    shown = list(columns)
    group_keys = _normalize_group_keys(group_by)
    active_keys = [] if group_keys == ["none"] else group_keys
    shown_group_indices = [shown.index(key) for key in active_keys if key in shown]
    hidden_keys = [key for key in active_keys if key not in shown]
    cells = []
    for group in groups:
        lines = []
        for index, row in enumerate(group):
            line = [getattr(row, field) for field in shown]
            if index:
                for col_idx in shown_group_indices:
                    line[col_idx] = ""
            lines.append(line)
        cells.append(lines)
    titles: list[str] | None = None
    if hidden_keys:
        titles = []
        previous: tuple[str, ...] | None = None
        for group in groups:
            current = tuple(_field_value(group[0], key, status_groups) for key in hidden_keys)
            titles.append(_format_title(hidden_keys, current) if current != previous else "")
            previous = current
    identity = shown.index("name") if "name" in shown else None
    return Table([HEADERS[column] for column in shown], cells, identity, titles)
