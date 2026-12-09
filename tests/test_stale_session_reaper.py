"""Safety regressions for the isolated stale-session evaluator.

The tmux boundary is controlled, but the ledger, generation lease, and process
identity values are real filesystem/process primitives.  Every negative control
asserts that no ID-targeted kill is issued.
"""

from __future__ import annotations

import ast
import contextlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import portalocker
import posix_shell
import psutil
import pytest
from conftest import TMUX_REQUIRED_REMEDY, tmux_unusable_skip_reason
from legacy_run_state import legacy_run_state_helpers  # noqa: F401  (autouse fixture)
from process_ownership import reap, reap_tree, spawn_owned_sleeper, watch_tmux_directory
from process_wait import DEFAULT_WAIT_SECONDS, process_wait_seconds

from ai_cli.process_probe import ProcessIdentity, ProcessProbe, ProcfsProbe, PsutilProbe
from ai_cli.session_script import CHILD_BODY_SHIM, get_engine_script
from ai_cli.stale_session_reaper import (
    _TMUX_FINGERPRINT_FORMAT,
    Pane,
    SessionCandidate,
    StaleSessionReaper,
    SubprocessTmuxAdapter,
    generation_lease_path,
    heartbeat_path,
    run_stale_session_reaper,
    write_heartbeat,
)
from ai_cli.tmux_ownership import capture_tmux_session_identity, kill_owned_tmux_session


class _ControlledTmux:
    def __init__(self, candidates: list[SessionCandidate]) -> None:
        self.candidates = candidates
        self.kills: list[str] = []

    def sessions(self) -> list[SessionCandidate]:
        return [] if self.kills else list(self.candidates)

    def capture_fingerprint(self, candidate: SessionCandidate) -> str | None:
        return "$1|generation-token|0|@1[%1=9001=1;]"

    def fence_and_kill(self, session_id: str, fingerprint: str) -> bool:
        self.kills.append(session_id)
        return True


class _Probe(ProcessProbe):
    ended_states = frozenset({"Z"})
    abandoned_states = ended_states

    def __init__(self, observations: dict[int, tuple[bool, str | None, ProcessIdentity | None]]) -> None:
        self.observations = observations

    def is_present(self, pid: int) -> bool:
        return self.observations[pid][0]

    def state(self, pid: int) -> str | None:
        return self.observations[pid][1]

    def capture_identity(self, pid: int) -> ProcessIdentity | None:
        return self.observations[pid][2]

    def start_time_match(self, pid: int, recorded: object):  # type: ignore[no-untyped-def]
        raise AssertionError("not used by the reaper")

    def end_process(self, pid: int, timeout: float = 5.0) -> bool:
        raise AssertionError("the reaper has no process-kill authority")

    def manual_end_hint(self, pid: int) -> str:
        return ""


@pytest.fixture
def reaper_state(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def candidate() -> SessionCandidate:
    return SessionCandidate("$1", "custom-hyphenated-session", "generation-token", (Pane("%1", 9001),))


def _reaper(
    state_home: Path, tmux: _ControlledTmux, probe: ProcessProbe, *, mode: str = "reap", now: float = 1000.0
) -> StaleSessionReaper:
    return StaleSessionReaper(
        {"stale_session_reaper": {"mode": mode, "stale_after_seconds": 60}},
        state_home=state_home,
        tmux=tmux,
        process_probe=probe,
        boot_generation=lambda: "boot-1",
        monotonic_clock=lambda: now,
    )


def _tmux_run(socket: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["tmux", "-S", socket, *args], capture_output=True, text=True, check=False)


def _tmux_new_session(
    socket: str,
    session_id: str,
    command: list[str],
    environment: dict[str, str],
    pane_environment: tuple[str, ...],
) -> subprocess.CompletedProcess[str]:
    argv = ["tmux", "-S", socket, "new-session", "-d", "-s", session_id]
    for name in pane_environment:
        argv += ["-e", f"{name}={environment[name]}"]
    return subprocess.run([*argv, *command], env=environment, capture_output=True, text=True, check=False)


# tmux sockets are AF_UNIX paths under a ~104-byte limit, and macOS's $TMPDIR is a
# long /var/folders/<hash>/T/ path, so a short parent is what keeps the socket inside
# it -- which is why "/tmp" was hardcoded here. It is not a portable location: it does
# not exist on Windows, where `mkdtemp(dir="/tmp")` raised `FileNotFoundError:
# [WinError 3] ... '/tmp\\ai-cli-tmux-...'`. Falling back to tempfile's own default
# (dir=None) costs nothing there, because no real tmux exists on that platform; the
# path is reached only by tests/test_skip_hygiene.py, which fakes tmux's presence to
# drive this generator's cleanup contract.
_SOCKET_PARENT = "/tmp" if Path("/tmp").is_dir() else None

# The real-tmux tests need POSIX process semantics, not merely a tmux binary: AF_UNIX
# sockets, `remain-on-exit` panes, process groups, signals, and supervisors launched as
# shell scripts. A module constant rather than an inline check so
# tests/test_skip_hygiene.py can declare it satisfied while driving this generator's
# cleanup contract, which is how that file already handles `shutil.which`.
_POSIX_HOST = os.name == "posix"

# How long to let a real process take. These tests spawn real shells, supervisors, tmux
# servers and signal relays, and the suite runs under `-n auto`, so several of them
# compete for CPU with ~2,900 other tests. A timeout here exists to bound a genuine
# hang, NOT to assert promptness -- and the short ones were doing the latter by
# accident. Measured on this tree: the same two files give 1 failure serially and 9-34
# under `-n auto`, and every one of those is a `subprocess.TimeoutExpired` after 5
# seconds, or a poll deadline of 10, on a process that was merely descheduled.
#
# A generous bound loses nothing: every wait returns the moment its process exits or
# its predicate holds, so the fast path is unchanged and a real hang is still caught --
# it simply never exits. The worst case is a genuinely broken build taking a minute
# longer to say so. Overridable so a slow runner can raise it without a code change.
_PROCESS_WAIT_SECONDS = process_wait_seconds()
# The suite's default 300 s bound (pyproject) is for a test that waits on nothing. These tests
# chain several real-process waits of up to _PROCESS_WAIT_SECONDS each, which reaches 240 s on a
# loaded runner, so their bound is derived from the same load scale.
pytestmark = pytest.mark.timeout(300 + 4 * _PROCESS_WAIT_SECONDS)

# How a test child body idles until its test ends it: a `read` from a FIFO
# nothing ever writes, opened read-write so it never sees EOF. That blocks in the shell
# itself, with no process behind it. The `while true; do sleep 0.05; done` it replaces
# started 20 `sleep` processes a second per child and fed the load that makes these tests
# time out. A background `sleep` that `wait` blocks on is no substitute: it holds the
# supervisor's output pipes open and outlives a child killed by an untrapped signal, so
# the test's `communicate()` never returns. A trapped signal interrupts the `read`, its
# trap runs at once, and the loop reads again; a removed FIFO ends the loop rather than
# letting `<>` create a regular file that reads EOF in a spin. Builtins only, and POSIX
# sh, for the shebang-less body as well.
_BLOCK_UNTIL_KILLED = (
    """while [ -p "${AI_CLI_TEST_CHILD_READY}.idle" ]; do read -r _ <> "${AI_CLI_TEST_CHILD_READY}.idle"; done"""
)


def _make_idle_fifo(child_ready: Path) -> None:
    """The FIFO ``_BLOCK_UNTIL_KILLED`` reads, made here so the idle loop runs no command.

    A ``mkfifo`` in the body would be a foreground process that a group signal sent once
    the child is ready can land on, and zsh then ends the script without running its trap.
    """
    os.mkfifo(f"{child_ready}.idle")


_PRODUCTION_PROMOTION_BUDGET = "_promotion_budget_seconds=30"


def _with_promotion_budget(script: str, seconds: float) -> str:
    """``script`` with its promotion budget set to ``seconds`` stretched by host load.

    The budget runs from the child's start, so it also covers the child's own exec
    wrapper starting an interpreter to report its group. On a loaded host that alone
    outran production's 30 s, and the supervisor gave up with "never reported a process
    group" and ended its pane before the test saw a child at all. Asserted, because a
    replace that no longer matches would silently restore the production budget.
    """
    assert _PRODUCTION_PROMOTION_BUDGET in script, "the promotion budget line moved; update this harness"
    budget = math.ceil(seconds * _PROCESS_WAIT_SECONDS / DEFAULT_WAIT_SECONDS)
    return script.replace(_PRODUCTION_PROMOTION_BUDGET, f"_promotion_budget_seconds={budget}")


def isolated_tmux_socket() -> Iterator[str]:
    """An isolated tmux server, torn down on EVERY exit path including a skip.

    A plain generator rather than a bare fixture so that its cleanup contract can
    be driven directly by a test (tests/test_skip_hygiene.py). That contract used
    to be broken in a way no test could see: the ``try``/``finally`` began BELOW
    the "isolated tmux server unavailable" skip, so on the skip path the temp
    directory was never removed and the probe server was never killed — and the
    skip path is by definition the one taken on hosts where tmux misbehaves.

    The ``which`` check stays above the ``mkdtemp`` on purpose: a PATH lookup
    builds nothing, so there is nothing to clean up if it decides to skip.
    """
    if not _POSIX_HOST:
        pytest.skip("the real-tmux tests need POSIX process semantics, not just a tmux binary")
    if shutil.which("tmux") is None:
        pytest.skip(tmux_unusable_skip_reason("tmux binary not available on PATH"))
    socket_dir = Path(tempfile.mkdtemp(prefix="ai-cli-tmux-", dir=_SOCKET_PARENT))
    socket = str(socket_dir / "socket")
    with watch_tmux_directory(socket_dir):
        probe = _tmux_run(socket, "new-session", "-d", "-s", "probe", "sh", "-c", "read -r _")
        if probe.returncode != 0 or _tmux_run(socket, "has-session", "-t", "probe").returncode != 0:
            # Marked as a tmux-provisioning skip, unlike the POSIX check above: tmux is
            # installed here and still cannot host a session, so the coverage this
            # module provides has silently gone away and the session-level check in
            # conftest should say so rather than let the run look green.
            pytest.skip(
                tmux_unusable_skip_reason(f"isolated tmux server unavailable: {(probe.stderr or probe.stdout).strip()}")
            )
        yield socket


@pytest.fixture
def real_tmux_socket() -> Iterator[str]:
    yield from isolated_tmux_socket()


def _wait_for_dead_pane(socket: str, session_id: str) -> None:
    started = time.monotonic()
    budget = _PROCESS_WAIT_SECONDS
    deadline = started + budget
    while time.monotonic() < deadline:
        result = _tmux_run(socket, "list-panes", "-t", session_id, "-F", "#{pane_dead}")
        if result.returncode == 0 and result.stdout.strip() == "1":
            return
        time.sleep(0.05)
    elapsed = time.monotonic() - started
    pytest.fail(f"tmux pane did not become dead after {elapsed:.2f}s (budget {budget:.2f}s)")


def _create_dead_managed_session(socket: str, session_id: str, generation: str = "generation-token") -> None:
    created = _tmux_run(socket, "new-session", "-d", "-s", session_id, "sh", "-c", "read ignored; exit 0")
    assert created.returncode == 0, created.stderr
    assert _tmux_run(socket, "set-window-option", "-t", session_id, "remain-on-exit", "on").returncode == 0
    assert _tmux_run(socket, "set-option", "-t", session_id, "@ai_cli_session_generation", generation).returncode == 0
    assert _tmux_run(socket, "send-keys", "-t", session_id, "done", "Enter").returncode == 0
    _wait_for_dead_pane(socket, session_id)


def _wait_for_missing_session(socket: str, session_id: str) -> None:
    started = time.monotonic()
    budget = _PROCESS_WAIT_SECONDS
    deadline = started + budget
    while time.monotonic() < deadline:
        result = _tmux_run(socket, "has-session", "-t", session_id)
        if result.returncode != 0:
            return
        time.sleep(0.05)
    elapsed = time.monotonic() - started
    pytest.fail(f"tmux session did not terminate after {elapsed:.2f}s (budget {budget:.2f}s)")


def _wait_for_lines(path: Path, count: int) -> list[str]:
    started = time.monotonic()
    budget = _PROCESS_WAIT_SECONDS
    deadline = started + budget
    lines: list[str] = []
    while time.monotonic() < deadline:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        if len(lines) >= count:
            return lines
        time.sleep(0.05)
    elapsed = time.monotonic() - started
    raise AssertionError(
        f"{path.name} did not contain {count} lines after {elapsed:.2f}s (budget {budget:.2f}s); got {len(lines)}"
    )


def _wait_for_condition(description: str, predicate: Callable[[], bool], timeout: float | None = None) -> None:
    started = time.monotonic()
    budget = _PROCESS_WAIT_SECONDS if timeout is None else timeout
    deadline = started + budget
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    elapsed = time.monotonic() - started
    pytest.fail(f"timed out waiting for {description} after {elapsed:.2f}s (budget {budget:.2f}s)")


def test_given_unmet_condition_when_wait_for_condition_times_out_then_failure_reports_duration_and_budget(monkeypatch):
    ticks = iter([100.0, 100.0, 106.25, 106.25])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(sys.modules[__name__], "_PROCESS_WAIT_SECONDS", 5.0)

    with pytest.raises(pytest.fail.Exception) as exc_info:
        _wait_for_condition("synthetic reaper check", lambda: False)

    message = str(exc_info.value)
    assert "synthetic reaper check" in message
    assert "6.25s" in message
    assert "budget 5.00s" in message


def _process_gone(process: psutil.Process) -> bool:
    """Exited or a zombie. The exit can land between is_running() and status(), which raises."""
    try:
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _start_real_tmux_supervisor(
    socket: str,
    tmp_path: Path,
    shell: str,
    *,
    is_remote: bool,
    child_body: str | None = None,
    agent_body: str | None = None,
    ownership_bootstrap_barrier: tuple[Path, Path] | None = None,
    extra_bin: dict[str, str] | None = None,
) -> tuple[str, Path, Path]:
    """Run a generated supervisor through real tmux, locks, and heartbeat writes.

    ``extra_bin`` maps a program name to the body of an executable put first on the pane's PATH.
    """
    session_id = "c-r-session-1" if is_remote else "c-session-1"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (extra_bin or {}).items():
        _write_executable(bin_dir / name, body)
    _write_isolated_tmux_wrapper(bin_dir / "tmux")
    _write_executable(
        bin_dir / "ai",
        '#!/bin/sh\nexec "$AI_CLI_TEST_PYTHON" -m ai_cli.main "$@"\n',
    )
    ready = tmp_path / "child-ready"
    _make_idle_fifo(ready)
    launches = tmp_path / "launches"
    _write_executable(
        bin_dir / "claude",
        agent_body
        or (
            "#!/bin/sh\n"
            'printf "%s\\n" "$$" >> "$AI_CLI_TEST_LAUNCHES"\n'
            'printf "%s\\n" "$$" > "$AI_CLI_TEST_CHILD_READY"\n'
            "sleep 4\n"
            "exit 0\n"
        ),
    )
    recovery_shell = bin_dir / "recovery-shell"
    _write_executable(
        recovery_shell,
        '#!/bin/sh\nprintf "recovery\\n" > "$AI_CLI_TEST_RECOVERY_READY"\nIFS= read -r _\n',
    )
    state_root = tmp_path / "state"
    state_home = state_root / "ai-cli-utils"
    from ai_cli import session_registry, session_run_state

    with patch.object(session_registry, "registry_path", return_value=state_home / session_registry.REGISTRY_FILENAME):
        session_run_state.register(
            session_id,
            recipe={
                "engine": "c",
                "session_name": session_id,
                "owning_host": "host-a",
                "argv": ["ai", "c", session_id],
                "cwd": str(tmp_path),
                "project": "myproject",
                "options": {"is_remote": is_remote},
                "extra_args": [],
            },
            host="host-a",
        )
        session_run_state.can_begin(session_id)
    if child_body is not None:
        sessions_dir = state_home / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_executable(sessions_dir / f"{session_id}.sh", child_body)
    supervisor = tmp_path / "supervisor.sh"
    script = get_engine_script(
        "c",
        "session-1",
        session_id,
        "test-",
        "myproject",
        is_remote=is_remote,
        worktree_dir=str(tmp_path),
    ).replace("sleep 30 || exit 0", "sleep 0.05 || exit 0")
    script = _with_promotion_budget(script, 30)
    if ownership_bootstrap_barrier is not None:
        # Deliberately NOT rebinding `ready`: that name is exported as
        # AI_CLI_TEST_CHILD_READY below, so reusing it here would silently make the
        # barrier signal and the child-ready signal the same file, and a caller whose
        # child body watches the environment variable would see the barrier's touch as
        # its own readiness. Harmless for the callers that exist today, which is exactly
        # why it would go unnoticed.
        barrier_ready, release = ownership_bootstrap_barrier
        bootstrap = 'if [[ -n "$generation_token" ]]; then\n'
        paused_bootstrap = (
            f"touch {shlex.quote(str(barrier_ready))}\n"
            f"while [[ ! -f {shlex.quote(str(release))} ]]; do sleep 0.05; done\n" + bootstrap
        )
        assert bootstrap in script
        script = script.replace(bootstrap, paused_bootstrap, 1)
    supervisor.write_text(script, encoding="utf-8")
    environment = {
        **os.environ,
        "AI_CLI_TEST_CHILD_READY": str(ready),
        "AI_CLI_TEST_LAUNCHES": str(launches),
        "AI_CLI_TEST_PYTHON": sys.executable,
        "AI_CLI_TEST_RECOVERY_READY": str(tmp_path / "recovery-ready"),
        "AI_CLI_TEST_TMUX_SOCKET": socket,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "SHELL": str(recovery_shell),
        "XDG_STATE_HOME": str(state_root),
        # See _zsh_rc_free_home: without this, ~/.zshenv re-prepends ~/.local/bin and
        # the real `ai` shadows the stub. Must also be listed in the pane environment
        # below -- tmux passes only the names given with -e, so setting it here alone
        # would leave the pane inheriting the developer's own ZDOTDIR.
        "ZDOTDIR": str(_zsh_rc_free_home(tmp_path)),
    }
    created = _tmux_new_session(
        socket,
        session_id,
        [shell, str(supervisor)],
        environment,
        (
            "AI_CLI_TEST_CHILD_READY",
            "AI_CLI_TEST_LAUNCHES",
            "AI_CLI_TEST_PYTHON",
            "AI_CLI_TEST_RECOVERY_READY",
            "AI_CLI_TEST_TMUX_SOCKET",
            "PATH",
            "SHELL",
            "XDG_STATE_HOME",
            "ZDOTDIR",
        ),
    )
    assert created.returncode == 0, created.stderr
    return session_id, state_home, launches


def _tmux_generation(socket: str, session_id: str) -> str:
    marker = _tmux_run(socket, "show-options", "-t", session_id, "-v", "@ai_cli_session_generation")
    assert marker.returncode == 0, marker.stderr
    assert marker.stdout.strip()
    return marker.stdout.strip()


def _assert_generation_lease_is_held(state_home: Path, session_id: str, generation: str) -> None:
    lease = generation_lease_path(state_home, session_id, generation)
    with pytest.raises(portalocker.exceptions.LockException):
        with portalocker.Lock(str(lease), mode="a+", timeout=0, flags=portalocker.LOCK_EX | portalocker.LOCK_NB):
            pass


@pytest.mark.real_tmux
@pytest.mark.parametrize("is_remote", [False, True], ids=("local", "remote"))
def test_given_real_normal_child_restart_when_supervisor_recovers_then_pid_lease_and_record_stay_continuous(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str, is_remote: bool
):
    """Normal local and remote exits must restart only the child body."""
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  count_file="$AI_CLI_TEST_LAUNCHES"
  count=$(cat "$count_file" 2>/dev/null || echo 0)
  count=$((count + 1))
  printf '%s\\n' "$count" > "$count_file"
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  if (( count == 1 )); then sleep 4; exit 0; fi
  {_BLOCK_UNTIL_KILLED}
fi
"""
    session_id, state_home, launches = _start_real_tmux_supervisor(
        real_tmux_socket, tmp_path, real_supervisor_shell, is_remote=is_remote, child_body=child_body
    )
    _wait_for_condition("the first child", lambda: launches.exists())
    pane = _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{pane_pid}")
    assert pane.returncode == 0, pane.stderr
    supervisor_pid = pane.stdout.strip()
    generation = _tmux_generation(real_tmux_socket, session_id)
    record = heartbeat_path(state_home, session_id, generation)
    _wait_for_condition("the first heartbeat record", record.exists)
    _assert_generation_lease_is_held(state_home, session_id, generation)
    _wait_for_condition("the replacement child", lambda: launches.read_text(encoding="utf-8").strip() == "2")

    assert (
        _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{pane_pid}").stdout.strip()
        == supervisor_pid
    )
    assert record.exists(), "normal child replacement must retain the exact-generation record"
    _assert_generation_lease_is_held(state_home, session_id, generation)

    assert _tmux_run(real_tmux_socket, "kill-session", "-t", session_id).returncode == 0
    _wait_for_condition("the final heartbeat revocation", lambda: not record.exists())


# A random draw whose first byte is 0xF8: its urlsafe base64 starts with "-", one draw in 64.
_DASH_LEADING_DRAW = """\
import secrets

secrets.token_bytes = lambda nbytes=None: bytes([0xF8]) + bytes((nbytes or 32) - 1)
"""


@pytest.mark.real_tmux
def test_given_a_generation_token_draw_that_encodes_with_a_leading_dash_when_the_supervisor_starts_then_its_child_runs(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str
):
    """The supervisor's random generation token is passed to `ai` as a positional argument.

    A token that began with "-" was read as an option, so the supervisor exited before its child
    ran, on about one launch in 64.
    """
    python3 = shutil.which("python3")
    if python3 is None:
        pytest.skip("the supervisor runs python3 from PATH, and none is installed")
    site = tmp_path / "dash-draw"
    site.mkdir()
    (site / "sitecustomize.py").write_text(_DASH_LEADING_DRAW, encoding="utf-8")
    shim = f'#!/bin/sh\nPYTHONPATH={shlex.quote(str(site))} exec {shlex.quote(python3)} "$@"\n'
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    session_id, state_home, _ = _start_real_tmux_supervisor(
        real_tmux_socket,
        tmp_path,
        real_supervisor_shell,
        is_remote=False,
        child_body=child_body,
        extra_bin={"python3": shim},
    )
    _wait_for_condition(
        "the child, or the supervisor's exit",
        lambda: (
            (tmp_path / "child-ready").exists()
            or _tmux_run(real_tmux_socket, "has-session", "-t", session_id).returncode != 0
        ),
    )
    assert (tmp_path / "child-ready").exists(), "the supervisor exited before its child ran"
    generation = _tmux_generation(real_tmux_socket, session_id)
    assert not generation.startswith("-")
    record = heartbeat_path(state_home, session_id, generation)
    _wait_for_condition("the first heartbeat record", record.exists)
    assert _tmux_run(real_tmux_socket, "kill-session", "-t", session_id).returncode == 0


@pytest.mark.real_tmux
def test_given_real_remote_fast_exit_when_recovery_shell_runs_then_lease_record_and_heartbeat_continue(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str
):
    """Remote recovery retains the supervisor state until its distinct completion."""
    finish_recovery = tmp_path / "finish-recovery"
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  printf 'recovery\\n' > "$AI_CLI_TEST_RECOVERY_READY"
  while [[ ! -f {str(finish_recovery)!r} ]]; do sleep 0.05; done
  exit 79
fi
"""
    session_id, state_home, _ = _start_real_tmux_supervisor(
        real_tmux_socket, tmp_path, real_supervisor_shell, is_remote=True, child_body=child_body
    )
    recovery = tmp_path / "recovery-ready"
    _wait_for_condition("the remote recovery child", recovery.exists)
    pane = _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{pane_pid}")
    assert pane.returncode == 0, pane.stderr
    supervisor_pid = pane.stdout.strip()
    generation = _tmux_generation(real_tmux_socket, session_id)
    record = heartbeat_path(state_home, session_id, generation)
    _wait_for_condition("the remote recovery heartbeat", record.exists)
    first_mtime = record.stat().st_mtime_ns
    _assert_generation_lease_is_held(state_home, session_id, generation)
    _wait_for_condition(
        "a further recovery heartbeat", lambda: record.exists() and record.stat().st_mtime_ns > first_mtime
    )

    assert (
        _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{pane_pid}").stdout.strip()
        == supervisor_pid
    )
    assert record.exists(), "the recovery shell must not revoke the exact-generation record"
    finish_recovery.touch()
    _wait_for_missing_session(real_tmux_socket, session_id)
    _wait_for_condition("remote recovery heartbeat revocation", lambda: not record.exists())


@pytest.mark.real_tmux
def test_given_real_supervisor_crash_when_lease_and_ticker_exist_then_lease_releases_and_heartbeats_stop(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str
):
    """A crashed pane leader cannot leave a holder or ticker behind."""
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    session_id, state_home, _ = _start_real_tmux_supervisor(
        real_tmux_socket, tmp_path, real_supervisor_shell, is_remote=False, child_body=child_body
    )
    _wait_for_condition("the live child", lambda: (tmp_path / "child-ready").exists())
    generation = _tmux_generation(real_tmux_socket, session_id)
    record = heartbeat_path(state_home, session_id, generation)
    _wait_for_condition("the initial heartbeat", record.exists)
    _assert_generation_lease_is_held(state_home, session_id, generation)
    pane = _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{pane_pid}")
    assert pane.returncode == 0, pane.stderr
    os.kill(int(pane.stdout.strip()), signal.SIGKILL)
    _wait_for_missing_session(real_tmux_socket, session_id)
    final_mtime = record.stat().st_mtime_ns
    time.sleep(0.2)

    with portalocker.Lock(
        str(generation_lease_path(state_home, session_id, generation)),
        mode="a+",
        timeout=0,
        flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
    ):
        pass
    assert record.stat().st_mtime_ns == final_mtime, "a crashed supervisor must stop its detached ticker"


def _find_detached_ticker(supervisor_script: Path) -> psutil.Process:
    """Return the detached heartbeat ticker that ``supervisor_script`` spawned.

    Matched on the script path, which is unique per ``tmp_path``. Matching on
    ``--ai-cli-heartbeat-ticker`` alone would also match a concurrent xdist worker's
    ticker, and -- worse -- a ticker stranded by an EARLIER run, which is the exact
    thing the caller is asserting does not survive.
    """
    target = str(supervisor_script)
    started = time.monotonic()
    budget = _PROCESS_WAIT_SECONDS
    deadline = started + budget
    while time.monotonic() < deadline:
        for process in psutil.process_iter(["cmdline"]):
            with contextlib.suppress(psutil.Error):
                cmdline = process.info["cmdline"] or []
                if "--ai-cli-heartbeat-ticker" in cmdline and target in cmdline:
                    return process
        time.sleep(0.05)
    elapsed = time.monotonic() - started
    pytest.fail(
        f"the supervisor never spawned its detached heartbeat ticker after {elapsed:.2f}s (budget {budget:.2f}s)"
    )


@pytest.mark.real_tmux
def test_given_real_supervisor_crash_when_the_ticker_is_detached_then_the_ticker_process_exits(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str
):
    """A crashed pane leader must not leave its heartbeat ticker process running.

    The sibling test above asserts the heartbeat RECORD stops moving, and the ticker
    satisfies that while looping forever: ``publish-heartbeat`` merely refuses once the
    generation lease is gone, and ``|| true`` swallows the refusal. So that assertion
    stayed green for as long as this defect existed, while one immortal ticker per
    pytest run accumulated behind it -- 21 of them, from 21 distinct run directories,
    when this was measured.

    Nothing outside the ticker can end it. The supervisor's EXIT trap kills it, but
    SIGKILL never runs a trap, and the ticker is spawned through ``os.setsid()`` so
    that foreground-group changes cannot reach it -- which also places it outside every
    process group a reaper could signal. It has to exit on its own, so the assertion is
    on the PROCESS and not on the record it stopped writing.
    """
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    session_id, state_home, _ = _start_real_tmux_supervisor(
        real_tmux_socket, tmp_path, real_supervisor_shell, is_remote=False, child_body=child_body
    )
    _wait_for_condition("the live child", lambda: (tmp_path / "child-ready").exists())
    generation = _tmux_generation(real_tmux_socket, session_id)
    _wait_for_condition("the initial heartbeat", heartbeat_path(state_home, session_id, generation).exists)
    ticker = _find_detached_ticker(tmp_path / "supervisor.sh")
    pane = _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{pane_pid}")
    assert pane.returncode == 0, pane.stderr

    try:
        os.kill(int(pane.stdout.strip()), signal.SIGKILL)
        _wait_for_missing_session(real_tmux_socket, session_id)
        _wait_for_condition(
            "the detached heartbeat ticker to exit once its supervisor was killed",
            lambda: _process_gone(ticker),
        )
    finally:
        # This test is the one proving the ticker ends itself, so it cannot assume that:
        # reap it here whichever way the assertion went, or a red run leaks the very
        # process the run was measuring.
        with contextlib.suppress(psutil.Error):
            ticker.kill()


@pytest.mark.real_tmux
def test_given_real_supervisor_clean_exit_when_the_ticker_is_detached_then_the_ticker_process_is_reaped(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str
):
    """A clean supervisor exit must reap its detached heartbeat ticker promptly via SIGTERM."""
    stop_file = tmp_path / "stop-child"
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  while [[ ! -f {shlex.quote(str(stop_file))} ]]; do
    sleep 0.05
  done
  exit 77
fi
"""
    session_id, state_home, _ = _start_real_tmux_supervisor(
        real_tmux_socket, tmp_path, real_supervisor_shell, is_remote=False, child_body=child_body
    )
    _wait_for_condition("the live child", lambda: (tmp_path / "child-ready").exists())
    generation = _tmux_generation(real_tmux_socket, session_id)
    hb = heartbeat_path(state_home, session_id, generation)
    _wait_for_condition("the initial heartbeat", hb.exists)
    ticker = _find_detached_ticker(tmp_path / "supervisor.sh")

    try:
        stop_file.write_text("stop\n", encoding="utf-8")
        _wait_for_missing_session(real_tmux_socket, session_id)
        _wait_for_condition(
            "the detached heartbeat ticker to exit on clean supervisor exit",
            lambda: _process_gone(ticker),
        )
        assert not hb.exists(), "heartbeat record must be revoked after clean supervisor exit"
    finally:
        with contextlib.suppress(psutil.Error):
            ticker.kill()


@pytest.mark.real_tmux
def test_given_renamed_supervisor_during_ownership_bootstrap_when_clean_exit_then_replacement_survives(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str
):
    """Ownership must bind to the supervisor's pane, never a reused session name."""
    bootstrap_ready = tmp_path / "bootstrap-ready"
    release_bootstrap = tmp_path / "release-bootstrap"
    finish_child = tmp_path / "finish-child"
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  while [[ ! -f {shlex.quote(str(finish_child))} ]]; do sleep 0.05; done
  exit 77
fi
"""
    session_id, _, _ = _start_real_tmux_supervisor(
        real_tmux_socket,
        tmp_path,
        real_supervisor_shell,
        is_remote=False,
        child_body=child_body,
        ownership_bootstrap_barrier=(bootstrap_ready, release_bootstrap),
    )
    _wait_for_condition("the ownership-bootstrap barrier", bootstrap_ready.exists)
    original_id = _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{session_id}").stdout.strip()
    assert original_id
    assert _tmux_run(real_tmux_socket, "rename-session", "-t", original_id, "renamed-supervisor").returncode == 0
    # Blocks on its pane's terminal until the server is torn down. A fixed `sleep 30` ended
    # on its own once a loaded host took longer than that to reach the final assertion, and
    # the test then reported the replacement as killed by the supervisor.
    replacement = _tmux_new_session(
        real_tmux_socket,
        session_id,
        ["sh", "-c", "read -r _"],
        {**os.environ},
        (),
    )
    assert replacement.returncode == 0, replacement.stderr
    replacement_id = _tmux_run(
        real_tmux_socket, "display-message", "-p", "-t", session_id, "#{session_id}"
    ).stdout.strip()
    assert replacement_id and replacement_id != original_id

    release_bootstrap.touch()
    _wait_for_condition(
        "the original supervisor generation marker",
        lambda: (
            _tmux_run(
                real_tmux_socket, "show-options", "-t", original_id, "-v", "@ai_cli_session_generation"
            ).returncode
            == 0
        ),
    )
    replacement_marker = _tmux_run(
        real_tmux_socket, "show-options", "-t", replacement_id, "-v", "@ai_cli_session_generation"
    )
    assert replacement_marker.returncode != 0, "the replacement must never receive the supervisor marker"

    finish_child.touch()
    _wait_for_missing_session(real_tmux_socket, original_id)
    assert _tmux_run(real_tmux_socket, "has-session", "-t", replacement_id).returncode == 0


@pytest.mark.real_tmux
def test_given_child_exits_before_the_supervisor_waits_when_status_collected_then_session_ends_without_respawn(
    real_tmux_socket: str, tmp_path: Path, real_supervisor_shell: str
):
    """A child that is already reaped when the wait begins must still report its real exit code.

    This is the tty-backed twin of the clean-child-exit test below, and the difference is the whole
    point. That one launches the supervisor with `</dev/null`, so `[[ -t 0 ]]` is false: the child
    never stops itself and `_supervisor_promote_child` returns immediately, leaving no gap between
    the fork and the wait. A real pane has a tty, so promotion spends tens of milliseconds spawning
    a python subprocess to tcsetpgrp and SIGCONT -- and a child that exits at once is terminated
    AND reaped by bash before the wait is ever entered.

    At that point `kill -0` fails, so a wait guarded by it never runs and the clean 77 is replaced
    by the initialised 0. Since 0 is neither 77 nor 79, the supervisor reads it as "restart the
    child" and respawns forever instead of ending the session.

    The launch count is asserted as well as session teardown, so the test pins the mechanism rather
    than only the symptom -- with the defect present it runs into the hundreds.
    """
    launch_log = tmp_path / "child-launches"
    child_body = f"""#!{real_supervisor_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  printf 'launched\\n' >> {shlex.quote(str(launch_log))}
  exit 77
fi
"""
    session_id, _, _ = _start_real_tmux_supervisor(
        real_tmux_socket,
        tmp_path,
        real_supervisor_shell,
        is_remote=False,
        child_body=child_body,
    )
    _wait_for_missing_session(real_tmux_socket, session_id)
    launches = launch_log.read_text().count("launched") if launch_log.exists() else 0
    assert launches == 1, f"a clean 77 must not respawn the child; it launched {launches} times"


@pytest.mark.real_tmux
def test_given_clean_child_exit_when_supervisor_finishes_then_tmux_session_is_removed(
    real_tmux_socket: str, tmp_path: Path
):
    """A deliberate child exit must detach clients instead of leaving a dead pane."""
    session_id = "clean-child-exit"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_isolated_tmux_wrapper(bin_dir / "tmux")
    _write_executable(
        bin_dir / "ai",
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ] && [ "$2" = _sequence ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        "exit 0\n",
    )
    state_home = tmp_path / "state"
    sessions_dir = state_home / "ai-cli-utils" / "sessions"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / f"{session_id}.sh").write_text(
        'if [[ "${1:-}" == "--ai-cli-child-body" ]]; then\n  exit 77\nfi\n', encoding="utf-8"
    )
    supervisor = tmp_path / "supervisor.sh"
    supervisor.write_text(
        get_engine_script("c", "test-session", session_id, "test-", "myproject", is_remote=False), encoding="utf-8"
    )
    environment = {
        **os.environ,
        "AI_CLI_TEST_TMUX_SOCKET": real_tmux_socket,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "XDG_STATE_HOME": str(state_home),
        # See _zsh_rc_free_home. This site launches the supervisor under bash, which
        # sources no rc file, so the stubs are not shadowed today. It is set anyway
        # because the generated script's own child and heartbeat ticker are launched
        # under resolve_session_shell()'s choice -- zsh where present -- regardless of
        # the supervisor's shell, which is exactly how this class of breakage reached
        # the [bash] legs elsewhere in this file.
        "ZDOTDIR": str(_zsh_rc_free_home(tmp_path)),
    }

    created = _tmux_new_session(
        real_tmux_socket,
        session_id,
        ["bash", "-c", 'exec bash "$1" </dev/null', "--", str(supervisor)],
        environment,
        ("PATH", "XDG_STATE_HOME", "ZDOTDIR", "AI_CLI_TEST_TMUX_SOCKET"),
    )

    assert created.returncode == 0, created.stderr
    assert _tmux_run(real_tmux_socket, "set-window-option", "-t", session_id, "remain-on-exit", "on").returncode == 0
    _wait_for_missing_session(real_tmux_socket, session_id)


def _start_stub_agent_session(
    socket: str, root: Path, shell: str, session_id: str, agent_body: str
) -> tuple[Path, Path, Path]:
    """Start the generated supervisor under ``shell`` in a real pane whose agent is a stub.

    The session's child script execs ``claude``, a Python stub that runs ``agent_body``
    after recording START in the launches file. Returns the launches, events and
    first-interrupt marker paths, which the stub reads from its environment.
    """
    root.mkdir(parents=True, exist_ok=True)
    bin_dir = root / "bin"
    bin_dir.mkdir()
    events = root / "events.log"
    launches = root / "agent-launches.log"
    interrupt_state = root / "first-interrupt"
    state_home = root / "state"
    exit_request = state_home / "ai-cli-utils" / f"session-int-exit-{session_id}"
    _write_isolated_tmux_wrapper(bin_dir / "tmux")
    _write_executable(
        bin_dir / "ai",
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ] && [ "$2" = _sequence ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        "exit 0\n",
    )
    _write_executable(
        bin_dir / "claude",
        "#!/usr/bin/env python3\n"
        "import os\n"
        "import signal\n"
        "import time\n"
        "\n"
        "def record(path, value):\n"
        "    with open(path, 'a', encoding='utf-8') as stream:\n"
        "        stream.write(value + '\\n')\n"
        "\n"
        "events = os.environ['AI_CLI_TEST_EVENTS']\n"
        "interrupt_state = os.environ['AI_CLI_TEST_INT_STATE']\n"
        "exit_request = os.environ['AI_CLI_TEST_EXIT_REQUEST']\n" + agent_body,
    )
    sessions_dir = state_home / "ai-cli-utils" / "sessions"
    sessions_dir.mkdir(parents=True)
    child_script = """#!/bin/sh
if [ "${1:-}" = "--ai-cli-child-body" ]; then
  exec claude
fi
"""
    with patch("ai_cli.session_script.resolve_session_shell", return_value=shell):
        supervisor_script = get_engine_script(
            "c",
            "test-session",
            session_id,
            "test-",
            "myproject",
            is_remote=False,
            worktree_dir=str(root),
        )
    (sessions_dir / f"{session_id}.sh").write_text(child_script, encoding="utf-8")
    supervisor = root / "supervisor.sh"
    supervisor.write_text(_with_promotion_budget(supervisor_script, 30), encoding="utf-8")
    environment = {
        **os.environ,
        "AI_CLI_TEST_EVENTS": str(events),
        "AI_CLI_TEST_EXIT_REQUEST": str(exit_request),
        "AI_CLI_TEST_INT_STATE": str(interrupt_state),
        "AI_CLI_TEST_LAUNCHES": str(launches),
        "AI_CLI_TEST_TMUX_SOCKET": socket,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "XDG_STATE_HOME": str(state_home),
        # See _zsh_rc_free_home. This helper builds its own environment rather than going
        # through _start_generated_supervisor, so it needs the same scrub: without it
        # ~/.zshenv re-prepends ~/.local/bin and the REAL `claude` shadows the stub, so
        # nothing is ever appended to agent-launches.log. That is why the [zsh] leg
        # failed while [bash] passed -- bash sources no rc file when non-interactive.
        "ZDOTDIR": str(_zsh_rc_free_home(root)),
    }

    created = _tmux_new_session(
        socket,
        session_id,
        [shell, str(supervisor)],
        environment,
        (
            "PATH",
            "XDG_STATE_HOME",
            "ZDOTDIR",
            "AI_CLI_TEST_EVENTS",
            "AI_CLI_TEST_EXIT_REQUEST",
            "AI_CLI_TEST_INT_STATE",
            "AI_CLI_TEST_LAUNCHES",
            "AI_CLI_TEST_TMUX_SOCKET",
        ),
    )
    assert created.returncode == 0, created.stderr
    return launches, events, interrupt_state


_TOPOLOGY_AGENT = (
    "def on_int(*_):\n"
    "    record(events, 'INT')\n"
    "    if os.path.exists(interrupt_state):\n"
    "        open(exit_request, 'w', encoding='utf-8').close()\n"
    "        raise SystemExit(77)\n"
    "    open(interrupt_state, 'w', encoding='utf-8').close()\n"
    "    raise SystemExit(130)\n"
    "def on_winch(*_):\n"
    "    record(events, 'WINCH')\n"
    "def on_term(*_):\n"
    "    record(events, 'TERM')\n"
    "    raise SystemExit(143)\n"
    "signal.signal(signal.SIGINT, on_int)\n"
    "signal.signal(signal.SIGWINCH, on_winch)\n"
    "signal.signal(signal.SIGTERM, on_term)\n"
    "record(os.environ['AI_CLI_TEST_LAUNCHES'], 'START')\n"
    "while True:\n"
    "    time.sleep(0.05)\n"
)


@pytest.mark.real_tmux
def test_given_real_tmux_child_when_terminal_and_direct_signals_arrive_then_delivery_follows_topology(
    real_tmux_socket: str, tmp_path: Path, supported_session_shell: str
):
    """A terminal Ctrl+C targets the child, while direct supervisor signals do not."""
    session_id = f"signal-topology-{Path(supported_session_shell).name}"
    launches, events, _ = _start_stub_agent_session(
        real_tmux_socket, tmp_path, supported_session_shell, session_id, _TOPOLOGY_AGENT
    )

    _wait_for_lines(launches, 1)
    pane = _tmux_run(real_tmux_socket, "display-message", "-p", "-t", session_id, "#{pane_pid}")
    assert pane.returncode == 0, pane.stderr
    supervisor_pid = int(pane.stdout.strip())

    os.kill(supervisor_pid, signal.SIGINT)
    os.kill(supervisor_pid, signal.SIGINT)
    os.kill(supervisor_pid, signal.SIGWINCH)
    time.sleep(0.2)

    assert _tmux_run(real_tmux_socket, "has-session", "-t", session_id).returncode == 0
    assert _wait_for_lines(launches, 1) == ["START"]
    assert not events.exists(), "direct supervisor signals must not reach the foreground agent"

    resized = _tmux_run(real_tmux_socket, "resize-window", "-t", session_id, "-x", "100", "-y", "40")
    assert resized.returncode == 0, resized.stderr
    assert _wait_for_lines(events, 1) == ["WINCH"]

    assert _tmux_run(real_tmux_socket, "send-keys", "-t", session_id, "C-c").returncode == 0
    _wait_for_missing_session(real_tmux_socket, session_id)
    assert launches.read_text().splitlines() == ["START"]
    assert events.read_text(encoding="utf-8").splitlines() == ["WINCH", "INT"]


_SIGNAL_AT_EXIT_AGENT = (
    "supervisor = os.getppid()\n"
    "exit_seen, agent_alive = os.pipe()\n"
    "if os.fork() == 0:\n"
    "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    "    os.close(agent_alive)\n"
    "    os.read(exit_seen, 1)\n"
    "    for _ in range(3):\n"
    "        try:\n"
    "            os.kill(supervisor, signal.SIGWINCH)\n"
    "        except ProcessLookupError:\n"
    "            break\n"
    "    os._exit(0)\n"
    "os.close(exit_seen)\n"
    "def on_int(*_):\n"
    "    record(events, 'INT')\n"
    "    raise SystemExit(130)\n"
    "signal.signal(signal.SIGINT, on_int)\n"
    "record(os.environ['AI_CLI_TEST_LAUNCHES'], 'START')\n"
    "while True:\n"
    "    time.sleep(0.05)\n"
)

_SIGNAL_AT_EXIT_TRIALS = 6


@pytest.mark.real_tmux
def test_given_supervisor_signal_at_agent_exit_when_terminal_ctrl_c_stops_agent_then_session_ends_without_relaunch(
    real_tmux_socket: str, tmp_path: Path, supported_session_shell: str
):
    """A record-only signal reaching the supervisor as the agent exits keeps the exit's status.

    Each stub agent leaves a witness that waits for the agent's exit and then sends the
    supervisor a burst of SIGWINCH, which the supervisor traps and only records. The witness
    ignores SIGINT, because it shares the agent's process group and so also receives the
    terminal's Ctrl+C. A trapped signal landing while bash reaped the child lost the child's
    status: `wait` returned the signal's 128+n and the retry for a status still owed returned
    255, so the supervisor saw neither 130 nor 77 and started a second agent. One session
    loses that race only some of the time, so several run side by side and every one must end
    with a single launch.
    """
    shell_name = Path(supported_session_shell).name
    trials = []
    for trial in range(_SIGNAL_AT_EXIT_TRIALS):
        session_id = f"signal-at-exit-{shell_name}-{trial}"
        launches, events, _ = _start_stub_agent_session(
            real_tmux_socket, tmp_path / str(trial), supported_session_shell, session_id, _SIGNAL_AT_EXIT_AGENT
        )
        trials.append((session_id, launches, events))
    for _, launches, _ in trials:
        _wait_for_lines(launches, 1)

    for session_id, _, _ in trials:
        assert _tmux_run(real_tmux_socket, "send-keys", "-t", session_id, "C-c").returncode == 0

    for session_id, launches, events in trials:
        _wait_for_condition(
            f"{session_id} to end or relaunch its agent",
            lambda session_id=session_id, launches=launches: (
                _tmux_run(real_tmux_socket, "has-session", "-t", session_id).returncode != 0
                or len(launches.read_text(encoding="utf-8").splitlines()) > 1
            ),
        )
        assert launches.read_text(encoding="utf-8").splitlines() == ["START"], session_id
        assert events.read_text(encoding="utf-8").splitlines() == ["INT"], session_id
    for session_id, _, _ in trials:
        _wait_for_missing_session(real_tmux_socket, session_id)


@pytest.mark.real_tmux
def test_given_managed_pane_with_remain_on_exit_when_process_exits_then_tmux_marks_it_dead(real_tmux_socket: str):
    _create_dead_managed_session(real_tmux_socket, "managed-pane")

    pane_dead = _tmux_run(real_tmux_socket, "list-panes", "-t", "managed-pane", "-F", "#{pane_dead}")

    assert pane_dead.returncode == 0
    assert pane_dead.stdout.strip() == "1"
    assert _tmux_run(real_tmux_socket, "has-session", "-t", "managed-pane").returncode == 0


def test_given_the_fingerprint_format_when_inspected_then_it_uses_no_tmux_sort_argument():
    """The fence's format must work on every tmux the fleet runs, including 3.4.

    Frozen because the failure was total and silent. `#{W/i:...}` asks tmux to sort the
    window loop by index, and per tmux(1) that suffix only exists on newer builds. On
    tmux 3.4 -- Ubuntu 24.04's, which is what the Linux CI runner has -- tmux does not
    error: it emits the literal text `W/i:` and then expands the body, so the
    fingerprint came out as `$1|token|0|W/i:@1[%1=10290=1;]`. That matches
    `_FINGERPRINT_RE` never, so `capture_fingerprint` returned None for every dead
    managed session and the reaper could fence-and-kill nothing at all on that
    platform, while passing on newer tmux.

    Asserted against the format string, not against a live tmux, because the machine
    with the affected tmux is the one that cannot run such a check -- a test requiring
    tmux 3.4 would skip in exactly the place the bug lives.
    """
    windows_loop = re.search(r"#\{W([^:]*):", _TMUX_FINGERPRINT_FORMAT)

    assert windows_loop is not None, f"no window loop found in {_TMUX_FINGERPRINT_FORMAT!r}"
    assert windows_loop.group(1) == "", (
        f"the window loop carries the sort argument {windows_loop.group(1)!r}. tmux 3.4 does not "
        "support sort suffixes on W: and emits them literally, which makes the fingerprint "
        "unmatchable and disables the fence entirely on that version"
    )


def _fingerprint_diagnostic(socket: str, candidate: object) -> str:
    """Why `capture_fingerprint` refused, in the terms it actually judges on.

    A bare `assert fingerprint is not None` says a dead managed session could not be
    fenced and nothing about which of the four gates rejected it -- the candidate's
    shape, the tmux call, the format regex, or the pane-for-pane pid comparison. That
    left a Linux-only failure undiagnosable from CI output alone, so the message now
    carries the two sides that have to agree.
    """
    raw = _tmux_run(socket, "list-panes", "-a", "-F", "#{pane_id}=#{pane_pid}=#{pane_dead}")
    shown = _tmux_run(
        socket,
        "display-message",
        "-p",
        "-t",
        getattr(candidate, "session_id", "?"),
        _TMUX_FINGERPRINT_FORMAT,
    )
    version = subprocess.run(["tmux", "-V"], capture_output=True, text=True, check=False)
    return (
        f"candidate={candidate!r}\n"
        f"tmux -V -> {version.stdout.strip()!r}\n"
        f"list-panes -> {raw.stdout.strip()!r} (rc={raw.returncode}, err={raw.stderr.strip()!r})\n"
        f"fingerprint -> {shown.stdout.strip()!r} (rc={shown.returncode}, err={shown.stderr.strip()!r})"
    )


@pytest.mark.real_tmux
def test_given_matching_dead_managed_session_when_fence_runs_then_it_kills_the_exact_session(real_tmux_socket: str):
    _create_dead_managed_session(real_tmux_socket, "fence-positive")
    adapter = SubprocessTmuxAdapter(("tmux", "-S", real_tmux_socket))
    candidate = adapter.sessions()[0]
    fingerprint = adapter.capture_fingerprint(candidate)

    assert fingerprint is not None, _fingerprint_diagnostic(real_tmux_socket, candidate)
    assert adapter.fence_and_kill(candidate.session_id, fingerprint)
    assert _tmux_run(real_tmux_socket, "has-session", "-t", candidate.session_id).returncode != 0


@pytest.mark.real_tmux
def test_given_foreign_tokenless_session_when_identity_is_captured_then_session_survives(real_tmux_socket: str):
    assert (
        _tmux_run(real_tmux_socket, "new-session", "-d", "-s", "foreign-session", "sh", "-c", "read -r _").returncode
        == 0
    )

    identity = capture_tmux_session_identity("foreign-session", tmux_command=("tmux", "-S", real_tmux_socket))

    assert identity is None
    assert _tmux_run(real_tmux_socket, "has-session", "-t", "foreign-session").returncode == 0


@pytest.mark.real_tmux
def test_given_generation_changes_before_owned_kill_when_fence_runs_then_session_survives(real_tmux_socket: str):
    assert (
        _tmux_run(real_tmux_socket, "new-session", "-d", "-s", "managed-session", "sh", "-c", "read -r _").returncode
        == 0
    )
    assert (
        _tmux_run(
            real_tmux_socket,
            "set-option",
            "-t",
            "managed-session",
            "@ai_cli_session_generation",
            "first-generation",
        ).returncode
        == 0
    )
    identity = capture_tmux_session_identity("managed-session", tmux_command=("tmux", "-S", real_tmux_socket))
    assert identity is not None
    assert (
        _tmux_run(
            real_tmux_socket,
            "set-option",
            "-t",
            "managed-session",
            "@ai_cli_session_generation",
            "replacement-generation",
        ).returncode
        == 0
    )

    killed = kill_owned_tmux_session(identity, tmux_command=("tmux", "-S", real_tmux_socket))

    assert killed is False
    assert _tmux_run(real_tmux_socket, "has-session", "-t", "managed-session").returncode == 0


@pytest.mark.real_tmux
def test_given_respawn_before_atomic_fence_when_fence_runs_then_live_session_survives(real_tmux_socket: str):
    _create_dead_managed_session(real_tmux_socket, "fence-mutation")
    adapter = SubprocessTmuxAdapter(("tmux", "-S", real_tmux_socket))
    candidate = adapter.sessions()[0]
    fingerprint = adapter.capture_fingerprint(candidate)
    assert fingerprint is not None, _fingerprint_diagnostic(real_tmux_socket, candidate)
    respawned = _tmux_run(
        real_tmux_socket, "respawn-pane", "-k", "-t", candidate.panes[0].pane_id, "sh", "-c", "read -r _"
    )
    assert respawned.returncode == 0, respawned.stderr

    assert not adapter.fence_and_kill(candidate.session_id, fingerprint)
    assert _tmux_run(real_tmux_socket, "has-session", "-t", candidate.session_id).returncode == 0


@pytest.mark.real_tmux
def test_given_pane_respawned_and_dead_again_before_fence_when_fence_runs_then_session_survives(
    real_tmux_socket: str,
):
    """A second death of the same pane is a different pane life, and the fence must see it.

    tmux 3.8 no longer formats a dead pane's pid, so on that version the pid cannot tell
    the two deaths apart; the death time can. The pause makes the second death land in
    a later second than the first, which is the resolution tmux reports it in.
    """
    _create_dead_managed_session(real_tmux_socket, "fence-second-death")
    adapter = SubprocessTmuxAdapter(("tmux", "-S", real_tmux_socket))
    candidate = adapter.sessions()[0]
    fingerprint = adapter.capture_fingerprint(candidate)
    assert fingerprint is not None, _fingerprint_diagnostic(real_tmux_socket, candidate)
    time.sleep(1.1)
    respawned = _tmux_run(real_tmux_socket, "respawn-pane", "-k", "-t", candidate.panes[0].pane_id, "true")
    assert respawned.returncode == 0, respawned.stderr
    _wait_for_dead_pane(real_tmux_socket, candidate.session_id)

    assert not adapter.fence_and_kill(candidate.session_id, fingerprint)
    assert _tmux_run(real_tmux_socket, "has-session", "-t", candidate.session_id).returncode == 0


def _expand_tmux_format(template: str, scope: dict[str, object]) -> str:
    """Expand the subset of tmux's format language the adapter uses: plain variables and
    the ``#{W:...}`` window and ``#{P:...}`` pane loops."""
    out: list[str] = []
    index = 0
    while index < len(template):
        if not template.startswith("#{", index):
            out.append(template[index])
            index += 1
            continue
        depth, end = 1, index + 2
        while depth:
            if template.startswith("#{", end):
                depth, end = depth + 1, end + 2
                continue
            depth -= template[end] == "}"
            end += 1
        body = template[index + 2 : end - 1]
        if body[:2] in {"W:", "P:"}:
            children = scope["windows" if body[0] == "W" else "panes"]
            assert isinstance(children, list)
            out.extend(_expand_tmux_format(body[2:], {**scope, **child}) for child in children)
        else:
            out.append(str(scope.get(body, "")))
        index = end
    return "".join(out)


class _Tmux38Server:
    """A tmux 3.8 server at the subprocess boundary.

    tmux 3.8's ``format_cb_pane_pid`` prints the pid only while the pane's pty is open
    (``wp->fd != -1``); 3.7 printed it for any pane. So a dead pane, and a pane whose pty
    closed before tmux reaped its child, both list an empty ``#{pane_pid}``.
    ``#{pane_dead_time}`` is set only once tmux has reaped the child and kept the pane.
    """

    def __init__(self) -> None:
        self.sessions: list[dict[str, object]] = []

    def add_session(self, number: int, *, pid: int, pty_open: bool, reaped: bool, died_at: int = 1_700_000_000):
        pane = {
            "pane_id": f"%{number}",
            "pane_pid": str(pid) if pty_open else "",
            "pane_dead": "1" if reaped and not pty_open else "0",
            "pane_dead_time": str(died_at) if reaped and not pty_open else "",
        }
        window = {"window_id": f"@{number}", "panes": [pane]}
        self.sessions.append(
            {
                "session_id": f"${number}",
                "session_name": f"test-session-{number}",
                "@ai_cli_session_generation": f"generation-{number}",
                "session_attached": "0",
                "windows": [window],
            }
        )

    def session_ids(self) -> list[str]:
        return [str(session["session_id"]) for session in self.sessions]

    def _session(self, session_id: str) -> dict[str, object]:
        return next(session for session in self.sessions if session["session_id"] == session_id)

    def run(self, argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        command = argv[1]
        if command == "list-panes":
            template = argv[-1]
            lines = [
                _expand_tmux_format(template, {**session, **window, **pane})
                for session in self.sessions
                for window in session["windows"]  # type: ignore[union-attr]
                for pane in window["panes"]
            ]
            return subprocess.CompletedProcess(argv, 0, stdout="".join(f"{line}\n" for line in lines), stderr="")
        if command == "display-message":
            expanded = _expand_tmux_format(argv[-1], self._session(argv[-2]))
            return subprocess.CompletedProcess(argv, 0, stdout=f"{expanded}\n", stderr="")
        if command == "if-shell":
            session_id, predicate = argv[4], argv[5]
            template, expected = predicate.removeprefix("#{==:").removesuffix("}").rsplit(",", 1)
            if _expand_tmux_format(template, self._session(session_id)) == expected:
                self.sessions.remove(self._session(session_id))
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="__ai_cli_fence_mismatch__\n", stderr="")
        raise AssertionError(f"unexpected tmux call {argv!r}")


def _stale_heartbeats(state_home: Path, server: _Tmux38Server) -> None:
    for session in server.sessions:
        assert write_heartbeat(
            state_home,
            str(session["session_name"]),
            str(session["@ai_cli_session_generation"]),
            boot_generation="boot-1",
            monotonic_clock=lambda: 1.0,
            wall_clock=lambda: 1.0,
        )


def _tmux38_reaper(state_home: Path, probe: ProcessProbe) -> StaleSessionReaper:
    return StaleSessionReaper(
        {"stale_session_reaper": {"mode": "reap", "stale_after_seconds": 60}},
        state_home=state_home,
        tmux=SubprocessTmuxAdapter(),
        process_probe=probe,
        boot_generation=lambda: "boot-1",
        monotonic_clock=lambda: 1000.0,
    )


def test_given_tmux_38_dead_pane_without_a_pid_when_reaper_evaluates_then_it_reaps_it_and_decides_the_rest(
    reaper_state: Path,
):
    server = _Tmux38Server()
    server.add_session(1, pid=9001, pty_open=False, reaped=True)
    server.add_session(2, pid=9002, pty_open=True, reaped=False)
    _stale_heartbeats(reaper_state, server)
    probe = _Probe({9002: (True, "S", ProcessIdentity("procfs", 2))})

    with patch("ai_cli.stale_session_reaper.subprocess.run", side_effect=server.run):
        killed = _tmux38_reaper(reaper_state, probe).evaluate_once()

    assert killed == ["$1"]
    assert server.session_ids() == ["$2"]


def test_given_tmux_38_pane_without_a_pid_that_is_not_dead_when_reaper_evaluates_then_it_survives_and_others_are_reaped(
    reaper_state: Path,
):
    """A pane whose pty closed before tmux reaped its child has no pid and is not dead.

    Its process may still be running, so nothing about it can authorise a kill; the
    session is preserved, and a dead session beside it is still reaped.
    """
    server = _Tmux38Server()
    server.add_session(1, pid=9001, pty_open=False, reaped=False)
    server.add_session(2, pid=9002, pty_open=False, reaped=True)
    _stale_heartbeats(reaper_state, server)

    with patch("ai_cli.stale_session_reaper.subprocess.run", side_effect=server.run):
        killed = _tmux38_reaper(reaper_state, _Probe({})).evaluate_once()

    assert killed == ["$2"]
    assert server.session_ids() == ["$1"]


@pytest.mark.real_tmux
def test_given_hostile_generation_token_when_fence_fingerprint_is_captured_then_session_is_preserved(
    real_tmux_socket: str,
):
    _create_dead_managed_session(real_tmux_socket, "fence-hostile")
    hostile = "bad,#{==:1,1}"
    assert (
        _tmux_run(
            real_tmux_socket, "set-option", "-t", "fence-hostile", "@ai_cli_session_generation", hostile
        ).returncode
        == 0
    )
    adapter = SubprocessTmuxAdapter(("tmux", "-S", real_tmux_socket))
    candidate = adapter.sessions()[0]

    assert adapter.capture_fingerprint(candidate) is None
    assert _tmux_run(real_tmux_socket, "has-session", "-t", candidate.session_id).returncode == 0


def test_given_valid_fingerprint_when_atomic_fence_runs_then_it_uses_one_argv_if_shell_command():
    fingerprint = "$1|generation-token|0|@1[%1=9001=1=1700000000;]"
    adapter = SubprocessTmuxAdapter()
    expected = [
        "tmux",
        "if-shell",
        "-F",
        "-t",
        "$1",
        # Built from the production constant rather than copied. A second copy of this
        # format is how it could change -- as it did, dropping an unsupported sort
        # argument -- while a test kept asserting the old spelling and said nothing
        # about the platform consequence.
        f"#{{==:{_TMUX_FINGERPRINT_FORMAT},{fingerprint}}}",
        "kill-session -t '$1'",
        "display-message -p __ai_cli_fence_mismatch__",
    ]
    with patch(
        "ai_cli.stale_session_reaper.subprocess.run",
        return_value=subprocess.CompletedProcess(expected, 0, stdout="", stderr=""),
    ) as run:
        assert adapter.fence_and_kill("$1", fingerprint)

    run.assert_called_once_with(expected, capture_output=True, text=True, check=False)


def test_given_stale_generation_matched_heartbeat_and_ended_panes_when_revalidated_then_kills_exact_id(
    reaper_state: Path, candidate: SessionCandidate
):
    assert write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1.0,
        wall_clock=lambda: 1.0,
    )
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (False, None, None)})

    assert _reaper(reaper_state, tmux, probe).evaluate_once() == ["$1"]
    assert tmux.kills == ["$1"]
    assert not heartbeat_path(reaper_state, candidate.session_name, candidate.generation_token).exists()


def test_given_live_pane_when_heartbeat_is_stale_then_preserves_session(
    reaper_state: Path, candidate: SessionCandidate
):
    write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1,
    )
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (True, "S", ProcessIdentity("procfs", 1))})

    assert _reaper(reaper_state, tmux, probe).evaluate_once() == []
    assert tmux.kills == []


def test_given_fresh_heartbeat_when_pane_has_ended_then_preserves_session(
    reaper_state: Path, candidate: SessionCandidate
):
    write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 999,
    )
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (False, None, None)})

    assert _reaper(reaper_state, tmux, probe).evaluate_once() == []
    assert tmux.kills == []


def test_given_held_generation_lease_when_other_gates_pass_then_preserves_session(
    reaper_state: Path, candidate: SessionCandidate
):
    write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1,
    )
    lease = generation_lease_path(reaper_state, candidate.session_name, candidate.generation_token)
    lease.parent.mkdir(parents=True)
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (False, None, None)})

    with portalocker.Lock(str(lease), mode="a+", timeout=0, flags=portalocker.LOCK_EX | portalocker.LOCK_NB):
        assert _reaper(reaper_state, tmux, probe).evaluate_once() == []
    assert tmux.kills == []


def test_given_unknown_zombie_identity_when_heartbeat_is_stale_then_preserves_session(
    reaper_state: Path, candidate: SessionCandidate
):
    write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1,
    )
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (True, "Z", None)})

    assert _reaper(reaper_state, tmux, probe).evaluate_once() == []
    assert tmux.kills == []


def test_given_real_pid_with_changed_identity_during_revalidation_then_evaluator_preserves_session(
    reaper_state: Path, candidate: SessionCandidate
):
    """A controlled reuse mutation must reject a real live process boundary."""
    process = spawn_owned_sleeper()

    class IdentityChangesDuringRevalidation(ProcessProbe):
        ended_states = frozenset({"Z"})
        abandoned_states = ended_states

        def __init__(self) -> None:
            self.calls = 0

        def is_present(self, pid: int) -> bool:
            return pid == process.pid

        def state(self, pid: int) -> str | None:
            return "Z" if pid == process.pid else None

        def capture_identity(self, pid: int) -> ProcessIdentity | None:
            assert pid == process.pid
            identity = PsutilProbe().capture_identity(pid)
            assert identity is not None
            self.calls += 1
            if self.calls == 1:
                return identity
            return ProcessIdentity(identity.backend, identity.marker + 1)

        def start_time_match(self, pid: int, recorded: object):  # type: ignore[no-untyped-def]
            raise AssertionError("not used by the reaper")

        def end_process(self, pid: int, timeout: float = 5.0) -> bool:
            raise AssertionError("the reaper has no process-kill authority")

        def manual_end_hint(self, pid: int) -> str:
            return ""

    reused_candidate = SessionCandidate(
        candidate.session_id,
        candidate.session_name,
        candidate.generation_token,
        (Pane(candidate.panes[0].pane_id, process.pid),),
    )
    try:
        assert write_heartbeat(
            reaper_state,
            reused_candidate.session_name,
            reused_candidate.generation_token,
            boot_generation="boot-1",
            monotonic_clock=lambda: 1,
        )
        tmux = _ControlledTmux([reused_candidate])

        assert _reaper(reaper_state, tmux, IdentityChangesDuringRevalidation()).evaluate_once() == []
        assert tmux.kills == []
    finally:
        reap(process)


def test_given_token_or_name_mismatch_when_heartbeat_is_stale_then_preserves_session(
    reaper_state: Path, candidate: SessionCandidate
):
    write_heartbeat(
        reaper_state, candidate.session_name, "foreign-generation", boot_generation="boot-1", monotonic_clock=lambda: 1
    )
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (False, None, None)})

    assert _reaper(reaper_state, tmux, probe).evaluate_once() == []
    assert tmux.kills == []


def test_given_observe_mode_when_every_reap_gate_passes_then_does_not_kill(
    reaper_state: Path, candidate: SessionCandidate
):
    write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1,
    )
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (False, None, None)})

    assert _reaper(reaper_state, tmux, probe, mode="observe").evaluate_once() == []
    assert tmux.kills == []


@pytest.mark.parametrize(
    "settings",
    [
        {"mode": "unsafe", "stale_after_seconds": 60},
        {"mode": "observe", "stale_after_seconds": 0},
    ],
)
def test_given_invalid_reaper_configuration_when_evaluated_then_logs_and_preserves_all_sessions(
    reaper_state: Path, candidate: SessionCandidate, caplog: pytest.LogCaptureFixture, settings: dict[str, object]
):
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (False, None, None)})
    reaper = StaleSessionReaper(
        {"stale_session_reaper": settings},
        state_home=reaper_state,
        tmux=tmux,
        process_probe=probe,
    )

    assert reaper.evaluate_once() == []
    assert tmux.kills == []
    assert "configuration_invalid" in caplog.text


def test_given_reaper_configuration_is_absent_when_every_gate_passes_then_observes_without_killing(
    reaper_state: Path, candidate: SessionCandidate, caplog: pytest.LogCaptureFixture
):
    assert write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1,
    )
    tmux = _ControlledTmux([candidate])
    probe = _Probe({9001: (False, None, None)})
    reaper = StaleSessionReaper(
        {},
        state_home=reaper_state,
        tmux=tmux,
        process_probe=probe,
        boot_generation=lambda: "boot-1",
        monotonic_clock=lambda: 1000,
    )

    assert reaper.evaluate_once() == []
    assert tmux.kills == []
    assert "mode_observe" in caplog.text


def test_given_first_candidate_is_killed_when_second_candidate_raises_then_first_kill_remains_and_second_is_preserved(
    reaper_state: Path,
    caplog: pytest.LogCaptureFixture,
):
    first = SessionCandidate("$1", "session-1", "generation-1", (Pane("%1", 9001),))
    second = SessionCandidate("$2", "session-2", "generation-2", (Pane("%2", 9002),))
    for item in (first, second):
        assert write_heartbeat(
            reaper_state,
            item.session_name,
            item.generation_token,
            boot_generation="boot-1",
            monotonic_clock=lambda: 1,
        )

    class CandidateErrorReaper(StaleSessionReaper):
        def _evaluate_candidate(self, item: SessionCandidate) -> bool:
            if item.session_id == second.session_id:
                raise RuntimeError("malformed candidate")
            return super()._evaluate_candidate(item)

    tmux = _ControlledTmux([first, second])
    probe = _Probe({9001: (False, None, None), 9002: (False, None, None)})
    reaper = CandidateErrorReaper(
        {"stale_session_reaper": {"mode": "reap", "stale_after_seconds": 60}},
        state_home=reaper_state,
        tmux=tmux,
        process_probe=probe,
        boot_generation=lambda: "boot-1",
        monotonic_clock=lambda: 1000,
    )

    assert reaper.evaluate_once() == [first.session_id]
    assert tmux.kills == [first.session_id]
    assert heartbeat_path(reaper_state, second.session_name, second.generation_token).exists()
    assert "candidate_error" in caplog.text


def test_given_reaper_run_when_an_interval_completes_then_sleeps_for_sixty_seconds(tmp_path: Path):
    class Reaper(StaleSessionReaper):
        def evaluate_once(self) -> list[str]:
            return []

    def stop_after_first_interval(seconds: float) -> None:
        assert seconds == 60
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_stale_session_reaper(
            {},
            state_home=tmp_path,
            reaper_factory=lambda config, **kwargs: Reaper(config, **kwargs),
            sleep=stop_after_first_interval,
        )


def test_given_procfs_and_psutil_processes_when_identity_is_captured_then_values_are_backend_specific(tmp_path: Path):
    proc_dir = tmp_path / "proc"
    stat = proc_dir / "42" / "stat"
    stat.parent.mkdir(parents=True)
    stat.write_text("42 (worker) S " + " ".join(str(value) for value in range(4, 22)) + " 777\n")

    procfs_identity = ProcfsProbe(proc_dir).capture_identity(42)
    psutil_identity = PsutilProbe().capture_identity(os.getpid())

    assert procfs_identity == ProcessIdentity("procfs", 777)
    assert psutil_identity is not None
    assert psutil_identity.backend == "psutil"
    assert psutil_identity != procfs_identity


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="requires POSIX pass_fds and shared open-file-description lock semantics",
)
def test_given_shell_held_descriptor_when_python_lock_helper_exits_then_lease_remains_held(tmp_path: Path):
    lease_path = tmp_path / "generation.lock"
    descriptor = os.open(lease_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from ai_cli.main import _handle_internal; _handle_internal(['acquire-generation-lease', sys.argv[1]])",
                str(descriptor),
            ],
            pass_fds=(descriptor,),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        with pytest.raises(portalocker.exceptions.LockException):
            with portalocker.Lock(
                str(lease_path), mode="a+", timeout=0, flags=portalocker.LOCK_EX | portalocker.LOCK_NB
            ):
                pass
    finally:
        os.close(descriptor)

    with portalocker.Lock(str(lease_path), mode="a+", timeout=0, flags=portalocker.LOCK_EX | portalocker.LOCK_NB):
        pass


BASH32_ENV_VAR = "AI_CLI_TEST_BASH32"


def _bash32_shell() -> str:
    """The bash 3.2 binary named by ``AI_CLI_TEST_BASH32``, or skip.

    macOS ships bash 3.2 as ``/bin/bash``, and bash 3.2 drops a SIGINT that
    arrives during a foreground command where bash 5 and zsh handle it. Linux CI
    builds bash 3.2 and points this variable at it so that regression is caught
    off macOS too.
    """
    shell = os.environ.get(BASH32_ENV_VAR, "")
    if not shell:
        pytest.skip(f"{BASH32_ENV_VAR} is unset; set it to a bash 3.2 binary to run the bash 3.2 lane")
    if not (Path(shell).is_file() and os.access(shell, os.X_OK)):
        pytest.skip(f"{BASH32_ENV_VAR}={shell} is not an executable file")
    result = subprocess.run(
        [shell, "--version"], capture_output=True, text=True, check=False, timeout=_PROCESS_WAIT_SECONDS
    )
    first_line = result.stdout.splitlines()[0] if result.stdout else ""
    if result.returncode != 0 or "version 3.2." not in first_line:
        pytest.skip(f"{BASH32_ENV_VAR}={shell} does not report bash 3.2: {first_line or result.stderr.strip()}")
    return shell


@pytest.fixture(params=("bash", "zsh", "bash3.2"))
def supported_session_shell(request: pytest.FixtureRequest) -> str:
    """Run each signal regression under every supported installed shell."""
    if os.name == "nt" or not hasattr(signal, "SIGWINCH"):
        pytest.skip("generated tmux session signals require a POSIX shell")
    if request.param == "bash3.2":
        return _bash32_shell()
    shell = shutil.which(request.param)
    if shell is None:
        pytest.skip(f"{request.param} is not installed")
    return shell


@pytest.fixture
def real_supervisor_shell() -> str:
    shell = posix_shell.bash()
    if shell is None:
        pytest.skip("bash is required for real supervisor continuity coverage")
    return shell


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o700)


def _zsh_rc_free_home(tmp_path: Path) -> Path:
    """An empty directory to point ``ZDOTDIR`` at, so zsh loads no rc file.

    Scrubbing this at the process boundary is what makes the stub binaries in
    ``bin_dir`` actually win. **zsh sources ``.zshenv`` on every
    invocation, including a non-interactive script** — unlike bash, which sources
    nothing for a non-interactive shell. On a machine whose ``~/.zshenv`` re-exports
    ``PATH`` with ``~/.local/bin`` prepended, that silently moved the REAL ``ai``
    ahead of the harness stub, so the generated script called the real CLI, the stub
    never recorded anything, and the assertion failed on a file that was never
    written.

    It bit both shell legs, not just the zsh one, because the heartbeat ticker and
    the child are always launched under ``resolve_session_shell()``'s choice (zsh
    where present) regardless of which shell runs the supervisor. It also passed on
    CI while failing on a developer Mac, because a CI runner has no such
    ``~/.zshenv`` to inherit — the exact shape of a test that is green only where
    nobody has configured anything.

    ``ZDOTDIR`` is used rather than ``zsh -f``: the shell invocation belongs to the
    generated script (production code), so the fix has to live in the environment the
    harness controls, not in an argv the harness does not own.
    """
    zdotdir = tmp_path / "zdotdir"
    zdotdir.mkdir(exist_ok=True)
    return zdotdir


def _write_isolated_tmux_wrapper(path: Path) -> None:
    tmux_binary = shutil.which("tmux")
    # Deliberately an assertion and not a skip: the test below is one of the three that
    # treat tmux as guaranteed. The message therefore has to name the
    # missing binary AND what to do about it, because a reader who sees only a failure
    # here has no reason to suspect provisioning.
    assert tmux_binary is not None, f"tmux binary not available on PATH. {TMUX_REQUIRED_REMEDY}"
    _write_executable(
        path,
        f'#!/bin/sh\nexec {shlex.quote(tmux_binary)} -S "$AI_CLI_TEST_TMUX_SOCKET" "$@"\n',
    )


@pytest.mark.real_tmux
@pytest.mark.skipif(
    os.name != "posix",
    reason="the wrapper is a #!/bin/sh script, which Windows cannot execute (WinError 193)",
)
def test_given_isolated_tmux_wrapper_when_path_starts_with_its_directory_then_it_executes_system_tmux(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_isolated_tmux_wrapper(bin_dir / "tmux")

    result = subprocess.run(
        [str(bin_dir / "tmux"), "-V"],
        env={
            **os.environ,
            "AI_CLI_TEST_TMUX_SOCKET": str(tmp_path / "socket"),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=_PROCESS_WAIT_SECONDS,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("tmux ")


def _wait_for_path(path: Path, process: subprocess.Popen[str], timeout: float | None = None) -> None:
    owned = _SPAWNED_SUPERVISORS.get(process.pid)
    started = time.monotonic()
    budget = _PROCESS_WAIT_SECONDS if timeout is None else timeout
    deadline = started + budget
    while time.monotonic() < deadline:
        if owned is not None:
            owned.note_tree(throttle=True)
        # The writer creates the file before it writes, so an empty file is not ready yet.
        if path.exists() and path.stat().st_size:
            if owned is not None:
                owned.note_tree()
            return
        if process.poll() is not None:
            stdout, stderr = _communicate_supervisor(process)
            pytest.fail(f"supervisor exited before its child was ready: {stdout!r} {stderr!r}")
        time.sleep(0.02)
    elapsed = time.monotonic() - started
    pytest.fail(f"supervisor child did not become ready after {elapsed:.2f}s (budget {budget:.2f}s)")


def _communicate_supervisor(process: subprocess.Popen[str]) -> tuple[str, str]:
    owned = _SPAWNED_SUPERVISORS.get(process.pid)
    if owned is not None:
        owned.note_tree()
    if process.stdout is None:
        process.wait(timeout=_PROCESS_WAIT_SECONDS)
        return "", ""
    return process.communicate(timeout=_PROCESS_WAIT_SECONDS)


class _OwnedSupervisor:
    """A started supervisor, and every process group and session its tree was seen in.

    The root's own pid names the session and group it was started in. The rest are
    learned while the root is alive, because the tree leaves them: the child under a
    terminal calls ``setpgrp()``, ``script`` puts the supervisor in a session of its
    own, and the heartbeat ticker calls ``setsid()``. Once the root has exited, its
    remaining members are reparented to init and only these ids still reach them.

    An id alone is not ownership: once every process in a group has exited, its id is
    free for an unrelated process to take as its pid. So each member seen is recorded
    by pid AND create time, and a group or session is killed only while it still holds
    a live recorded member. One with none left is a reuse, and is left alone.
    """

    _NOTE_INTERVAL = 0.5

    def __init__(self, process: subprocess.Popen[str], started: float) -> None:
        self.process = process
        self.started = started
        self.groups = {process.pid}
        self.sessions = {process.pid}
        self.members: dict[int, float] = {}
        with contextlib.suppress(psutil.Error):
            self.members[process.pid] = psutil.Process(process.pid).create_time()
        self._noted_at = 0.0

    def note_tree(self, *, throttle: bool = False) -> None:
        if throttle and time.monotonic() - self._noted_at < self._NOTE_INTERVAL:
            return
        self._noted_at = time.monotonic()
        if self.process.poll() is not None:
            return
        with contextlib.suppress(psutil.Error):
            for member in psutil.Process(self.process.pid).children(recursive=True):
                with contextlib.suppress(OSError, psutil.Error):
                    created = member.create_time()
                    group, session = os.getpgid(member.pid), os.getsid(member.pid)
                    self.members[member.pid] = created
                    self.groups.add(group)
                    self.sessions.add(session)

    def _live_groups(self) -> set[int]:
        """The groups of live processes sharing a group or session with a live recorded member."""
        candidates = []
        for pid in psutil.pids():
            try:
                group, session = os.getpgid(pid), os.getsid(pid)
                if group not in self.groups and session not in self.sessions:
                    continue
                created = psutil.Process(pid).create_time()
            except (OSError, psutil.Error):
                continue
            if created >= self.started:
                candidates.append((group, session, self.members.get(pid) == created))
        owned_groups = {group for group, _, recorded in candidates if recorded}
        owned_sessions = {session for _, session, recorded in candidates if recorded}
        found = {group for group, session, _ in candidates if group in owned_groups or session in owned_sessions}
        return found - {os.getpgrp(), os.getsid(0)}

    def reap(self) -> None:
        if self.process.poll() is None:
            self.note_tree()
            with contextlib.suppress(Exception):
                reap_tree(self.process)
        deadline = time.monotonic() + _PROCESS_WAIT_SECONDS
        while (groups := self._live_groups()) and time.monotonic() < deadline:
            for group in groups:
                with contextlib.suppress(OSError):
                    os.killpg(group, signal.SIGKILL)
            time.sleep(0.05)
        with contextlib.suppress(Exception):
            self.process.wait(timeout=_PROCESS_WAIT_SECONDS)


_SPAWNED_SUPERVISORS: dict[int, _OwnedSupervisor] = {}


@pytest.fixture(autouse=True)
def _reap_leaked_supervisors() -> Iterator[None]:
    """Kill every supervisor tree ``_start_generated_supervisor`` started, whatever the test did.

    A test's own teardown is its last line, ``_finish_supervisor``, so a failed
    assertion or an expired wait anywhere before it skips that line. This finalizer
    runs regardless. It also covers a supervisor that has ALREADY
    exited by teardown, which the first version skipped: its child, in
    a group of its own, was left running under init, and 46 such processes from
    earlier runs were found still looping hours later. So the reap goes by the groups
    and sessions noted while the tree was alive, not through the root.
    """
    yield
    while _SPAWNED_SUPERVISORS:
        _, owned = _SPAWNED_SUPERVISORS.popitem()
        owned.reap()


_CHILD_SPAWNED = "        _child_pid=$!\n"


def _require_script() -> str:
    script_bin = shutil.which("script")
    if script_bin is None:
        pytest.skip("script(1) unavailable on PATH; install the package providing it (e.g. util-linux-script)")
    return script_bin


def _start_generated_supervisor(
    tmp_path: Path,
    shell: str,
    *,
    terminal_pgid: str = "123",
    supervisor_pgid: str = "123",
    lease_acquired: bool = True,
    is_remote: bool = False,
    child_body: str | None = None,
    terminal: bool = False,
    fast_heartbeat: bool = False,
    child_group_delay: float = 0,
    pseudo_terminal: bool = False,
    extra_commands: dict[str, str] | None = None,
    stdin_fd: int | None = None,
    promotion_budget_seconds: float = 30,
    wait_for_child_ready: bool = True,
    after_child_spawn: str = "",
) -> tuple[subprocess.Popen[str], Path, Path]:
    """Start the generated supervisor with controlled external session commands."""
    # Decide the host-capability question BEFORE building anything. This used to
    # sit ~60 lines down, after a bin directory, three log paths and several
    # generated executables had been written, so a host without `script` paid for
    # all of it and then skipped.
    # `which` builds nothing, so hoisting it is free and cannot leak.
    script_bin = _require_script() if pseudo_terminal else None

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    event_log = tmp_path / "events.log"
    heartbeat_log = tmp_path / "heartbeats.log"
    child_ready = tmp_path / "child-ready"
    _make_idle_fifo(child_ready)
    _write_executable(
        bin_dir / "tmux",
        "#!/bin/sh\n"
        '[ -z "${AI_CLI_TEST_TMUX_EVENTS:-}" ] || printf "%s\\n" "$*" >> "$AI_CLI_TEST_TMUX_EVENTS"\n'
        'if [ "$1" = "display-message" ] && [ "$2" = "-p" ]; then\n'
        "  printf '%s\\n' '$1'\n"
        "fi\n"
        "exit 0\n",
    )
    _write_executable(
        bin_dir / "ai",
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ] && [ "$2" = _sequence ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        'if [ "$1" = "internal" ] && [ "$2" = "acquire-generation-lease" ]; then\n'
        '  [ "${AI_CLI_TEST_LEASE_ACQUIRED:-0}" = "1" ] && exit 0\n'
        "  exit 1\n"
        "fi\n"
        'if [ "$1" = "internal" ] && [ "$2" = "publish-heartbeat" ]; then\n'
        '  printf "heartbeat\\n" >> "$AI_CLI_TEST_HEARTBEATS"\n'
        "fi\n"
        "exit 0\n",
    )
    _write_executable(
        bin_dir / "ps",
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *tpgid=*) printf " %s\\n" "$AI_CLI_TEST_TERMINAL_PGID" ;;\n'
        '  *pgid=*) printf " %s\\n" "$AI_CLI_TEST_SUPERVISOR_PGID" ;;\n'
        '  *) exec /bin/ps "$@" ;;\n'
        "esac\n",
    )
    for command, body in (extra_commands or {}).items():
        _write_executable(bin_dir / command, body)

    state_home = tmp_path / "state"
    sessions_dir = state_home / "ai-cli-utils" / "sessions"
    sessions_dir.mkdir(parents=True)
    child_script = (
        child_body
        # Traps FIRST, then the ready file. The ready file is the only
        # signal every caller here has that the child may be signalled, so it must not
        # be published until the child can actually observe a signal. Written the other
        # way round it leaves a window in which the child is "ready" but still carries
        # the DEFAULT dispositions -- and the default for TERM and INT is to die
        # silently. A signal landing in that window kills the child without writing the
        # event the test is about to assert on, the supervisor then finds no child to
        # relay to and exits 0, and the test fails as "supervisor exited before its
        # child was ready" with an empty event log, blaming the supervisor for a race
        # in this harness. Measured directly: with a delay between the two statements
        # the child exits on signal -15 and never writes the event; with this order it
        # exits 0 and the event is always there.
        or f"""#!{shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  trap 'printf "TERM\\n" >> "$AI_CLI_TEST_EVENTS"; sleep 0.4; exit 77' TERM
  trap 'printf "INT\\n" >> "$AI_CLI_TEST_EVENTS"' INT
  trap 'printf "WINCH\\n" >> "$AI_CLI_TEST_EVENTS"' WINCH
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    )
    _write_executable(sessions_dir / "test-session.sh", child_script)
    supervisor = tmp_path / "supervisor.sh"
    script = get_engine_script("c", "session-1", "test-session", "test-", "myproject", is_remote=is_remote)
    if child_group_delay:
        script = script.replace(
            "import os, signal, sys;",
            "import os, signal, sys, time;",
        ).replace(
            "os.setpgrp()",
            f"time.sleep({child_group_delay}) or os.setpgrp()",
        )
    if fast_heartbeat:
        script = script.replace("sleep 30 || exit 0", "sleep 0.05 || exit 0")
    # Production's 30 s, scaled with host load. The promotion-failure tests pass 10 s
    # (docs/bugs/terminal-promotion-failure-hang.md), so a promotion that can never succeed
    # gives up sooner, still scaled so the child reports its group first and the failure is
    # the "could not promote" one they assert.
    script = _with_promotion_budget(script, promotion_budget_seconds)
    if after_child_spawn:
        # Shell run between the child's spawn and its promotion: the gap a descheduled
        # supervisor leaves on a loaded host. Asserted, so a moved line fails loudly.
        assert script.count(_CHILD_SPAWNED) == 1, "the child spawn line moved; update this harness"
        script = script.replace(_CHILD_SPAWNED, f"{_CHILD_SPAWNED}{after_child_spawn}\n")
    supervisor.write_text(script, encoding="utf-8")
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "ZDOTDIR": str(_zsh_rc_free_home(tmp_path)),
        "XDG_STATE_HOME": str(state_home),
        "AI_CLI_TEST_CHILD_READY": str(child_ready),
        "AI_CLI_TEST_EVENTS": str(event_log),
        "AI_CLI_TEST_HEARTBEATS": str(heartbeat_log),
        "AI_CLI_TEST_TMUX_EVENTS": str(tmp_path / "tmux-events.log"),
        "AI_CLI_TEST_SUPERVISOR_PGID": supervisor_pgid,
        "AI_CLI_TEST_TERMINAL_PGID": terminal_pgid,
        "AI_CLI_TEST_LEASE_ACQUIRED": str(int(lease_acquired)),
    }
    command = [shell, *(["-o", "NO_BG_NICE"] if Path(shell).name == "zsh" else []), str(supervisor)]
    if pseudo_terminal:
        # Resolved and skip-checked at the top of this function, so by here it is
        # known good; re-probing would just be a second PATH lookup.
        assert script_bin is not None
        if sys.platform == "darwin":
            # BSD script: `script [-q] file [command ...]` — the trailing words
            # are the command and are not re-parsed as script's own options.
            command = [script_bin, "-q", "/dev/null", *command]
        else:
            # util-linux script has NO trailing-command form; the command must go
            # through `-c`. Measured on util-linux 2.39.3: passing it as trailing
            # words let script consume the SHELL's `-o NO_BG_NICE` as its own
            # `--output-limit`, and it died with "failed to parse output limit
            # size: 'NO_BG_NICE'" before the supervisor ever started. The test
            # then reported "supervisor exited before its child was ready",
            # blaming the code under test for an argv-parsing collision in its
            # own harness.
            command = [script_bin, "-q", "-c", shlex.join(command), "/dev/null"]
    if stdin_fd is not None:
        stdin_value: int | None = stdin_fd
    else:
        stdin_value = subprocess.PIPE if terminal else None
    # Create times are compared against this, so allow for their one-second resolution.
    started = time.time() - 1
    process = subprocess.Popen(
        command,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=stdin_value,
        start_new_session=True,
    )
    _SPAWNED_SUPERVISORS[process.pid] = _OwnedSupervisor(process, started)
    if wait_for_child_ready:
        # The wait is _PROCESS_WAIT_SECONDS, which scales with host load. Every test through here
        # starts a REAL supervisor, and a reload test starts two children in sequence. A fixed
        # 15 s and then a fixed 45 s both failed on wall clock rather than on the promotion
        # defect the wait exists to catch: on a host where each exec costs about a second, one
        # child took over 45 s to become ready. A child that genuinely is left STOPPED never
        # writes its ready file at all, so a longer budget still fails -- only later.
        _wait_for_path(child_ready, process)
    return process, event_log, heartbeat_log


def _finish_supervisor(process: subprocess.Popen[str]) -> tuple[str, str]:
    owned = _SPAWNED_SUPERVISORS.pop(process.pid, None)
    try:
        if owned is not None:
            owned.note_tree()
        if process.poll() is None:
            os.kill(process.pid, signal.SIGTERM)
        return _communicate_supervisor(process)
    finally:
        if owned is not None:
            owned.reap()


_READY_WRITE = '> "$AI_CLI_TEST_CHILD_READY"'
_EVENT_TRAP = re.compile(r"^[ \t]*trap .*AI_CLI_TEST_EVENTS", re.MULTILINE)


def _shell_literals() -> list[tuple[int, str]]:
    """Every string literal in this module, with interpolations collapsed.

    The child bodies are f-strings, so an interpolation splits the shell source
    across several AST constants. Rejoining a ``JoinedStr``'s parts preserves the
    statement ORDER, which is all the ordering guard below reads.
    """
    module = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    literals: list[tuple[int, str]] = []
    for node in ast.walk(module):
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "${...}"
                for part in node.values
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        literals.append((node.lineno, text))
    return literals


def test_given_a_child_body_that_traps_a_signal_when_inspected_then_the_trap_precedes_the_ready_file():
    """No child body may publish readiness before it can observe a signal.

    The ready file is the only evidence any caller here has that the child may be
    signalled, so publishing it while the child still carries the DEFAULT signal
    dispositions makes it a false witness: the default action for TERM and INT is
    to die silently, so a signal landing in that window kills the child without
    writing the event the test then asserts on. The supervisor finds no child left
    to relay to, exits 0, and the test fails as "supervisor exited before its child
    was ready" with an empty event log -- blaming the supervisor for a race in this
    harness. That is what made
    ``test_given_child_exits_during_term_relay_when_supervisor_receives_term_then_it_relays_only_once``
    intermittently red on the macOS job while the supervisor was behaving correctly.

    A bounded wait cannot fix this and none was missing: the test already waited
    for the right file, but the file meant "the child is running" when the test
    needed "the child can observe a signal". Ordering the trap first makes those
    the same instant, and this guard keeps them that way -- the whole class is one
    statement swap away from returning, in any of the bodies in this file.
    """
    # A set, because ast.walk yields an f-string and its own fragments, so one
    # offending body would otherwise be reported once per fragment it spans.
    offenders = set()
    for lineno, text in _shell_literals():
        if _READY_WRITE not in text:
            continue
        # The LAST write is when readiness is finally published; an earlier one can
        # belong to a deliberately trap-free generation that exits before it is
        # signalled, as in the child-restart bodies.
        ready_at = text.rindex(_READY_WRITE)
        offenders.update(
            f"line {lineno}: {match.group(0).strip()!r}"
            for match in _EVENT_TRAP.finditer(text)
            if match.start() > ready_at
        )

    assert not offenders, (
        "child body publishes $AI_CLI_TEST_CHILD_READY before installing its event trap, "
        "so a signal sent once the test sees the ready file can kill the child on its default "
        "disposition and lose the event: " + "; ".join(sorted(offenders))
    )


def _fixed_deadlines() -> list[str]:
    """Every wait in this module bounded by a literal number of seconds rather than a scaled one."""
    module = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(module):
        if isinstance(node, ast.keyword) and node.arg == "timeout":
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, int | float) and value.value > 0:
                found.append(f"line {value.lineno}: timeout={value.value!r}")
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            clock = node.left
            if (
                isinstance(clock, ast.Call)
                and isinstance(clock.func, ast.Attribute)
                and clock.func.attr == "monotonic"
                and isinstance(node.right, ast.Constant)
            ):
                found.append(f"line {node.lineno}: time.monotonic() + {node.right.value!r}")
    return found


def test_given_this_module_when_its_waits_are_inspected_then_none_is_bounded_by_a_fixed_number_of_seconds():
    """A wait on a real process must scale with host load.

    Each fixed bound here once passed alone and failed under load, a different test in
    each whole-module run: a 45 s ready wait, a 5 s restart poll and 60 and 90 s process
    waits all overran on a host where every exec cost about a second. _PROCESS_WAIT_SECONDS
    stretches with the measured load and still returns the moment its condition holds.
    """
    assert not _fixed_deadlines(), "use _PROCESS_WAIT_SECONDS instead: " + "; ".join(_fixed_deadlines())


def _run_supervisor_on_a_terminal_owned_elsewhere(
    tmp_path: Path,
    shell: str,
    *,
    timeout: float,
    extra_commands: dict[str, str] | None = None,
) -> tuple[int | None, str, str]:
    """Run the generated supervisor on a pty another session controls, so promotion always fails.

    Returns the exit status, or None if the supervisor was still running after *timeout*, and
    its output. A supervisor that times out is reaped with its whole tree: its
    child is in a group of its own, parked for a promotion that never comes, and killing only
    the supervisor reparents that child to init, where one was found still running five days
    later.
    """
    # Imported here, not at module scope. On Windows `import pty` pulls in
    # `tty`, which does `from termios import *`, and termios does not exist there -- so a
    # module-level import made this ENTIRE FILE fail to COLLECT on Windows with
    # `ModuleNotFoundError: No module named 'termios'`, taking all ~69 of its tests with
    # it, and tests/test_skip_hygiene.py with them (it imports this module). A
    # module-level `pytestmark` skip cannot help: collection imports the module before
    # any marker is consulted.
    import pty

    master_fd, initial_slave_fd = pty.openpty()
    slave_name = os.ttyname(initial_slave_fd)
    os.close(initial_slave_fd)

    owner_fd = os.open(slave_name, os.O_RDWR)
    owner = subprocess.Popen(
        [posix_shell.require_bash(), "-c", "echo owner-up; read -r _"],
        stdin=owner_fd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        text=True,
    )
    os.close(owner_fd)
    try:
        assert owner.stdout is not None
        owner.stdout.readline()  # blocks until the owner has claimed the terminal

        slave_fd = os.open(slave_name, os.O_RDWR)
        try:
            process, _, _ = _start_generated_supervisor(
                tmp_path,
                shell,
                stdin_fd=slave_fd,
                promotion_budget_seconds=10,
                wait_for_child_ready=False,
                extra_commands=extra_commands,
            )
        finally:
            os.close(slave_fd)

        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            reap_tree(process)
            stdout, stderr = process.communicate(timeout=_PROCESS_WAIT_SECONDS)
            return None, stdout, stderr
        return process.returncode, stdout, stderr
    finally:
        owner.kill()
        owner.wait(timeout=_PROCESS_WAIT_SECONDS)
        os.close(master_fd)


@pytest.mark.real_pty
def test_given_noncontrolling_terminal_when_promotion_fails_then_supervisor_exits_and_child_dies(
    tmp_path: Path, supported_session_shell: str
):
    """A foreground-promotion failure must not hang the supervisor forever.

    Two independent remote launches hung on a blank pane, ignored repeated
    Ctrl+C, and printed "could not promote child process group to terminal
    foreground" -- see docs/bugs/terminal-promotion-failure-hang.md. The child
    wrapper SIGSTOPs itself and waits for the supervisor to promote its
    process group before it execs into the real session. When promotion never
    succeeds, the former cleanup path sent only SIGTERM to that stopped child:
    a stopped process retains a pending SIGTERM without acting on it until it
    is continued, so ``_supervisor_wait_for_child``'s ``wait`` blocked forever
    on a child that could never die.

    Reproducing this does not need tmux or SSH: a pty that is a real terminal
    but never became this process's *controlling* terminal makes the actual
    ``tcsetpgrp`` syscall fail every time (ENOTTY), exactly like the reported
    hang, without mocking anything. Opening the slave with ``O_NOCTTY`` alone
    is not sufficient -- an interactive-capable shell that is itself a fresh
    session leader (via ``start_new_session=True``) auto-acquires any valid
    tty handed to it via job-control initialization the moment it starts,
    regardless of how an unrelated ancestor opened the underlying fd
    (confirmed against a real Linux host, Fedora, kernel 7.2.5, while writing
    this test: a bare non-shell child left the fd genuinely uncontrolled, but
    wrapping the identical fd in ``bash -c`` let it claim the terminal
    anyway). What is reliable is giving the pty's controlling-terminal slot
    to a *different* session first: a throwaway ``bash`` "owner" process is
    started as its own session leader and left running, which the kernel
    then refuses to let the supervisor's own (also fresh) session reclaim --
    ``os.tcsetpgrp`` on it fails deterministically with ENOTTY every time,
    exactly matching the production failure mode.
    """
    returncode, stdout, stderr = _run_supervisor_on_a_terminal_owned_elsewhere(
        tmp_path, supported_session_shell, timeout=_PROCESS_WAIT_SECONDS
    )
    assert returncode is not None, (
        f"supervisor never exited after a failed foreground promotion; stdout={stdout!r} stderr={stderr!r}"
    )

    # The message names the group it could not promote, because the supervisor now learns that
    # group from the child rather than assuming it is `$!`. Assert the stable half
    # of the wording; the trailing pgid is the useful part and varies per run.
    assert "could not promote the session shell's process group" in stderr, stderr
    assert "to the terminal foreground" in stderr, stderr
    assert returncode == 1, f"stdout={stdout!r} stderr={stderr!r}"


# Each promotion attempt is held this long. Production's attempt bound is 3000, so a loop bounded
# by count alone would retry for well over an hour, far past any wait this file allows, while a
# timed loop gives up once its budget has passed. That gap is what the regression below reads, so
# its wait can scale with host load without losing the distinction.
_SLOW_PROMOTION_ATTEMPT_SECONDS = 2


@pytest.mark.real_pty
def test_given_slow_promotion_attempts_when_promotion_keeps_failing_then_the_supervisor_gives_up_on_time(
    tmp_path: Path, supported_session_shell: str
):
    """The promotion retry budget is a length of time, not a number of attempts.

    Every attempt after the child reports its group starts a Python interpreter to call
    ``tcsetpgrp``. The loop bounded itself by counting attempts and assumed each costs its
    10 ms sleep, so "30 s" (3000 attempts) really meant 3000 interpreter starts. Measured on
    an unloaded macOS host, 20 attempts took 27.6 s, about 1.4 s each, which is why the test
    above, bounded to 20 attempts, timed out on a loaded machine with nothing on stderr yet:
    it was still retrying. At that rate production's 3000-attempt bound would hold a pane
    blank for over an hour before reporting a promotion it could never make.

    Here every attempt is made slow on purpose, the way a loaded host makes it slow, so a
    count-bounded loop needs over an hour and a timed one gives up soon after its budget.
    """
    real_python = shlex.quote(sys.executable)
    slow_promotion = (
        "#!/bin/sh\n"
        f'case "$*" in *"os.tcsetpgrp(0, pgid)"*) sleep {_SLOW_PROMOTION_ATTEMPT_SECONDS} ;; esac\n'
        f'exec {real_python} "$@"\n'
    )

    started = time.monotonic()
    returncode, stdout, stderr = _run_supervisor_on_a_terminal_owned_elsewhere(
        tmp_path,
        supported_session_shell,
        timeout=_PROCESS_WAIT_SECONDS,
        extra_commands={"python3": slow_promotion},
    )
    elapsed = time.monotonic() - started

    assert returncode is not None, (
        f"the supervisor was still retrying a failed promotion after {elapsed:.0f}s, so its retry "
        f"budget is counting attempts rather than time; stdout={stdout!r} stderr={stderr!r}"
    )
    assert "could not promote the session shell's process group" in stderr, stderr
    assert returncode == 1, f"stdout={stdout!r} stderr={stderr!r}"


@contextlib.contextmanager
def _terminal_owned_elsewhere() -> Iterator[str]:
    """A pty whose terminal another session owns, so every promotion attempt on it fails.

    Yields the slave's name. The owner holds the terminal until the block ends.
    """
    import pty  # not at module scope: see the promotion failure test above

    master_fd, initial_slave_fd = pty.openpty()
    slave_name = os.ttyname(initial_slave_fd)
    os.close(initial_slave_fd)
    owner_fd = os.open(slave_name, os.O_RDWR)
    owner = subprocess.Popen(
        [posix_shell.require_bash(), "-c", "echo owner-up; read -r _"],
        stdin=owner_fd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        text=True,
    )
    os.close(owner_fd)
    try:
        assert owner.stdout is not None
        owner.stdout.readline()
        yield slave_name
    finally:
        owner.kill()
        owner.wait(timeout=_PROCESS_WAIT_SECONDS)
        os.close(master_fd)


def _start_supervisor_on(slave_name: str, tmp_path: Path, shell: str, **options) -> subprocess.Popen[str]:
    slave_fd = os.open(slave_name, os.O_RDWR)
    try:
        process, _, _ = _start_generated_supervisor(
            tmp_path, shell, stdin_fd=slave_fd, wait_for_child_ready=False, **options
        )
    finally:
        os.close(slave_fd)
    return process


def _wait_for_child_report(tmp_path: Path, process: subprocess.Popen[str]) -> None:
    """Wait until the supervisor's ready file holds the group its child reported."""
    state = tmp_path / "state" / "ai-cli-utils"
    started = time.monotonic()
    budget = _PROCESS_WAIT_SECONDS
    deadline = started + budget
    while time.monotonic() < deadline:
        if any(path.read_text(encoding="utf-8").strip() for path in state.glob("child-ready.*")):
            return
        if process.poll() is not None:
            pytest.fail(f"supervisor exited before its child reported: {_communicate_supervisor(process)!r}")
        time.sleep(0.02)
    elapsed = time.monotonic() - started
    pytest.fail(f"the supervisor's child never reported its process group after {elapsed:.2f}s (budget {budget:.2f}s)")


def _assert_interrupt_tore_down_the_session(tmp_path: Path, process: subprocess.Popen[str]) -> None:
    stdout, stderr = _communicate_supervisor(process)

    assert "interrupted before the session shell reached the terminal foreground" in stderr, stderr
    events = (tmp_path / "tmux-events.log").read_text(encoding="utf-8").splitlines()
    cleanup_events = [event for event in events if event.startswith("if-shell -F -t $1 ")]
    assert cleanup_events, f"a Ctrl+C during a child's start left its tmux session up: {events!r}"
    assert cleanup_events[0].endswith(" kill-session -t '$1' display-message -p __ai_cli_ownership_mismatch__")
    assert process.returncode == 0, f"stdout={stdout!r} stderr={stderr!r}"


@pytest.mark.real_pty
def test_given_a_child_still_starting_when_ctrl_c_reaches_the_supervisor_then_it_tears_down_its_tmux_session(
    tmp_path: Path, supported_session_shell: str
):
    """A Ctrl+C while a child is still being started is a deliberate stop.

    Between children (an `ai` update reload, a restart after a normal exit) only the
    supervisor sees Ctrl+C, and a press before promotion returns 2. The supervisor used to
    `exit 1` there, skipping the fenced `kill-session` a final exit runs. The window keeps
    `remain-on-exit on`, so the pane stayed up dead: keystrokes went nowhere and the tmux
    session was never removed. The pty is owned by another session, as in the promotion
    failure test above, so the promotion loop keeps retrying until the press arrives.
    """
    with _terminal_owned_elsewhere() as slave_name:
        process = _start_supervisor_on(
            slave_name,
            tmp_path,
            supported_session_shell,
            # As long as this test waits for the loop to start, so the press it sends once
            # the child reports still lands inside the loop on a loaded host.
            promotion_budget_seconds=DEFAULT_WAIT_SECONDS,
        )
        try:
            # The press must land once the child exists, not before.
            _wait_for_child_report(tmp_path, process)
            os.kill(process.pid, signal.SIGINT)
            _assert_interrupt_tore_down_the_session(tmp_path, process)
        finally:
            if process.poll() is None:
                # The tree, not the supervisor's group: the child it is promoting is in a group of
                # its own, which a group kill misses and orphans.
                reap_tree(process)


@pytest.mark.real_pty
def test_given_ctrl_c_after_the_child_reports_but_before_promotion_starts_when_supervised_then_it_is_an_interrupt(
    tmp_path: Path, supported_session_shell: str
):
    """A Ctrl+C that lands between a child's spawn and its promotion loop still counts.

    The loop compared the INT count against a baseline it took on entry. The child is
    spawned in the background first, so on a loaded host it could report its group, and a
    press could be counted, before the supervisor reached that line: the baseline then
    already held the press, the loop retried for its whole budget, and the supervisor
    reported a promotion failure, or outlived the test's wait as one CI run measured. The
    gap is held open here until the press is in, so the order is fixed rather than raced.
    The hold sleeps in the background and collects the sleep with `wait`: bash 3.2 can drop
    a SIGINT that lands while it waits on a foreground command (see the test below), and a
    press this hold dropped would fail the test for its own harness, not the supervisor.
    """
    pressed = tmp_path / "pressed"
    with _terminal_owned_elsewhere() as slave_name:
        process = _start_supervisor_on(
            slave_name,
            tmp_path,
            supported_session_shell,
            promotion_budget_seconds=10,
            after_child_spawn=f"        while [ ! -e {shlex.quote(str(pressed))} ]; do sleep 0.01 & wait $!; done",
        )
        try:
            _wait_for_child_report(tmp_path, process)
            os.kill(process.pid, signal.SIGINT)
            pressed.touch()
            _assert_interrupt_tore_down_the_session(tmp_path, process)
        finally:
            if process.poll() is None:
                reap_tree(process)


@pytest.mark.real_pty
def test_given_ctrl_c_as_a_promotion_step_exits_when_supervised_then_the_supervisor_still_exits(
    tmp_path: Path, supported_session_shell: str
):
    """A trapped signal that lands just as a promotion step exits must not wedge the supervisor.

    The loop collected each step with `wait`, and when a trapped signal ended that `wait`
    early and the step was already gone, it called `wait` on the step again for its
    status. bash 5.2 can lose the status of a child that exits as a trapped signal
    interrupts `wait`, and then still counts the child as running, so while any other
    child lives (the session child, the heartbeat ticker) that second `wait` never
    returns. The press was counted, but the loop never got back to read the count, and
    the test above timed out on a loaded CI shard with its press landing as a 10 ms sleep
    step ended. A pane resize (SIGWINCH) wedged it the same way, with no press to blame.

    Each step here sends the signal itself and exits at once, so signal and exit land
    together: a resize for each of the first steps, then the press. One coincidence is
    enough to wedge the loop, and in a bare loop of this shape bash 5.2 wedged within the
    first ten. Each promotion attempt fails at once, as it would on this terminal, so the
    steps take a fraction of the budget however slow the host.
    """
    real_sleep = shutil.which("sleep")
    assert real_sleep is not None
    failing_promotion = (
        f'#!/bin/sh\ncase "$*" in *"os.tcsetpgrp(0, pgid)"*) exit 1 ;; esac\nexec {shlex.quote(sys.executable)} "$@"\n'
    )
    steps = tmp_path / "steps"
    pressed = tmp_path / "pressed"
    signal_as_the_step_exits = (
        "#!/bin/sh\n"
        'if [ "$1" = 0.01 ]; then\n'
        f"  printf x >> {shlex.quote(str(steps))}\n"
        f"  if [ $(wc -c < {shlex.quote(str(steps))}) -le 100 ]; then\n"
        '    kill -WINCH "$PPID"\n'
        "    exit 0\n"
        "  fi\n"
        f"  if [ ! -e {shlex.quote(str(pressed))} ]; then\n"
        f"    : > {shlex.quote(str(pressed))}\n"
        '    kill -INT "$PPID"\n'
        "    exit 0\n"
        "  fi\n"
        "fi\n"
        f'exec {shlex.quote(real_sleep)} "$@"\n'
    )
    with _terminal_owned_elsewhere() as slave_name:
        process = _start_supervisor_on(
            slave_name,
            tmp_path,
            supported_session_shell,
            promotion_budget_seconds=10,
            extra_commands={"python3": failing_promotion, "sleep": signal_as_the_step_exits},
        )
        try:
            _assert_interrupt_tore_down_the_session(tmp_path, process)
            assert pressed.exists(), "fewer promotion steps ran than the test signals, so the press was never sent"
        finally:
            if process.poll() is None:
                reap_tree(process)


@pytest.mark.real_pty
def test_given_ctrl_c_while_a_promotion_attempt_runs_when_the_attempt_ends_by_another_signal_then_it_is_an_interrupt(
    tmp_path: Path, supported_session_shell: str
):
    """A Ctrl+C that lands while the supervisor waits on one promotion attempt still counts.

    bash 3.2 (macOS /bin/bash) without job control does not run a SIGINT trap when the
    signal arrives while it waits on a foreground command. It notes the signal and decides
    once the command ends: a normal exit or a death by SIGINT runs the trap, a death by any
    other signal drops the press, and so does a press that lands after the command was
    reaped but before the wait returns. The promotion loop waited on each attempt and each
    10 ms sleep in the foreground, so a dropped press left it retrying for its whole budget
    and then reporting a promotion failure, the intermittent macOS CI failure of the test
    above. Here the press is sent by the attempt itself, which then ends by SIGTERM, so on
    bash 3.2 the drop is certain rather than raced. bash 5 and zsh count it either way.
    """
    real_python = shlex.quote(sys.executable)
    pressed = tmp_path / "pressed"
    press_during_attempt = (
        "#!/bin/sh\n"
        f'case "$*" in *"os.tcsetpgrp(0, pgid)"*)\n'
        f"  if [ ! -e {shlex.quote(str(pressed))} ]; then\n"
        f"    : > {shlex.quote(str(pressed))}\n"
        '    kill -INT "$PPID"\n'
        "    sleep 0.2\n"
        "    kill -TERM $$\n"
        "  fi ;;\n"
        "esac\n"
        f'exec {real_python} "$@"\n'
    )
    with _terminal_owned_elsewhere() as slave_name:
        process = _start_supervisor_on(
            slave_name,
            tmp_path,
            supported_session_shell,
            promotion_budget_seconds=10,
            extra_commands={"python3": press_during_attempt},
        )
        try:
            _assert_interrupt_tore_down_the_session(tmp_path, process)
            assert pressed.exists(), "no promotion attempt ran, so the press was never sent"
        finally:
            if process.poll() is None:
                reap_tree(process)


_FAILING_SUPERVISOR_TEST = """
import json
import os
import signal
from pathlib import Path

import psutil
import pytest
from test_stale_session_reaper import _reap_leaked_supervisors, _start_generated_supervisor  # noqa: F401


# A supervisor still running at teardown, on a terminal so its child is in a group of
# its own; and one that already exited, leaving its child to init.
@pytest.mark.parametrize(("root_outcome", "pseudo_terminal"), [("alive", True), ("killed", False)])
def test_inner(tmp_path, root_outcome, pseudo_terminal):
    process, _, _ = _start_generated_supervisor(
        tmp_path, os.environ["AI_CLI_TEST_INNER_SHELL"], lease_acquired=False, pseudo_terminal=pseudo_terminal
    )
    root = psutil.Process(process.pid)
    tree = [root, *root.children(recursive=True)]
    record = [{"pid": member.pid, "created": member.create_time(), "group": os.getpgid(member.pid)} for member in tree]
    out = Path(os.environ["AI_CLI_TEST_INNER_RECORDS"]) / f"{root_outcome}-{pseudo_terminal}.json"
    out.write_text(json.dumps(record), encoding="utf-8")
    if root_outcome == "killed":
        # Only the root: what is left is the tree a supervisor that died first leaves behind.
        os.kill(process.pid, signal.SIGKILL)
        process.wait()
    pytest.fail("deliberate failure before the test's own teardown line")
"""


def _surviving_members(record: list[dict[str, float]]) -> list[str]:
    survivors = []
    for member in record:
        with contextlib.suppress(psutil.Error):
            if abs(psutil.Process(int(member["pid"])).create_time() - member["created"]) < 1:
                survivors.append(f"pid {int(member['pid'])}")
    for group in sorted({int(member["group"]) for member in record} - {os.getpgrp()}):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, 0)
            survivors.append(f"group {group}")
    return survivors


@pytest.mark.real_pty
def test_given_a_supervisor_test_that_fails_when_its_teardown_runs_then_no_process_from_its_groups_survives(
    tmp_path: Path, supported_session_shell: str
):
    """A failing supervisor test must not leak its process tree.

    The body fails on purpose, both with the supervisor alive and after the supervisor
    has already exited and left its child behind, in a separate pytest run so its
    teardown is the only thing that can end the tree. Each recorded process and
    process group is gone once that run returns.
    """
    _require_script()
    records = tmp_path / "records"
    records.mkdir()
    inner = tmp_path / "test_failing_supervisor.py"
    inner.write_text(_FAILING_SUPERVISOR_TEST, encoding="utf-8")
    tests_dir = Path(__file__).resolve().parent
    environment = {
        **os.environ,
        "AI_CLI_TEST_INNER_SHELL": supported_session_shell,
        "AI_CLI_TEST_INNER_RECORDS": str(records),
        "PYTHONPATH": os.pathsep.join([str(tests_dir), str(tests_dir.parent / "src")]),
    }
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                str(inner),
                "-q",
                "-o",
                "addopts=",
                "-p",
                "no:randomly",
                "-p",
                "no:cacheprovider",
                "--rootdir",
                str(tmp_path),
                "--basetemp",
                str(tmp_path / "inner-tmp"),
            ],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=_PROCESS_WAIT_SECONDS * 8,
        )
        summary = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else result.stderr
        assert "2 failed" in summary and "error" not in summary, result.stdout + result.stderr
        recorded = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in records.iterdir()}
        assert len(recorded) == 2, sorted(recorded)
        survivors: dict[str, list[str]] = {}

        def all_gone() -> bool:
            survivors.clear()
            survivors.update(
                {name: found for name, record in recorded.items() if (found := _surviving_members(record))}
            )
            return not survivors

        with contextlib.suppress(pytest.fail.Exception):
            _wait_for_condition("the failed test's processes to exit", all_gone)
        assert not survivors, f"processes outlived the failed test's teardown: {survivors}"
    finally:
        for path in records.iterdir():
            for member in json.loads(path.read_text(encoding="utf-8")):
                with contextlib.suppress(psutil.Error):
                    survivor = psutil.Process(int(member["pid"]))
                    if abs(survivor.create_time() - member["created"]) < 1:
                        survivor.kill()


@pytest.mark.parametrize(
    ("run", "kwargs"),
    [
        (_start_generated_supervisor, {"pseudo_terminal": True}),
        (test_given_a_supervisor_test_that_fails_when_its_teardown_runs_then_no_process_from_its_groups_survives, {}),
    ],
    ids=("nested", "outer"),
)
def test_given_script_is_missing_when_terminal_coverage_is_requested_then_it_skips_before_setup(tmp_path, run, kwargs):
    with (
        patch.object(shutil, "which", return_value=None) as which,
        patch.object(Path, "mkdir", side_effect=AssertionError("setup ran before the capability probe")),
        pytest.raises(pytest.skip.Exception, match=r"script\(1\).*util-linux-script"),
    ):
        run(tmp_path, "test-shell", **kwargs)

    which.assert_called_once_with("script")
    assert list(tmp_path.iterdir()) == []


class _ExitedRoot:
    pid = 500

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_given_a_recorded_group_id_reused_by_a_stranger_when_teardown_reaps_then_the_stranger_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch,
):
    """Teardown must not kill a group whose id was freed and reused.

    Every recorded member of group and session 500 has exited, and a process the
    supervisor never started now holds that id as its pid, group and session. It
    started after the supervisor did, so only its identity tells it apart.
    """
    stranger = 500
    world = {stranger: {"group": 500, "session": 500, "created": 20.0}}
    signalled: list[int] = []

    class _View:
        def __init__(self, pid: int) -> None:
            if pid not in world:
                raise psutil.NoSuchProcess(pid)
            self.pid = pid

        def create_time(self) -> float:
            return world[self.pid]["created"]

    monkeypatch.setattr(psutil, "pids", lambda: list(world))
    monkeypatch.setattr(psutil, "Process", _View)
    monkeypatch.setattr(os, "getpgid", lambda pid: world[pid]["group"], raising=False)
    monkeypatch.setattr(os, "getsid", lambda pid: world[pid]["session"] if pid else 1, raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: 1, raising=False)
    monkeypatch.setattr(os, "killpg", lambda group, sig: signalled.append(group), raising=False)

    owned = _OwnedSupervisor(_ExitedRoot(), started=10.0)  # type: ignore[arg-type]
    owned.members = {500: 11.0}
    owned.reap()

    assert signalled == [], f"teardown signalled a group it never owned: {signalled}"


def test_given_generated_supervisor_when_pgrp_mismatch_then_it_publishes_no_heartbeat(
    tmp_path: Path, supported_session_shell: str
):
    process, _, heartbeats = _start_generated_supervisor(
        tmp_path, supported_session_shell, terminal_pgid="456", supervisor_pgid="123"
    )

    _, stderr = _finish_supervisor(process)

    assert not heartbeats.exists()
    assert "reaper evidence disabled" in stderr
    assert "foreground process group" in stderr


def test_given_inherited_supervisor_descriptors_when_new_supervisor_starts_then_child_becomes_ready(
    tmp_path: Path, supported_session_shell: str, monkeypatch: pytest.MonkeyPatch
):
    """A nested launch must not reuse descriptors a parent session already owns.

    AI_CLI_SUPERVISOR_LEASE_FD/TERMINAL_FD are only meaningful to the supervisor
    that exported them. A new supervisor started inside an environment that
    still carries stale values from an earlier session used those invalid
    descriptors and crashed with "Bad file descriptor" before ever writing its
    child-ready marker.
    """
    monkeypatch.setenv("AI_CLI_SUPERVISOR_LEASE_FD", "999999")
    monkeypatch.setenv("AI_CLI_SUPERVISOR_TERMINAL_FD", "999999")

    process, _, _ = _start_generated_supervisor(tmp_path, supported_session_shell, lease_acquired=False)

    _finish_supervisor(process)


def test_given_shebangless_stable_script_when_generated_supervisor_starts_child_then_child_runs(
    tmp_path: Path, supported_session_shell: str
):
    """The child must be run through the selected shell, not directly exec'd.

    Session templates are shell source files: they are executable on disk but do
    not carry a shebang.  The supervisor therefore has to pass its selected
    interpreter to the Python exec wrapper, as it already does for the ticker.
    """
    child_body = f"""if [ \"${{1:-}}\" = \"--ai-cli-child-body\" ]; then
  printf '%s\\n' \"$$\" > \"$AI_CLI_TEST_CHILD_READY\"
  {_BLOCK_UNTIL_KILLED}
fi
"""

    process, _, _ = _start_generated_supervisor(
        tmp_path, supported_session_shell, lease_acquired=False, child_body=child_body
    )
    _finish_supervisor(process)


def test_given_live_generated_supervisor_when_record_only_signals_arrive_then_child_receives_no_relay(
    tmp_path: Path, supported_session_shell: str
):
    process, events, _ = _start_generated_supervisor(tmp_path, supported_session_shell, lease_acquired=False)
    child_pid = int((tmp_path / "child-ready").read_text(encoding="utf-8"))

    os.kill(process.pid, signal.SIGINT)
    time.sleep(0.1)
    os.kill(child_pid, 0)
    os.kill(process.pid, signal.SIGWINCH)
    time.sleep(0.1)
    os.kill(child_pid, 0)

    assert not events.exists()
    _finish_supervisor(process)


def test_given_supervisor_after_child_restart_when_two_direct_ints_arrive_then_child_remains_undisturbed(
    tmp_path: Path, supported_session_shell: str
):
    child_body = f"""#!{supported_session_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  count_file="$AI_CLI_TEST_CHILD_READY.count"
  count=$(cat "$count_file" 2>/dev/null || echo 0)
  count=$((count + 1))
  printf '%s\\n' "$count" > "$count_file"
  if (( count == 1 )); then
    printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
    sleep 0.2
    exit 0
  fi
  trap 'printf "TERM\\n" >> "$AI_CLI_TEST_EVENTS"; exit 0' TERM
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    process, events, _ = _start_generated_supervisor(
        tmp_path, supported_session_shell, lease_acquired=False, child_body=child_body
    )

    deadline = time.monotonic() + _PROCESS_WAIT_SECONDS
    while time.monotonic() < deadline:
        if (tmp_path / "child-ready.count").read_text(encoding="utf-8").strip() == "2":
            break
        time.sleep(0.02)
    try:
        assert (tmp_path / "child-ready.count").read_text(encoding="utf-8").strip() == "2"
        os.kill(process.pid, signal.SIGINT)
        time.sleep(0.1)
        os.kill(process.pid, signal.SIGINT)
        time.sleep(0.1)

        assert process.poll() is None, "a direct supervisor SIGINT must not terminate the session"
        os.kill(int((tmp_path / "child-ready").read_text(encoding="utf-8")), 0)
        assert not events.exists(), "a direct supervisor SIGINT must not be relayed to the child"
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            _communicate_supervisor(process)


def test_given_clean_child_exit_when_supervisor_finishes_then_it_kills_its_tmux_session(
    tmp_path: Path, supported_session_shell: str
):
    child_body = """if [[ \"${1:-}\" == \"--ai-cli-child-body\" ]]; then
  printf '%s\\n' \"$$\" > \"$AI_CLI_TEST_CHILD_READY\"
  exit 77
fi
"""
    process, _, _ = _start_generated_supervisor(
        tmp_path, supported_session_shell, lease_acquired=False, child_body=child_body
    )

    stdout, stderr = _communicate_supervisor(process)

    assert process.returncode == 0, f"supervisor did not exit cleanly: {stdout!r} {stderr!r}"
    events = (tmp_path / "tmux-events.log").read_text(encoding="utf-8").splitlines()
    cleanup_events = [event for event in events if event.startswith("if-shell -F -t $1 ")]
    assert cleanup_events, f"no tmux event starts with 'if-shell -F -t $1 ': {events!r}"
    cleanup_event = cleanup_events[0]
    assert "#{==:#{session_id}|#{@ai_cli_session_generation},$1|" in cleanup_event
    assert cleanup_event.endswith(" kill-session -t '$1' display-message -p __ai_cli_ownership_mismatch__")


def test_given_child_receives_ctrl_c_during_preflight_when_single_press_then_wrapper_survives_and_double_press_exits_cleanly(
    tmp_path: Path, supported_session_shell: str
):
    """Regression: one Ctrl+C during preflight killed the child wrapper.

    Before this fix the child body trapped only TERM. A lone terminal Ctrl+C
    (delivered to the child's whole foreground process group, same as any
    preflight subprocess it runs) killed this wrapper outright via bash's
    default SIGINT disposition. The supervisor then treated that abrupt death
    like any other crash and immediately spawned a fresh child -- re-running
    preflight (direnv init, `ai internal ...`) from scratch. If the user kept
    pressing Ctrl+C, each fresh child died the same way before it could ever
    register a deliberate exit, producing an unbreakable crash-restart loop.

    Exercises the REAL ``get_engine_script`` output (not a hand-rolled
    stand-in), so this fails without the production fix: a single Ctrl+C
    must not kill the wrapper -- only whatever synchronous preflight command
    happens to be running dies, exactly as ``ai internal
    resolve-continue-target`` does today. A second Ctrl+C within the window
    must cleanly abort the whole session (exit 77, supervisor exits 0)
    instead of triggering another restart.
    """
    real_script = get_engine_script("c", "session-1", "test-session", "test-", "myproject", is_remote=False)
    marker = "trap '_child_record_int' INT"
    assert real_script.count(marker) == 1, "expected exactly one child-level INT trap installation"
    # A readiness marker written the instant the new trap is installed --
    # before any preflight `ai internal ...` call -- so the test can send
    # Ctrl+C into that exact preflight window without racing a fixed sleep.
    # Announce readiness, then HOLD the preflight window open until the test releases
    # it. Announcing alone is not enough: under load the child ran to completion and the
    # supervisor exited 0 before the first Ctrl+C landed, so the assertion below saw a
    # finished process and blamed the signal -- reporting that regression as back when
    # the wrapper had simply finished its work. Same
    # wait-for-a-release-file shape already used in
    # tests/test_session_launch_shell_resolution.py.
    patched_script = real_script.replace(
        marker,
        marker
        + '\n    printf \'%s\\n\' "$$" > "$AI_CLI_TEST_CHILD_READY"'
        + '\n    while test ! -f "${AI_CLI_TEST_CHILD_READY}.release"; do sleep 0.05; done',
        1,
    )
    process, _, _ = _start_generated_supervisor(
        tmp_path, supported_session_shell, lease_acquired=False, child_body=patched_script, terminal=True
    )
    child_pid = int((tmp_path / "child-ready").read_text(encoding="utf-8"))
    assert os.getpgid(child_pid) == process.pid

    os.killpg(process.pid, signal.SIGINT)
    # Wait for a definite outcome rather than a fixed 0.5s, then assert which one it was.
    # The child's INT trap writes its 3-second escape deadline to
    # $XDG_STATE_HOME/ai-cli-utils/session-int-escape-<session>, so that file appearing is
    # evidence the trap ran; the wrapper exiting is the regression. Sleeping a fixed
    # interval raced the signal against the trap's installation under load and reported
    # "a single Ctrl+C during preflight killed the child wrapper" when the signal had
    # merely arrived before the handler existed -- naming that regression as back on a
    # loaded machine.
    escape_dir = tmp_path / "state" / "ai-cli-utils"
    _wait_for_condition(
        "the child's INT trap to record the first Ctrl+C, or the wrapper to exit",
        lambda: any(escape_dir.glob("session-int-escape-*")) or process.poll() is not None,
    )
    assert process.poll() is None, "a single Ctrl+C during preflight killed the child wrapper"
    assert process.stderr is not None
    stderr_fd = process.stderr.fileno()
    early_stderr = bytearray()

    def _hint_rendered_or_exited() -> bool:
        with contextlib.suppress(BlockingIOError):
            early_stderr.extend(os.read(stderr_fd, 65536))
        return b"Ctrl+C again within" in early_stderr or process.poll() is not None

    os.set_blocking(stderr_fd, False)
    _wait_for_condition(
        "the first Ctrl+C's double-press hint on stderr, which a second Ctrl+C sent sooner kills unrendered",
        _hint_rendered_or_exited,
    )
    os.set_blocking(stderr_fd, True)
    assert b"Ctrl+C again within" in early_stderr, f"no double-press hint after one Ctrl+C: {bytes(early_stderr)!r}"

    # The window has served its purpose; let the child leave it so the second press can
    # take the deliberate-exit path rather than racing a still-blocked child.
    (tmp_path / "child-ready.release").write_text("go\n", encoding="utf-8")
    os.killpg(process.pid, signal.SIGINT)
    stdout, late_stderr = _communicate_supervisor(process)
    stderr = early_stderr.decode("utf-8") + late_stderr

    assert process.returncode == 0, f"supervisor did not exit cleanly: {stdout!r} {stderr!r}"
    assert "Auto-restart stopped" in stderr


def _child_launch_loop_anchor(script: str) -> str:
    """Return the generated line that installs the per-child EXIT trap, verbatim.

    That trap sits immediately above the child launch loop, so splicing before it
    is how a test gets a statement to run once before any child starts.

    Located by its two invariant substrings rather than matched as an exact literal.
    The literal form drifted when the trap gained a
    ``[[ -n "$watcher_pid" ]] &&`` guard, and every caller then failed with
    "expected the child launch loop" — a stale-anchor problem in the harness
    reported as if the template were broken. Uniqueness is asserted, so a future
    change that makes the anchor ambiguous still fails loudly instead of splicing
    into the wrong place.
    """
    matches = [line for line in script.splitlines() if "watcher_pid" in line and line.rstrip().endswith("EXIT")]
    assert len(matches) == 1, f"expected exactly one per-child EXIT trap to anchor on, found {matches}"
    return matches[0]


def test_given_persisted_exit_request_when_replacement_child_starts_then_it_skips_direnv_and_exits(
    tmp_path: Path, supported_session_shell: str
):
    """A replacement child must honor an earlier double-Ctrl+C before preflight.

    The escape request survives child replacement in session state.  Previously
    ``run_agent`` evaluated ``direnv export bash`` before checking that state,
    so a replacement could visibly enter (or stall in) direnv despite an
    already-recorded request to exit.
    """
    exit_file = tmp_path / "state" / "ai-cli-utils" / "session-int-exit-test-session"
    direnv_called = tmp_path / "direnv-called"
    real_script = get_engine_script("c", "session-1", "test-session", "test-", "myproject", is_remote=False)
    marker = "trap '_child_record_int' INT"
    assert real_script.count(marker) == 1, "expected exactly one child-level INT trap installation"
    instrumented_script = real_script.replace(
        marker,
        marker + '\n    printf \'%s\\n\' "$$" > "$AI_CLI_TEST_CHILD_READY"',
        1,
    )
    loop_start = _child_launch_loop_anchor(instrumented_script)
    instrumented_script = instrumented_script.replace(
        loop_start,
        f"    printf '%s\\n' exit > {str(exit_file)!r}\n" + loop_start,
        1,
    )
    direnv = f"#!/bin/sh\nprintf '%s\\n' called > {str(direnv_called)!r}\nprintf '%s\\n' 'export TEST_DIRENV=1'\n"
    process, _, _ = _start_generated_supervisor(
        tmp_path,
        supported_session_shell,
        lease_acquired=False,
        child_body=instrumented_script,
        extra_commands={"direnv": direnv},
    )

    stdout, stderr = _communicate_supervisor(process)

    assert process.returncode == 0, f"supervisor did not exit cleanly: {stdout!r} {stderr!r}"
    assert not direnv_called.exists(), "an already-requested exit must not start direnv"
    events = (tmp_path / "tmux-events.log").read_text(encoding="utf-8").splitlines()
    cleanup_events = [event for event in events if event.startswith("if-shell -F -t $1 ")]
    assert cleanup_events, f"no tmux event starts with 'if-shell -F -t $1 ': {events!r}"
    cleanup_event = cleanup_events[0]
    assert "#{==:#{session_id}|#{@ai_cli_session_generation},$1|" in cleanup_event
    assert cleanup_event.endswith(" kill-session -t '$1' display-message -p __ai_cli_ownership_mismatch__")


def test_given_live_generated_supervisor_when_sigterm_is_repeated_then_child_receives_one_relay(
    tmp_path: Path, supported_session_shell: str
):
    process, events, _ = _start_generated_supervisor(tmp_path, supported_session_shell, lease_acquired=False)

    os.kill(process.pid, signal.SIGTERM)
    # Wait for the relay to be OBSERVABLE rather than sleeping a guessed 50ms. The sibling
    # test below already does this; this one did not, and it was the difference between a
    # stable test and an intermittently red macOS job -- 50ms is not enough for the child's
    # TERM trap to create the file on a loaded runner, so `events.read_text()` below raised
    # FileNotFoundError while the supervisor was behaving correctly.
    #
    # It also makes the assertion mean what it says. The subject is that a REPEATED SIGTERM
    # still produces exactly one relay, so the first relay has to have happened before the
    # second signal is sent; with a fixed sleep, a fast machine could deliver the second
    # TERM first and the test would be measuring a different sequence than it describes.
    #
    # _wait_for_path cannot mask the defect it guards: it fails if the supervisor exits
    # early, and fails on timeout, so a child that never relays still fails -- only later.
    _wait_for_path(events, process)
    if process.poll() is None:
        os.kill(process.pid, signal.SIGTERM)
    stdout, stderr = _communicate_supervisor(process)

    assert process.returncode is not None, f"supervisor did not finish: {stdout!r} {stderr!r}"
    assert events.read_text(encoding="utf-8").splitlines() == ["TERM"]


def test_given_child_exits_during_term_relay_when_supervisor_receives_term_then_it_relays_only_once(
    tmp_path: Path, supported_session_shell: str
):
    child_body = f"""#!{supported_session_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  trap 'printf "TERM\\n" >> "$AI_CLI_TEST_EVENTS"; exit 0' TERM
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    process, events, _ = _start_generated_supervisor(
        tmp_path, supported_session_shell, lease_acquired=False, child_body=child_body
    )

    os.kill(process.pid, signal.SIGTERM)
    _wait_for_path(events, process)
    if process.poll() is None:
        os.kill(process.pid, signal.SIGTERM)
    stdout, stderr = _communicate_supervisor(process)

    assert process.returncode is not None, f"supervisor did not finish: {stdout!r} {stderr!r}"
    assert events.read_text(encoding="utf-8").splitlines() == ["TERM"]


def test_given_shared_supervisor_process_group_when_direct_group_signal_arrives_then_child_receives_signal_and_stdin(
    tmp_path: Path, supported_session_shell: str
):
    child_body = f"""#!{supported_session_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  trap 'printf "INT\\n" >> "$AI_CLI_TEST_EVENTS"' INT
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  IFS= read -r line
  printf 'READ=%s\\n' "$line" >> "$AI_CLI_TEST_EVENTS"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    process, events, _ = _start_generated_supervisor(
        tmp_path, supported_session_shell, lease_acquired=False, child_body=child_body, terminal=True
    )
    assert process.stdin is not None
    child_pid = int((tmp_path / "child-ready").read_text(encoding="utf-8"))
    assert os.getpgid(child_pid) == process.pid

    process.stdin.write("hello\n")
    process.stdin.flush()
    _wait_for_path(events, process)
    # The `>>` redirection creates the file before printf writes to it, so existence
    # alone let the SIGINT land in between and its trap line come first. Wait for
    # the line itself.
    deadline = time.monotonic() + _PROCESS_WAIT_SECONDS
    while time.monotonic() < deadline and "READ=hello" not in events.read_text(encoding="utf-8"):
        time.sleep(0.02)
    os.killpg(process.pid, signal.SIGINT)
    deadline = time.monotonic() + _PROCESS_WAIT_SECONDS
    while time.monotonic() < deadline:
        if events.exists() and "INT" in events.read_text(encoding="utf-8"):
            break
        time.sleep(0.02)

    assert events.read_text(encoding="utf-8").splitlines() == ["READ=hello", "INT"]
    _finish_supervisor(process)


def test_given_shared_supervisor_process_group_when_direct_group_signal_arrives_then_detached_ticker_continues_ticking(
    tmp_path: Path, supported_session_shell: str
):
    process, events, heartbeats = _start_generated_supervisor(tmp_path, supported_session_shell, fast_heartbeat=True)

    def heartbeat_count() -> int:
        return len(heartbeats.read_text(encoding="utf-8").splitlines()) if heartbeats.exists() else 0

    # Wait on the ticker's own output, never on a fixed window. The ticker starts through a
    # python3 setsid wrapper and a fresh shell, and on a contended host its second tick landed
    # more than 5s after the signal while it was ticking correctly. Waiting for one tick BEFORE
    # the signal also proves the ticker was running when the signal arrived, so the ticks
    # counted afterwards are continuation rather than a late start.
    _wait_for_condition("the detached ticker's first heartbeat", lambda: heartbeat_count() >= 1)
    before_signal = heartbeat_count()
    os.killpg(process.pid, signal.SIGINT)
    # Two more, not one: a tick already in flight when the signal landed can account for one.
    _wait_for_condition(
        "the detached ticker to keep ticking after the group signal",
        lambda: heartbeat_count() >= before_signal + 2,
    )

    assert process.poll() is None, "the group signal must not end the supervisor"
    _finish_supervisor(process)


def test_given_remote_normal_child_exit_when_supervisor_waits_then_next_child_starts(
    tmp_path: Path, supported_session_shell: str
):
    child_body = f"""#!{supported_session_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  count_file="$AI_CLI_TEST_CHILD_READY.count"
  count=$(cat "$count_file" 2>/dev/null || echo 0)
  count=$((count + 1))
  printf '%s\\n' "$count" > "$count_file"
  if (( count == 1 )); then exit 0; fi
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    process, _, _ = _start_generated_supervisor(
        tmp_path, supported_session_shell, lease_acquired=False, is_remote=True, child_body=child_body
    )

    assert (tmp_path / "child-ready.count").read_text(encoding="utf-8").strip() == "2"
    _finish_supervisor(process)


@pytest.mark.real_pty
def test_given_delayed_child_process_group_when_supervisor_promotes_then_it_waits_for_readiness(
    tmp_path: Path, supported_session_shell: str
):
    """The child must not be killed merely because its process-group setup is slow.

    A stable-script hot reload starts a second child through this path.  Exercise
    the generated supervisor against a real pseudo-terminal and delay the child's
    actual ``setpgrp`` beyond the former 500 ms polling budget.
    """
    process, _, _ = _start_generated_supervisor(
        tmp_path,
        supported_session_shell,
        lease_acquired=False,
        child_group_delay=12.0,
        pseudo_terminal=True,
    )

    assert process.poll() is None
    assert (tmp_path / "child-ready").exists()
    _finish_supervisor(process)


@pytest.mark.real_pty
def test_given_reload_exit_when_supervisor_starts_second_child_then_it_is_promoted(
    tmp_path: Path, supported_session_shell: str
):
    """A reload must promote the replacement child, not leave its wrapper stopped."""
    child_body = f"""#!{supported_session_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  count_file="$AI_CLI_TEST_CHILD_READY.count"
  count=$(cat "$count_file" 2>/dev/null || echo 0)
  count=$((count + 1))
  printf '%s\\n' "$count" > "$count_file"
  if (( count == 1 )); then
    exit 78
  fi
  printf '%s\\n' "$$" > "$AI_CLI_TEST_CHILD_READY"
  {_BLOCK_UNTIL_KILLED}
fi
"""
    process, _, _ = _start_generated_supervisor(
        tmp_path,
        supported_session_shell,
        lease_acquired=False,
        child_body=child_body,
        pseudo_terminal=True,
    )

    second_child = int((tmp_path / "child-ready").read_text(encoding="utf-8"))
    assert (tmp_path / "child-ready.count").read_text(encoding="utf-8").strip() == "2"
    assert psutil.Process(second_child).status() != psutil.STATUS_STOPPED
    _finish_supervisor(process)


@pytest.mark.real_pty
def test_given_a_child_that_exits_77_at_once_when_supervised_on_a_pty_then_the_supervisor_ends_without_a_respawn(
    tmp_path: Path, supported_session_shell: str
):
    """A child that exits 77 at once is started once, however its promotion went.

    The exec shim used to stop itself until promoted, so zsh's first `wait` reported that
    stop (128 + SIGSTOP) rather than an exit, and a clean 77 read as "restart" made the
    supervisor respawn it. The shim now parks without stopping; the test
    after this one pins the wait's reading of the status directly.
    """
    child_body = f"""#!{supported_session_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  count_file="$AI_CLI_TEST_CHILD_READY.count"
  count=$(cat "$count_file" 2>/dev/null || echo 0)
  printf '%s\\n' "$((count + 1))" > "$count_file"
  exit 77
fi
"""
    process, _, _ = _start_generated_supervisor(
        tmp_path,
        supported_session_shell,
        lease_acquired=False,
        child_body=child_body,
        pseudo_terminal=True,
        wait_for_child_ready=False,
    )
    try:
        process.wait(timeout=_PROCESS_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    count = (tmp_path / "child-ready.count").read_text(encoding="utf-8").strip()
    _finish_supervisor(process)

    assert count == "1", f"the supervisor started {count} children for one clean exit"


@pytest.mark.real_pty
def test_given_a_child_that_exits_without_a_reload_reason_when_supervised_then_no_missing_file_error_is_printed(
    tmp_path: Path, supported_session_shell: str
):
    """A child exit with no reload pending reads an absent reason file silently.

    `read -r x < "$file" 2>/dev/null` applies its redirections left to right, so the
    failed `<` reported "no such file or directory" before stderr was redirected. Seen
    live on every agent exit that was not a reload. The first child exits 0 with no
    reason, which takes that path; the second exits 77 so the supervisor ends.
    """
    child_body = f"""#!{supported_session_shell}
if [[ "${{1:-}}" == "--ai-cli-child-body" ]]; then
  count_file="$AI_CLI_TEST_CHILD_READY.count"
  count=$(cat "$count_file" 2>/dev/null || echo 0)
  printf '%s\\n' "$((count + 1))" > "$count_file"
  (( count == 0 )) && exit 0
  exit 77
fi
"""
    process, _, _ = _start_generated_supervisor(
        tmp_path,
        supported_session_shell,
        lease_acquired=False,
        child_body=child_body,
        pseudo_terminal=True,
        wait_for_child_ready=False,
    )
    try:
        process.wait(timeout=_PROCESS_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    count = (tmp_path / "child-ready.count").read_text(encoding="utf-8").strip()
    stdout, stderr = _finish_supervisor(process)

    assert count == "2", f"the no-reason exit path was not reached: {count} child start(s)"
    assert "session-reload-reason" not in stdout + stderr


def _supervisor_function(script: str, name: str) -> str:
    """One of the generated supervisor's shell function definitions, read out of the script."""
    start = script.index(f"{name}() {{")
    end = script.index("\n      }\n", start) + len("\n      }\n")
    return script[start:end]


def test_given_a_ctrl_c_during_the_last_promotion_attempt_when_the_budget_runs_out_then_it_reports_the_interrupt(
    tmp_path: Path, supported_session_shell: str
):
    """A Ctrl+C pressed while the final promotion attempt runs is an interrupt.

    The INT trap only counts the press, and the loop read that count at the top of the next
    attempt, after its deadline check. A press that landed during the attempt in which the
    budget ran out was therefore reported as "could not promote", and the supervisor exited
    1 instead of tearing its session down as a deliberate stop. Seen on a loaded host, where
    each attempt starts an interpreter and lasts seconds.

    The attempt here sends the press itself and outlasts a 1 s budget, so it lands exactly
    in that window.
    """
    script = get_engine_script("c", "session-1", "test-session", "test-", "myproject")
    promote = _supervisor_function(script, "_supervisor_promote_child")
    # The terminal is what the shipped function promotes to; this drives the loop alone.
    tty_guard = "[[ -t 0 ]] || return 0\n"
    assert promote.count(tty_guard) == 1 and _PRODUCTION_PROMOTION_BUDGET in promote
    promote = promote.replace(tty_guard, "", 1).replace(_PRODUCTION_PROMOTION_BUDGET, "_promotion_budget_seconds=1")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    trace = tmp_path / "trace"
    _write_executable(
        bin_dir / "python3",
        f'#!/bin/sh\nprintf "attempt sends INT to %s\\n" "$PPID" >> {shlex.quote(str(trace))}\n'
        'kill -INT "$PPID"\nsleep 2\nexit 1\n',
    )
    ready = tmp_path / "ready"
    ready.write_text("12345\n", encoding="utf-8")
    status = tmp_path / "status"
    harness = tmp_path / "harness.sh"
    harness.write_text(
        f"""trap '_supervisor_int_count=$((_supervisor_int_count + 1)); printf "trap ran\\n" >> {shlex.quote(str(trace))}' INT
_supervisor_int_count=0
printf 'harness %s\\n' "$$" >> {shlex.quote(str(trace))}
_child_pid=$$
_supervisor_child_ready_path={shlex.quote(str(ready))}
exec 9<&0
{_supervisor_function(script, "_supervisor_run_promotion_step")}
{promote}
_supervisor_promote_child
printf '%s\\n' "$?" > {shlex.quote(str(status))}
""",
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "ZDOTDIR": str(_zsh_rc_free_home(tmp_path)),
    }
    result = subprocess.run(
        [supported_session_shell, str(harness)],
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_PROCESS_WAIT_SECONDS,
        check=False,
    )

    assert status.read_text(encoding="utf-8").strip() == "2", (
        "a Ctrl+C during the last promotion attempt was reported as a promotion failure; "
        f"trace={trace.read_text(encoding='utf-8') if trace.exists() else ''!r} stderr={result.stderr!r}"
    )


@pytest.mark.real_pty
def test_given_a_promoted_child_that_exits_77_when_the_supervisor_waits_on_a_pty_then_it_reads_77(
    tmp_path: Path, supported_session_shell: str
):
    """The supervisor's wait reads a promoted child's clean 77 exactly.

    The full-supervisor test above passes or fails on how fast the child shell starts, so it
    went red only on a slow CI runner. This one drives the shipped pieces directly: the exec
    shim and the promotion and wait functions, on a real pty, with a child that exits
    77 once the wait has begun. Measured under zsh 5.9 on macOS with the shim's former
    self-SIGSTOP: the wait returned 19, SIGCONT's number there, on every run and never 77,
    because zsh had recorded the stop and the resume as the child's status. The supervisor
    reads 19 as "restart". Bash read 77 either way, so this is a zsh regression.
    """
    script_bin = _require_script()

    script = _with_promotion_budget(get_engine_script("c", "session-1", "test-session", "test-", "myproject"), 30)
    ready = tmp_path / "ready"
    ready.touch()
    status = tmp_path / "status"
    harness = tmp_path / "harness.sh"
    harness.write_text(
        f"""{_supervisor_function(script, "_supervisor_run_promotion_step")}
{_supervisor_function(script, "_supervisor_promote_child")}
{_supervisor_function(script, "_supervisor_wait_for_child")}
trap ':' INT
_supervisor_int_count=0
exec 9<&0
export AI_CLI_SUPERVISOR_TERMINAL_FD=9
_supervisor_child_ready_path={shlex.quote(str(ready))}
export AI_CLI_SUPERVISOR_CHILD_READY_PATH="$_supervisor_child_ready_path"
python3 -c '{CHILD_BODY_SHIM}' sh -c 'sleep 0.3; exit 77' <&0 &
_child_pid=$!
_supervisor_promote_child || exit 1
_supervisor_wait_for_child
printf '%s\\n' "$?" > {shlex.quote(str(status))}
""",
        encoding="utf-8",
    )
    environment = {key: value for key, value in os.environ.items() if not key.startswith("AI_CLI_SUPERVISOR_")}
    environment["ZDOTDIR"] = str(_zsh_rc_free_home(tmp_path))
    command = [supported_session_shell, str(harness)]
    if sys.platform == "darwin":
        command = [script_bin, "-q", "/dev/null", *command]
    else:
        command = [script_bin, "-q", "-c", shlex.join(command), "/dev/null"]
    subprocess.run(
        command,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=_PROCESS_WAIT_SECONDS,
        check=False,
    )

    assert status.read_text(encoding="utf-8").strip() == "77", (
        "the supervisor's wait misread a clean 77 exit, so it would restart the child"
    )


def test_given_generated_session_script_when_rendered_then_it_never_signals_any_mosh_server():
    """The generated script used to `kill` any `mosh-server` process anywhere
    on the host whose command line matched this session's own --project-prefix and was older
    than 60s, on every session launch AND every child-body restart (self-update, /memory
    reload, etc). Two sibling sessions sharing a project prefix (e.g. both launched with
    --project-prefix mp) would kill each other's mosh-server the next time either one
    restarted.
    No script this function generates may contain a `kill` targeting a `mosh-server` process,
    for any engine/prefix/project combination.
    """
    for engine in ("c", "g", "p", "cx"):
        for is_remote in (False, True):
            script = get_engine_script(
                engine,
                "test-ai-name",
                "test-session",
                "test-",
                "mp",
                is_remote=is_remote,
                project_name="myproject",
            )
            assert "mosh-server" not in script, (
                f"engine={engine} is_remote={is_remote}: generated script references "
                "mosh-server at all -- if this is intentional (e.g. a safe, session-scoped "
                "check), update this test's assertion; a bare 'kill'-adjacent mosh-server "
                "reference is the defect this test was written to catch"
            )


# ── The child EXIT trap under each supported shell ────────────────
#
# THE MEASURED DEFECT. In zsh, `kill ""` signals the CURRENT PROCESS GROUP instead
# of erroring, and `2>/dev/null` hides the message without preventing the signal:
#
#   bash -c 'p=""; kill "$p" 2>/dev/null; echo survived'  -> survived, status 1
#   zsh  -c 'p=""; kill "$p" 2>/dev/null; echo survived'  -> Terminated, exit 143
#
# The child's EXIT trap killed `$watcher_pid` unguarded, and that variable is
# legitimately empty both before a watcher starts and after the surrounding branch
# stops one and resets it -- so on zsh the trap SIGTERMed the child's own group
# during teardown. The same function already guarded its other kill of that
# variable 125 lines earlier; the trap was the one place that did not.
#
# These tests execute the shipped trap COMMAND rather than driving a whole
# supervisor. That is deliberate: the full-supervisor route is exactly what
# a past failure showed to be fragile, where an unrelated harness stub silently moved
# the run onto a different branch and the test stopped measuring its own subject.
# Extracting the command keeps the shell and the signal real, which is where the
# defect lives.
#
# The guard can fail, measured against the pre-fix trap body rather than assumed:
#   bash  -> returncode 0, stdout 'reached'
#   zsh   -> returncode -15 (killed by SIGTERM), no output
# So this is a zsh-only regression, and a bash-only test could never have caught it.
# The selector needs BOTH tokens. Matching on the lock-file cleanup alone found two
# EXIT traps, because a second one removes the lock without touching a watcher --
# and picking the wrong one would have tested a trap that has no kill in it, which
# passes trivially and proves nothing.
_WATCHER_TOKEN = '"$watcher_pid"'
_LOCK_FILE_TOKEN = 'rm -f "$lock_file"'


def _child_exit_trap_body(script: str) -> str:
    """The child EXIT trap's command string, read out of the generated script."""
    bodies = [
        line.split("'", 2)[1]
        for line in script.splitlines()
        if line.strip().startswith("trap '")
        and line.rstrip().endswith("' EXIT")
        and _LOCK_FILE_TOKEN in line
        and _WATCHER_TOKEN in line
    ]
    assert len(bodies) == 1, (
        f"expected exactly one child EXIT trap containing both {_WATCHER_TOKEN!r} and "
        f"{_LOCK_FILE_TOKEN!r}, found {len(bodies)}; the trap moved or changed shape, so "
        "this test is no longer reading the command it exists to check"
    )
    return bodies[0]


def _run_trap_body(shell: str, program: str) -> subprocess.CompletedProcess[str]:
    """Run a snippet in its own session, so a group-wide kill cannot reach pytest."""
    return subprocess.run(
        [shell, "-c", program],
        capture_output=True,
        text=True,
        check=False,
        # Load-bearing: without a new session, the very defect under test would
        # signal this test runner's own process group.
        start_new_session=True,
    )


def test_given_no_watcher_when_the_child_exit_trap_runs_then_it_signals_nothing(
    tmp_path: Path, supported_session_shell: str
):
    """An empty watcher_pid must not be turned into a process-group SIGTERM."""
    body = _child_exit_trap_body(
        get_engine_script("c", "session-1", "test-session", "test-", "myproject", is_remote=False)
    )
    lock_file = tmp_path / "child.lock"
    lock_file.write_text("", encoding="utf-8")
    program = f'watcher_pid=""\nlock_file={shlex.quote(str(lock_file))}\n{body}\nprintf reached\n'

    result = _run_trap_body(supported_session_shell, program)

    assert result.returncode == 0, (
        f"the trap terminated its own process group: exit {result.returncode} "
        f"(143 is SIGTERM), stderr={result.stderr!r}"
    )
    assert result.stdout == "reached", result.stdout
    # The cleanup must survive the guard: an early exit would leak the lock.
    assert not lock_file.exists(), "the trap skipped its lock-file cleanup"


def test_given_a_live_watcher_when_the_child_exit_trap_runs_then_it_is_still_terminated(
    tmp_path: Path, supported_session_shell: str
):
    """The guard must not be satisfied by never killing anything."""
    body = _child_exit_trap_body(
        get_engine_script("c", "session-1", "test-session", "test-", "myproject", is_remote=False)
    )
    lock_file = tmp_path / "child.lock"
    lock_file.write_text("", encoding="utf-8")
    program = (
        f"lock_file={shlex.quote(str(lock_file))}\n"
        "sleep 30 &\n"
        "watcher_pid=$!\n"
        f"{body}\n"
        'wait "$watcher_pid"\n'
        "printf '%s' \"$?\"\n"
    )

    result = _run_trap_body(supported_session_shell, program)

    # 143 == 128 + SIGTERM: the watcher was reaped after being signalled, so this
    # reads the wait status rather than a zombie that `kill -0` would still find.
    assert result.stdout == "143", (
        f"a live watcher was not terminated: wait status {result.stdout!r}, stderr={result.stderr!r}"
    )
    assert not lock_file.exists(), "the trap skipped its lock-file cleanup"


def test_given_a_live_session_when_evaluated_then_its_reason_is_logged_below_warning(
    reaper_state: Path, candidate: SessionCandidate, caplog: pytest.LogCaptureFixture
):
    write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1,
    )
    probe = _Probe({9001: (True, "S", ProcessIdentity("procfs", 1))})

    with caplog.at_level("DEBUG", logger="ai_cli.stale_session_reaper"):
        assert _reaper(reaper_state, _ControlledTmux([candidate]), probe).evaluate_once() == []

    routine = [record for record in caplog.records if "reason=process_live" in record.getMessage()]
    assert routine, caplog.text
    assert all(record.levelno < logging.WARNING for record in routine)


def test_given_an_unreadable_process_when_evaluated_then_its_reason_stays_a_warning(
    reaper_state: Path, candidate: SessionCandidate, caplog: pytest.LogCaptureFixture
):
    write_heartbeat(
        reaper_state,
        candidate.session_name,
        candidate.generation_token,
        boot_generation="boot-1",
        monotonic_clock=lambda: 1,
    )
    probe = _Probe({9001: (True, None, None)})

    with caplog.at_level("DEBUG", logger="ai_cli.stale_session_reaper"):
        assert _reaper(reaper_state, _ControlledTmux([candidate]), probe).evaluate_once() == []

    flagged = [record for record in caplog.records if "reason=process_unknown" in record.getMessage()]
    assert flagged and all(record.levelno == logging.WARNING for record in flagged), caplog.text
