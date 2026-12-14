"""The optional Dolt server and wake sidecar a session launch ensures before it starts."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypeGuard

from .. import config as _config
from .. import output as _out
from .. import retry as _retry
from ..config import load_config
from ..output import Tag
from ..session_launch import terminal as _terminal


def _dolt_server_script() -> Path | None:
    """Locate the environment's dolt_server.py without hardcoding a cross-repo path.

    Most sessions launch into a repo that is NOT the one shipping the script, so a
    bare cwd-relative lookup only ever fires inside that repository itself.
    Deliberately config.toml-driven, not env-var-driven: ``load_config()`` is
    re-read from disk on every call, so editing ``[dolt_server] script_path`` (or
    ``[project] projects_dir``, which ``_find_project_dir`` already reads) takes
    effect on the next launch -- no CC session or agent needs to restart to pick
    up the change, which an env var would require.

    Checked in order: an explicit ``[dolt_server] script_path`` override, the
    ``[project] environment_repo`` checkout under ``[project] projects_dir`` (default
    ``~/projects``), then a source checkout that vendors its own copy (resolved from cwd).
    """
    configured = load_config().get("dolt_server", {}).get("script_path")
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip()).expanduser()
    for root in _terminal._environment_roots():
        script = root / "scripts" / "dolt_server.py"
        if script.is_file():
            return script
    return None


def _ensure_dolt_server() -> None:
    """Run the optional local Dolt supervisor before a real session launch.

    The supervisor is advisory by design: it reports healthy, restarted, or the
    visible embedded fallback itself and always permits the requested session.
    Its output is relayed as ``[dolt_server]`` lines rather than inherited, so a
    child's ``dolt_server: healthy`` never reaches the terminal untagged.

    The wait is bounded under ``[retry.dolt_server]``. Stopping the ensure stops only this
    wait: a server it asked the unit manager to start keeps starting, and the launch
    continues as it does when the supervisor reports its embedded fallback.
    """
    script = _dolt_server_script()
    if script is None:
        return

    def attempt(current: _retry.Attempt) -> None:
        try:
            _out.run_relayed(
                Tag.DOLT_SERVER,
                "ensure",
                [sys.executable, str(script), "ensure", "--repo", str(Path.cwd())],
                check=False,
                timeout=current.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise _DoltEnsureTimeoutError(
                f"the Dolt server ensure did not finish within {current.timeout:g} s"
            ) from exc

    try:
        _retry.run("dolt_server", attempt, transient=lambda exc: isinstance(exc, _DoltEnsureTimeoutError))
    except _retry.RetryExhaustedError as exc:
        _out.error(Tag.DOLT_SERVER, "ensure", f"{exc}; launch continues")


class _DoltEnsureTimeoutError(Exception):
    """The Dolt supervisor's ensure did not answer within its attempt's timeout."""


def _sidecar_unit_manager_available() -> bool:
    """Return whether this platform can host the supported machine sidecar unit."""
    if sys.platform == "win32":
        return False
    if sys.platform == "darwin":
        return shutil.which("launchctl") is not None
    if sys.platform.startswith("linux"):
        return shutil.which("systemctl") is not None
    return False


_ENSURE_ACTIONS = frozenset({"skipped", "none", "started", "failed"})


def _is_ensure_shape(result: object) -> TypeGuard[dict[str, str]]:
    """Whether ``result`` is the frozen ``agent-wake service ensure --json`` object."""
    return (
        isinstance(result, dict)
        and result.keys() == {"action", "reason", "unit"}
        and isinstance(result["action"], str)
        and result["action"] in _ENSURE_ACTIONS
        and isinstance(result["reason"], str)
        and isinstance(result["unit"], str)
    )


def _ensure_wake_sidecar(config: dict) -> None:
    """Ask agent-wake to idempotently ensure its installed machine unit."""
    if not _sidecar_unit_manager_available():
        return
    agent_wake = _terminal._agent_wake()
    if agent_wake is None:
        if _config.get_sidecar_config(config)["enabled"]:
            _out.warning(
                Tag.DAEMON,
                "ensure",
                f"wake sidecar unavailable: agent-wake is not on PATH; install it with {_terminal.agent_wake_install_command()}; launch continues",
            )
        return

    try:
        completed = _terminal._run_wake_sidecar(agent_wake, "ensure")
    except _retry.RetryExhaustedError as exc:
        _out.error(Tag.DAEMON, "ensure", f"wake sidecar failed: {exc}; launch continues")
        return
    except OSError as exc:
        _out.error(Tag.DAEMON, "ensure", f"wake sidecar failed: {exc}; launch continues")
        return

    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError:
        result = None
    if not _is_ensure_shape(result):
        _out.error(Tag.DAEMON, "ensure", "wake sidecar failed: invalid ensure response; launch continues")
        return
    action = result["action"]
    reason = result["reason"]

    if completed.returncode != 0 or action == "failed":
        _out.error(Tag.DAEMON, "ensure", f"wake sidecar failed: {reason}; launch continues")
    elif action == "started":
        _out.emit(Tag.DAEMON, "ensure", "wake sidecar started", err=True)
    elif action == "skipped" and reason == "unit-not-installed":
        try:
            shown = _terminal._run_wake_sidecar(agent_wake, "show")
            effective = json.loads(shown.stdout)
            if (
                shown.returncode != 0
                or not isinstance(effective, dict)
                or not isinstance(effective.get("enabled"), bool)
                or effective.get("mode") not in {"machine", "session", "both"}
            ):
                raise ValueError("invalid wake service mode")
            if effective["enabled"] and effective.get("mode") in {"machine", "both"}:
                _out.warning(Tag.DAEMON, "ensure", "wake machine service is not installed; launch continues")
        except (OSError, _retry.RetryExhaustedError, ValueError, TypeError):
            _out.warning(Tag.DAEMON, "ensure", "wake service mode unavailable; launch continues")
