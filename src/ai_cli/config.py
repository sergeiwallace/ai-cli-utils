"""XDG paths, config loading, session map, and project registry.

Foundation module — must not import from any other ai_cli submodule.
All other modules depend on this one.
"""

import contextlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import tomllib
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import overload

from . import fleet_registry as _fleet_registry
from . import output as _out
from . import remote_machines as _remote_machines
from .atomic_file import replace_file
from .output import Tag
from .remote_machines import RemoteMachineError as RemoteMachineError

_INSPECTION_ONLY = ContextVar("inspection_only", default=False)


@contextlib.contextmanager
def inspection_only():
    """Keep transitive config/path reads from initializing or migrating local state."""
    token = _INSPECTION_ONLY.set(True)
    try:
        yield
    finally:
        _INSPECTION_ONLY.reset(token)


TASK_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")

# The repo alias is the first segment of every session name, so the persistent
# registry, ``ai register -x`` and the prefix prompt hold it to a session-name shape:
# lowercase, starting with a letter, single inner hyphens only (``ai-cli``), and at
# most the registry's ``max_length``. The per-machine tiers keep TASK_PREFIX_RE, so
# an entry already there keeps resolving.
REPO_ALIAS_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
DEFAULT_REPO_ALIAS_MAX_LENGTH = 6
PREFERRED_ALIAS_LENGTH = 3

_OS_TYPE_MAP = {
    "win32": "windows",
    "darwin": "macos",
    "linux": "linux",
}


# --- XDG Directory Support ---


def _pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID exists, False otherwise.

    Uses psutil for cross-platform correctness (Windows, macOS, Linux).
    """
    import psutil

    return psutil.pid_exists(pid)


def _migrate_xdg_dir(old: Path, new: Path) -> Path:
    """Rename old XDG dir to new name if old exists and new does not."""
    if old.exists() and not new.exists():
        if _INSPECTION_ONLY.get():
            return old
        old.rename(new)
    return new


# Name of the one function permitted to read a base-directory variable
# directly. tests/test_xdg_base_resolution.py scans the source tree for any
# other direct read, so this constant keeps the guard and the code in step.
BASE_DIR_RESOLVER_NAME = "resolve_base_dir"


@overload
def resolve_base_dir(env_var: str, fallback: Path) -> Path: ...
@overload
def resolve_base_dir(env_var: str, fallback: str) -> str: ...


def resolve_base_dir(env_var: str, fallback: Path | str) -> Path | str:
    """Return the base directory named by *env_var*, or *fallback*.

    A value that is present but empty, or present but relative, is ignored. The
    XDG Base Directory specification requires this ("If an implementation
    encounters a relative path in any of these variables it should consider the
    path invalid and ignore it"), and it matters for more than conformance:
    ``os.environ.get(var, default)`` returns ``""`` rather than the default when
    the variable is set-but-empty, and ``Path("") / "ai-cli-utils"`` is the
    *relative* path ``ai-cli-utils``. Anything built on it then resolves against
    the process cwd, so state files land inside whatever directory the CLI was
    invoked from instead of the user's home.

    *fallback* must itself be absolute; a relative one would reintroduce the same
    defect through the single place it would be invisible. A ``str`` fallback gets
    a ``str`` answer, built with ``os.path`` alone (see :func:`config_file_text`).
    """
    if isinstance(fallback, str):
        if not os.path.isabs(fallback):  # noqa: PTH117 -- the text form, see config_file_text
            raise ValueError(f"fallback for {env_var} must be an absolute path, got: {fallback}")
        raw_text = os.environ.get(env_var)
        return raw_text if raw_text and os.path.isabs(raw_text) else fallback  # noqa: PTH117
    if not fallback.is_absolute():
        raise ValueError(f"fallback for {env_var} must be an absolute path, got: {fallback}")

    raw = os.environ.get(env_var)
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
    return fallback


#: ``host_id`` of a machine nothing identified. Reported, never recorded in config.toml.
UNKNOWN_HOST_ID = "unknown"
#: ``host_id_source`` when nothing identified the machine.
HOST_ID_SOURCE_UNIDENTIFIED = "unidentified"
#: ``host_id_source`` when the id is the one recorded in config.toml's ``[machine]`` table.
HOST_ID_SOURCE_CONFIG = "config.toml [machine] host_id"
#: Set by a read-only load that filled a missing ``host_id`` by detection, naming the tier
#: that answered, so the filled value is never reported as a recorded one.
_DETECTED_SOURCE_KEY = "_host_id_detected_from"


def machine_marker_file(config: dict | None = None) -> Path | None:
    """``[machine] marker_file``: the host-identity marker a provisioner wrote; None when unset.

    The setting names WHERE the identity is, never the identity itself, so one value serves
    every machine an environment provisions. ``config`` is the already-loaded table when the
    caller has one; otherwise config.toml is read without side effects.
    """
    cfg = load_config(read_only=True) if config is None else config
    machine = cfg.get("machine")
    value = machine.get("marker_file") if isinstance(machine, dict) else None
    if not isinstance(value, str) or not value.strip():
        return None
    return Path(value.strip()).expanduser()


def _read_machine_marker(marker_file: Path) -> str | None:
    """Return the host id recorded in *marker_file*, or None when there is none."""
    try:
        return marker_file.read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


_REPORTED_HOST_ID_PROBLEMS: set[str] = set()


def _report_host_id_problem(message: str) -> None:
    """Warn about the machine identity once per process; detection runs on every read."""
    if message not in _REPORTED_HOST_ID_PROBLEMS:
        _REPORTED_HOST_ID_PROBLEMS.add(message)
        _out.warning(Tag.CONFIG, "resolve", message)


def _fleet_fallback_module(config: dict) -> Path | None:
    """The committed registry fallback in the ``[project] environment_repo`` checkout; None when unset."""
    project = config.get("project")
    repo = project.get("environment_repo") if isinstance(project, dict) else None
    if not isinstance(repo, str) or not repo.strip():
        return None
    return projects_dir_from(config) / repo.strip() / _fleet_registry.FALLBACK_MODULE_RELPATH


def _fleet_registry_for(config: dict | None) -> _fleet_registry.FleetRegistry | None:
    """The fleet registry this machine publishes, artifact first; None when it publishes none."""

    def fallback() -> Path | None:
        return _fleet_fallback_module(load_config(read_only=True) if config is None else config)

    config_base = resolve_base_dir("XDG_CONFIG_HOME", Path.home() / ".config")
    registry, problems = _fleet_registry.load_registry(config_base, fallback)
    for problem in problems:
        _report_host_id_problem(problem)
    return registry


def fleet_former_host_ids(host_id: str) -> frozenset[str]:
    """Every former id the fleet registry folds into ``host_id``; empty when no registry is published."""
    registry = _fleet_registry_for(None)
    return registry.former_ids(host_id) if registry is not None else frozenset()


def _current_host_id(host_id: str, source: str, config: dict | None) -> str:
    """Resolve fleet former ids and session aliases to their machine names."""
    if host_id == UNKNOWN_HOST_ID:
        return host_id
    registry = _fleet_registry_for(config)
    current = registry.canonical(host_id) if registry is not None else None
    reason = "a former id"
    if current is None:
        from .session_naming import _host_alias_targets

        cfg = load_config(read_only=True) if config is None else config
        targets = _host_alias_targets(host_id, cfg)
        matches = {registry.canonical(target) for target in targets} - {None} if registry is not None else targets
        if len(matches) == 1:
            current = next(iter(matches))
            reason = "a session alias"
        elif targets:
            _report_host_id_problem(
                f"Session alias {host_id!r} from {source} does not identify one machine; use its full machine name."
            )
            return UNKNOWN_HOST_ID
        elif registry is None:
            return host_id
        elif source == HOST_ID_SOURCE_CONFIG:
            _report_host_id_problem(
                f"config.toml records host_id {host_id!r}, which the fleet registry {registry.source} does not name; "
                f"using the configured id. Register it or update [machine] host_id in {config_file_text()}."
            )
            return host_id
    if current is None:
        assert registry is not None
        if source == "AI_HOST":
            from .host_env import host_source_label

            label = host_source_label()
            named_by = f"AI_HOST (read from {label}) names" if label else "AI_HOST names"
            remedy = (
                "Set AI_HOST to this machine's current name from the registry in the shell or provisioning config "
                "that exports it. If the old id should still resolve, ask the fleet registry maintainer to add it "
                "as an alias and republish."
            )
        else:
            named_by = f"the marker {source} names"
            remedy = f"Either add the machine to the fleet registry or fix {source}."
        _report_host_id_problem(
            f"{named_by} host_id {host_id!r}, which the fleet registry {registry.source} does not name; this "
            f"machine is {UNKNOWN_HOST_ID!r}. {remedy}"
        )
        return UNKNOWN_HOST_ID
    if source == HOST_ID_SOURCE_CONFIG and current != host_id:
        _report_host_id_problem(
            f"config.toml records host_id {host_id!r}, {reason} of {current!r}; "
            f'using {current!r}. Set host_id = "{current}" under [machine] in '
            f"{config_file_text()} to stop this warning."
            + (f" Fleet registry: {registry.source}." if registry is not None else "")
        )
    return current


def detect_machine_profile(config: dict | None = None) -> dict[str, str]:
    """Return this machine's host_id, os_type, and which tier supplied the host_id.

    host_id: the ``AI_HOST`` environment variable, then the ``[machine] marker_file`` marker
    (:func:`machine_marker_file`; ``config`` is passed through to it), then the
    ``[machine] host_id`` the machine's first launch recorded in config.toml. When none answers
    the host_id is :data:`UNKNOWN_HOST_ID`. A hostname is never an identity: on a cloud host it
    names a lease, which changes on every replacement, and the value it would stand in for keys
    the per-machine profile and the firstmate registration, both of which outlive the
    lease. The recorded tier is what makes every shell on one machine agree: a shell whose login
    profile does not export ``AI_HOST`` (PowerShell beside Git Bash) takes the recorded id.
    os_type: sys.platform mapped to 'windows' / 'macos' / 'linux'.

    The marker tier exists because ``AI_HOST`` is exported by an interactive login profile, so
    it is absent in precisely the contexts that tend to register a machine for the first time:
    a git hook, ``ai update``, a cron job, an agent shell.

    Whatever tier answers, an id the fleet registry (:mod:`ai_cli.fleet_registry`) lists as a
    former id or a session naming alias is folded to the machine's current name. A recorded
    id that neither registry names remains usable. A published fleet registry still rejects
    unknown identities from the environment or marker.

    ``host_id_source`` is returned rather than logged here, because this function is also called
    on read-only paths that only want to name the machine in a message.  The caller that
    *persists* the identity is the one that should say which tier answered.
    """
    cfg = config
    host_id = os.environ.get("AI_HOST", "").strip()
    source = "AI_HOST"
    if not host_id:
        cfg = load_config(read_only=True) if cfg is None else cfg
        marker = machine_marker_file(cfg)
        if marker is not None:
            host_id = _read_machine_marker(marker) or ""
            source = str(marker)
        if not host_id:
            machine = cfg.get("machine")
            if not isinstance(machine, dict):
                machine = {}
            recorded = machine.get("host_id")
            if isinstance(recorded, str) and recorded.strip():
                host_id = recorded.strip()
                source = machine.get(_DETECTED_SOURCE_KEY) or HOST_ID_SOURCE_CONFIG
    if host_id:
        host_id = _current_host_id(host_id, source, cfg)
    else:
        host_id = UNKNOWN_HOST_ID
        source = HOST_ID_SOURCE_UNIDENTIFIED
    os_type = _OS_TYPE_MAP.get(sys.platform, sys.platform)
    return {"host_id": host_id, "os_type": os_type, "host_id_source": source}


def ensure_machine_profile_registered(config_path: Path, config: dict) -> bool:
    """Write detected host_id / os_type into config.toml if not already set.

    Returns True if the file was modified (caller should reload config).
    Prints a one-time status message when a new profile is written, naming the tier the
    host_id came from.  This is the only write of it: the keys are skipped once present, so the
    recorded host_id is the machine's identity from then on.  Present means set in the file as it
    reads at write time, not only in ``config``: a key another writer recorded after ``config`` was
    loaded is never written twice, an empty value is replaced in place, and an edit that would not
    parse is not written.  An unidentified machine is
    therefore never recorded: the file is left untouched and the reason reported, so the next
    run that can identify the machine records it.
    """
    machine = config.get("machine", {})
    missing = [k for k in ("host_id", "os_type") if not machine.get(k)]
    if not missing:
        return False

    profile = detect_machine_profile(config)
    if "host_id" in missing and profile["host_id"] == UNKNOWN_HOST_ID:
        if profile["host_id_source"] != HOST_ID_SOURCE_UNIDENTIFIED:
            return False
        marker = machine_marker_file(config)
        marker_state = f"{marker} is absent or empty" if marker else "no [machine] marker_file is configured"
        _report_host_id_problem(
            f"nothing identifies this machine: AI_HOST is unset and {marker_state}. Its host_id is "
            f"{UNKNOWN_HOST_ID!r} and is not recorded; set AI_HOST, the marker, or [machine] host_id in "
            f"{config_path}."
        )
        return False

    try:
        text = config_path.read_text(encoding="utf-8")
        on_disk = tomllib.loads(text).get("machine", {})
    except (OSError, tomllib.TOMLDecodeError) as error:
        _out.warning(Tag.CONFIG, "register", f"Machine profile not recorded: {config_path} could not be read ({error})")
        return False
    missing = [k for k in missing if not on_disk.get(k)]
    if not missing:
        return False
    lines = text.splitlines(keepends=True)

    header = next((i for i, line in enumerate(lines) if _MACHINE_HEADER_RE.match(line)), None)
    if header is None:
        lines.append("\n[machine]\n")
        lines.extend(f'{k} = "{profile[k]}"\n' for k in missing)
    else:
        end = next((i for i in range(header + 1, len(lines)) if _TABLE_HEADER_RE.match(lines[i])), len(lines))
        for key in missing:
            entry = f'{key} = "{profile[key]}"\n'
            assigned = re.compile(rf"^\s*{key}\s*=")
            at = next((i for i in range(header + 1, end) if assigned.match(lines[i])), None)
            if at is None:
                lines.insert(header + 1, entry)
                end += 1
            else:
                lines[at] = entry

    updated = "".join(lines)
    try:
        written = tomllib.loads(updated).get("machine", {})
    except tomllib.TOMLDecodeError as error:
        _out.warning(
            Tag.CONFIG, "register", f"Machine profile not recorded: the edit would break {config_path} ({error})"
        )
        return False
    if any(written.get(k) != profile[k] for k in missing):
        _out.warning(Tag.CONFIG, "register", f"Machine profile not recorded: the edit did not set it in {config_path}")
        return False

    _write_secure_config(config_path, updated)
    _out.emit(
        Tag.CONFIG,
        "register",
        f"Machine profile registered: {profile['host_id']} ({profile['os_type']}) from {profile['host_id_source']}",
        err=True,
    )
    return True


# An older template seeded these four [session_names] keys active, which hid the shared
# policy's [hosts.<id>] and [defaults] layers on every machine it seeded. Its length
# comment, below, appears in no other template, so it marks a table as seeded.
_OLD_SEEDED_SESSION_NAMES = {"enabled": True, "name_with_label": "keep", "min_name_length": 3, "max_name_length": 4}
_OLD_SEEDED_LENGTH_COMMENT = (
    "## Name length limits. Used only where no shared name registry exists; a shared\n",
    "## registry's limits apply to every machine that uses it, and these are then ignored.\n",
)
_NEW_LENGTH_COMMENT = (
    "## Name length limits, used only where no shared name registry exists. A shared\n",
    "## registry's limits apply to every machine that uses it, and these then have no effect.\n",
)
_TABLE_HEADER_RE = re.compile(r"^\s*\[")
_SESSION_NAMES_HEADER_RE = re.compile(r"^\s*\[\s*session_names\s*\]\s*(#.*)?$")
_MACHINE_HEADER_RE = re.compile(r"^\s*\[\s*machine\s*\]\s*(#.*)?$")


def _is_old_seeded_value(line: str) -> bool:
    try:
        parsed = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return False
    if len(parsed) != 1:
        return False
    ((key, value),) = parsed.items()
    seeded = _OLD_SEEDED_SESSION_NAMES.get(key)
    return seeded is not None and type(value) is type(seeded) and value == seeded


def drop_seeded_session_names(config_path: Path) -> bool:
    """Comment out the [session_names] keys an older template seeded, where unchanged.

    Runs only on a table that still carries that template's length comment, and rewrites
    the comment, so it runs once: a key set to the old value afterwards is a choice and is
    kept. A key whose value differs from the seed, and every other line, is left as it is.
    Returns True if the file was modified (caller should reload config).
    """
    lines = config_path.read_text(encoding="utf-8").splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _SESSION_NAMES_HEADER_RE.match(line)), None)
    if start is None:
        return False
    end = next((i for i in range(start + 1, len(lines)) if _TABLE_HEADER_RE.match(lines[i])), len(lines))
    first = _OLD_SEEDED_LENGTH_COMMENT[0].rstrip("\n")
    marker = next((i for i in range(start + 1, end) if lines[i].rstrip("\r\n") == first), None)
    if marker is None:
        return False

    dropped: list[str] = []
    for i in range(start + 1, end):
        if _is_old_seeded_value(lines[i]):
            dropped.append(lines[i].split("=", 1)[0].strip())
            lines[i] = "# " + lines[i].lstrip()
    for offset, (old, replacement) in enumerate(zip(_OLD_SEEDED_LENGTH_COMMENT, _NEW_LENGTH_COMMENT, strict=True)):
        i = marker + offset
        if i >= end or (text := lines[i].rstrip("\r\n")) != old.rstrip("\n"):
            break
        lines[i] = replacement.rstrip("\n") + lines[i][len(text) :]

    _write_secure_config(config_path, "".join(lines))
    if dropped:
        _out.emit(
            Tag.CONFIG,
            "migrate",
            f"commented out {', '.join(dropped)} in {config_path} [session_names]: an older template "
            "seeded these values, which hid the shared naming policy. Set a key again to override it here.",
            err=True,
        )
    return True


def get_xdg_config_home() -> Path:
    if sys.platform == "win32":
        base = resolve_base_dir("APPDATA", Path.home() / "AppData" / "Roaming")
        return base / "ai-cli-utils"
    base = resolve_base_dir("XDG_CONFIG_HOME", Path.home() / ".config")
    return _migrate_xdg_dir(base / "ai-cli", base / "ai-cli-utils")


def auto_restart_enabled(path: str | Path) -> bool:
    """``[session] auto_restart`` in the config file at ``path``, read now; never raises.

    Missing, true or anything but ``false`` means the supervisor restarts the agent on exit, so
    an unreadable or malformed file never stops restarts. The supervisor calls this at every
    exit rather than reading a launch-time copy, so an edit applies at the next exit.
    """
    try:
        section = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("session", {})
    except Exception:  # any read or parse failure keeps restarts on
        return True
    return not (isinstance(section, dict) and section.get("auto_restart") is False)


def per_session_scope_enabled(path: str | Path) -> bool:
    """``[session] per_session_scope`` in the config file at ``path``, read now; never raises.

    On Linux with a reachable systemd user manager, a session's agent runs in its own
    transient scope under a slice of its own. Missing, true or anything but ``false`` keeps
    that on; an unreadable or malformed file keeps it on too. Read when the session script
    is written, so an edit applies at the session's next launch or template refresh.
    """
    try:
        section = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("session", {})
    except Exception:
        return True
    return not (isinstance(section, dict) and section.get("per_session_scope") is False)


RESTART_STOP_WINDOW_DEFAULT_SECONDS = 3


def restart_stop_window_seconds(path: str | Path) -> int:
    """``[session] restart_stop_window_seconds`` in the config file at ``path``, read now; never raises.

    The whole seconds the wrapper waits after a clean agent exit before restarting it, during
    which one Ctrl+C ends the session instead. ``0`` restarts at once. A missing key, an
    unreadable or malformed file, or a value that is not a non-negative finite number gives
    the default; a fraction rounds up. Read at every clean exit, so an edit applies at the next.
    """
    try:
        section = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("session", {})
    except Exception:  # any read or parse failure keeps the default window
        return RESTART_STOP_WINDOW_DEFAULT_SECONDS
    value = section.get("restart_stop_window_seconds") if isinstance(section, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        return RESTART_STOP_WINDOW_DEFAULT_SECONDS
    return math.ceil(value)


def config_file_text() -> str:
    """``config.toml``'s path as text, never migrating the old directory.

    Built with ``os.path`` only: the output renderer resolves it before every record,
    and a record must render even while a caller has patched ``os.name``, under which
    ``pathlib.Path`` cannot be constructed.
    """
    home = os.path.expanduser("~")  # noqa: PTH111 -- text on purpose, as the docstring says
    if sys.platform == "win32":
        base = resolve_base_dir("APPDATA", os.path.join(home, "AppData", "Roaming"))  # noqa: PTH118
    else:
        base = resolve_base_dir("XDG_CONFIG_HOME", os.path.join(home, ".config"))  # noqa: PTH118
    return os.path.join(base, "ai-cli-utils", "config.toml")  # noqa: PTH118


def validate_task_prefix(prefix: str) -> str:
    """Return a conservative task prefix or reject unsafe metadata."""
    cleaned = prefix.strip()
    if not TASK_PREFIX_RE.fullmatch(cleaned):
        raise ProjectPrefixError(
            "Task prefix must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}. Register it with: ai register -p . -x PREFIX"
        )
    return cleaned


def validate_repo_alias(prefix: str, max_length: int, source: str) -> str:
    """Return ``prefix`` when it is a usable repo alias under ``max_length``, else refuse.

    ``source`` names where the limit is set, so the refusal says which file to edit.
    """
    cleaned = prefix.strip()
    if REPO_ALIAS_RE.fullmatch(cleaned) and len(cleaned) <= max_length:
        return cleaned
    raise ProjectPrefixError(
        f"Repo alias {cleaned!r} is invalid: it must be lowercase letters and digits starting with a "
        f"letter, with single hyphens only between them, and at most {max_length} characters "
        f"(prefer {PREFERRED_ALIAS_LENGTH} or fewer; the limit is max_length in {source})."
    )


def _registry_max_length(data: dict, path: Path) -> int:
    max_length = data.get("max_length", DEFAULT_REPO_ALIAS_MAX_LENGTH)
    if not isinstance(max_length, int) or isinstance(max_length, bool) or max_length < 1:
        raise ProjectPrefixError(f"max_length in the project registry {path} must be a positive integer.")
    return max_length


def repo_alias_limit() -> tuple[int, str]:
    """The repo-alias cap and where it is set: the persistent registry's, else the default."""
    path = get_fleet_registry_path()
    if path is None or not path.is_file():
        return (
            DEFAULT_REPO_ALIAS_MAX_LENGTH,
            f"a <repo>/{FLEET_REGISTRY_MARKER.as_posix()} registry (none found; default)",
        )
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProjectPrefixError(f"Could not read the project registry {path}: {exc}") from exc
    return _registry_max_length(data, path), str(path)


def _is_symlink_or_junction(path: Path, st: os.stat_result) -> bool:
    """True when ``path`` is a symlink or a Windows NTFS directory junction."""
    return stat.S_ISLNK(st.st_mode) or (hasattr(os.path, "isjunction") and os.path.isjunction(path))


def _secure_config_file(config_path: Path) -> None:
    """Create and validate the secret-bearing config file with owner-only modes."""
    config_dir = config_path.parent
    config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dir_stat = config_dir.lstat()
    if _is_symlink_or_junction(config_dir, dir_stat) or not stat.S_ISDIR(dir_stat.st_mode):
        raise OSError(f"Config directory is not a real directory: {config_dir}")
    if sys.platform != "win32":
        if hasattr(os, "getuid") and dir_stat.st_uid != os.getuid():
            raise OSError(f"Config directory is not owned by the current user: {config_dir}")
        config_dir.chmod(0o700)

    try:
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(DEFAULT_CONFIG)

    file_stat = config_path.lstat()
    if _is_symlink_or_junction(config_path, file_stat) or not stat.S_ISREG(file_stat.st_mode):
        raise OSError(f"Config file is not a regular file: {config_path}")
    if sys.platform != "win32":
        if hasattr(os, "getuid") and file_stat.st_uid != os.getuid():
            raise OSError(f"Config file is not owned by the current user: {config_path}")
        config_path.chmod(0o600)


def _write_secure_config(config_path: Path, content: str) -> None:
    """Atomically replace a validated config file without relaxing its mode."""
    _secure_config_file(config_path)
    fd, temp_name = tempfile.mkstemp(prefix=".config-", dir=config_path.parent, text=True)
    try:
        Path(temp_name).chmod(0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        replace_file(Path(temp_name), config_path)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            Path(temp_name).unlink()
        raise


def get_xdg_state_home() -> Path:
    if sys.platform == "win32":
        base = resolve_base_dir("LOCALAPPDATA", Path.home() / "AppData" / "Local")
        return base / "ai-cli-utils"
    base = resolve_base_dir("XDG_STATE_HOME", Path.home() / ".local" / "state")
    return _migrate_xdg_dir(base / "ai-cli", base / "ai-cli-utils")


def get_xdg_cache_home() -> Path:
    if sys.platform == "win32":
        base = resolve_base_dir("LOCALAPPDATA", Path.home() / "AppData" / "Local")
        return base / "ai-cli-utils" / "cache"
    base = resolve_base_dir("XDG_CACHE_HOME", Path.home() / ".cache")
    return _migrate_xdg_dir(base / "ai-cli", base / "ai-cli-utils")


def get_xdg_data_home() -> Path:
    if sys.platform == "win32":
        base = resolve_base_dir("LOCALAPPDATA", Path.home() / "AppData" / "Local")
        return base / "ai-cli-utils"
    base = resolve_base_dir("XDG_DATA_HOME", Path.home() / ".local" / "share")
    return base / "ai-cli-utils"


# --- Configuration Management ---


def read_launch_config(config: dict) -> dict:
    """Validate plugin IDs without shell syntax; callers read fresh config each start."""
    section = config.get("launch", {})
    if not isinstance(section, dict):
        raise ValueError("launch must be a table")
    plugins = section.get("refresh_plugins", [])
    if not isinstance(plugins, list) or any(
        not isinstance(plugin, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9_.-]*", plugin)
        for plugin in plugins
    ):
        raise ValueError("invalid launch.refresh_plugins: use a list of name@marketplace IDs")
    return {"refresh_plugins": plugins}


CLAUDE_DEFAULTS = {"append_system_prompt_file": "~/.claude/system-prompt-append.md"}


def read_claude_config(config: dict) -> dict:
    section = config.get("claude", {})
    if not isinstance(section, dict):
        raise ValueError("claude must be a table")
    value = (CLAUDE_DEFAULTS | section)["append_system_prompt_file"]
    if value is not False and not isinstance(value, str):
        raise ValueError('invalid claude.append_system_prompt_file: use a file path, or "" to turn it off')
    return {"append_system_prompt_file": (value or "").strip(), "explicit": "append_system_prompt_file" in section}


RESTART_SESSION_DEFAULTS = {
    "context_threshold_pct": 20,
    "compaction_fresh_turns": 1,
    "context_window_tokens": 0,
    "settle_seconds": 60,
    "min_uptime_seconds": 1800,
    "cooldown_seconds": 3600,
    "term_grace_seconds": 20,
    "relaunch_timeout_seconds": 180,
    "request_lifetime_floor_seconds": 1,
    "mechanism": "kill",
    "pre_step": True,
    "compaction_wait_seconds": 1800,
    "auto": False,
    "auto_interval_seconds": 600,
    "require_remote_control": True,
}


def read_restart_config(config: dict) -> dict:
    """Validate a fresh restart section; invalid settings never enable an action."""
    section = config.get("restart_session", {})
    if not isinstance(section, dict):
        raise ValueError("restart_session must be a table")
    result = RESTART_SESSION_DEFAULTS | {key: value for key, value in section.items() if key != "health"}
    for key, default in RESTART_SESSION_DEFAULTS.items():
        value = result[key]
        if isinstance(default, bool):
            valid = isinstance(value, bool)
        elif isinstance(default, str):
            valid = value in ("kill", "exit")
        else:
            valid = (
                isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0
            )
            if key in ("compaction_fresh_turns", "context_window_tokens"):
                valid = valid and isinstance(value, int)
            if key == "context_threshold_pct":
                valid = valid and value <= 100
            if key == "request_lifetime_floor_seconds":
                # A zero floor lets a request with zero waits expire as it is written.
                valid = valid and value > 0
        if not valid:
            raise ValueError(f"invalid restart_session.{key}")
    return result


HEALTH_DEFAULTS = {
    "mode": "observe",
    "never_sessions": [],
    "sample_window_seconds": 60,
    "assert_samples": 3,
    "clear_ratio": 0.8,
    "age_hours": 48,
    "idle_cpu_window_seconds": 1800,
    "idle_baseline_samples": 6,
    "idle_margin_pct": 5.0,
    "rss_gib": 3.0,
    "swap_gib": 0.5,
    "connect_latency_ms": 2000,
    "pressure_skip_avg10": 10.0,
    "canary_sessions": [],
    "health_cooldown_seconds": 21600,
    "no_benefit_window_seconds": 7200,
    "max_concurrent": 1,
    "min_gap_seconds": 900,
    "max_per_hour": 2,
    "ledger_retention_days": 14,
}

_HEALTH_NAME_LISTS = ("never_sessions", "canary_sessions")
_HEALTH_POSITIVE_INTS = (
    "assert_samples",
    "sample_window_seconds",
    "idle_baseline_samples",
    "max_concurrent",
    "max_per_hour",
    "ledger_retention_days",
)


def read_health_config(config: dict) -> dict:
    """Validate a fresh ``[restart_session.health]`` table; any invalid value raises.

    ``mode`` is ``off``, ``observe`` (sample and log, never act) or ``act`` (recycle a session
    that passes every gate through the guarded restart path). ``canary_sessions`` is an optional
    allowlist for ``act``: empty means every eligible session. ``read_restart_config`` ignores
    this table; it has its own validator here.
    """
    section = config.get("restart_session", {})
    if not isinstance(section, dict):
        raise ValueError("restart_session must be a table")
    health = section.get("health", {})
    if not isinstance(health, dict):
        raise ValueError("restart_session.health must be a table")
    result = HEALTH_DEFAULTS | health
    for key in HEALTH_DEFAULTS:
        value = result[key]
        if key == "mode":
            valid = value in ("off", "observe", "act")
        elif key in _HEALTH_NAME_LISTS:
            valid = isinstance(value, list) and all(
                isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in value
            )
        else:
            valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            if key in _HEALTH_POSITIVE_INTS:
                valid = valid and isinstance(value, int) and value > 0
            elif key == "clear_ratio":
                valid = valid and 0 < value <= 1
            else:
                valid = valid and value >= 0
        if not valid:
            raise ValueError(f"invalid restart_session.health.{key}")
    return result


LEGACY_CONVENTION_LEVELS = ("off", "reach", "full")

NAMING_DEFAULTS = {
    # The {repo-alias}-{host-alias}-{slug?}-{N} form. Off: no session is named or reached that way.
    "alias_convention": True,
    # The old {repo-alias}-{N} form. "off": never reached or created. "reach": an existing
    # old-named slot is still reached by `ai c N`, nothing is created that way. "full": also
    # reached, and a new session takes the old name when the alias form is off or no host
    # alias resolves. Cutover default: "full", so a launch is never blocked by a missing alias.
    "legacy_convention": "full",
    # Migrate a stopped old-form slot when an interactive `ai c N` reaches it.
    "auto_migrate": True,
}


def read_naming_config(config: dict) -> dict:
    """Validate a fresh naming section; every launch reads it, so a change applies to the next one."""
    section = config.get("naming", {})
    if not isinstance(section, dict):
        raise ValueError("naming must be a table")
    result = NAMING_DEFAULTS | section
    if not isinstance(result["alias_convention"], bool):
        raise ValueError("invalid naming.alias_convention: use true or false")
    if not isinstance(result["auto_migrate"], bool):
        raise ValueError("invalid naming.auto_migrate: use true or false")
    if result["legacy_convention"] not in LEGACY_CONVENTION_LEVELS:
        raise ValueError(f"invalid naming.legacy_convention: use one of {', '.join(LEGACY_CONVENTION_LEVELS)}")
    if not result["alias_convention"] and result["legacy_convention"] == "reach":
        raise ValueError(
            'naming.alias_convention = false with naming.legacy_convention = "reach" can name nothing new: '
            'set naming.legacy_convention to "full" or "off"'
        )
    return result


# A registry push's own budget, separate from the registry's publish timeout: a push of
# one small commit to the registry ref from a checkout with thousands of refs on a
# loaded host has been measured at 30 seconds. A push is not retried here: the publish
# loop already re-fetches and retries a lost race, and a push that timed out may have
# landed. A fetch's budget is the [retry.registry_fetch] policy.
REGISTRY_PUSH_TIMEOUT_DEFAULT_S = 60
# A host's first clone of a Dolt registry has its own budget. On Windows CI, with Dolt
# 2.3.4, clones of a small test registry overran 60 seconds in 22 of 73 tests of one
# shard, while every fetch and push of the same registries stayed inside its own 60.
REGISTRY_CLONE_TIMEOUT_DEFAULT_S = 60
REGISTRY_CLONE_TIMEOUT_WINDOWS_DEFAULT_S = 300


def _read_registry_timeout(config: dict, key: str, default: float) -> float:
    section = config.get("session_names", {})
    if not isinstance(section, dict):
        raise ValueError("session_names must be a table")
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"invalid session_names.{key}: use a positive number of seconds")
    return value


def read_registry_push_timeout(config: dict) -> float:
    """``[session_names] registry_push_timeout_seconds``; every registry push reads it fresh."""
    return _read_registry_timeout(config, "registry_push_timeout_seconds", REGISTRY_PUSH_TIMEOUT_DEFAULT_S)


def read_registry_clone_timeout(config: dict) -> float:
    """``[session_names] registry_clone_timeout_seconds``; every registry clone reads it fresh."""
    default = REGISTRY_CLONE_TIMEOUT_WINDOWS_DEFAULT_S if sys.platform == "win32" else REGISTRY_CLONE_TIMEOUT_DEFAULT_S
    return _read_registry_timeout(config, "registry_clone_timeout_seconds", default)


RELAUNCH_DEFAULTS = {
    "background_session_resolver": "",
    "background_session_resolver_timeout_seconds": 10,
    # How long a relaunch holds, rather than resume beside a live background copy, before
    # it parks and says why. Read on every call, so a change applies to the next relaunch.
    "background_hold_timeout_seconds": 300,
    # The attempt bound is independent of wall-clock progress, so a stuck or replaced clock
    # cannot leave the relaunch retrying forever. The resolver reads it on every attempt.
    "background_hold_max_attempts": 12,
    # A background row created just before relaunch resolution can be the copy made by the
    # exiting client. Keep this window narrow so older same-title copies stay ambiguous.
    "background_exit_copy_window_seconds": 30,
    "host_refresh_timeout_seconds": 5,
    # Where a parked relaunch appends its one-line record. Empty: relaunch-hold.log in the
    # launcher's own state directory. A fleet that watches another log names it here.
    "background_hold_log": "",
}


MESSAGING_DEFAULTS: dict = {"backend": "auto", "tunnel_hosts": []}


def read_messaging_config(config: dict) -> dict:
    """Validate the messaging section; an invalid ``tunnel_hosts`` never opens a tunnel."""
    section = config.get("messaging", {})
    if not isinstance(section, dict):
        raise ValueError("messaging must be a table")
    result = MESSAGING_DEFAULTS | section
    hosts = result["tunnel_hosts"]
    if not isinstance(hosts, list) or not all(isinstance(host, str) and host.strip() for host in hosts):
        raise ValueError("invalid messaging.tunnel_hosts")
    return result


LOCAL_BUS_DEFAULTS: dict = {"retention_days": 7, "max_events": 100000, "poll_seconds": 2.0}


def read_local_bus_config(config: dict) -> dict:
    """Validate ``[messaging.local]``, the SQLite event bus settings, filling in the defaults."""
    section = config.get("messaging", {}).get("local", {})
    if not isinstance(section, dict):
        raise ValueError("messaging.local must be a table")
    result = LOCAL_BUS_DEFAULTS | section
    for key in ("retention_days", "poll_seconds"):
        value = result[key]
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"invalid messaging.local.{key}: use a positive number")
    if isinstance(result["max_events"], bool) or not isinstance(result["max_events"], int) or result["max_events"] < 1:
        raise ValueError("invalid messaging.local.max_events: use a positive whole number")
    return result


RESUME_RESTORE_PLACEHOLDER = "{session_id}"
DEFAULT_RESUME_RESTORE_TIMEOUT = 300.0


def read_resume_restore_config(config: dict) -> dict | None:
    """``[resume_restore]``: the command run before a Claude Code resume, or ``None`` when unset.

    Raises ``ValueError`` for a setting that is present but unusable, so a mistyped
    command stops the resume instead of silently resuming without a restore.
    """
    section = config.get("resume_restore", {})
    if not isinstance(section, dict):
        raise ValueError("resume_restore must be a table")
    command = section.get("command")
    if command is None or command == []:
        return None
    if not isinstance(command, list) or not all(isinstance(word, str) and word for word in command):
        raise ValueError("invalid resume_restore.command: use a list of non-empty strings")
    if not any(RESUME_RESTORE_PLACEHOLDER in word for word in command):
        raise ValueError(f"invalid resume_restore.command: no argument contains {RESUME_RESTORE_PLACEHOLDER}")
    timeout = section.get("timeout_seconds", DEFAULT_RESUME_RESTORE_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid resume_restore.timeout_seconds: use a positive number")
    return {"command": command, "timeout_seconds": float(timeout)}


SESSION_REGISTER_PLACEHOLDER = "{client}"
DEFAULT_SESSION_REGISTER_TIMEOUT = 15.0


def read_session_register_config(config: dict) -> dict | None:
    """``[session_register]``: the optional command for a confirmed Codex or agy launch.

    Raises ``ValueError`` for a setting that is present but unusable.
    """
    section = config.get("session_register", {})
    if not isinstance(section, dict):
        raise ValueError("session_register must be a table")
    command = section.get("command")
    if command is None or command == []:
        return None
    if not isinstance(command, list) or not all(isinstance(word, str) and word for word in command):
        raise ValueError("invalid session_register.command: use a list of non-empty strings")
    if not any(SESSION_REGISTER_PLACEHOLDER in word for word in command):
        raise ValueError(f"invalid session_register.command: no argument contains {SESSION_REGISTER_PLACEHOLDER}")
    timeout = section.get("timeout_seconds", DEFAULT_SESSION_REGISTER_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid session_register.timeout_seconds: use a positive number")
    return {"command": command, "timeout_seconds": float(timeout)}


DEFAULT_STALE_REF_LOCK_TIMEOUT = 180.0


def read_stale_ref_lock_config(config: dict) -> dict | None:
    """``[stale_ref_lock]``: the command that proves and deletes stale git ref locks, or ``None``.

    The launcher's worktree sync appends each candidate lock path to ``command`` and runs it
    before it fetches. Raises ``ValueError`` for a setting that is present but unusable.
    """
    section = config.get("stale_ref_lock", {})
    if not isinstance(section, dict):
        raise ValueError("stale_ref_lock must be a table")
    command = section.get("command")
    if command is None or command == []:
        return None
    if not isinstance(command, list) or not all(isinstance(word, str) and word for word in command):
        raise ValueError("invalid stale_ref_lock.command: use a list of non-empty strings")
    timeout = section.get("timeout_seconds", DEFAULT_STALE_REF_LOCK_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid stale_ref_lock.timeout_seconds: use a positive number")
    return {"command": command, "timeout_seconds": float(timeout)}


CODEX_PUBLISHER_DEFAULTS: dict = {
    "command": [],
    "timeout_ms": 15000,
    "refresh_seconds": 60,
    "enroll_window_seconds": 600,
    "remote_flag": "--remote",
}
CODEX_PUBLISHER_LIMITS = {"timeout_ms": 600_000, "refresh_seconds": 86_400, "enroll_window_seconds": 86_400}


def read_codex_publisher_config(config: dict) -> dict:
    """Validate ``[codex.publisher]`` read at call time; any invalid value raises ``ValueError``.

    ``command`` is the publisher's argv (empty: off). ``remote_flag`` is the Codex TUI option
    that attaches it to a running app-server; the launcher has not confirmed it against a
    Codex release, so it is kept here where a machine can correct it.
    """
    codex = config.get("codex", {})
    if not isinstance(codex, dict):
        raise ValueError("codex must be a table")
    section = codex.get("publisher", {})
    if not isinstance(section, dict):
        raise ValueError("codex.publisher must be a table")
    result = CODEX_PUBLISHER_DEFAULTS | section
    command = result["command"]
    if not isinstance(command, list) or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in command):
        raise ValueError("invalid codex.publisher.command: use a list of non-empty strings")
    for key, limit in CODEX_PUBLISHER_LIMITS.items():
        value = result[key]
        if type(value) is not int or not 0 < value <= limit:
            raise ValueError(f"invalid codex.publisher.{key}: use a whole number from 1 to {limit}")
    lease = result.get("lease_seconds")
    if lease is not None and (type(lease) is not int or not 3 <= lease <= 86_400):
        raise ValueError("invalid codex.publisher.lease_seconds: use a whole number from 3 to 86400")
    if not isinstance(result["remote_flag"], str) or not re.fullmatch(
        r"--?[A-Za-z][A-Za-z0-9-]*", result["remote_flag"]
    ):
        raise ValueError("invalid codex.publisher.remote_flag: use one option name, such as --remote")
    return result


def read_codex_sandbox_roots(config: dict) -> list[Path] | None:
    """Read the opt-in list of extra paths for a workspace-write Codex launch."""
    codex = config.get("codex", {})
    if not isinstance(codex, dict):
        raise ValueError("codex must be a table")
    section = codex.get("sandbox", {})
    if not isinstance(section, dict):
        raise ValueError("codex.sandbox must be a table")
    entries = section.get("writable_roots")
    if entries is None:
        return None
    if not isinstance(entries, list) or not all(isinstance(path, str) and path.strip() for path in entries):
        raise ValueError("codex.sandbox.writable_roots must be a list of paths")
    roots = [Path(path).expanduser() for path in entries]
    if any(not path.is_absolute() for path in roots):
        raise ValueError("codex.sandbox.writable_roots requires absolute or home-relative paths")
    return roots


def read_relaunch_config(config: dict) -> dict:
    """Validate a fresh relaunch section; an invalid setting never enables the resolver."""
    section = config.get("relaunch", {})
    if not isinstance(section, dict):
        raise ValueError("relaunch must be a table")
    result = RELAUNCH_DEFAULTS | section
    if not isinstance(result["background_session_resolver"], str):
        raise ValueError("invalid relaunch.background_session_resolver")
    timeout = result["background_session_resolver_timeout_seconds"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid relaunch.background_session_resolver_timeout_seconds")
    hold = result["background_hold_timeout_seconds"]
    if isinstance(hold, bool) or not isinstance(hold, (int, float)) or not math.isfinite(hold) or hold <= 0:
        raise ValueError("invalid relaunch.background_hold_timeout_seconds")
    attempts = result["background_hold_max_attempts"]
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts <= 0:
        raise ValueError("invalid relaunch.background_hold_max_attempts")
    copy_window = result["background_exit_copy_window_seconds"]
    if (
        isinstance(copy_window, bool)
        or not isinstance(copy_window, (int, float))
        or not math.isfinite(copy_window)
        or copy_window <= 0
    ):
        raise ValueError("invalid relaunch.background_exit_copy_window_seconds")
    host = result["host_refresh_timeout_seconds"]
    if isinstance(host, bool) or not isinstance(host, (int, float)) or not math.isfinite(host) or host <= 0:
        raise ValueError("invalid relaunch.host_refresh_timeout_seconds")
    if not isinstance(result["background_hold_log"], str):
        raise ValueError("invalid relaunch.background_hold_log")
    return result


DEFAULT_CONFIG = """## ai-cli-utils configuration

[launch]
## Refresh these Claude Code plugins before every start, including automatic restarts.
## Each command has a 10-second timeout; failures warn and never prevent launch.
## Example: ["example-plugin@example-marketplace"]. Empty refreshes nothing.
# refresh_plugins = []
allow_elevated = false

[claude]
## A file appended to Claude Code's system prompt on every launch, passed as
## `--append-system-prompt-file <path>`. Read on every launch. A path that does not exist
## is skipped (with one warning when this key is set here). "" or false turns it off; an
## --append-system-prompt-file or --append-system-prompt given on the command line wins.
# append_system_prompt_file = "~/.claude/system-prompt-append.md"

[extensions]
## Commands run once by every `ai c` launch, before the session starts, on the machine
## that hosts the session. Read on every launch. Nothing listed: nothing runs.
## Guide: docs/guides/launch-extensions.md.
## on_error: what a failing extension does (a missing path or command, a non-zero exit,
## a timeout). "fail" prints and logs an error and refuses the launch; "warn" prints and
## logs a warning and the launch continues. Each extension may override it.
# on_error = "fail"
## Seconds each extension may run. One that starts something long-lived detaches it and
## returns; the launcher stops one that is still running at the timeout.
# timeout_seconds = 30
## One table per extension, run in the order listed. path: the directory the command runs
## in, absolute or relative to [project] projects_dir. command: the argument list, run
## without a shell; a relative first element with a directory part (bin/start) resolves
## inside path, a bare name (python3) is looked up on PATH.
# [extensions.run.heartbeat]
# path = "myextensions"
# command = ["python3", "scripts/heartbeat.py", "--file", "heartbeat.txt"]
# on_error = "warn"
# timeout_seconds = 10

[restart_session]
## Safe restart defaults, read on every call. External commands belong in
## restart-session.d/*.toml beside this file.
# context_threshold_pct = 20
# compaction_fresh_turns = 1
# context_window_tokens = 0
# settle_seconds = 60
# min_uptime_seconds = 1800
# cooldown_seconds = 3600
# term_grace_seconds = 20
# relaunch_timeout_seconds = 180
# request_lifetime_floor_seconds = 1
# mechanism = "kill"
# pre_step = true
# compaction_wait_seconds = 1800
# auto = false
# auto_interval_seconds = 600
require_remote_control = true

[naming]
## Which session-name conventions `ai` accepts, read on every launch. During a cutover
## both work. Modes (alias_convention, legacy_convention):
##   both:        true,  "full" (default)
##   alias only:  true,  "off"
##   legacy only: false, "full"
##   neither:     false, "off" (refuses new launches)
## false + "reach" is invalid: reaching old slots alone cannot name a new session.
## alias_convention: the {repo-alias}-{host-alias}-{slug?}-{N} form.
## legacy_convention: the old {repo-alias}-{N} form, including a bare `ai c N`:
##   "off"   never reached or created
##   "reach" an existing old-named slot is still reached, nothing new is named that way
##   "full"  also reached, and a launch with no host alias (or alias_convention = false)
##           names the session the old way instead of refusing
## auto_migrate: on an interactive `ai c N`, move a stopped old-form slot to the
## alias form before launching it. Automatic restart and non-interactive launches
## never migrate a slot.
# alias_convention = true
# legacy_convention = "full"
# auto_migrate = true

[migrate_session]
## After `ai migrate-session` finishes, it looks for references to the old name left behind.
## Read on every migration. references_command runs once per finished migration, as
## `<argv> --old OLD --new NEW` in the migrated repository; it may rewrite references, and
## prints `migrate-reference-left: <where>` for each it could not. A non-zero exit or any
## such line makes the run report "finished with leftovers" and exit 1. Unset, the step is
## skipped. The built-in scan of the repository's tracked files always runs and never
## rewrites; a hit whose path matches a references_allow glob (a rename map, a naming
## example) is not a leftover. The default allows .beads/**, where the migration's own
## re-key comments name the old session.
# references_command = ["python3", "~/bin/sweep_references.py"]
# references_allow = [".beads/**", "docs/renames.md"]

[relaunch]
## When a Claude Code session exits with "Move to background and exit", the
## conversation keeps running as a background session. On relaunch, ai attaches to
## it instead of opening a second copy, but only after `claude agents --json` shows
## the session live. Read on every relaunch.
## Optional: a command that names the background session id. It is run as
## `<command> --session <ai session name> --pane-capture <file>`, where the file
## holds the pane text (scrollback included). Exit 0 with exactly one 8-character
## id on stdout is an answer; anything else is no answer. Exit 3 is the command
## saying nothing is pending for this session, which is recorded in the launch log,
## not shown; any other non-zero exit, a timeout, a command that cannot run or one
## that prints something other than one id is a warning, quoting its last stderr
## line, and reaches the launch log too. The id is only a hint: it is attached only if
## `claude agents --json` lists it as a live background session. Unset (the default) skips the command; ai then attaches only when exactly
## one live background session has this session's name and directory.
# background_session_resolver = "/path/to/resolver-command"
# background_session_resolver_timeout_seconds = 10
## Seconds a relaunch holds instead of resuming beside a live background copy (a busy
## copy, several matches, an unreadable agents list) before it parks and says why.
# background_hold_timeout_seconds = 300
## Maximum resolver attempts before the same hold parks. With the five-second retry
## interval, the default normally parks within one minute even if the clock stalls.
# background_hold_max_attempts = 12
## Seconds before relaunch resolution in which an idle row with a pid can be recognized
## as the copy created by the exiting client. Older matching rows remain ambiguous.
# background_exit_copy_window_seconds = 30
## Seconds allowed for each fresh AI_HOST lookup (login shell, then tmux).
## Read at every agent launch; unavailable values leave the inherited host in place.
# host_refresh_timeout_seconds = 5
## Where a parked relaunch appends its one-line record (default: relaunch-hold.log in the
## launcher's state directory).
# background_hold_log = "/path/to/log"

[codex.publisher]

[codex.sandbox]
## Extra writable paths for sandboxed Codex sessions, read on every launch.
## Use absolute paths or paths starting with ~/. The session checkout is added
## automatically. List each tool's state directory and each existing shared lock
## file that needs writes. Configuring this list also disables implicit temp roots.
# writable_roots = ["~/mytools/state", "~/myproject/.git/tool.lock"]

[agy]
# command = "agy"
# confined = false  (true, or `ai g -K`: run Linux interactive sessions through launcher, not agy directly)
# launcher = "agy-run"

[pi]
## Provider and optional model passed to `pi` on launch. Newer pi releases require
## `--model <pattern>` whenever `--provider <name>` is supplied; when `model` is
## unset on those releases, `--provider` is omitted so pi uses its own configured
## default. Run `pi auth check --provider <name>` to verify provider readiness.
# provider = "openai-codex"
# model = ""

[project_prefixes]
## Task-prefix overrides, keyed by project directory name. Consulted before the
## project registry and before the default 3-character truncation. Use these when
## two repositories would otherwise collapse to the same prefix (for example
## "myapp-frontend" and "myapp-backend" both truncate to "mya").
# myapp-frontend = "mfe"
# myapp-backend = "mbe"

[project_registry]
## Repository-root → task-prefix registry. Add entries with `ai register`;
## do not derive prefixes from directory names. Example:
## "/home/user/projects/myproject" = { prefix = "MYPROJECT", type = "tool" }

[behavior]
## Enable system notifications on task completion
notify_on_exit = true

[notifications]
os_fallback = true
url_schemes = ["https", "http", "file", "vscode"]
## Command that posts the desktop notification instead of the native banner or Windows toast.
## It runs with the title and body appended; "{feature}" in any element becomes the caller's
## feature class ("general" unless the caller names one), and a leading "~" in the program is
## expanded. A command that cannot be found posts nothing and is reported. Empty uses the
## native banner or toast.
# command = ["my-notifier", "--feature", "{feature}"]

[notifications.windows]
app_id = ""

[quota]
## State file the statusline writes from Claude Code's rate_limits payload; `ai quota publish`
## reads it on every call. A window counts as current while its newest reading is at most
## max_age_seconds old and its reset time has not passed.
# state_file = "~/.claude/state/quota.json"
## State file written by `ai quota render-statusline` from Antigravity's statusLine quota payload.
## Defaults to $XDG_STATE_HOME/ai-cli-utils/agy-quota.json (e.g. ~/.local/state/ai-cli-utils/agy-quota.json).
# agy_state_file = "~/.local/state/ai-cli-utils/agy-quota.json"
# max_age_seconds = 1800
## Fallback weekly reset anchor, used until a reading carries its own reset time.
# reset_anchor_utc = "2026-04-04T06:00:00Z"

[worktree]
## Enable automatic git worktree isolation for new sessions
enabled = true
published_branch_sync = "report"
## Prefix of the git-config markers your worktree tooling writes on a session's branches
## (branch.<branch>.<prefix>-session-home, branch.<branch>.<prefix>-agent-worktree) and of
## its <prefix>-provenance.json file, and of the .<prefix>-checkout record a venv kept in a
## shared store (.venv links into it) carries to name its checkout. `ai migrate-session`
## rewrites them; unset, it leaves no such markers to rewrite.
# marker_prefix = "myenv"
## Each new session worktree of a uv-locked project gets its own .venv from `uv sync --frozen`
## run inside it, so one session's sync never rewrites another's imports. "link" shares the
## main checkout's .venv instead (every session then changes one environment).
# venv = "private"
## Seconds that first `uv sync` may take before the launch stops and says so.
# venv_sync_timeout_seconds = 900

[copier]
pr_push_timeout_seconds = 900

[direnv]
## Preflight direnv on session launch: when a .envrc applies but direnv is not
## usable, try one unattended install (scoop/winget/choco, brew, or the system
## package manager when running as root) and otherwise print per-OS remediation.
## A launch is never blocked by this -- direnv only supplies the project
## environment, so its absence degrades a session rather than ending it.
## Before every agent start (launch and restart alike) the .envrc of a session
## worktree is approved when its content matches the repository root's copy or
## the one on origin/HEAD; one that cannot be approved stops the start and names
## the `direnv allow` command to run after reviewing it.
##
## Set false to skip the preflight and the approval entirely on this machine.
## Equivalent one-offs: AI_CLI_SKIP_DIRENV=1 in the environment, or -D/--no-direnv
## on the launch.
## Note direnv always evaluates .envrc in a bash sub-process, so a Windows host
## additionally needs bash on PATH (Git for Windows supplies one).
# enabled = true

[worktree_upstream]
## Integration branch for session worktrees, keyed by repository directory name.
## A new worktree is based on, and tracks, this branch instead of "main". Set it
## for any repository whose routine work does not land on main directly -- for
## example a shared repository on a pull-request workflow, where main is the
## branch nobody pushes to. When a repository is absent from this table, the
## branch its own checkout is on is used, and "main" only when that is main.
# myproject = "workspace"

[session]
## Limits launch-time auxiliary-state housekeeping only; it never ends a tmux
## session. `ai c` keeps the independent stale-session reaper running.
stale_session_timeout = 15
## Wrap sessions in tmux? Default true. Set false to make bare mode the default
## (equivalent to always passing -b/--bare). tmux is a C binary and cannot be
## installed by pip/uv, so machines without it should set this false.
## Trade-off: without tmux you lose detach/reattach (`ai ls`, `ai attach`),
## sessions surviving a dropped SSH connection, and remote access from another
## device. If you only run sessions in a local terminal, false is fine.
# use_tmux = true
## Allow a harness-owned pty to carry the auto-compact prompt injection on the bare
## paths? Default true. A session's submission transport is fixed by the terminal
## that owns it and cannot be added later, so `ai c` requires EITHER tmux or a pty
## and refuses at launch when it can get neither. Setting this false makes tmux the
## only accepted transport: every bare launch is then refused rather than started
## without a way to compact. The pty carries the submission only -- your own
## terminal stays the terminal, and the pty path gives you no detach/reattach and no
## scrollback (install tmux for those).
# use_pty = true
## Restart Claude Code when it exits inside a tmux session? Default true; missing also
## means true. false lets the session end at the agent's next exit. The supervisor reads
## this from this file at every exit, so a change applies at the next exit, no relaunch.
# auto_restart = true
## After a clean exit (/exit, Ctrl+D, or Claude Code's own double Ctrl+C, which all return
## 0), wait this many whole seconds before restarting; one Ctrl+C in that window ends the
## session instead (so does `ai exit-session`). 0 restarts at once. Default 3. Read at
## every clean exit, so a change applies at the next one.
# restart_stop_window_seconds = 3
## Seconds an `ai c` launch waits while another launch of the same session is between
## its worktree sync and its tmux handoff. It then reattaches to the session that launch
## started, or, if the wait runs out, refuses and names the other launch's pid. Default 120.
# launch_lock_timeout_seconds = 120

[resume_restore]
## A command run before every Claude Code resume (`ai c`, its automatic restarts and the
## bare launch), for a deployment that archives idle transcripts, for example as
## <session-id>.jsonl.zst. Point it at your own restore tool. "{session_id}" in any
## argument is replaced by the session's id. It runs without a shell: when no live
## transcript is the one to resume, once for each archived <session-id>.jsonl.zst in the
## session's project directory before choosing again; then for the session being resumed. Exit 0: the resume goes ahead.
## Any other exit, or a timeout: the resume stops and its output and exit status are
## printed. Read on every resume. Unset: nothing runs. Guide: docs/guides/resume-restore.md.
# command = ["restore-transcript", "--session-id", "{session_id}"]
## Seconds the command may run before it is stopped and the resume refused. Default 300.
# timeout_seconds = 300

[session_register]
## A command run after launch confirmation by Codex (`ai cx`) and headless
## Antigravity for deployments with a registry of live agent sessions.
## The hook runs inside the client. Confined Antigravity sessions register through their
## host bridge after confirmation. A resumed Antigravity session confirms on its
## first user turn.
## "{client}" in any argument is replaced by the client name. The command runs without
## a shell, and its output is captured. A failure or timeout prints one warning line
## and the session starts unregistered. Unset: nothing runs.
# command = ["register-session", "--client", "{client}"]
## Seconds the command may run before it is stopped. Default 15.
# timeout_seconds = 15

[stale_ref_lock]
## A command that proves a stale git ref lock may be deleted, and deletes it. Before a launch
## syncs its worktree, every ref lock at least an hour old in the worktree's git dirs
## (packed-refs.lock, refs/**/*.lock) is appended to the command as an argument. A git killed
## inside its ref update leaves such a lock, and every later fetch fails on it. The command
## runs without a shell; its output is reported on one warning line and the sync goes on.
## Unset: the locks stay and the warning names them.
# command = ["prove-stale-lock", "rm"]
## Seconds the command may run before it is stopped. Default 180.
# timeout_seconds = 180

[tmux]
## The multiplexer executable every tmux call runs: the launch, attach, ls and every
## query. Read on every call. Unset or empty: `tmux`, found on PATH. Set it where more
## than one build answers to `tmux` (on Windows psmux installs tmux.exe, pmux.exe and
## psmux.exe, and an MSYS2 tmux may also be on PATH), so every shell on this machine
## runs the same one. A bare name is looked up on PATH; a path is used as given. A
## binary that does not exist is refused by name, never replaced by the tmux on PATH.
# binary = "C:/Users/user/AppData/Local/Microsoft/WinGet/Links/psmux.exe"
## One machine's value, by its [machine] host_id, overriding the one above on that
## machine. Useful when one config.toml is shared between machines.
#[tmux.hosts.my-laptop]
# binary = "/opt/homebrew/bin/tmux"

[session_names]
## Every key here ships commented out. Unset, a key comes from the shared name
## registry's policy file: its [hosts.<host id>] table, then its [defaults]. A key
## set here overrides that policy on this machine.
## Name each new session with a short human first name in place of an index:
## {repo-alias}-{host-alias}-[{label}-]{name}, for example myproject-box-ada.
## A name is unique on every machine that shares a name registry. Set false and a new
## session is refused, never given an index; an existing index session still reattaches.
## -S/--session-names overrides false for one launch. Built-in default: true.
# enabled = true
## With a label (`ai c review`): "keep" names the session myproject-box-review-ada,
## "drop" names it myproject-box-review. -w/--with-name and -u/--no-name override it.
# name_with_label = "keep"
## Name length limits, used only where no shared name registry exists. A shared
## registry's limits apply to every machine that uses it, and these then have no effect.
# min_name_length = 3
# max_name_length = 4
## Session names skipped by automatic launch pickers (ai c, ai cx, ai p, ai g),
## even when no live session currently holds them. Read on every call and matched
## case-insensitively; explicit -N/--name still allows launching one directly.
# reserved = ["ada", "max"]
## Seconds one push of a shared name registry may take before the registry counts as
## unreachable, read on every push. Separate from the registry's publish timeout. A
## fetch's budget and retries are the [retry.registry_fetch] policy (README, Retries).
# registry_push_timeout_seconds = 60
## Seconds a host's first clone of a shared Dolt registry may take; 60 by default,
## 300 on Windows.
# registry_clone_timeout_seconds = 60

[session_restart]
relaunch = "if_running"
reattach = "if_running"
if_running_after = ["machine_reboot", "terminal_quit_or_crash"]

[session_relaunch]
on_boot = false
causes = ["host_reboot", "terminal_quit_or_crash"]
network_wait_seconds = 120
network_probe = "api.anthropic.com:443"
boot_after_units = []
## Automatic startup defaults to false for antigravity and true for claude, codex, and pi.
# on_boot_by_family.antigravity = true

[session_relaunch.exit_persistence]
## Bounds for final-exit persistence, captured before loading the project environment.
deadline_seconds = 30.0
command_timeout_seconds = 10.0
backoff_seconds = 0.25
max_backoff_seconds = 2.0

[session_relaunch.publish]
repo = ""
remote = "origin"
ref_prefix = "refs/heads/fleet-sessions/"
debounce_seconds = 60
host = ""

[session_registry]
## Hours a session row stays in `ai sessions list` once its session is proved gone
## (no tmux session and no agent process; for a remote row, the host's tmux has no
## such session). A row from an earlier boot counts from this boot's start. Read on
## every call; 0 keeps every row.
# stale_row_retention_hours = 72

[sessions_list]
## How `ai sessions` and `ai sessions list` choose, group and order their rows. Read on
## every call; a flag on the command overrides each one. Reference:
## docs/reference/sessions-list-defaults.toml.
## Grouping keys, outer to inner (-g/--group-by): string or list of "activity", "host", "status", "relaunch", "client", "repo", or "none".
group_by = ["activity", "host"]
## Sort keys, first key first: "activity", "host", "client", "status", "repo", "name",
## "changed" (newest first), "relaunch" and "cause" (optional ":asc" or ":desc", -s/--sort-by).
sort_by = ["host", "client", "status", "repo", "name"]
## Request "host", "group" or "fleet". The [machine] profile limits the effective scope.
scope = "group"
## Fallback member ID or SSH alias when [machine] session_group_members is unset.
## Empty uses the default remote machine, when configured.
group_host = ""
## Displayed columns, in display order (-C/--columns): "host", "client", "repo",
## "name", "status", "cause", "changed" and "relaunch".
columns = ["host", "client", "repo", "name", "status", "cause", "changed", "relaunch"]
## An SQL WHERE body that rows must match; empty keeps every row, active and inactive.
## "status = 'active'" lists running sessions only; -F/--sql-filter replaces it and -a/--all drops it.
filter = ""

[sessions_list.status_groups]
## Ordered status-to-section mapping used by the "activity" group/sort key.
active = ["running", "relaunched"]
inactive = ["stale", "exited", "stopped", "unknown"]

[stale_session_reaper]
## The independently supervised reaper evaluates candidates in observe mode by
## default. `ai c` starts its Circus watcher when needed. On native Windows,
## where tmux is unavailable, startup is a no-op.
## Set mode = "reap" only after reviewing observe-mode logs.
mode = "observe"
## A heartbeat must be older than this same-boot monotonic interval before it can
## corroborate an ended pane-leader snapshot.
stale_after_seconds = 600

[remote]
## Default alias for remote AI sessions. Each machine lives under
## [remote.machines.<alias>]. `ai c -R` uses this machine; pass
## `ai c -R -m <alias>` to choose another configured machine for one launch.
# default = "server"

#[remote.machines.server]
## Remote server for AI sessions
# host = "1.2.3.4"
## Publication host ID when the SSH alias and the snapshot ref use different names.
# host_id = "host-b"
# user = "ubuntu"
# port = 22
# identity_file = ""
# transport = "mosh"     # "ssh" or "mosh"
# project = "my-project" # default project (directory name under ~/projects/)
## Optional VS Code Remote-SSH/SSH config alias for iTerm2 Cmd-click routing.
# vscode_authority = "server"
## VPN poll interval in seconds for the watch-vpn daemon (default: 3)
# vpn_poll_interval = 3
## SSH keepalive for the interactive session. An established session sends
## nothing while you read rather than type, and an idle flow is what gets reaped -- by a
## managed SSH channel's idle timeout (20 minutes by default), or by a NAT or corporate
## firewall on a shorter one, which shows up as `Shared connection to <host> closed.` The
## probes both detect a dead peer and, being real traffic, stop the flow counting as idle.
## Lower the interval on a network that disconnects sooner than the default survives.
# server_alive_interval = 30
## How many unanswered probes before ssh gives up (default: 3, so 3 x interval).
# server_alive_count_max = 3
## Reattach after a dropped link. The remote session runs under tmux, so a
## dropped connection leaves it detached and intact -- reattaching loses nothing. Bounded so
## a host that is genuinely gone produces a few attempts rather than an infinite loop.
## Applies to the `transport = "ssh"` path; mosh already survives a drop by design.
# reconnect_attempts = 10
## Seconds before the first reattach; doubles per attempt, capped at 30s.
# reconnect_backoff = 2
## A connection that stayed up this many seconds was working, so the drop that ends it starts
## a fresh attempt budget: the budget bounds one outage, not the life of the session.
# reconnect_stable_seconds = 300
## A failed attempt whose ssh/ProxyCommand stderr names an expired or rejected credential
## does not spend reconnect_attempts: re-authenticate and it reattaches by itself. It keeps
## retrying (30s backoff, doubling to 15 minutes) for up to this many seconds of continuous
## credential failure, which should outlast your credential's own lifetime.
# reconnect_auth_wait_seconds = 14400
## Case-insensitive regexes that mark stderr as a credential fault. Replaces the built-in
## list (expired tokens, failed SSO refresh, "Permission denied (") when set.
# reconnect_auth_patterns = ["token (has |is )?expired", "permission denied \\("]
## A failed attempt whose stderr says this machine's network is down (no route, no name
## resolution, a connect timeout) does not spend reconnect_attempts either: after a laptop
## wakes, wifi or VPN can take longer to return than the whole attempt budget lasts. It
## retries (5s backoff, doubling to 60s) for up to this many seconds of continuous network
## failure, then gives up with a message naming the network.
# reconnect_network_wait_seconds = 14400
## Case-insensitive regexes that mark stderr as a network-down fault. Replaces the built-in
## list ("Network is unreachable", "No route to host", "Could not resolve hostname", connect
## timeouts and similar) when set. Credential patterns are checked first.
# reconnect_network_patterns = ["network is unreachable", "no route to host"]
## A failed attempt whose ssh child was killed by a signal on this machine (exit -9 is
## SIGKILL), or whose handshake timed out during banner exchange, is this machine killing
## or starving its own ssh, as under a load far past its core count. It does not spend
## reconnect_attempts: it retries (5s backoff, doubling to 60s, jittered) for up to this
## many seconds of continuous local failure, naming the signal and the load, then gives up.
# reconnect_local_wait_seconds = 14400
## Case-insensitive regexes that mark stderr as a local fault. Replaces the built-in list
## ("timed out during banner exchange") when set. Checked before the credential and network
## patterns; a signal exit always counts.
# reconnect_local_patterns = ["timed out during banner exchange"]

[sync]
## Remote host for cc sync (SSH user@host format). Derived from the default remote machine if not set.
# remote_host = "user@host"
# staging_dir = "~/.claude-sync-staging"
# remote_url = "ssh://user@host/home/user/.claude-sync-staging.git"
##
## Start the sync watcher automatically when a session launches. Default true.
## Set false on a machine that does not participate in session sync at all: the
## launch then starts no watcher, while `ai sync push`, `pull` and `watch` remain
## available by hand. Sync moves CC session data between machines, so a single-machine
## setup has nothing for it to do.
# auto_watch = false

[project]
## Name of the main project directory
# main_project = "myproject"
## Base directory for all projects (default: ~/projects)
# projects_dir = "~/projects"
## Path to a persistent, version-controlled project registry shared by every
## machine. Prefix resolution prefers it over the main-project registry and over
## [project_registry] below, and it is read wherever you happen to be -- the
## repository holding it does not have to be the working directory. Use the same
## [[projects]] schema as the main-project registry:
##     [[projects]]
##     name = "myproject"
##     task_prefix = "MYPROJECT"
# fleet_registry = "~/projects/myconfig-repo/config.toml"
## The sibling repository under projects_dir that supplies your environment's shared
## tooling: its config/machine-host-aliases.toml is the authoritative host-alias registry,
## and its scripts/dolt_server.py is run when present.
## Unset: those are looked for only in the current repository, and every sibling's alias
## registry is read with equal weight.
# environment_repo = "myenv"

[firstmate]
## Settings for `ai c -F` / `-F/--firstmate`. A chief launch that needs one of these and finds
## it unset refuses and names it; nothing here has a built-in default.
## The repository every chief launches into, whatever repository you run the command from.
# project = "myenv"
## The session-name segment that marks a chief: `ai c chief`, `ai c chief-ada`.
# session_name = "chief"
retired_session_names = []
## The registry records the chief as <instance_key_prefix>/<machine-key>.
# instance_key_prefix = "example-chief"
## Directory holding one chief home per machine key; relative to $XDG_STATE_HOME unless
## absolute or starting with ~. -H/--fm-home names a home directly instead.
# homes_dir = "myenv/firstmate"

[messaging]
## auto: the local SQLite bus on Windows, NATS at nats_servers elsewhere; "nats" or "local"
## picks one. Read on every call. A Windows machine with a NATS server sets "nats".
backend = "auto"
nats_servers = ["nats://localhost:4222"]
## Machine ids (see [machine] host_id) that open an SSH tunnel to the remote machine when the
## local NATS port is unreachable; read on every connect, empty opens none. Never on Windows:
## forward the port yourself (ssh -NL 4222:localhost:4222) and set backend = "nats".
# tunnel_hosts = ["my-workstation"]
## Local port of the NATS SSH tunnel, started on demand when set; unset starts none.
# tunnel_port = 4223

[messaging.local]
retention_days = 7
max_events = 100000
poll_seconds = 2.0

[machine]
## Identifier for this machine, written once and never re-detected: from AI_HOST, then the
## marker_file below; set manually to override. Never the hostname: an unidentified machine
## is "unknown" and nothing is written. Former ids and session aliases resolve to the
## full machine name (README "Machine identity").
## Example values: "laptop", "build-server"
# host_id = ""
## A file your provisioning writes holding this machine's host id, read when AI_HOST is
## unset (a git hook, a cron job or an agent shell often has no login profile). Unset: no
## marker is read.
# marker_file = "/etc/myenv/machine"
## OS type for this machine. Auto-detected from sys.platform on first run.
## Values: "windows", "macos", "linux"
# os_type = ""
## "personal" permits group listing by default. "work", "client", and unset are host only.
# profile_class = "personal"
## Personal profiles can restrict listing to "host" or explicitly permit "fleet".
# sessions_list_scope = "group"
## Set the same publication host IDs on each machine in the host group, including
## machines with no outbound SSH target. A configured SSH alias can use host_id above.
# session_group_members = ["host-a", "host-b"]

[sidecar]
## Start the optional wake sidecar during a local session launch.
enabled = false
## Use "machine", "session" (a detached tmux watcher per session), or "both".
mode = "machine"
## Declare that the operating system starts the sidecar instead of the launcher.
boot = false
## The sidecar runs through the agent-wake command on PATH (`agent-wake service`). Once agent-wake is
## installed, its own service configuration is authoritative; these values only decide whether a
## missing agent-wake is reported.

[update]
## Additional venv paths to install ai-cli-utils into after 'ai update'
## Useful if you have tools or virtual environments that depend on ai-cli-utils
# extra_venvs = ["/home/user/projects/mytool/.venv"]

[cdp]
## Chrome/Chromium binary path for CDP debug server (auto-detected if not set)
# binary_path = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
## Ordered fallback list instead of one pin: the first path that exists is used (ignored when binary_path is set).
# binary_paths = ["/usr/bin/google-chrome", "~/.local/share/chrome-for-testing/chrome/linux-152.0.7977.64/chrome-linux64/chrome"]
## Persistent Chrome profile directory for CDP sessions (default below)
# profile_dir = "~/.local/share/ai-cli-utils/chrome-profiles/automation"
## Port `ai cdp start` opens when -p/--port is not given.
# port = 9222
# wm_class = "cdp-chrome"  # Linux window class and Wayland app ID
## On Linux, refuse to start Chrome on a profile that has cookies when the secret service is unreachable or locked.
# keyring_preflight = true
## Pass --restore-last-session so session-only cookies survive a restart.
# restore_session = true
## Pass --password-store=<value> to Chrome (for example gnome-libsecret); unset leaves Chrome to choose.
# password_store = "gnome-libsecret"

[workspace]
## VS Code .code-workspace file paths for 'ai ws pull'
## local_path is the default; --remote uses remote_path; --workspace PATH overrides both
# local_path = "~/projects/myorg/local.code-workspace"
# remote_path = "~/projects/myorg/remote.code-workspace"

[usage_api]
## REST API base URL and key for pushing CC usage events.
## Obtain from your usage-tracking backend instance.
## This section was renamed; if your own config.toml has a filled-in predecessor
## section for it, see the CHANGELOG [Unreleased] entry for the old header name.
# api_url = "https://usage.example.com"
# api_key = "ua-api-..."

[dolt_server]
## Explicit path to scripts/dolt_server.py, the optional local Dolt sql-server
## supervisor run before each session launch (ai c/g/p/cx). Only needed when it is
## not in the [project] environment_repo checkout under projects_dir (default
## ~/projects) -- otherwise it is found there automatically.
## Read fresh on every launch, so editing this takes effect immediately: no CC
## session or agent needs to restart, unlike an environment-variable override.
# script_path = "~/projects/myenv/scripts/dolt_server.py"

[copier_update]
## Name of the repository under projects_dir that holds the canonical readme-sync
## configuration (config/canonical-readme-sync.toml). 'ai copier-update' skips the
## template files that configuration mirrors from that repository. The shipped default
## is read from the package's copier-update.toml; set this to override it for one machine.
# canonical_source_repo = "my-source-repo"
"""


def get_sidecar_config(config: dict) -> dict[str, bool | str]:
    """Return validated local sidecar settings, disabled on any malformed value."""
    defaults: dict[str, bool | str] = {"enabled": False, "mode": "machine", "boot": False}
    sidecar = config.get("sidecar")
    if sidecar is None:
        return defaults
    if not isinstance(sidecar, dict):
        _out.warning(Tag.CONFIG, "load", "sidecar must be a table; sidecar.enabled was disabled")
        return defaults

    validators = {
        "enabled": lambda value: type(value) is bool,
        "mode": lambda value: isinstance(value, str) and value in {"machine", "session", "both"},
        "boot": lambda value: type(value) is bool,
    }
    for key, validator in validators.items():
        if key in sidecar and not validator(sidecar[key]):
            _out.warning(Tag.CONFIG, "load", f"sidecar.{key} has an invalid value; sidecar.enabled was disabled")
            return defaults
    return {key: sidecar.get(key, value) for key, value in defaults.items()}


def load_config(*, read_only: bool = False, validate_legacy_relaunch: bool = True):
    read_only = read_only or _INSPECTION_ONLY.get()
    # Inspection commands must not initialise a profile or change permissions.
    config_path = Path(config_file_text()) if read_only else get_xdg_config_home() / "config.toml"

    try:
        if not read_only:
            _secure_config_file(config_path)
        with config_path.open("rb") as f:
            cfg = tomllib.load(f)
    except Exception as e:
        if read_only and isinstance(e, FileNotFoundError):
            cfg = {}
        else:
            _out.warning(Tag.CONFIG, "load", f"Failed to load config from {config_path}: {e}")
            return {}

    if not read_only and drop_seeded_session_names(config_path):
        try:
            with config_path.open("rb") as f:
                cfg = tomllib.load(f)
        except Exception as e:
            _out.warning(Tag.CONFIG, "load", f"Failed to load config from {config_path}: {e}")
            return {}

    if read_only:
        machine = cfg.setdefault("machine", {})
        missing = [key for key in ("host_id", "os_type") if not machine.get(key)]
        if missing:
            profile = detect_machine_profile(cfg)
            machine.update({key: profile[key] for key in missing})
            if "host_id" in missing:
                machine[_DETECTED_SOURCE_KEY] = profile["host_id_source"]
    elif ensure_machine_profile_registered(config_path, cfg):
        with contextlib.suppress(Exception):
            with config_path.open("rb") as f:
                cfg = tomllib.load(f)
    machine = cfg.get("machine")
    if isinstance(machine, dict) and isinstance(machine.get("host_id"), str) and machine["host_id"].strip():
        source = machine.get(_DETECTED_SOURCE_KEY) or HOST_ID_SOURCE_CONFIG
        machine["host_id"] = _current_host_id(machine["host_id"].strip(), source, cfg)

    cfg["sidecar"] = get_sidecar_config(cfg)
    if validate_legacy_relaunch:
        causes = cfg.get("session_relaunch", {}).get("causes", ["host_reboot", "terminal_quit_or_crash"])
        relaunchable = {"host_reboot", "terminal_quit_or_crash", "maintenance_wind_down"}
        if not isinstance(causes, list) or any(c not in relaunchable for c in causes):
            raise ValueError(
                "session_relaunch.causes permits only host_reboot, terminal_quit_or_crash and maintenance_wind_down"
            )

    return cfg


def get_remote_machine(config: dict, alias: str = "") -> dict:
    """Return a named remote machine, or the configured default.

    Legacy flat ``[remote]`` configuration remains a single implicit default
    machine. New configurations use ``[remote.machines.<alias>]`` (with optional
    ``aliases``) and auto-discover concrete ``Host`` entries from ``~/.ssh/config``.
    """
    return _remote_machines.get_remote_machine(config, alias)


def resolve_remote_machine_alias(config: dict, alias: str = "") -> str:
    """Return the canonical machine name a launch with *alias* selects.

    Returns "" for a legacy flat ``[remote]`` table, which has no alias. Raises
    :class:`RemoteMachineError` exactly when :func:`get_remote_machine` would.
    """
    return _remote_machines.resolve_remote_machine_alias(config, alias)


# --- Prefix registry ---


class ProjectPrefixError(ValueError):
    """Raised when a repository has no unambiguous registered task prefix."""


def _config_path() -> Path:
    return get_xdg_config_home() / "config.toml"


def _strip_worktree_segments(resolved: Path) -> Path | None:
    """Return the owning repository root when ``resolved`` sits inside a worktree.

    Two worktree layouts are in play and both must resolve to the repository that
    owns them.  ``<root>/.worktrees/<name>`` is the one this package creates, and
    ``<root>/.claude/worktrees/<name>`` is the one the agent tooling creates.  A
    worktree's ``.git`` is a *file* rather than a directory, so the ancestor walk
    below stops at the worktree itself and would otherwise treat it as a distinct
    repository -- which is how per-worktree paths accumulated in the registry.
    """
    parts = resolved.parts
    if WORKTREE_DIR in parts:
        return Path(*parts[: parts.index(WORKTREE_DIR)])
    for index in range(len(parts) - 1):
        if parts[index] == ".claude" and parts[index + 1] == "worktrees":
            return Path(*parts[:index])
    return None


def _has_valid_git_marker(path: Path) -> bool:
    """Return whether ``path`` has the marker shape of a Git checkout.

    A normal checkout has a ``.git`` directory containing ``HEAD``; a linked
    worktree has a ``.git`` file beginning with ``gitdir:``. Merely finding an
    entry named ``.git`` is insufficient because shared temp roots and sandbox
    mounts may expose an empty placeholder with that name.
    """
    marker = path / ".git"
    if marker.is_dir():
        return (marker / "HEAD").is_file()
    if not marker.is_file():
        return False
    try:
        return marker.read_text(encoding="utf-8").lstrip().lower().startswith("gitdir:")
    except (OSError, UnicodeError):
        return False


def _linked_worktree_owner(checkout: Path) -> Path | None:
    """Return the main checkout a linked worktree belongs to, read from its ``gitdir`` and ``commondir``.

    A worktree made outside the repository, such as a probe worktree under the XDG
    state directory, has no ``.worktrees`` segment to strip, so only git's own
    pointers name its repository.
    """
    try:
        pointer = (checkout / ".git").read_text(encoding="utf-8").strip()
        gitdir = checkout / pointer.split(":", 1)[1].strip()
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, UnicodeError, IndexError):
        return None
    if common.name == ".git" and _has_valid_git_marker(common.parent):
        return common.parent
    return None


def _project_root(path: Path) -> Path:
    """Return the main repository root for ``path`` without importing session.py."""
    resolved = path.expanduser().resolve()
    owning_root = _strip_worktree_segments(resolved)
    if owning_root is not None:
        return owning_root
    for candidate in (resolved, *resolved.parents):
        if _has_valid_git_marker(candidate):
            return candidate
    return resolved


def _registry_entries(config: dict | None = None) -> dict[str, dict[str, str]]:
    """Return validated config-backed prefix entries keyed by normalized root."""
    raw = (config if config is not None else load_config()).get("project_registry", {})
    if not isinstance(raw, dict):
        raise ProjectPrefixError("Invalid [project_registry] configuration. Run: ai register -p . -x PREFIX")

    entries: dict[str, dict[str, str]] = {}
    for root, value in raw.items():
        if not isinstance(value, dict) or not isinstance(value.get("prefix"), str) or not value["prefix"].strip():
            raise ProjectPrefixError(
                f"Invalid prefix registry entry for {root!r}. Run: ai register -p {root!s} -x PREFIX"
            )
        normalized = os.path.normcase(str(_project_root(Path(root))))
        entry = {"prefix": validate_task_prefix(value["prefix"]), "type": str(value.get("type", "tool"))}
        existing = entries.get(normalized)
        # Several keys legitimately collapse onto one root: every worktree path
        # under a repository normalizes to the repository itself. Those duplicates
        # are redundant, not ambiguous, so long as they agree on the prefix -- and
        # ignoring them is what lets stale per-worktree keys accumulate in a user's
        # config without breaking resolution. Only a genuine disagreement about
        # which prefix a root has is ambiguous, because there the registry cannot
        # say what the answer is.
        if existing is not None and existing["prefix"] != entry["prefix"]:
            raise ProjectPrefixError(
                f"Ambiguous prefix registry entry for {root!s}: it resolves to the same repository "
                f"as another entry but declares prefix {entry['prefix']!r} instead of "
                f"{existing['prefix']!r}. Remove whichever entry is wrong."
            )
        entries[normalized] = entry
    return entries


def _read_local_project_metadata(root: Path) -> tuple[str, str] | None:
    """Read optional task-prefix metadata from a repository's pyproject.toml."""
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        metadata = data.get("tool", {}).get("ai-cli", {})
        prefix = metadata.get("task_prefix")
        if isinstance(prefix, str) and prefix.strip():
            return validate_task_prefix(prefix), str(metadata.get("project_type", "tool"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return None


def _write_registry_entry(config_path: Path, root: Path, prefix: str, project_type: str) -> None:
    """Upsert one inline-table entry in the config registry while preserving other settings."""
    text = config_path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    header = "[project_registry]"
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == header)
    except StopIteration:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.extend(["\n", f"{header}\n"])
        start = len(lines) - 1

    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    key = json.dumps(str(root))
    replacement = f"{key} = {{ prefix = {json.dumps(prefix)}, type = {json.dumps(project_type)} }}\n"
    for i in range(start + 1, end):
        if lines[i].lstrip().startswith(f"{key} ="):
            lines[i] = replacement
            break
    else:
        lines.insert(end, replacement)
    _write_secure_config(config_path, "".join(lines))


def _set_beads_prefix(root: Path, prefix: str) -> None:
    """Project the registered prefix into Beads when that project uses Beads."""
    path = root / ".beads" / "config.yaml"
    if not path.is_file():
        return
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    replacement = f'issue-prefix: "{prefix}"\n'
    for i, line in enumerate(lines):
        if line.lstrip("# ").startswith("issue-prefix:"):
            lines[i] = replacement
            break
    else:
        lines.insert(0, replacement)
    path.write_text("".join(lines), encoding="utf-8")


def register_project(project: str | Path, prefix: str, project_type: str = "tool") -> Path:
    """Register a repository root and synchronize its optional Beads prefix."""
    candidate = Path(project).expanduser()
    if not candidate.exists() and not candidate.is_absolute():
        candidate = _find_project_dir(str(project))
    if not candidate.is_dir():
        raise ProjectPrefixError(f"Project path does not exist: {project}")
    prefix = validate_task_prefix(prefix)

    root = _project_root(candidate)
    resolved = candidate.resolve()
    # A directory that is not itself a checkout but sits inside one would otherwise
    # register, and rewrite the Beads prefix of, a repository the caller never named.
    # A test's temp dir under a worktree did exactly that to the real checkout.
    if root != resolved and not _has_valid_git_marker(resolved):
        raise ProjectPrefixError(
            f"{resolved} is not a repository root; it sits inside {root}. "
            f"Register that repository with: ai register -p {root} -x PREFIX"
        )
    config_path = _config_path()
    _secure_config_file(config_path)
    _write_registry_entry(config_path, root, prefix, project_type.strip() or "tool")
    _set_beads_prefix(root, prefix)
    return root


FLEET_REGISTRY_FILENAME = "fleet-projects.toml"
FLEET_REGISTRY_MARKER = Path("config") / FLEET_REGISTRY_FILENAME


def _configured_fleet_registry_path() -> Path | None:
    """Return the explicitly configured persistent registry path, if any."""
    try:
        configured = load_config().get("project", {}).get("fleet_registry")
    except Exception:
        return None
    if not isinstance(configured, str) or not configured.strip():
        return None
    return Path(configured.strip()).expanduser()


def _discover_fleet_registry_path() -> Path | None:
    """Find the persistent registry by shape, so no repository name lives in code.

    The registry is a version-controlled file inside one of the sibling
    repositories under ``projects_dir``, at ``<repo>/config/fleet-projects.toml``.
    Discovering it by that shape means prefix resolution works from any directory
    without the holding repository being the working directory, and without this
    package naming anyone's repository. Two candidates is a genuine ambiguity --
    nothing here can say which one the user meant -- so it is reported rather than
    silently resolved from the first hit.
    """
    projects_dir = _get_projects_dir()
    if not projects_dir.is_dir():
        return None
    candidates = sorted(
        candidate
        for candidate in (repo / FLEET_REGISTRY_MARKER for repo in projects_dir.iterdir() if repo.is_dir())
        if candidate.is_file()
    )
    if len(candidates) > 1:
        listed = ", ".join(str(candidate) for candidate in candidates)
        raise ProjectPrefixError(
            f"Multiple persistent project registries found: {listed}. Keep one, or name the one to use "
            f'under [project] as fleet_registry = "<path>" in config.toml.'
        )
    return candidates[0] if candidates else None


def get_fleet_registry_path() -> Path | None:
    """Return the persistent project registry path, explicit configuration first."""
    configured = _configured_fleet_registry_path()
    if configured is not None:
        return configured
    return _discover_fleet_registry_path()


def _projects_table_entries(path: Path) -> dict[str, dict[str, str]]:
    """Return ``name`` → prefix/type for a ``[[projects]]`` registry file.

    Names are matched case-insensitively because they are directory names, which
    are case-insensitive on Windows and macOS. Duplicate names and prefixes
    shared by distinct projects are reported.
    """
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProjectPrefixError(f"Could not read the project registry {path}: {exc}") from exc

    max_length = _registry_max_length(data, path)
    entries: dict[str, dict[str, str]] = {}
    prefixes_seen: dict[str, str] = {}
    for project in data.get("projects", []):
        if not isinstance(project, dict):
            raise ProjectPrefixError(f"Invalid [[projects]] entry in {path}: {project!r}")
        name = project.get("name")
        prefix = project.get("task_prefix")
        if not isinstance(name, str) or not name.strip() or not isinstance(prefix, str) or not prefix.strip():
            raise ProjectPrefixError(f"Project registry entry in {path} is missing name or task_prefix: {project!r}")
        key = name.strip().lower()
        if key in entries:
            raise ProjectPrefixError(f"Duplicate project name {name!r} in the project registry {path}.")
        prefix = validate_repo_alias(prefix, max_length, str(path))
        previous = prefixes_seen.get(prefix.lower())
        if previous is not None and _shared_project_directory(previous, name.strip()) is None:
            raise ProjectPrefixError(
                f"Duplicate task_prefix {prefix!r} in the project registry {path}: already used by "
                f"{previous!r}, also registered by {name.strip()!r}. "
                "Fix: assign unique task prefixes to these projects."
            )
        prefixes_seen[prefix.lower()] = name.strip()
        # ``name`` keeps the directory's own casing, which ``key`` has lowercased for
        # case-insensitive matching. ``get_project_aliases`` needs the original: its values
        # feed ``_find_project_dir``, and a lowercased name resolves to nothing on a
        # case-sensitive filesystem such as the Linux remote hosts.
        entries[key] = {"prefix": prefix, "type": str(project.get("type", "tool")), "name": name.strip()}
    return entries


def _fleet_registry_prefix(name: str) -> str | None:
    """Tier 1 — the persistent, version-controlled registry."""
    path = get_fleet_registry_path()
    if path is None or not path.is_file():
        return None
    entry = _projects_table_entries(path).get(name.lower())
    return entry["prefix"] if entry else None


def _local_registry_prefix(name: str) -> str | None:
    """Tier 2 — the registry named by ``[project] main_project`` in config.toml."""
    for project in load_project_registry():
        if str(project.get("name", "")).lower() == name.lower() and project.get("task_prefix"):
            return str(project["task_prefix"])
    return None


def _xdg_registry_prefix(root: Path) -> str | None:
    """Tier 3 — the repository-root keyed ``[project_registry]`` table."""
    entry = _registry_entries().get(os.path.normcase(str(root)))
    return entry["prefix"] if entry else None


def _require_existing_repository(root: Path, prefix: str, source: str) -> str:
    """Report a registry entry that names a directory which is not there.

    A prefix answered from an entry whose repository is absent looks like a
    successful resolution and is not one: the session, worktree and task ids
    derived from it all name a repository the caller cannot be working in. Saying
    so is the only way the stale entry ever gets noticed.
    """
    if not root.is_dir():
        raise ProjectPrefixError(
            f"The project registry ({source}) resolves {root.name!r} to prefix {prefix!r}, but its "
            f"repository directory does not exist: {root}. Remove the stale entry, or check out the "
            f"repository at that path."
        )
    return prefix


def _append_projects_entry(path: Path, root: Path, prefix: str) -> None:
    """Append one ``[[projects]]`` entry, creating the registry file if absent."""
    project_path = _normalized_registry_project_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    separator = "" if not existing or existing.endswith("\n\n") else "\n" if existing.endswith("\n") else "\n\n"
    entry = (
        f'[[projects]]\nname = "{root.name}"\npath = {json.dumps(project_path)}\n'
        f'task_prefix = "{prefix}"\ntype = "tool"\nactive = true\n'
    )
    path.write_text(existing + separator + entry, encoding="utf-8")


def _normalized_registry_project_path(root: Path) -> str:
    """Return a usable project path in the registry's home-relative convention."""
    try:
        resolved = root.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ProjectPrefixError(
            f"Project path {root} does not resolve to an existing directory. "
            f"Register it with: ai register -p {root} -x PREFIX"
        ) from exc
    if not resolved.is_dir():
        raise ProjectPrefixError(
            f"Project path {root} does not resolve to an existing directory. "
            f"Register it with: ai register -p {root} -x PREFIX"
        )
    try:
        return f"~/{resolved.relative_to(Path.home()).as_posix()}"
    except ValueError:
        return str(resolved)


def _write_xdg_registry_entry(path: Path, root: Path, prefix: str) -> None:
    """Persist one repository-root keyed entry in the user's ``config.toml``."""
    register_project(root, prefix)


def _registry_write_target() -> tuple[Path, Callable[[Path, Path, str], None]]:
    """Return the first writable registry tier and the writer that appends to it.

    Preference follows the read order, so a prefix is persisted where it will be
    found first and, for the persistent registry, where every machine will see
    it. The XDG config is the final target because it always exists (or can be
    created) on any machine, which is what makes create-and-prompt able to
    complete rather than leaving the caller with nowhere to write.
    """
    for candidate in (get_fleet_registry_path(), _get_project_registry_path()):
        if candidate is not None and _is_writable_target(candidate):
            return candidate, _append_projects_entry
    return _config_path(), _write_xdg_registry_entry


def _is_writable_target(path: Path) -> bool:
    """Whether ``path`` can be written, creating it and its parent if needed."""
    if path.is_file():
        return os.access(path, os.W_OK)
    for parent in (path.parent, *path.parent.parents):
        if parent.is_dir():
            return os.access(parent, os.W_OK)
    return False


def _can_prompt() -> bool:
    """Whether a human is attached and can answer a registration prompt.

    ``ai c`` runs non-interactively in plenty of contexts -- git hooks, agent
    shells, ``ai update`` -- where a blocking prompt hangs the caller forever with
    no way to answer it. A hang is strictly worse than an error, so with no
    terminal the create-and-prompt tier is skipped in favour of the loud,
    actionable failure.
    """
    return _out.stdin_is_tty()


def _prompt_and_persist_prefix(root: Path) -> str:
    """Last tier — ask for the missing prefix, persist it, and continue."""
    target, writer = _registry_write_target()
    max_length, limit_source = repo_alias_limit()
    answer = _out.ask(
        Tag.CONFIG,
        "register",
        f"No task prefix is registered for {root.name} ({root}).\n"
        f"Task prefix to register in {target} (lowercase letters and digits starting with a letter, single "
        f"hyphens between them; prefer {PREFERRED_ALIAS_LENGTH} or fewer, at most {max_length}; the limit is "
        f"max_length in {limit_source}):",
    ).strip()
    if not answer:
        raise ProjectPrefixError(
            f"No task prefix was entered for repository {root}. Register it with: ai register -p {root} -x PREFIX"
        )
    prefix = validate_repo_alias(answer, max_length, limit_source)
    writer(target, root, prefix)
    _out.emit(Tag.CONFIG, "register", f'Registered "{root.name}" with prefix "{prefix}" in {target}')
    return prefix


def resolve_project_prefix(path: Path | None = None) -> str:
    """Return the registered prefix for a repository root, or acquire one.

    Tiers, in order, each falling through to the next only when it has no answer:
    the persistent version-controlled registry, the registry named by
    ``[project] main_project``, the repository-root keyed ``[project_registry]``
    table, the repository's own ``[tool.ai-cli]`` metadata, and finally an
    interactive prompt that persists what it is told. An unresolvable prefix is
    still a loud failure naming the remedy -- no tier derives a prefix from the
    directory name, because a truncated guess mints task ids against the wrong
    project.
    """
    root = _project_root(path or Path.cwd())
    if (root / ".git").is_file():
        root = _linked_worktree_owner(root) or root
    name = root.name

    fleet_prefix = _fleet_registry_prefix(name)
    if fleet_prefix:
        return _require_existing_repository(root, fleet_prefix, str(get_fleet_registry_path()))

    local_prefix = _local_registry_prefix(name)
    if local_prefix:
        return _require_existing_repository(root, local_prefix, str(_get_project_registry_path()))

    xdg_prefix = _xdg_registry_prefix(root)
    if xdg_prefix:
        return _require_existing_repository(root, xdg_prefix, str(_config_path()))

    metadata = _read_local_project_metadata(root)
    if metadata:
        prefix, project_type = metadata
        if not _INSPECTION_ONLY.get():
            register_project(root, prefix, project_type)
        return prefix

    if _INSPECTION_ONLY.get() or not _can_prompt():
        raise ProjectPrefixError(
            f"No task prefix is registered for repository {root}. Register it with: ai register -p {root} -x PREFIX"
        )
    return _prompt_and_persist_prefix(root)


def resolve_project_prefix_by_name(project_name: str) -> str:
    """Return one registered prefix for a project directory name, rejecting ambiguity.

    ``-p`` accepts either a registered task prefix or a repository directory name,
    so a value that is neither has to be reported as that: unknown *input*, not a
    repository missing a prefix. Falling straight through to
    ``resolve_project_prefix`` reported the latter, against the directory name
    ``_find_project_dir`` would have used -- a path that by definition does not
    exist -- and told the caller to ``ai register -p <that path>``, which
    ``register_project`` rejects for exactly the same reason. With a terminal
    attached it was worse than useless: the prompt tier accepted a prefix for the
    absent directory and persisted it, minting the stale registry entry
    ``_require_existing_repository`` exists to reject.
    """
    for tier in (_fleet_registry_prefix, _local_registry_prefix):
        prefix = tier(project_name)
        if prefix:
            return prefix

    matches = {
        entry["prefix"]
        for root, entry in _registry_entries().items()
        if Path(root).name.lower() == project_name.lower()
    }
    if len(matches) == 1:
        return matches.pop()
    if len(matches) > 1:
        raise ProjectPrefixError(
            f"Project name {project_name!r} matches multiple registered roots. Use a unique repository name."
        )
    candidate = _find_project_dir(project_name)
    if not candidate.is_dir():
        raise ProjectPrefixError(
            f"Unknown project {project_name!r}: it is not a registered task prefix, and no repository "
            f"of that name exists under {candidate.parent}. Pass -p with a registered prefix, or with "
            f"the name of a repository that is checked out under {candidate.parent}."
        )
    return resolve_project_prefix(candidate)


# --- Project & Session Logic ---

WORKTREE_DIR = ".worktrees"


def projects_dir_from(config: dict) -> Path:
    """``[project] projects_dir`` of an already loaded ``config``; ``~/projects`` when unset."""
    section = config.get("project", {})
    custom = section.get("projects_dir") if isinstance(section, dict) else None
    if custom:
        return Path(custom).expanduser()
    return Path.home() / "projects"


def _get_projects_dir() -> Path:
    """Return the base directory for all projects. Configurable via [project] projects_dir."""
    try:
        return projects_dir_from(load_config())
    except Exception:
        return Path.home() / "projects"


def get_worktree_marker_prefix() -> str:
    """``[worktree] marker_prefix``, read at call time; "" when unset."""
    try:
        value = load_config().get("worktree", {}).get("marker_prefix")
    except Exception:
        return ""
    return value.strip() if isinstance(value, str) else ""


#: ``[worktree] venv`` values: a private ``uv sync`` environment per worktree, or a link to main's.
WORKTREE_VENV_MODES = ("private", "link")
WORKTREE_PUBLISHED_BRANCH_SYNC_MODES = ("report", "merge")
#: Seconds a new worktree's ``uv sync`` may take before the launch stops and says so.
DEFAULT_WORKTREE_VENV_SYNC_TIMEOUT = 900.0


def get_worktree_published_branch_sync() -> str:
    """``[worktree] published_branch_sync``, read at call time: "report" (default) or "merge"."""
    try:
        value = load_config().get("worktree", {}).get("published_branch_sync")
    except Exception:
        return "report"
    value = value.strip().lower() if isinstance(value, str) else ""
    return value if value in WORKTREE_PUBLISHED_BRANCH_SYNC_MODES else "report"


def get_worktree_venv_mode() -> str:
    """``[worktree] venv``, read at call time: "private" (the default) or "link"."""
    try:
        value = load_config().get("worktree", {}).get("venv")
    except Exception:
        return "private"
    value = value.strip().lower() if isinstance(value, str) else ""
    return value if value in WORKTREE_VENV_MODES else "private"


def get_worktree_venv_sync_timeout() -> float:
    """``[worktree] venv_sync_timeout_seconds``, read at call time; positive, else the default."""
    try:
        value = load_config().get("worktree", {}).get("venv_sync_timeout_seconds")
    except Exception:
        return DEFAULT_WORKTREE_VENV_SYNC_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        return DEFAULT_WORKTREE_VENV_SYNC_TIMEOUT
    return float(value)


DEFAULT_LAUNCH_LOCK_TIMEOUT = 120.0


def get_launch_lock_timeout(config: dict) -> float:
    """``[session] launch_lock_timeout_seconds`` from ``config``; positive, else the default."""
    section = config.get("session")
    value = section.get("launch_lock_timeout_seconds") if isinstance(section, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        return DEFAULT_LAUNCH_LOCK_TIMEOUT
    return float(value)


DEFAULT_COPIER_PR_PUSH_TIMEOUT = 900.0


def get_copier_pr_push_timeout() -> float:
    """``[copier] pr_push_timeout_seconds``, read at call time; positive, else the default."""
    try:
        value = load_config().get("copier", {}).get("pr_push_timeout_seconds")
    except Exception:
        return DEFAULT_COPIER_PR_PUSH_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        return DEFAULT_COPIER_PR_PUSH_TIMEOUT
    return float(value)


def _environment_repo_from(config: dict) -> str:
    section = config.get("project")
    value = section.get("environment_repo") if isinstance(section, dict) else None
    return value.strip() if isinstance(value, str) else ""


def get_environment_repo() -> str:
    """``[project] environment_repo``, read at call time; "" when unset."""
    try:
        return _environment_repo_from(load_config())
    except Exception:
        return ""


def get_canonical_source_repo() -> str:
    """Read ``[copier_update] canonical_source_repo`` with the shipped default as fallback."""
    try:
        section = load_config(read_only=True).get("copier_update")
    except (AttributeError, ValueError):
        section = None
    value = section.get("canonical_source_repo") if isinstance(section, dict) else None
    name = value.strip() if isinstance(value, str) else ""
    if name not in {".", ".."} and re.fullmatch(r"[^/\\:\x00]+", name):
        return name

    module_path = Path(__file__).resolve()
    defaults_path = module_path.parent / "data" / "copier-update.toml"
    if not defaults_path.is_file():
        # Editable installations read the same defaults from the source checkout.
        defaults_path = module_path.parents[2] / "config" / "copier-update.toml"
    with defaults_path.open("rb") as defaults:
        return tomllib.load(defaults)["copier_update"]["canonical_source_repo"]


def _find_project_dir(name: str, _home: Path | None = None) -> Path:
    """Find a project directory under the configured projects_dir (default: ~/projects)."""
    if _home is not None:
        return _home / "projects" / name
    return _get_projects_dir() / name


def _shared_project_directory(first: str, second: str) -> Path | None:
    """Return the checkout both names resolve to on this host, if any."""
    try:
        directory = _find_project_dir(first).resolve(strict=True)
        if directory == _find_project_dir(second).resolve(strict=True) and directory.is_dir():
            return directory
    except (OSError, RuntimeError):
        pass
    return None


def get_current_project_name() -> str:
    """Return the project directory name from cwd, handling git worktrees."""
    parts = Path.cwd().parts
    if WORKTREE_DIR in parts:
        idx = list(parts).index(WORKTREE_DIR)
        return parts[idx - 1]
    return Path.cwd().name


def _get_main_project_name() -> str | None:
    """Return the main project name from config, or None if not configured."""
    try:
        return load_config().get("project", {}).get("main_project") or None
    except Exception:
        return None


def _get_main_project_dir() -> Path | None:
    name = _get_main_project_name()
    if name is None:
        return None
    return _find_project_dir(name)


def _get_project_registry_path() -> Path | None:
    """Return the path to the project registry TOML, or None if not configured."""
    main_dir = _get_main_project_dir()
    if main_dir is None:
        return None
    name = _get_main_project_name()
    path = main_dir / f"{name}.toml"
    return path if path.exists() else None


# --- Project Registry (cached, validated) ---

_registry_cache: list[dict] | None = None


def load_project_registry(*, _force: bool = False) -> list[dict]:
    """Load and validate the project registry. Caches result after first call.

    Returns list of project dicts. Raises SystemExit on schema violations.
    Pass _force=True to bypass cache (used in tests).
    """
    global _registry_cache
    if _registry_cache is not None and not _force:
        return _registry_cache

    registry_path = _get_project_registry_path()
    if registry_path is None:
        _registry_cache = []
        return _registry_cache

    try:
        with registry_path.open("rb") as f:
            data = tomllib.load(f)
    except Exception:
        _registry_cache = []
        return _registry_cache

    projects = data.get("projects", [])

    fleet_path = get_fleet_registry_path()
    fleet_entries = _projects_table_entries(fleet_path) if fleet_path is not None and fleet_path.is_file() else {}

    # Names are unique; only aliases not superseded by the fleet must be unique.
    names_seen: set[str] = set()
    prefixes_seen: dict[str, str] = {}
    for p in projects:
        name = p.get("name", "")
        prefix = p.get("task_prefix", "")
        if not name or not prefix:
            _out.error(Tag.CONFIG, "load", f"project registry entry missing name or task_prefix: {p}")
            sys.exit(1)
        name_lower = name.lower()
        prefix_lower = prefix.lower()
        if name_lower in names_seen:
            _out.error(Tag.CONFIG, "load", f"duplicate project name in registry: {name}")
            sys.exit(1)
        names_seen.add(name_lower)
        fleet_entry = fleet_entries.get(name_lower)
        if fleet_entry is not None and fleet_entry["prefix"].lower() != prefix_lower:
            continue
        previous = prefixes_seen.get(prefix_lower)
        if previous is not None and _shared_project_directory(previous, name) is None:
            _out.error(
                Tag.CONFIG,
                "load",
                f"duplicate task_prefix {prefix!r} in registry: {previous!r} and {name!r}. "
                "Fix: assign unique task prefixes to these projects.",
            )
            sys.exit(1)
        prefixes_seen[prefix_lower] = name

    _registry_cache = projects
    return projects


def validate_registry_completeness(*, interactive: bool = True) -> bool:
    """Check that the launch target's ~/projects/* directory is registered.

    The target is the project the current directory belongs to. Only it gates the
    launch: an unregistered directory that is not the target cannot change the
    session being planned, and its owner may have no prefix to give it, so it is
    named in one warning instead of refusing the launch.

    If interactive=True and the target is unregistered, prompts user to register.
    Returns False (and prints error) if user declines registration or stdin ends.
    A keyboard interrupt propagates so the caller can abort immediately; no
    registry changes are written unless every prompt completes successfully.
    """
    # Skip if no registry configured
    if _get_project_registry_path() is None:
        return True

    projects_dir = _get_projects_dir()
    if not projects_dir.exists():
        return True

    registry = load_project_registry()
    registered_names = {p.get("name", "").lower() for p in registry}

    # Scan for project directories (skip hidden dirs, .worktrees, bare git repos, etc.)
    unregistered: list[Path] = []
    for d in sorted(projects_dir.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or d.name.endswith(".git"):
            continue
        if d.name.lower() not in registered_names:
            unregistered.append(d)

    target = get_current_project_name().lower()
    unrelated = [d for d in unregistered if d.name.lower() != target]
    if unrelated:
        _out.warning(
            Tag.CONFIG,
            "register",
            f"unregistered project directories (not the launch target): {', '.join(d.name for d in unrelated)}",
        )
    unregistered = [d for d in unregistered if d.name.lower() == target]

    if not unregistered:
        return True

    if not interactive:
        _out.error(
            Tag.CONFIG, "register", f"unregistered project directories: {', '.join(d.name for d in unregistered)}"
        )
        return False

    registry_path = _get_project_registry_path()
    assert registry_path is not None
    entries: list[tuple[str, str, str]] = []
    for project_path in unregistered:
        name = project_path.name
        suggested_prefix = name.upper().replace("-", "_")[:8]
        try:
            answer = _out.ask(
                Tag.CONFIG,
                "register",
                f'Unregistered project: "{name}" (~/{projects_dir.name}/{name})\n'
                f"Suggested task_prefix: {suggested_prefix}\n"
                f"Add to registry? [Y/n, or enter custom prefix]:",
            ).strip()
        except EOFError:
            _out.emit(Tag.CONFIG, "register", "\nRegistry incomplete — exiting.", err=True)
            return False

        if answer.lower() == "n":
            _out.emit(
                Tag.CONFIG, "register", "Registry incomplete — exiting. All projects must be registered.", err=True
            )
            return False

        prefix = answer if answer and answer.lower() != "y" else suggested_prefix

        entries.append((name, _normalized_registry_project_path(project_path), validate_task_prefix(prefix)))

    # Commit all prompted registrations at once so cancellation or rejection
    # cannot leave a partially updated registry behind.
    with registry_path.open("a") as f:
        for name, project_path, prefix in entries:
            f.write(
                f'\n[[projects]]\nname = "{name}"\npath = {json.dumps(project_path)}\n'
                f'task_prefix = "{prefix}"\ntype = "tool"\nactive = true\n'
            )
    for name, _project_path, prefix in entries:
        _out.emit(Tag.CONFIG, "register", f'Registered "{name}" with prefix "{prefix}"')

    # Force reload after registration
    global _registry_cache
    _registry_cache = None
    load_project_registry(_force=True)
    return True


def get_worktree_upstream_branches() -> dict[str, str]:
    """Return the project-name → integration-branch map for session worktrees.

    Read from the ``[worktree_upstream]`` table in ``config.toml``. A repository
    whose routine work does not land on ``main`` declares its integration branch
    here, and every session worktree created in it tracks that branch instead.

    Repository names and branch layouts are inherently user-specific, so they
    belong in configuration rather than in this package's source: no repository
    name is ever special-cased in code.
    """
    table = load_config().get("worktree_upstream", {})
    if not isinstance(table, dict):
        return {}
    return {str(name): str(branch) for name, branch in table.items() if str(branch).strip()}


def get_project_prefix_overrides() -> dict[str, str]:
    """Return the user's project-name → task-prefix override map.

    Read from the ``[project_prefixes]`` table in ``config.toml``. Overrides exist
    to resolve collisions when several repositories share the same 3-character
    truncation (e.g. ``myapp-frontend`` and ``myapp-backend`` both → ``"mya"``).
    Project names are inherently user-specific, so they belong in configuration
    rather than in this package's source.
    """
    table = load_config().get("project_prefixes", {})
    if not isinstance(table, dict):
        return {}
    return {str(name): validate_task_prefix(str(prefix)) for name, prefix in table.items()}


def _get_project_prefix_by_name(project_name: str) -> str:
    """Resolve an explicit legacy project name without fabricating a prefix.

    Session, worktree, and Beads prefix consumers use :func:`resolve_project_prefix`.
    This compatibility helper remains for integrations that still use the older
    name-only registry.
    """
    overrides = get_project_prefix_overrides()
    if project_name in overrides:
        return overrides[project_name]
    for project in load_project_registry():
        if project.get("name") == project_name and project.get("task_prefix"):
            return str(project["task_prefix"])
    raise ProjectPrefixError(
        f"No task prefix is registered for project {project_name!r}. "
        f"Register its repository with: ai register -p {project_name} -x PREFIX"
    )


def get_project_aliases(*, project: str | None = None, prefix: str = "") -> dict[str, str]:
    """Build the prefix-to-project map, refusing conflicting registrations."""
    names = registered_project_names() if project is None else registered_project_names(project=project, prefix=prefix)
    return {key: name for key, name in names.items() if key != name.lower()}


def resolve_project_alias(project: str, aliases: dict[str, str] | None = None) -> str:
    """Resolve a ``-p`` project alias case-insensitively, preserving original casing when unknown."""
    mapping = get_project_aliases() if aliases is None else aliases
    return mapping.get(project.lower(), project)


_warned_stale_project_aliases: set[tuple[str, str, str, str]] = set()
# Prefix clashes already reported this process, so a launch warns once, not once per lookup.
_warned_absent_alias_conflicts: set[tuple[str, str, str]] = set()
_warned_unrelated_alias_conflicts: set[tuple[str, str, str]] = set()


def registered_project_names(
    *, project: str | None = None, prefix: str = "", findings: list[str] | None = None
) -> dict[str, str]:
    """Map every registered task prefix (lowercased) to the project name ``-p`` accepts for it.

    Unlike :func:`get_project_aliases` this keeps a project whose prefix equals its name
    and includes the root-keyed ``[project_registry]`` table (keyed by the root's
    directory name, which is what ``resolve_project_prefix_by_name`` matches there).
    Fleet entries supersede stale per-machine aliases for the same project, with
    a warning once per process. Names for the same checkout share one prefix entry, with
    preference for the real directory name. Two distinct projects that share a prefix are refused only
    when both have a checkout on this host; a registry shared across machines may name a
    project that is not here, and that clash cannot mislead anything on this machine, so the
    present project owns the prefix and a warning names the absent one. Raises
    :class:`ProjectPrefixError` when a registry cannot be read. With a launch target
    supplied, present-project conflicts elsewhere warn once and leave the launch usable.
    With ``findings`` supplied, every conflict and ignored entry is appended to it as the
    message a launch would print, instead of being raised or warned, which is how
    ``ai doctor`` reports them all.
    """
    names: dict[str, str] = {}
    origins: dict[str, str] = {}
    conflicts: set[tuple[str, str, str]] = set()
    fleet_path = get_fleet_registry_path()
    fleet_named = f" ({fleet_path})" if fleet_path is not None else ""

    def conflict_message(alias: str, first: str, second: str) -> str:
        return (
            f"Conflicting project aliases for prefix {alias!r}: {first!r} (in {origins[first.casefold()]}) and "
            f"{second!r} (in {origins[second.casefold()]}). Fix: assign unique task prefixes in the files "
            f"named. The fleet registry wins, so a local entry may only add a prefix the fleet "
            f"registry{fleet_named} does not hold."
        )

    def warn(message: str) -> None:
        if findings is not None:
            findings.append(message)
        else:
            _out.warning(Tag.CONFIG, "load", message)

    def present(name: str) -> bool:
        return _find_project_dir(name).is_dir()

    def add(prefix: str, name: str, origin: str) -> None:
        origins.setdefault(name.casefold(), origin)
        key = prefix.lower()
        previous = names.get(key)
        if previous is None:
            names[key] = name
            return
        if previous.casefold() == name.casefold():
            return
        if present(previous) and present(name):
            directory = _shared_project_directory(previous, name)
            if directory is not None:
                if name.casefold() == directory.name.casefold():
                    names[key] = name
                return
            if findings is not None:
                findings.append(conflict_message(prefix, previous, name))
            elif project is None:
                raise ProjectPrefixError(conflict_message(prefix, previous, name))
            else:
                conflicts.add((key, previous, name))
            return
        winner, loser = (name, previous) if present(name) and not present(previous) else (previous, name)
        names[key] = winner
        warning_key = (key, winner.casefold(), loser.casefold())
        if findings is not None or warning_key not in _warned_absent_alias_conflicts:
            if findings is None:
                _warned_absent_alias_conflicts.add(warning_key)
            warn(
                f"Prefix {prefix!r} is registered for both {previous!r} (in {origins[previous.casefold()]}) and "
                f"{name!r} (in {origins[name.casefold()]}), and not both are checked out on this host; using "
                f"{winner!r}. Fix: assign unique task prefixes in the shared registry."
            )

    fleet_entries = _projects_table_entries(fleet_path) if fleet_path is not None and fleet_path.is_file() else {}
    for entry in fleet_entries.values():
        add(entry["prefix"], entry["name"], str(fleet_path))
    for p in load_project_registry():
        if p.get("task_prefix") and p.get("name"):
            local_prefix, name = str(p["task_prefix"]), str(p["name"])
            fleet_entry = fleet_entries.get(name.lower())
            if fleet_entry is not None and fleet_entry["prefix"].lower() != local_prefix.lower():
                source = str(_get_project_registry_path())
                warning_key = (source, name.lower(), local_prefix.lower(), fleet_entry["prefix"])
                if findings is not None or warning_key not in _warned_stale_project_aliases:
                    warn(
                        f"Ignoring stale task_prefix {local_prefix!r} for project {name!r}; "
                        f"the fleet registry declares {fleet_entry['prefix']!r}. "
                        f"If {source} is in a repository checkout, pull it first: the fix may already "
                        "be upstream. Otherwise edit the project's task_prefix there to match the fleet registry."
                    )
                    if findings is None:
                        _warned_stale_project_aliases.add(warning_key)
                continue
            add(local_prefix, name, str(_get_project_registry_path()))
    for root, entry in _registry_entries().items():
        add(entry["prefix"], Path(root).name, f"{_config_path()} [project_registry]")
    if project is not None:
        selected = {project.casefold(), names.get(project.lower(), project).casefold()}
        for conflict in sorted(conflicts):
            key, previous, name = conflict
            if key in (project.lower(), prefix.lower()) or selected & {previous.casefold(), name.casefold()}:
                raise ProjectPrefixError(conflict_message(*conflict))
            if conflict not in _warned_unrelated_alias_conflicts:
                _warned_unrelated_alias_conflicts.add(conflict)
                _out.warning(Tag.CONFIG, "load", conflict_message(*conflict))
    return names


def project_alias_findings() -> list[str]:
    """Every project alias conflict and ignored local prefix on this host, as ``ai doctor`` reports them."""
    findings: list[str] = []
    try:
        registered_project_names(findings=findings)
    except ProjectPrefixError as exc:
        findings.append(str(exc))
    return findings


def validate_remote_project(project: str, prefix: str) -> None:
    """Refuse a launcher's project/prefix pair that disagrees with this host's registry."""
    names = registered_project_names(project=project, prefix=prefix)
    expected = names.get(prefix.lower())
    selected = names.get(project.lower(), project)
    if (
        expected is not None
        and expected.casefold() != selected.casefold()
        and _shared_project_directory(expected, selected) is None
    ):
        raise ProjectPrefixError(
            f"Conflicting project aliases for prefix {prefix!r}: launcher selected {project!r}, "
            f"this host registers {expected!r}. Fix: assign unique task prefixes in the project "
            "registries on both machines, then retry with the intended project's prefix."
        )
