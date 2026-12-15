"""Firstmate session launch support (``ai c -F``).

A firstmate is one coordinating Claude Code session per machine that talks to the
user, dispatches to the other ("VP") sessions and surfaces their blockers. It runs as
an ordinary interactive session whose chief home (``FM_HOME``) is a per-machine
state directory outside every repository, seeded by the environment's installer:

    <[firstmate] homes_dir>/<machine-key>

The names that tie a chief to one environment are configuration, read from the
``[firstmate]`` section of ``config.toml`` at call time and never guessed:
``project`` (the repository every chief launches into), ``session_name`` (the session-name
segment that marks a chief), ``instance_key_prefix`` (the registry's chief instance key is
``<prefix>/<machine-key>``) and ``homes_dir`` (relative to ``$XDG_STATE_HOME`` unless
absolute). A launch that needs one that is unset refuses and names it. Two optional lists
add synonyms for the built-in names: ``command_aliases`` (extra subcommands that are
``ai c -F``) and ``flag_aliases`` (extra long flags that are ``--chief``). A third,
``retired_session_names``, lists segments that marked a chief before ``session_name``.
A chief under one can be attached to or relaunched by its held first name. A relaunch
that would rename a registered chief instead asks for migration.

This module owns the launch-side bookkeeping around that home:

* resolving and validating the home (never guessing: a missing home or a home without
  its transport policy refuses the launch),
* the projected registry (``registry.json``, schema 2: chief identity, generation,
  routes; ``vp_sessions`` preserved untouched), and
* the registration record (``state/chief-session.json``) that other sessions read at
  startup to learn which agent to message and whether it is running.

Nothing here starts a process; ``main.py`` composes these with the ordinary Claude
launch path after exporting ``FM_HOME`` and ``AI_SESSION_ROLE=firstmate``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import config as _config
from . import tmux_binary
from .atomic_file import replace_file

try:
    import fcntl as _fcntl
except ImportError:  # Platform-specific: Windows has no fcntl, so the registry is not locked there.
    _fcntl = None

MACHINE_KEY_ENV = "AI_MACHINE_ID"
ROLE_ENV = "AI_SESSION_ROLE"
ROLE = "firstmate"
FM_HOME_ENV = "FM_HOME"
SETTINGS_SECTION = "firstmate"
REGISTRY_SCHEMA_VERSION = 2
REGISTRATION_SCHEMA_VERSION = 1
# The installer seeds these; a home without them has no transport policy and must not
# launch a chief that would dispatch against an unknown order.
REQUIRED_HOME_FILES = ("config/message-transports.json",)
_MACHINE_KEY = re.compile(r"^[A-Za-z0-9._-]+$")


class FirstmateError(Exception):
    """A launch-time refusal; the message names the remedy."""


def setting(key: str) -> str:
    """``[firstmate] <key>`` from config.toml, read at call time; "" when unset."""
    section = _config.load_config().get(SETTINGS_SECTION)
    value = section.get(key) if isinstance(section, dict) else None
    return value.strip() if isinstance(value, str) else ""


def required_setting(key: str) -> str:
    """``[firstmate] <key>``, or a refusal naming the setting when it is unset."""
    value = setting(key)
    if not value:
        raise FirstmateError(
            f'{SETTINGS_SECTION}.{key} is not set: add {key} = "..." under [{SETTINGS_SECTION}] in '
            f"{_config.config_file_text()}; a firstmate launch does not guess it"
        )
    return value


def _session_name() -> str:
    """The configured chief session-name segment, casefolded; "" when none is configured."""
    return setting("session_name").casefold()


def _session_segments() -> tuple[str, ...]:
    current = _session_name()
    return (current, *retired_session_names()) if current else ()


def retired_session_names() -> tuple[str, ...]:
    """``[firstmate] retired_session_names``, casefolded: the segments that marked a chief before.

    Empty without a configured ``session_name``, and never the current segment itself.
    """
    current = _session_name()
    section = _config.load_config().get(SETTINGS_SECTION)
    value = section.get("retired_session_names") if isinstance(section, dict) else None
    if not current or not isinstance(value, list):
        return ()
    folded = (item.strip().casefold() for item in value if isinstance(item, str))
    return tuple(dict.fromkeys(item for item in folded if item and item != current))


def segment_pattern() -> str:
    """A regular expression matching the current chief segment or a retired one; "" with none configured."""
    segments = _session_segments()
    return "(?:" + "|".join(re.escape(name) for name in segments) + ")" if segments else ""


def _chief_segment() -> re.Pattern[str] | None:
    segments = segment_pattern()
    return re.compile(rf"(?:^|-)({segments})(?:-|$)") if segments else None


def retired_segment(name: str) -> str:
    """The retired chief segment ``name`` carries, or ""."""
    pattern = _chief_segment()
    match = pattern.search(name.casefold()) if pattern and name else None
    return match.group(1) if match and match.group(1) != _session_name() else ""


def _known_names() -> frozenset[str]:
    """The session-name set, read without the network (see ``name_registry.known_names``)."""
    from . import name_registry

    try:
        registry = name_registry.discover().registry
    except name_registry.RegistryError:
        registry = None
    return name_registry.known_names(registry)


def _names_one_chief(tail: str) -> bool:
    """A slot tail that picks out one chief: an index, or a human session name."""
    return tail.isdigit() or (tail.isalpha() and tail.islower() and tail in _known_names())


def is_chief_positional(name: str, *, first_name: bool = False) -> bool:
    """True when a positional session name alone asks for the chief launch.

    That is the configured session name, ``<name>-N``, or a full chief session name ending
    in one (``myproject-box-chief-1``, ``c-r-myproject-box-chief-1`` for session name
    ``chief``). With no session name configured, no positional name is a chief launch.
    With ``first_name``, require a known first name as the suffix.
    """
    segments = segment_pattern()
    if not name or not segments:
        return False
    match = re.search(rf"(?:^|-){segments}(?:-([a-z0-9]+))?$", name.casefold())
    if not match:
        return False
    tail = match.group(1)
    if first_name and (tail is None or not tail.isalpha()):
        return False
    return tail is None or _names_one_chief(tail)


def names_a_chief(name: str) -> bool:
    """True when ``name`` carries the configured chief session-name segment, or a retired one, anywhere."""
    pattern = _chief_segment()
    return bool(name) and pattern is not None and bool(pattern.search(name.casefold()))


def chief_session_name(name: str) -> str:
    """The session name a chief launch asks for: ``<session name>[-<suffix>]``.

    A name that already carries the session-name segment is a chief session name
    (``myproject-box-chief-1``, ``c-r-myproject-box-chief-1``, ``chief-review``) and is
    returned unchanged, so the slot a remote dispatcher allocated and the session name an
    iTerm2 relaunch replays both reach the same session instead of nesting a second
    segment in front of it.
    """
    session_name = required_setting("session_name").casefold()
    if not name:
        return session_name
    if names_a_chief(name):
        return name
    return f"{session_name}-{name}"


def named_slot_spellings(slot: str, first_name: str) -> tuple[str, ...]:
    """The spellings of an exact named chief slot, with the current segment first."""
    spellings = tuple(f"{segment}-{first_name}" for segment in _session_segments())
    return spellings if slot in spellings else ()


def chief_slot(name: str) -> str:
    """The ``<session name>[-...]`` slot a chief session, agent or requested name carries.

    Prefix-agnostic (``c-r-myproject-box-chief-1``, ``myproject-box-chief-1`` and
    ``chief-1`` are all ``chief-1``) and sanitized the way a session slot is, so a
    request and a registration compare equal exactly when they name the same chief. A
    retired segment reads as the current one, so a chief registered before the rename is
    the same chief.
    """
    folded = name.casefold()
    pattern = _chief_segment()
    match = pattern.search(folded) if pattern else None
    tail = _session_name() + folded[match.end(1) :] if match else folded
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9_-]+", "-", tail)).strip("-")


def is_numbered_slot(slot: str) -> bool:
    """``chief-1`` and ``chief-ada`` name one chief; ``chief`` / ``chief-review`` ask for *the* chief."""
    return "-" in slot and _names_one_chief(slot.rsplit("-", 1)[-1])


def same_chief(requested_slot: str, running_slot: str) -> bool:
    """Whether a request reaches the running chief rather than asking for a second one.

    A numbered request must name the running chief's slot exactly; an unnumbered one
    (``ai c -F``, ``ai c --firstmate``, ``ai c <session name>``) means whichever chief of that
    name is running, whatever index it was given.
    """
    if is_numbered_slot(requested_slot):
        return requested_slot == running_slot
    base = running_slot.rsplit("-", 1)[0] if is_numbered_slot(running_slot) else running_slot
    return base == requested_slot


def tmux_panes_all_dead(target: str) -> bool:
    """Whether ``target`` is a managed tmux session whose every pane has exited.

    The same test the ordinary launch applies before reattaching: such a session shows
    frozen output forever, so the chief in it is resumed rather than attached to.
    """
    from . import stale_session_reaper

    adapter = stale_session_reaper.SubprocessTmuxAdapter()
    try:
        candidate = next((item for item in adapter.sessions() if item.session_name == target), None)
        return candidate is not None and adapter.capture_fingerprint(candidate) is not None
    except (OSError, RuntimeError, ValueError):
        return False


def chief_homes_root() -> Path | None:
    """The directory holding one chief home per machine key; None when none is configured.

    ``[firstmate] homes_dir``, resolved under ``$XDG_STATE_HOME`` unless it is absolute
    or starts with ``~``.
    """
    configured = setting("homes_dir")
    if not configured:
        return None
    path = Path(configured).expanduser()
    if path.is_absolute():
        return path
    return _config.resolve_base_dir("XDG_STATE_HOME", Path.home() / ".local" / "state") / path


def resolve_chief_home(fm_home: str | None, machine_key: str | None, env: dict | None = None) -> Path:
    """Return the chief home: an explicit ``fm_home``, else the per-machine state path.

    The machine key comes from ``machine_key`` or ``$AI_MACHINE_ID`` and must be a plain
    token, because it becomes a path component. With neither, the one home the installer
    seeded on this machine is used: a non-interactive shell (the remote side of ``-R``
    runs in one) skips an rc file that exports the key, but the home it named is still on
    disk. Several seeded homes are a refusal, never a pick.
    """
    environ = os.environ if env is None else env
    if fm_home:
        return Path(fm_home).expanduser()
    root = chief_homes_root()
    if root is None:
        raise FirstmateError(
            f'{SETTINGS_SECTION}.homes_dir is not set: add homes_dir = "..." under [{SETTINGS_SECTION}] in '
            f"{_config.config_file_text()}, or name the home with -H/--fm-home"
        )
    key = machine_key or environ.get(MACHINE_KEY_ENV, "")
    if not key:
        seeded = sorted(path.name for path in _seeded_homes(root))
        if len(seeded) == 1:
            return root / seeded[0]
        found = f"; {root} holds several homes ({', '.join(seeded)}), so name one" if seeded else ""
        raise FirstmateError(
            f"no machine key{found}: pass -k/--machine-key or export {MACHINE_KEY_ENV} "
            "(your environment's installer provisions it), or name the home with -H/--fm-home"
        )
    if not _MACHINE_KEY.match(key):
        raise FirstmateError(f"machine key {key!r} is not a plain token ([A-Za-z0-9._-]); refusing to use it as a path")
    return root / key


def _seeded_homes(root: Path) -> list[Path]:
    """The chief homes under ``root`` that carry the installer's required files."""
    try:
        candidates = [path for path in root.iterdir() if _MACHINE_KEY.match(path.name) and path.is_dir()]
    except OSError:
        return []
    return [path for path in candidates if all((path / name).is_file() for name in REQUIRED_HOME_FILES)]


def validate_chief_home(home: Path) -> None:
    """Refuse a home that does not exist or lacks its transport policy."""
    if not home.is_dir():
        raise FirstmateError(
            f"chief home {home} does not exist; provision it first (your environment's installer seeds it), "
            "then re-run `ai c -F`"
        )
    missing = [name for name in REQUIRED_HOME_FILES if not (home / name).is_file()]
    if missing:
        raise FirstmateError(
            f"chief home {home} is missing {', '.join(missing)}; refusing to launch a chief without its transport policy"
        )


def registry_path(home: Path) -> Path:
    return home / "registry.json"


@contextmanager
def _registry_lock(home: Path) -> Iterator[None]:
    """Hold the exclusive advisory lock every writer of ``registry.json`` takes.

    The contract: ``flock(LOCK_EX)`` on ``<home>/registry.json.lock`` (opened
    ``O_CREAT | O_RDWR`` at 0600), released with ``LOCK_UN`` and then closed. Without
    fcntl, or before the home exists, no lock is taken. Readers never lock.
    """
    if _fcntl is None or not home.is_dir():
        yield
        return
    fd = os.open(home / "registry.json.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        try:
            yield
        finally:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
    finally:
        os.close(fd)


def registration_path(home: Path) -> Path:
    return home / "state" / "chief-session.json"


def _read_json_object(path: Path, what: str) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FirstmateError(f"{what} {path} is unreadable or not JSON ({exc}); inspect or remove it") from exc
    if not isinstance(data, dict):
        raise FirstmateError(f"{what} {path} is not a JSON object; inspect or remove it")
    return data


def read_registration(home: Path) -> dict | None:
    """The current chief registration, ``None`` when nothing is registered."""
    return _read_json_object(registration_path(home), "chief registration")


def verified_chief_environment(session_title: str) -> dict[str, str]:
    """The chief's role and home for a relaunch of ``session_title``, empty unless it is the registered chief.

    A recorded launch recipe replays without the ``ai c -F`` environment, so a relaunched
    chief would otherwise lose its role. The role is handed back only when this machine's
    validated chief home registers a chief whose agent name or tmux target is this very
    session; any other session, an unreadable registration or an unresolvable home gets
    nothing.
    """
    home = _registered_chief_home(session_title, None, None)
    return {FM_HOME_ENV: str(home), ROLE_ENV: ROLE} if home is not None else {}


def is_registered_chief(name: str, fm_home: str | None = None, machine_key: str | None = None) -> bool:
    """Whether this machine's validated chief home registers ``name`` as its chief's agent or tmux target."""
    return _registered_chief_home(name, fm_home, machine_key) is not None


def _registered_chief_home(name: str, fm_home: str | None, machine_key: str | None) -> Path | None:
    try:
        home = resolve_chief_home(fm_home, machine_key)
        validate_chief_home(home)
        registration = read_registration(home)
    except FirstmateError:
        return None
    record = registration or {}
    agent = str(record.get("native_agent_name") or "")
    if not agent:
        return None
    target = str(record.get("tmux_target") or "")
    return home if name in {item for item in (agent, target, f"c-{agent}", f"c-r-{agent}") if item} else None


def tmux_has_session(target: str) -> bool:
    """Whether a tmux session named exactly ``target`` exists (False without tmux)."""
    if not target or tmux_binary.which() is None:
        return False
    try:
        result = subprocess.run(tmux_binary.argv("has-session", "-t", f"={target}"), capture_output=True, check=False)
    except OSError:
        return False
    return result.returncode == 0


def registration_is_live(registration: dict | None, has_session: Callable[[str], bool] | None = None) -> bool:
    """A registration is live when its recorded tmux target still exists.

    A bare-mode chief records no tmux target and is therefore never reported live: the
    launcher cannot tell, so it does not claim to. The probe is resolved at call time
    (not bound as a default) so a test can replace ``tmux_has_session`` on the module.
    """
    if not registration:
        return False
    target = registration.get("tmux_target") or ""
    probe = has_session or tmux_has_session
    return bool(target) and probe(target)


def _write_private_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    replace_file(tmp, path)


def write_registration(
    home: Path,
    *,
    native_agent_name: str,
    tmux_target: str,
    machine_key: str,
    machine_name: str,
    launch_cwd: str,
    instance_key_prefix: str,
    now: datetime | None = None,
) -> dict:
    """Record this launch in the registry and the registration file; return the registration.

    ``registry.json`` keeps its ``vp_sessions`` and any unknown fields; the chief fields are
    replaced and ``chief_generation`` / ``chief_routes.route_revision`` are incremented so a
    stale reader can tell it is stale.
    """
    stamp = (now or datetime.now(UTC)).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    # <session>@<host>: the only session identifier the registry's readers accept.
    session = f"{native_agent_name}@{machine_name}"
    # The save must follow the load it changed, so both happen under the writers' lock.
    with _registry_lock(home):
        registry = _read_json_object(registry_path(home), "chief registry") or {}
        generation = int(registry.get("chief_generation") or 0) + 1
        # Narrow once into a local: two separate ``.get`` calls are two separate
        # expressions, so neither the reader nor the type checker can tell that the
        # ``isinstance`` guard applies to the value actually used.
        stored_routes = registry.get("chief_routes")
        routes: dict = stored_routes if isinstance(stored_routes, dict) else {}
        registry.update(
            {
                "schema_version": REGISTRY_SCHEMA_VERSION,
                "firstmate_session": session,
                "machine_key": machine_key,
                "machine_name": machine_name,
                "chief_instance_key": f"{instance_key_prefix}/{machine_key}",
                "chief_home": str(home),
                "launch_cwd": launch_cwd,
                "chief_generation": generation,
                "chief_routes": {
                    "route_revision": int(routes.get("route_revision") or 0) + 1,
                    "native_agent_name": native_agent_name,
                    # Mail and typed-input routes are configured by their own provisioning;
                    # unknown here, and never invented.
                    "agent_mail": routes.get("agent_mail"),
                    "fm_send": routes.get("fm_send"),
                },
            }
        )
        registry.setdefault("vp_sessions", [])
        _write_private_json(registry_path(home), registry)

    registration = {
        "schema_version": REGISTRATION_SCHEMA_VERSION,
        "session": session,
        "native_agent_name": native_agent_name,
        "tmux_target": tmux_target,
        "machine_key": machine_key,
        "machine_name": machine_name,
        "chief_generation": generation,
        "launch_cwd": launch_cwd,
        "launcher_pid": os.getpid(),
        "registered_at": stamp,
    }
    _write_private_json(registration_path(home), registration)
    return registration
