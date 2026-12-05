"""The fleet machine registry, read only for the current name of a machine id.

An environment that manages several machines can publish a registry of them: the machines it
knows by name, and the former ids each one was renamed from. Two sources are read, in order:

1. the exported artifact ``ai-fleet/machines.json`` under the XDG config base, which the
   environment's installer writes;
2. the committed fallback module the environment's generator emits into its own repository
   (``scripts/_fleet_machines.py``), used when the artifact is absent or unreadable.

The fallback is parsed as literals and never imported, so reading it runs no code. This module
names no machine itself: the registry belongs to the environment, not to this package.

Foundation module: imports nothing from ai_cli.
"""

import ast
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ARTIFACT_RELPATH = Path("ai-fleet") / "machines.json"
FALLBACK_MODULE_RELPATH = Path("scripts") / "_fleet_machines.py"


@dataclass(frozen=True)
class FleetRegistry:
    """The machine names one registry source declares and the former id each alias folds from."""

    source: Path
    machines: frozenset[str]
    aliases: dict[str, str]

    def canonical(self, host_id: str) -> str | None:
        """``host_id``'s current name: itself when it is a machine, its target when it is a former id, else None."""
        if host_id in self.machines:
            return host_id
        return self.aliases.get(host_id)

    def former_ids(self, host_id: str) -> frozenset[str]:
        """Every former id the registry folds into ``host_id``."""
        return frozenset(alias for alias, target in self.aliases.items() if target == host_id)


class RegistryUnreadable(ValueError):
    """A registry source exists but does not hold a registry."""


def artifact_path(config_base: Path) -> Path:
    """Where the environment's installer writes the artifact under the XDG config base ``config_base``."""
    return config_base / ARTIFACT_RELPATH


def _registry_from(source: Path, machines: object, aliases: object) -> FleetRegistry:
    if not isinstance(machines, dict) or not all(isinstance(name, str) for name in machines):
        raise RegistryUnreadable(f"{source} has no machines table")
    if not isinstance(aliases, dict) or not all(
        isinstance(alias, str) and isinstance(target, str) for alias, target in aliases.items()
    ):
        raise RegistryUnreadable(f"{source} has a malformed aliases table")
    return FleetRegistry(source, frozenset(machines), dict(aliases))


def _read_artifact(path: Path) -> FleetRegistry:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RegistryUnreadable(f"{path} is not readable JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise RegistryUnreadable(f"{path} is not a registry object")
    return _registry_from(path, data.get("machines"), data.get("aliases", {}))


def _read_fallback(path: Path) -> FleetRegistry:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, UnicodeError, SyntaxError, ValueError) as exc:
        raise RegistryUnreadable(f"{path} is not a readable module ({exc})") from exc
    values: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in {"MACHINES", "ALIASES"}:
                try:
                    values[name] = ast.literal_eval(node.value)
                except ValueError as exc:
                    raise RegistryUnreadable(f"{path}: {name} is not a literal") from exc
    return _registry_from(path, values.get("MACHINES"), values.get("ALIASES", {}))


_CACHE: dict[tuple[Path, int, int], FleetRegistry] = {}


def _cached(path: Path, reader: Callable[[Path], FleetRegistry]) -> FleetRegistry | None:
    """``reader(path)``, reused while the file's mtime and size hold; None when the file is absent."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RegistryUnreadable(f"{path} cannot be read ({exc})") from exc
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key not in _CACHE:
        _CACHE[key] = reader(path)
    return _CACHE[key]


def load_registry(config_base: Path, fallback: Callable[[], Path | None]) -> tuple[FleetRegistry | None, list[str]]:
    """The first readable registry, artifact then fallback, and a problem line per unreadable source.

    ``config_base`` is the XDG config base (``$XDG_CONFIG_HOME``, else ``~/.config``), resolved
    by the caller.

    ``fallback`` is called only when the artifact does not answer, so a caller can defer the
    config read that locates it. ``(None, [])`` means no registry is published here at all.
    """
    problems: list[str] = []
    try:
        registry = _cached(artifact_path(config_base), _read_artifact)
    except RegistryUnreadable as exc:
        registry = None
        problems.append(f"fleet registry artifact unreadable, ignored: {exc}")
    if registry is not None:
        return registry, problems
    path = fallback()
    if path is None:
        return None, problems
    try:
        return _cached(path, _read_fallback), problems
    except RegistryUnreadable as exc:
        problems.append(f"fleet registry fallback unreadable, ignored: {exc}")
        return None, problems
