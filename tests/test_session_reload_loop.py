"""A live session must reach its agent, not loop on the hot-reload line.

The reported symptom: relaunching with ``ai c`` printed ``[session] session script
updated — reloading...`` over and over and never started the agent. Its cause,
pinned at the helper level in ``test_session_reload_mtime.py``: on GNU coreutils
the old ``stat -f "%m" p || stat -c "%Y" p`` probe captured a filesystem report
whose free-block counters change between any two probes, so every replacement
child saw a "changed" stable script at its loop top and exited 78 again.

These tests run the whole generated session -- the stable script ``ai c`` writes
and hands to ``tmux new-session``, its supervisor, the promoted child body and the
agent -- in a real tmux pane, so they bind the artifact that is actually deployed
rather than a fragment extracted from it. Only ``claude`` and ``ai`` are
stand-ins, plus ``stat`` where the host's is not GNU coreutils: there a stand-in
with GNU's measured behaviour is installed, because the loop only exists under
GNU semantics and a BSD ``stat`` would make the test pass for the wrong reason.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import tmux_runnable
from legacy_run_state import legacy_run_state_helpers  # noqa: F401  (autouse fixture)
from process_ownership import owned_process, watch_tmux_directory
from process_wait import process_wait_seconds, scaled

from ai_cli import session_registry
from ai_cli.session_script import get_engine_script, session_scope_slice

_TMUX_RUNNABLE, _TMUX_SKIP_REASON = tmux_runnable()

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the session supervisor is a POSIX shell script")

_OBSERVE_SECONDS = process_wait_seconds()
# The agent starts only after the whole generated startup has run: ~20 s on a
# lightly loaded 10-core host, and past 60 s with eight copies of this file running
# at once (measured 2026-10-14). So startup is waited on by its two real
# outcomes, the agent's own start record or the session ending, under a ceiling that
# only a hung startup reaches.
_STARTUP_CEILING_SECONDS = max(_OBSERVE_SECONDS, 300.0)
# The supervisor's reload row. Its plain fallback, which these stand-ins
# produce, prints one counted line per reload.
_RELOAD_LINE = "session script updated, reloading (attempt "

# GNU coreutils `stat`, as measured on Linux 2026-09-06: `-f` is FILESYSTEM mode and
# takes no argument, so in `stat -f "%m" FILE` the `%m` is a second FILENAME. It
# prints a filesystem report for FILE on stdout, whose free counters move whenever
# anything allocates a block, complains about `%m` on stderr, and exits 1. The
# counter file stands in for that movement so every probe differs, deterministically.
_GNU_STAT = f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
if len(args) == 3 and args[0] == "-c" and args[1] == "%Y":
    try:
        print(int(os.stat(args[2]).st_mtime))
    except OSError as exc:
        sys.exit(f"stat: cannot statx '{{args[2]}}': {{exc.strerror}}")
    sys.exit(0)
if args and args[0] == "-f":
    counter = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".stat-free")
    try:
        free = int(open(counter).read()) + 1
    except (OSError, ValueError):
        free = 1000
    open(counter, "w").write(str(free))
    for name in args[1:]:
        if os.path.exists(name):
            print(f'  File: "{{name}}"')
            print("    ID: 0        Namelen: 255     Type: ext2/ext3")
            print(f"Block size: 4096       Fundamental block size: 4096")
            print(f"Blocks: Total: 100000     Free: {{free}}      Available: {{free}}")
            print(f"Inodes: Total: 100000     Free: {{free}}")
        else:
            print(f"stat: cannot read file system information for '{{name}}'", file=sys.stderr)
    sys.exit(1)
sys.exit("stat: unsupported invocation in this stand-in: " + " ".join(args))
"""


def _host_stat_is_gnu() -> bool:
    try:
        probe = subprocess.run(["stat", "--version"], capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0 and "GNU coreutils" in probe.stdout


def _session_alive(sock: str, session: str) -> bool:
    return (
        subprocess.run(["tmux", "-S", sock, "has-session", "-t", session], capture_output=True, check=False).returncode
        == 0
    )


def _wait_for_agent_start(sock: str, session: str, started: Path) -> bool:
    """True once the agent records its start; False as soon as the session is gone."""
    deadline = time.monotonic() + _STARTUP_CEILING_SECONDS
    while time.monotonic() < deadline:
        if _lines(started):
            return True
        if not _session_alive(sock, session):
            return bool(_lines(started))
        time.sleep(0.2)
    return False


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").split() if path.exists() else []


@pytest.fixture
def tmux_socket(monkeypatch):
    if not _TMUX_RUNNABLE:
        pytest.skip(_TMUX_SKIP_REASON)
    sock_dir = tempfile.mkdtemp(prefix="ai-cli-reload-")
    monkeypatch.setenv("XDG_RUNTIME_DIR", sock_dir)
    sock = f"{sock_dir}/tmux.sock"
    with watch_tmux_directory(Path(sock_dir)):
        yield sock


def _prepare_session(
    tmp_path: Path,
    session: str,
    *,
    rewrite_once_during_startup: bool,
    extra_fakes: dict[str, str] | None = None,
) -> tuple[Path, Path, dict[str, str]]:
    """Render the stable script and run generation acquisition against its test registry.

    A requested rewrite changes the mtime during the first ``ai ps cron`` call, after
    the child takes its baseline. Extra fakes replace executables on the pane's PATH.
    """
    started = tmp_path / "started"
    fake_bin = tmp_path / "fakes"
    fake_bin.mkdir()
    sessions = tmp_path / "state" / "ai-cli-utils" / "sessions"
    sessions.mkdir(parents=True)
    script = sessions / f"{session}.sh"
    rewrite = (
        f'if [ "$1" = ps ] && [ "$2" = cron ] && [ ! -e {tmp_path}/rewritten ]; then\n'
        f"  : > {tmp_path}/rewritten; touch -t 200109090146.40 {script}\n"
        "fi\n"
        if rewrite_once_during_startup
        else ""
    )
    fakes = dict(extra_fakes or {})
    fake_ai = fakes.pop(
        "ai",
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ] && [ "$2" = _sequence ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        f"{rewrite}"
        'if [ "$1" = internal ] && [ "$2" = get-version ]; then printf "%s\\n" unknown; fi\n'
        "exit 0\n",
    )
    interpreter, fake_ai_body = fake_ai.split("\n", 1)
    (fake_bin / "ai").write_text(
        f"{interpreter}\n"
        f'if [ "$1" = sessions ] && [ "$2" = _begin ]; then exec {shlex.quote(sys.executable)} -m ai_cli.main "$@"; fi\n'
        f"{fake_ai_body}"
    )
    (fake_bin / "claude").write_text(
        f"#!{sys.executable}\nimport os, time\n"
        f"open({str(started)!r}, 'a').write(f'{{os.getpid()}}\\n')\n"
        "time.sleep(300)\n"
    )
    if not _host_stat_is_gnu():
        (fake_bin / "stat").write_text(_GNU_STAT)
    (fake_bin / "python3").symlink_to(sys.executable)
    for name, body in fakes.items():
        (fake_bin / name).write_text(body)
    for fake in fake_bin.iterdir():
        if not fake.is_symlink():
            fake.chmod(0o755)
    zdotdir = tmp_path / "zdotdir"
    zdotdir.mkdir()
    state_home = str(tmp_path / "state")
    with patch.dict(os.environ, XDG_STATE_HOME=state_home):
        script.write_text(
            get_engine_script(
                "c", session.removeprefix("c-"), session, "c-reload-", "reload", worktree_dir=str(tmp_path)
            )
        )
    script.chmod(0o700)
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("DIRENV_")},
        "PATH": os.pathsep.join((str(fake_bin), os.environ.get("PATH", ""))),
        "XDG_STATE_HOME": state_home,
        "ZDOTDIR": str(zdotdir),
    }
    return script, started, env


def _start_session(
    sock: str,
    tmp_path: Path,
    session: str,
    *,
    rewrite_once_during_startup: bool,
    extra_fakes: dict[str, str] | None = None,
    session_env: dict[str, str] | None = None,
) -> Path:
    """Run the generated supervisor as a tmux pane and return the agent's start marker."""
    script, started, env = _prepare_session(
        tmp_path, session, rewrite_once_during_startup=rewrite_once_during_startup, extra_fakes=extra_fakes
    )
    session_env_flags = [flag for key, value in (session_env or {}).items() for flag in ("-e", f"{key}={value}")]
    created = subprocess.run(
        [
            "tmux",
            "-S",
            sock,
            "new-session",
            "-d",
            "-s",
            session,
            "-x",
            "120",
            "-y",
            "30",
            *session_env_flags,
            "bash",
            str(script),
        ],
        capture_output=True,
        text=True,
        env={key: value for key, value in env.items() if key not in (session_env or ())},
        check=False,
    )
    assert created.returncode == 0, created.stderr
    return started


def test_given_fresh_agy_slot_when_the_supervisor_starts_then_the_agent_receives_its_registered_generation(
    tmp_path, monkeypatch
):
    session = "g-myproject-1"
    render = get_engine_script
    monkeypatch.setattr(
        sys.modules[__name__],
        "get_engine_script",
        lambda *_args, **_kwargs: render(
            "g", "myproject-1", session, "g-myproject-", "myproject", worktree_dir=str(tmp_path), agy_cmd="agy"
        ),
    )
    fake_agy = (
        "#!/bin/sh\n"
        'if [ "$1" = --version ]; then echo 1.5.14; exit 0; fi\n'
        'if [ "$1" = models ]; then echo available; exit 0; fi\n'
        f'printf "%s\\n" "$AI_CLI_RUN_GENERATION" >> {shlex.quote(str(tmp_path / "started"))}\n'
    )
    script, started, env = _prepare_session(
        tmp_path,
        session,
        rewrite_once_during_startup=False,
        extra_fakes={"agy": fake_agy, "tmux": "#!/bin/sh\nexit 1\n"},
    )
    with owned_process(["bash", str(script)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        _, stderr = process.communicate(timeout=scaled(30))

    assert _lines(started), stderr.decode()
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    (row,) = session_registry.load_registry()["sessions"]
    assert row["name"] == session
    assert _lines(started) == [row["generation"]]
    assert "wind_down" not in row


def _pane_history(sock: str, session: str) -> str:
    return subprocess.run(
        ["tmux", "-S", sock, "capture-pane", "-p", "-S", "-", "-t", session],
        capture_output=True,
        text=True,
        check=False,
    ).stdout


def _release(pids: list[str]) -> None:
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(int(pid), signal.SIGKILL)


@pytest.mark.real_tmux
def test_given_gnu_stat_and_an_unchanged_stable_script_when_the_session_starts_then_the_agent_starts_without_reloading(
    tmux_socket, tmp_path
):
    session = "c-reload-steady"
    started = _start_session(tmux_socket, tmp_path, session, rewrite_once_during_startup=False)
    try:
        assert _wait_for_agent_start(tmux_socket, session, started), (
            f"the agent never started; pane: {_pane_history(tmux_socket, session)!r}"
        )
        assert _RELOAD_LINE not in _pane_history(tmux_socket, session), (
            "nothing rewrote the stable script, so any reload is a false positive from the mtime probe"
        )
    finally:
        _release(_lines(started))


@pytest.mark.real_tmux
def test_given_gnu_stat_and_one_stable_script_rewrite_when_the_session_starts_then_it_reloads_once_and_reaches_the_agent(
    tmux_socket, tmp_path
):
    """The positive control: the fix must not cure the loop by disabling hot reload."""
    session = "c-reload-once"
    started = _start_session(tmux_socket, tmp_path, session, rewrite_once_during_startup=True)
    try:
        assert _wait_for_agent_start(tmux_socket, session, started), (
            f"the agent never started; pane: {_pane_history(tmux_socket, session)!r}"
        )
        assert (tmp_path / "rewritten").exists(), "the stand-in never rewrote the script, so this proves nothing"
        assert _pane_history(tmux_socket, session).count(_RELOAD_LINE) == 1
        assert len(_lines(started)) == 1
    finally:
        _release(_lines(started))


@pytest.mark.real_tmux
def test_given_no_attached_client_and_a_slow_tmux_when_the_session_starts_then_the_attach_wait_is_bounded_by_time(
    tmux_socket, tmp_path
):
    """The first-run wait for a tmux client is about 1 s of wall time, not 20 polls.

    Each poll forks ``tmux list-clients``. On a loaded host a fork costs far more than the
    0.05 s sleep between polls, so a wait bounded by its poll count measured 7 s on every
    launch with no attached client. A stand-in ``tmux`` that answers ``list-clients`` slowly
    makes the difference countable instead of timed: 20 polls under a count bound, a few
    under a time bound.
    """
    real_tmux = shutil.which("tmux")
    assert real_tmux, "tmux_socket already proved tmux runnable"
    polls = tmp_path / "list-clients-polls"
    slow_tmux = (
        f'#!/bin/sh\nif [ "$1" = list-clients ]; then echo poll >> {polls}; sleep 0.5; fi\nexec {real_tmux} "$@"\n'
    )
    session = "c-attach-wait"
    started = _start_session(
        tmux_socket, tmp_path, session, rewrite_once_during_startup=False, extra_fakes={"tmux": slow_tmux}
    )
    try:
        assert _wait_for_agent_start(tmux_socket, session, started), (
            f"the agent never started; pane: {_pane_history(tmux_socket, session)!r}"
        )
        count = len(_lines(polls))
        assert 0 < count <= 8, f"the attach wait polled {count} times; a 1 s wall bound allows a handful"
    finally:
        _release(_lines(started))


def _account_runtime_dir() -> Path | None:
    """The runtime directory of the account's own user manager, or None when it has none."""
    if not sys.platform.startswith("linux") or not shutil.which("systemctl") or not shutil.which("systemd-run"):
        return None
    runtime = Path(f"/run/user/{os.getuid()}")
    return runtime if (runtime / "systemd" / "private").is_socket() else None


def _account_systemctl(runtime: Path, *args: str) -> str:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        env={**os.environ, "XDG_RUNTIME_DIR": str(runtime)},
        check=False,
        timeout=30,
    ).stdout.strip()


def _lingering_agent(started: Path) -> str:
    return (
        f"#!{sys.executable}\nimport os, signal, sys, time\n"
        "def _linger(*_):\n"
        "    time.sleep(2)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGHUP, _linger)\n"
        "signal.signal(signal.SIGTERM, _linger)\n"
        f"open({str(started)!r}, 'a').write(f'{{os.getpid()}}\\n')\n"
        "time.sleep(300)\n"
    )


def _pane_pid(sock: str, session: str) -> int:
    shown = subprocess.run(
        ["tmux", "-S", sock, "display-message", "-p", "-t", session, "#{pane_pid}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return int(shown.stdout.strip())


def _gone_within(seconds: float, gone) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if gone():
            return True
        time.sleep(0.2)
    return gone()


def _process_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


@pytest.mark.real_tmux
def test_given_the_account_user_manager_and_an_agent_slow_to_exit_when_its_session_is_killed_then_no_session_slice_is_left_loaded(
    tmux_socket, tmp_path, monkeypatch
):
    runtime = _account_runtime_dir()
    if runtime is None:
        pytest.skip("no user systemd manager for this account")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    session = f"c-slice-probe-{uuid.uuid4().hex[:8]}"
    unit = session_scope_slice(session)
    assert unit is not None
    started = tmp_path / "started"

    def listed() -> str:
        return _account_systemctl(runtime, "list-units", "--all", "--plain", "--no-legend", "--", unit)

    try:
        _start_session(
            tmux_socket,
            tmp_path,
            session,
            rewrite_once_during_startup=False,
            extra_fakes={"claude": _lingering_agent(started)},
        )
        assert _wait_for_agent_start(tmux_socket, session, started), (
            f"the agent never started; pane: {_pane_history(tmux_socket, session)!r}"
        )
        supervisor = _pane_pid(tmux_socket, session)
        assert listed(), f"the agent did not run in {unit}, so its absence later would prove nothing"
        subprocess.run(["tmux", "-S", tmux_socket, "kill-session", "-t", session], capture_output=True, check=False)
        assert _gone_within(60, lambda: _process_gone(supervisor)), "the session's supervisor never exited"
        assert _gone_within(20, lambda: listed() == ""), f"the session left {unit} in the user manager: {listed()!r}"
    finally:
        _release(_lines(started))
        subprocess.run(["tmux", "-S", tmux_socket, "kill-server"], capture_output=True, check=False)
        if listed():
            _account_systemctl(runtime, "stop", "--", unit)
