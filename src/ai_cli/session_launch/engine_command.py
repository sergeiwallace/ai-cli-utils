"""Build the engine command and the generated session scripts a launch runs."""

import contextlib
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import agy_session as _agy_session
from .. import codex_session as _codex_session
from .. import config as _config
from .. import direnv_setup as _direnv_setup
from .. import iterm2 as _iterm2
from .. import iterm2_restore as _iterm2_restore
from .. import launch_permissions as _launch_permissions
from .. import pi_session as _pi_session
from .. import session_model as _session_model
from .. import session_naming as _session_naming
from .. import session_script as _session_script
from .. import tmux_ownership as _tmux_ownership
from .. import transcript_restore as _transcript_restore
from ..output import Tag
from . import claude_resume as _claude_resume


def _bare_engine_command(
    engine: str,
    ai_name: str,
    target_root: Path,
    uuid: str | None,
    sandbox_flag: str,
    extra_args: list[str],
    resume: bool = False,
    pi_provider: str = "openai-codex",
    *,
    pi_model: str | None = None,
    session_id: str | None = None,
    agy_cmd: str | None = None,
    sandbox: bool | None = None,
    confined: bool = False,
    agy_recovery_args: tuple[str, ...] = (),
) -> list[str]:
    """Build the argv for a bare (no-tmux) engine launch.

    Bare mode is a real session, not a degraded one: it gets the same
    ``--name``/resume treatment the tmux session script applies, so ``ai c 1``
    behaves consistently on machines where tmux is unavailable or opted out via
    ``[session] use_tmux = false``.  The tmux path's auto-resume *loop* is the
    only thing bare mode genuinely cannot offer — nothing supervises the process
    to restart it.
    """
    effective_sandbox = (sandbox_flag == "-s") if sandbox is None else sandbox
    if engine == "c":
        command = ["claude"]
        if not _is_root() and not effective_sandbox:
            command += [_launch_permissions.CLAUDE_UNLOCKED_FLAG, *_launch_permissions.CLAUDE_UNLOCKED_SETTINGS]
        policy = _session_model.load_policy()
        if policy is not None:
            command += _session_model.claude_launch_flags(
                policy,
                is_firstmate=_session_model.is_firstmate_session(
                    ai_name, chief_session_name=_session_model.read_firstmate_session_name()
                ),
                existing_args=extra_args,
            )
        command += _session_model.claude_append_system_prompt_flags(extra_args)

        def pick() -> "Path | None":
            # Resume this session's own prior conversation by its exact transcript UUID.
            found = _claude_resume._pick_cc_resume_transcript(target_root, ai_name, Tag.LAUNCH)
            if found is None:
                lone = _claude_resume._find_lone_mismatched_cc_session(target_root, ai_name)
                if lone is not None and _claude_resume._confirm_mismatched_title_resume(ai_name, lone):
                    found = lone
            return found

        matched, restored = _claude_resume._pick_with_archive_restore(_claude_resume._cc_project_dir(target_root), pick)
        if matched is not None:
            session_id = _claude_resume._cc_session_id(matched)
            is_live, pid = _claude_resume._cc_session_is_live(matched)
            if is_live:
                raise _claude_resume._LiveClaudeSessionError(ai_name, pid, matched)
            _transcript_restore.restore_session(session_id, restored)
            command += ["--resume", session_id]
        command += ["--name", ai_name]
        return command + extra_args

    if engine == "p":
        from .. import pi_adopt as _pi_adopt

        live_pids = _pi_adopt.find_live_pi_pids(target_root, session_name=ai_name)
        if live_pids:
            raise _claude_resume._LivePiSessionError(ai_name, live_pids, target_root)
        # Pi scopes its saved sessions to the current worktree, and --continue starts a
        # fresh session when the worktree holds none, so every launch continues.
        # Pi's own default provider (google) is silently unready on
        # a fresh/typical setup, so an explicit --provider is required on every
        # launch -- omitting it makes pi fail (near-)silently on every attempt.
        pi_flags = _pi_session.launch_flags(pi_provider, pi_model, extra_args=extra_args)
        return ["pi", "--continue", *pi_flags, "--name", ai_name, *extra_args]

    if engine == "cx":
        # Codex has no launch-time name option: resume the thread this session's name
        # already carries, by id (Codex's own by-name lookup skips a thread with no turn).
        extra_args = _codex_session.codex_passthrough_args(extra_args)
        own = _codex_session.exclusive_process_flags()
        perm_flags = _launch_permissions.codex_permission_flags(sandbox=effective_sandbox, extra_args=extra_args)
        if effective_sandbox and perm_flags:
            perm_flags.extend(_launch_permissions.codex_workspace_config(target_root, ai_name))
        thread = _codex_session.find_thread(ai_name)
        saved_flags = _codex_session.resume_model_flags(thread, extra_args) if thread else []
        policy = _session_model.load_policy()
        model_flags = (
            _session_model.codex_launch_flags(
                policy,
                is_firstmate=_session_model.is_firstmate_session(
                    ai_name, chief_session_name=_session_model.read_firstmate_session_name()
                ),
                existing_args=[*saved_flags, *extra_args],
            )
            if policy is not None
            else []
        )
        model_flags = [*saved_flags, *model_flags]
        if thread:
            return ["codex", *perm_flags, "resume", *own, *model_flags, thread, *extra_args]
        if resume:
            _codex_session.warn_unrestored_model(extra_args)
            return ["codex", *perm_flags, "resume", *own, *model_flags, "--last", *extra_args]
        return ["codex", *perm_flags, *own, *model_flags, *extra_args]

    effective_agy_cmd = agy_cmd if agy_cmd is not None else "agy"
    slot = session_id or f"g-{ai_name}"
    record = _config.get_xdg_state_home() / "sessions" / f"{slot}.agy.json"
    return _agy_session.launch_command(
        effective_agy_cmd,
        record,
        target_root,
        slot,
        ai_name,
        fresh=not resume,
        route="bare",
        sandbox=effective_sandbox,
        confined=confined,
        extra_args=extra_args,
        recovery_args=agy_recovery_args,
    )


def _is_root() -> bool:
    """Return True if the current process has elevated / root privileges.

    On Windows checks for Administrator via ctypes; on POSIX checks uid == 0.
    """
    if sys.platform == "win32":
        try:
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.getuid() == 0


def _engine_display_name(engine: str) -> str:
    """Return the public engine name used in launch progress output."""
    return {"c": "Claude Code", "g": "Antigravity (agy)", "p": "Pi", "cx": "Codex"}[engine]


#: Why a Windows host has no tmux to host a session: none runs, and none installs unattended.
_WINDOWS_NO_TMUX = "no tmux runs here (on Windows: install psmux, or a tmux under WSL/MSYS2/Cygwin)"


def _engine_script_from_meta(meta: dict, *, expected_session: str | None = None) -> str:
    """Regenerate a session's launch script from its persisted metadata.

    ``session-meta-<tmux_session>.json`` (written by the wrapper at start) carries
    every parameter ``get_engine_script`` needs, so regeneration is faithful — no
    fragile reconstruction. Shared by ``refresh-template`` and ``write-stable-script``.
    """
    probe_repo = Path(meta["probe_repo"]) if meta.get("probe_repo") else None
    _session_naming.validate_script_metadata(meta, expected_session=expected_session, probe_repo=probe_repo)
    agy_cmd = meta.get("agy_cmd")
    if meta["engine"] == "g" and not agy_cmd:
        agy_cmd = _config.load_config().get("agy", {}).get("command", "agy")
    # Resolve through the session_script module (not the name imported into main) so
    # tests patching ``ai_cli.session_script.get_engine_script`` take effect.
    return _session_script.get_engine_script(
        engine=meta["engine"],
        ai_name=meta["ai_name"],
        session=meta["session"],
        prefix=meta["prefix"],
        project_prefix=meta["project_prefix"],
        session_id_uuid=meta.get("session_id_uuid") or None,
        sandbox=meta.get("sandbox", False),
        worktree_dir=meta.get("worktree_dir") or None,
        notify=meta.get("notify", False),
        is_remote=meta.get("is_remote", False),
        project_name=meta.get("project_name", ""),
        iterm2_slot=meta.get("iterm2_slot") or None,
        iterm2_cfg=meta.get("iterm2_cfg") or None,
        agy_cmd=agy_cmd,
        agy_args=meta.get("agy_args"),
        agy_confined=bool(meta.get("agy_confined", False)),
        claude_args=meta.get("claude_args"),
        codex_args=meta.get("codex_args"),
        pi_provider=meta.get("pi_provider", "openai-codex"),
        pi_model=meta.get("pi_model") or None,
        pi_args=meta.get("pi_args"),
        launch_log_path=meta.get("launch_log_path") or None,
        probe=meta.get("probe", False),
        probe_repo=probe_repo,
    )


_RUNNING_FILES_REFUSE_REPLACE = os.name == "nt"


def _write_launch_script_if_changed(script_path: Path, script: str) -> bool:
    """Write a session launch script, leaving it alone when it is already current.

    The script's mtime is the hot-reload signal every running wrapper polls, so an
    unconditional rewrite makes every live session ``exec`` a reload even when the
    regenerated bytes are identical. Returns True if the file changed.
    """
    script_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if script_path.read_text(encoding="utf-8") == script and (
            os.name == "nt" or script_path.stat().st_mode & 0o777 == 0o700
        ):
            return False
    except OSError:
        pass
    # Replaced, never rewritten in place: the supervisor is executing this
    # file, and bash and zsh read a running script incrementally, so truncating the same
    # inode made it resume at its old byte offset inside the new text. A rename leaves the
    # running shell on the old inode; the next exec opens the new one.
    temporary = script_path.with_name(f".{script_path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(script, encoding="utf-8", newline="\n")
        temporary.chmod(0o700)
        try:
            temporary.replace(script_path)
        except PermissionError:
            if not _RUNNING_FILES_REFUSE_REPLACE:
                raise
            aside = script_path.with_name(f".{script_path.name}.{os.getpid()}.old")
            script_path.replace(aside)
            temporary.replace(script_path)
            with contextlib.suppress(OSError):
                aside.unlink()
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _discard_script_of_killed_session(script_path: Path, identity: Any, tmux_cmd: Any) -> None:
    """Kill the session a failed launch created, and delete its stable script only if it died.

    The script is the command of that session's pane. While the session may still be alive,
    its pane may still start or restart on the script, so the file stays (a Windows host,
    2026-12-09: a deleted ``c-myrepo-tst-1.sh`` left a relaunch looping on "No such file or
    directory"). A leftover script is harmless: every launch rewrites it.
    """
    if tmux_cmd:
        killed = _tmux_ownership.kill_owned_tmux_session(identity, tmux_command=tmux_cmd)
    else:
        killed = _tmux_ownership.kill_owned_tmux_session(identity)
    if killed:
        script_path.unlink(missing_ok=True)


#: Environment carried into a tmux pane. Panes inherit from the long-lived tmux
#: SERVER, not from the process running ``new-session``, so a server started
#: before this launch would otherwise hand the pane a stale environment.
#: FM_HOME and AI_SESSION_ROLE carry a firstmate launch (``ai c -F``) into its pane;
#: both are forwarded only when set, so an ordinary launch is unchanged.
#: AI_CLI_SKIP_DIRENV reaches the child body's .envrc approval the same way, so the
#: documented bypass holds on a tmux server started before it was set.
_TMUX_FORWARDED_VARS = (
    "PATH",
    "XDG_STATE_HOME",
    "LC_TERMINAL",
    "TERM_PROGRAM",
    "FM_HOME",
    "AI_SESSION_ROLE",
    _direnv_setup.BYPASS_ENV,
)


_LAUNCH_REASON_VAR = _iterm2_restore.LAUNCH_REASON_VAR


def build_tmux_env_flags(env: "Mapping[str, str]", *, launch_reason: str = "") -> list[str]:
    """Return the ``-e VAR=VALUE`` flags to pass to ``tmux new-session``.

    ``XDG_STATE_HOME`` is always emitted, and always as an ABSOLUTE path.

    Both halves matter and they pull in opposite directions. Emitting it
    unconditionally is what clears a stale value inherited from a pre-existing
    tmux server. Emitting it *empty* is what put Claude Code's install lock into
    every session's working directory: CC resolves its state base as
    ``XDG_STATE_HOME ?? <home>/.local/state``, and ``??`` falls back only on
    null/undefined — not on ``""`` — so an empty value survives and
    ``join("", "claude", "locks")`` stays RELATIVE. One such lock was swept into
    git and shipped to every clone of this public package, carrying its machine's
    absolute home path, after which ``git pull`` refused to overwrite the
    untracked copy. Normalising an empty value to the documented default
    satisfies both requirements at once.

    Normalising HERE, rather than only in a shell profile, is what closes the
    case: the pane runs the session script non-interactively, so no rc file is
    sourced inside it and this flag is the pane's only channel. A profile-level
    fix also cannot reach ``ai c`` invoked from a login or non-interactive shell,
    where the inherited value is still ``""``.

    The other variables are forwarded only when non-empty, since none of them has
    a meaningful empty value and an empty ``PATH`` would be actively harmful.

    On native Windows ``MSYS`` always carries ``disable_pcon``, merged into any inherited
    options, because the MSYS runtime reads it only at process start: the pane's Git Bash
    must start with it or each child it forks can print its pseudo-console handover error
    over the agent's TUI.

    ``AI_CLI_LAUNCH_REASON`` is ``launch_reason``, the reason the relaunch that started
    this launch gave it, and never a value read from ``env``: a shell or agent inside a
    session relaunched after a reboot still carries that session's reason, and a new
    session must not inherit it. It is always emitted, empty when there is none, so a
    value left in a tmux server's global environment reaches no session either.
    """
    flags: list[str] = []
    for var in _TMUX_FORWARDED_VARS:
        value = env.get(var)
        if var == "XDG_STATE_HOME":
            value = value or str(Path.home() / ".local" / "state")
        if var == "LC_TERMINAL" and not _iterm2._is_iterm2(env):
            term_program = env.get("TERM_PROGRAM", "")
            if value and value != "iTerm2":
                flags += ["-e", f"LC_TERMINAL={value}"]
            elif (
                value == "iTerm2"
                or env.get("WT_SESSION")
                or (term_program and term_program not in _iterm2._MULTIPLEXER_TERM_PROGRAMS)
                or (term_program in _iterm2._MULTIPLEXER_TERM_PROGRAMS and "LC_TERMINAL" in env)
            ):
                flags += ["-e", "LC_TERMINAL="]
            continue
        if value:
            flags += ["-e", f"{var}={value}"]
    if sys.platform == "win32":
        flags += ["-e", f"MSYS={_session_script.msys_with_pcon_disabled(env.get('MSYS'))}"]
    flags += ["-e", f"{_LAUNCH_REASON_VAR}={launch_reason}"]
    return flags
