"""Which rows and columns ``ai sessions list`` prints, in what order and grouping, and its ``[sessions_list]`` defaults.

Depends on: config.py, session_run_state.py
"""

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from . import config

#: The built-in ``[sessions_list]`` values; docs/reference/sessions-list-defaults.toml documents them.
DEFAULTS = {
    "group_by": "host",
    "sort_by": ["status", "name"],
    "scope": "group",
    "group_host": "",
    "columns": ["host", "client", "name", "status", "cause", "changed", "relaunch"],
    "filter": "",
}
FIELDS = ("host", "client", "name", "status", "cause", "changed", "relaunch")
FIELD_ALIASES = {"session": "name"}
HEADERS = {
    "host": "HOST",
    "client": "CLIENT",
    "name": "SESSION",
    "status": "STATUS",
    "cause": "CAUSE",
    "changed": "CHANGED",
    "relaunch": "RELAUNCH",
}
GROUP_KEYS = ("host", "status", "relaunch", "client", "none")
SORT_KEYS = ("status", "name", "changed", "host", "relaunch", "client", "cause")
DIRECTIONS = ("asc", "desc")
CLIENTS = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity", "pi": "Pi"}
SCOPES = ("host", "group", "fleet")
#: Retired ``[sessions_list]`` keys and the key that replaced each; refused, never read as an alias.
RENAMED = {"pair_host": "group_host"}
RETIRED = {
    "show_all": "Delete the line, or set filter = \"status = 'active'\" to list running sessions only.",
}
#: The status and cause a row shows for a running record from an earlier boot of this host that
#: tmux and the process table both prove gone; the record itself still says running.
STALE = "stale"
STALE_CAUSE = "host_reboot"
#: Active sessions first; a state not listed here sorts after ``unknown``.
STATUS_ORDER = ("running", "relaunched", STALE, "unknown", "exited")
STATUSES = (*STATUS_ORDER, "stopped", "remote")
ACTIVE = frozenset({"running", "relaunched"})


@dataclass(frozen=True)
class Row:
    host: str
    name: str
    status: str
    cause: str
    changed: str
    relaunch: str
    client_id: str = ""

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


def parse_sort(value: str | Sequence[str], source: str) -> list[tuple[str, bool]]:
    """``(key, descending)`` pairs from ``KEY[:asc|:desc]`` items in a flag value or a config list.

    A key without a direction sorts ``changed`` newest first and every other key ascending.
    """
    keys = []
    for item in _items(value):
        key, _, direction = item.partition(":") if isinstance(item, str) else ("", "", "")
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
    choices = {"group_by": GROUP_KEYS, "scope": SCOPES}
    for key, allowed in choices.items():
        if result[key] not in allowed:
            raise ViewError(f"{where}: {key} must be one of {', '.join(allowed)}; got {result[key]!r}")
    if not isinstance(result["group_host"], str):
        raise ViewError(f"{where}: group_host must be a string")
    if not isinstance(result["filter"], str):
        raise ViewError(f"{where}: filter must be a string")
    if not isinstance(result["columns"], list):
        raise ViewError(f"{where}: columns must be a list of column keys")
    result["sort_by"] = parse_sort(result["sort_by"], f"{where}: sort_by")
    result["columns"] = parse_columns(result["columns"], f"{where}: columns")
    return result


def _status_rank(status: str) -> int:
    return STATUS_ORDER.index(status) if status in STATUS_ORDER else STATUS_ORDER.index("unknown") + 1


def _ordered(rows: list[Row], sort_by: Sequence[tuple[str, bool]], local_host: str) -> list[Row]:
    from . import session_naming

    here = session_naming.machine_identity(local_host)
    keys = {
        "status": lambda r: _status_rank(r.status),
        "name": lambda r: r.name,
        "host": lambda r: (not here.matches(r.host), r.host),
        "relaunch": lambda r: r.relaunch,
        "changed": lambda r: r.changed,
        "client": lambda r: (not r.client, r.client),
        "cause": lambda r: r.cause,
    }
    # One stable pass per key, last key first, so the first key decides and later keys break ties.
    for key, descending in reversed(sort_by):
        rows = sorted(rows, key=keys[key], reverse=descending)
    return rows


def _group_order(group_by: str, value: str, local_host: str) -> tuple:
    if group_by == "host":
        from . import session_naming

        return (not session_naming.machine_identity(local_host).matches(value), value)
    if group_by == "status":
        return (_status_rank(value), value)
    if group_by == "client":
        return (not value, value)
    return (value,)


def arrange(
    rows: Iterable[Row],
    *,
    local_host: str,
    group_by: str,
    sort_by: Sequence[tuple[str, bool]],
    keep: Callable[[Row], bool] | None = None,
) -> list[list[Row]]:
    """The rows to print, filtered by ``keep``, sorted and split into groups in display order."""
    kept = [row for row in rows if keep is None or keep(row)]
    ordered = _ordered(kept, sort_by, local_host)
    if group_by == "none":
        return [ordered] if ordered else []
    groups: dict[str, list[Row]] = {}
    for row in ordered:
        groups.setdefault(getattr(row, group_by), []).append(row)
    return [groups[value] for value in sorted(groups, key=lambda v: _group_order(group_by, v, local_host))]


@dataclass(frozen=True)
class Table:
    """What ``output.table`` prints: headers, each group's cells, the identity column and group titles."""

    headers: list[str]
    cells: list[list[list[str]]]
    identity: int | None
    titles: list[str] | None


def table(groups: list[list[Row]], group_by: str, columns: Sequence[str] = FIELDS) -> Table:
    """The table for ``groups``, with exactly ``columns`` in their order.

    A shown grouping column names its group on the group's first row only. When ``columns``
    leaves the grouping column out, each group gets a ``HEADER: value`` title line instead.
    """
    shown = list(columns)
    grouped = group_by in shown
    cells = []
    for group in groups:
        lines = []
        for index, row in enumerate(group):
            line = [getattr(row, field) for field in shown]
            if grouped and index:
                line[shown.index(group_by)] = ""
            lines.append(line)
        cells.append(lines)
    titles = None
    if group_by != "none" and not grouped:
        titles = [f"{HEADERS[group_by]}: {getattr(group[0], group_by) or '-'}" for group in groups]
    identity = shown.index("name") if "name" in shown else None
    return Table([HEADERS[column] for column in shown], cells, identity, titles)
