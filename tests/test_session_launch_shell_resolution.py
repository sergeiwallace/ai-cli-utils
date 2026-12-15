"""Interpreter/direnv resolution on the tmux launch path (AI-CLI zsh+direnv portability).

Two hard dependencies used to be baked, unguarded, into the path that starts a
session:

1. ``zsh`` as the tmux pane interpreter. On a host without zsh the pane's exec
   failed, the pane died, tmux tore the session down, and ``tmux attach`` printed
   a bare ``[exited]``.
2. ``direnv exec`` inside the generated session script's ``run_agent``. On a host
   without direnv every launch exited 127 before the agent ever started.

Both are asserted here **behaviourally against the real boundary**, never by
grepping the produced argv or script text for a tool name:

- the tmux tests drive ``_do_session_launch`` against a real ``tmux`` server on an
  isolated socket and assert the pane actually ran the script and survived;
- the direnv tests run the real ``run_agent`` body from the real generated
  template under a real ``bash`` and assert the agent command actually executed.

Each behaviour is pinned under *both* conditions — tool absent and tool present —
using a hermetic PATH, so neither test can pass merely because this machine
happens to lack (or have) zsh or direnv. The "present" cases are the negative
constraint: the fix must not stop preferring zsh/direnv where they exist.
"""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import posix_shell
import pytest
from conftest import TMUX_REQUIRED_REMEDY, tmux_runnable
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from launch_naming import stub_identity
from legacy_run_state import legacy_run_state_helpers  # noqa: F401  (autouse fixture)
from process_ownership import watch_tmux_directory
from process_wait import process_wait_seconds

from ai_cli.session_launch.launch import _do_session_launch
from ai_cli.session_script import SESSION_SHELL_PREFERENCE, get_engine_script

# Binaries the launch path and the harness scripts legitimately reach for. The
# hermetic PATH is built from symlinks to exactly these, which is what makes
# "zsh is absent" / "direnv is absent" a property of the test rather than of the
# machine it happens to run on.
_CLEAN_BIN_TOOLS = (
    "tmux",
    "bash",
    "sh",
    "env",
    "git",
    "touch",
    "sleep",
    "stat",
    "date",
    "cat",
    "grep",
    "sed",
    "tr",
    "wc",
    "head",
    "tail",
    "mkdir",
    "rm",
    "ls",
    "uname",
    "true",
    "false",
)


def _clean_bin(tmp_path: Path, name: str = "cleanbin") -> Path:
    """A PATH directory holding only ``_CLEAN_BIN_TOOLS`` — never zsh or direnv."""
    bin_dir = tmp_path / name
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in _CLEAN_BIN_TOOLS:
        resolved = shutil.which(tool)
        if resolved:
            target = bin_dir / tool
            if not target.exists():
                target.symlink_to(resolved)
    return bin_dir


_TMUX_RUNNABLE, _TMUX_SKIP_REASON = tmux_runnable()

pytestmark = [
    pytest.mark.usefixtures("refuse_the_hosts_naming_registry"),
    pytest.mark.real_tmux,
    # This drives a REAL tmux server + libtmux against it, not just a `tmux -V`
    # presence check. An earlier attempt to run it under the new MSYS2 CI lane
    # hung past 30 minutes with no sign of progress (killed manually, PR #35) --
    # MSYS2's tmux socket/session behavior under GitHub's Windows runner is
    # unproven, so skip here until that's verified deliberately, not as a
    # blind revert of the "POSIX-only" framing this used to carry.
    pytest.mark.skipif(
        sys.platform == "win32", reason="real tmux server behavior unverified under MSYS2 CI (PR #35 hang)"
    ),
]


@pytest.fixture
def real_tmux_socket():
    """An isolated tmux socket path; the server is killed on teardown."""
    if not _TMUX_RUNNABLE:
        pytest.skip(_TMUX_SKIP_REASON)
    sock_dir = tempfile.mkdtemp(prefix="ai-cli-shellres-")
    sock = f"{sock_dir}/tmux.sock"
    with watch_tmux_directory(Path(sock_dir)):
        yield sock


def _launch_kwargs(name: str) -> dict:
    return {
        "engine": "c",
        "name": name,
        "resume": False,
        "once": False,
        "bare": False,
        "notify": False,
        "sandbox": False,
        "no_worktree": True,
        "remote": False,
        "project": "",
        "is_remote": False,
        "project_prefix_override": "myproject",
        "extra_args": [],
        "config": {"worktree": {"enabled": False}},
    }


def _drive_launch_against_real_tmux(sock: str, tmp_path: Path, name: str, script_body: str) -> None:
    """Run ``_do_session_launch`` so its real ``tmux new-session`` lands on ``sock``.

    Only two things are substituted: the tmux socket (so the test cannot touch the
    user's server) and ``git`` (kept hermetic). The ``new-session`` argv itself —
    including whichever interpreter the launch path chose — is executed verbatim
    by the real tmux binary. That is the boundary the defect lives on, so it is
    deliberately not mocked.
    """

    class _OK:
        returncode = 0
        stdout = ""
        stderr = ""

    # Bound before the patch below, otherwise `subprocess.run` inside fake_run
    # resolves back to the mock that is calling it.
    outer_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd:
            if cmd[0] == "tmux":
                return outer_run(["tmux", "-S", sock, *cmd[1:]], *args, **kwargs)
            if cmd[0] == "git":
                return _OK()
        return outer_run(cmd, *args, **kwargs)

    def fake_execvp(file, argv):
        # The real code ends in `tmux attach-session`, which would replace the
        # pytest process. Stop here; the detached session is already created.
        raise SystemExit(0)

    with (
        patch("ai_cli.main.subprocess.run", side_effect=fake_run),
        patch("ai_cli.iterm2.subprocess.run", side_effect=fake_run),
        patch("ai_cli.main.os.execvp", side_effect=fake_execvp),
        patch("ai_cli.main.get_xdg_state_home", return_value=tmp_path),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=script_body),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        stub_identity("c", f"myproject-tst-{name}"),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_launch_kwargs(name))


#: How long to let a real tmux pane start a real shell. Same measurement as the reaper
#: suite's _PROCESS_WAIT_SECONDS: under `-n auto` these waits were bounding the
#: scheduler rather than a genuine failure to start, and `_wait_for_file` returning
#: False surfaced as "zsh was on PATH but the pane was not started with it" -- a
#: portability contract appearing broken because ten seconds was not enough CPU.
#: Every wait returns the moment its file appears, so a generous bound costs nothing.
_OBSERVE_SECONDS = process_wait_seconds()


def _wait_for_file(path: Path, timeout: float | None = None) -> bool:
    deadline = time.monotonic() + (_OBSERVE_SECONDS if timeout is None else timeout)
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def _wait_while_launching(
    done: Callable[[], bool],
    launches: Path,
    max_windows: int = 5,
    *,
    window: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Wait for ``done``, allowing ``_OBSERVE_SECONDS`` after each new agent launch.

    A multi-launch sequence under one fixed window fails on a contended host even
    though every restart happens, just slowly. Only a stall of a full window with no
    new launch is a failure; ``max_windows`` caps the total so a loop that never
    stops relaunching still ends. Returns ``(completed, timing_report)`` listing
    each measured launch duration and the configured per-launch and total budgets.
    """
    per_launch_budget = _OBSERVE_SECONDS if window is None else window
    total_budget = per_launch_budget * max_windows
    started = clock()
    last_change = started
    last = None
    durations: list[str] = []
    deadline = started + per_launch_budget

    def _report(now: float) -> str:
        formatted = ", ".join(durations) if durations else "none"
        return (
            f"launch_durations=[{formatted}], elapsed={now - started:.2f}s, "
            f"per_launch_budget={per_launch_budget:.1f}s, total_budget={total_budget:.1f}s"
        )

    while not done():
        now = clock()
        seen = launches.read_text().strip() if launches.exists() else None
        if seen and seen != last:
            durations.append(f"#{seen}: {now - last_change:.2f}s")
            last = seen
            last_change = now
            deadline = now + per_launch_budget
        if now >= deadline or now - started >= total_budget:
            return False, _report(now)
        sleep(0.1)
    return True, _report(clock())


def _session_alive(sock: str, session_id: str) -> bool:
    probe = subprocess.run(
        ["tmux", "-S", sock, "has-session", "-t", session_id],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


def test_given_no_zsh_on_path_when_session_launched_then_pane_runs_the_script(real_tmux_socket, tmp_path, monkeypatch):
    """With no zsh installed, ``ai c`` must still start a live tmux session.

    The pane is asserted to have actually executed the session script (marker
    file) and to still be alive afterwards. When the interpreter is hardcoded to
    an absent zsh, tmux reports success on ``new-session`` but the pane's exec
    fails immediately, the session is torn down, and the user sees ``[exited]``.
    """
    bin_dir = _clean_bin(tmp_path)
    monkeypatch.setenv("PATH", str(bin_dir))
    assert shutil.which("zsh") is None, "hermetic PATH must not expose zsh"
    assert shutil.which("tmux") is not None, "hermetic PATH must still expose tmux"

    marker = tmp_path / "script-ran"
    _drive_launch_against_real_tmux(
        real_tmux_socket,
        tmp_path,
        name="1",
        script_body=f"touch {marker}\nsleep 30\n",
    )

    assert _wait_for_file(marker), (
        "session script never executed — the tmux pane died instead of starting, "
        "which is exactly the `[exited]` symptom"
    )
    assert _session_alive(real_tmux_socket, "c-myproject-tst-1"), "tmux session did not survive its own launch"


def test_given_zsh_on_path_when_session_launched_then_zsh_is_still_the_interpreter(
    real_tmux_socket, tmp_path, monkeypatch
):
    """zsh must stay the *preferred* interpreter wherever it exists.

    Negative constraint for the portability fix: hosts that have zsh (Mac, Debian)
    must not silently switch to another shell. Asserted by the interpreter itself
    recording that it ran — not by inspecting the argv for a name.
    """
    bin_dir = _clean_bin(tmp_path)
    zsh_ran = tmp_path / "zsh-was-the-interpreter"
    fake_zsh = bin_dir / "zsh"
    fake_zsh.write_text(f'#!/bin/sh\necho ran > "{zsh_ran}"\nexec /bin/sh "$@"\n')
    fake_zsh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    # Point XDG_DATA_HOME at tmp_path so ai-cli's own provisioned-binary directory,
    # `get_xdg_data_home() / "native" / "bin"`, is empty here. The launcher prepends it
    # to PATH -- deliberately, so `ai setup` provisioning zsh is enough -- which means a
    # real zsh installed there SHADOWS this fake one. On CI another test provisions one
    # into the real home, so whether this test could see its own fake depended on xdist
    # ordering: it failed on a different Python version every run, reporting "the pane
    # was not started with it" while `which('zsh')` pointed at the provisioned binary.
    # Redirecting the variable is also simply what makes this hermetic.
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    assert shutil.which("zsh") == str(fake_zsh)

    marker = tmp_path / "script-ran"
    _drive_launch_against_real_tmux(
        real_tmux_socket,
        tmp_path,
        name="2",
        script_body=f"touch {marker}\nsleep 30\n",
    )

    # Distinguish the three ways this can fail, because the original message named only
    # one of them and named it wrongly on CI. `resolve_session_shell` is pure
    # `shutil.which` over a preference list -- no probe, no timeout -- so the shell it
    # picks is deterministic given PATH. A missing `zsh_ran` therefore means either the
    # pane never ran the script at all, or it ran it with a PATH that does not contain
    # this fake zsh, not that resolution preferred something else.
    if not _wait_for_file(zsh_ran):
        panes = subprocess.run(
            ["tmux", "-S", real_tmux_socket, "list-panes", "-a", "-F", "#{pane_id}=#{pane_dead}=#{pane_start_command}"],
            capture_output=True,
            text=True,
            check=False,
        )
        pytest.fail(
            "the fake zsh never ran. script_executed="
            f"{marker.exists()} which_zsh={shutil.which('zsh')!r} panes={panes.stdout.strip()!r}"
        )
    assert _wait_for_file(marker), "session script never executed"


# --- direnv guard in the generated session script -------------------------------


def _run_agent_body() -> str:
    """The real ``run_agent`` definition and the ``_ai_logged`` it calls, sliced verbatim out of the real template."""
    script = get_engine_script("c", "sr-1", "c-sr-1", "c-sr-", "sr", worktree_dir="/tmp/wt", project_name="myproject")
    functions = []
    for name in ("_ai_logged", "run_agent"):
        start = script.index(f"{name}() {{")
        end = script.index("\n    }\n", start) + len("\n    }\n")
        functions.append(script[start:end])
    return "".join(functions)


def _invoke_run_agent(tmp_path: Path, bin_dir: Path, agent_marker: Path) -> subprocess.CompletedProcess:
    """Execute the real ``run_agent`` under a real bash with a hermetic PATH."""
    body = tmp_path / "run_agent_body.sh"
    body.write_text(_run_agent_body())
    harness = tmp_path / "run_agent_harness.sh"
    harness.write_text(
        f'direnv_root="{tmp_path}"\n'
        f"agent_direnv_initialized=false\n"
        f'. "{body}"\n'
        f'run_agent touch "{agent_marker}"\n'
        f'echo "RUN_AGENT_RC=$?"\n'
    )
    bash = posix_shell.require_bash()
    return subprocess.run(
        [bash, str(harness)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PATH": str(bin_dir)},
        check=False,
    )


def test_given_terminal_stdin_when_agent_is_backgrounded_then_resolved_device_path_is_preferred():
    """The generated launcher must not hand agents a literal /dev/tty stdin fd."""
    body = _run_agent_body()

    resolve_tty = "_agent_tty=$(tty 2>/dev/null)"
    resolved_redirect = '"$@" <"$_agent_tty" &'
    literal_fallback = '"$@" </dev/tty &'

    assert resolve_tty in body, "run_agent did not resolve the controlling terminal's device path"
    assert resolved_redirect in body, "run_agent did not redirect stdin from the resolved terminal device"
    assert literal_fallback in body, "run_agent must retain the existing fallback when tty resolution fails"
    assert body.index(resolve_tty) < body.index(resolved_redirect) < body.index(literal_fallback)


def test_given_no_direnv_when_run_agent_invoked_then_the_agent_command_still_runs(tmp_path):
    """direnv must be an enhancement, never a precondition for starting the agent.

    Without a guard, ``direnv exec`` is unresolvable, ``run_agent`` returns 127,
    the agent binary is never executed, and the session script's ``elapsed < 3``
    guard stops the session while blaming a direnv *approval* prompt.
    """
    bin_dir = _clean_bin(tmp_path)
    assert shutil.which("direnv", path=str(bin_dir)) is None, "hermetic PATH must not expose direnv"

    agent_marker = tmp_path / "agent-ran"
    result = _invoke_run_agent(tmp_path, bin_dir, agent_marker)

    assert "RUN_AGENT_RC=0" in result.stdout, (
        f"run_agent did not succeed without direnv: stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert agent_marker.exists(), "the agent command was never executed when direnv was absent"
    assert "direnv allow" not in result.stderr, "a missing direnv binary must not be reported as an unapproved .envrc"


def test_given_direnv_on_path_when_run_agent_invoked_then_the_agent_runs_under_direnv(tmp_path):
    """Negative constraint: where direnv exists, the agent must still run under it."""
    bin_dir = _clean_bin(tmp_path)
    direnv_used = tmp_path / "direnv-was-used"
    fake_direnv = bin_dir / "direnv"
    fake_direnv.write_text(
        f'#!/bin/sh\nif [ "$1" = "export" ]; then\n  echo used > "{direnv_used}"\n  echo "export DIRENV_TEST_VALUE=loaded"\n  exit 0\nfi\nif [ "$1" = "exec" ]; then\n  echo used > "{direnv_used}"\n  shift 2\n  exec "$@"\nfi\nexit 0\n'
    )
    fake_direnv.chmod(0o755)

    agent_marker = tmp_path / "agent-ran"
    result = _invoke_run_agent(tmp_path, bin_dir, agent_marker)

    assert "RUN_AGENT_RC=0" in result.stdout, (
        f"run_agent failed with direnv present: stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert direnv_used.exists(), "direnv was on PATH but the agent was not run under it"
    assert agent_marker.exists(), "the agent command was never executed"


def test_given_restarting_agent_when_direnv_is_available_then_environment_loads_once(tmp_path):
    """A managed-session restart must reuse its first direnv environment.

    The generated function runs against a real shell and executable stand-ins.
    On the unfixed template, each non-zero agent exit reaches ``direnv exec``
    again, so the observable .envrc banner occurs twice.  The agent itself is
    deliberately made to fail twice after confirming the exported environment
    exists: this exercises the retry-shaped boundary without mistaking a
    successful agent for a fixed restart path.
    """
    bin_dir = _clean_bin(tmp_path)
    fake_direnv = bin_dir / "direnv"
    fake_direnv.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "export" ]; then\n'
        "  echo 'direnv: loading test/.envrc' >&2\n"
        "  echo 'direnv: test environment loaded' >&2\n"
        "  echo 'export DIRENV_TEST_VALUE=loaded'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "exec" ]; then\n'
        "  echo 'direnv: loading test/.envrc' >&2\n"
        "  echo 'direnv: test environment loaded' >&2\n"
        "  shift 2\n"
        "  export DIRENV_TEST_VALUE=loaded\n"
        '  exec "$@"\n'
        "fi\n"
        "exit 1\n"
    )
    fake_direnv.chmod(0o755)

    body = tmp_path / "run_agent_body.sh"
    body.write_text(_run_agent_body())
    first_marker = tmp_path / "first-agent-ran"
    second_marker = tmp_path / "second-agent-ran"
    harness = tmp_path / "restart_harness.sh"
    harness.write_text(
        f'direnv_root="{tmp_path}"\n'
        "agent_direnv_initialized=false\n"
        f'. "{body}"\n'
        f'run_agent sh -c \'test "$DIRENV_TEST_VALUE" = loaded && touch "{first_marker}"; exit 4\'\n'
        f'run_agent sh -c \'test "$DIRENV_TEST_VALUE" = loaded && touch "{second_marker}"; exit 4\'\n'
    )

    bash = posix_shell.require_bash()
    result = subprocess.run(
        [bash, str(harness)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PATH": str(bin_dir)},
        check=False,
    )

    assert first_marker.exists() and second_marker.exists(), "each retry must inherit the loaded environment"
    assert result.stderr.count("direnv: loading test/.envrc") == 1, result.stderr


@pytest.mark.parametrize("shell_name", ["bash", "zsh"])
def test_given_terminal_agent_when_run_agent_invoked_then_agent_keeps_terminal_stdin(
    real_tmux_socket, tmp_path, shell_name
):
    """A backgrounded agent must retain the pane terminal it needs for a TUI.

    The session child is deliberately a non-interactive shell. POSIX shells redirect
    a background job's stdin from ``/dev/null`` in that mode unless the caller
    explicitly preserves it. Pi treats that EOF as a clean exit, so a supervised
    session restarted forever while the same foreground command stayed interactive.
    A real tmux pane and the real generated ``run_agent`` body keep this pinned at
    the terminal boundary shared by every engine.
    """
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is not installed")

    bin_dir = _clean_bin(tmp_path, f"{shell_name}-bin")
    terminal_state = tmp_path / f"{shell_name}-stdin-state"
    release = tmp_path / f"{shell_name}-release"
    completed = tmp_path / f"{shell_name}-completed"
    agent = bin_dir / "terminal-agent"
    agent.write_text(
        "#!/bin/sh\n"
        f'if test -t 0; then printf tty > "{terminal_state}"; else printf not-tty > "{terminal_state}"; exit 97; fi\n'
        f'while test ! -f "{release}"; do sleep 0.05; done\n'
    )
    agent.chmod(0o755)

    body = tmp_path / f"{shell_name}-run-agent.sh"
    body.write_text(_run_agent_body())
    harness = tmp_path / f"{shell_name}-run-agent-harness.sh"
    harness.write_text(
        f'direnv_root="{tmp_path}"\n'
        "agent_direnv_initialized=true\n"
        'active_agent_pid=""\n'
        f'_child_int_exit_file="{tmp_path / "exit"}"\n'
        f'_child_int_escape_file="{tmp_path / "escape"}"\n'
        f'. "{body}"\n'
        "run_agent terminal-agent\n"
        f'printf done > "{completed}"\n'
    )

    session_name = f"run-agent-{shell_name}"
    created = subprocess.run(
        ["tmux", "-S", real_tmux_socket, "new-session", "-d", "-s", session_name, shell, str(harness)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": str(bin_dir)},
        check=False,
    )
    assert created.returncode == 0, created.stderr
    assert _wait_for_file(terminal_state), "the agent never started in the tmux pane"
    assert terminal_state.read_text() == "tty", "run_agent detached the TUI agent from terminal stdin"
    assert not completed.exists(), "the terminal agent exited instead of remaining interactive"

    release.touch()
    assert _wait_for_file(completed), "run_agent did not return after the terminal agent exited"


def test_given_three_slow_agent_failures_when_session_runs_then_restart_loop_stops(real_tmux_socket, tmp_path):
    """An agent exit after the fast-crash window must still be bounded.

    This runs the generated Pi session script in a real tmux pane. The stand-in
    takes four seconds before each failure, so the existing ``elapsed < 3``
    circuit breaker cannot stop it. The session must instead stop after a bounded
    sequence of unsuccessful starts and preserve a diagnostic in the pane.
    """
    bin_dir = _clean_bin(tmp_path, "breaker-bin")
    id_binary = shutil.which("id")
    assert id_binary is not None
    (bin_dir / "id").symlink_to(id_binary)
    fake_bin = tmp_path / "breaker-fakes"
    fake_bin.mkdir()
    launches = tmp_path / "agent-launches"
    fake_pi = fake_bin / "pi"
    fake_pi.write_text(
        "#!/bin/sh\n"
        f'count=$(cat "{launches}" 2>/dev/null || echo 0)\n'
        "count=$((count + 1))\n"
        f'printf "%s\\n" "$count" > "{launches}"\n'
        "sleep 4\n"
        "exit 1\n"
    )
    fake_pi.chmod(0o755)
    fake_ai = fake_bin / "ai"
    fake_ai.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ] && [ "$2" = _sequence ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        'if [ "$1" = internal ] && [ "$2" = get-version ]; then printf "%s\\n" unknown; fi\nexit 0\n'
    )
    fake_ai.chmod(0o755)
    fake_direnv = fake_bin / "direnv"
    fake_direnv.write_text("#!/bin/sh\n[ \"$1\" = export ] && printf '%s\\n' 'export TEST_DIRENV=1'\n")
    fake_direnv.chmod(0o755)

    script = tmp_path / "slow-failure-session.sh"
    # The pane's session must carry the name the script was rendered for, as a real
    # launch does: the script reads and writes its restart state on that session.
    session_name = "p-myproject-breaker"
    rendered = get_engine_script(
        "p",
        "breaker",
        session_name,
        "p-myproject-",
        "myproject",
        worktree_dir=str(tmp_path),
        is_remote=False,
    )
    fast_crash_guard = "if (( elapsed < 3 )); then"
    assert rendered.count(fast_crash_guard) == 1
    # This test is specifically for the independent slow-exit breaker. Disable
    # the pre-existing fast-crash guard in the disposable rendered script so it
    # cannot satisfy the test by stopping the first attempt for a timing reason.
    script.write_text(rendered.replace(fast_crash_guard, "if false; then"))
    script.chmod(0o755)
    shell = posix_shell.bash()
    assert shell is not None
    runner = tmp_path / "slow-failure-runner.sh"
    runner.write_text(
        f"#!{shell}\n"
        "set +e\n"
        f'while true; do "{shell}" +e "{script}" --ai-cli-child-body; [ "$?" -eq 77 ] && break; done\n'
        "sleep 60\n"
    )
    runner.chmod(0o755)
    created = subprocess.run(
        [
            "tmux",
            "-S",
            real_tmux_socket,
            "new-session",
            "-d",
            "-s",
            session_name,
            shell,
            str(runner),
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": os.pathsep.join((str(fake_bin), str(bin_dir))),
            "XDG_STATE_HOME": str(tmp_path / "state"),
        },
        check=False,
    )
    assert created.returncode == 0, created.stderr

    diagnostic = "AI CLI keeps failing to start"

    def circuit_breaker_reported() -> bool:
        pane = subprocess.run(
            ["tmux", "-S", real_tmux_socket, "capture-pane", "-p", "-t", session_name, "-S", "-80"],
            capture_output=True,
            text=True,
            check=False,
        )
        return diagnostic in pane.stdout

    started = _wait_for_file(launches)
    initial_pane = subprocess.run(
        ["tmux", "-S", real_tmux_socket, "capture-pane", "-p", "-t", session_name, "-S", "-80"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert started, f"the slow failing agent never started: {initial_pane.stdout!r} {initial_pane.stderr!r}"
    _, timing = _wait_while_launching(circuit_breaker_reported, launches)
    final_pane = subprocess.run(
        ["tmux", "-S", real_tmux_socket, "capture-pane", "-p", "-t", session_name, "-S", "-80"],
        capture_output=True,
        text=True,
        check=False,
    )
    launch_count = launches.read_text().strip() if launches.exists() else "missing"
    assert circuit_breaker_reported(), (
        f"slow failures kept restarting without a stop after {launch_count} attempts ({timing}): {final_pane.stdout!r}"
    )
    assert launches.read_text().strip() == "3", "the breaker must stop the third consecutive failure"


def test_given_agents_that_each_ran_healthily_when_they_fail_three_times_then_session_keeps_restarting(
    real_tmux_socket, tmp_path
):
    """The consecutive-exit breaker must count only consecutive SHORT runs.

    The counter lives for the supervisor's whole life and nothing reset it, so a
    long-lived session tripped the breaker on its third agent exit ever, however
    many days apart: kg-2's counter read 2 after six days of uptime, so its next
    restart would have stopped auto-restart. Here each stand-in agent outlives the
    healthy-run window (shrunk in the disposable rendered script, as the breaker
    test above shrinks its guard) and the session must still launch a fourth.
    """
    bin_dir = _clean_bin(tmp_path, "healthy-bin")
    id_binary = shutil.which("id")
    assert id_binary is not None
    (bin_dir / "id").symlink_to(id_binary)
    fake_bin = tmp_path / "healthy-fakes"
    fake_bin.mkdir()
    launches = tmp_path / "agent-launches"
    fourth = tmp_path / "fourth-launch"
    fake_pi = fake_bin / "pi"
    fake_pi.write_text(
        "#!/bin/sh\n"
        f'count=$(cat "{launches}" 2>/dev/null || echo 0)\n'
        "count=$((count + 1))\n"
        f'printf "%s\\n" "$count" > "{launches}"\n'
        f'if [ "$count" -ge 4 ]; then touch "{fourth}"; sleep 60; fi\n'
        "sleep 6\n"
        "exit 1\n"
    )
    fake_pi.chmod(0o755)
    fake_ai = fake_bin / "ai"
    fake_ai.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ] && [ "$2" = _sequence ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        'if [ "$1" = internal ] && [ "$2" = get-version ]; then printf "%s\\n" unknown; fi\nexit 0\n'
    )
    fake_ai.chmod(0o755)

    script = tmp_path / "healthy-session.sh"
    # Named as the script was rendered, as a real launch is. Under any other name the
    # script cannot record on the session that its first launch is done, so every
    # restart re-ran the first-launch wait for an attached client: a bounded spin of
    # tmux calls that cost 6-11s per restart on a loaded host, enough to stall the
    # launch sequence past the observation window.
    session_name = "p-myproject-healthy"
    rendered = get_engine_script("p", "healthy", session_name, "p-myproject-", "myproject", worktree_dir=str(tmp_path))
    script.write_text(rendered.replace("_healthy_agent_seconds=60", "_healthy_agent_seconds=4"))
    shell = posix_shell.bash()
    assert shell is not None
    runner = tmp_path / "healthy-runner.sh"
    runner.write_text(
        f"#!{shell}\n"
        f'while true; do "{shell}" "{script}" --ai-cli-child-body; [ "$?" -eq 77 ] && break; done\n'
        "sleep 60\n"
    )
    runner.chmod(0o755)
    created = subprocess.run(
        ["tmux", "-S", real_tmux_socket, "new-session", "-d", "-s", session_name, shell, str(runner)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": os.pathsep.join((str(fake_bin), str(bin_dir))),
            "XDG_STATE_HOME": str(tmp_path / "state"),
        },
        check=False,
    )
    assert created.returncode == 0, created.stderr

    _, timing = _wait_while_launching(fourth.exists, launches)
    pane = subprocess.run(
        ["tmux", "-S", real_tmux_socket, "capture-pane", "-p", "-t", session_name, "-S", "-80"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    launch_count = launches.read_text().strip() if launches.exists() else "missing"
    assert fourth.exists(), (
        f"the session stopped restarting healthy agents after {launch_count} launches ({timing}): {pane!r}"
    )
    assert "AI CLI keeps failing to start" not in pane, pane


def test_given_wait_while_launching_exceeds_budget_when_launches_stall_then_report_states_durations_and_budget(
    tmp_path,
):
    launches = tmp_path / "launches"
    now = [0.0]

    def fake_sleep(dt: float) -> None:
        now[0] += 5.0
        if now[0] == 5.0:
            launches.write_text("1\n")
        elif now[0] == 15.0:
            launches.write_text("2\n")

    completed, report = _wait_while_launching(
        lambda: False,
        launches,
        max_windows=5,
        window=12.0,
        clock=lambda: now[0],
        sleep=fake_sleep,
    )
    assert not completed
    assert "#1: 5.00s" in report
    assert "#2: 10.00s" in report
    assert "per_launch_budget=12.0s" in report
    assert "total_budget=60.0s" in report


def _start_restarting_claude_session(
    sock: str, tmp_path: Path, shell: str, session_name: str, fake_claude: str
) -> None:
    """Run the generated Claude Code child body in a real pane, restarted the way the supervisor does.

    ``fake_claude`` is the body of the stand-in ``claude``; everything else the
    template reaches for (``ai``, ``direnv``) is a silent fake, and the stand-ins
    for ``stty``/``python3`` are the real binaries so the template's own terminal
    handling runs for real.
    """
    bin_dir = _clean_bin(tmp_path, "restart-bin")
    for tool, resolved in (("id", shutil.which("id")), ("stty", shutil.which("stty")), ("python3", sys.executable)):
        assert resolved is not None, f"{tool} is required by this test"
        (bin_dir / tool).symlink_to(resolved)
    fake_bin = tmp_path / "restart-fakes"
    fake_bin.mkdir()
    (fake_bin / "claude").write_text(fake_claude)
    (fake_bin / "ai").write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ] && [ "$2" = _sequence ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        'if [ "$1" = internal ] && [ "$2" = get-version ]; then printf "%s\\n" unknown; fi\nexit 0\n'
    )
    for fake in fake_bin.iterdir():
        fake.chmod(0o755)

    script = tmp_path / "restart-session.sh"
    script.write_text(
        get_engine_script("c", "restart", session_name, "c-myproject-", "myproject", worktree_dir=str(tmp_path))
    )
    runner = tmp_path / "restart-runner.sh"
    runner.write_text(
        f"#!{shell}\n"
        f'while true; do "{shell}" "{script}" --ai-cli-child-body; [ "$?" -eq 77 ] && break; done\n'
        "sleep 60\n"
    )
    runner.chmod(0o755)
    # extended-keys is what makes tmux honour an application's modifyOtherKeys
    # request; it is set on the server before the pane exists, as on the live host.
    created = subprocess.run(
        [
            "tmux",
            "-S",
            sock,
            "start-server",
            ";",
            "set-option",
            "-s",
            "extended-keys",
            "on",
            ";",
            "new-session",
            "-d",
            "-s",
            session_name,
            "-x",
            "120",
            "-y",
            "30",
            shell,
            str(runner),
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": os.pathsep.join((str(fake_bin), str(bin_dir))),
            "XDG_STATE_HOME": str(tmp_path / "state"),
        },
        check=False,
    )
    assert created.returncode == 0, created.stderr


@pytest.mark.parametrize("shell_name", ["bash", "zsh"])
def test_given_agent_dies_with_mouse_and_extended_keys_on_when_session_restarts_then_new_agent_gets_plain_keys(
    real_tmux_socket, tmp_path, shell_name
):
    """A relaunched agent must not inherit the input state a dead agent left behind.

    Claude Code turns on SGR mouse tracking and xterm modifyOtherKeys, and tmux keeps
    both as pane state until the application turns them off. An agent that dies
    without doing so leaves them armed for whatever runs next in the pane, so the
    replacement receives mouse motion as ``CSI < 35 ; x ; y M`` text and Ctrl+C as
    ``CSI 27 ; 5 ; 99 ~``: the exact bytes pasted from the kg-2 pane. Keys pressed
    while nothing reads the pane queue up and reach the replacement as input too.

    The first stand-in agent arms the modes, puts the terminal in raw mode, has
    keys typed at it, and is SIGKILLed. The second stand-in behaves like Claude
    Code: it records the line discipline it was handed, enters raw mode itself,
    and reads. Ctrl+C pressed through tmux must reach it as the single byte 0x03,
    with nothing queued ahead of it, from a terminal it received in cooked mode.
    """
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is not installed")
    session_name = f"restart-modes-{shell_name}"
    launches = tmp_path / "launches"
    first_armed = tmp_path / "first-armed"
    second_started = tmp_path / "second-started"
    inherited_stty = tmp_path / "second-inherited-stty"
    received = tmp_path / "second-received"
    reader = tmp_path / "read_tty.py"
    reader.write_text(
        "import os, select, sys, time\n"
        "buf = b''\n"
        "end = time.monotonic() + 20\n"
        "while time.monotonic() < end:\n"
        "    if select.select([0], [], [], 0.1)[0]:\n"
        "        buf += os.read(0, 256)\n"
        "        open(sys.argv[1], 'wb').write(buf)\n"
    )
    fake_claude = (
        "#!/bin/sh\n"
        f'count=$(cat "{launches}" 2>/dev/null || echo 0)\n'
        "count=$((count + 1))\n"
        f'printf "%s\\n" "$count" > "{launches}"\n'
        'if [ "$count" -eq 1 ]; then\n'
        "  stty raw -echo\n"
        "  printf '\\033[?1049h\\033[?1003h\\033[?1006h\\033[>4;2m'\n"
        f'  touch "{first_armed}"\n'
        # Outlive the fast-crash guard (elapsed < 3) so the session restarts.
        "  sleep 4\n"
        "  kill -9 $$\n"
        "fi\n"
        f'stty -a > "{inherited_stty}"\n'
        "stty raw -echo\n"
        f'touch "{second_started}"\n'
        f'"{sys.executable}" "{reader}" "{received}"\n'
        "sleep 30\n"
    )
    _start_restarting_claude_session(real_tmux_socket, tmp_path, shell, session_name, fake_claude)

    assert _wait_for_file(first_armed), "the first agent never started"
    time.sleep(0.3)
    subprocess.run(["tmux", "-S", real_tmux_socket, "send-keys", "-t", session_name, "-l", "typed"], check=True)
    subprocess.run(["tmux", "-S", real_tmux_socket, "send-keys", "-t", session_name, "M-BSpace"], check=True)

    assert _wait_for_file(second_started), "the session never relaunched its agent after the first one died"
    flags = subprocess.run(
        [
            "tmux",
            "-S",
            real_tmux_socket,
            "display-message",
            "-p",
            "-t",
            session_name,
            "#{mouse_any_flag}|#{pane_key_mode}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    time.sleep(0.5)
    subprocess.run(["tmux", "-S", real_tmux_socket, "send-keys", "-t", session_name, "C-c"], check=True)

    _wait_for_file(received, timeout=10)
    time.sleep(0.5)
    raw = received.read_bytes() if received.exists() else b""
    assert raw == b"\x03", f"the relaunched agent read {raw!r} for one Ctrl+C; pane mouse|keys at relaunch: {flags}"
    assert flags.split("|")[0] == "0", f"mouse tracking was still armed when the agent relaunched: {flags}"
    line_discipline = inherited_stty.read_text().split()
    assert {"icanon", "echo", "isig"} <= set(line_discipline), (
        f"the relaunched agent was handed a raw terminal: {inherited_stty.read_text()!r}"
    )


# --- `ai c --once` launch path ---------------------------------------------------
#
# The --once branch builds its own tmux argv (three call sites, one per engine
# variant) and never touches the generated session script, so neither pair of
# tests above covers it. It carried the same two hardcodes.


def _once_exec_diagnosis(file: str) -> str:
    """Explain a ``--once`` exec target that is not tmux, naming tmux when it is absent.

    The bare ``assert file == "tmux"`` below used to report ``'claude' == 'tmux'`` or
    ``'direnv' == 'tmux'`` on a host without tmux, which sends the reader
    straight to shell resolution -- the thing these tests are about -- when the real
    cause is provisioning. ``_clean_bin`` can only symlink what the host actually has,
    so an absent tmux quietly removes it from the hermetic PATH and the launch path
    correctly exec's the engine instead.
    """
    if not _TMUX_RUNNABLE:
        return (
            f"--once exec'd {file!r} instead of `tmux` because tmux is not usable on this host "
            f"({_TMUX_SKIP_REASON}), so the hermetic PATH this test builds has no tmux to "
            f"choose. This is NOT a shell-resolution defect. {TMUX_REQUIRED_REMEDY}"
        )
    return (
        f"--once exec'd {file!r} instead of `tmux`, and tmux IS usable here -- so this is a real "
        "defect in the --once launch path, not a missing dependency."
    )


def _capture_once_argv(tmp_path: Path, engine: str = "c") -> list:
    """Return the argv used to create the one-shot tmux session."""
    captured: list = []
    run = subprocess.run

    def fake_run(argv, **kwargs):
        if argv[:2] == ["tmux", "new-session"]:
            captured.append(("tmux", argv))
            return subprocess.CompletedProcess(argv, 0)
        return run(argv, **kwargs)

    def fake_execvp(file, argv):
        assert file == "tmux", _once_exec_diagnosis(file)
        if argv[:2] == ["tmux", "new-session"]:
            captured.append((file, argv))
        raise SystemExit(0)

    kwargs = _launch_kwargs(name="1")
    kwargs["engine"] = engine
    kwargs["once"] = True

    with (
        patch("ai_cli.main.os.execvp", side_effect=fake_execvp),
        patch("ai_cli.main.subprocess.run", side_effect=fake_run),
        patch("ai_cli.main.get_xdg_state_home", return_value=tmp_path),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        stub_identity(engine, "myproject-tst-1"),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**kwargs)

    assert captured, "--once never created its tmux session"
    file, argv = captured[0]
    assert file == "tmux", _once_exec_diagnosis(file)
    return argv


def test_given_no_zsh_or_direnv_when_once_launched_then_the_engine_command_actually_runs(tmp_path, monkeypatch):
    """``ai c --once`` must reach the engine on a host with neither zsh nor direnv.

    Asserted by running the shell command the launch path actually produced, with
    a stub engine on the hermetic PATH: the interpreter must be executable and the
    engine must be reached. Both hardcodes broke this — an absent zsh kills the
    pane, and an absent ``direnv exec`` fails closed at 127 before the engine.
    """
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.chdir(run_dir)

    bin_dir = _clean_bin(tmp_path)
    engine_marker = tmp_path / "engine-ran"
    stub_engine = bin_dir / "claude"
    stub_engine.write_text(f'#!/bin/sh\necho ran > "{engine_marker}"\n')
    stub_engine.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    assert shutil.which("zsh") is None
    assert shutil.which("direnv") is None

    argv = _capture_once_argv(tmp_path)
    interpreter, dash_c, command = argv[-3], argv[-2], argv[-1]
    assert dash_c == "-c"
    assert os.access(interpreter, os.X_OK), (
        f"--once handed tmux an interpreter it cannot exec: {interpreter!r} — "
        "the pane would die immediately and show only `[exited]`"
    )

    completed = subprocess.run([interpreter, "-c", command], capture_output=True, text=True, timeout=60, check=False)
    assert engine_marker.exists(), (
        f"the engine was never reached: rc={completed.returncode} stderr={completed.stderr!r}"
    )


def test_given_direnv_available_when_once_launched_then_the_engine_runs_under_direnv(tmp_path, monkeypatch):
    """Negative constraint: ``--once`` must keep using direnv where it can load an .envrc."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / ".envrc").write_text("export AI_CLI_TEST=1\n")
    monkeypatch.chdir(run_dir)

    bin_dir = _clean_bin(tmp_path)
    engine_marker = tmp_path / "engine-ran"
    stub_engine = bin_dir / "claude"
    stub_engine.write_text(f'#!/bin/sh\necho ran > "{engine_marker}"\n')
    stub_engine.chmod(0o755)
    direnv_used = tmp_path / "direnv-was-used"
    stub_direnv = bin_dir / "direnv"
    stub_direnv.write_text(
        f'#!/bin/sh\nif [ "$1" = "exec" ]; then\n  echo used >> "{direnv_used}"\n  shift 2\n  exec "$@"\nfi\nexit 0\n'
    )
    stub_direnv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    # conftest's process guard refuses to let any test spawn a `direnv`, so the
    # usability *probe* has to be answered here. The boundary that matters is
    # untouched: `_find_envrc` still reads the real .envrc above, `_direnv_prefix`
    # still makes the real decision, and the stub direnv below is really exec'd by
    # the command the launch path produced.
    with patch("ai_cli.session_launch.terminal._direnv_env_usable", return_value=True):
        argv = _capture_once_argv(tmp_path)
    interpreter, command = argv[-3], argv[-1]

    subprocess.run([interpreter, "-c", command], capture_output=True, text=True, timeout=60, check=False)
    assert direnv_used.exists(), "direnv could load the .envrc but --once did not run the engine under it"
    assert engine_marker.exists(), "the engine was never reached"


# ---------------------------------------------------------------------------
# Redirection portability across the supported interpreters
#
# A third unguarded dependency, of the same shape as the two above: the generated
# supervisor opened its generation-lease descriptor with bash's auto-assigning
# `exec {var}>file` form, which requires bash 4.1+. macOS still ships bash 3.2.57
# as /bin/bash, and `resolve_session_shell` falls back to bash wherever zsh is
# absent -- there the line parses as a COMMAND name, `exec` fails with
# "{_reaper_lease_fd}: not found", the pane dies, tmux tears the session down, and
# the child agent never launches at all. Identical end-user symptom to the zsh and
# direnv cases: a bare `[exited]` with no useful diagnostic.
#
# Asserted against the real shell boundary rather than by grepping the script for
# the construct: the question is whether the interpreter ACCEPTS what was
# generated, and only that interpreter can answer it.
# ---------------------------------------------------------------------------


def _lease_redirection_line(script: str) -> str:
    """The generated line that opens the generation-lease descriptor."""
    matches = [
        line.strip() for line in script.splitlines() if "$_lease_path" in line and line.strip().startswith("exec")
    ]
    assert len(matches) == 1, f"expected exactly one lease redirection, found {matches}"
    return matches[0]


@pytest.mark.parametrize("candidate", SESSION_SHELL_PREFERENCE)
def test_given_generated_lease_redirection_when_run_under_a_supported_shell_then_it_opens_the_descriptor(
    candidate: str, tmp_path: Path
):
    """Every shell `resolve_session_shell` may pick must accept the generated redirection.

    The oldest bash this reaches in practice is macOS's /bin/bash 3.2.57, which is
    exactly the version that rejects the auto-assigning form -- so on a Mac this
    test fails against the unfixed template and passes against the fixed one. On a
    host whose bash is modern it still pins the contract for zsh and for any later
    change that reintroduces a version-gated construct.
    """
    shell = shutil.which(candidate)
    if shell is None:
        pytest.skip(f"{candidate} is not installed")

    script = get_engine_script(
        "c", "session-1", "test-session", "test-", "myproject", is_remote=False, worktree_dir=str(tmp_path)
    )
    lease_path = tmp_path / "generation.lock"
    probe = f"_lease_path={shlex.quote(str(lease_path))}\n{_lease_redirection_line(script)}\n"

    result = subprocess.run([shell, "-c", probe], capture_output=True, text=True, timeout=30, check=False)

    assert result.returncode == 0, f"{candidate} rejected the generated redirection: {result.stderr}"
    assert "not found" not in result.stderr, result.stderr
    assert lease_path.exists(), "the descriptor was accepted but no lease file was created"
