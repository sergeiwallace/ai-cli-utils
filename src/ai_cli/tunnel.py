"""SSH tunnel (autossh) and CDP (Chrome DevTools Protocol) browser management.

Depends on: config.py, transport.py.
"""

import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import click
import psutil

from . import output as _out
from .atomic_file import replace_file
from .config import _pid_alive, get_remote_machine, get_xdg_data_home, get_xdg_state_home, resolve_base_dir
from .output import Tag, Untagged
from .transport import _is_vpn_active

_PROCESS_STATE_VERSION = 1
CDP_ATTESTATION_SCHEMA = "ai-cli-cdp-launch-v1"
CDP_DEFAULT_PROFILE_DIRECTORY = "Default"
CDP_PROFILE_SENTINEL_NAME = "ai-cli-cdp-sentinel"
CDP_START_REFUSAL_NAME = "cdp-start-refused.json"
_X11_SOCKET_DIR = Path("/tmp/.X11-unix")


@dataclass(frozen=True)
class _ManagedProcessIdentity:
    """Durable identity for one process created by this tool."""

    version: int
    pid: int
    create_time: float
    executable: str
    command: tuple[str, ...]
    port: int


def _capture_process_identity(pid: int, port: int) -> _ManagedProcessIdentity | None:
    try:
        process = psutil.Process(pid)
        create_time = process.create_time()
        executable = process.exe()
        command = tuple(process.cmdline())
    # SystemError: psutil on macOS can raise it reading a process's argv (sysctl
    # KERN_PROCARGS2). Without the argv there is no identity, so the tunnel is not recorded.
    except (OSError, psutil.Error, SystemError):
        return None
    if (
        pid <= 0
        or port <= 0
        or not isinstance(create_time, (int, float))
        or isinstance(create_time, bool)
        or not math.isfinite(create_time)
        or not executable
        or not command
        or not all(isinstance(part, str) for part in command)
    ):
        return None
    return _ManagedProcessIdentity(_PROCESS_STATE_VERSION, pid, create_time, executable, command, port)


_IDENTITY_CAPTURE_WINDOW_SECONDS = 2.0
_IDENTITY_CAPTURE_POLL_SECONDS = 0.02


def _capture_process_identity_after_exec(pid: int, port: int) -> _ManagedProcessIdentity | None:
    """Capture the identity once exec has finished: a process read right after Popen can report an empty argv."""
    deadline = time.monotonic() + _IDENTITY_CAPTURE_WINDOW_SECONDS
    while True:
        identity = _capture_process_identity(pid, port)
        if identity is not None or time.monotonic() >= deadline or not _pid_alive(pid):
            return identity
        time.sleep(_IDENTITY_CAPTURE_POLL_SECONDS)


def _write_process_identity(path: Path, pid: int, port: int) -> bool:
    identity = _capture_process_identity_after_exec(pid, port)
    if identity is None:
        return False
    payload = asdict(identity)
    payload["command"] = list(identity.command)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True))
        replace_file(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)
        return False
    return True


def _read_process_identity(path: Path, port: int) -> _ManagedProcessIdentity | None:
    try:
        payload = json.loads(path.read_text())
        command = payload["command"]
        if not isinstance(command, list):
            return None
        identity = _ManagedProcessIdentity(
            version=payload["version"],
            pid=payload["pid"],
            create_time=payload["create_time"],
            executable=payload["executable"],
            command=tuple(command),
            port=payload["port"],
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if (
        not isinstance(identity.version, int)
        or isinstance(identity.version, bool)
        or identity.version != _PROCESS_STATE_VERSION
        or not isinstance(identity.pid, int)
        or isinstance(identity.pid, bool)
        or identity.pid <= 0
        or not isinstance(identity.create_time, (int, float))
        or isinstance(identity.create_time, bool)
        or not math.isfinite(identity.create_time)
        or not isinstance(identity.executable, str)
        or not identity.executable
        or not identity.command
        or not all(isinstance(part, str) for part in identity.command)
        or not isinstance(identity.port, int)
        or isinstance(identity.port, bool)
        or identity.port != port
    ):
        return None
    return identity


def _matching_process(identity: _ManagedProcessIdentity) -> psutil.Process | None:
    """Revalidate every durable identity field immediately before use."""
    try:
        process = psutil.Process(identity.pid)
        if (
            process.create_time() != identity.create_time
            or process.exe() != identity.executable
            or tuple(process.cmdline()) != identity.command
        ):
            return None
    # SystemError: see _capture_process_identity. A process whose argv cannot be read is
    # not proven to be the recorded one, so it is never signalled.
    except (OSError, psutil.Error, SystemError):
        return None
    return process


def _registered_process(path: Path, port: int) -> tuple[_ManagedProcessIdentity, psutil.Process] | None:
    identity = _read_process_identity(path, port)
    if identity is None:
        return None
    process = _matching_process(identity)
    return (identity, process) if process is not None else None


def _cmd_tunnel_start(
    local_port: int, remote_port: int, *, forward: bool = True, config: dict, quiet: bool = False
) -> None:
    state_dir = get_xdg_state_home()
    pid_file = state_dir / f"tunnel-{local_port}.pid"
    if pid_file.exists():
        registered = _registered_process(pid_file, local_port)
        if registered is not None:
            if not quiet:
                _out.emit(
                    Tag.TUNNEL, "start", f"Tunnel already running: localhost:{local_port} (PID {registered[0].pid})"
                )
            return
        pid_file.unlink(missing_ok=True)

    autossh_bin = shutil.which("autossh")
    if not autossh_bin:
        _out.emit(
            Tag.TUNNEL,
            "start",
            "autossh not found. Install it first:\n  macOS:  brew install autossh\n  Linux:  apt install autossh",
            err=True,
        )
        sys.exit(1)

    remote_cfg = get_remote_machine(config)
    host = remote_cfg.get("host", "")
    user = remote_cfg.get("user", "ubuntu")
    if not host:
        _out.error(Tag.TUNNEL, "start", "[remote] host not set in ~/.config/ai-cli-utils/config.toml")
        sys.exit(1)
    # Use vpn_host when VPN is active — Tailscale becomes unreachable under VPN.
    vpn_host = remote_cfg.get("vpn_host", "") or host
    if vpn_host != host and _is_vpn_active():
        host = vpn_host

    direction = "-L" if forward else "-R"
    cmd = [
        autossh_bin,
        "-M",
        "0",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ExitOnForwardFailure=yes",
        "-N",
        direction,
        f"{remote_port}:127.0.0.1:{local_port}",
        f"{user}@{host}",
    ]
    proc = subprocess.Popen(cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    state_dir.mkdir(parents=True, exist_ok=True)
    if not _write_process_identity(pid_file, proc.pid, local_port):
        proc.terminate()
        _out.error(Tag.TUNNEL, "start", "could not capture tunnel process identity; tunnel was stopped")
        sys.exit(1)
    if not quiet:
        _out.emit(
            Tag.TUNNEL, "start", f"Tunnel started: localhost:{local_port} -> {host}:{remote_port} (PID {proc.pid})"
        )


def _ensure_nats_tunnel(config: dict) -> None:
    """Auto-start NATS tunnel if [messaging] tunnel_port is configured and tunnel isn't running."""
    tunnel_port = config.get("messaging", {}).get("tunnel_port")
    if not tunnel_port:
        return
    port = int(tunnel_port)
    # Check if already running before starting — no sleep needed if already up
    state_dir = get_xdg_state_home()
    pid_file = state_dir / f"tunnel-{port}.pid"
    already_running = False
    if pid_file.exists():
        already_running = _registered_process(pid_file, port) is not None
    try:
        _cmd_tunnel_start(port, port, forward=True, config=config, quiet=True)
    except SystemExit:
        return  # missing autossh or remote config — skip silently
    if not already_running:
        # Give SSH time to establish before dependent services try to connect.
        time.sleep(3)


def _cmd_tunnel_stop(local_port: int) -> None:
    state_dir = get_xdg_state_home()
    pid_file = state_dir / f"tunnel-{local_port}.pid"
    if not pid_file.exists():
        return
    identity = _read_process_identity(pid_file, local_port)
    pid_file.unlink(missing_ok=True)
    process = _matching_process(identity) if identity is not None else None
    if process is None:
        _out.emit(Tag.TUNNEL, "stop", f"Removed stale tunnel record: port {local_port}; no process was stopped")
        return
    process.terminate()
    _out.emit(Tag.TUNNEL, "stop", f"Tunnel stopped: port {local_port}")


def _cmd_tunnel_status() -> None:
    state_dir = get_xdg_state_home()
    pid_files = sorted(state_dir.glob("tunnel-*.pid"))
    if not pid_files:
        _out.emit(Tag.TUNNEL, "status", "No tunnels registered.")
        return
    for pid_file in pid_files:
        port = pid_file.stem[len("tunnel-") :]
        registered = _registered_process(pid_file, int(port))
        if registered is None:
            pid_file.unlink(missing_ok=True)
            _out.emit(Tag.TUNNEL, "status", f"port {port}: dead (stale record removed)")
            continue
        _out.emit(Tag.TUNNEL, "status", f"port {port}: PID {registered[0].pid} (alive)")


# --- CDP (Chrome DevTools Protocol) browser management ---


def _find_chrome_binary(config: dict) -> str | None:
    """Return path to a Chrome, Chromium or Microsoft Edge binary, or None if not found.

    Edge is last on every platform so a machine carrying both keeps its existing Chrome
    behaviour. It is a candidate at all because some managed endpoints ship Edge and no
    Chrome, and Edge is Chromium-derived: it takes the same launch flags and is found by
    the same `--remote-debugging-port` scan, so nothing downstream distinguishes them.

    `[cdp] binary_path` pins one binary and returns None when it is missing. `[cdp] binary_paths`
    is an ordered list: the first path that exists wins, so a host can prefer one build and keep
    another as the fallback. When neither key is set, or no listed path exists, auto-detection runs.
    """
    cdp_config = config.get("cdp", {})
    configured = cdp_config.get("binary_path", "")
    if configured:
        return str(configured) if Path(configured).exists() else None

    for ordered in cdp_config.get("binary_paths", []):
        candidate = Path(ordered).expanduser()
        if candidate.exists():
            return str(candidate)

    if sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    elif sys.platform == "win32":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ]
    else:
        candidates = [
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "microsoft-edge",
            "microsoft-edge-stable",
        ]

    for c in candidates:
        found = shutil.which(c)
        if found:
            return found
        if Path(c).exists():
            return c
    return None


def _find_chrome_pid_by_port(port: int) -> int | None:
    """Find a Chrome/Chromium process PID by its --remote-debugging-port argument."""
    flag = f"--remote-debugging-port={port}"
    # Each process's arguments are read here, not by process_iter, so a failing read skips that
    # process instead of ending the scan. psutil on macOS can raise SystemError reading another
    # process's arguments (sysctl KERN_PROCARGS2), not only AccessDenied.
    for proc in psutil.process_iter():
        try:
            if flag in proc.cmdline():
                return proc.pid
        except (psutil.Error, OSError, SystemError):
            continue
    return None


def _clear_stale_singleton_lock(user_data_dir: Path) -> bool:
    """Remove Chrome Singleton* lock artifacts if their owning PID is dead.

    Chrome's SingletonLock is a symlink named ``<host>-<pid>``. A lock left
    behind by a crashed or killed instance makes every new Chrome exit on
    startup, so the CDP port never opens. Only clears the lock when the PID is
    dead — a live instance keeps its lock untouched. Returns True if cleared.
    """
    lock = user_data_dir / "SingletonLock"
    if not lock.is_symlink():
        return False
    try:
        pid = int(str(lock.readlink()).rsplit("-", 1)[-1])
    except (OSError, ValueError):
        return False
    if _pid_alive(pid):
        return False
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        (user_data_dir / name).unlink(missing_ok=True)
    return True


def _port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """True if something is already listening on ``host:port``."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def _next_free_port(start: int, limit: int = 20) -> int | None:
    """First free port in ``[start, start+limit)``, or ``None`` if all are taken."""
    for candidate in range(start, start + limit):
        if not _port_in_use(candidate):
            return candidate
    return None


def _linux_display_env(x11_socket_dir: Path | None = None) -> dict[str, str]:
    """Resolve the active desktop session's display vars for a Chrome subprocess.

    ``ai cdp start`` is often invoked from a process (an agent tool shell, a cron
    job, a non-interactive SSH session) that lacks ``WAYLAND_DISPLAY``/``DISPLAY``/
    ``XAUTHORITY`` even though a real graphical session is running for this user.
    Without them, Chrome's Ozone platform auto-detection falls back to X11, finds
    no ``$DISPLAY``, and exits immediately -- the CDP port never opens, independent
    of retry duration (KC-qx6). Only fill in what is genuinely missing from the
    caller's own environment; never override an explicit value.

    Returns an empty dict off Linux, and the early return is load-bearing rather
    than tidiness. ``_cmd_cdp_start`` calls this unconditionally, and
    ``os.getuid`` does not exist on Windows -- so ``ai cdp start`` died there with
    ``AttributeError: module 'os' has no attribute 'getuid'`` before Chrome was ever
    launched. Everything composed below is Linux-only by construction anyway
    (``XDG_RUNTIME_DIR``, Wayland sockets, X11 display sockets, Xauthority files,
    and the session D-Bus socket), so there is nothing here for another platform to
    want: on macOS it was additionally handing Chrome a ``/run/user/<uid>`` path
    that does not exist and a ``DISPLAY`` that means nothing.
    """
    if not sys.platform.startswith("linux"):
        return {}

    env: dict[str, str] = {}
    runtime_path = resolve_base_dir("XDG_RUNTIME_DIR", Path(f"/run/user/{os.getuid()}"))
    env.setdefault("XDG_RUNTIME_DIR", str(runtime_path))

    if not os.environ.get("WAYLAND_DISPLAY", "").strip():
        if (runtime_path / "wayland-0").exists():
            env["WAYLAND_DISPLAY"] = "wayland-0"
        else:
            wayland_sockets = sorted(p.name for p in runtime_path.glob("wayland-*") if not p.name.endswith(".lock"))
            if wayland_sockets:
                env["WAYLAND_DISPLAY"] = wayland_sockets[0]

    if not os.environ.get("DISPLAY", "").strip():
        x11_dir = x11_socket_dir if x11_socket_dir is not None else _X11_SOCKET_DIR
        display = ":0"
        if not (x11_dir / "X0").exists() and x11_dir.is_dir():
            x11_nums = sorted(
                (int(p.name[1:]), p.name[1:]) for p in x11_dir.glob("X*") if len(p.name) > 1 and p.name[1:].isdigit()
            )
            if x11_nums:
                display = f":{x11_nums[0][1]}"
        env["DISPLAY"] = display

    if not os.environ.get("XAUTHORITY", "").strip():
        xauth_candidates = sorted(runtime_path.glob(".mutter-Xwaylandauth.*")) or sorted(runtime_path.glob("xauth_*"))
        if xauth_candidates:
            env["XAUTHORITY"] = str(xauth_candidates[0])
        elif (Path.home() / ".Xauthority").is_file():
            env["XAUTHORITY"] = str(Path.home() / ".Xauthority")

    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip() and (runtime_path / "bus").exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_path / 'bus'}"

    return env


_COOKIE_BACKUP_KEEP = 7
_SECRET_SERVICE_PROBE_TIMEOUT = 5.0


def _keyring_problem(env: dict[str, str]) -> str | None:
    """Return why Chrome could not read its cookie key on this Linux session, else None.

    Chrome keeps the key that encrypts a profile's cookies in the session secret service.
    A launch that cannot reach it (no session bus, a locked or absent default collection)
    cannot decrypt the cookies already on disk and discards every one of them, which signs
    the user out of every site. A fresh start must therefore fail closed with the cause.
    """
    runtime = Path(env.get("XDG_RUNTIME_DIR") or os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    bus = env.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if not bus and not (runtime / "bus").exists():
        return f"the session bus is not reachable (no DBUS_SESSION_BUS_ADDRESS and no {runtime / 'bus'})"
    busctl = shutil.which("busctl")
    if busctl is None:
        return None
    probe_env = {**os.environ, **env}
    try:
        result = subprocess.run(
            [
                busctl,
                "--user",
                "get-property",
                "org.freedesktop.secrets",
                "/org/freedesktop/secrets/aliases/default",
                "org.freedesktop.Secret.Collection",
                "Locked",
            ],
            capture_output=True,
            text=True,
            timeout=_SECRET_SERVICE_PROBE_TIMEOUT,
            env=probe_env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"the secret service did not answer ({type(exc).__name__})"
    if result.returncode != 0:
        return "the default secret collection is not available on the session bus"
    if result.stdout.split()[-1:] == ["true"]:
        return "the default secret collection is locked"
    return None


def _record_start_refusal(state_dir: Path, problem: str) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        record = {"refused_at": datetime.now(UTC).isoformat(), "cause": problem}
        (state_dir / CDP_START_REFUSAL_NAME).write_text(json.dumps(record), encoding="utf-8")
    except OSError:
        pass


def _clear_start_refusal(state_dir: Path) -> None:
    (state_dir / CDP_START_REFUSAL_NAME).unlink(missing_ok=True)


def _snapshot_profile_cookies(user_data_dir: Path, profile_name: str, backup_root: Path) -> Path | None:
    """Copy the profile's cookie store and key metadata aside before a start, keeping the newest few."""
    sources = [user_data_dir / profile_name / "Cookies", user_data_dir / profile_name / "Network" / "Cookies"]
    present = [src for src in sources if src.is_file()]
    if not present:
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backup_root / stamp
    try:
        target.mkdir(parents=True, exist_ok=True)
        for src in present:
            shutil.copy2(src, target / ("Network-Cookies" if src.parent.name == "Network" else "Cookies"))
        local_state = user_data_dir / "Local State"
        if local_state.is_file():
            shutil.copy2(local_state, target / "Local State")
        for stale in sorted(p for p in backup_root.iterdir() if p.is_dir())[:-_COOKIE_BACKUP_KEEP]:
            shutil.rmtree(stale, ignore_errors=True)
    except OSError:
        return None
    return target


def cdp_attestation_path(state_dir: Path, port: int) -> Path:
    """Return the path to the ``ai-cli-cdp-launch-v1`` attestation file for *port*."""
    return state_dir / f"cdp-{port}.attestation.json"


def _validate_profile_directory(raw: str) -> str:
    """Validate that a Chrome profile directory is a single direct child name."""
    if not isinstance(raw, str) or not raw or raw in {".", ".."} or "/" in raw or "\\" in raw:
        raise ValueError(
            f"invalid CDP profile directory {raw!r}: must be a single direct child name without path separators"
        )
    return raw


def _resolve_cdp_profile_paths(
    cdp_cfg: dict, profile_directory: str | None, *, profile: str | None = None
) -> tuple[Path, str, Path, Path]:
    """Resolve and validate canonical user-data-dir, active profile directory, and sentinel path."""
    if "profile_dir" in cdp_cfg:
        raw_user_data_dir = Path(cdp_cfg["profile_dir"]).expanduser()
    else:
        raw_user_data_dir = get_xdg_data_home() / "chrome-profiles" / "automation"
    if profile is not None:
        raw_user_data_dir = raw_user_data_dir.with_name(f"{raw_user_data_dir.name}-{profile}")
    if raw_user_data_dir.is_symlink():
        raise ValueError(f"CDP user-data directory must not be a symlink: {raw_user_data_dir}")
    raw_user_data_dir.mkdir(parents=True, exist_ok=True)
    user_data_dir = raw_user_data_dir.resolve()
    raw_profile = (
        profile_directory
        if profile_directory is not None
        else cdp_cfg.get("profile_directory", CDP_DEFAULT_PROFILE_DIRECTORY)
    )
    profile_name = _validate_profile_directory(raw_profile)
    profile_path = user_data_dir / profile_name
    if profile_path.is_symlink():
        raise ValueError(f"CDP profile directory must not be a symlink: {profile_path}")
    profile_path.mkdir(parents=True, exist_ok=True)
    if profile_path.resolve() != profile_path:
        raise ValueError(f"CDP profile directory must resolve directly under user-data-dir: {profile_path}")
    sentinel_path = profile_path / CDP_PROFILE_SENTINEL_NAME
    if sentinel_path.is_symlink():
        raise ValueError(f"CDP profile sentinel must not be a symlink: {sentinel_path}")
    return user_data_dir, profile_name, profile_path, sentinel_path


def _write_profile_sentinel(sentinel_path: Path, *, port: int, profile_directory: str) -> bool:
    """Atomically write a per-launch sentinel file inside the active Chrome profile directory."""
    payload = {
        "launched_at": datetime.now(UTC).isoformat(),
        "nonce": secrets.token_hex(16),
        "port": port,
        "profile_directory": profile_directory,
        "schema": CDP_ATTESTATION_SCHEMA,
    }
    temporary = sentinel_path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        replace_file(temporary, sentinel_path)
    except OSError:
        temporary.unlink(missing_ok=True)
        return False
    return True


def _capture_process_started_at(pid: int) -> str:
    """Capture the process start timestamp matching local ``ps -o lstart=`` on POSIX."""
    try:
        create_time = psutil.Process(pid).create_time()
        if isinstance(create_time, (int, float)) and not isinstance(create_time, bool) and math.isfinite(create_time):
            if os.name == "posix":
                return time.ctime(int(create_time))
            return datetime.fromtimestamp(create_time, tz=UTC).isoformat()
    except (OSError, psutil.Error, ValueError, OverflowError):
        pass
    return datetime.now(UTC).isoformat()


def _read_cdp_browser_product(response: object, chrome_binary: str) -> str:
    """Extract the browser product string from ``/json/version`` or fall back to binary basename."""
    reader = getattr(response, "read", None)
    if callable(reader):
        try:
            raw = reader()
            if isinstance(raw, (bytes, bytearray)):
                payload = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(payload, dict):
                    product = payload.get("Browser")
                    if isinstance(product, str) and product.strip():
                        return product.strip()
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    return Path(chrome_binary).name


def _write_cdp_attestation(
    path: Path,
    *,
    port: int,
    pid: int,
    browser_product: str,
    user_data_dir: Path,
    profile_directory: str,
    profile_sentinel_path: Path,
    process_started_at: str,
) -> bool:
    """Atomically write an ``ai-cli-cdp-launch-v1`` attestation record for a launched browser."""
    payload = {
        "browser_product": browser_product,
        "endpoint_host": "127.0.0.1",
        "pid": pid,
        "port": port,
        "process_started_at": process_started_at,
        "profile_directory": profile_directory,
        "profile_sentinel_path": str(profile_sentinel_path),
        "schema": CDP_ATTESTATION_SCHEMA,
        "user_data_dir": str(user_data_dir),
    }
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        replace_file(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)
        return False
    return True


def read_cdp_attestation(port: int, *, state_dir: Path | None = None) -> dict | None:
    """Read and return a valid ``ai-cli-cdp-launch-v1`` attestation dict for *port*, or ``None``."""
    base_dir = get_xdg_state_home() if state_dir is None else state_dir
    path = cdp_attestation_path(base_dir, port)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != CDP_ATTESTATION_SCHEMA:
        return None
    return payload


def _cmd_cdp_start(
    port: int,
    incognito: bool,
    config: dict,
    tunnel: bool = False,
    forward: bool = False,
    *,
    profile_directory: str | None = None,
    profile: str | None = None,
) -> None:
    state_dir = _cdp_state_dir(profile)
    pid_file = state_dir / f"cdp-{port}.pid"
    attestation_file = cdp_attestation_path(state_dir, port)

    if pid_file.exists():
        registered = _registered_process(pid_file, port)
        if registered is not None:
            _out.emit(Tag.TUNNEL, "start", f"CDP already running on port {port} (PID {registered[0].pid})")
            return
        pid_file.unlink(missing_ok=True)
        attestation_file.unlink(missing_ok=True)

    # If the requested port is held by a process we don't track (a foreign Chrome or
    # any other app, or an untracked instance), don't fight it — auto-increment to
    # the next free port so a clean automation Chrome can still come up. Our own
    # tracked instance was already handled (and reused) by the pid_file check above.
    if _port_in_use(port):
        free_port = _next_free_port(port + 1)
        if free_port is None:
            _out.emit(
                Tag.TUNNEL,
                "start",
                f"Port {port} is in use and no free port was found in "
                f"{port + 1}-{port + 20}. Stop the holder or pass a different --port.",
                err=True,
            )
            sys.exit(1)
        _out.emit(
            Tag.TUNNEL, "start", f"Port {port} is in use by another process — starting CDP on {free_port} instead."
        )
        port = free_port
        pid_file = state_dir / f"cdp-{port}.pid"
        attestation_file = cdp_attestation_path(state_dir, port)

    chrome = _find_chrome_binary(config)
    if not chrome:
        _out.emit(
            Tag.TUNNEL,
            "start",
            "Chrome, Chromium or Microsoft Edge not found. Install one or set [cdp] binary_path in config.",
            err=True,
        )
        sys.exit(1)

    cdp_cfg = config.get("cdp", {})
    try:
        user_data_dir, profile_name, _profile_path, sentinel_path = _resolve_cdp_profile_paths(
            cdp_cfg, profile_directory, profile=profile
        )
    except (ValueError, OSError) as exc:
        _out.error(Tag.TUNNEL, "start", str(exc))
        sys.exit(1)
    launch_env = _linux_display_env()
    if sys.platform.startswith("linux") and cdp_cfg.get("keyring_preflight", True):
        if (user_data_dir / profile_name / "Cookies").exists() or (user_data_dir / profile_name / "Network").exists():
            problem = _keyring_problem(launch_env)
            if problem:
                _record_start_refusal(state_dir, problem)
                _out.error(
                    Tag.TUNNEL,
                    "start",
                    f"refusing to start Chrome: {problem}. Chrome would discard every cookie it cannot "
                    "decrypt and sign the profile out of every site. Fix the session, then run the command again.",
                )
                sys.exit(1)
    _clear_start_refusal(state_dir)
    _snapshot_profile_cookies(user_data_dir, profile_name, state_dir / "cookie-backups")
    _clear_stale_singleton_lock(user_data_dir)
    if not _write_profile_sentinel(sentinel_path, port=port, profile_directory=profile_name):
        _out.error(Tag.TUNNEL, "start", f"could not write CDP profile sentinel at {sentinel_path}")
        sys.exit(1)

    chrome_args = [
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        f"--profile-directory={profile_name}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-default-apps",
        # Chromium and Edge 111+ reject a DevTools WebSocket handshake whose Origin header is
        # not explicitly allowed. The server answers HTTP 403, but a client that does not
        # surface the upgrade status just waits, so the rejection often presents as a hang.
        # tests/test_cdp.py::TestCdpEdgeRealBoundary proves both on a real Edge. The wildcard is bounded
        # by the port itself: --remote-debugging-port binds loopback only, so reaching this
        # endpoint already requires local access.
        "--remote-allow-origins=*",
    ]
    if incognito:
        chrome_args.append("--incognito")
    elif cdp_cfg.get("restore_session", True):
        chrome_args.append("--restore-last-session")
    password_store = cdp_cfg.get("password_store")
    if password_store:
        chrome_args.append(f"--password-store={password_store}")

    state_dir.mkdir(parents=True, exist_ok=True)
    pid: int | None = None

    if sys.platform == "darwin":
        # On macOS, launching the binary directly trampolines into the existing
        # Chrome process (Chrome's process model reuses its running instance),
        # so the CDP port never opens. Use `open -na` to force a new app instance.
        _app_dir = next((p for p in Path(chrome).parts if p.endswith(".app")), None)
        _app_name = _app_dir[:-4] if _app_dir else "Google Chrome"
        _out.run_relayed(Tag.CDP, "start", ["open", "-na", _app_name, "--args", *chrome_args], check=False)
    else:
        popen_env = None
        if sys.platform.startswith("linux"):
            chrome_args.append(f"--class={cdp_cfg.get('wm_class', 'cdp-chrome')}")
            popen_env = {**os.environ, **launch_env}
        proc = subprocess.Popen(
            [chrome, *chrome_args],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=popen_env,
        )
        pid = proc.pid
        if not _write_process_identity(pid_file, pid, port):
            exit_code = proc.poll()
            if exit_code is None:
                try:
                    exit_code = proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    exit_code = None
            proc.terminate()
            detail = "could not capture CDP process identity; browser was stopped"
            if isinstance(exit_code, int):
                detail += f" (browser exited with status {exit_code})"
            if exit_code == 0:
                detail += (
                    "; it handed off to a Chrome already running on this profile, "
                    "so stop that Chrome or start with a different profile"
                )
            if popen_env is not None:
                display_summary = ", ".join(
                    f"{key}={popen_env.get(key) or '<unset>'}"
                    for key in ("WAYLAND_DISPLAY", "DISPLAY", "XDG_RUNTIME_DIR", "XAUTHORITY")
                )
                detail += f" [env: {display_summary}; pass WAYLAND_DISPLAY/DISPLAY explicitly if needed]"
            _out.error(Tag.TUNNEL, "start", detail)
            sys.exit(1)

    url = f"http://localhost:{port}/json/version"
    deadline = time.monotonic() + 5.0
    ready = False
    browser_product = Path(chrome).name
    while time.monotonic() < deadline:
        try:
            response = urllib.request.urlopen(url, timeout=0.5)
            browser_product = _read_cdp_browser_product(response, chrome)
            ready = True
            break
        except Exception:
            time.sleep(0.25)

    if sys.platform == "darwin":
        pid = _find_chrome_pid_by_port(port)
        if pid is not None:
            _write_process_identity(pid_file, pid, port)

    if pid is not None:
        if not _write_cdp_attestation(
            attestation_file,
            port=port,
            pid=pid,
            browser_product=browser_product,
            user_data_dir=user_data_dir,
            profile_directory=profile_name,
            profile_sentinel_path=sentinel_path,
            process_started_at=_capture_process_started_at(pid),
        ):
            _out.error(Tag.TUNNEL, "start", f"could not write CDP launch attestation at {attestation_file}")
    else:
        attestation_file.unlink(missing_ok=True)

    if ready:
        _out.emit(Tag.TUNNEL, "start", f"CDP ready at localhost:{port} (profile {profile_name})")
    else:
        suffix = f" (PID {pid})" if pid is not None else ""
        _out.emit(Tag.TUNNEL, "start", f"CDP started{suffix} — endpoint not yet responding on port {port}")

    if tunnel:
        _cmd_tunnel_start(port, port, forward=forward, config=config)


def _cdp_state_dir(profile: str | None) -> Path:
    state_dir = get_xdg_state_home()
    return state_dir if profile is None else state_dir / f"cdp-profile-{profile}"


def _cmd_cdp_stop(port: int, tunnel: bool = False, *, profile: str | None = None) -> None:
    state_dir = _cdp_state_dir(profile)
    pid_file = state_dir / f"cdp-{port}.pid"
    attestation_file = cdp_attestation_path(state_dir, port)
    if not pid_file.exists():
        attestation_file.unlink(missing_ok=True)
        _out.emit(Tag.TUNNEL, "stop", f"No CDP process registered on port {port}.")
        return
    identity = _read_process_identity(pid_file, port)
    pid_file.unlink(missing_ok=True)
    attestation_file.unlink(missing_ok=True)
    process = _matching_process(identity) if identity is not None else None
    if process is None:
        _out.emit(Tag.TUNNEL, "stop", f"Removed stale CDP record: port {port}; no process was stopped")
    else:
        process.terminate()
        _out.emit(Tag.TUNNEL, "stop", f"CDP stopped: port {port}")
    if tunnel:
        _cmd_tunnel_stop(port)


def _cmd_cdp_status(*, as_json: bool = False, profile: str | None = None, port: int | None = None) -> None:
    state_dir = _cdp_state_dir(profile)
    pid_files = sorted(state_dir.glob(f"cdp-{port if port is not None else '*'}.pid"))
    if as_json:
        records: list[dict] = []
        for pid_file in pid_files:
            port_text = pid_file.stem[len("cdp-") :]
            port_num = int(port_text)
            registered = _registered_process(pid_file, port_num)
            if registered is None:
                pid_file.unlink(missing_ok=True)
                cdp_attestation_path(state_dir, port_num).unlink(missing_ok=True)
                continue
            attestation = read_cdp_attestation(port_num, state_dir=state_dir)
            if attestation is not None and attestation.get("pid") == registered[0].pid:
                records.append(attestation)
        _out.raw(Untagged.JSON, json.dumps(records, indent=2, sort_keys=True))
        return
    if not pid_files:
        _out.emit(Tag.TUNNEL, "status", "No CDP processes registered.")
        return
    for pid_file in pid_files:
        port_text = pid_file.stem[len("cdp-") :]
        port_num = int(port_text)
        registered = _registered_process(pid_file, port_num)
        if registered is None:
            pid_file.unlink(missing_ok=True)
            cdp_attestation_path(state_dir, port_num).unlink(missing_ok=True)
            _out.emit(Tag.TUNNEL, "status", f"port {port_text}: stale record")
            continue
        attestation = read_cdp_attestation(port_num, state_dir=state_dir)
        profile_suffix = ""
        if attestation is not None and attestation.get("pid") == registered[0].pid:
            profile_name = attestation.get("profile_directory")
            if isinstance(profile_name, str) and profile_name:
                profile_suffix = f" profile={profile_name}"
        _out.emit(Tag.TUNNEL, "status", f"port {port_text}: PID {registered[0].pid} (alive){profile_suffix}")


def _cdp_profile_name(_ctx: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    if value is None:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise click.BadParameter("use only letters, digits, underscores and hyphens")
    return value.lower()


_cdp_profile_option = click.option(
    "-P",
    "--profile",
    metavar="NAME",
    callback=_cdp_profile_name,
    help="Select a named CDP profile (case-insensitive)",
)
