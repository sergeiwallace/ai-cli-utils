"""Session default model policy reader and per-client launch flag builders.

An environment's installer can export a per-host model policy artifact at
``${XDG_CONFIG_HOME:-~/.config}/ai-fleet/session-model.json`` (schema 1). This module
reads that artifact at launch time and derives default model and reasoning-effort CLI
flags for Claude Code, Codex, and Antigravity without overriding explicit caller flags.

Every read fails open: an absent, unreadable, invalid, or unsupported policy file yields
``None`` (and empty flag lists) so launches continue normally without a fleet policy.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import config as _config
from . import output as _out
from .output import Tag

POLICY_RELPATH = Path("ai-fleet") / "session-model.json"
SUPPORTED_SCHEMA_VERSION = 1
ROLE_ENV = "AI_SESSION_ROLE"
FIRSTMATE_ROLE = "firstmate"
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)*)")


@dataclass(frozen=True)
class ClaudeModelPolicy:
    """Resolved Claude Code model defaults for ordinary and firstmate sessions."""

    family: str = ""
    context: str = ""
    model: str = ""
    effort: str = ""
    firstmate_family: str = ""
    firstmate_model: str = ""
    firstmate_effort: str = ""
    subagent_family: str = ""


@dataclass(frozen=True)
class CodexModelPolicy:
    """Resolved Codex family and reasoning-effort defaults."""

    family: str = ""
    effort: str = ""
    firstmate_family: str = ""
    firstmate_effort: str = ""


@dataclass(frozen=True)
class AgyModelPolicy:
    """Resolved Antigravity default model policy."""

    family: str = ""
    effort: str = ""
    model: str = ""


@dataclass(frozen=True)
class SessionModelPolicy:
    """Schema-1 resolved per-host session model policy."""

    schema_version: int
    machine: str
    claude: ClaudeModelPolicy
    codex: CodexModelPolicy
    agy: AgyModelPolicy


def default_config_base() -> Path:
    """Return the XDG config base (``$XDG_CONFIG_HOME`` when absolute, else ``~/.config``)."""
    return _config.resolve_base_dir("XDG_CONFIG_HOME", Path.home() / ".config")


def policy_path(config_base: Path | None = None) -> Path:
    """Return the path to ``ai-fleet/session-model.json`` under the XDG config base."""
    base = config_base if config_base is not None else default_config_base()
    return base / POLICY_RELPATH


def read_firstmate_session_name() -> str:
    """Read ``[firstmate] session_name`` from config.toml without side effects or warnings."""
    try:
        raw = tomllib.loads(Path(_config.config_file_text()).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return ""
    section = raw.get("firstmate")
    value = section.get("session_name") if isinstance(section, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _clean_str(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    return value.strip() if isinstance(value, str) else ""


def _parse_section(data: Mapping[str, object], key: str) -> Mapping[str, object] | None:
    value = data.get(key)
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    return None


def load_policy(
    config_base: Path | None = None,
    *,
    path: Path | None = None,
) -> SessionModelPolicy | None:
    """Load and validate ``session-model.json`` at call time, failing open to ``None``."""
    target = path if path is not None else policy_path(config_base)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    version = raw.get("schema_version")
    if isinstance(version, bool) or version != SUPPORTED_SCHEMA_VERSION:
        return None
    claude_raw = _parse_section(raw, "claude")
    codex_raw = _parse_section(raw, "codex")
    agy_raw = _parse_section(raw, "agy")
    if claude_raw is None or codex_raw is None or agy_raw is None:
        return None
    return SessionModelPolicy(
        schema_version=SUPPORTED_SCHEMA_VERSION,
        machine=_clean_str(raw, "machine"),
        claude=ClaudeModelPolicy(
            family=_clean_str(claude_raw, "family"),
            context=_clean_str(claude_raw, "context"),
            model=_clean_str(claude_raw, "model"),
            effort=_clean_str(claude_raw, "effort"),
            firstmate_family=_clean_str(claude_raw, "firstmate_family"),
            firstmate_model=_clean_str(claude_raw, "firstmate_model"),
            firstmate_effort=_clean_str(claude_raw, "firstmate_effort"),
            subagent_family=_clean_str(claude_raw, "subagent_family"),
        ),
        codex=CodexModelPolicy(
            family=_clean_str(codex_raw, "family"),
            effort=_clean_str(codex_raw, "effort"),
            firstmate_family=_clean_str(codex_raw, "firstmate_family"),
            firstmate_effort=_clean_str(codex_raw, "firstmate_effort"),
        ),
        agy=AgyModelPolicy(
            family=_clean_str(agy_raw, "family"),
            effort=_clean_str(agy_raw, "effort"),
            model=_clean_str(agy_raw, "model"),
        ),
    )


def is_firstmate_session(
    session_name: str = "",
    *,
    environ: Mapping[str, str] | None = None,
    chief_session_name: str = "",
) -> bool:
    """Return True when the active role environment or configured chief name marks a firstmate session."""
    env = os.environ if environ is None else environ
    if env.get(ROLE_ENV, "").strip().casefold() == FIRSTMATE_ROLE:
        return True
    chief = chief_session_name.strip().casefold()
    name = session_name.strip().casefold()
    if not chief or not name:
        return False
    return re.search(rf"(?:^|-){re.escape(chief)}(?:-|$)", name) is not None


def _iter_option_args(existing_args: Sequence[str]) -> list[str]:
    args: list[str] = []
    for arg in existing_args:
        if arg == "--":
            break
        args.append(arg)
    return args


def _has_claude_model(args: Sequence[str]) -> bool:
    return any(arg == "--model" or arg.startswith("--model=") for arg in args)


def _has_claude_effort(args: Sequence[str]) -> bool:
    return any(arg == "--effort" or arg.startswith("--effort=") for arg in args)


def claude_launch_flags(
    policy: SessionModelPolicy | None,
    *,
    is_firstmate: bool = False,
    existing_args: Sequence[str] = (),
) -> list[str]:
    """Return default Claude Code ``--model`` and ``--effort`` flags not already present in ``existing_args``."""
    if policy is None:
        return []
    model = policy.claude.firstmate_model if is_firstmate else policy.claude.model
    effort = policy.claude.firstmate_effort if is_firstmate else policy.claude.effort
    opts = _iter_option_args(existing_args)
    flags: list[str] = []
    if model and not _has_claude_model(opts):
        flags.extend(["--model", model])
    if effort and not _has_claude_effort(opts):
        flags.extend(["--effort", effort])
    return flags


APPEND_SYSTEM_PROMPT_FILE_FLAG = "--append-system-prompt-file"
_APPEND_SYSTEM_PROMPT_FLAGS = (APPEND_SYSTEM_PROMPT_FILE_FLAG, "--append-system-prompt")


def _has_append_system_prompt(args: Sequence[str]) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in args for flag in _APPEND_SYSTEM_PROMPT_FLAGS)


def claude_append_system_prompt_flags(existing_args: Sequence[str] = ()) -> list[str]:
    if _has_append_system_prompt(_iter_option_args(existing_args)):
        return []
    try:
        raw = tomllib.loads(Path(_config.config_file_text()).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raw = {}
    try:
        settings = _config.read_claude_config(raw)
    except ValueError as exc:
        _out.warning(Tag.LAUNCH, "config", f"{exc}; launching without an appended system prompt")
        return []
    configured = settings["append_system_prompt_file"]
    if not configured:
        return []
    path = Path(configured).expanduser().absolute()
    if not path.is_file():
        if settings["explicit"]:
            _out.warning(
                Tag.LAUNCH,
                "config",
                f"claude.append_system_prompt_file {path} does not exist; launching without it",
            )
        return []
    return [APPEND_SYSTEM_PROMPT_FILE_FLAG, str(path)]


def _codex_cache_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    codex_home = env.get("CODEX_HOME", "").strip()
    base = Path(codex_home) if codex_home else Path.home() / ".codex"
    return base / "models_cache.json"


def _slug_version_rank(slug: str) -> tuple[int, int, int, int]:
    match = _VERSION_RE.search(slug)
    if not match:
        return (0, 0, 0, 0)
    parts = [int(piece) for piece in match.group(1).split(".")[:4]]
    while len(parts) < 4:
        parts.append(0)
    return (-parts[0], -parts[1], -parts[2], -parts[3])


def resolve_codex_model(
    family: str,
    *,
    cache_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve a Codex family name (e.g. ``terra``, ``sol``) to the best cached model slug.

    Reads ``$CODEX_HOME/models_cache.json`` (or ``~/.codex/models_cache.json``). Prefers an
    exact slug match, otherwise picks the highest-priority visible (``visibility == "list"``)
    entry whose slug ends with ``-<family>``. Returns ``None`` when the cache is absent,
    unreadable, or contains no matching model rather than guessing an invalid slug.
    """
    needle = family.strip().casefold()
    if not needle:
        return None
    target = cache_path if cache_path is not None else _codex_cache_path(environ)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list):
        return None

    suffix = f"-{needle}"
    candidates: list[tuple[int, int, tuple[int, int, int, int], int, str]] = []
    for index, entry in enumerate(models):
        if not isinstance(entry, dict):
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str):
            continue
        cleaned = slug.strip()
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded == needle:
            return cleaned
        if not folded.endswith(suffix):
            continue
        visibility = entry.get("visibility")
        visibility_rank = 0 if visibility == "list" else 1
        priority = entry.get("priority")
        priority_rank = priority if isinstance(priority, int) and not isinstance(priority, bool) else 1_000_000
        candidates.append((visibility_rank, priority_rank, _slug_version_rank(folded), index, cleaned))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][4]


def _codex_config_key(assignment: str) -> str:
    key, sep, _value = assignment.partition("=")
    return key.strip() if sep else ""


def _codex_existing_overrides(args: Sequence[str]) -> tuple[bool, bool]:
    has_model = False
    has_effort = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-m", "--model"}:
            has_model = True
            index += 2
            continue
        if arg.startswith("--model="):
            has_model = True
            index += 1
            continue
        if arg in {"-c", "--config"}:
            if index + 1 < len(args):
                key = _codex_config_key(args[index + 1])
                if key == "model":
                    has_model = True
                elif key == "model_reasoning_effort":
                    has_effort = True
            index += 2
            continue
        if arg.startswith("--config="):
            key = _codex_config_key(arg.partition("=")[2])
            if key == "model":
                has_model = True
            elif key == "model_reasoning_effort":
                has_effort = True
            index += 1
            continue
        if "model_reasoning_effort" in arg:
            has_effort = True
        index += 1
    return has_model, has_effort


def codex_launch_flags(
    policy: SessionModelPolicy | None,
    *,
    is_firstmate: bool = False,
    existing_args: Sequence[str] = (),
    model_resolver: Callable[[str], str | None] | None = None,
) -> list[str]:
    """Return default Codex ``-m`` and ``-c model_reasoning_effort=...`` flags not already present."""
    if policy is None:
        return []
    family = policy.codex.firstmate_family if is_firstmate else policy.codex.family
    effort = policy.codex.firstmate_effort if is_firstmate else policy.codex.effort
    opts = _iter_option_args(existing_args)
    has_model, has_effort = _codex_existing_overrides(opts)
    flags: list[str] = []
    if family and not has_model:
        resolver = resolve_codex_model if model_resolver is None else model_resolver
        resolved = resolver(family)
        if resolved:
            flags.extend(["-m", resolved])
    if effort and not has_effort:
        flags.extend(["-c", f'model_reasoning_effort="{effort}"'])
    return flags


def _has_agy_model(args: Sequence[str]) -> bool:
    return any(arg in {"-m", "--model"} or arg.startswith("--model=") for arg in args)


def agy_launch_flags(
    policy: SessionModelPolicy | None,
    *,
    existing_args: Sequence[str] = (),
) -> list[str]:
    """Return default Antigravity ``["-m", model]`` flags when ``agy.model`` is set and not overridden."""
    if policy is None:
        return []
    model = policy.agy.model
    if not model:
        return []
    opts = _iter_option_args(existing_args)
    if _has_agy_model(opts):
        return []
    return ["-m", model]
