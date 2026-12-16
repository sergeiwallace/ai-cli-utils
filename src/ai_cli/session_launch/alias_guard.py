"""Refuse a session NAME that carries a repo alias; the repo is chosen only with ``-p``."""

from __future__ import annotations

import contextlib
import re
import sys

from .. import config as _config

ANY_HOST = "*"
_ENGINE_PREFIX = re.compile(r"^(?:cx|c|g|p|claude|gemini|pi|codex)(?:-r)?-")


def registered_aliases(*extra: str) -> frozenset[str]:
    """Every registered repo alias (task prefix), lowercased, plus any the caller already resolved."""
    found = {alias.lower() for alias in extra if alias}
    with contextlib.suppress(_config.ProjectPrefixError):
        found.update(key.lower() for key in _config.registered_project_names())
    return frozenset(found)


def alias_part(value: str, aliases: frozenset[str], host_alias: str = "") -> str:
    """The repo alias ``value`` carries, else ``""``.

    A title qualified as ``<alias>-<host alias>-<name>`` or ``<alias>-<index>`` is an
    existing session's identity, so only its name part is searched. Any other
    ``<alias>-...`` prefix, or an alias as a whole hyphen-separated word, is a repo alias in a NAME.
    """
    lowered = value.lower()
    stripped = _ENGINE_PREFIX.sub("", lowered)
    lowered = stripped if "-" in stripped else lowered
    ordered = sorted(aliases, key=len, reverse=True)
    for alias in ordered:
        if lowered == alias:
            return alias
        if lowered.startswith(f"{alias}-"):
            rest = lowered[len(alias) + 1 :]
            if rest.rsplit("-", 1)[-1].isdigit():
                return ""
            if host_alias == ANY_HOST and "-" in rest:
                lowered = rest.partition("-")[2]
                break
            if host_alias and rest.startswith(f"{host_alias.lower()}-"):
                lowered = rest[len(host_alias) + 1 :]
                break
            return alias
    parts = lowered.split("-")
    for alias in ordered:
        words = alias.split("-")
        if any(parts[i : i + len(words)] == words for i in range(len(parts))):
            return alias
    return ""


def refusal(engine: str, value: str, alias: str) -> str:
    """The message a refused launch prints, naming the exact command that works."""
    return (
        f"{value!r} contains the repo alias {alias!r}. A session name never carries a repo alias: "
        f"the repo goes only through -p. Run `ai {engine} -p {alias}` and the launcher picks a first name."
    )


def refuse_alias_name(engine: str, value: str, reporter, *extra_aliases: str, host_alias: str = "") -> None:
    """Exit 2 when ``value`` carries a repo alias; a numeric index or an empty value passes."""
    if not value or value.isdigit():
        return
    alias = alias_part(value, registered_aliases(*extra_aliases), host_alias)
    if alias:
        reporter.error("session", refusal(engine, value, alias))
        sys.exit(2)
