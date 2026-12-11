"""The launch-time install check: installed version, editable checkout sync, background upgrade and launch reason."""

import contextlib
import json
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import MutableMapping
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

from .. import config as _config
from .. import iterm2_restore as _iterm2_restore
from .. import launch_reporter as _launch_reporter
from .. import self_update as _self_update
from .. import tmux_setup as _tmux_setup
from ..client_checkout import ClientCheck, ClientState, sync_client_checkout
from ..launch_reporter import InstallOrigin
from ..session_launch import engine_command as _engine_command


def _launch_mode_label(*, remote: bool, bare: bool) -> str:
    """The ``(local, tmux)`` part of the first launch line, before tmux is resolved.

    The line is printed before the tmux preflight runs, so it can only predict. It
    predicts from what is already settled without starting tmux: an explicit bare
    request, and Windows with no tmux on PATH, which ``_session_launch._do_session_launch`` turns into
    a bare launch without a further notice. Saying ``tmux`` there was the only mode
    statement such a launch made, and it was wrong. Where the preflight degrades to
    bare later on another platform, it says so in its own warning.
    """
    where = "remote" if remote else "local"
    if not bare and not remote and sys.platform == "win32" and not _tmux_setup.tmux_present():
        bare = True
    return f"{where}, {'bare' if bare else 'tmux'}"


_LAUNCH_REEXEC_ENV = "AI_CLI_LAUNCH_REEXEC"


_LAUNCH_VERSION_CHECK_TIMEOUT = 3.0


def _check_launch_install(config: dict, stamp_file: Path | None) -> _self_update._InstallCheck:
    """Bound the read-only check. The daemon reader can neither install nor keep the launcher alive."""
    result: Future[_self_update._InstallCheck] = Future()

    def read() -> None:
        try:
            version = _pkg_version_string()
            changed_source = (
                _self_update._changed_install_source(config, stamp_file, version) if stamp_file is not None else None
            )
            result.set_result(_self_update._InstallCheck(version, changed_source))
        except Exception as exc:
            result.set_exception(exc)

    threading.Thread(target=read, daemon=True).start()
    return result.result(timeout=_LAUNCH_VERSION_CHECK_TIMEOUT)


def trigger_background_update():
    if _self_update._auto_update_skipped():
        return
    state_file = _config.get_xdg_state_home() / "update_check.json"
    now = time.time()
    if state_file.exists():
        with contextlib.suppress(Exception):
            state = json.loads(state_file.read_text())
            if now - state.get("last_checked", 0) < 3600 * 24:
                return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_checked": now}))
    uv_bin = shutil.which("uv")
    if not uv_bin:
        # Warn but do not raise. This is an unrequested background check firing during
        # some other command, so a hard failure here would kill the foreground command
        # the user actually asked for (a past bug: bare "uv" + Popen without a shell
        # -> Windows CreateProcess raises FileNotFoundError -> `ai c 1` traceback).
        # Silent-skip would hide a permanently broken auto-updater, so warn on stderr.
        _launch_reporter.active().warning("update", "'uv' not found on PATH — skipping background update check.")
        return
    # Pass the resolved absolute path, not the bare name — see above.
    upgrade_cmd = [uv_bin, "tool", "upgrade", "ai-cli-utils"]
    if _self_update._should_use_uv_link_mode_copy(uv_bin):
        upgrade_cmd.append("--link-mode=copy")
    try:
        subprocess.Popen(
            upgrade_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        # Same reasoning: report, never propagate, so the foreground command survives.
        _launch_reporter.active().warning("update", f"background update check failed to launch: {exc}")


def _pkg_version_string() -> str:
    try:
        from importlib.metadata import version as _pkg_version

        return _pkg_version("ai-cli-utils")
    except Exception:
        return "unknown"


_INHERITED_LAUNCH_REASON_VAR = _iterm2_restore.INHERITED_LAUNCH_REASON_VAR


def _take_launch_reason(env: "MutableMapping[str, str]") -> str:
    """Remove the launch reason from ``env`` and return it when it was set for this launch.

    A relaunch hands ``ai c`` its reason in the environment of that one command
    (``AI_CLI_LAUNCH_REASON=<cause> ai c ...``, as ``ai iterm2 restore`` types it). A session
    hands its reason to its first agent the same way, marked with
    ``AI_CLI_INHERITED_LAUNCH_REASON``, so an ``ai c`` run from inside that session sees a
    reason equal to the mark and starts fresh. Both are removed, so nothing this launch
    starts, the tmux server included, inherits either.
    """
    reason = env.pop(_engine_command._LAUNCH_REASON_VAR, "")
    inherited = env.pop(_INHERITED_LAUNCH_REASON_VAR, None)
    return "" if inherited is not None and reason == inherited else reason


def _launch_install_origin() -> InstallOrigin:
    """Classify installation origin only when the available evidence supports it."""
    venv = _self_update._running_uv_tool_venv()
    if venv is not None and _self_update._install_is_editable(venv):
        return InstallOrigin.EDITABLE_CHECKOUT
    # An ordinary copied environment may have come from PyPI, another index, a
    # wheel, or a direct URL. Do not call it PyPI without source metadata.
    return InstallOrigin.UNKNOWN


@dataclass(frozen=True)
class _LaunchClient:
    checkout: Path
    check: ClientCheck


def _sync_launch_client(config: dict, origin: InstallOrigin) -> "_LaunchClient | None":
    """Fast-forward this machine's editable client checkout before a remote launch.

    Only an editable install runs straight from its checkout, so only then is the
    checkout's position the client's version. ``self_update._auto_update_if_stale`` cannot see
    a checkout that is behind: it fingerprints the files on disk, and an unpulled
    checkout's files match what was last installed from them.
    """
    if origin is not InstallOrigin.EDITABLE_CHECKOUT:
        return None
    checkout = _self_update._find_aicli_project_path(config)
    if checkout is None or not (checkout / ".git").exists():
        return None
    return _LaunchClient(checkout, sync_client_checkout(checkout))


def _install_decision(client: "_LaunchClient | None", reinstalled: bool, *, skipped: bool = False) -> str:
    if client is not None:
        check = client.check
        if check.state is ClientState.SYNCED:
            return f"fast-forwarded {check.behind} commit(s) from origin/main; restarting"
        if check.state is ClientState.BEHIND:
            return f"{check.behind} commit(s) behind origin/main, not updated"
    if skipped:
        decision = f"skipped ({_self_update.SKIP_AUTO_UPDATE_ENV})"
    else:
        decision = "reinstalled; restarting" if reinstalled else "current"
    if client is not None and client.check.state is ClientState.UNCHECKED:
        return f"{decision} locally; could not check origin/main ({client.check.reason})"
    return decision
