"""Pi CLI launch-flag probing and validation."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from . import config as _config

_HELP_TIMEOUT_SECONDS = 5


class PiLaunchArgError(ValueError):
    """Raised when explicit Pi launch arguments are incompatible with the installed pi CLI."""


def _flags_cache_dir() -> Path:
    return _config.get_xdg_cache_home()


def _extract_flag_value(args: Sequence[str], flag: str) -> tuple[bool, str | None]:
    prefix = f"{flag}="
    for index, arg in enumerate(args):
        if arg == flag:
            return True, args[index + 1] if index + 1 < len(args) else None
        if arg.startswith(prefix):
            return True, arg[len(prefix) :]
    return False, None


def provider_requires_model(pi_binary: str = "pi", cache_dir: Path | None = None) -> bool:
    """True when the installed ``pi`` CLI documents that ``--provider`` requires ``--model``."""
    path = shutil.which(pi_binary)
    if path is None:
        return False
    resolved = Path(path).resolve()
    try:
        stat = resolved.stat()
    except OSError:
        return False
    key = f"{resolved}\t{stat.st_size}\t{stat.st_mtime_ns}"
    cache = (cache_dir or _flags_cache_dir()) / "pi-provider-requires-model"
    try:
        cached_key, _, cached_value = cache.read_text(encoding="utf-8").partition("\n")
        if cached_key == key and cached_value.strip() in {"0", "1"}:
            return cached_value.strip() == "1"
    except OSError:
        pass
    try:
        shown = subprocess.run(
            [path, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_HELP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    help_text = f"{shown.stdout}\n{shown.stderr}"
    requires = any("--provider" in line and "requires --model" in line.lower() for line in help_text.splitlines())
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(f"{key}\n{'1' if requires else '0'}", encoding="utf-8")
    except OSError:
        pass
    return requires


def validate_launch_args(
    *,
    pi_model: str | None = None,
    extra_args: Sequence[str] = (),
    requires_model: bool | None = None,
    pi_binary: str = "pi",
) -> None:
    """Reject explicit ``--provider`` without ``--model`` on pi versions that enforce the pairing."""
    has_provider, provider_value = _extract_flag_value(extra_args, "--provider")
    if not has_provider:
        return
    has_model, _ = _extract_flag_value(extra_args, "--model")
    configured_model = (pi_model or "").strip()
    if has_model or configured_model:
        return
    needs_model = provider_requires_model(pi_binary) if requires_model is None else requires_model
    if needs_model:
        example_provider = provider_value or "openai-codex"
        raise PiLaunchArgError(
            f"installed pi CLI requires --model whenever --provider is given; "
            f"pass --model <pattern> (for example: --provider {example_provider} --model <pattern>) "
            "or set [pi] model in config.toml."
        )


def launch_flags(
    pi_provider: str | None,
    pi_model: str | None = None,
    *,
    extra_args: Sequence[str] = (),
    requires_model: bool | None = None,
    pi_binary: str = "pi",
) -> list[str]:
    """Build ``--provider`` and ``--model`` flags compatible with the installed ``pi`` CLI."""
    has_provider, _ = _extract_flag_value(extra_args, "--provider")
    has_model, explicit_model = _extract_flag_value(extra_args, "--model")
    provider = (pi_provider or "").strip()
    model = (pi_model or "").strip()
    needs_model = provider_requires_model(pi_binary) if requires_model is None else requires_model

    flags: list[str] = []
    if needs_model:
        if has_provider:
            if not has_model and model:
                flags.extend(["--model", model])
            return flags
        if has_model:
            if provider and not (explicit_model and "/" in explicit_model):
                flags.extend(["--provider", provider])
            return flags
        if model:
            if provider and "/" not in model:
                flags.extend(["--provider", provider])
            flags.extend(["--model", model])
        return flags

    if not has_provider and provider:
        flags.extend(["--provider", provider])
    if not has_model and model:
        flags.extend(["--model", model])
    return flags


def omitted_provider_warning(
    *,
    configured_provider: str | None,
    pi_model: str | None,
    extra_args: Sequence[str] = (),
    requires_model: bool | None = None,
    pi_binary: str = "pi",
) -> str | None:
    """Warn when an explicit ``[pi] provider`` config is omitted because ``pi`` requires ``--model``."""
    provider = (configured_provider or "").strip()
    if not provider:
        return None
    has_provider, _ = _extract_flag_value(extra_args, "--provider")
    has_model, _ = _extract_flag_value(extra_args, "--model")
    if has_provider or has_model or (pi_model or "").strip():
        return None
    needs_model = provider_requires_model(pi_binary) if requires_model is None else requires_model
    if not needs_model:
        return None
    return (
        f"[pi] provider = {provider!r} was omitted because this pi CLI requires --model with --provider; "
        "set [pi] model in config.toml or pass --model <pattern> to apply it."
    )
