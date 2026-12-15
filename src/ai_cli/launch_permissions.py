"""Permission mode and Antigravity option resolution for session launches.

Resolves the effective permission mode (``unlocked`` or ``sandboxed``) for every
engine and the effective Antigravity (``agy``) CLI options, recording where each
value came from so the launch plan and launch log can report provenance.

Precedence (highest to lowest):

1. Specific launch option on the command line (e.g. ``-M/--agent-mode``).
2. Umbrella permission option on the command line (``-s/--sandbox`` or
   ``-U/--unlocked``).
3. Engine host profile table (``[<engine>.hosts.<host_id>]``).
4. Engine profile table (``[<engine>]``).
5. Machine host profile table (``[machine.hosts.<host_id>]``).
6. Machine profile table (``[machine]``).
7. Built-in default (``unlocked``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import config as _config

PERMISSION_MODES = frozenset({"unlocked", "sandboxed"})
AGY_MODES = frozenset({"accept-edits", "auto", "plan"})
AGY_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

ENGINE_CONFIG_SECTIONS: Mapping[str, str] = {
    "c": "claude",
    "g": "agy",
    "cx": "codex",
    "p": "pi",
}

CLAUDE_UNLOCKED_FLAG = "--dangerously-skip-permissions"
CLAUDE_UNLOCKED_SETTINGS = ("--settings", '{"permissions":{"defaultMode":"bypassPermissions"}}')
CODEX_UNLOCKED_FLAGS = ("--dangerously-bypass-approvals-and-sandbox",)
CODEX_SANDBOX_FLAGS = ("--sandbox", "workspace-write")
SESSION_NAME_ENV = "AI_SESSION_NAME"
AGY_SKIP_PERMISSIONS_FLAG = "--dangerously-skip-permissions"

_UNSET = object()


class LaunchPermissionError(ValueError):
    """Raised when a configured or requested permission or agy option is invalid."""


@dataclass(frozen=True)
class AgyLaunchOverrides:
    """Explicit CLI overrides passed on ``ai g``."""

    skip_permissions: bool | None = None
    mode: str | None = None
    clear_mode: bool = False
    remote_control: bool | None = None
    effort: str | None = None
    clear_effort: bool = False
    model: str | None = None
    clear_model: bool = False

    @classmethod
    def from_cli(
        cls,
        *,
        skip_permissions: str | None = None,
        agent_mode: str | None = None,
        remote_control: str | None = None,
        effort: str | None = None,
        model: str | None = None,
    ) -> AgyLaunchOverrides:
        parsed_skip = _parse_toggle(skip_permissions, "-I/--skip-permissions")
        parsed_rc = _parse_toggle(remote_control, "-C/--remote-control")

        parsed_mode: str | None = None
        clear_mode = False
        if agent_mode is not None:
            lowered = agent_mode.strip().lower()
            if lowered == "default":
                clear_mode = True
            elif lowered in AGY_MODES:
                parsed_mode = lowered
            else:
                allowed = ", ".join((*sorted(AGY_MODES), "default"))
                raise LaunchPermissionError(f"-M/--agent-mode got {agent_mode!r}; expected one of: {allowed}")

        parsed_effort: str | None = None
        clear_effort = False
        if effort is not None:
            lowered = effort.strip().lower()
            if lowered == "default":
                clear_effort = True
            elif lowered in AGY_EFFORTS:
                parsed_effort = lowered
            else:
                allowed = ", ".join((*sorted(AGY_EFFORTS), "default"))
                raise LaunchPermissionError(f"-E/--effort got {effort!r}; expected one of: {allowed}")

        parsed_model: str | None = None
        clear_model = False
        if model is not None:
            stripped = model.strip()
            if not stripped or stripped.lower() == "default":
                clear_model = True
            else:
                parsed_model = stripped

        return cls(
            skip_permissions=parsed_skip,
            mode=parsed_mode,
            clear_mode=clear_mode,
            remote_control=parsed_rc,
            effort=parsed_effort,
            clear_effort=clear_effort,
            model=parsed_model,
            clear_model=clear_model,
        )

    def to_recipe_dict(self) -> dict[str, object]:
        data: dict[str, object] = {}
        if self.skip_permissions is not None:
            data["skip_permissions"] = self.skip_permissions
        if self.clear_mode:
            data["mode"] = "default"
        elif self.mode is not None:
            data["mode"] = self.mode
        if self.remote_control is not None:
            data["remote_control"] = self.remote_control
        if self.clear_effort:
            data["effort"] = "default"
        elif self.effort is not None:
            data["effort"] = self.effort
        if self.clear_model:
            data["model"] = "default"
        elif self.model is not None:
            data["model"] = self.model
        return data

    @classmethod
    def from_recipe_dict(cls, raw: object) -> AgyLaunchOverrides | None:
        if not isinstance(raw, Mapping) or not raw:
            return None
        skip_raw = raw.get("skip_permissions")
        rc_raw = raw.get("remote_control")
        return cls.from_cli(
            skip_permissions=("on" if skip_raw else "off") if isinstance(skip_raw, bool) else None,
            agent_mode=str(raw["mode"]) if isinstance(raw.get("mode"), str) else None,
            remote_control=("on" if rc_raw else "off") if isinstance(rc_raw, bool) else None,
            effort=str(raw["effort"]) if isinstance(raw.get("effort"), str) else None,
            model=str(raw["model"]) if isinstance(raw.get("model"), str) else None,
        )

    def cli_args(self) -> list[str]:
        args: list[str] = []
        if self.skip_permissions is not None:
            args.extend(["--skip-permissions", "on" if self.skip_permissions else "off"])
        if self.clear_mode:
            args.extend(["--agent-mode", "default"])
        elif self.mode is not None:
            args.extend(["--agent-mode", self.mode])
        if self.remote_control is not None:
            args.extend(["--remote-control", "on" if self.remote_control else "off"])
        if self.clear_effort:
            args.extend(["--effort", "default"])
        elif self.effort is not None:
            args.extend(["--effort", self.effort])
        if self.clear_model:
            args.extend(["--model", "default"])
        elif self.model is not None:
            args.extend(["--model", self.model])
        return args


@dataclass(frozen=True)
class ResolvedOption:
    """One resolved Antigravity launch option and its provenance."""

    name: str
    flag: str
    value: bool | str | None
    passed: bool
    source: str

    def argv(self) -> list[str]:
        if not self.passed:
            return []
        if isinstance(self.value, bool):
            return [self.flag] if self.value else []
        if self.value is None:
            return []
        return [self.flag, self.value]

    def plan_text(self) -> str:
        if isinstance(self.value, bool):
            if self.passed and self.value:
                return f"{self.flag} ({self.source})"
            return f"{self.flag} off ({self.source})"
        if self.passed and self.value is not None:
            return f"{self.flag} {self.value} ({self.source})"
        return f"{self.flag} unset ({self.source})"


@dataclass(frozen=True)
class LaunchPermissions:
    """Resolved launch permission mode and engine-specific options."""

    mode: str
    source: str
    agy_options: tuple[ResolvedOption, ...] = ()

    @property
    def is_sandboxed(self) -> bool:
        return self.mode == "sandboxed"

    @property
    def agy_sandbox(self) -> bool:
        for opt in self.agy_options:
            if opt.name == "sandbox":
                return bool(opt.value)
        return self.is_sandboxed

    def agy_extra_args(self, user_extra_args: Sequence[str] = (), *, print_mode: bool = False) -> list[str]:
        """Resolved agy flags other than ``--sandbox``, avoiding duplicates with ``user_extra_args``."""
        present = _present_flags(user_extra_args)
        result: list[str] = []
        for opt in self.agy_options:
            if opt.name == "sandbox" or not opt.passed:
                continue
            if print_mode and opt.name in {"skip_permissions", "mode"}:
                continue
            if _flag_already_present(opt.flag, present):
                continue
            result.extend(opt.argv())
        return result

    def plan_lines(self) -> list[str]:
        lines = [f"  permissions {self.mode} ({self.source})"]
        if self.agy_options:
            lines.append("  agy options")
            for opt in self.agy_options:
                lines.append(f"    {opt.plan_text()}")
        return lines

    def log_summary(self) -> str:
        base = f"permissions {self.mode} ({self.source})"
        passed_agy = [opt.plan_text() for opt in self.agy_options if opt.passed]
        if not passed_agy:
            return base
        return f"{base}; agy options: {', '.join(passed_agy)}"


def _parse_toggle(raw: str | None, label: str) -> bool | None:
    if raw is None:
        return None
    lowered = raw.strip().lower()
    if lowered == "on":
        return True
    if lowered == "off":
        return False
    raise LaunchPermissionError(f"{label} got {raw!r}; expected 'on' or 'off'")


def _host_id(config: Mapping[str, object]) -> str:
    machine = config.get("machine")
    if isinstance(machine, Mapping):
        value = machine.get("host_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return _config.detect_machine_profile(dict(config))["host_id"]


def _table(mapping: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = mapping.get(key)
    return value if isinstance(value, Mapping) else {}


def _lookup_table_key(
    config: Mapping[str, object],
    section_name: str,
    host: str,
    key: str,
) -> tuple[object, str]:
    section = _table(config, section_name)
    hosts = _table(section, "hosts")
    if host and host != _config.UNKNOWN_HOST_ID:
        host_table = _table(hosts, host)
        if key in host_table:
            return host_table[key], f"[{section_name}.hosts.{host}] {key}"
    if key in section:
        return section[key], f"[{section_name}] {key}"
    return _UNSET, ""


def _validate_permission_mode(value: object, source: str) -> str:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in PERMISSION_MODES:
            return lowered
    allowed = ", ".join(sorted(PERMISSION_MODES))
    raise LaunchPermissionError(f"{source} got {value!r}; expected one of: {allowed}")


def _validate_bool(value: object, source: str) -> bool:
    if isinstance(value, bool):
        return value
    raise LaunchPermissionError(f"{source} must be a boolean (true or false), got {value!r}")


def _validate_agy_mode(value: object, source: str) -> str | None:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered or lowered == "default":
            return None
        if lowered in AGY_MODES:
            return lowered
    allowed = ", ".join((*sorted(AGY_MODES), "default"))
    raise LaunchPermissionError(f"{source} got {value!r}; expected one of: {allowed}")


def _validate_agy_effort(value: object, source: str) -> str | None:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered or lowered == "default":
            return None
        if lowered in AGY_EFFORTS:
            return lowered
    allowed = ", ".join((*sorted(AGY_EFFORTS), "default"))
    raise LaunchPermissionError(f"{source} got {value!r}; expected one of: {allowed}")


def _validate_agy_model(value: object, source: str) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.lower() == "default":
            return None
        return stripped
    raise LaunchPermissionError(f"{source} must be a model name string, got {value!r}")


def resolve_launch_permissions(
    engine: str,
    config: Mapping[str, object],
    *,
    sandbox: bool = False,
    unlocked: bool = False,
    agy_overrides: AgyLaunchOverrides | None = None,
    print_mode: bool = False,
) -> LaunchPermissions:
    """Resolve permission mode and, for ``g``, every Antigravity launch option."""
    if sandbox and unlocked:
        raise LaunchPermissionError("cannot combine -s/--sandbox and -U/--unlocked")

    host = _host_id(config)
    engine_section = ENGINE_CONFIG_SECTIONS.get(engine, engine)
    cli_umbrella = sandbox or unlocked

    if sandbox:
        mode, mode_source = "sandboxed", "-s/--sandbox"
    elif unlocked:
        mode, mode_source = "unlocked", "-U/--unlocked"
    else:
        raw_mode, raw_source = _lookup_table_key(config, engine_section, host, "permission_mode")
        if raw_mode is _UNSET:
            raw_mode, raw_source = _lookup_table_key(config, "machine", host, "permission_mode")
        if raw_mode is not _UNSET:
            mode = _validate_permission_mode(raw_mode, raw_source)
            mode_source = raw_source
        else:
            mode, mode_source = "unlocked", "built-in default"

    if engine != "g":
        return LaunchPermissions(mode=mode, source=mode_source)

    overrides = agy_overrides or AgyLaunchOverrides()

    if overrides.skip_permissions is not None:
        skip_val, skip_src = overrides.skip_permissions, "-I/--skip-permissions"
    elif cli_umbrella:
        skip_val, skip_src = (mode == "unlocked"), mode_source
    else:
        raw, src = _lookup_table_key(config, "agy", host, "skip_permissions")
        if raw is not _UNSET:
            skip_val, skip_src = _validate_bool(raw, src), src
        else:
            skip_val, skip_src = (mode == "unlocked"), mode_source

    if cli_umbrella:
        sb_val, sb_src = (mode == "sandboxed"), mode_source
    else:
        raw, src = _lookup_table_key(config, "agy", host, "sandbox")
        if raw is not _UNSET:
            sb_val, sb_src = _validate_bool(raw, src), src
        else:
            sb_val, sb_src = (mode == "sandboxed"), mode_source

    if overrides.clear_mode:
        agy_mode_val, agy_mode_src = None, "-M/--agent-mode"
    elif overrides.mode is not None:
        agy_mode_val, agy_mode_src = overrides.mode, "-M/--agent-mode"
    elif cli_umbrella:
        agy_mode_val, agy_mode_src = ("auto" if mode == "unlocked" else None), mode_source
    else:
        raw, src = _lookup_table_key(config, "agy", host, "mode")
        if raw is not _UNSET:
            agy_mode_val, agy_mode_src = _validate_agy_mode(raw, src), src
        else:
            agy_mode_val, agy_mode_src = ("auto" if mode == "unlocked" else None), mode_source

    if overrides.remote_control is not None:
        rc_val, rc_src = overrides.remote_control, "-C/--remote-control"
    else:
        raw, src = _lookup_table_key(config, "agy", host, "remote_control")
        if raw is not _UNSET:
            rc_val, rc_src = _validate_bool(raw, src), src
        else:
            rc_val, rc_src = False, "built-in default"

    if overrides.clear_effort:
        effort_val, effort_src = None, "-E/--effort"
    elif overrides.effort is not None:
        effort_val, effort_src = overrides.effort, "-E/--effort"
    else:
        raw, src = _lookup_table_key(config, "agy", host, "effort")
        if raw is not _UNSET:
            effort_val, effort_src = _validate_agy_effort(raw, src), src
        else:
            effort_val, effort_src = None, "built-in default"

    if overrides.clear_model:
        model_val, model_src = None, "-L/--model"
    elif overrides.model is not None:
        model_val, model_src = overrides.model, "-L/--model"
    else:
        raw, src = _lookup_table_key(config, "agy", host, "model")
        if raw is not _UNSET:
            model_val, model_src = _validate_agy_model(raw, src), src
        else:
            model_val, model_src = None, "built-in default"

    agy_options = (
        ResolvedOption(
            name="skip_permissions",
            flag=AGY_SKIP_PERMISSIONS_FLAG,
            value=False if print_mode else skip_val,
            passed=bool(skip_val) and not print_mode,
            source="headless print guard" if print_mode else skip_src,
        ),
        ResolvedOption(
            name="sandbox",
            flag="--sandbox",
            value=sb_val,
            passed=bool(sb_val),
            source=sb_src,
        ),
        ResolvedOption(
            name="mode",
            flag="--mode",
            value=None if print_mode else agy_mode_val,
            passed=bool(agy_mode_val) and not print_mode,
            source="headless print guard" if print_mode else agy_mode_src,
        ),
        ResolvedOption(
            name="remote_control",
            flag="--remote-control",
            value=rc_val,
            passed=bool(rc_val),
            source=rc_src,
        ),
        ResolvedOption(
            name="effort",
            flag="--effort",
            value=effort_val,
            passed=bool(effort_val),
            source=effort_src,
        ),
        ResolvedOption(
            name="model",
            flag="--model",
            value=model_val,
            passed=bool(model_val),
            source=model_src,
        ),
    )
    return LaunchPermissions(mode=mode, source=mode_source, agy_options=agy_options)


def _present_flags(args: Sequence[str]) -> set[str]:
    flags: set[str] = set()
    for token in args:
        if token == "--":
            break
        if token.startswith("--"):
            flags.add(token.split("=", 1)[0])
        elif token.startswith("-") and len(token) == 2:
            flags.add(token)
    return flags


def _flag_already_present(flag: str, present: set[str]) -> bool:
    return flag in present or (flag == "--model" and "-m" in present)


def codex_permission_flags(*, sandbox: bool, extra_args: Sequence[str] = ()) -> list[str]:
    """Return Codex permission flags unless ``extra_args`` already selects one."""
    present = _present_flags(extra_args)
    if present & {"--dangerously-bypass-approvals-and-sandbox", "--sandbox", "-s"}:
        return []
    return list(CODEX_SANDBOX_FLAGS if sandbox else CODEX_UNLOCKED_FLAGS)


def codex_permission_config(*, sandbox: bool, extra_args: Sequence[str] = ()) -> list[str]:
    """Return the ``-c`` overrides equivalent to :func:`codex_permission_flags`.

    A TUI attached to a separate app-server (``--remote``) cannot take permission flags: Codex
    refuses them when resuming, because the server owns the permissions. The same policy is
    therefore handed to the server's own configuration. Empty when ``extra_args`` already
    selects a permission mode, as for the flags.
    """
    if not codex_permission_flags(sandbox=sandbox, extra_args=extra_args):
        return []
    if sandbox:
        return ["-c", 'sandbox_mode="workspace-write"']
    return ["-c", 'approval_policy="never"', "-c", 'sandbox_mode="danger-full-access"']


def codex_workspace_config(worktree: Path, session_name: str | None) -> list[str]:
    """Render the configured workspace policy for either the TUI or its app-server."""
    roots = _config.read_codex_sandbox_roots(_config.load_config(read_only=True))
    if roots is None:
        return []
    writable = list(dict.fromkeys(path.resolve() for path in [worktree, *roots]))
    home = Path.home().resolve()
    if any(path == Path(path.anchor) or home.is_relative_to(path) for path in writable):
        raise LaunchPermissionError("Codex sandbox writable paths must exclude home and its ancestors")
    paths = json.dumps([str(path) for path in writable], ensure_ascii=False)
    overrides = [
        "-c",
        f"sandbox_workspace_write.writable_roots={paths}",
        "-c",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "-c",
        "sandbox_workspace_write.exclude_slash_tmp=true",
    ]
    if session_name:
        name = json.dumps(session_name, ensure_ascii=False)
        overrides.extend(["-c", f"shell_environment_policy.set.{SESSION_NAME_ENV}={name}"])
    return overrides


def remote_permission_args(
    *,
    engine: str,
    sandbox: bool = False,
    unlocked: bool = False,
    agy_overrides: AgyLaunchOverrides | None = None,
) -> list[str]:
    """Return only explicit CLI permission overrides to forward to ``-R`` remote launches."""
    args: list[str] = []
    if sandbox:
        args.append("--sandbox")
    elif unlocked:
        args.append("--unlocked")
    if engine == "g" and agy_overrides is not None:
        args.extend(agy_overrides.cli_args())
    return args
