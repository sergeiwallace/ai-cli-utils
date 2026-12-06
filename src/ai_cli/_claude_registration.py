"""Read-only Claude registration digest, computed over caller-supplied identities.

Adapted from the producer's client installer at 26b85ec80f65e6901b1e83940b0af84fbdb478c5.
Keep the projection and encoding in sync with the pinned producer fixture. The server,
marketplace and plugin names are read from the producer's allowlist, never from source.
"""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

CLAUDE_DIGEST_SCHEME = "semantic-v1"
CLAUDE_FILES = (
    "settings.json",
    "plugins/known_marketplaces.json",
    "plugins/installed_plugins.json",
)


class ArtifactError(ValueError):
    """Invalid registration with a diagnostic that contains no input bytes."""


@dataclass(frozen=True)
class PluginRegistration:
    plugin_id: str
    receipt_key: str


@dataclass(frozen=True)
class RegistrationIdentities:
    """Names the producer stamped; the first plugin is the Core one that gates the digest."""

    server_name: str
    marketplace: str
    plugins: tuple[PluginRegistration, ...]

    @property
    def core(self) -> PluginRegistration:
        return self.plugins[0]


def parse_identities(table: object) -> RegistrationIdentities:
    """Validate the allowlist's identities table, raising ArtifactError on any other shape."""
    if not isinstance(table, dict) or table.keys() != {"server_name", "marketplace", "plugins"}:
        raise ArtifactError("Invalid registration identities")
    server_name, marketplace, rows = table["server_name"], table["marketplace"], table["plugins"]
    if (
        not isinstance(server_name, str)
        or not server_name
        or not isinstance(marketplace, str)
        or not marketplace
        or not isinstance(rows, list)
        or not rows
    ):
        raise ArtifactError("Invalid registration identities")
    plugins = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.keys() != {"plugin_id", "receipt_key"}
            or not all(isinstance(value, str) and value for value in row.values())
        ):
            raise ArtifactError("Invalid registration identities")
        plugins.append(PluginRegistration(row["plugin_id"], row["receipt_key"]))
    if len({plugin.plugin_id for plugin in plugins}) != len(plugins):
        raise ArtifactError("Invalid registration identities")
    return RegistrationIdentities(server_name, marketplace, tuple(plugins))


def _digest(content: bytes) -> str:
    return sha256(content).hexdigest()


def _json(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def _safe_path(path: Path) -> bool:
    return not any(p.is_symlink() for p in (path, *path.parents))


def _read(path: Path) -> bytes | None:
    if not _safe_path(path):
        raise ArtifactError("Artifact conflict")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _registration_paths(*paths: Path) -> None:
    for path in paths:
        if not path.is_absolute() or not _safe_path(path) or ".worktrees" in path.parts:
            raise ArtifactError("Invalid registration path")


def _registration_json(path: Path) -> dict:
    raw = _read(path)
    value = json.loads(raw.decode()) if raw is not None else {}
    if not isinstance(value, dict):
        raise ArtifactError("Registration conflict")
    return value


def _claude_documents(directory: Path, identities: RegistrationIdentities) -> dict[str, dict]:
    documents = {name: _registration_json(directory / name) for name in CLAUDE_FILES}
    settings, _, installed = documents.values()
    for value in (
        settings.get("enabledPlugins", {}),
        settings.get("extraKnownMarketplaces", {}),
        settings.get("mcpServers", {}),
        installed.get("plugins", {}),
    ):
        if not isinstance(value, dict):
            raise ArtifactError("Registration conflict")
    if identities.server_name in settings.get("mcpServers", {}):
        raise ArtifactError("Registration conflict")
    return documents


def _claude_entries(
    documents: dict[str, dict], identities: RegistrationIdentities, registration: PluginRegistration
) -> dict:
    settings, known, installed = documents.values()
    return {
        "enabled": settings.get("enabledPlugins", {}).get(registration.plugin_id),
        "marketplace_setting": settings.get("extraKnownMarketplaces", {}).get(identities.marketplace),
        "marketplace": known.get(identities.marketplace),
        "installed": installed.get("plugins", {}).get(registration.plugin_id),
    }


def _claude_semantic_entries(
    documents: dict[str, dict], identities: RegistrationIdentities, registration: PluginRegistration
) -> dict:
    """Select installer-owned fields, excluding client-maintained timestamps."""
    entries = _claude_entries(documents, identities, registration)
    setting, market, rows = (
        entries["marketplace_setting"],
        entries["marketplace"],
        entries["installed"],
    )
    if (
        not isinstance(setting, dict)
        or not isinstance(market, dict)
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], dict)
    ):
        raise ArtifactError("Modified client registration")
    setting_source, market_source = setting.get("source"), market.get("source")
    if not isinstance(setting_source, dict) or not isinstance(market_source, dict):
        raise ArtifactError("Modified client registration")
    return {
        "plugin_id": registration.plugin_id,
        "enabled": entries["enabled"],
        "marketplace_setting": {key: setting_source.get(key) for key in ("source", "path")},
        "marketplace": {key: market_source.get(key) for key in ("source", "path")},
        "installLocation": market.get("installLocation"),
        "installed": {key: rows[0].get(key) for key in ("installPath", "version", "scope")},
    }


def claude_registration_digest(directory: Path, receipt_path: Path, identities: RegistrationIdentities) -> str:
    """Hash the live semantic entries for registrations owned by the Core receipt."""
    _registration_paths(directory, receipt_path)
    receipt = _registration_json(receipt_path)
    if not receipt.get(identities.core.receipt_key):
        raise ArtifactError("Core registration unavailable")
    documents = _claude_documents(directory, identities)
    entries = [
        _claude_semantic_entries(documents, identities, registration)
        for registration in identities.plugins
        if receipt.get(registration.receipt_key)
    ]
    return _digest(_json(entries))
