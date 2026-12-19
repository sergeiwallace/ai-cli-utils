"""Engine launch bash template generator.

Depends on: config.py, launch_logging.py.
"""

import json
import re
import shlex
import shutil
import sys
from pathlib import Path

from . import config as _config
from .background_attach import DAEMON_IDENTITY_ENV
from .direnv_setup import PROJECT_ENV_REFUSED_EXIT
from .iterm2_restore import INHERITED_LAUNCH_REASON_VAR, LAUNCH_REASON_VAR
from .launch_logging import (
    AGENT_DIAGNOSTIC_ENV,
    LAUNCH_LOG_ENV,
    MIN_AGENT_COLUMNS,
    MIN_AGENT_ROWS,
    SESSION_LAUNCH_LOG_ENV,
)
from .launch_permissions import CLAUDE_UNLOCKED_SETTINGS
from .session_lifecycle_script import lifecycle_command, session_state_functions
from .session_run_state import FULL_EXIT_START_ENV
from .tmux_ownership import KEEP_FAILED_PANE_OPTION

# Interpreters that can run the generated session template, most preferred first.
# zsh stays first because that is what every host has used to date; the ordering,
# not the presence of zsh, is what this list encodes.
SESSION_SHELL_PREFERENCE = ("zsh", "bash")

# The child body's exec wrapper, run as `python3 -c CHILD_BODY_SHIM <shell> <script> --ai-cli-child-body`.
# Extracted from the template so the terminal handoff can be exercised directly against a real pty
# rather than asserted about as template text.
#
# It REPORTS the process group it created instead of leaving the supervisor to assume one. The
# supervisor knows only `$!`, the pid it backgrounded, and that is the pid which calls `setpgrp()`
# only when every wrapper in between execs through. One does not: where `python3` resolves to a
# shell shim running `uv run`, uv SPAWNS the interpreter as a child and waits, so `setpgrp()` runs a
# level further down and the new group's id is the grandchild's pid. Promoting `$!` then hands the
# terminal to a process group with no members, and all three symptoms follow from that single fact --
# the SIGCONT goes to the empty group so the parked child never resumes and the pane stays blank,
# the promotion loop burns its whole budget and fails, and Ctrl+C is delivered to a group containing
# no processes, so the pane cannot even be interrupted.
#
# It PARKS in `sigwait` for the promotion's SIGCONT rather than stopping itself. A
# self-SIGSTOP leaves a stop in the supervisor shell's job table, and zsh then misreports the
# child's exit: its first `wait` returns the stale stop (128 + SIGSTOP) and a second `wait` returned
# 19 or 0 in place of a clean 77, so the supervisor read a final exit as "restart" and respawned the
# child. A process blocked in `sigwait` never stops, so the shell has only the real exit to report.
# SIGCONT is blocked BEFORE the readiness write, so a promotion that lands before the park leaves it
# pending rather than lost, and unblocked again before the exec, because the mask is inherited.
#
# The write is `os.write` on a raw descriptor rather than `open(...).write(...)`: the very next
# statement parks this process, and a buffered write flushed only when the file object is collected
# would race that park. The supervisor is what wakes the process, so losing the write deadlocks the
# handoff rather than delaying it.
CHILD_BODY_SHIM = (
    "import os, signal, sys; "
    'fd = os.environ.get("AI_CLI_SUPERVISOR_LEASE_FD"); fd and os.close(int(fd)); '
    'terminal_fd = os.environ.get("AI_CLI_SUPERVISOR_TERMINAL_FD"); terminal_fd and os.dup2(int(terminal_fd), 0); '
    'ready_path = os.environ.get("AI_CLI_SUPERVISOR_CHILD_READY_PATH"); '
    "os.isatty(0) and (os.setpgrp(), "
    "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCONT}), "
    "os.write(os.open(ready_path, os.O_WRONLY | os.O_TRUNC), str(os.getpgrp()).encode()), "
    "signal.sigwait({signal.SIGCONT}), "
    "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGCONT})); "
    "signal.signal(signal.SIGINT, signal.SIG_DFL); signal.signal(signal.SIGQUIT, signal.SIG_DFL); "
    "os.execvp(sys.argv[1], sys.argv[1:])"
)

# Hands the terminal to a process group and wakes it. Takes the group id as argv[1] so the caller
# passes the group the child reported rather than a pid it inferred.
PROMOTE_CHILD_SNIPPET = (
    "import os, signal, sys; "
    "signal.signal(signal.SIGTTOU, signal.SIG_IGN); "
    "pgid = int(sys.argv[1]); "
    "os.tcsetpgrp(0, pgid); "
    "os.killpg(pgid, signal.SIGCONT)"
)

# The child body's Ctrl+Z watchdog, run as `python3 -c SUSPEND_WATCHDOG_SNIPPET <child-body-pid>`.
#
# Claude Code reads Ctrl+Z in raw mode, restores the terminal, prints "Run `fg` to bring Claude Code
# back", and sends SIGTSTP to its own process group. Here that group is the pane's terminal foreground
# group: this child body, its watcher, the agent and every MCP server, all of which stop. Nothing in
# the pane has job control (the supervisor is a non-interactive `set +m` shell, and `wait` in such a
# shell does not return for a stopped child), so `fg` is only text echoed into a line buffer no
# running process reads. Measured: the only way out was to kill the session, losing every background
# agent and shell it owned.
#
# So the stop is undone from outside the stopped group: once a second, if the terminal's foreground
# group is stopped, continue it. Claude Code repaints on SIGCONT. The watchdog moves itself into its
# own process group first, or the same SIGTSTP would stop it too, and stays in this session, because
# tcgetpgrp only answers for the caller's own controlling terminal (so it opens /dev/tty, never the
# stdin zsh may have redirected). It ends with its owner, checked by pid rather than parentage: where
# `python3` is a `uv run` shim the parent is uv, not the child body.
#
# It must not contain a single quote: the template wraps it in one.
SUSPEND_WATCHDOG_SNIPPET = """\
import os, signal, subprocess, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
os.setpgid(0, 0)
owner = int(sys.argv[1])
procfs = os.path.exists("/proc/self/stat")
def state(pid):
    if procfs:
        try:
            with open("/proc/%d/stat" % pid, "rb") as stat:
                return stat.read().rpartition(b")")[2].split()[0].decode()
        except (OSError, IndexError):
            return None
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1]
try:
    tty = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
except OSError:
    sys.exit(0)
while True:
    try:
        os.kill(owner, 0)
        group = os.tcgetpgrp(tty)
    except OSError:
        break
    if group > 0 and group != os.getpgrp() and state(group) == "T":
        try:
            os.killpg(group, signal.SIGCONT)
        except OSError:
            pass
        else:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            sys.stderr.write("[session] resumed process group %d, which Ctrl+Z had stopped (%s)\\n" % (group, stamp))
            sys.stderr.flush()
    time.sleep(1)
"""


# Where an MSYS2 or Cygwin shell (Git Bash) publishes the Windows pid of each of its processes.
MSYS_PROC_ROOT = "/proc"

# The agent launch in the child body. On POSIX the agent is a background job so the
# INT trap can run while the agent holds the terminal, and the loop collects its exit.
POSIX_AGENT_RUN = """      if [[ -t 0 && -r /dev/tty ]]; then
        _agent_tty=$(tty 2>/dev/null)
        if [[ -n "$_agent_tty" && -c "$_agent_tty" && -r "$_agent_tty" ]]; then
          "$@" <"$_agent_tty" &
        else
          "$@" </dev/tty &
        fi
      else
        "$@" <&0 &
      fi
      active_agent_pid=$!
    # BEGIN RUN STATE agent-start-clock
      # The quick-exit and healthy-run checks measure the agent's own run time, so the
      # clock starts once the agent has forked: the setup before it (direnv, plugin refresh,
      # the terminal reset, the terminal lookup above) is a program start each, which can
      # cost most of a second on a loaded host. Reading the clock is a program start too.
      # Taken here, its start overlaps the agent's run, and its cost before the reading
      # matches that of the reading after the agent exits, so the two cancel.
      start_ts=$(date +%s)
      # The shell's own clock as well, read only when a `date` read fails (below).
      _agent_started_seconds=$SECONDS
    # END RUN STATE
    # BEGIN RUN STATE agent-identity
      # Record the agent's own pid and start time on the session's registry row, so the
      # session can be proved from the process table (`ai exit-session` from inside it).
      if ! $_ai_probe; then
        (ai internal record-agent-identity "$tmux_session" "$active_agent_pid" "${AI_CLI_RUN_GENERATION:-}" >/dev/null 2>&1 || true) &
        _ai_identity_job=$!
      fi
    # END RUN STATE
    # BEGIN SHELL RETURN agent-wait
      # A trapped SIGINT interrupts wait even if the TUI kept running. Collect
      # its actual exit before resetting the terminal or replacing the body.
      while true; do
        wait "$active_agent_pid"
        agent_exit_code=$?
        kill -0 "$active_agent_pid" 2>/dev/null || break
      done
    # END SHELL RETURN
"""
# Native Windows: the agent runs as this shell's foreground command, as the
# child body already does under the supervisor. Under Git Bash, `wait` on a backgrounded
# native agent did not return once Ctrl+C presses arrived while the agent was exiting: the
# agent was gone, the INT trap kept running, and the wait never ended, so the recorded stop
# was never acted on and the pane could only be left by detaching. The console hands
# Ctrl+C to the agent directly, so nothing needs a pid to forward it to, and a foreground
# command defers the INT trap until the agent returns.
WINDOWS_AGENT_RUN = """    # BEGIN RUN STATE agent-start-clock
      # The quick-exit and healthy-run checks measure the agent's own run time. The agent
      # runs in the foreground here, so the clock starts just before it, after the setup.
      start_ts=$(date +%s)
      # The shell's own clock as well, read only when a `date` read fails (below).
      _agent_started_seconds=$SECONDS
    # END RUN STATE
    # BEGIN SHELL RETURN agent-wait
      "$@"
      agent_exit_code=$?
    # END SHELL RETURN
"""
# Native Windows: a Ctrl+C reaches this shell only when the agent is not reading the
# console raw, which is while it exits after its own double Ctrl+C or once it is gone; a
# lone Ctrl+C inside a running agent is a key the agent reads. So every press that gets
# here is a request to stop. The double-press window below cannot work here anyway: the
# trap waits behind each native helper (each a multi-second process start on a loaded
# host), so the presses arrive coalesced and seconds apart, and every one counted as a
# first press again. Builtins only, so a press costs no process start.
WINDOWS_CHILD_INT = """    # BEGIN SHELL RETURN windows-interrupt
      printf '%s\\n' "exit" > "$_child_int_exit_file"
      return
    # END SHELL RETURN
"""


SESSION_SCOPE_SLICE_PREFIX = "ai_cli"
_UNIT_NAME_MAX = 255
_SLICE_STOP_POLLS = 50
_SLICE_STOP_POLL_SECONDS = 0.2
_SCOPE_MARKER_WRITE = 'printf \'\' 2>/dev/null >"$0"; exec "$@"'


def session_scope_slice(session: str) -> str | None:
    """The per-session systemd slice for tmux session ``session``, or None when it has no valid name.

    The name is escaped as ``systemd-escape`` escapes a string, except that ``/`` becomes
    ``\\x2f`` rather than ``-``: an unescaped dash in a slice name means nesting, so every
    session's slice sits directly under ``ai_cli.slice``.
    """
    escaped = "".join(
        char
        if char.isascii() and (char.isalnum() or char in ":_.") and not (index == 0 and char == ".")
        else "".join(f"\\x{byte:02x}" for byte in char.encode("utf-8"))
        for index, char in enumerate(session)
    )
    name = f"{SESSION_SCOPE_SLICE_PREFIX}-{escaped}.slice"
    return name if session and len(name) <= _UNIT_NAME_MAX else None


def session_scope_blocks(slice_name: str | None) -> tuple[str, str, str, str]:
    """The lines that run the agent in its own scope under ``slice_name`` and stop that slice.

    Returns the run_agent argument save, wrapper and fallback, and the supervisor cleanup
    that stops the slice once no process is left in it, each bracketed so a program
    rendered without them still certifies. All four are empty when ``slice_name`` is None.
    """
    if slice_name is None:
        return "", "", "", ""
    unit = shlex.quote(slice_name)
    prefix = shlex.join(
        ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--slice={slice_name}", "--", "sh", "-c"]
    )
    save = '    # BEGIN SESSION SCOPE argv\n      _ai_scope_argv=("$@")\n    # END SESSION SCOPE\n'
    wrap = (
        "    # BEGIN SESSION SCOPE wrap\n"
        '      _ai_scope_marker=""\n'
        '      if ! ${_ai_scope_off:-false} && [[ -S "${XDG_RUNTIME_DIR:-}/systemd/private" && -w "$_ai_state_dir/sessions" ]] && command -v systemd-run >/dev/null 2>&1; then\n'
        '        _ai_scope_marker="$_ai_state_dir/sessions/$tmux_session.scope-started"\n'
        '        rm -f "$_ai_scope_marker"\n'
        f'        set -- {prefix} {shlex.quote(_SCOPE_MARKER_WRITE)} "$_ai_scope_marker" "$@"\n'
        "      fi\n"
        "    # END SESSION SCOPE\n"
    )
    fallback = (
        "    # BEGIN SESSION SCOPE fallback\n"
        '      if [[ -n "$_ai_scope_marker" ]]; then\n'
        '        if [[ -e "$_ai_scope_marker" ]]; then\n'
        '          rm -f "$_ai_scope_marker"\n'
        "        elif (( agent_exit_code != 0 )); then\n"
        "          _ai_scope_off=true\n"
        '          wait "$_ai_identity_job" 2>/dev/null\n'
        '          active_agent_pid=""\n'
        '          _ai_emit warning start "systemd-run could not start the session scope (status $agent_exit_code); starting the agent without one"\n'
        '          run_agent "${_ai_scope_argv[@]}"\n'
        "          return 0\n"
        "        fi\n"
        "      fi\n"
        "    # END SESSION SCOPE\n"
    )
    shown = "systemctl --user show -p TasksCurrent --value -- {} 2>/dev/null"
    stop_unit = "systemctl --user stop -- {} 2>/dev/null"
    arg = '"$1"'
    poll = (
        f'i=0; while [ "$i" -lt {_SLICE_STOP_POLLS} ]; do sleep {_SLICE_STOP_POLL_SECONDS}; '
        f't=$({shown.format(arg)}); case "$t" in 0) {stop_unit.format(arg)}; exit 0;; ""|*[!0-9]*) exit 0;; esac; '
        "i=$((i + 1)); done"
    )
    stop = (
        "    # BEGIN SESSION SCOPE slice-stop\n"
        '        if [[ -S "${XDG_RUNTIME_DIR:-}/systemd/private" ]] && command -v systemctl >/dev/null 2>&1; then\n'
        f"          _ai_scope_tasks=$({shown.format(unit)})\n"
        '          if [[ "$_ai_scope_tasks" == 0 ]]; then\n'
        f"            {stop_unit.format(unit)} || true\n"
        '          elif [[ "$_ai_scope_tasks" =~ ^[0-9]+$ ]] && command -v systemd-run >/dev/null 2>&1; then\n'
        f"            systemd-run --user --quiet --collect -- sh -c {shlex.quote(poll)} sh {unit} </dev/null >/dev/null 2>&1 || true\n"
        "          fi\n"
        "        fi\n"
        "    # END SESSION SCOPE\n"
    )
    return save, wrap, fallback, stop


def _native_windows_launcher() -> bool:
    """Whether the script is generated for native Windows Python under a POSIX-emulating shell.

    That pairing is what Git Bash gives: the shell is MSYS2, so its pids, process groups and
    terminal are emulated, while ``ai`` and ``python3`` are native Windows programs that
    see none of them. The script then translates every shell pid it hands Python, and runs
    its child body without the terminal-foreground handoff, which has nothing to act on.
    """
    return sys.platform == "win32"


MSYS_DISABLE_PCON = "disable_pcon"


def msys_with_pcon_disabled(value: str | None) -> str:
    """``value`` (an ``MSYS`` option list) with :data:`MSYS_DISABLE_PCON` added once.

    The option keeps a Git Bash process from creating and handing over a pseudo console.
    Without it every MSYS child that exits while it owns the console's pseudo console can
    print ``pcon_hand_over_proc: Acquiring pcon_ho_mutex failed`` onto the shared console,
    over the agent's TUI. The runtime reads ``MSYS`` only when a process starts, so it must
    be in the environment each shell starts with.
    """
    options = (value or "").split()
    return " ".join(options if MSYS_DISABLE_PCON in options else [*options, MSYS_DISABLE_PCON])


def _msys_options_block(windows: bool) -> str:
    """The script's first lines: export ``MSYS`` with pseudo-console handover disabled.

    Rendered for Git Bash only, ahead of anything the script forks, so the heartbeat
    ticker and every re-run of the script start with it even when the pane did not.
    """
    if not windows:
        return ""
    return (
        "    # BEGIN MSYS OPTIONS\n"
        f'    case " ${{MSYS:-}} " in *" {MSYS_DISABLE_PCON} "*) ;; *) MSYS="${{MSYS:+$MSYS }}{MSYS_DISABLE_PCON}" ;; esac\n'
        "    export MSYS\n"
        "    # END MSYS OPTIONS\n"
    )


def _native_pid_function(windows: bool) -> str:
    """``_ai_native_pid <shell-pid>``: that pid as the Python this script calls sees it.

    Every shell pid the script hands Python goes through it. On POSIX both sides share
    one pid namespace and it prints its argument. Under Git Bash it reads MSYS2's
    ``/proc/<pid>/winpid`` and fails, with the reason, when that cannot be read.
    """
    if not windows:
        body = "      printf '%s\\n' \"$1\"\n"
    else:
        winpid = shlex.quote(MSYS_PROC_ROOT) + '"/$1/winpid"'
        body = (
            '      local _ai_native_pid_value=""\n'
            f'      {{ read -r _ai_native_pid_value < {winpid}; }} 2>/dev/null || _ai_native_pid_value=""\n'
            '      if [[ ! "$_ai_native_pid_value" =~ ^[1-9][0-9]*$ ]]; then\n'
            f'        _ai_emit error session "cannot read the Windows pid of shell process $1 from "{winpid}\n'
            "        return 1\n"
            "      fi\n"
            "      printf '%s\\n' \"$_ai_native_pid_value\"\n"
        )
    return f"    # BEGIN RUN STATE native-pid\n    _ai_native_pid() {{\n{body}    }}\n    # END RUN STATE\n"


def resolve_session_shell() -> str | None:
    """Absolute path of the shell that should interpret the session script.

    zsh remains the *preferred* interpreter wherever it is installed — switching
    hosts that have it would be a behavioural change, not a portability fix. bash
    is the fallback, and a safe one: the generated template uses only ``[[ ]]``,
    ``(( ))``, POSIX builtins and explicitly-numbered file descriptors, and its own
    self-update branch already execs a refreshed template under ``bash``.

    "Explicitly-numbered" is load-bearing and was not always true. The
    template opened its generation-lease descriptor with bash's auto-assigning
    ``exec {var}>file`` form, which requires bash 4.1+ — while macOS ships bash
    3.2.57 as ``/bin/bash``, where it parses as a command name and fails rc 127.
    Because this function falls back to bash wherever zsh is missing, that made the
    fallback path the unsafe one, contradicting the paragraph above. Any new
    redirection here must stay within bash 3.2's grammar; the shell-resolution
    suite pins it against every installed candidate interpreter.

    Returns ``None`` when neither shell is installed, so the caller can fail with
    an actionable message. Handing tmux an interpreter that does not exist is the
    worst option available: ``tmux new-session`` still reports success, then the
    pane's exec fails, the pane dies, the session is torn down, and the user sees
    only a bare ``[exited]`` with no diagnostic.

    A shell this package has already provisioned into its own prefix is adopted
    onto PATH first, so ``ai setup`` provisioning zsh is enough for every later
    launch to prefer it. That step is a directory stat and a string
    join -- deliberately not an install, because this function is on the launch
    path and a package-manager solve there would stall every session.
    """
    from .native_deps import adopt_prefix_bin

    adopt_prefix_bin()
    for candidate in SESSION_SHELL_PREFERENCE:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def rendered_terminal_reset() -> str:
    """The transport's terminal restore as the session program's ``printf`` argument."""
    # Imported here: transport imports this module at load time.
    from .transport import _TERMINAL_RESTORE

    return shlex.quote(_TERMINAL_RESTORE.replace("\x1b", "\\033"))


def emit_stamp_command() -> str:
    """The shell command that stamps ``_ai_emit``'s plain fallback line like a rendered one.

    The fallback runs only when ``ai internal emit`` cannot, so it cannot ask the renderer;
    the configured ``[output.elements.datetime]`` format and zone are baked in instead,
    read when the script is generated. ``local`` is the host's zone, so it runs ``date``
    as it is; any other zone (an IANA name or ``UTC``) is passed to ``date`` as ``TZ``.
    """
    from . import output as _out

    when = _out.settings().elements.datetime
    command = f"date {shlex.quote('+' + when.format)}"
    return command if when.timezone == "local" else f"TZ={shlex.quote(when.timezone)} {command}"


def _current_update_commit() -> str:
    """Return the source HEAD recorded by the last ``ai update`` (or "").

    ``ai update`` writes the just-installed git HEAD to
    ``~/.local/state/ai-cli-utils/last_update_commit.txt``. Baking this into the
    generated template lets the running wrapper detect an update by comparing the
    baked commit against the live stamp — a monotonic signal (git HEAD always
    advances), unlike the package version which ``ai update`` restores to its base
    value after install and can therefore read identical across updates.

    Resolved through ``get_xdg_state_home()``, the directory ``ai update`` writes it to.
    """
    try:
        stamp = _config.get_xdg_state_home() / "last_update_commit.txt"
        with stamp.open() as fh:
            return fh.read().strip()
    except Exception:
        return ""


_CODEX_PUBLISHER_START = '        # The optional notification publisher (docs/designs/codex-notification-publisher.md).\n        # The monitor is this shell\'s child, so its finish still descends from this shell after\n        # the TUI exits; the trampoline calls begin and running and hands it what it attached.\n        # With no [codex.publisher] command neither calls anything and the launch is unchanged.\n        local _cx_publisher_launch="$$-$RANDOM$RANDOM" _cx_monitor_pid=""\n        ai internal codex-publisher monitor "$tmux_session" "$$" "$_cx_publisher_launch" </dev/null >/dev/null &\n        _cx_monitor_pid=$!\n        export AI_CLI_CODEX_PUBLISHER="$$:$_cx_publisher_launch"\n'
_CODEX_PUBLISHER_END = '        unset AI_CLI_CODEX_PUBLISHER\n        # The monitor calls finish on TERM, bounded by the publisher timeout, then stops the engine.\n        kill -TERM "$_cx_monitor_pid" 2>/dev/null || true\n        while kill -0 "$_cx_monitor_pid" 2>/dev/null; do wait "$_cx_monitor_pid" 2>/dev/null; done\n'


def _codex_publisher_configured() -> bool:
    """Whether ``[codex.publisher] command`` is set now, read by the loader the monitor uses.

    The publisher's lines go into a Codex session script only then, so with no command the
    script is the one a launcher without the publisher writes. A script outlives a config
    change: one built with a command still calls the monitor and the trampoline, which read
    the config again at call time and do nothing once it is unset; one built without a
    command never calls the publisher until the script is next generated.
    docs/designs/codex-notification-publisher.md.
    """
    if sys.platform == "win32":
        return False
    from .codex_publisher import load_settings

    return load_settings(report=True) is not None


def get_engine_script(
    engine: str,
    ai_name: str,
    session: str,
    prefix: str,
    project_prefix: str,
    session_id_uuid: str | None = None,
    sandbox: bool = False,
    worktree_dir: str | None = None,
    notify: bool = False,
    is_remote: bool = False,
    project_name: str = "",
    iterm2_slot: str | None = None,
    iterm2_cfg: dict | None = None,
    agy_cmd: str | None = None,
    agy_args: list[str] | None = None,
    agy_confined: bool = False,
    claude_args: list[str] | None = None,
    codex_args: list[str] | None = None,
    resume: bool = False,
    pi_provider: str = "openai-codex",
    pi_model: str | None = None,
    pi_args: list[str] | None = None,
    launch_log_path: str | None = None,
    probe: bool = False,
    probe_repo: Path | None = None,
) -> str:
    from . import agy_session as _agy_session

    # Validate UUID before interpolating into bash script (defense-in-depth)
    if session_id_uuid and not re.fullmatch(r"[0-9a-f-]{36}", session_id_uuid):
        session_id_uuid = ""
    env_var_prefix = {"c": "CC", "g": "GG", "p": "PI", "cx": "CX"}[engine]
    if engine == "g":
        resolved_agy_cmd = agy_cmd if agy_cmd is not None else "agy"
        resolved_agy_args = list(agy_args or [])
        agy_is_print = _agy_session.is_print_mode([*shlex.split(resolved_agy_cmd)[1:], *resolved_agy_args])
    else:
        resolved_agy_cmd = "agy"
        resolved_agy_args = []
        agy_is_print = False
    shell_words = {
        "__agy_record__": '"$_ai_state_dir/sessions/$tmux_session.agy.json"',
        "__agy_cwd__": '"$PWD"',
        "__agy_slot__": '"$tmux_session"',
        "__agy_title__": '"$ai_name"',
        "__agy_fresh__": '"$first_run"',
    }
    agy_argv = _agy_session.launch_command(
        resolved_agy_cmd,
        "__agy_record__",
        "__agy_cwd__",
        "__agy_slot__",
        "__agy_title__",
        fresh=False if resume else "__agy_fresh__",
        route="paired-host-tmux" if is_remote else "local-tmux",
        sandbox=sandbox,
        confined=agy_confined,
    )
    agy_pane = " ".join(shell_words.get(word, shlex.quote(word)) for word in agy_argv)
    agy_post_run = (
        'exit "${agent_exit_code:-0}"' if agy_is_print else 'if [[ "${agent_exit_code:-0}" == 76 ]]; then exit 76; fi'
    )
    agy_supervisor_init = (
        '      _supervisor_agy_signin_token="${AI_CLI_AGY_SIGN_IN_VERIFIED:-}"\n'
        "      unset AI_CLI_AGY_SIGN_IN_VERIFIED\n"
        '      if [[ -n "$_supervisor_agy_signin_token" ]]; then\n'
        '        tmux set-environment -t "=$tmux_session" -u AI_CLI_AGY_SIGN_IN_VERIFIED 2>/dev/null || true\n'
        "      fi\n"
        if engine == "g"
        else ""
    )
    agy_supervisor_before_child = (
        '        if [[ -n "$_supervisor_agy_signin_token" ]]; then\n'
        '          export AI_CLI_AGY_SIGN_IN_VERIFIED="$_supervisor_agy_signin_token"\n'
        '          _supervisor_agy_signin_token=""\n'
        "        else\n"
        "          unset AI_CLI_AGY_SIGN_IN_VERIFIED\n"
        "        fi\n"
        if engine == "g"
        else ""
    )
    agy_supervisor_after_child = "        unset AI_CLI_AGY_SIGN_IN_VERIFIED\n" if engine == "g" else ""
    agy_extra_tokens = " ".join(shlex.quote(arg) for arg in resolved_agy_args)
    resolved_claude_args = list(claude_args or []) if engine == "c" else []
    resolved_codex_args = list(codex_args or []) if engine == "cx" else []
    resolved_pi_args = list(pi_args or []) if engine == "p" else []
    if engine == "p":
        from . import pi_session as _pi_session

        pi_flags = _pi_session.launch_flags(pi_provider, pi_model, extra_args=resolved_pi_args)
    else:
        pi_flags = []
    pi_flag_tokens = (" " + " ".join(shlex.quote(arg) for arg in pi_flags)) if pi_flags else ""
    pi_extra_tokens = (" " + " ".join(shlex.quote(arg) for arg in resolved_pi_args)) if resolved_pi_args else ""
    if engine == "c":
        from . import session_model as _session_model

        policy = _session_model.load_policy()
        claude_policy_flags = (
            _session_model.claude_launch_flags(
                policy,
                is_firstmate=_session_model.is_firstmate_session(
                    ai_name, chief_session_name=_session_model.read_firstmate_session_name()
                ),
                existing_args=resolved_claude_args,
            )
            if policy is not None
            else []
        )
        claude_extra_flags = [
            *claude_policy_flags,
            *_session_model.claude_append_system_prompt_flags(resolved_claude_args),
            *resolved_claude_args,
        ]
    else:
        claude_extra_flags = []
    claude_flag_tokens = (" " + " ".join(shlex.quote(arg) for arg in claude_extra_flags)) if claude_extra_flags else ""
    codex_extra_tokens = (
        (" -- " + " ".join(shlex.quote(arg) for arg in resolved_codex_args)) if resolved_codex_args else ""
    )
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", project_prefix):
        raise ValueError("project_prefix has an invalid format")
    shell = {
        "ai_name": shlex.quote(ai_name),
        "session": shlex.quote(session),
        "engine": shlex.quote(engine),
        "prefix": shlex.quote(prefix),
        "project_prefix": shlex.quote(project_prefix),
        "uuid": shlex.quote(session_id_uuid or ""),
        "project_name": shlex.quote(project_name),
        "launch_log_path": shlex.quote(launch_log_path or ""),
    }
    cd_cmd = f"cd -- {shlex.quote(worktree_dir)}" if worktree_dir else ":"
    notify_cmd = 'ai internal notify "$tmux_session" "Agent Finished Task" 2>/dev/null || true' if notify else "true"
    try:
        from importlib.metadata import version as _pkg_version

        _template_version = _pkg_version("ai-cli-utils")
    except Exception:
        _template_version = "unknown"
    _template_commit = _current_update_commit()
    # Same interpreter the launcher hands tmux, baked in so a hot-reload/self-update
    # exec cannot resurrect a hard zsh dependency the launch path just resolved away.
    # ``or "bash"`` only guards template *generation* on a host with neither shell;
    # the launch path itself refuses to start in that case, with a real message.
    _session_shell = resolve_session_shell() or "bash"
    windows = _native_windows_launcher()
    if windows:
        # The MSYS2 shell runs this path itself (the child body below); forward slashes
        # are the spelling both it and Windows accept.
        _session_shell = _session_shell.replace("\\", "/")
    # The agent reset is the transport's restore sequence, rendered for printf, so the
    # two cannot drift apart again. Imported here: transport imports
    # this module at load time.
    from .config import config_file_text
    from .session_lifecycle import pinned_python
    from .session_registry import registry_path
    from .tmux_binary import shell_prelude

    _terminal_reset = rendered_terminal_reset()
    _emit_stamp_command = emit_stamp_command()
    # Read the current policy from the owning registry, even after project
    # environment loading changes PATH or XDG_STATE_HOME. `[session] auto_restart` is read from
    # config.toml at the same moment (config.auto_restart_enabled), so an edit applies at the
    # next exit with no relaunch; a missing, unreadable or malformed file leaves restarts on.
    _auto_restart_policy = f"'auto' if auto_restart_enabled({config_file_text()!r}) else 'auto_restart_off'"
    if probe:
        _relaunch_policy_command = shlex.join(
            pinned_python(f"from ai_cli.config import auto_restart_enabled; print({_auto_restart_policy})")
        )
    else:
        _relaunch_policy_command = shlex.join(
            pinned_python(
                "import json; from pathlib import Path; "
                "from ai_cli.config import auto_restart_enabled; "
                "from ai_cli.session_run_state import stops_restart_after_exit; "
                f"doc = json.loads(Path({registry_path().as_posix()!r}).read_text()); "
                f"record = next((r for r in doc['sessions'] "
                f"if r.get('kind') == 'local' and r.get('name') == {session!r}), {{}}); "
                f"print('never' if stops_restart_after_exit(record) else {_auto_restart_policy})"
            )
        )

    # `[session] restart_stop_window_seconds`, read at each clean exit like auto_restart above.
    _restart_window_command = shlex.join(
        pinned_python(
            "from ai_cli.config import restart_stop_window_seconds; "
            f"print(restart_stop_window_seconds({config_file_text()!r}))"
        )
    )

    # Resolve iTerm2 slot values for embedding in bash template
    _cfg = iterm2_cfg or {}
    _it2_color = (iterm2_slot.lstrip("#") if iterm2_slot else None) or "e74c3c"
    _it2_show_type = "1" if _cfg.get("iterm2", {}).get("tab_title", {}).get("show_type_symbol", True) else "0"
    _it2_show_status = "1" if _cfg.get("iterm2", {}).get("tab_title", {}).get("show_status_symbol", True) else "0"

    # Metadata baked into the template so `ai internal refresh-template` can regenerate it.
    _meta_dict = {
        "engine": engine,
        "ai_name": ai_name,
        "session": session,
        "prefix": prefix,
        "project_prefix": project_prefix,
        "session_id_uuid": session_id_uuid or "",
        "sandbox": sandbox,
        "worktree_dir": worktree_dir or "",
        "notify": notify,
        "is_remote": is_remote,
        "project_name": project_name,
        "iterm2_slot": iterm2_slot or "",
        "iterm2_cfg": iterm2_cfg or {},
        "pi_provider": pi_provider,
        "launch_log_path": launch_log_path or "",
    }
    if probe:
        _meta_dict["probe"] = True
        if probe_repo is not None:
            _meta_dict["probe_repo"] = str(probe_repo)
    if engine == "g":
        _meta_dict["agy_cmd"] = resolved_agy_cmd
        if resolved_agy_args:
            _meta_dict["agy_args"] = resolved_agy_args
        if agy_confined:
            _meta_dict["agy_confined"] = True
    if engine == "c" and resolved_claude_args:
        _meta_dict["claude_args"] = resolved_claude_args
    if engine == "cx" and resolved_codex_args:
        _meta_dict["codex_args"] = resolved_codex_args
    if engine == "p":
        if pi_model:
            _meta_dict["pi_model"] = pi_model
        if resolved_pi_args:
            _meta_dict["pi_args"] = resolved_pi_args
    _meta = json.dumps(_meta_dict)
    _generation_meta = json.dumps(
        {
            key: json.loads(_meta)[key]
            for key in (
                "engine",
                "ai_name",
                "session",
                "project_prefix",
                "project_name",
                "worktree_dir",
                "sandbox",
                "is_remote",
                "notify",
            )
        }
    )

    _codex_publisher_start, _codex_publisher_end = (
        (_CODEX_PUBLISHER_START, _CODEX_PUBLISHER_END) if engine == "cx" and _codex_publisher_configured() else ("", "")
    )
    _child_recovery = ' "$@"' if engine == "g" else ""
    _save_recovery = '      _agy_recovery_args=("$@")\n' if engine == "g" else ""
    _clear_recovery = "        set --\n" if engine == "g" else ""
    _keep_agy_failure = "        if ${_keep_agy_failure:-false}; then return; fi\n" if engine == "g" else ""
    _agy_startup_failure = (
        f"""          if [[ {shell["engine"]} == g ]]; then
            _ai_emit error exit "Antigravity startup failed (status 76)."
            if [[ -n "$_ai_launch_log" ]]; then
              _ai_emit info exit "Launch log: $_ai_launch_log"
            fi
            if [[ ! -f "$_ai_state_dir/session-final-exit-$tmux_session" ]]; then
              _ai_persist_exit unknown '{{"reason":"Antigravity startup failed","status":76}}'
            fi
            if tmux set-option -p -t "$TMUX_PANE" {KEEP_FAILED_PANE_OPTION} 1 2>/dev/null; then
              _keep_agy_failure=true
            fi
            exit 76
          fi
"""
        if engine == "g"
        else ""
    )
    _posix_child_run = f"""        # With job control disabled, Bash backgrounds a command with SIGINT and
        # SIGQUIT ignored and redirects stdin unless it is explicit. Reset the
        # dispositions in a short exec wrapper before the child shell starts,
        # retain stdin explicitly, and then wait interruptibly in this shell.
        python3 -c '{CHILD_BODY_SHIM}' \
          {shlex.quote(_session_shell)} "$_supervisor_script" --ai-cli-child-body{_child_recovery} <&0 &
        _child_pid=$!
        _supervisor_promote_child
        _promotion_status=$?
        if (( _promotion_status != 0 )); then
          # Reported only once the child is gone and the terminal is back: rendering
          # starts a process, and the stopped child must be released first.
          if (( _promotion_status == 2 )); then
            _promotion_failure="interrupted before the session shell reached the terminal foreground"
          elif [[ -n "${{_child_pgid:-}}" ]]; then
            _promotion_failure="could not promote the session shell's process group $_child_pgid to the terminal foreground"
          else
            _promotion_failure="the session shell never reported a process group, so it was never promoted to the terminal foreground"
          fi
          # The child wrapper parks waiting for this promotion to succeed. It
          # used to SIGSTOP itself, and a stopped process only records a SIGTERM
          # as pending, so a bare SIGTERM here left the wait below blocked
          # forever on a child that could never die. Continuing
          # its whole process group after the TERM still wakes anything in that
          # group that is stopped, so it sees the pending signal and exits.
          #
          # That CONT has to name the group the child REPORTED. It used to name
          # "-$_child_pid", and when a spawning wrapper sits in between, that
          # group has no members -- so the signal reached nothing and this wait
          # blocked forever anyway, which is the wedge that was measured live.
          kill -TERM "$_child_pid" 2>/dev/null || true
          if [[ -n "${{_child_pgid:-}}" ]] && [[ "$_child_pgid" =~ ^[0-9]+$ ]]; then
            kill -CONT -"$_child_pgid" 2>/dev/null || true
            kill -TERM -"$_child_pgid" 2>/dev/null || true
          fi
          kill -CONT "$_child_pid" 2>/dev/null || true
          _supervisor_wait_for_child || true
          # Leave the terminal owned by this supervisor. Exiting with the
          # foreground group pointing at something that never existed is why the
          # wedged pane could not deliver Ctrl+C to anything.
          _supervisor_restore_terminal || true
          rm -f "$_supervisor_child_ready_path"
          _ai_emit info terminal "$_promotion_failure"
          # A Ctrl+C while a child is still starting (a reload, a restart) is a
          # deliberate stop, so it ends the session the way a final exit does. An
          # `exit 1` here skipped the fenced teardown below, and the window's
          # remain-on-exit then kept a dead pane that took no input.
          # A real promotion failure still exits 1 and leaves its error on screen.
    # BEGIN RUN STATE promotion-interrupt
          (( _promotion_status == 2 )) && _ai_final_manual_exit
    # END RUN STATE
          (( _promotion_status == 2 )) && break
          exit 1
        fi
        _supervisor_wait_for_child
        _child_status=$?
        _supervisor_restore_terminal
        _supervisor_foreground=$?"""
    # Git Bash: the shell's process groups and terminal are emulated and the Python it
    # calls is native, so there is no group to hand the terminal to. The
    # child body runs as the supervisor's foreground command on the pane's console.
    _windows_child_run = f"""        # Native Windows: the child body runs as this shell's foreground command,
        # on the pane's console, and its exit status drives the loop below. There
        # is no process group to promote, and a foreground command keeps its SIGINT
        # disposition, so the child's own double Ctrl+C handling still applies.
        _child_pid=""
        {shlex.quote(_session_shell)} "$_supervisor_script" --ai-cli-child-body{_child_recovery}
        _child_status=$?
        _supervisor_foreground=0"""
    _child_run = _windows_child_run if windows else _posix_child_run
    _full_exit_option = " --full-exit-protocol" if not windows and engine in ("c", "cx", "g") else ""
    _supervisor_gate_pid = ' "$_ai_supervisor_pid"' if _full_exit_option else ""
    _full_exit_check = shlex.join(lifecycle_command(registry_path()))
    _agent_run = WINDOWS_AGENT_RUN if windows else POSIX_AGENT_RUN
    _scope_save, _scope_wrap, _scope_fallback, _scope_stop = session_scope_blocks(
        session_scope_slice(session)
        if sys.platform.startswith("linux") and _config.per_session_scope_enabled(config_file_text())
        else None
    )
    _child_int_windows = WINDOWS_CHILD_INT if windows else ""
    _windows_prelude = ""
    _signal_model_windows = ""
    _restore_terminal_windows = ""
    _watcher_lock_pid = "echo $$"
    _suspend_watchdog_start = f"""    if [[ -t 0 ]]; then
      python3 -c '{SUSPEND_WATCHDOG_SNIPPET}' "$$" </dev/null >/dev/null 2>>"${{_ai_launch_log:-/dev/null}}" &
      _suspend_watchdog_pid=$!
    fi
"""
    if windows:
        # `python3` on a Git Bash PATH is often missing or the Microsoft Store alias, and
        # the generation token below needs one: run this script's own snippets on the
        # launcher's interpreter.
        _windows_prelude = f'python3() {{ {shlex.quote(sys.executable.replace(chr(92), "/"))} "$@"; }}\n'
        # direnv is a native program, so `direnv export bash` hands this MSYS2 shell
        # PATH in its Windows spelling (`C:\...;C:\...`), and after the eval the shell
        # finds no command at all. Every export the script evaluates ends by putting
        # PATH back in the shell's own spelling, through a cygpath named by the path it
        # had before the eval, since the Windows spelling cannot find it.
        _windows_prelude += (
            "direnv() {\n"
            '  if [[ "${1:-} ${2:-}" != "export bash" ]]; then command direnv "$@"; return; fi\n'
            '  local _ai_cygpath=""\n'
            "  _ai_cygpath=$(command -v cygpath) || _ai_cygpath=/usr/bin/cygpath\n"
            '  command direnv "$@" || return\n'
            '  printf \'[[ "$PATH" == *";"* ]] && PATH=$(%q -u -p "$PATH")\\n\' "$_ai_cygpath"\n'
            "}\n"
        )
        _signal_model_windows = (
            '        _supervisor_signal_model_reason="native Windows programs have no POSIX process groups"\n'
            "        return 1\n"
        )
        # Nothing took the terminal from this shell, so there is nothing to restore.
        _restore_terminal_windows = "        return 0\n"
        _watcher_lock_pid = '_ai_native_pid "$$"'
        # Ctrl+Z stops no process group on a Windows console, and the watchdog's
        # os.kill(pid, 0) would send that pid a Ctrl+C there rather than probe it.
        _suspend_watchdog_start = ""
    # The script's bare `tmux` calls run the configured `[tmux] binary` (empty when unset,
    # so PATH decides as before); baked in at generation like the session shell above.
    return f"""{_msys_options_block(windows)}{shell_prelude()}{_windows_prelude}
    # The pane leader is deliberately stable.  Replaceable session bodies run as
    # children so a hot reload can never transfer the generation lease to a new
    # pane PID.
    _ai_cli_child_mode=false
    _ai_probe={"true" if probe else "false"}
    if [[ "${{1:-}}" == "--ai-cli-heartbeat-ticker" ]]; then
      shift
      tmux_session="$1"
      generation_token="$2"
      supervisor_pid="$3"
      while true; do
        # This ticker must end itself, because nothing else can. The supervisor's
        # EXIT trap kills it on a clean exit, but SIGKILL never runs a trap, and it
        # is spawned through os.setsid() below so that foreground-group changes
        # cannot reach it -- which equally places it outside every process group a
        # reaper could signal. Without this check a crashed pane leader left one
        # immortal ticker behind for the uptime of the machine, waking to spawn a
        # publish-heartbeat process twice a minute forever.
        #
        # kill -0 can be fooled by pid reuse, which would extend one ticker's life
        # rather than shorten it; checking once per iteration bounds the leak to a
        # single sleep interval either way.
        kill -0 "$supervisor_pid" 2>/dev/null || exit 0
        heartbeat_json=$(printf '{{"status": "WORKING", "project": "%s", "ai_name": "%s"}}' {shell["project_prefix"]} {shell["ai_name"]})
        ai internal publish-heartbeat "$tmux_session" "$heartbeat_json" "$generation_token" "$supervisor_pid" 2>/dev/null || true
        sleep 30 || exit 0
      done
    fi
    if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
      _ai_cli_child_mode=true
      shift
{_save_recovery}    fi
    _ai_launch_log={shell["launch_log_path"]}
    # Every message this script prints is one record from the `ai` renderer:
    # `_ai_emit <info|warning|error> <operation> <text>`. The script prints the
    # reply itself, so a renderer that cannot run (the entry point missing, or
    # mid-reinstall) or replies empty leaves the same grammar in plain text, and
    # the message is never lost. `ai internal emit` also sends the record to this
    # launch's log and to telemetry under `[output.sinks.*]`, and the
    # plain fallback is appended to the log here. In a supervisor that records its stderr in the launch log, fd 2 is that relay, so
    # the record goes to the terminal on fd 3.
    _ai_emit_terminal_fd=""
    _ai_emit() {{
      local _ai_emit_level="$1" _ai_emit_op="$2" _ai_emit_target=plain _ai_emit_plain="[session] $2: " _ai_emit_line="" _ai_emit_stamp=""
      shift 2
      _ai_close_progress
      [[ "$_ai_emit_level" == warning ]] && _ai_emit_plain+="Warning: "
      [[ "$_ai_emit_level" == error ]] && _ai_emit_plain+="Error: "
      _ai_emit_plain+="$*"
      if [[ -n "$_ai_emit_terminal_fd" ]]; then
        [[ -t 3 ]] && _ai_emit_target=terminal
      else
        [[ -t 2 ]] && _ai_emit_target=terminal
      fi
      # A Ctrl+C while the renderer runs must not cost the message.
      _ai_emit_line=$(trap '' INT; {LAUNCH_LOG_ENV}="$_ai_launch_log" ai internal emit session "$_ai_emit_level" "$_ai_emit_op" "$_ai_emit_target" "$*" 2>/dev/null) || _ai_emit_line=""
      if [[ -z "$_ai_emit_line" ]]; then
    # BEGIN EMIT STAMP
        # The plain line leads with the configured datetime, as a rendered one does (emit_stamp_command).
        _ai_emit_stamp=$({_emit_stamp_command} 2>/dev/null) || _ai_emit_stamp=""
    # END EMIT STAMP
        _ai_emit_line="${{_ai_emit_stamp:+$_ai_emit_stamp }}$_ai_emit_plain"
        if [[ -n "$_ai_launch_log" ]]; then
          printf '%s\n' "$_ai_emit_line" 2>/dev/null >> "$_ai_launch_log"
        fi
      fi
      if [[ -n "$_ai_emit_terminal_fd" ]]; then
        printf '%s\n' "$_ai_emit_line" >&3
      else
        printf '%s\n' "$_ai_emit_line" >&2
      fi
    }}
    # The one line ever left open on the pane is the supervisor's in-place reload row.
    # It is written by one process and must be ended by whichever writes
    # next, so a marker file records it: _ai_emit, the child before it starts the agent
    # and the supervisor's EXIT trap all close it, with a line ending and no Python start.
    _ai_progress_marker=""
    _ai_close_progress() {{
      [[ -n "$_ai_progress_marker" && -f "$_ai_progress_marker" ]] || return 0
      rm -f "$_ai_progress_marker"
      if [[ -n "$_ai_emit_terminal_fd" ]]; then
        printf '\\r\\n' >&3
      else
        printf '\\r\\n' >&2
      fi
    }}
    {session_state_functions(session)}
{_native_pid_function(windows)}    if ! $_ai_cli_child_mode; then
      # Preserve interactive stderr while recording supervisor-only diagnostics.
      # Child bodies restore fd 2 below so normal agent output does not grow this log.
      if [[ -n "$_ai_launch_log" ]]; then
        exec 3>&2
        _ai_emit_terminal_fd=3
        exec 2> >(while IFS= read -r _ai_log_line; do
          printf '%s %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S')" "$_ai_log_line" >> "$_ai_launch_log"
          # Relay, never pass through: a child line that carries no tag gets `[session] session:`.
          # A rendered record may lead with its datetime (`2026-01-15 13:30:00 EST [tag] ...`).
          # No `case` here: bash 3.2 (macOS /bin/bash) ends a process substitution at
          # the first unparenthesized case-pattern `)`, so the whole script fails to parse.
          if [[ "$_ai_log_line" == "["*"] "* || "$_ai_log_line" == [0-9][0-9][0-9][0-9]-*" ["*"] "* ]]; then
            printf '%s\n' "$_ai_log_line" >&3
          elif [[ -n "$_ai_log_line" ]]; then
            printf '[session] session: %s\n' "$_ai_log_line" >&3
          fi
        done)
      fi
      # These descriptors belong only to the supervisor that exported them.
      # A nested launch can inherit stale values from another session; establish
      # this supervisor's descriptors below instead of using those values.
      unset AI_CLI_SUPERVISOR_LEASE_FD AI_CLI_SUPERVISOR_TERMINAL_FD AI_CLI_SUPERVISOR_CHILD_READY_PATH
      tmux_session={shell["session"]}
      ai_name={shell["ai_name"]}
      engine={shell["engine"]}
      _ai_state_dir="${{XDG_STATE_HOME:-$HOME/.local/state}}/ai-cli-utils"
      mkdir -p "$_ai_state_dir/session-leases" "$_ai_state_dir/session-heartbeats"
      _ai_progress_marker="$_ai_state_dir/session-progress-open-$tmux_session"
      _ai_reload_reason_file="$_ai_state_dir/session-reload-reason-$tmux_session"
      _ai_reload_run_file="$_ai_state_dir/session-reload-run-$tmux_session"
      # A new supervisor starts a new Ctrl+C gesture. Replaceable children
      # below share these files only for this supervisor's lifetime.
      rm -f "$_ai_state_dir/session-int-escape-$tmux_session" \
        "$_ai_state_dir/session-int-exit-$tmux_session" \
        "$_ai_state_dir/session-agent-exits-$tmux_session" \
        "$_ai_progress_marker" "$_ai_reload_reason_file" "$_ai_reload_run_file"
    # BEGIN RUN STATE supervisor-generation
      _first_spawn_options=()
      if ! $_ai_probe; then
        if [[ "${{{FULL_EXIT_START_ENV}:-}}" == explicit ]]; then _first_spawn_options=(--explicit-start); fi
        _ai_supervisor_pid=$(_ai_native_pid "$$") || exit 1
        AI_CLI_RUN_GENERATION=$(ai sessions _begin "$tmux_session" --supervisor-pid "$_ai_supervisor_pid" --launch-metadata {shlex.quote(_generation_meta)}{_full_exit_option}) || exit 1
        export AI_CLI_RUN_GENERATION
        unset {FULL_EXIT_START_ENV}
      fi
    # END RUN STATE
      generation_token=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))' 2>/dev/null || true)
    # BEGIN RUN STATE generation-token-option
      # The token is passed to `ai` as a positional argument, and a urlsafe token starts with
      # "-" one time in 64, which the command reads as an option: the bind before the child
      # starts then fails and the supervisor exits. A leading letter keeps it an argument.
      # Bracketed because it runs only at supervisor start: a supervisor already running
      # without it still certifies for an in-place restart, which replaces only the child.
      if [[ "$generation_token" == -* ]]; then
        generation_token="g$generation_token"
      fi
    # END RUN STATE
      _supervisor_tmux_session_id=""
      _supervisor_tmux_ownership_established=false
      _reaper_evidence_enabled=false
      _reaper_lease_fd=""
      _supervisor_signal_model_reason=""
      _verify_supervisor_signal_model() {{
{_signal_model_windows}        # The supervisor must begin in the pane foreground group so it can
        # promote each separately grouped child to the terminal foreground.
        if ! set +m 2>/dev/null; then
          _supervisor_signal_model_reason="could not disable shell job control"
          return 1
        fi
        if [[ -o monitor ]]; then
          _supervisor_signal_model_reason="shell job control remains enabled"
          return 1
        fi
        if ! _supervisor_pgid=$(ps -o pgid= -p "$$" 2>/dev/null); then
          _supervisor_signal_model_reason="could not read supervisor process group"
          return 1
        fi
        if ! _terminal_pgid=$(ps -o tpgid= -p "$$" 2>/dev/null); then
          _supervisor_signal_model_reason="could not read terminal foreground process group"
          return 1
        fi
        _supervisor_pgid="${{_supervisor_pgid//[[:space:]]/}}"
        _terminal_pgid="${{_terminal_pgid//[[:space:]]/}}"
        if [[ ! "$_supervisor_pgid" =~ ^[0-9]+$ ]] || [[ ! "$_terminal_pgid" =~ ^[1-9][0-9]*$ ]]; then
          _supervisor_signal_model_reason="process-group probe returned an unusable value"
          return 1
        fi
        if [[ "$_supervisor_pgid" != "$_terminal_pgid" ]]; then
          _supervisor_signal_model_reason="supervisor is not in the terminal foreground process group"
          return 1
        fi
        return 0
      }}
      if _verify_supervisor_signal_model; then
        _supervisor_signal_model_verified=true
      else
        _supervisor_signal_model_verified=false
        _ai_emit info session "stale-session reaper evidence disabled: $_supervisor_signal_model_reason"
      fi
      if [[ -n "$generation_token" ]]; then
        _supervisor_tmux_session_id=$(tmux display-message -p '#{{session_id}}' 2>/dev/null || true)
      fi
      if [[ "$_supervisor_tmux_session_id" =~ ^[$][0-9]+$ ]] && tmux set-option -t "$_supervisor_tmux_session_id" @ai_cli_session_generation "$generation_token" 2>/dev/null; then
        _supervisor_tmux_ownership_established=true
      fi
      if $_supervisor_signal_model_verified && $_supervisor_tmux_ownership_established && ! $_ai_probe; then
        _lease_session=$(printf '%s' "$tmux_session" | base64 | tr '/+' '_-' | tr -d '=\\n')
        _lease_generation=$(printf '%s' "$generation_token" | base64 | tr '/+' '_-' | tr -d '=\\n')
        _lease_path="$_ai_state_dir/session-leases/${{_lease_session}}-${{_lease_generation}}.lock"
        # Descriptor 8 is named directly rather than auto-assigned with bash's
        # `exec {{var}}>file` form. That form needs bash 4.1+, and macOS still ships
        # bash 3.2.57 as /bin/bash, where it parses as a COMMAND name and `exec`
        # fails with `{{_reaper_lease_fd}}: not found` (rc 127) -- which killed the
        # pane before the agent ever launched, so tmux tore the session down and the
        # user saw a bare `[exited]`. resolve_session_shell falls back to bash on any
        # host without zsh, so this was reachable in production, not only in tests.
        # This script already names its descriptors directly (3 for the saved stderr,
        # 9 for the terminal dup); 8 continues that convention and is unused here.
        _reaper_lease_fd=8
        exec 8>"$_lease_path"
        if ai internal acquire-generation-lease "$_reaper_lease_fd"; then
          _reaper_evidence_enabled=true
          export AI_CLI_SUPERVISOR_LEASE_FD="$_reaper_lease_fd"
        else
          _supervisor_signal_model_reason="generation lease backend unavailable"
          _ai_emit info session "stale-session reaper evidence disabled: $_supervisor_signal_model_reason"
        fi
      fi
      _heartbeat_pid=""
      _supervisor_cleanup() {{
    # BEGIN RUN STATE cleanup-exit
        # EXIT also runs after terminal loss or an unexpectedly killed child.
        if [[ ! -f "$_ai_state_dir/session-final-exit-$tmux_session" ]]; then
          _ai_persist_exit terminal_quit_or_crash '{{"source":"supervisor cleanup"}}'
        fi
    # END RUN STATE
        _ai_close_progress
        [[ -n "$_heartbeat_pid" ]] && kill "$_heartbeat_pid" 2>/dev/null || true
    # BEGIN RUN STATE heartbeat-drain
        if [[ -n "$_heartbeat_pid" ]]; then
          # The ticker leads its own session, so its pid is its process group id.
          # Stop the whole group, in-flight heartbeat write included, and wait for it
          # to be gone: a write that lands after the revoke below would recreate the
          # record and keep the session looking supervised.
          kill -TERM -- "-$_heartbeat_pid" 2>/dev/null || true
          _heartbeat_wait=0
          while kill -0 -- "-$_heartbeat_pid" 2>/dev/null && (( _heartbeat_wait < 100 )); do
            sleep 0.05
            _heartbeat_wait=$((_heartbeat_wait + 1))
          done
        fi
    # END RUN STATE
        [[ -n "${{_supervisor_child_ready_path:-}}" ]] && rm -f "$_supervisor_child_ready_path"
        ai internal revoke-heartbeat "$tmux_session" "$generation_token" 2>/dev/null || true
        rm -f "$_ai_state_dir/session-meta-$tmux_session.json" \\
          "$_ai_state_dir/config-hash-$tmux_session" "$_ai_state_dir/config-changed-$tmux_session" \\
          "$_ai_state_dir/session-int-escape-$tmux_session" "$_ai_state_dir/session-int-exit-$tmux_session" \\
          "$_ai_state_dir/session-agent-exits-$tmux_session" "$_ai_reload_reason_file"
        ai internal release-color-slot "$ai_name" 2>/dev/null
        ai internal cleanup-session-files "$ai_name" 2>/dev/null
    # BEGIN RUN STATE maintenance-cleanup
        # A maintenance driver proves the pane is safe to remove after this supervisor exits.
        if ${{_full_exit_held:-false}}; then return; fi
    # END RUN STATE
{_scope_stop}{_keep_agy_failure}    # BEGIN RUN STATE return-client
        # A client `ai c` switched in from another tmux session goes back there before this
        # session ends, rather than leaving tmux with it (tmux_ownership.return_switched_client).
        if $_supervisor_tmux_ownership_established; then
          ai internal return-tmux-client "$_supervisor_tmux_session_id" 2>/dev/null || true
        fi
    # END RUN STATE
    # BEGIN TMUX CLEANUP
        if $_supervisor_tmux_ownership_established; then
          _supervisor_fence_result=$(tmux if-shell -F -t "$_supervisor_tmux_session_id" "#{{==:#{{session_id}}|#{{@ai_cli_session_generation}},$_supervisor_tmux_session_id|$generation_token}}" "kill-session -t '$_supervisor_tmux_session_id'" "display-message -p __ai_cli_ownership_mismatch__" 2>/dev/null || true)
          if [[ "$_supervisor_fence_result" == *"__ai_cli_ownership_mismatch__"* ]]; then
            _ai_emit info cleanup "refusing to kill tmux session: ownership fence mismatch"
          fi
        else
          _ai_emit info cleanup "skipping tmux session cleanup because supervisor ownership was not established"
        fi
    # END TMUX CLEANUP
      }}
      _supervisor_wait_for_child() {{
        # `wait` is interrupted by a trapped signal in Bash and zsh. Keep
        # waiting while the child is live so record-only supervisor signals do
        # not start a second child or leave the first child behind.
        #
        # The wait runs BEFORE the liveness check rather than behind it. `kill -0`
        # answers whether the OS still has the pid; whether a status can still be
        # collected is a different question, because the shell retains an exited
        # child's status until it is waited for exactly once. Gating the wait on
        # `kill -0` therefore discarded the status of any child that exited and was
        # reaped before this function was entered -- which a tty-backed child does
        # routinely, since promotion spends tens of milliseconds in a subprocess
        # before the wait begins. The lost status fell back to 0, and 0 means
        # "restart the child", so a clean 77 exit became an endless respawn loop
        # and the tmux session was never torn down.
        #
        # A gone child can still owe its exit status: a trapped signal can end the
        # `wait` just before the child exits and is reaped. One more `wait` collects
        # it; a shell with nothing left says 127. The exec shim parks rather than
        # stopping itself, because a stop in the job table made zsh report that stop
        # here, and then a wrong code from this second `wait`, in place of the exit.
    # BEGIN RUN STATE child-wait-signals
        # INT and WINCH are ignored for the length of the wait, not merely recorded. A
        # trapped signal that lands while bash is reaping the child can lose the child's
        # status outright: bash 5.2 then returned 128+n from the first `wait` and 255
        # from the second, for a child it had already reaped, so a terminal Ctrl+C's 130
        # read as a crash and the agent was started again. The counts only matter while a
        # child is being promoted, and that loop runs with the traps in place.
        trap '' INT WINCH
    # END RUN STATE
        _child_wait_status=0
        while :; do
          wait "$_child_pid"
          _child_wait_status=$?
          if ! kill -0 "$_child_pid" 2>/dev/null; then
            wait "$_child_pid" 2>/dev/null
            _child_reaped_status=$?
            (( _child_reaped_status != 127 )) && _child_wait_status=$_child_reaped_status
            break
          fi
        done
    # BEGIN RUN STATE child-wait-signals-restore
        trap '_supervisor_record_int' INT
        trap '_supervisor_record_winch' WINCH
    # END RUN STATE
        return "$_child_wait_status"
      }}
    # BEGIN RUN STATE promotion-step-wait
      _supervisor_run_promotion_step() {{
        # Every command the promotion loop runs is started in the background and
        # collected here with the `wait` builtin, never run in the foreground. bash 3.2
        # (macOS /bin/bash) without job control defers a SIGINT that arrives during a
        # foreground command until that command ends, and then drops it unless the
        # command exited normally or died of SIGINT; a press landing after the command
        # was reaped is dropped too. The INT trap never ran, the loop never saw the
        # press, and it retried for its whole budget and reported a promotion failure.
        # A SIGINT during `wait` always runs the trap, in every shell. The step reads
        # the terminal from fd 9, the copy kept for the exec wrapper, because zsh gives
        # a background command /dev/null on fd 0. A trap ends `wait` early, so this
        # waits again while the step lives.
        #
        # It never waits on a step that is already gone. bash 5.2 can lose the status
        # of a child that exits just as a trapped signal (a Ctrl+C, a pane resize)
        # interrupts `wait`, and still count that child as running. A second `wait` on
        # it then blocks for as long as any other child lives, and the session child
        # and the heartbeat ticker live until this loop ends: the press was counted and
        # never read, and the pane hung. So a step that ended inside an interrupted
        # `wait` keeps that wait's 128+n status, a failed attempt, which the loop
        # retries; promoting the same group again is harmless.
        "$@" <&9 &
        _promotion_step_pid=$!
        while :; do
          wait "$_promotion_step_pid"
          _promotion_step_status=$?
          kill -0 "$_promotion_step_pid" 2>/dev/null || break
        done
        return "$_promotion_step_status"
      }}
    # END RUN STATE
      _supervisor_promote_child() {{
        # A terminal-backed child becomes its own process group in the exec
        # wrapper and then reports that group. Promote the group the child
        # REPORTED, never "$_child_pid": `$!` is the pid this shell backgrounded,
        # which is the pid that called setpgrp() only if every wrapper in
        # between exec'd through. Where `python3` is a shim running `uv run`, uv
        # spawns the interpreter and waits, so the group belongs to a grandchild
        # and promoting `$!` hands the terminal to a group with no members --
        # measured live, and the cause of a pane that printed nothing, could not
        # be promoted, and could not even be interrupted.
        #
        # Returns 0 promoted, 2 interrupted, 1 never reported or not promotable.
        [[ -t 0 ]] || return 0
        trap '' TTOU
        _promotion_attempt=0
    # BEGIN RUN STATE promotion-deadline
        # The budget is wall-clock time, not the attempt count below. Each
        # attempt after the child reports starts a Python interpreter, which measured
        # about 1.4 s apiece on one macOS host, so the 3000-attempt bound sold as "30 s"
        # would hold a pane blank for over an hour there before reporting the failure.
        # The count stays only as an outer cap, which every attempt's 10 ms sleep keeps
        # beyond 30 s. `SECONDS` is a builtin in bash 3.2 and zsh, so reading it spawns
        # nothing. Bracketed so a supervisor started before this change still certifies.
        _promotion_budget_seconds=30
        _promotion_deadline=$((SECONDS + _promotion_budget_seconds))
    # END RUN STATE
        _child_pgid=""
        # Compare against a per-attempt baseline, not against zero. The INT
        # counter is cumulative for the life of the supervisor, and this loop
        # runs once per child: an earlier Ctrl+C that correctly restarted the
        # agent would otherwise abort every later promotion before it began.
        _promotion_int_baseline=$_supervisor_int_count
    # BEGIN RUN STATE promotion-int-baseline
        # The count as it stood before the child was spawned, not as it stands now: the
        # child starts in the background, so on a loaded host it can report its group, and
        # a Ctrl+C can be counted, before this shell gets here. Taken here, that press was
        # already in the baseline and the loop retried for its whole budget.
        _promotion_int_baseline=$_supervisor_spawn_int_count
    # END RUN STATE
        while (( _promotion_attempt < 3000 )); do
          if (( _supervisor_int_count > _promotion_int_baseline )); then
            # Ctrl+C while the terminal is being transferred must end this wait.
            # The INT trap only records, so without this check the keypress is
            # counted and then ignored for the rest of a 30-second window.
            return 2
          fi
          if [[ -s "$_supervisor_child_ready_path" ]]; then
            _child_pgid=""
            {{ read -r _child_pgid < "$_supervisor_child_ready_path"; }} 2>/dev/null || true
            if [[ "$_child_pgid" =~ ^[0-9]+$ ]] \\
              && _supervisor_run_promotion_step python3 -c '{PROMOTE_CHILD_SNIPPET}' "$_child_pgid" 2>/dev/null; then
              rm -f "$_supervisor_child_ready_path"
              return 0
            fi
          elif ! kill -0 "$_child_pid" 2>/dev/null; then
            return 1
          fi
          _supervisor_run_promotion_step sleep 0.01
          _promotion_attempt=$((_promotion_attempt + 1))
    # BEGIN RUN STATE promotion-deadline-check
          # A press counted during the attempt that used up the budget is still a press.
          (( _supervisor_int_count > _promotion_int_baseline )) && return 2
          (( SECONDS < _promotion_deadline )) || return 1
    # END RUN STATE
        done
        return 1
      }}
      _supervisor_restore_terminal() {{
{_restore_terminal_windows}        [[ -t 0 ]] || return 0
        trap '' TTOU
        python3 -c 'import os, signal, sys; signal.signal(signal.SIGTTOU, signal.SIG_IGN); os.tcsetpgrp(0, int(sys.argv[1]))' "$_supervisor_pgid" 2>/dev/null
      }}
      # Consecutive reloads share one in-place row: the reason, the attempt
      # and the time since the first, rendered by `ai internal progress`, which escalates
      # past the configured thresholds so a reload loop gets louder rather than looking
      # healthy. Only this shell spans reloads, so only it can count them, and it writes
      # the row only once it holds the terminal's foreground group again.
      _reload_count=0
      _reload_started=0
      _reload_reason=""
      _supervisor_show_reload() {{
        local _reload_fd=2 _reload_target=plain _reload_line=""
        [[ -n "$_ai_emit_terminal_fd" ]] && _reload_fd=3
        [[ -t $_reload_fd && "${{TERM:-}}" != dumb ]] && _reload_target=terminal
        _reload_line=$(trap '' INT; {LAUNCH_LOG_ENV}="$_ai_launch_log" ai internal progress session reload "$_reload_target" "$_reload_count" "$_reload_started" "$_reload_reason" 2>/dev/null) || _reload_line=""
        if [[ -z "$_reload_line" ]]; then
          # No renderer (the entry point is mid-reinstall, which is when an ai-cli update
          # reloads): one plain counted line per reload, and the loop carries on.
          if [[ "$_reload_reason" == ai-cli-updated ]]; then
            _ai_emit info reload "ai-cli updated, reloading the session template (attempt $_reload_count, $(( $(date +%s) - _reload_started ))s)"
          else
            _ai_emit info reload "session script updated, reloading (attempt $_reload_count, $(( $(date +%s) - _reload_started ))s)"
          fi
        elif [[ "$_reload_target" == terminal ]]; then
          printf '%s' "$_reload_line" >&$_reload_fd
          : > "$_ai_progress_marker"
        else
          printf '%s\n' "$_reload_line" >&$_reload_fd
        fi
      }}
      _supervisor_term() {{
        if $_supervisor_terminating; then
          return
        fi
        _supervisor_terminating=true
        if [[ -n "${{_child_pid:-}}" ]] && kill -0 "$_child_pid" 2>/dev/null; then
          kill -TERM "$_child_pid" 2>/dev/null || true
          _supervisor_wait_for_child || true
        fi
    # BEGIN RUN STATE supervisor-term
        # Persistence failure exits this shell, so first stop the child that
        # holds the pane and inherited output pipes.
        _ai_final_manual_exit
    # END RUN STATE
        exit 0
      }}
      _supervisor_terminating=false
      _supervisor_int_count=0
      _supervisor_winch_count=0
      _supervisor_record_int() {{ _supervisor_int_count=$((_supervisor_int_count + 1)); }}
      _supervisor_record_winch() {{ _supervisor_winch_count=$((_supervisor_winch_count + 1)); }}
      trap '_supervisor_record_int' INT
      trap '_supervisor_record_winch' WINCH
      trap '_supervisor_term' TERM
      trap '_supervisor_cleanup' EXIT
    # BEGIN RUN STATE exit-tmux-binding
      if $_supervisor_tmux_ownership_established && ! $_ai_probe; then
        ai sessions _bind-exit-tmux "$tmux_session" "$AI_CLI_RUN_GENERATION" "$_supervisor_tmux_session_id" "$generation_token" || exit 1
      fi
    # END RUN STATE
      _supervisor_script="$0"
      _supervisor_terminal_fd=""
      if [[ -t 0 ]]; then
        # zsh redirects a background command's fd 0 before its exec wrapper
        # runs. Preserve the pane terminal on a second descriptor for that
        # wrapper to restore after it has made the child a new process group.
        exec 9<&0
        _supervisor_terminal_fd=9
        export AI_CLI_SUPERVISOR_TERMINAL_FD="$_supervisor_terminal_fd"
      fi
      if $_reaper_evidence_enabled; then
        # A terminal-free companion owns only its timer. It starts a new session
        # before execing the ticker so foreground-group changes cannot affect it.
        python3 -c 'import os, sys; fd = os.environ.get("AI_CLI_SUPERVISOR_LEASE_FD"); fd and os.close(int(fd)); os.setsid(); os.execv(sys.argv[1], sys.argv[1:])' \
          {shlex.quote(_session_shell)} "$_supervisor_script" --ai-cli-heartbeat-ticker "$tmux_session" "$generation_token" "$$" \
          </dev/null >/dev/null 2>&1 &
        _heartbeat_pid=$!
        disown "$_heartbeat_pid" 2>/dev/null || true
      fi
    # BEGIN RUN STATE maintenance-admission
      _full_exit_held=false
      _check_full_exit() {{
        if {str(windows).lower()} || $_ai_probe || [[ -z "${{AI_CLI_RUN_GENERATION:-}}" ]]; then return; fi
        local _decision
        if _decision=$({_full_exit_check} sessions _supervisor-full-exit "$tmux_session" "$AI_CLI_RUN_GENERATION"{_supervisor_gate_pid} "$@") && [[ "$_decision" == continue ]]; then
          return
        fi
        _full_exit_held=true
      }}
    # END RUN STATE
{agy_supervisor_init}      while true; do
    # BEGIN RUN STATE maintenance-spawn-gate
        _check_full_exit "${{_first_spawn_options[@]}}"
        _first_spawn_options=()
        if $_full_exit_held; then break; fi
    # END RUN STATE
        if [[ -f "$_ai_state_dir/sessions/$tmux_session.sh" ]]; then
          _supervisor_script="$_ai_state_dir/sessions/$tmux_session.sh"
        fi
    # BEGIN RUN STATE final-exit-reset
        rm -f "$_ai_state_dir/session-final-exit-$tmux_session"
    # END RUN STATE
        _supervisor_child_ready_path=$(mktemp "$_ai_state_dir/child-ready.XXXXXX") || exit 1
        export AI_CLI_SUPERVISOR_CHILD_READY_PATH="$_supervisor_child_ready_path"
    # BEGIN RUN STATE promotion-int-baseline
        _supervisor_spawn_int_count=$_supervisor_int_count
    # END RUN STATE
{agy_supervisor_before_child}{_child_run}
{agy_supervisor_after_child}{_clear_recovery}        rm -f "$_supervisor_child_ready_path"
    # BEGIN RUN STATE maintenance-restart-gate
        _check_full_exit
        if $_full_exit_held; then break; fi
    # END RUN STATE
        if [[ -f "$_ai_state_dir/session-int-exit-$tmux_session" ]]; then
    # BEGIN RUN STATE supervisor-interrupt
          _ai_final_manual_exit
    # END RUN STATE
          break
        fi
        # 78 requests a refreshed child after a stable-script/self-update check;
        # 77 is clean local final exit and 79 is remote recovery-shell completion.
        if (( _child_status == 77 || _child_status == 79 || _child_status == 130 )); then
    # BEGIN RUN STATE supervisor-final-exit
          _ai_final_manual_exit
    # END RUN STATE
          break
        fi
    # BEGIN RUN STATE startup-failure
        if (( _child_status == 76 )); then
{_agy_startup_failure}          if [[ ! -f "$_ai_state_dir/session-final-exit-$tmux_session" ]]; then
            _ai_emit error exit "Session startup persistence failed."
            _ai_persist_exit unknown '{{"reason":"startup persistence failed"}}'
          fi
          break
        fi
    # END RUN STATE
    # BEGIN SHELL RETURN policy
        # Template refreshes replace the body without starting another agent.
        # All other replacements obey the current session policy. A policy that stops
        # restarts ends the session like any other final exit: the teardown below ends the
        # tmux session, and the attached client returns to the shell that ran `ai c`.
        if (( _child_status != 78 )); then
          _relaunch_policy=$({_relaunch_policy_command} 2>/dev/null)
          if [[ "$_relaunch_policy" == never || "$_relaunch_policy" == auto_restart_off ]]; then
            if [[ "$_relaunch_policy" == auto_restart_off ]]; then
              _ai_emit info exit {shlex.quote(f"not restarting: [session] auto_restart = false in {config_file_text()}")}
            else
              _ai_emit info exit {shlex.quote(f"not restarting: relaunch policy never (`ai sessions policy {session} auto` restores restarts)")}
            fi
            _ai_final_manual_exit
            break
          fi
        fi
    # END SHELL RETURN
        # A reload names its reason in the state file, and the file, not the exit
        # status, is the signal: a child that exits at once can still lose its status
        # to the stop its promotion left pending. An exit without a reason (the remote
        # recovery shell's `exit 78` relaunch, a normal restart) ends the run.
        _reload_reason=""
        # The group owns the redirect: a failed `<` on the read itself reports before
        # any `2>` on that command applies, and zsh reports it on the shell's own stderr,
        # so the missing file printed an error on every exit.
        {{ read -r _reload_reason < "$_ai_reload_reason_file"; }} 2>/dev/null || true
        rm -f "$_ai_reload_reason_file"
        if [[ -n "$_reload_reason" ]]; then
          # A child that reached its agent start removed the run file, so this reload
          # begins a new run even though that child then reloaded.
          [[ -f "$_ai_reload_run_file" ]] || _reload_count=0
          (( _reload_count == 0 )) && _reload_started=$(date +%s)
          _reload_count=$((_reload_count + 1))
          : > "$_ai_reload_run_file"
          (( _supervisor_foreground == 0 )) && _supervisor_show_reload
        else
          _reload_count=0
        fi
      done
    # BEGIN RUN STATE final-exit-message
      _ai_emit info exit "Auto-restart stopped. Returning to the calling shell."
    # END RUN STATE
      exit 0
    fi
    # BEGIN RUN STATE child-stderr-restore
    # Restore from the descriptor the running supervisor holds, never from this script's own
    # launch log: the supervisor lives for the whole session while each child is started from
    # the script as an attaching `ai c` last rewrote it, so the two can disagree. Keyed on the
    # log alone, a child against a supervisor that saved nothing printed `3: bad file
    # descriptor` on every restart, and a child rendered without a log left its agent's stderr
    # in the relay. With no saved descriptor, fd 2 already is the terminal; naming it 3 keeps
    # the log-keyed restore below (which certifies running pre-feature programs) a no-op.
    if {{ : >&3; }} 2>/dev/null; then
      exec 2>&3
    else
      exec 3>&2
    fi
    # END RUN STATE
    if [[ -n "${{_ai_launch_log:-}}" ]]; then
      exec 2>&3
    fi
    # BEGIN LAUNCH LOG child
    # This body's stderr is the pane, not the supervisor's log relay, so every `ai internal`
    # it runs (the resume lookup, the .envrc approval, migrations) records into the launch log
    # itself, stamped as it emits: `ai internal` attaches the log this variable names. run_agent
    # removes it again from the agent's environment.
    if [[ -n "${{_ai_launch_log:-}}" ]]; then
      export {LAUNCH_LOG_ENV}="$_ai_launch_log"
    else
      unset {LAUNCH_LOG_ENV}
    fi
    # END LAUNCH LOG
    # BEGIN LAUNCH LOG child-stderr
    # A program this body runs that is not `ai` (direnv, the shell's own `cd`) prints no record,
    # so its stderr reached only the pane. `_ai_logged CMD...` runs CMD with stderr in a file,
    # then appends each line to the launch log and replays it to the pane. Bounded to the one
    # command: a relay on the whole body would outlive it through every background job.
    _ai_logged() {{
      local _ai_logged_err _ai_logged_status _ai_logged_line
      if [[ -z "${{_ai_launch_log:-}}" ]] || ! _ai_logged_err=$(mktemp 2>/dev/null); then
        "$@"
        return
      fi
      "$@" 2>"$_ai_logged_err"
      _ai_logged_status=$?
      while IFS= read -r _ai_logged_line || [[ -n "$_ai_logged_line" ]]; do
        if [[ -n "$_ai_logged_line" ]]; then
          printf '%s %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S')" "[session] stderr: $_ai_logged_line" 2>/dev/null >> "$_ai_launch_log"
        fi
        printf '%s\n' "$_ai_logged_line" >&2
      done < "$_ai_logged_err"
      rm -f "$_ai_logged_err"
      return $_ai_logged_status
    }}
    # END LAUNCH LOG
    _ai_logged {cd_cmd}
    direnv_root="$PWD"
    tmux_session={shell["session"]}
    _ai_state_dir="${{XDG_STATE_HOME:-$HOME/.local/state}}/ai-cli-utils"
    mkdir -p "$_ai_state_dir/iterm2" "$_ai_state_dir/sessions"
    # BEGIN RUN STATE legacy-child-generation
    # A supported pre-feature supervisor cannot pass a run-state generation.
    # Its refreshed child acquires one before any agent or final-exit path runs.
    if ! $_ai_probe && [[ -z "${{AI_CLI_RUN_GENERATION:-}}" ]]; then
      # Old supervisors restart every status except 77/79. Install the clean-stop
      # traps before Python starts, including its imports and error reporting.
      trap 'exit 77' INT
      trap 'exit 79' TERM
      _begin_failures_file="$_ai_state_dir/session-begin-failures-$tmux_session"
      _begin_failures=0
      if [[ -f "$_begin_failures_file" ]]; then
        IFS= read -r _begin_failures < "$_begin_failures_file" || true
      fi
      [[ "$_begin_failures" =~ ^[0-9]{{1,2}}$ ]] || _begin_failures=0
      _begin_stop() {{
        printf 'session %s: %s; not retrying\\n' "$tmux_session" "$1" >&2
        exit 77
      }}
      _ai_supervisor_pid=$(_ai_native_pid "$$") || _begin_stop "cannot name this shell to the session record"
      if AI_CLI_RUN_GENERATION=$(ai sessions _begin "$tmux_session" --supervisor-pid "$_ai_supervisor_pid" --launch-metadata {shlex.quote(_generation_meta)}); then
        printf '0\\n' > "$_begin_failures_file" || _begin_stop "cannot reset generation failure counter"
      else
        _begin_failures=$((10#$_begin_failures + 1))
        printf '%s\\n' "$_begin_failures" > "$_begin_failures_file" || _begin_stop "cannot persist generation failure counter"
        if (( _begin_failures >= 20 )); then
          _begin_stop "cannot acquire a durable supervisor generation after 20 consecutive failures (see error above)"
        fi
        _begin_delay=1
        for (( _begin_attempt=1; _begin_attempt<_begin_failures && _begin_delay<30; _begin_attempt++ )); do
          _begin_delay=$((_begin_delay * 2))
        done
        (( _begin_delay > 30 )) && _begin_delay=30
        # The traps alone are not enough here: a group signal can reach `sleep` and be
        # reaped before it is pending in this shell, which then reaches `exit 76` and
        # never runs the trap. The interrupted sleep's own status says what happened.
        sleep "$_begin_delay"
        case $? in
          (130) exit 77 ;;
          (143) exit 79 ;;
        esac
        exit 76
      fi
      export AI_CLI_RUN_GENERATION
      trap - INT TERM
    fi
    # END RUN STATE
    _ai_progress_marker="$_ai_state_dir/session-progress-open-$tmux_session"
    _ai_reload_reason_file="$_ai_state_dir/session-reload-reason-$tmux_session"
    _ai_reload_run_file="$_ai_state_dir/session-reload-run-$tmux_session"
    # A managed session can restart its agent after a normal exit. Load the
    # project environment into this persistent shell once, rather than running
    # `direnv exec` for every replacement agent (and re-emitting .envrc output).
    agent_direnv_initialized=false
    active_agent_pid=""
    _child_term() {{
      # The supervisor relays only a supervisor-directed SIGTERM to this child.
      # The active agent shares the terminal process group, but receives this
      # explicit copy as well so child shutdown cannot orphan it.
      if [[ -n "$active_agent_pid" ]] && kill -0 "$active_agent_pid" 2>/dev/null; then
        kill -TERM "$active_agent_pid" 2>/dev/null || true
        wait "$active_agent_pid" 2>/dev/null || true
      fi
      exit 143
    }}
    trap '_child_term' TERM
    _child_int_deadline=0
    _child_int_escape_file="$_ai_state_dir/session-int-escape-$tmux_session"
    _child_int_exit_file="$_ai_state_dir/session-int-exit-$tmux_session"
    _child_saved_int_deadline=$(cat "$_child_int_escape_file" 2>/dev/null || echo "")
    _child_int_now=$(date +%s)
    if [[ "$_child_saved_int_deadline" == "pending" ]]; then
      :
    elif [[ "$_child_saved_int_deadline" =~ ^[0-9]+$ ]]; then
      # The foreground agent may exit from the first Ctrl+C, causing this
      # replaceable child to restart before the user can send the second one.
      # Keep the escape window in session state so a restart or hot reload does
      # not turn that second Ctrl+C into another first press.
      _child_int_deadline=$((_child_int_now + 3))
      printf '%s\n' "$_child_int_deadline" > "$_child_int_escape_file"
    else
      rm -f "$_child_int_escape_file"
    fi
    # A lone Ctrl+C reaches whatever is running in this foreground process
    # group directly (the active agent handles its own single-press UX; a
    # synchronous preflight command like `ai internal resolve-continue-target`
    # below just dies and is retried on the next line). Without a trap here,
    # bash's default SIGINT disposition kills THIS WRAPPER outright on that
    # same first Ctrl+C -- and the supervisor's restart-unless-clean-exit loop
    # then spawns a brand new child, re-running direnv init and every
    # preflight step from scratch. If the user is still pressing Ctrl+C (as
    # when trying to interrupt a stuck launch), each fresh child dies the same
    # way before it can ever register a deliberate exit, producing an
    # unbreakable crash-restart loop -- visible as the direnv "blocked"
    # warning repeating and Ctrl+C landing inside random Python subprocess
    # startups. Mirrors the supervisor's own double-press window
    # so a second Ctrl+C within 3s reliably exits instead.
    _child_record_int() {{
{_child_int_windows}    # BEGIN RUN STATE child-int-pending-fastpath
      _child_saved_int_deadline=""
      {{ read -r _child_saved_int_deadline < "$_child_int_escape_file"; }} 2>/dev/null || _child_saved_int_deadline=""
      if [[ "$_child_saved_int_deadline" == "pending" ]]; then
        printf '%s\n' "exit" > "$_child_int_exit_file"
        rm -f "$_child_int_escape_file"
        if [[ -n "$active_agent_pid" ]] && kill -0 "$active_agent_pid" 2>/dev/null; then
          kill -TERM "$active_agent_pid" 2>/dev/null || true
          wait "$active_agent_pid" 2>/dev/null || true
        fi
        return
      fi
    # END RUN STATE
      _child_int_now=$(date +%s)
      _child_saved_int_deadline=$(cat "$_child_int_escape_file" 2>/dev/null || echo "")
      if [[ "$_child_saved_int_deadline" == "pending" ]] || \
        ( [[ "$_child_saved_int_deadline" =~ ^[0-9]+$ ]] && (( _child_int_now <= _child_saved_int_deadline )) ); then
        rm -f "$_child_int_escape_file"
        # zsh does not reliably honor `exit` or retain trap-local state when a
        # trap races background-job startup or interrupts `wait`. Record the
        # request in session state so ordinary child flow and the stable
        # supervisor can both finish independently of child exit status.
        printf '%s\n' "exit" > "$_child_int_exit_file"
        if [[ -n "$active_agent_pid" ]] && kill -0 "$active_agent_pid" 2>/dev/null; then
          kill -TERM "$active_agent_pid" 2>/dev/null || true
          wait "$active_agent_pid" 2>/dev/null || true
        fi
        return
      fi
      _child_int_deadline=$((_child_int_now + 3))
      printf '%s\n' "$_child_int_deadline" > "$_child_int_escape_file"
      # In the background: a shell drops a second SIGINT that lands while its INT trap is
      # still running, and rendering takes a Python start. The deadline is already
      # written, so the trap must return at once for the second press to be seen.
      _ai_emit info exit "Ctrl+C again within 3s to exit" &
    }}
    trap '_child_record_int' INT
    # Input modes an agent arms (SGR mouse tracking, modifyOtherKeys, the kitty
    # keyboard stack, bracketed paste, focus events) are PANE state in tmux and
    # outlive the process that armed them. An agent that dies without disarming
    # them, along with a raw-mode line discipline, hands the pane to its
    # replacement in that state: mouse motion arrives as `CSI < 35;x;y M` text and
    # Ctrl+C as `CSI 27;5;99 ~` bytes instead of SIGINT, so neither the new agent
    # nor this wrapper's double Ctrl+C exit can be reached. Reset on
    # both sides of every agent, then drop the reports already queued.
    _reset_agent_terminal() {{
      [[ -t 0 ]] || return 0
      if [[ -t 1 ]]; then
        printf {_terminal_reset}
      fi
      stty sane 2>/dev/null || true
      {shlex.quote(sys.executable)} -c 'from ai_cli.transport import flush_terminal_input; flush_terminal_input()' 2>/dev/null || true
    }}
    run_agent() {{
      agent_attempted=true
{_scope_save}      if ! $agent_direnv_initialized; then
        agent_direnv_initialized=true
        # `direnv export bash` is the same shell integration mechanism used by
        # direnv's hook.  Evaluating it here gives every restarted agent the
        # initial environment without re-evaluating .envrc or reprinting its
        # banner.  direnv remains optional: a failed export leaves the agent
        # runnable, just as the bare launch path does.
        if command -v direnv >/dev/null 2>&1; then
          if _direnv_exports="$(_ai_logged direnv export bash)"; then
            eval "$_direnv_exports"
          else
            _ai_emit warning direnv "direnv could not load $direnv_root/.envrc — starting without the project environment."
          fi
        fi
      fi
      if [[ -f "$_child_int_exit_file" ]]; then
    # BEGIN RUN STATE child-preflight-exit
        _ai_final_manual_exit
    # END RUN STATE
        exit 77
      fi
    # BEGIN PLUGIN REFRESH preflight
      # Use the launcher's interpreter: a system python3 may not have this package.
      if [[ "$1" == claude ]] && command -v claude >/dev/null 2>&1; then
        _plugin_records=$({shlex.quote(sys.executable)} -c 'from ai_cli.plugin_refresh import refresh_plugins; refresh_plugins()' 2>/dev/null)
        if [[ $? -ne 0 ]]; then
          _ai_emit warning refresh "Plugin refresh helper failed; continuing launch"
        else
          while IFS=$'\\t' read -r _plugin_level _plugin_message; do
            [[ -n "$_plugin_level" ]] && _ai_emit "$_plugin_level" refresh "$_plugin_message"
          done <<< "$_plugin_records"
        fi
      fi
    # END PLUGIN REFRESH
    # BEGIN BACKGROUND ATTACH client-environment
      # Scrub after direnv has loaded. The viewer can start the shared daemon,
      # and the target worker already has its own environment.
      if [[ "$1" == claude && "${{2:-}}" == attach ]]; then
        set -- env {" ".join(f"-u {key}" for key in DAEMON_IDENTITY_ENV)} "$@"
      fi
    # END BACKGROUND ATTACH
    # BEGIN CODEX DISPLAY
      # Codex's native clipboard needs a display. Without one in this shell, give this
      # Codex process (never the shell or tmux) the pair of the user's own verified
      # local graphical session; the helper writes why it found none to the launch log.
      if [[ "$1" == codex || ( "${{2:-}}" == -m && "${{3:-}}" == ai_cli.codex_session ) ]] && [[ -z "${{DISPLAY:-}}" || -z "${{XAUTHORITY:-}}" ]]; then
        _cx_display="" _cx_authority=""
        _cx_display_reply=$({LAUNCH_LOG_ENV}="$_ai_launch_log" ai internal resolve-codex-display 2>/dev/null) || _cx_display_reply=""
        while IFS= read -r _cx_display_line; do
          if [[ "$_cx_display_line" == DISPLAY=* ]]; then
            _cx_display="${{_cx_display_line#DISPLAY=}}"
          elif [[ "$_cx_display_line" == XAUTHORITY=* ]]; then
            _cx_authority="${{_cx_display_line#XAUTHORITY=}}"
          fi
        done <<< "$_cx_display_reply"
        if [[ -n "$_cx_display" && -n "$_cx_authority" ]]; then
          set -- env "DISPLAY=$_cx_display" "XAUTHORITY=$_cx_authority" "$@"
        fi
      fi
    # END CODEX DISPLAY
    # BEGIN PINNED RESTART exec
      if ${{_restart_event_completion:-false}}; then
        set -- {shlex.quote(sys.executable)} -m ai_cli.main internal restart-exec "$tmux_session" "$@"
      fi
    # END PINNED RESTART
    # BEGIN RUN STATE terminal-size-hold
      # An agent whose renderer cannot draw in a very narrow pane exits, and a restart into
      # that same pane exited again at once: three such exits, or one inside the quick-exit
      # window, stopped the session and ended its tmux session under the attached client.
      # So an agent starts only once the terminal is big enough. Only a measured size holds
      # the start: no terminal, or one that reports 0x0, starts it as before. A double
      # Ctrl+C stops the session here as it does anywhere in this body.
      # A Ctrl+C that lands on `stty` fails it; that is a press, not a lost terminal, so a
      # failed measurement on a terminal is retried. Only a failure with no press pending
      # counts toward the three in a row that end the hold.
      _agent_size_held=false
      _agent_size_failures=0
      while [[ ! -f "$_child_int_exit_file" ]]; do
        if ! _agent_size=$(stty size 2>/dev/null); then
          [[ -t 0 ]] && (( _agent_size_failures < 3 )) || break
          [[ -f "$_child_int_escape_file" ]] || _agent_size_failures=$((_agent_size_failures + 1))
          sleep 0.5 2>/dev/null || true
          continue
        fi
        _agent_size_failures=0
        read -r _agent_rows _agent_columns <<< "$_agent_size"
        [[ "$_agent_rows" =~ ^[0-9]+$ && "$_agent_columns" =~ ^[0-9]+$ ]] || break
        (( _agent_rows > 0 && _agent_columns > 0 )) || break
        (( _agent_columns < {MIN_AGENT_COLUMNS} || _agent_rows < {MIN_AGENT_ROWS} )) || break
        if ! $_agent_size_held; then
          _agent_size_held=true
          _ai_emit warning terminal "Waiting to start the agent: the terminal is $_agent_columns columns by $_agent_rows rows, and an agent needs at least {MIN_AGENT_COLUMNS} by {MIN_AGENT_ROWS}. Widen the pane, or press Ctrl+C twice to stop."
        fi
        sleep 0.5 2>/dev/null || true
      done
      # The second press can land on `stty` and end the loop through its failure.
      if [[ -f "$_child_int_exit_file" ]]; then
        _ai_final_manual_exit
        exit 77
      fi
      if $_agent_size_held; then
        _ai_emit info terminal "The terminal is $_agent_columns columns by $_agent_rows rows; starting the agent."
      fi
    # END RUN STATE
    # BEGIN LAUNCH LOG agent
      # The launch log variable is for this body's own `ai internal` calls; the agent and the
      # hooks it runs must not write into the session's launch log. Unset in the shell, not with
      # `env -u`, so starting the agent needs no program beyond the agent itself; the agent is
      # forked without it, and it is exported again once the agent has exited (below).
      unset {LAUNCH_LOG_ENV}
      if [[ -n "${{_ai_launch_log:-}}" ]] && {{
        [[ "${{2:-}}" == -m && ( "${{3:-}}" == ai_cli.agy_session || "${{3:-}}" == ai_cli.codex_session ) ]] ||
        [[ "${{1:-}}" == env && "${{4:-}}" == -m && "${{5:-}}" == ai_cli.agy_session ]]
      }}; then
        export {LAUNCH_LOG_ENV}="$_ai_launch_log"
      fi
    # END LAUNCH LOG
    # BEGIN LAUNCH LOG agent-env
      # The session reads its own launch log through this path (`ai show-launch-logs` finds it
      # by AI_SESSION_NAME as well); the agent writes straight to the pane, as before.
      if [[ -n "${{_ai_launch_log:-}}" ]]; then
        export {SESSION_LAUNCH_LOG_ENV}="$_ai_launch_log"
      fi
    # END LAUNCH LOG
{_scope_wrap}      # Non-interactive shells redirect a background job's stdin from /dev/null.
      # Bash honors <&0, but zsh performs that redirect after the fd duplication;
      # reopening the controlling terminal works for both while preserving the
      # background PID used for signal forwarding. Prefer the resolved device:
      # macOS kqueue cannot poll an fd opened through the /dev/tty alias.
      _reset_agent_terminal
{_agent_run}{_scope_fallback}      active_agent_pid=""
    # BEGIN LAUNCH LOG agent-exit
      # The agent is gone: this body's own `ai internal` calls after it (the version check,
      # the template refresh) record into the launch log again.
      if [[ -n "${{_ai_launch_log:-}}" ]]; then
        export {LAUNCH_LOG_ENV}="$_ai_launch_log"
      fi
    # END LAUNCH LOG
    # BEGIN LAUNCH DIAGNOSTICS
      # Take the pane tail before the reset or a restart destroys its contents.
      # Measure the runtime before starting diagnostics so they cannot move the restart guard.
      agent_elapsed=$(( $(date +%s) - start_ts ))
    # BEGIN RUN STATE agent-elapsed-fallback
      # A `date` that prints nothing (a killed or failed fork) left the start empty or made the
      # run minus the epoch, which the quick-exit check took for a failed start and stopped the
      # session. Only a read that provably failed falls back to the shell's own SECONDS, so a
      # `date` stand-in still sets the run time.
      if [[ ! "$start_ts" =~ ^[0-9]+$ ]] || (( agent_elapsed < 0 )); then
        agent_elapsed=$(( SECONDS - _agent_started_seconds ))
      fi
    # END RUN STATE
      if [[ -n "$_ai_launch_log" || -n "${{{AGENT_DIAGNOSTIC_ENV}:-}}" ]]; then
        {shlex.quote(sys.executable)} -c 'import sys; from ai_cli.launch_logging import record_shell_agent_exit; record_shell_agent_exit(*sys.argv[1:])' \
          "$_ai_launch_log" "$ai_name" "$engine" "$agent_exit_code" "$agent_elapsed" ||
          _ai_emit warning exit "$ai_name: agent exited with status $agent_exit_code after ${{agent_elapsed}}s"
      fi
    # END LAUNCH DIAGNOSTICS
      _reset_agent_terminal
      if [[ -f "$_child_int_exit_file" ]]; then
    # BEGIN RUN STATE child-agent-exit
        _ai_final_manual_exit
    # END RUN STATE
        exit 77
      fi
      _child_int_now=$(date +%s)
      _child_saved_int_deadline=$(cat "$_child_int_escape_file" 2>/dev/null || echo "")
      if [[ "$_child_saved_int_deadline" =~ ^[0-9]+$ ]] && \
        (( agent_exit_code == 130 || _child_int_now <= _child_saved_int_deadline )); then
        # Restart/reload work is not an opportunity for the user to address a
        # live agent. In particular, zsh may spend the entire original window
        # unwinding a SIGINT-exited agent (status 130). Give the replacement a
        # complete escape window, while normal later exits still expire stale
        # first presses below.
        if (( agent_exit_code == 130 )); then
          printf '%s\n' "pending" > "$_child_int_escape_file"
        else
          _child_int_deadline=$((_child_int_now + 3))
          printf '%s\n' "$_child_int_deadline" > "$_child_int_escape_file"
        fi
      elif [[ -n "$_child_saved_int_deadline" ]]; then
        rm -f "$_child_int_escape_file"
      fi
    # BEGIN RUN STATE codex-startup-failure
      if [[ "$engine" == cx ]] && (( agent_exit_code == 76 )); then
        _ai_persist_exit unknown '{{"reason":"Codex launch refused or exited with status 76","status":76}}'
      fi
    # END RUN STATE
      # The launch loop owns exit handling through agent_exit_code below. Returning
      # success keeps a non-zero agent status from being interpreted as a shell
      # failure before that loop can apply its restart guards.
      return 0
    }}
    first_run=true
    ai_name={shell["ai_name"]}
    engine={shell["engine"]}
    # If this script was exec'd by hot-reload, AI_SESSION_STARTED is set in the tmux
    # env — skip first-run-only setup so CC relaunches cleanly without re-running
    # iTerm2 fleet wait, or session-broker on each auto-restart.
    if [[ "$(tmux show-environment -t "$tmux_session" AI_SESSION_STARTED 2>/dev/null)" == "AI_SESSION_STARTED=1" ]]; then
      first_run=false
    fi
    # BEGIN RUN STATE launch-reason
    # The launch reason belongs to the launch that set it, and only its first agent start reads
    # it. That agent keeps it, marked as this session's, so an `ai c` run from inside the
    # session starts fresh; a later agent and a new pane in this tmux session never get it.
    if $first_run && [[ -n "${{{LAUNCH_REASON_VAR}:-}}" ]]; then
      export {INHERITED_LAUNCH_REASON_VAR}="${LAUNCH_REASON_VAR}"
    elif ! $first_run; then
      unset {LAUNCH_REASON_VAR} {INHERITED_LAUNCH_REASON_VAR}
    fi
    tmux set-environment -t "=$tmux_session" -r {LAUNCH_REASON_VAR} 2>/dev/null || true
    # END RUN STATE
    _template_version={shlex.quote(_template_version)}
    _template_commit={shlex.quote(_template_commit)}
    uuid={shell["uuid"]}
    project_prefix={shell["project_prefix"]}
    project_name={shell["project_name"]}
    # One mtime probe, GNU form FIRST, validated to be an integer.
    #
    # The old inline chain was `stat -f "%m" p || stat -c "%Y" p || echo 0`, a
    # macOS-first idiom that misbehaves on GNU coreutils: there `-f` means
    # FILESYSTEM status and `%m` is not a token, so `%m` is consumed as a
    # filename. Measured on Linux 2026-09-06, that single command prints a
    # multi-line filesystem report FOR THE REAL FILE on stdout, errors about
    # `%m` on stderr, and exits 1. The non-zero exit is what made it dangerous
    # rather than merely wrong: the `||` then ran the GNU branch too, so the
    # captured value was the report CONCATENATED with the real mtime -- and the
    # report embeds the live `Blocks: ... Free:` / `Inodes: ... Free:` counters.
    # Two probes seconds apart therefore differed whenever anything on the box
    # allocated or freed a block, so the loop-top comparison below fired on
    # essentially every iteration: reload, exit 78, relaunch, forever.
    #
    # Returns a bare integer, or EMPTY when it cannot tell. Empty rather than
    # "0" on purpose: "0" is a value, and a value compares unequal to a real
    # mtime, which is the same false-positive that caused the loop.
    _file_mtime() {{
      local _fm_path="$1" _fm=""
      _fm=$(stat -c "%Y" "$_fm_path" 2>/dev/null) || _fm=""
      if [[ ! "$_fm" =~ ^[0-9]+$ ]]; then
        _fm=$(stat -f "%m" "$_fm_path" 2>/dev/null) || _fm=""
      fi
      [[ "$_fm" =~ ^[0-9]+$ ]] || _fm=""
      printf '%s' "$_fm"
    }}
    # Stable script path — written by `ai c` on every launch/re-attach.
    # Mtime changes when a new version is installed and `ai c` re-attaches.
    _script_stable_path="$_ai_state_dir/sessions/$tmux_session.sh"
    _script_start_mtime=$(_file_mtime "$_script_stable_path")
    printf '%s' {shlex.quote(_meta)} > "$_ai_state_dir/session-meta-$tmux_session.json"

    # iTerm2 slot assigned by Python at launch time (collision-free lease system).
    # These variables are constant for the lifetime of this session.
    # Profile name is deterministic: ai-cli:$ai_name (generated Dynamic Profile).
    _iterm2_color="{_it2_color}"
    _iterm2_show_type_sym="{_it2_show_type}"
    _iterm2_show_status_sym="{_it2_show_status}"

    # --dangerously-skip-permissions is blocked when running as root
    if [[ $(id -u) -eq 0 ]]{" || true" if sandbox else ""}; then
      claude_perms_flag=""
      claude_mode_settings_flag=""
      claude_mode_settings=""
    else
      claude_perms_flag="--dangerously-skip-permissions"
      claude_mode_settings_flag={shlex.quote(CLAUDE_UNLOCKED_SETTINGS[0])}
      claude_mode_settings={shlex.quote(CLAUDE_UNLOCKED_SETTINGS[1])}
    fi

    if [[ "$engine" == "c" ]]; then
      prompt_file="$_ai_state_dir/cc-resume-prompt-$tmux_session"
    else
      reload_file="$_ai_state_dir/gg-reload-$tmux_session"
      restart_file="$_ai_state_dir/gg-restart-$tmux_session"
      prompt_file="$_ai_state_dir/gg-resume-prompt-$tmux_session"
    fi
    lock_file="$_ai_state_dir/ai-watcher-lock-$tmux_session"

    export AI_TMUX_SESSION="$tmux_session"
    export {env_var_prefix}_TMUX_SESSION="$tmux_session"
    watcher_pid=""

    start_watcher() {{
      if [[ -n "$watcher_pid" ]]; then
        kill "$watcher_pid" 2>/dev/null || true
        watcher_pid=""
      fi
      rm -f "$lock_file"

      ({_watcher_lock_pid} > "$lock_file"
      trap 'rm -f "$lock_file"' EXIT
      counter=0
      while true; do
        (( counter++ ))

        if [[ "$engine" == "g" && -f "$reload_file" ]]; then
          rm -f "$reload_file"
          tmux send-keys -t "$tmux_session" Escape
          sleep 0.2
          tmux send-keys -t "$tmux_session" C-u
          tmux send-keys -t "$tmux_session" "/memory reload" C-m
        fi
        if [[ "$engine" == "g" && -f "$restart_file" ]]; then
          rm -f "$restart_file"
          tmux send-keys -t "$tmux_session" Escape
          sleep 0.2
          tmux send-keys -t "$tmux_session" C-u
          tmux send-keys -t "$tmux_session" "R"
        fi
        # One tick per second — every duration in this loop is counted in ticks
        # ("counter >= 10" == 10s, "counter % 30" == every 30s). This must actually
        # block: `read -t 1 < /dev/null` does not, because /dev/null returns EOF
        # immediately, which turned this into a busy loop firing tmux/ai/sha256sum
        # subprocesses at ~140 Hz for the life of every session.
        sleep 1
      done) &
      watcher_pid=$!
    }}

    # Refresh non-destructive process-hygiene state before the agent starts.
    # Session lifecycle code must never signal another session's processes.
    ai ps cron &>/dev/null || true

    # Auto-start sync watch and memory watch (PID files prevent duplicates).
    # sync watch is gated on [sync] auto_watch in config.toml (default on — see
    # config.py); --auto marks this as the launch path so a machine that does not
    # sync can decline without losing the hand-run command.
    ai sync watch --auto &>/dev/null &
    ai memory watch &>/dev/null &

    # iTerm2 fleet management: set profile, tab color, pane title.
    # Color slot was assigned by Python before tmux launched (collision-free lease).
    # _it2: wraps OSC sequences in DCS passthrough when inside tmux.
    _it2() {{
      if [[ -n "$TMUX" ]]; then
        printf '\\033Ptmux;\\033%b\\033\\\\' "$1" || true
      else
        printf '%b' "$1" || true
      fi
    }}

    # Rename the pane iTerm2 shows this tmux session in.  `set-iterm2-name`
    # resolves the target pane from the session's live client tty, so it always
    # hits the pane the user is currently viewing and can never collide with
    # another session (unlike the old shared-GUID scheme).  Only fires
    # when the session is attached — a detached session has no client tty and
    # must not touch any pane.  Falls back to OSC 1 when not attached, and when
    # `set-iterm2-name` renamed nothing: on the remote end of `ai c -R` there is
    # no iTerm2 to script, and the escape sequence is the only way the session's
    # own name reaches the pane over ssh.
    _is_iterm2_terminal() {{
      [[ -n "${{WT_SESSION:-}}" ]] && return 1
      if [[ "${{TERM_PROGRAM:-}}" == "iTerm.app" ]]; then
        return 0
      fi
      if [[ -n "${{TERM_PROGRAM:-}}" && "$TERM_PROGRAM" != "tmux" && "$TERM_PROGRAM" != "screen" ]]; then
        return 1
      fi
      [[ "${{LC_TERMINAL:-}}" == "iTerm2" ]]
    }}

    _iterm2_rename() {{
      local dname="$1"
      if [[ "$(uname -s 2>/dev/null)" == Darwin ]] && [[ $(tmux list-clients -t "$tmux_session" 2>/dev/null | wc -l) -gt 0 ]]; then
        ( ai internal set-iterm2-name "$tmux_session" "$dname" 2>/dev/null || _it2 "\\033]1;$dname\\007" ) &
      else
        _it2 "\\033]1;$dname\\007"
      fi
    }}

    _iterm2_fleet_setup() {{
      _is_iterm2_terminal || return 0
      local sname="$1"
      # Profile name is deterministic — matches the Dynamic Profile generated by Python
      local _profile="ai-cli:$ai_name"
      _it2 "\\033]1337;SetProfile=$_profile\\007"
      _it2 "\\033]1337;SetColors=tab=$_iterm2_color\\007"
      _iterm2_rename "$sname"
    }}

    # iTerm2 status updates: re-emit pane title with optional status symbol.
    _iterm2_status() {{
      _is_iterm2_terminal || return 0
      local _st="$1" stype="$2" sname="$3"
      local type_sym="" sym=""
      [[ "$_iterm2_show_type_sym" == "1" ]] && {{
        [[ "$stype" == "cc" ]]     && type_sym="* "
        [[ "$stype" == "gemini" || "$stype" == "agy" ]] && type_sym="✦ "
        [[ "$stype" == "pi" ]]     && type_sym="π "
      }}
      if [[ "$_iterm2_show_status_sym" == "1" ]]; then
        sym="▶"
        case "$_st" in
          (done)     sym="✓" ;;
          (error)    sym="✗" ;;
          (resuming) sym="↻" ;;
          (waiting)  sym="⏸" ;;
        esac
        sym="$sym "
      fi
      _iterm2_rename "${{type_sym}}${{sym}}$sname"
    }}

    # Extract session number from ai_name (e.g., "session-3" → "3") for downstream hooks.
    # Anchored on the hyphen: a host alias may itself end in digits.
    _session_num=$(printf '%s\\n' "$ai_name" | sed -nE 's/.*-([0-9]+)$/\\1/p')
    # BEGIN RUN STATE human-name-number
    # A human name (letters) is read as a base-27 numeral with a as 1, which gives every
    # name its own number, the same one ai_cli.session_naming.name_number computes.
    # Bracketed so a supervisor started before human names still compares compatible.
    if [[ -z "$_session_num" && "${{ai_name##*-}}" =~ ^[a-z]+$ ]]; then
      _name_tail="${{ai_name##*-}}"
      _session_num=0
      for (( _i=0; _i<${{#_name_tail}}; _i++ )); do
        _code=$(printf '%d' "'${{_name_tail:_i:1}}")
        _session_num=$(( _session_num * 27 + _code - 96 ))
      done
    fi
    # END RUN STATE
    _session_num="${{_session_num:-1}}"
    _session_type="cc"
    [[ "$engine" == "g" ]] && _session_type="agy"
    [[ "$engine" == "p" ]] && _session_type="pi"

    # Export for CC Notification hook to use
    export ITERM2_SESSION_NUM="$_session_num"
    export ITERM2_SESSION_TYPE="$_session_type"

    # Stable task namespace: pin the CC task list to the session name so it survives
    # process restarts and context-file reloads without orphaning open tasks.
    # CC creates ~/.claude/tasks/$ai_name/ as a permanent, human-readable namespace.
    # (anthropics/claude-code#20664 — CLAUDE_CODE_TASK_LIST_ID env var override)
    [[ "$engine" == "c" ]] && export CLAUDE_CODE_TASK_LIST_ID="$ai_name"
    # BEGIN RUN STATE agent-identity-env
    # Every agent sees its canonical session name, and a Codex session also gets the
    # task-list id per-session tools read, so it resolves as a Claude Code session does.
    export AI_SESSION_NAME="$ai_name"
    if [[ "$engine" == "cx" ]]; then export CLAUDE_CODE_TASK_LIST_ID="$ai_name"; fi
    # END RUN STATE

    # Only the persistent supervisor owns final cleanup.  A child may be replaced
    # many times, so its EXIT trap can stop only its per-child monitor.
    #
    # The -n guard is load-bearing on zsh, not defensive style. There, `kill ""`
    # signals the CURRENT PROCESS GROUP rather than erroring, so an empty
    # watcher_pid made this trap SIGTERM the child's own group during teardown
    # (bash treats it as a harmless error). `2>/dev/null` hid the message and did
    # nothing about the signal. watcher_pid is legitimately empty both before a
    # watcher starts and after the branch above stops one and resets it.
    _suspend_watchdog_pid=""
    trap '[[ -n "$watcher_pid" ]] && kill "$watcher_pid" 2>/dev/null; [[ -n "$_suspend_watchdog_pid" ]] && kill "$_suspend_watchdog_pid" 2>/dev/null; rm -f "$lock_file"' EXIT
    # Ctrl+Z stops this whole foreground group and nothing in the pane can continue
    # it; see SUSPEND_WATCHDOG_SNIPPET. One per child body, so a hot
    # reload carries it into a running session at its next agent restart.
{_suspend_watchdog_start}
    agent_exit_count_file="$_ai_state_dir/session-agent-exits-$tmux_session"
    while true; do
      # A double Ctrl+C can be recorded by a prior replaceable child. Honor it
      # before any per-launch preflight, especially direnv initialization.
      if [[ -f "$_child_int_exit_file" ]]; then
    # BEGIN RUN STATE child-inherited-exit
        _ai_final_manual_exit
    # END RUN STATE
        exit 77
      fi
      _child_saved_int_deadline=$(cat "$_child_int_escape_file" 2>/dev/null || echo "")
      if [[ "$_child_saved_int_deadline" == "pending" ]]; then
        :
      elif [[ "$_child_saved_int_deadline" =~ ^[0-9]+$ ]]; then
        _child_int_now=$(date +%s)
        _child_int_deadline=$((_child_int_now + 3))
        printf '%s\n' "$_child_int_deadline" > "$_child_int_escape_file"
      fi
      # Hot-reload: if `ai c` wrote a fresh script to the stable path (e.g. after
      # `ai update`), exec it now so new template takes effect on this CC restart.
      # Runs at loop top so the running CC process is undisturbed; takes effect on
      # the restart after CC exits.  AI_SESSION_STARTED guard in the new script
      # ensures first_run=false so no duplicate setup runs.
      if [[ -f "$_script_stable_path" ]]; then
        _cur_mtime=$(_file_mtime "$_script_stable_path")
        # Fail CLOSED: an unknown mtime on either side means "do not reload".
        # Reading an unmeasurable probe as "changed" is what looped forever.
        if [[ -n "$_cur_mtime" && -n "$_script_start_mtime" && "$_cur_mtime" != "$_script_start_mtime" ]]; then
          # The supervisor shows the reload; this child only names why it is asking.
          printf '%s\n' script-updated > "$_ai_reload_reason_file"
          exit 78
        fi
      fi
      # Not reloading: end the supervisor's reload row before anything here writes, and
      # its run, so a reload after this agent counts from 1.
      _ai_close_progress
      rm -f "$_ai_reload_run_file"
    # BEGIN HOST REFRESH launch
      # Refresh on every launch, before direnv and the agent inherit this shell.
      _host_line=$(ai internal resolve-host-env 2>/dev/null) || _host_line=""
      _host_source=${{_host_line%% *}}
      _host_value=${{_host_line#* }}
      if [[ "$_host_source" == login-shell || "$_host_source" == tmux ]] && \\
        [[ "$_host_value" =~ ^[A-Za-z0-9._-]+$ ]]; then
        if [[ "$_host_value" != "${{AI_HOST:-}}" ]]; then
          _host_label="$_host_source"
          [[ "$_host_label" == login-shell ]] && _host_label="login shell"
          _ai_emit info host "AI_HOST source=$_host_label: ${{AI_HOST:-<unset>}} -> $_host_value"
        fi
        export AI_HOST="$_host_value"
      else
        _ai_emit info host "AI_HOST source=inherited: keeping ${{AI_HOST:-<unset>}} (fresh value unavailable)"
      fi
    # END HOST REFRESH
    # BEGIN MIGRATION FINISH
      # A restart never goes back through `ai c`, which finishes a migration recorded for
      # this name before the first agent starts. No agent runs here, so finish one now; a
      # refusal or a part left only warns, and the agent restarts either way.
      if ! $first_run; then
        {LAUNCH_LOG_ENV}="$_ai_launch_log" ai internal finish-migrations "$tmux_session" "$ai_name" || true
      fi
    # END MIGRATION FINISH
      start_watcher
      start_ts=$(date +%s)
      agent_attempted=false
      # Re-emit iTerm2 setup + set status to running.
      # On first launch, wait for the tmux client to attach — DCS passthrough sequences
      # are discarded when no client is connected, so firing before attach is a no-op.
      # The wait is bounded by elapsed time, not by its poll count: each poll forks
      # tmux, and on a loaded host that fork alone outlasts the sleep.
      if $first_run && [[ -n "$TMUX" ]]; then
        _cli_wait_until=$((SECONDS + 2))
        while [[ $( tmux list-clients -t "$tmux_session" 2>/dev/null | wc -l ) -eq 0 ]] && (( SECONDS < _cli_wait_until )); do
          sleep 0.05
        done
      fi
      _iterm2_fleet_setup "$tmux_session"
      _iterm2_status "running" "$_session_type" "$tmux_session"

    # BEGIN RUN STATE running
      _ai_mark_running || exit 76
    # END RUN STATE
      (ai internal publish-event "$tmux_session" "START" 2>/dev/null || true) &
      (ai internal publish-session-event "$tmux_session" "started" 2>/dev/null || true) &

      if [[ -f "scripts/session-broker.py" ]] && $first_run; then
        # Run async so CC launches immediately. Context file written in background;
        # available by the time the first real prompt is processed.
        timeout 20 python3 scripts/session-broker.py --engine "$engine" &>/dev/null &
      fi

      # Pre-launch settings override. Some Claude Code feature checks resolve
      # once, very early in process startup, before a same-process settings
      # change (e.g. one written by a SessionStart hook) can influence them.
      # Writing the override here, before the agent process starts at all,
      # sidesteps that ordering entirely instead of racing it. Runs on every
      # launch and every restart, not just first run, since it sits
      # ahead of every run_agent invocation below.
      if [[ "$engine" == "c" ]]; then
        python3 -c "
import json, os
path = '.claude/settings.local.json'
data = {{}}
if os.path.exists(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception:
        data = {{}}
data.setdefault('env', {{}})['DISABLE_GROWTHBOOK'] = ''
with open(path, 'w') as f:
    json.dump(data, f, indent=2)
" 2>/dev/null || true
      fi

    # BEGIN PINNED RESTART resolution
      _restart_requested=false
      _restart_event_completion=false
      bg_target=""
      _restart_fenced=false
      _restart_request="$_ai_state_dir/restart-session/$tmux_session.request.json"
      while [[ "$engine" == "c" && -e "$_restart_request" ]]; do
        matched_file=$(ai internal restart-pin "$tmux_session" "$ai_name")
        _pin_status=$?
        if [[ ( $_pin_status -eq 0 || $_pin_status -eq 4 ) && -n "$matched_file" ]]; then
          if [[ $_pin_status -eq 4 ]]; then
            _restart_event_completion=true
          fi
          _restart_requested=true
          resolve_status=0
          break
        elif [[ $_pin_status -eq 3 ]]; then
          break
        fi
        if ! $_restart_fenced; then
          _restart_remedy=$(ai internal restart-remedy "$tmux_session")
          [[ -n "$_restart_remedy" ]] || _restart_remedy="after validating the pinned session, retry with: ai --restart-session $tmux_session"
          _ai_emit warning session "Restart request fenced; $_restart_remedy"
          _restart_fenced=true
        fi
        # Keep this child parked instead of asking the supervisor to relaunch it.
        # Recovery must change the durable request; elapsed time never clears it.
        sleep 5
      done
      if ! $_restart_requested; then
    # END PINNED RESTART
      # Resolve before every Claude Code launch so its exact transcript UUID can
      # be passed to --resume.
      if [[ "$engine" == "c" ]]; then
    # BEGIN RESTART TRANSCRIPT
        _cc_restart=""
        if ! $first_run || [[ -n "${{{LAUNCH_REASON_VAR}:-}}" ]]; then _cc_restart="--restart"; fi
        _resolve_cc_transcript() {{
          matched_file=$(ai internal resolve-continue-target "$PWD" "$ai_name" ${{_cc_restart:+"$_cc_restart"}})
          resolve_status=$?
    # BEGIN TRANSCRIPT RESTORE restart
          # 74 is a failed transcript restore; it is stopped below, with its output kept on screen.
          if [[ $resolve_status -eq 74 ]]; then return 0; fi
    # END TRANSCRIPT RESTORE
          if [[ -n "$_cc_restart" && $resolve_status -ne 0 && $resolve_status -ne 2 ]]; then
            _ai_persist_exit unknown '{{"reason":"restart transcript resolution refused"}}'
            exit 77
          fi
        }}
        _resolve_cc_transcript
    # END RESTART TRANSCRIPT
      fi
    # BEGIN BACKGROUND ATTACH resolution
      # A conversation moved to the background ("Move to background and exit")
      # is still running there: attach to it instead of resuming a second copy
      # beside it, with or without a resume prompt. The lookup exits 75 to hold
      # while a resume would start a second writer and the live copy cannot be
      # told from none, or while a waiting prompt would land on a copy that is
      # mid-turn. A hold is bounded: it re-checks every few seconds, and once it
      # reaches either configured bound (elapsed seconds or attempt count, both
      # read by the lookup on each call) the lookup exits 76, writes a UR line
      # and this script parks. It never resumes beside the live copy either way.
      _bg_gave_up=false
      if [[ "$engine" == "c" ]]; then
        _bg_resume=""
        _bg_prompted=""
        _bg_conversation=""
        if [[ -n "$_cc_restart" && -n "$matched_file" ]]; then
          _bg_conversation="--session-id=${{matched_file##*[/\\\\]}}"
          _bg_conversation="${{_bg_conversation%.jsonl}}"
        fi
        if [[ -n "$matched_file" && ( $resolve_status -eq 0 || -n "$_cc_restart" ) ]]; then _bg_resume="--resume-follows"; fi
        if [[ -f "$prompt_file" ]]; then _bg_prompted="--prompted"; fi
        _bg_warned=false
        _bg_hold_start=$(date +%s)
        _bg_relaunch_started_at=$_bg_hold_start
        _bg_attempt=0
        while true; do
          _bg_status=0
          _bg_attempt=$((_bg_attempt + 1))
          _bg_held=$(( $(date +%s) - _bg_hold_start ))
          bg_target=$(ai internal resolve-background-target "$PWD" "$ai_name" "$tmux_session" ${{_bg_resume:+"$_bg_resume"}} ${{_bg_prompted:+"$_bg_prompted"}} ${{_bg_conversation:+"$_bg_conversation"}} "--held-seconds=$_bg_held" "--hold-attempt=$_bg_attempt" "--relaunch-started-at=$_bg_relaunch_started_at" --defer-hold-warning) || _bg_status=$?
          if [[ $_bg_status -eq 76 ]]; then _bg_gave_up=true; fi
          # A lookup that crashed cannot say there is no live copy: when a resume
          # would follow, hold on any failure, not only 75. Ask a separate config
          # read for the attempt limit so even a broken resolver cannot loop forever.
          if [[ -n "$_bg_resume" && $_bg_status -ne 0 && $_bg_status -ne 73 && $_bg_status -ne 75 && $_bg_status -ne 76 ]]; then
            _bg_max_attempts=$(ai internal background-hold-attempt-limit 2>/dev/null) || _bg_max_attempts=2
            [[ "$_bg_max_attempts" =~ ^[1-9][0-9]*$ ]] || _bg_max_attempts=2
            if (( _bg_attempt >= _bg_max_attempts )); then _bg_gave_up=true; else _bg_status=75; fi
          fi
          [[ $_bg_status -eq 75 ]] || break
          bg_target=""
          if ! $_bg_warned; then
            _ai_emit warning session "Relaunch held: a live background copy of $ai_name may exist, so it is not resumed beside it"
            _bg_warned=true
          fi
          sleep 5
        done
        if [[ $_bg_status -ne 0 ]]; then bg_target=""; fi
        # 73: the lookup stopped a copy hosted in another session's environment. Its
        # conversation is now the newest transcript, so resolve the resume target again.
        if [[ $_bg_status -eq 73 ]]; then
          _resolve_cc_transcript
        fi
        if [[ -n "$_cc_restart" && $resolve_status -eq 2 && -z "$bg_target" && $_bg_gave_up == false ]]; then
          _ai_persist_exit unknown '{{"reason":"restart transcript is still running"}}'
          exit 77
        fi
        if [[ $resolve_status -eq 2 && -z "$bg_target" && $_bg_gave_up == false ]]; then
          _ai_emit warning session "Launch held: $ai_name's Claude Code session is still running, so a second copy is not started beside it. Waiting for it to exit (run 'claude agents' to find it)."
          while [[ $resolve_status -eq 2 ]]; do
            sleep 5
            _resolve_cc_transcript 2>/dev/null
          done
          if [[ $resolve_status -eq 74 ]]; then _resolve_cc_transcript; fi
        fi
      fi
    # END BACKGROUND ATTACH
    # BEGIN TRANSCRIPT RESTORE resolve-failed
      # 74: the [resume_restore] command failed for an archived transcript. Resuming
      # or starting fresh would both lose the conversation, so stop here.
      if [[ "$engine" == "c" && $resolve_status -eq 74 ]]; then
        _ai_emit error resume "Resume of $ai_name stopped: the transcript restore failed (output above). Fix it, then run 'ai c $ai_name'."
        _ai_persist_exit unknown '{{"reason":"transcript restore failed"}}'
        break
      fi
    # END TRANSCRIPT RESTORE
    # BEGIN BACKGROUND ATTACH parked
      if $_bg_gave_up; then
        _ai_emit warning session "Relaunch parked: a live background copy of $ai_name stayed busy or unreadable for ${{_bg_held}}s, so it was not resumed beside it. Check 'claude agents', then run 'ai c $ai_name' to try again."
    # BEGIN RUN STATE background-parked
        _ai_persist_exit unknown '{{"reason":"relaunch parked beside a live background copy"}}'
    # END RUN STATE
        break
      fi
    # END BACKGROUND ATTACH

    # BEGIN PINNED RESTART resolver-end
      fi
    # END PINNED RESTART

    # BEGIN PROJECT ENV prepare
      # Every agent start, first and restart alike, approves this worktree's .envrc with the
      # launcher's own policy before run_agent loads it: direnv keys an approval on the file's
      # content, so a sync or merge since the last start leaves it blocked. The helper exits 0
      # whenever there is nothing to approve (no direnv, no .envrc, a bypass), so any other
      # status, its own refusal or a helper that could not run at all, ends the session like
      # any other stop and never starts an agent without its environment.
      _project_env_status=0
      ai internal prepare-project-env "$PWD" "$tmux_session" || _project_env_status=$?
      if (( _project_env_status == {PROJECT_ENV_REFUSED_EXIT} )); then
        _ai_persist_exit unknown '{{"reason":"project environment not approved"}}'
        break
      elif (( _project_env_status != 0 )); then
        _ai_emit error direnv "could not check the .envrc approval: 'ai internal prepare-project-env' exited $_project_env_status, so no agent was started. Run 'ai internal prepare-project-env $PWD' to see why, then 'ai c $ai_name'; or set AI_CLI_SKIP_DIRENV=1 to start without the check."
        _ai_persist_exit unknown '{{"reason":"project environment check failed"}}'
        break
      fi
    # END PROJECT ENV

    # BEGIN CODEX THREAD
      # Codex resumes the thread its slot record confirmed, else the thread that carries
      # this session's name (ai_cli.codex_session). A launch with no named thread is named
      # once: `/rename $ai_name` is typed after Codex starts, and a waiting resume prompt is
      # handed to the namer so it lands after the name; otherwise the prompt rides on the
      # launch. docs/designs/codex-session-naming.md.
      _run_codex() {{
        if ! ${{agent_direnv_initialized:-false}}; then
          agent_direnv_initialized=true
          # Codex needs run_agent's environment before resolving native identity.
          # Mark it initialized so run_agent retains that same environment.
          if command -v direnv >/dev/null 2>&1; then
            if _direnv_exports="$(_ai_logged direnv export bash)"; then
              eval "$_direnv_exports"
            else
              _ai_emit warning direnv "direnv could not load $direnv_root/.envrc — starting without the project environment."
            fi
          fi
        fi
        # Record this pane for the thread, so a tool inside Codex finds its own pane even
        # when the app-server it runs under inherited a pane that has since closed.
        (ai internal bind-codex-pane "${{TMUX_PANE:-}}" "$ai_name" >/dev/null 2>&1 || true) &
        if [[ $# -gt 0 ]]; then printf '%s' "$1" > "$prompt_file.codex"; fi
        if [[ -z "$(ai internal resolve-codex-session "$ai_name" 2>/dev/null)" ]]; then
          local _cx_namer=(ai internal name-codex-session "$tmux_session" "$ai_name")
          if [[ $# -gt 0 ]]; then _cx_namer+=(--prompt-file "$prompt_file.codex"); fi
          ({LAUNCH_LOG_ENV}="$_ai_launch_log" "${{_cx_namer[@]}}" >/dev/null 2>&1 || true) &
        elif [[ $# -gt 0 ]]; then
          export AI_CLI_CODEX_PROMPT_FILE="$prompt_file.codex"
        fi
{_codex_publisher_start}        run_agent {shlex.quote(sys.executable)} -m ai_cli.codex_session launch "$_ai_state_dir/sessions/$tmux_session.codex.json" "$PWD" "$tmux_session" "$first_run" {"paired-host-tmux" if is_remote else "local-tmux"}{" --sandbox" if sandbox else ""}{codex_extra_tokens}
{_codex_publisher_end}        if [[ -n "${{AI_CLI_CODEX_PROMPT_FILE:-}}" ]]; then rm -f "$AI_CLI_CODEX_PROMPT_FILE"; unset AI_CLI_CODEX_PROMPT_FILE; fi
        if [[ "${{agent_exit_code:-0}}" == 76 ]]; then exit 76; fi
      }}
    # END CODEX THREAD

    # BEGIN AGY THREAD
      _run_agy() {{
        if ! ${{agent_direnv_initialized:-false}}; then
          agent_direnv_initialized=true
          # Antigravity needs run_agent's environment before resolving native identity.
          # Mark it initialized so run_agent retains that same environment.
          if command -v direnv >/dev/null 2>&1; then
            if _direnv_exports="$(_ai_logged direnv export bash)"; then
              eval "$_direnv_exports"
            else
              _ai_emit warning direnv "direnv could not load $direnv_root/.envrc — starting without the project environment."
            fi
          fi
        fi
        local _agy_signin_token="${{AI_CLI_AGY_SIGN_IN_VERIFIED:-}}"
        unset AI_CLI_AGY_SIGN_IN_VERIFIED
        if [[ -n "$_agy_signin_token" ]]; then
          tmux set-environment -t "=$tmux_session" -u AI_CLI_AGY_SIGN_IN_VERIFIED 2>/dev/null || true
        fi
        if [[ -n "$_agy_signin_token" || ${{#_agy_recovery_args[@]}} -gt 0 ]]; then
          local _agy_launch=()
          if [[ -n "$_agy_signin_token" ]]; then
            _agy_launch+=(env "AI_CLI_AGY_SIGN_IN_VERIFIED=$_agy_signin_token")
          fi
          _agy_launch+=({agy_pane} "${{_agy_recovery_args[@]}}")
          if [[ $# -gt 0 || -n {shlex.quote(agy_extra_tokens)} ]]; then
            _agy_launch+=(-- {agy_extra_tokens}{" " if agy_extra_tokens else ""}"$@")
          fi
          run_agent "${{_agy_launch[@]}}"
        elif [[ $# -gt 0 || -n {shlex.quote(agy_extra_tokens)} ]]; then
          run_agent {agy_pane} -- {agy_extra_tokens}{" " if agy_extra_tokens else ""}"$@"
        else
          run_agent {agy_pane}
        fi
        {agy_post_run}
      }}
    # END AGY THREAD

    # BEGIN TRANSCRIPT RESTORE session
      # Every resume path below takes $matched_file. Restore the session's transcripts
      # (its sub-agents' included) first; a failed restore stops before claude starts.
      if [[ "$engine" == "c" && -z "$bg_target" && $resolve_status -eq 0 && -n "$matched_file" ]]; then
        _restore_id="${{matched_file##*[/\\\\]}}"
        if ! ai internal restore-transcript "${{_restore_id%.jsonl}}"; then
          _ai_emit error resume "Resume of $ai_name stopped: the transcript restore failed (output above). Fix it, then run 'ai c $ai_name'."
          _ai_persist_exit unknown '{{"reason":"transcript restore failed"}}'
          break
        fi
      fi
    # END TRANSCRIPT RESTORE
    # BEGIN BACKGROUND ATTACH prompted
      if [[ "$engine" == "c" && -n "$bg_target" && -f "$prompt_file" ]]; then
        # `claude attach` carries no prompt: deliver it once the attached session is idle.
        (ai internal deliver-resume-prompt "$tmux_session" "$bg_target" "$prompt_file") &
        run_agent claude attach "$bg_target"
      else
    # END BACKGROUND ATTACH
      if [[ -f "$prompt_file" ]]; then
        resume_msg=$(cat "$prompt_file")
        rm -f "$prompt_file"
        if [[ "$engine" == "c" ]]; then
          if [[ $resolve_status -eq 0 && -n "$matched_file" ]]; then
            session_id="${{matched_file##*[/\\\\]}}"
            session_id="${{session_id%.jsonl}}"
            run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings{claude_flag_tokens} --resume "$session_id" --name "$ai_name" "$resume_msg"
          else
            run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings{claude_flag_tokens} --name "$ai_name" "$resume_msg"
          fi
        elif [[ "$engine" == "g" ]]; then
          _run_agy --prompt-interactive "$resume_msg"
        elif [[ "$engine" == "p" ]]; then
          (sleep 4; tmux send-keys -t "$tmux_session" "$resume_msg" C-m) &
    # BEGIN RUN STATE pi-continue
          # Pi's --continue is scoped to the worktree and starts fresh when it holds no
          # session, so every launch continues; a relaunch is a new tmux session.
          if true; then run_agent pi --continue{pi_flag_tokens} --name "$ai_name"{pi_extra_tokens}; else
    # END RUN STATE
          if $first_run; then run_agent pi --provider {shlex.quote(pi_provider)} --name "$ai_name"
          else run_agent pi --continue --provider {shlex.quote(pi_provider)} --name "$ai_name"
          fi
    # BEGIN RUN STATE pi-continue-end
          fi
    # END RUN STATE
        else
    # BEGIN CODEX THREAD prompted
          if [[ "$engine" == "cx" ]]; then _run_codex "$resume_msg"; else
    # END CODEX THREAD
          (sleep 4; tmux send-keys -t "$tmux_session" "$resume_msg" C-m) &
          _run_codex
    # BEGIN CODEX THREAD prompted-end
          fi
    # END CODEX THREAD
        fi
      else
        if [[ "$engine" == "c" ]]; then
          # Find the most recent conversation matching $ai_name by customTitle.
          # The shared resolver checks the session registry before returning its
          # transcript UUID. A live transcript cannot be resumed safely.
          if [[ -n "$bg_target" ]]; then
            run_agent claude attach "$bg_target"
          elif [[ $resolve_status -eq 0 && -n "$matched_file" ]]; then
            session_id="${{matched_file##*[/\\\\]}}"
            session_id="${{session_id%.jsonl}}"
            run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings{claude_flag_tokens} --resume "$session_id" --name "$ai_name"
          else
            run_agent claude $claude_perms_flag $claude_mode_settings_flag $claude_mode_settings{claude_flag_tokens} --name "$ai_name"
          fi
        elif [[ "$engine" == "g" ]]; then
          _run_agy
        elif [[ "$engine" == "p" ]]; then
    # BEGIN RUN STATE pi-continue
          if true; then run_agent pi --continue{pi_flag_tokens} --name "$ai_name"{pi_extra_tokens}; else
    # END RUN STATE
          if $first_run; then run_agent pi --provider {shlex.quote(pi_provider)} --name "$ai_name"
          else run_agent pi --continue --provider {shlex.quote(pi_provider)} --name "$ai_name"
          fi
    # BEGIN RUN STATE pi-continue-end
          fi
    # END RUN STATE
        else
          _run_codex
        fi
      fi
    # BEGIN BACKGROUND ATTACH prompted-end
      fi
    # END BACKGROUND ATTACH

    # BEGIN RUN STATE maintenance-child-exit
      # Stop before any restart window, continuation event or template refresh.
      if [[ -n "{_full_exit_option}" ]] && ! $_ai_probe && [[ -n "${{AI_CLI_RUN_GENERATION:-}}" ]]; then
        if ! _full_exit_decision=$({_full_exit_check} sessions _supervisor-full-exit "$tmux_session" "$AI_CLI_RUN_GENERATION") || [[ "$_full_exit_decision" != continue ]]; then
          exit 77
        fi
      fi
    # END RUN STATE
    # BEGIN SHELL RETURN interrupt-exit
      # Status 130 is a deliberate stop. So is a clean exit inside the startup
      # guard: a raw-mode TUI consumes an early Ctrl+C and exits 0, and treating
      # that as a failed start would record the stop as a crash.
      if $agent_attempted && (( agent_exit_code == 130 || \\
        (agent_exit_code == 0 && agent_elapsed < 3) )); then
        _ai_final_manual_exit
        exit 77
      fi
      # After a healthy run a clean exit restarts the agent. Claude Code returns 0
      # for /exit, Ctrl+D and its own double Ctrl+C alike, so the exit status cannot
      # say which was meant: one Ctrl+C in this window ([session]
      # restart_stop_window_seconds, 0 for none), which reaches this wrapper now
      # that the agent has released the terminal, stops the session instead.
      _restart_window=0
      if $agent_attempted && (( agent_exit_code == 0 )); then
        _restart_window=$({_restart_window_command} 2>/dev/null)
        [[ "$_restart_window" =~ ^[0-9]+$ ]] || _restart_window=3
      fi
    # BEGIN RUN STATE exit-policy
      if (( _restart_window > 0 )); then
        _exit_policy=$({_relaunch_policy_command} 2>/dev/null)
        if [[ "$_exit_policy" == never || "$_exit_policy" == auto_restart_off ]]; then
          _restart_window=0
        fi
      fi
    # END RUN STATE
      if (( _restart_window > 0 )); then
        # Arm once as "pending" before printing the notice and never overwrite it
        # in place: a second `>` redirect after `_ai_emit` truncates the file to
        # zero bytes right when a press lands, and foreground `date`/`sleep`
        # calls can drop SIGINT in non-interactive bash. Use builtin SECONDS and
        # backgrounded `sleep` + `wait` so SIGINT always invokes the INT trap.
        printf '%s\\n' "pending" > "$_child_int_escape_file"
        _ai_emit info exit "Agent exited; restarting in ${{_restart_window}}s. Press Ctrl+C to stop."
        _restart_window_deadline=$(( SECONDS + _restart_window ))
        while [[ ! -f "$_child_int_exit_file" ]] && (( SECONDS <= _restart_window_deadline )); do
          sleep 0.2 </dev/null >/dev/null 2>&1 &
          _restart_window_sleep_pid=$!
          wait "$_restart_window_sleep_pid" 2>/dev/null || true
          if [[ -f "$_child_int_exit_file" ]]; then
            kill "$_restart_window_sleep_pid" 2>/dev/null || true
            wait "$_restart_window_sleep_pid" 2>/dev/null || true
            break
          fi
        done
        if [[ -f "$_child_int_exit_file" ]]; then
          _ai_final_manual_exit
          exit 77
        fi
        rm -f "$_child_int_escape_file"
      fi
    # END SHELL RETURN

    # BEGIN PINNED RESTART no-fallback
      if $_restart_requested; then
        # A failed resume must never reach the mutable title resolver or a fresh launch.
        # The durable request and exclusive launch receipt survive this child.
        exit 78
      fi
    # END PINNED RESTART

      # Keep final-exit control flow outside the INT trap. In zsh, an exit
      # requested by a trap interrupting `wait` can be deferred indefinitely.
      if [[ -f "$_child_int_exit_file" ]]; then
    # BEGIN RUN STATE child-loop-exit
        _ai_final_manual_exit
    # END RUN STATE
        exit 77
      fi

      if $agent_attempted; then
        # A TUI that has actually started remains alive. Whether a short-lived
        # command returns zero or non-zero, three consecutive returns mean this
        # supervisor is cycling instead of hosting an interactive session. The
        # supervisor starts each replacement in a fresh shell, so retain the
        # count in its per-session state directory rather than a shell variable.
        # A run that outlived the healthy window was a working session, not a
        # failed start, so its exit begins a new sequence; without this the
        # count spanned the supervisor's whole life and a days-old session
        # stopped restarting on its third exit ever.
        agent_exit_count=$(cat "$agent_exit_count_file" 2>/dev/null || echo 0)
        [[ "$agent_exit_count" =~ ^[0-9]+$ ]] || agent_exit_count=0
        _healthy_agent_seconds=60
        if (( agent_elapsed >= _healthy_agent_seconds )); then
          agent_exit_count=0
        fi
        agent_exit_count=$((agent_exit_count + 1))
        printf '%s\n' "$agent_exit_count" > "$agent_exit_count_file"
        if (( agent_exit_count >= 3 )); then
          _ai_emit info exit "AI CLI keeps failing to start (3 consecutive agent exits) — stopping. Run 'ai c' to retry."
    # BEGIN RUN STATE consecutive-failures
          _ai_persist_exit unknown '{{"reason":"three consecutive agent exits"}}'
    # END RUN STATE
          break
        fi
      fi

      # Set iTerm2 status based on how CC exited + publish NATS event for gateway
      _exit_elapsed=${{agent_elapsed:-$(( $(date +%s) - start_ts ))}}
      if (( _exit_elapsed < 3 )); then
        _iterm2_status "error" "$_session_type" "$tmux_session"
        (ai internal publish-session-event "$tmux_session" "error" 2>/dev/null || true) &
      else
        _iterm2_status "done" "$_session_type" "$tmux_session"
        (ai internal publish-session-event "$tmux_session" "completed" 2>/dev/null || true) &
      fi

      {notify_cmd}

      first_run=false
      # Mark session as started so hot-reload exec skips first-run-only setup blocks.
      tmux set-environment -t "$tmux_session" AI_SESSION_STARTED 1 2>/dev/null || true
      elapsed=$_exit_elapsed
      if (( elapsed < 3 )); then
        _ai_emit info exit "AI CLI exited too quickly ($elapsed s) — stopping. Run 'ai c' to retry."
    # BEGIN RUN STATE quick-failure
        _ai_persist_exit unknown '{{"reason":"agent exited too quickly","status":'"$agent_exit_code"'}}'
    # END RUN STATE
        break
      fi
      _iterm2_status "resuming" "$_session_type" "$tmux_session"
      # Self-update: if ai-cli was reinstalled/updated, exec a fresh template so new
      # changes take effect on this restart. exec replaces only this bash process
      # inside the tmux window; mosh connects to the tmux session (not this PID).
      #
      # Trigger primarily on the update-commit stamp (monotonic — `ai update` writes a
      # fresh git HEAD every time), with the package version as a secondary signal. The
      # old version-only trigger was unreliable: `ai update` restores pyproject to the
      # base version after install, so importlib metadata can read identical across
      # updates and the self-update would silently never fire.
      _current_ver=$(ai internal get-version 2>/dev/null || echo "unknown")
      _current_commit=$(cat "$_ai_state_dir/last_update_commit.txt" 2>/dev/null || echo "")
      _need_reload=false
      if [[ -n "$_current_commit" && "$_current_commit" != "$_template_commit" ]]; then
        _need_reload=true
      elif [[ "$_current_ver" != "unknown" && "$_current_ver" != "$_template_version" ]]; then
        _need_reload=true
      fi
      if $_need_reload; then
        _refresh_script=$(ai internal refresh-template "$tmux_session" 2>/dev/null)
        if [[ -n "$_refresh_script" && -f "$_refresh_script" ]]; then
          printf '%s\n' ai-cli-updated > "$_ai_reload_reason_file"
          exit 78
        elif [[ -f "$_script_stable_path" ]]; then
          # Fall back to the stable script `ai update` rewrote for this session.
          printf '%s\n' ai-cli-updated > "$_ai_reload_reason_file"
          exit 78
        else
          # Do NOT advance _template_version/_template_commit on failure — a transient
          # refresh error must not permanently disable self-update. Retry next restart.
          _ai_emit info refresh "Template refresh failed — will retry on next restart (or run 'ai c $ai_name')."
        fi
      fi
      # The persistent supervisor, not this replaceable child, owns restarts.
      # Returning resets child-local monitor state before the next agent launch.
      exit 0
    done
    (ai internal publish-event "$tmux_session" "STOP" 2>/dev/null || true) &
    (ai internal publish-session-event "$tmux_session" "stopped" 2>/dev/null || true) &
    # BEGIN RUN STATE child-final-exit
    # The old supervisor does not persist final exits. Failed-start paths have
    # already recorded their cause, which the final-exit marker preserves here.
    _ai_final_manual_exit
    # A stopped child ends the session, local and remote alike: 77 tells the supervisor this is
    # a final exit, and its teardown ends the tmux session so the attached client returns to the
    # shell that ran `ai c`. No recovery shell is left in the pane; 79 and the `exit 78`
    # relaunch named above came from the one a remote child used to run.
    # END RUN STATE
    exit 77
    """
