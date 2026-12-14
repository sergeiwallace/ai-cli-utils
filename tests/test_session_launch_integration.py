"""Real tmux integration tests for `_do_session_launch`.

These tests run against a real ``tmux`` server on an isolated socket so we
exercise actual tmux ``new-session`` / ``has-session`` / ``kill-session``
behavior — not a mock. Everything downstream of tmux (the engine binary,
worktree creation, registry checks, etc.) is still mocked, except where a
test explicitly exercises production worktree creation or registry
resolution.
"""

import contextlib
import dataclasses
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import libtmux
import pytest
from conftest import tmux_runnable
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from launch_lock_holder import launch_lock_held_by_child
from launch_naming import FIRST_NAME, NAMED, human_names, titled  # noqa: F401
from process_ownership import watch_tmux_directory
from process_wait import process_wait_seconds

from ai_cli import launch_reporter, tmux_ownership, tmux_setup
from ai_cli.canonical_worktrees import register_canonical_worktree
from ai_cli.session_cli import install as cli_install
from ai_cli.session_launch.launch import _do_session_launch
from ai_cli.session_launch.remote import _REMOTE_SHELL_PROBE_CMD

_TMUX_RUNNABLE, _TMUX_SKIP_REASON = tmux_runnable()

# How long a stand-in session child must stay alive. These tests assert that a pane is
# still LIVE after a launch, so the child has to outlast the whole test rather than
# merely start it. `sleep 5` did not: under `-n auto` the assertion can land after the
# five seconds elapse, and `#{pane_dead}` reads "1" -- which surfaced as
# `assert ['1'] == ['0']`, a liveness contract failing because the fixture died on
# schedule. Nothing waits on these children; the fixture kills the server in teardown,
# so a long sleep costs no wall clock.
_LIVE_CHILD_COMMAND = "sleep 600"

#: Bounds a genuine failure to die, not the scheduler. See the reaper suite's
#: _PROCESS_WAIT_SECONDS for the measurement behind the generous value.
_DEAD_PANE_WAIT_SECONDS = process_wait_seconds()

pytestmark = [
    pytest.mark.usefixtures("refuse_the_hosts_naming_registry", "human_names"),
    pytest.mark.real_tmux,
    # This drives a REAL tmux server (libtmux.Server) against MSYS2's tmux, same
    # mechanism as test_session_launch_shell_resolution.py -- that file's skip
    # (PR #35) did not cover this one, and it hung the Windows CI job for the
    # full 15-minute job timeout on 2026-08-16 (run 31930040855, stalled at 94%
    # with no progress for ~10 minutes before being killed). Skip until MSYS2's
    # tmux socket/session behavior under GitHub's Windows runner is verified
    # deliberately.
    pytest.mark.skipif(
        sys.platform == "win32", reason="real tmux server behavior unverified under MSYS2 CI (PR #35 hang)"
    ),
]


@pytest.fixture
def tmux_server():
    """Isolated tmux server for integration tests.

    Each test gets its own socket path so sessions created in one test do not
    leak into another.

    The skip lives here rather than on the module, so it covers exactly the tests
    that drive a live server. The last test in this file mocks every tmux call and
    needs no server at all; skipping it alongside these would drop real coverage
    for an unrelated reason.
    """
    if not _TMUX_RUNNABLE:
        pytest.skip(_TMUX_SKIP_REASON)
    sock_dir = tempfile.mkdtemp(prefix="ai-cli-test-")
    sock = f"{sock_dir}/tmux.sock"
    with watch_tmux_directory(Path(sock_dir)):
        yield libtmux.Server(socket_path=sock)


def _new_live_session(
    server: "libtmux.Server", session_name: str, start_directory: str | None = None
) -> "libtmux.Session":
    """Create a detached session running the live child, and return it.

    The session is created without `-P` and then read back by name. libtmux's own
    `new_session` parses the record `new-session -P` prints, and on the macOS runner
    that parse twice failed in test setup with a record shorter than its format.
    Reading the session back goes through the same list the
    assertions already use, on a server that is up by then.
    """
    directory = ("-c", start_directory) if start_directory else ()
    created = server.cmd("new-session", "-d", "-s", session_name, *directory, _LIVE_CHILD_COMMAND)
    assert created.returncode == 0, created.stderr
    return server.sessions.get(session_name=session_name)


def _replace_with_live_session(
    server: "libtmux.Server", session: "libtmux.Session", session_name: str
) -> "libtmux.Session":
    """Kill *session* and create a live session named *session_name* in its place.

    Killing a server's only session makes tmux exit (`exit-empty` is on by default), and a
    `new-session` sent while that server shuts down fails with "server exited unexpectedly".
    A keepalive session holds the server up across the swap and is removed afterwards.
    """
    keepalive = _new_live_session(server, f"{session_name}-keepalive")
    session.kill()
    replacement = _new_live_session(server, session_name)
    keepalive.kill()
    return replacement


@pytest.fixture
def patched_subprocess(tmux_server, tmp_path):
    """Intercept tmux calls made by ``_do_session_launch`` and route them
    through the isolated libtmux server.

    Rather than re-invoking the tmux binary (which requires a bootstrapped
    server process and a valid TERM in CI), we service the two calls that
    matter — ``has-session`` and ``new-session`` — directly via libtmux, which
    handles server lifecycle internally.  All other tmux sub-commands and git
    calls are silently swallowed.  ``os.execvp`` is replaced so the final
    ``tmux attach-session`` exec doesn't replace the test process.

    Also patches ``get_xdg_state_home`` to redirect stable script writes to
    ``tmp_path`` instead of the real XDG state directory, and patches
    ``ai_cli.iterm2.subprocess.run`` so GUID eviction calls don't hit the
    real tmux binary.

    Yields the tmux server so tests can inspect created sessions.
    """
    server = tmux_server
    real_subprocess_run = subprocess.run
    real_capture_tmux_session_identity = tmux_ownership.capture_tmux_session_identity
    server._tmux_commands = []
    server._execvp_calls = []

    class _OK:
        returncode = 0
        stdout = ""
        stderr = ""

    class _FAIL:
        returncode = 1
        stdout = ""
        stderr = ""

    class _FAIL_AFTER_RETURN_CODE_OBSERVED:
        stdout = ""
        stderr = ""

        @property
        def returncode(self):
            after_configuration_failure = getattr(server, "_after_configuration_failure", None)
            if after_configuration_failure is not None:
                server._after_configuration_failure = None
                after_configuration_failure()
            return 1

    def fake_run(cmd, *args, **kwargs):
        if not isinstance(cmd, (list, tuple)) or not cmd:
            return subprocess.run.__wrapped__(cmd, *args, **kwargs)  # type: ignore[attr-defined]
        head = cmd[0]
        sub = cmd[1] if len(cmd) > 1 else ""

        if head == "tmux":
            server._tmux_commands.append(list(cmd))
            if sub == "-V":
                # A version answer, because the launcher now DECIDES on it: a
                # fake that returned empty stdout here made the launch conclude
                # tmux could not run and degrade to bare, so every session
                # assertion below failed on an empty session list.
                return type("TmuxVersion", (), {"returncode": 0, "stdout": "tmux 3.7c\n", "stderr": ""})()

            if sub == "has-session":
                # Ask the real server: tmux's own target resolution IS the behavior
                # under test (a bare name is a prefix match, `=NAME` is exact), so a
                # name comparison here would hide exactly that.
                return real_subprocess_run(
                    ["tmux", "-S", str(server.socket_path), *cmd[1:]], capture_output=True, check=False
                )

            if sub == "new-session":
                # Create via libtmux — avoids server bootstrap / TERM requirements.
                try:
                    s_idx = cmd.index("-s")
                    session_name = cmd[s_idx + 1]
                except (ValueError, IndexError):
                    session_name = "unknown"
                try:
                    created = _new_live_session(server, session_name)
                except Exception:
                    return _FAIL()
                return type("TmuxCreated", (), {"returncode": 0, "stdout": f"{created.id}\n", "stderr": ""})()

            if sub == "list-panes":
                # Query the real server so dead-pane detection reflects true state.
                # Use the captured real subprocess.run, not the module-level name --
                # that name is itself patched to this same fake_run for the whole
                # test, so calling `subprocess.run(...)` here would recurse forever.
                result = real_subprocess_run(
                    ["tmux", "-S", str(server.socket_path), *cmd[1:]],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                after_list_panes = getattr(server, "_after_list_panes", None)
                if after_list_panes is not None:
                    server._after_list_panes = None
                    after_list_panes()
                return result

            if sub in {
                "display-message",
                "if-shell",
                "switch-client",
                "show-options",
                "list-clients",
                "list-sessions",
                "set-hook",
            }:
                return real_subprocess_run(
                    ["tmux", "-S", str(server.socket_path), *cmd[1:]],
                    capture_output=True,
                    text=kwargs.get("text", False),
                    check=False,
                )

            if "remain-on-exit" in cmd:
                # The first configuration step; either form of it (pane or window option).
                after_configuration_failure = getattr(server, "_after_configuration_failure", None)
                if after_configuration_failure is not None:
                    return _FAIL_AFTER_RETURN_CODE_OBSERVED()

            if sub in {"set-option", "set-window-option"}:
                before_creation_marker = getattr(server, "_before_creation_marker", None)
                if before_creation_marker is not None and sub == "set-option" and "@ai_cli_session_generation" in cmd:
                    server._before_creation_marker = None
                    before_creation_marker()
                return real_subprocess_run(
                    ["tmux", "-S", str(server.socket_path), *cmd[1:]],
                    capture_output=True,
                    text=kwargs.get("text", False),
                    check=False,
                )

            if sub == "kill-session":
                # Actually remove the matching session so a subsequent has-session
                # check (dead-pane recreate path) sees it gone, same as real tmux.
                try:
                    target = cmd[cmd.index("-t") + 1]
                except (ValueError, IndexError):
                    return _OK()
                match = next((s for s in server.sessions if s.name == target), None)
                if match is not None:
                    with contextlib.suppress(Exception):
                        match.kill()
                return _OK()

            # Other tmux configuration calls — silently succeed.
            return _OK()

        if head == "git":
            if getattr(server, "_real_git", False):
                return real_subprocess_run(cmd, *args, **kwargs)
            return _OK()

        # Pass anything else through to the REAL subprocess.run, captured before
        # the patch. Calling the module-level name would recurse into this very
        # fake, and re-appending check= on top of the caller's kwargs raised
        # TypeError for every caller that already passed it -- both latent for as
        # long as this module skipped on hosts without a runnable tmux.
        return real_subprocess_run(cmd, *args, **kwargs)

    def capture_tmux_session_identity(*args, **kwargs):
        identity = real_capture_tmux_session_identity(*args, **kwargs)
        after_identity_capture = getattr(server, "_after_identity_capture", None)
        if identity is not None and after_identity_capture is not None:
            server._after_identity_capture = None
            after_identity_capture()
        return identity

    def fake_execvp(file, args):
        # tmux attach-session is the final exec — raise SystemExit so the
        # test process survives while the call is still recorded.
        server._execvp_calls.append((file, list(args)))
        raise SystemExit(0)

    with (
        patch("ai_cli.main.subprocess.run", side_effect=fake_run),
        patch("ai_cli.iterm2.subprocess.run", side_effect=fake_run),
        patch(
            "ai_cli.tmux_ownership.capture_tmux_session_identity",
            side_effect=capture_tmux_session_identity,
        ),
        patch("ai_cli.main.os.execvp", side_effect=fake_execvp),
        patch("ai_cli.main.get_xdg_state_home", return_value=tmp_path),
    ):
        yield server


def _base_launch_kwargs(name: str = "") -> dict:
    """A launch of the existing slot ``name``, or of a new session named ``FIRST_NAME``."""
    new = not name.startswith("c-") and not name.rsplit("-", 1)[-1].isdigit()
    return {
        "engine": "c",
        "name": name,
        "naming": NAMED if new else None,
        "resume": False,
        "once": False,
        "bare": False,
        "notify": False,
        "sandbox": False,
        "no_worktree": True,  # skip worktree creation to keep the test hermetic
        "remote": False,
        "project": "",
        "is_remote": False,
        "project_prefix_override": "myproject",
        "extra_args": [],
        "config": {"worktree": {"enabled": False}},
    }


@pytest.fixture
def uppercase_prefix_repo(tmp_path, monkeypatch):
    """Create a clone whose raw uppercase prefix resolves through a per-machine tier.

    The fleet registry refuses an uppercase repo alias, so the uppercase prefix this
    case needs arrives the way it still can: the repository's own ``[tool.ai-cli]``
    metadata, which keeps the looser task-prefix form.
    """

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True, text=True)

    remote = tmp_path / "origin.git"
    git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "main", cwd=seed)
    git("config", "user.email", "test@example.com", cwd=seed)
    git("config", "user.name", "user", cwd=seed)
    (seed / "README.md").write_text("base\n")
    git("add", "README.md", cwd=seed)
    git("commit", "-q", "-m", "initial", cwd=seed)
    git("push", "-q", str(remote), "main", cwd=seed)

    repo = tmp_path / "myproject"
    git("clone", "-q", str(remote), str(repo), cwd=tmp_path)
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "APP"\n')
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: tmp_path)
    monkeypatch.setattr("ai_cli.config._get_project_registry_path", lambda: None)
    monkeypatch.setattr("ai_cli.config.load_config", dict)
    monkeypatch.setattr("ai_cli.session._get_projects_dir", lambda: tmp_path)
    return repo


def test_given_new_session_when_launched_then_tmux_session_created(patched_subprocess):
    """A call to ``_do_session_launch`` must create a tmux session on the server."""
    server = patched_subprocess
    assert list(server.sessions) == []

    with (
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs())

    session_names = [s.name for s in server.sessions]
    assert "c-myproject-tst-ada" in session_names, f"expected c-myproject-tst-ada in {session_names}"


def test_given_existing_session_when_relaunched_then_attaches_not_creates(patched_subprocess):
    """If a tmux session already exists, ``_do_session_launch`` must attach to it,
    not create a new one."""
    server = patched_subprocess
    # Pre-create the target session directly via libtmux
    _new_live_session(server, "c-myproject-tst-2")
    before_ids = {s.id for s in server.sessions}
    assert any(s.name == "c-myproject-tst-2" for s in server.sessions)

    with (
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs(name="2"))

    after = {s.name: s.id for s in server.sessions}
    # Must still have exactly one c-myproject-tst-2, and its id must be unchanged
    assert "c-myproject-tst-2" in after
    # The existing session id must survive — i.e. no new-session was issued
    assert after["c-myproject-tst-2"] in before_ids


def test_given_an_existing_remote_session_when_an_ssh_reattach_reruns_the_remote_launch_then_it_attaches_and_starts_nothing(
    patched_subprocess,
):
    """The remote half of a transport reattach: the remote ``ai c --is-remote NAME`` the
    ssh ladder reruns must attach to the session already running there, never start a
    second Claude Code session against the same work."""
    server = patched_subprocess
    existing = _new_live_session(server, "c-r-myproject-tst-2")
    before = {s.name: s.id for s in server.sessions}

    with (
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        _tmux_versions_agreeing(),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**{**_base_launch_kwargs(name="2"), "is_remote": True})

    assert {s.name: s.id for s in server.sessions} == before
    assert not [cmd for cmd in server._tmux_commands if "new-session" in cmd]
    attach_targets = [args for _file, args in server._execvp_calls if "attach-session" in args]
    assert attach_targets, f"no tmux attach was exec'd: {server._execvp_calls}"
    assert any(existing.name in " ".join(args) for args in attach_targets)


def test_given_existing_session_when_reattached_on_a_terminal_then_its_input_modes_are_cleared_before_tmux_attaches(
    patched_subprocess, monkeypatch
):
    """A reattach hands the terminal to a tmux client in whatever key mode it is already in.

    Nothing cleared it on the way in, only on the way out of a session that ended cleanly or
    dropped under this launcher. A terminal that last ran a program which died without its own
    cleanup (a killed launcher, a hand-run ``ssh`` + ``tmux attach`` that dropped, a local agent
    that crashed) still had extended-key and mouse reporting on, and tmux never clears a kitty
    keyboard flag, so keys reached the session as escape-sequence text.
    """
    # Local: the pty module does not exist on Windows, where this module is skipped.
    import pty
    import select

    from ai_cli.transport import _TERMINAL_RESTORE

    server = patched_subprocess
    _new_live_session(server, "c-myproject-tst-2")
    leader, follower = pty.openpty()
    terminal = os.fdopen(os.dup(follower), "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", terminal)
    try:
        with (
            _tmux_versions_agreeing(),
            patch("ai_cli.config.validate_registry_completeness", return_value=True),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.config.get_current_project_name", return_value="myproject"),
            patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
            patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
            patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
            patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
            patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
            patch("ai_cli.session._resolve_is_remote", return_value=False),
        ):
            with pytest.raises(SystemExit):
                _do_session_launch(**_base_launch_kwargs(name="2"))
        terminal.flush()
        received = b""
        while select.select([leader], [], [], 0.2)[0]:
            received += os.read(leader, 65536)
    finally:
        terminal.close()
        os.close(follower)
        os.close(leader)

    assert [args[1] for _file, args in server._execvp_calls] == ["attach-session"]
    assert _TERMINAL_RESTORE.encode() in received, f"the terminal reached tmux attach uncleared: {received!r}"


def test_given_no_remote_session_when_relaunched_by_hand_on_a_terminal_then_its_input_modes_are_cleared_before_tmux_attaches(
    patched_subprocess, monkeypatch
):
    """A hand relaunch of an exited session (`ai c <n> -R`) creates a fresh remote session and attaches it.

    The terminal is the one the user typed into, and it still holds whatever keyboard mode its
    last program left. tmux does not parse kitty "report all keys" sequences, so a terminal left
    in that mode turns every typed letter into an Alt+[ key and literal digits in the pane, and
    the session cannot be typed into. This create-then-attach path must clear the
    modes as the reattach path does.
    """
    # Local: the pty module does not exist on Windows, where this module is skipped.
    import pty
    import select

    from ai_cli.transport import _TERMINAL_RESTORE

    server = patched_subprocess
    kwargs = _base_launch_kwargs(name="2")
    kwargs.update(is_remote=True)
    leader, follower = pty.openpty()
    terminal = os.fdopen(os.dup(follower), "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", terminal)
    try:
        with (
            _tmux_versions_agreeing(),
            patch("ai_cli.config.validate_registry_completeness", return_value=True),
            patch("ai_cli.session_launch.remote._resolve_remote_project", return_value=("", "")),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.session._tmux_session_names", side_effect=lambda: [s.name for s in server.sessions]),
            patch("ai_cli.config.get_current_project_name", return_value="myproject"),
            patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
            patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
            patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
            patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
            patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        ):
            with pytest.raises(SystemExit):
                _do_session_launch(**kwargs)
        terminal.flush()
        received = b""
        while select.select([leader], [], [], 0.2)[0]:
            received += os.read(leader, 65536)
    finally:
        terminal.close()
        os.close(follower)
        os.close(leader)

    assert [s.name for s in server.sessions] == ["c-r-myproject-tst-2"]
    assert [args[1:3] for _file, args in server._execvp_calls] == [["attach-session", "-d"]]
    assert _TERMINAL_RESTORE.encode() in received, f"the terminal reached tmux attach uncleared: {received!r}"


@pytest.mark.parametrize("sandbox", [False, True])
def test_given_a_longer_name_live_when_a_prefix_of_it_is_launched_then_it_is_created_and_the_other_untouched(
    patched_subprocess, capsys, sandbox
):
    """tmux resolves a bare `-t NAME` by exact name, then by unique PREFIX.

    So with only `c-myproject-tst-adam` running, `has-session -t c-myproject-tst-ada`
    succeeds: the launch for the new session ada decided it already existed and
    attached to adam instead, and with --sandbox it captured adam's identity
    through the same target and killed it as the session "to replace". (The bug was
    found with index slots 1 and 10; a first name that prefixes another is the same case.)
    """
    server = patched_subprocess
    neighbour = _new_live_session(server, f"c-myproject-tst-{FIRST_NAME}m")
    neighbour_id = neighbour.id
    # Owned, as every session this launcher creates is, so --sandbox would accept it.
    marked = server.cmd("set-option", "-t", neighbour_id, "@ai_cli_session_generation", "test-generation")
    assert marked.returncode == 0, marked.stderr
    kwargs = _base_launch_kwargs()
    kwargs["sandbox"] = sandbox

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**kwargs)

    _assert_launch_reached_exec(server, capsys)
    after = {s.name: s.id for s in server.sessions}
    assert after.get(f"c-myproject-tst-{FIRST_NAME}m") == neighbour_id, "the launch replaced the longer-named session"
    assert f"c-{titled('myproject-tst')}" in after, "the new session was never created"
    attach_target = server._execvp_calls[-1][1][-1]
    assert attach_target not in {f"c-myproject-tst-{FIRST_NAME}m", neighbour_id}, (
        f"attached to the longer-named session via {attach_target!r}"
    )


@pytest.mark.parametrize("resume", [False, True])
def test_given_locally_launched_session_when_remote_client_relaunches_it_then_attaches_without_converting_it(
    patched_subprocess, capsys, resume
):
    """`ai c <n> -R` from another machine reaches this host as `--is-remote` with the
    full session name the allocator returned. A session this host launched itself
    (`c-hub-chief-1`) must be attached, never duplicated as `c-r-hub-chief-1`,
    and its script must stay the local one it was launched with."""
    server = patched_subprocess
    _new_live_session(server, "c-hub-chief-1")
    before_ids = {s.id for s in server.sessions}
    kwargs = _base_launch_kwargs(name="c-hub-chief-1")
    kwargs.update(is_remote=True, resume=resume, project_prefix_override="hub")
    engine_script = MagicMock(return_value=f"{_LIVE_CHILD_COMMAND}\n")

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session_launch.remote._resolve_remote_project", return_value=("", "")),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.session._tmux_session_names", side_effect=lambda: [s.name for s in server.sessions]),
        patch("ai_cli.config.get_current_project_name", return_value="myhub"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", engine_script),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**kwargs)

    _assert_launch_reached_exec(server, capsys)
    assert [s.name for s in server.sessions] == ["c-hub-chief-1"]
    assert {s.id for s in server.sessions} == before_ids
    assert not any(cmd[1:2] == ["new-session"] for cmd in server._tmux_commands)
    attach = (
        ["tmux", "attach-session", "-t", "c-hub-chief-1"]
        if resume
        else ["tmux", "attach-session", "-d", "-t", "c-hub-chief-1"]
    )
    assert server._execvp_calls == [("tmux", attach)]
    if not resume:
        assert engine_script.call_args.kwargs["is_remote"] is False
        assert engine_script.call_args.args[3] == "c-hub-"


@pytest.mark.parametrize("name", ["2", "c-r-myproject-tst-2"])
def test_given_live_remote_session_when_project_dir_is_absent_then_attaches_in_own_directory(
    patched_subprocess, tmp_path, capsys, name
):
    server = patched_subprocess
    target = "c-r-myproject-tst-2"
    existing = _new_live_session(server, target, start_directory=str(tmp_path))
    before_id = existing.id
    absent = tmp_path / "projects" / "otherproject"
    kwargs = _base_launch_kwargs(name=name)
    kwargs.update(is_remote=True, project="otherproject")

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config._find_project_dir", return_value=absent),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.session._tmux_session_names", side_effect=lambda: [s.name for s in server.sessions]),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.main.os.chdir") as chdir,
    ):
        with pytest.raises(SystemExit) as exc_info:
            _do_session_launch(**kwargs)

    _assert_launch_reached_exec(server, capsys)
    assert exc_info.value.code == 0
    chdir.assert_called_once_with(tmp_path)
    assert {s.name: s.id for s in server.sessions} == {target: before_id}
    assert not any(cmd[1:2] == ["new-session"] for cmd in server._tmux_commands)
    assert server._execvp_calls == [("tmux", ["tmux", "attach-session", "-d", "-t", target])]


def test_given_fresh_remote_session_when_project_dir_is_absent_then_refuses_before_creation(
    patched_subprocess, tmp_path, capsys
):
    server = patched_subprocess
    absent = tmp_path / "projects" / "otherproject"
    kwargs = _base_launch_kwargs(name="2")
    kwargs.update(is_remote=True, project="otherproject")

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config._find_project_dir", return_value=absent),
        patch("ai_cli.session._tmux_session_names", return_value=[]),
        patch("ai_cli.main.os.chdir") as chdir,
    ):
        with pytest.raises(SystemExit) as exc_info:
            _do_session_launch(**kwargs)

    assert exc_info.value.code == 1
    assert str(absent) in capsys.readouterr().err
    chdir.assert_not_called()
    assert not server._execvp_calls
    assert not any(cmd[1:2] == ["new-session"] for cmd in server._tmux_commands)
    assert not server.sessions


@pytest.mark.parametrize("project_exists", [False, True])
def test_given_live_remote_worktree_when_launched_from_elsewhere_then_reuses_own_checkout(
    patched_subprocess, tmp_path, monkeypatch, capsys, project_exists
):
    server = patched_subprocess
    server._real_git = True
    repo = tmp_path / "myproject"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n')

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)

    git("init", "-q")
    git("-c", "user.name=user", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty", "-m", "initial")
    worktree = repo / ".worktrees" / "myproject-tst-2"
    git("worktree", "add", "--detach", str(worktree))
    target = "c-r-myproject-tst-2"
    existing = _new_live_session(server, target, start_directory=str(worktree))
    before_id = existing.id
    register_canonical_worktree(worktree, engine="c", session_name=target)
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    selected = tmp_path / "otherproject"
    if project_exists:
        selected.mkdir()
    kwargs = _base_launch_kwargs(name="2")
    kwargs.update(is_remote=True, project="otherproject", no_worktree=False, config={"worktree": {"enabled": True}})

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config._find_project_dir", return_value=selected),
        patch("ai_cli.session._tmux_session_names", side_effect=lambda: [s.name for s in server.sessions]),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch("ai_cli.session_launch.launch.pull_rebase_autostash", return_value=(MagicMock(returncode=0), None)),
    ):
        with pytest.raises(SystemExit) as exc_info:
            _do_session_launch(**kwargs)

    _assert_launch_reached_exec(server, capsys)
    assert exc_info.value.code == 0
    assert {s.name: s.id for s in server.sessions} == {target: before_id}
    assert server._execvp_calls == [("tmux", ["tmux", "attach-session", "-d", "-t", target])]
    assert [
        entry for entry in git("worktree", "list", "--porcelain").stdout.splitlines() if entry.startswith("worktree ")
    ] == [f"worktree {repo}", f"worktree {worktree}"]
    assert not (unrelated / ".worktrees").exists()
    assert not (selected / ".worktrees").exists()


@pytest.mark.parametrize("registered_by", ["session-start-hook", "nobody"])
def test_given_dead_remote_session_when_relaunched_from_elsewhere_then_reuses_its_worktree(
    patched_subprocess, tmp_path, monkeypatch, capsys, registered_by
):
    """`ai c 1 -R` (with or without -p) against a session whose pane died.

    The canonical registry is keyed by path and every registration overwrites the
    entry's engine and name, so the launcher's own `(c, c-r-<ai_name>)` entry is
    replaced moments later by a Claude Code SessionStart hook writing
    `(claude-session-start, <ai_name>)`. That hook shape is what a real host holds.
    With the pane dead, tmux reports no `pane_current_path`, so a lookup that
    only knew the launcher's shape had nothing left and refused:
    "cannot resolve directory for c-r-<ai_name>".

    `nobody`: a session with no registry entry at all (pruned, or launched before
    registration existed) still records where it was started, which is the
    repository the launcher stood in.
    """
    server = patched_subprocess
    server._real_git = True
    repo = tmp_path / "myproject"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n')

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)

    git("init", "-q")
    git("-c", "user.name=user", "-c", "user.email=test@example.com", "commit", "-q", "--allow-empty", "-m", "initial")
    worktree = repo / ".worktrees" / "myproject-tst-2"
    git("worktree", "add", "--detach", str(worktree))
    target = "c-r-myproject-tst-2"
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    if registered_by == "session-start-hook":
        register_canonical_worktree(worktree, engine="claude-session-start", session_name="myproject-tst-2")
        # Started somewhere unhelpful, so only the registry can name the worktree.
        monkeypatch.chdir(unrelated)
    else:
        monkeypatch.chdir(repo)
    _create_dead_session(server, target)
    monkeypatch.chdir(unrelated)
    selected = tmp_path / "otherproject"
    kwargs = _base_launch_kwargs(name="2")
    kwargs.update(is_remote=True, project="otherproject", no_worktree=False, config={"worktree": {"enabled": True}})

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config._find_project_dir", return_value=selected),
        patch("ai_cli.session._tmux_session_names", side_effect=lambda: [s.name for s in server.sessions]),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session_launch.launch.pull_rebase_autostash", return_value=(MagicMock(returncode=0), None)),
    ):
        with pytest.raises(SystemExit) as exc_info:
            _do_session_launch(**kwargs)

    _assert_launch_reached_exec(server, capsys)
    assert exc_info.value.code == 0
    # The dead session was replaced by a live one under the same name. (Not compared
    # by session id: killing a server's only session ends that server, and the next
    # one numbers its first session $0 again.)
    assert [s.name for s in server.sessions] == [target]
    assert server.cmd("list-panes", "-t", target, "-F", "#{pane_dead}").stdout == ["0"]
    # ...in the session's own checkout: no second worktree anywhere.
    assert [
        entry for entry in git("worktree", "list", "--porcelain").stdout.splitlines() if entry.startswith("worktree ")
    ] == [f"worktree {repo}", f"worktree {worktree}"]
    assert not (unrelated / ".worktrees").exists()
    assert not selected.exists()


_LOCAL_HOME_SESSION = "c-myproject-tst-2"


def _register_local_session(name: str, cwd: Path) -> None:
    """Record ``name`` as this host's own launched session, the row its boot relaunch replays."""
    from ai_cli import session_launch_state

    session_launch_state.register_launch(
        name,
        new_start=True,
        engine="c",
        cwd=cwd,
        project="myproject",
        project_prefix="myproject",
        options={},
        extra_args=[],
    )


def _local_record(name: str) -> dict:
    from ai_cli import session_registry

    return next(r for r in session_registry.load_registry()["sessions"] if r["name"] == name)


def _remote_side_launch(server, **overrides):
    """Run the launch `ai c NAME -R` hands this host over ssh (`ai c --is-remote ...`)."""
    kwargs = _base_launch_kwargs(name="2")
    kwargs.update(is_remote=True, **overrides)
    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session_launch.remote._resolve_remote_project", return_value=("", "")),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.session._tmux_session_names", side_effect=lambda: [s.name for s in server.sessions]),
        patch(
            "ai_cli.session_registry._local_session_alive",
            side_effect=lambda name, **_kwargs: name in [s.name for s in server.sessions],
        ),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        pytest.raises(SystemExit) as exc_info,
    ):
        _do_session_launch(**kwargs)
    return exc_info.value.code


def test_given_home_of_a_registered_local_session_that_is_not_running_when_launched_from_elsewhere_then_refuses_with_the_remedy(
    patched_subprocess, tmp_path, capsys
):
    """After a host stop, its own session is registered but has no tmux session until the
    host's boot relaunch brings it back. A remote launch there would allocate
    `c-r-<ai_name>` in that session's worktree, and the boot relaunch would then start the
    local session in the same worktree beside it."""
    server = patched_subprocess
    _register_local_session(_LOCAL_HOME_SESSION, tmp_path)

    code = _remote_side_launch(server)

    err = capsys.readouterr().err
    assert code == 1, err
    assert _LOCAL_HOME_SESSION in err
    assert "registered on this host but not running" in err
    assert "-T/--take-over" in err
    assert "ai c myproject-tst-2 -r" in err
    assert not server.sessions
    assert not any(cmd[1:2] == ["new-session"] for cmd in server._tmux_commands)
    assert not server._execvp_calls
    assert "remote_takeover" not in _local_record(_LOCAL_HOME_SESSION)


def test_given_home_of_a_live_local_session_when_launched_from_elsewhere_then_attaches_it(
    patched_subprocess, tmp_path, capsys
):
    server = patched_subprocess
    _register_local_session(_LOCAL_HOME_SESSION, tmp_path)
    before_id = _new_live_session(server, _LOCAL_HOME_SESSION).id

    code = _remote_side_launch(server, name=_LOCAL_HOME_SESSION)

    _assert_launch_reached_exec(server, capsys)
    assert code == 0
    assert {s.name: s.id for s in server.sessions} == {_LOCAL_HOME_SESSION: before_id}
    assert server._execvp_calls == [("tmux", ["tmux", "attach-session", "-d", "-t", _LOCAL_HOME_SESSION])]
    assert "remote_takeover" not in _local_record(_LOCAL_HOME_SESSION)


def test_given_home_of_a_registered_local_session_that_is_not_running_when_taken_over_then_launches_and_boot_relaunch_skips_it(
    patched_subprocess, tmp_path, capsys
):
    from ai_cli import session_run_state

    server = patched_subprocess
    _register_local_session(_LOCAL_HOME_SESSION, tmp_path)

    code = _remote_side_launch(server, take_over=True)

    _assert_launch_reached_exec(server, capsys)
    assert code == 0
    assert [s.name for s in server.sessions] == ["c-r-myproject-tst-2"]
    record = _local_record(_LOCAL_HOME_SESSION)
    assert record["remote_takeover"]["session"] == "c-r-myproject-tst-2"
    veto = session_run_state.boot_veto(
        record,
        cfg=session_run_state.DEFAULTS | {"on_boot": True},
        host=record["owning_host"],
        boot_id="next-boot",
        alive=False,
    )
    assert veto == "home taken over by remote session c-r-myproject-tst-2"


@pytest.mark.parametrize("pane", ["live", "dead"])
def test_given_session_running_in_its_worktree_when_reattached_then_its_git_state_is_left_alone(
    patched_subprocess, tmp_path, monkeypatch, capsys, pane
):
    """A reattach must not run git mutations under a running agent.

    The launch's worktree sync -- an index "auto-heal" that resets the index to HEAD
    once more than 50 deletions are staged, then `git pull --rebase --autostash`
    with `rebase --abort` + `restore --staged .` on failure -- ran for every launch,
    before the has-session check that knows a live process owns the checkout. So
    reattaching to an agent that had staged a directory removal silently unstaged it.

    `dead`: a session whose pane died is replaced, not attached, so its checkout is
    still synchronized before the new engine starts. That is the half of the
    contract that keeps "skip the sync" from becoming "never sync".
    """
    server = patched_subprocess
    server._real_git = True
    repo = tmp_path / "myproject"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n')

    def git(*args, cwd=repo):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)

    git("init", "-q", "-b", "main")
    for index in range(51):
        (repo / f"file{index}.txt").write_text(f"{index}\n")
    git("add", ".")
    git("-c", "user.name=user", "-c", "user.email=test@example.com", "commit", "-q", "-m", "initial")
    # A session worktree is anchored to a remote branch, which the reuse path checks.
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], capture_output=True, check=True)
    git("remote", "add", "origin", str(origin))
    git("push", "-q", "origin", "main")
    git("fetch", "-q", "origin")
    worktree = repo / ".worktrees" / "myproject-tst-2"
    git("worktree", "add", "-q", "-b", "wt-myproject-tst-2", str(worktree))
    # The running agent's own work in progress: a 51-file removal, staged.
    git("rm", "-q", *[f"file{index}.txt" for index in range(51)], cwd=worktree)
    head_before = git("rev-parse", "HEAD", cwd=worktree).stdout

    def staged_deletions() -> int:
        return len(git("diff", "--cached", "--name-only", "--diff-filter=D", cwd=worktree).stdout.splitlines())

    assert staged_deletions() == 51
    target = "c-myproject-tst-2"
    if pane == "live":
        _new_live_session(server, target, start_directory=str(worktree))
    else:
        _create_dead_session(server, target)
    monkeypatch.chdir(repo)
    kwargs = _base_launch_kwargs(name="2")
    kwargs.update(no_worktree=False, config={"worktree": {"enabled": True}})

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            _do_session_launch(**kwargs)

    _assert_launch_reached_exec(server, capsys)
    assert exc_info.value.code == 0
    if pane == "live":
        assert staged_deletions() == 51, "the reattach rewrote the running agent's index"
        assert git("rev-parse", "HEAD", cwd=worktree).stdout == head_before
    else:
        assert staged_deletions() == 0, "a replaced dead session's worktree must still be synchronized"


def _create_dead_session(server: "libtmux.Server", session_name: str) -> None:
    """Pre-create ``session_name`` with a pane that is already dead.

    A supervisor crash leaves the tmux session alive with a dead
    pane; tmux only keeps it around because ``remain-on-exit`` is set (as the
    real launch path does at creation). Mirrors
    ``test_stale_session_reaper.py``'s ``_create_dead_managed_session`` -- but
    goes through ``server.cmd()`` (libtmux's own Popen-based transport)
    instead of ``subprocess.run``, because ``patched_subprocess`` replaces the
    real ``subprocess.run`` for the whole test (``ai_cli.main`` imports the
    ``subprocess`` module directly, so patching ``ai_cli.main.subprocess.run``
    replaces the same shared attribute a bare ``subprocess.run`` call would
    hit) -- a raw ``subprocess.run(["tmux", ...])`` call here would silently
    route through the fixture's fake instead of a real tmux invocation.
    """
    created = server.cmd("new-session", "-d", "-s", session_name, "sh", "-c", "read ignored; exit 0")
    assert created.returncode == 0, created.stderr
    assert server.cmd("set-window-option", "-t", session_name, "remain-on-exit", "on").returncode == 0
    assert server.cmd("set-option", "-t", session_name, "@ai_cli_session_generation", "test-generation").returncode == 0
    assert server.cmd("send-keys", "-t", session_name, "done", "Enter").returncode == 0
    deadline = time.monotonic() + _DEAD_PANE_WAIT_SECONDS
    while time.monotonic() < deadline:
        result = server.cmd("list-panes", "-t", session_name, "-F", "#{pane_dead}")
        if result.returncode == 0 and result.stdout == ["1"]:
            return
        time.sleep(0.05)
    pytest.fail("tmux pane did not become dead")


def _assert_launch_reached_exec(server, capsys) -> None:
    """A launch that aborted is not a launch that ran.

    `pytest.raises(SystemExit)` is satisfied by ANY exit, including the error exits
    `_do_session_launch` takes when it refuses to replace a session it cannot prove it
    owns. Every assertion after such an exit is then made against a session the launch
    never touched, and the failure surfaces far from the cause -- which is how a dead
    pane got reported as "recreates_not_attaches" failing rather than as the launch
    declining. The normal end of a launch is the `execvp` into tmux, which the fixture
    records, so requiring it pins the difference.
    """
    captured = capsys.readouterr()
    assert server._execvp_calls, (
        "the launch exited before exec'ing tmux, so it never reached the recreate "
        f"decision; stdout={captured.out[-800:]!r} stderr={captured.err[-800:]!r}"
    )


@contextlib.contextmanager
def _tmux_versions_agreeing():
    """Neutralise the launch's client/server tmux version preflight.

    `_do_session_launch` exits 1 when the tmux client and the running server report
    different versions, which is correct -- a session created against a mismatched
    server is unattachable. The CI runner trips it (`tmux -V` reports 3.7c while the
    isolated server reports 3.4), so the launch refused and never reached the
    recreate-vs-attach decision these tests are about; they then failed on a dead pane
    the launch had never been given a chance to replace.

    Patched rather than skipped. A skip after the tmux server is built is what
    `test_skip_hygiene.py` forbids, and it made all three Windows jobs red when I tried
    it. Patching also keeps these tests hermetic instead of environment-dependent, which
    is what they were already doing for the registry, iterm2, and remote-probe
    preflights.

    No coverage is lost: the refusal itself is asserted in
    tests/test_tmux_launch_report.py, including that the launch consults it. Only the
    real versions are replaced, by making the server report the client's; every other
    field of the report stays real.
    """
    real_probe = tmux_setup.probe

    def agreeing_probe(*args, **kwargs):
        report = real_probe(*args, **kwargs)
        if report.server_version is None or report.client_version is None:
            return report
        return dataclasses.replace(report, server_version=report.client_version)

    with patch.object(tmux_setup, "probe", agreeing_probe):
        yield


def _recreate_stage_diagnostic(server, session_name: str) -> str:
    """Which of the three recreate stages refused, in the launcher's own terms.

    `_do_session_launch` decides recreate-vs-attach by locating the session as a
    reaper candidate, capturing its fingerprint, and fencing the kill -- and it
    swallows every failure into `fingerprint = None`. So a dead session that is
    attached instead of recreated looks identical whichever stage declined, both here
    and in production. This reports each stage separately.
    """
    from ai_cli import stale_session_reaper as reaper

    adapter = reaper.SubprocessTmuxAdapter()
    try:
        sessions = adapter.sessions()
    except Exception as exc:
        return f"sessions() raised {exc!r}"
    candidate = next((item for item in sessions if item.session_name == session_name), None)
    if candidate is None:
        return f"no candidate named {session_name!r} among {[i.session_name for i in sessions]!r}"
    try:
        fingerprint = adapter.capture_fingerprint(candidate)
    except Exception as exc:
        return f"capture_fingerprint raised {exc!r} for {candidate!r}"
    if fingerprint is None:
        return f"capture_fingerprint returned None for {candidate!r}"
    return f"fingerprint={fingerprint!r}; fence_and_kill -> {adapter.fence_and_kill(candidate.session_id, fingerprint)}"


def test_given_existing_session_with_dead_pane_when_relaunched_then_recreates_not_attaches(
    patched_subprocess,
    capsys,
):
    """A session left behind by a supervisor crash (a regression seen on a real session)
    has a dead pane but tmux keeps the session alive. A naive reattach shows
    the frozen final output forever; ``_do_session_launch`` must instead kill
    the dead session and create a genuinely fresh one."""
    server = patched_subprocess
    _create_dead_session(server, "c-myproject-tst-3")

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs(name="3"))

    _assert_launch_reached_exec(server, capsys)
    after = {s.name: s.id for s in server.sessions}
    assert "c-myproject-tst-3" in after
    pane_dead = server.cmd("list-panes", "-t", "c-myproject-tst-3", "-F", "#{pane_dead}")
    assert pane_dead.stdout == ["0"], (
        # A dead pane here means the recreated session's child did not survive the
        # launch. Show what it was and what the pane holds, because "['1'] != ['0']"
        # alone cannot distinguish a child that exited from one that never started.
        f"the recreated session's pane is dead; child={_LIVE_CHILD_COMMAND!r} "
        f"panes={server.cmd('list-panes', '-t', 'c-myproject-tst-3', '-F', '#{pane_id}=#{pane_pid}=#{pane_dead}=#{pane_start_command}').stdout!r} "
        f"recreate_stage: {_recreate_stage_diagnostic(server, 'c-myproject-tst-3')}"
    )


def test_given_dead_session_replaced_after_observation_when_relaunched_then_live_replacement_survives(
    patched_subprocess,
    capsys,
):
    """A live session that reuses a dead session's name must never be killed."""
    server = patched_subprocess
    session_name = "c-myproject-tst-4"
    _create_dead_session(server, session_name)
    replacement_id = None

    def replace_dead_session_with_live_replacement() -> None:
        nonlocal replacement_id
        original = next(session for session in server.sessions if session.name == session_name)
        replacement = _replace_with_live_session(server, original, session_name)
        assert (
            server.cmd(
                "set-option", "-t", session_name, "@ai_cli_session_generation", "replacement-generation"
            ).returncode
            == 0
        )
        replacement_id = replacement.id

    server._after_list_panes = replace_dead_session_with_live_replacement

    with (
        _tmux_versions_agreeing(),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs(name="4"))

    _assert_launch_reached_exec(server, capsys)
    assert replacement_id is not None, "the launch never called list-panes, so the replacement hook never fired"
    after = {session.name: session.id for session in server.sessions}
    assert after[session_name] == replacement_id
    generation = server.cmd("show-options", "-t", session_name, "-v", "@ai_cli_session_generation")
    assert generation.stdout == ["replacement-generation"]


def test_given_new_session_replaced_after_configuration_failure_when_cleanup_runs_then_replacement_survives(
    patched_subprocess,
):
    """Configuration cleanup must not kill a live same-name replacement."""
    server = patched_subprocess
    session_name = None
    replacement_id = None

    def replace_new_session_with_live_replacement() -> None:
        nonlocal replacement_id, session_name
        original = next(iter(server.sessions))
        session_name = original.name
        replacement = _replace_with_live_session(server, original, session_name)
        assert (
            server.cmd(
                "set-option", "-t", session_name, "@ai_cli_session_generation", "replacement-generation"
            ).returncode
            == 0
        )
        replacement_id = replacement.id

    server._after_configuration_failure = replace_new_session_with_live_replacement

    with (
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs(name="configuration-race"))

    assert replacement_id is not None
    assert session_name is not None
    after = {session.name: session.id for session in server.sessions}
    assert after[session_name] == replacement_id
    generation = server.cmd("show-options", "-t", session_name, "-v", "@ai_cli_session_generation")
    assert generation.stdout == ["replacement-generation"]


def test_given_new_session_replaced_before_ownership_mark_when_launching_then_replacement_survives_unmarked(
    patched_subprocess,
):
    """Creation ownership must bind to tmux's returned opaque ID, never its reusable name.

    The consumer session is created before the original is killed so the isolated server
    never goes empty and exits mid-swap (see `_replace_with_live_session`).
    """
    server = patched_subprocess
    session_name = None
    replacement_id = None

    def replace_before_marker() -> None:
        nonlocal replacement_id, session_name
        original = next(iter(server.sessions))
        session_name = original.name
        consumed_id = _new_live_session(server, "creation-race-consumer")
        original.kill()
        replacement = _new_live_session(server, original.name)
        consumed_id.kill()
        replacement_id = replacement.id

    server._before_creation_marker = replace_before_marker

    with (
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs(name="creation-race"))

    assert replacement_id is not None
    assert session_name is not None
    replacement = next(session for session in server.sessions if session.name == session_name)
    assert replacement.id == replacement_id
    marker = server.cmd("show-options", "-t", replacement_id, "-v", "@ai_cli_session_generation")
    assert marker.returncode != 0, "the replacement must never receive the creator's ownership marker"


def test_given_new_session_replaced_after_identity_capture_when_launching_then_original_is_configured_and_attached(
    patched_subprocess,
):
    """Post-capture work must target the created session's opaque ID, not its reusable name."""
    server = patched_subprocess
    original_id = None
    original_name = None
    original_pane = None
    replacement_id = None
    post_capture_command_index = None

    def replace_created_session_name() -> None:
        nonlocal original_id, original_name, original_pane, replacement_id, post_capture_command_index
        original = next(iter(server.sessions))
        original_id = original.id
        original_name = original.name
        original_pane = original.panes[0].id
        assert server.cmd("rename-session", "-t", original_id, f"{original_name}-renamed").returncode == 0
        replacement = _new_live_session(server, original_name)
        replacement_id = replacement.id
        post_capture_command_index = len(server._tmux_commands)

    server._after_identity_capture = replace_created_session_name

    with (
        patch.dict(os.environ, {"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "", "WT_SESSION": ""}, clear=False),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs(name="identity-capture-race"))

    assert original_id is not None
    assert original_name is not None
    assert replacement_id is not None
    assert post_capture_command_index is not None
    assert any(session.id == original_id and session.name == f"{original_name}-renamed" for session in server.sessions)
    assert any(session.id == replacement_id and session.name == original_name for session in server.sessions)

    post_capture_targets = [
        (command[1], command[command.index("-t") + 1])
        for command in server._tmux_commands[post_capture_command_index:]
        if "-t" in command
    ]
    # Every target is the captured session or its own pane, by opaque id, never the name.
    assert post_capture_targets == [
        ("display-message", f"{original_id}:"),
        ("set-option", original_pane),
        ("set-option", original_id),
        ("set-hook", original_id),
        ("set-hook", original_id),
        ("set-option", original_id),
        ("set-option", original_id),
        ("set-window-option", original_id),
        ("rename-window", original_id),
    ]
    assert server._execvp_calls == [("tmux", ["tmux", "attach-session", "-d", "-t", original_id])]


def test_given_renamed_supervisor_when_clean_exit_fence_runs_then_old_name_replacement_survives(tmux_server):
    """The real tmux compare-and-kill fence targets the supervisor's opaque ID."""
    server = tmux_server
    original_name = "c-session-1"
    original = _new_live_session(server, original_name)
    generation = "supervisor-generation"
    assert server.cmd("set-option", "-t", original.id, "@ai_cli_session_generation", generation).returncode == 0
    assert server.cmd("rename-session", "-t", original.id, "c-session-1-renamed").returncode == 0
    replacement = _new_live_session(server, original_name)

    predicate = f"#{{==:#{{session_id}}|#{{@ai_cli_session_generation}},{original.id}|{generation}}}"
    result = server.cmd(
        "if-shell",
        "-F",
        "-t",
        original.id,
        predicate,
        f"kill-session -t '{original.id}'",
        "display-message -p __ai_cli_ownership_mismatch__",
    )

    assert result.returncode == 0
    assert not any(session.id == original.id for session in server.sessions)
    assert any(session.id == replacement.id and session.name == original_name for session in server.sessions)


def test_given_extra_args_positional_name_when_launched_then_session_uses_positional_name(
    patched_subprocess,
):
    """When ``name`` is empty but ``extra_args=['myname']``, the session name
    must incorporate ``myname``: ``c-myproject-tst-myname-1``."""
    server = patched_subprocess

    kwargs = _base_launch_kwargs(name="")
    kwargs["extra_args"] = ["myname"]

    with (
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**kwargs)

    session_names = [s.name for s in server.sessions]
    assert any(n.startswith("c-myproject-tst-myname-") for n in session_names), (
        f"expected a c-myproject-tst-myname-* session in {session_names}"
    )


def test_given_uppercase_registered_prefix_when_new_session_launched_then_outputs_are_lowercase(
    patched_subprocess, tmp_path
):
    """A new session uses lowercase names while retaining the registry's raw prefix."""
    server = patched_subprocess
    (tmp_path / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "MYPROJECT"\n')
    worktree = tmp_path / ".worktrees" / "myproject-tst-ada"

    with (
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.session.resolve_project_prefix", return_value="MYPROJECT"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup") as emit_profile,
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.session.detect_repo_root", return_value=tmp_path),
        patch("ai_cli.session.create_worktree", return_value=(worktree, True)) as create_worktree,
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch("ai_cli.session_launch.launch.repair_bare_worktree_config"),
        patch("ai_cli.session_launch.launch._has_conflict_or_unknown", return_value=False),
        patch("ai_cli.session_launch.launch.pull_rebase_autostash", return_value=(MagicMock(returncode=0), None)),
        patch("ai_cli.session_launch.launch.detect_missing_tracked_symlinks", return_value=[]),
        patch("ai_cli.session_launch.launch.detect_phantom_deleted_files", return_value=[]),
    ):
        kwargs = _base_launch_kwargs()
        kwargs["project_prefix_override"] = ""
        kwargs["no_worktree"] = False
        kwargs["config"] = {"worktree": {"enabled": True}}
        with pytest.raises(SystemExit):
            _do_session_launch(**kwargs)

    create_worktree.assert_called_once_with("myproject-tst-ada", with_status=True)
    assert emit_profile.call_args.args[:3] == ("myproject-tst-ada", "c", "c-myproject-tst-ada")
    session_names = [s.name for s in server.sessions]
    assert "c-myproject-tst-ada" in session_names


def test_given_uppercase_repo_prefix_when_bare_session_launches_then_real_artifacts_are_lowercase(
    uppercase_prefix_repo, monkeypatch, tmp_path
):
    """Exercise production registry resolution and worktree creation for an empty slot."""
    repo = uppercase_prefix_repo
    monkeypatch.chdir(repo)
    canonical_registry = tmp_path / "persistent-state" / "canonical-session-worktrees.json"
    monkeypatch.setenv("AI_CLI_CANONICAL_WORKTREE_REGISTRY", str(canonical_registry))
    real_run = subprocess.run

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, *args, **kwargs):
        if cmd[0] == "tmux":
            return _Result()
        return real_run(cmd, *args, **kwargs)

    with (
        patch("ai_cli.main.subprocess.run", side_effect=fake_run),
        patch("ai_cli.main.os.execvp", side_effect=SystemExit(0)),
        patch("ai_cli.main.get_xdg_state_home", return_value=tmp_path / "state"),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch("ai_cli.session_launch.launch.repair_bare_worktree_config"),
        patch("ai_cli.session.repair_bare_worktree_config"),
        patch("ai_cli.session_launch.launch._has_conflict_or_unknown", return_value=False),
        patch("ai_cli.session_launch.launch.pull_rebase_autostash", return_value=(MagicMock(returncode=0), None)),
        patch("ai_cli.session_launch.launch.detect_missing_tracked_symlinks", return_value=[]),
        patch("ai_cli.session_launch.launch.detect_phantom_deleted_files", return_value=[]),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup") as emit_profile,
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        kwargs = _base_launch_kwargs()
        kwargs.update(
            project_prefix_override="",
            no_worktree=False,
            bare=True,
            config={"worktree": {"enabled": True}},
        )
        with pytest.raises(SystemExit):
            _do_session_launch(**kwargs)

    assert (repo / ".worktrees" / "app-tst-ada").is_dir()
    registered = json.loads(canonical_registry.read_text(encoding="utf-8"))["worktrees"]
    assert len(registered) == 1
    assert registered[0]["engine"] == "c"
    assert registered[0]["path"] == str((repo / ".worktrees" / "app-tst-ada").resolve())
    assert registered[0]["session_name"] == "c-app-tst-ada"
    assert registered[0]["first_registered_at"]
    assert registered[0]["last_validated_at"]
    emit_profile.assert_not_called()


def test_given_shell_metacharacter_prefix_when_remote_session_launches_then_rejected_before_any_side_effect():
    """A `--project-prefix` containing shell metacharacters must be rejected by
    `validate_task_prefix()` (audit finding F-21) before the launch reaches remote
    preflight, the iTerm2 profile, or exec — reject-outright is the intended
    behavior, not sanitize-and-proceed (a superseded expectation)."""
    cfg = {"remote": {"host": "example.com", "transport": "ssh"}}
    preflight_calls = []

    def fake_preflight(cmd, *_args, **_kwargs):
        if cmd[-1] == _REMOTE_SHELL_PROBE_CMD:
            return MagicMock(returncode=0, stdout="zsh\n", stderr="")
        preflight_calls.append(cmd)
        return MagicMock(returncode=0, stdout="{}", stderr="")

    with (
        patch("ai_cli.main.shutil.which", return_value="/usr/bin/tmux"),
        patch("ai_cli.main._session._resolve_is_remote", return_value=False),
        patch("ai_cli.main._config.validate_registry_completeness", return_value=True),
        patch("ai_cli.main._config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.main._iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.main._iterm2._emit_iterm2_profile_setup") as emit_profile,
        patch("ai_cli.main.subprocess.run", side_effect=fake_preflight),
        patch("ai_cli.main.os.execvp", side_effect=SystemExit(0)) as execute,
    ):
        with pytest.raises(SystemExit) as exc_info:
            _do_session_launch(
                engine="c",
                name="Planning",
                resume=False,
                once=False,
                bare=False,
                notify=False,
                sandbox=True,
                no_worktree=False,
                remote=True,
                project="",
                is_remote=False,
                project_prefix_override="APP; printf INJECTED",
                extra_args=[],
                config=cfg,
            )

    assert exc_info.value.code == 1
    assert preflight_calls == []
    emit_profile.assert_not_called()
    execute.assert_not_called()


def test_given_existing_session_when_relaunched_then_no_iterm_session_id_propagated(
    monkeypatch,
):
    """Re-attaching must NOT write ITERM_SESSION_ID into the tmux environment.

    The pane is renamed by its live client tty (resolved at set-name time), so
    there is no stored GUID to reconcile on re-attach.  Propagating a GUID was
    the racy dual-tracking that caused cross-session pane-title clobbering
    — this test guards that the propagation stays removed.
    """

    # Track tmux set-environment calls emitted during _do_session_launch.
    set_env_calls: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        is_text = kwargs.get("text", False)
        empty: str | bytes = "" if is_text else b""

        class _OK:
            returncode = 0
            stdout = empty
            stderr = empty

        if not isinstance(cmd, (list, tuple)) or not cmd:
            return _OK()
        head, sub = cmd[0], (cmd[1] if len(cmd) > 1 else "")
        if head == "tmux":
            if sub == "has-session":
                return _OK()  # session already exists → re-attach path
            if sub == "set-environment":
                set_env_calls.append(list(cmd))
            return _OK()
        if head == "git":
            return _OK()
        return _OK()

    new_guid = "w0t0p3:BBBB-NEW-GUID"
    with (
        patch("ai_cli.main.subprocess.run", side_effect=fake_run),
        patch("ai_cli.main.os.execvp", side_effect=SystemExit(0)),
        patch.dict(
            os.environ,
            {"ITERM_SESSION_ID": new_guid, "LC_TERMINAL": "iTerm2"},
            clear=False,
        ),
        patch("ai_cli.config.validate_registry_completeness", return_value=True),
        patch("ai_cli.session.cleanup_stale_sessions"),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.iterm2._configure_tmux_for_iterm2"),
        patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(**_base_launch_kwargs())

    iterm_env_updates = [c for c in set_env_calls if "ITERM_SESSION_ID" in c]
    assert iterm_env_updates == [], (
        f"re-attach must not propagate ITERM_SESSION_ID (tty-based rename), got {iterm_env_updates!r}"
    )


class _DarwinSys:
    """``sys`` as iterm2 sees it on macOS: ``platform`` is darwin, everything else is real."""

    platform = "darwin"

    def __getattr__(self, name):
        return getattr(sys, name)


def _reattach_launch_with_rename(spawn, tmp_path):
    """Run a re-attaching launch for real through the iTerm2 pane rename.

    ``_emit_iterm2_profile_setup`` is deliberately NOT mocked — the rename is the
    code under test, and every other test in this file stubs the whole emit out.
    ``spawn`` stands in for every detached process iterm2.py starts, so the caller
    decides whether starting one succeeds. Returns the reporter's output.
    """

    class _OK:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, *args, **kwargs):
        return _OK()

    stream = io.StringIO()
    reporter = launch_reporter.LaunchReporter(stream=stream)
    previous = reporter.activate()
    try:
        with (
            patch("ai_cli.main.subprocess.run", side_effect=fake_run),
            patch("ai_cli.main.os.execvp", side_effect=SystemExit(0)) as execute,
            patch.dict(
                os.environ,
                {"LC_TERMINAL": "iTerm2", "TERM_PROGRAM": "", "WT_SESSION": "", "TMUX": ""},
                clear=False,
            ),
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("ai_cli.config.validate_registry_completeness", return_value=True),
            patch("ai_cli.session.cleanup_stale_sessions"),
            patch("ai_cli.config.get_current_project_name", return_value="myproject"),
            patch("ai_cli.iterm2._load_iterm2_config", return_value={}),
            patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
            patch("ai_cli.icon_generator.generate_session_icon", return_value=None),
            patch("ai_cli.icon_generator.generate_dynamic_profile"),
            patch("ai_cli.iterm2._current_pane_tty", return_value="/dev/ttys000"),
            # The rename is macOS-only. Report darwin to iterm2 alone: patching
            # sys.platform itself would also flip every other platform branch in the launch.
            patch("ai_cli.iterm2.sys", _DarwinSys()),
            patch("ai_cli.iterm2._spawn_detached", side_effect=spawn),
            patch("ai_cli.session_script.get_engine_script", return_value=f"{_LIVE_CHILD_COMMAND}\n"),
            patch("ai_cli.session._resolve_is_remote", return_value=False),
        ):
            with pytest.raises(SystemExit):
                _do_session_launch(**_base_launch_kwargs())
    finally:
        launch_reporter.activate(previous)

    assert execute.call_args[0][0] == "tmux"
    return stream.getvalue()


def _osascript_spawns(spawned):
    return [argv for argv in spawned if argv and argv[0] == "osascript"]


def test_given_osascript_cannot_be_started_when_launching_then_it_hands_off_and_the_warning_says_what_the_tab_shows(
    tmp_path,
):
    """A cosmetic rename that cannot even start must not take the launch down.

    The warning names the cause and what the user will see, so a silent swallow and a
    reported failure stay distinguishable.
    """
    spawned: list[list[str]] = []

    def spawn(argv):
        spawned.append(list(argv))
        if argv[0] == "osascript":
            raise FileNotFoundError(2, "No such file or directory", "osascript")

    out = _reattach_launch_with_rename(spawn, tmp_path)

    assert _osascript_spawns(spawned), f"the rename was never attempted: {spawned!r}"
    assert "handoff: ready, handing off to Claude Code (myproject-tst-ada)" in out, out
    assert "Warning: iTerm2 pane rename to 'c-myproject-tst-ada' not started: osascript could not be run" in out, out
    assert "the tab keeps the name the terminal title sequence gave it" in out, out


def test_given_an_iterm2_pane_when_launching_then_the_rename_is_started_detached_for_its_tty_and_nothing_warns(
    tmp_path,
):
    """Negative control: the launch still renames its pane, only without waiting for it.

    Disabling or skipping the rename would satisfy the test above on its own; it cannot
    satisfy this one.
    """
    spawned: list[list[str]] = []

    out = _reattach_launch_with_rename(lambda argv: spawned.append(list(argv)), tmp_path)

    rename = _osascript_spawns(spawned)
    assert len(rename) == 1, f"expected exactly one detached osascript rename, got {rename!r}"
    assert "/dev/ttys000" in rename[0][2]
    assert 'set name of s to "c-myproject-tst-ada"' in rename[0][2]
    assert "handoff: ready, handing off to Claude Code (myproject-tst-ada)" in out, out
    # Only the rename's own warning is in scope: the launch may warn about the host
    # (no direnv on a CI runner), which says nothing about the rename.
    assert "Warning: iTerm2 pane rename" not in out, out


_STANDARD_LAUNCH_PATCHES = (
    ("ai_cli.config.validate_registry_completeness", {"return_value": True}),
    ("ai_cli.session.cleanup_stale_sessions", {}),
    ("ai_cli.config.get_current_project_name", {"return_value": "myproject"}),
    ("ai_cli.iterm2._load_iterm2_config", {"return_value": {}}),
    ("ai_cli.iterm2._assign_iterm2_color_slot", {"return_value": None}),
    ("ai_cli.iterm2._emit_iterm2_profile_setup", {}),
    ("ai_cli.iterm2._configure_tmux_for_iterm2", {}),
    ("ai_cli.session_script.get_engine_script", {"return_value": f"{_LIVE_CHILD_COMMAND}\n"}),
    ("ai_cli.session._resolve_is_remote", {"return_value": False}),
)


def _new_session_reason(server) -> str:
    (created,) = [cmd for cmd in server._tmux_commands if cmd[1:2] == ["new-session"]]
    values = [created[i + 1] for i, arg in enumerate(created) if arg == "-e"]
    (reason,) = [value.partition("=")[2] for value in values if value.startswith("AI_CLI_LAUNCH_REASON=")]
    return reason


@pytest.mark.parametrize(("launch_reason", "expected"), [(None, ""), ("host_reboot", "host_reboot")])
def test_given_stale_reason_in_the_callers_environment_when_launched_then_only_an_explicit_reason_reaches_the_pane(
    patched_subprocess, monkeypatch, launch_reason, expected
):
    """A shell inside a session relaunched after a reboot still carries its reason.

    ``ai c <new-name>`` run there must start the new session fresh, while the relaunch
    that owns a reason (``ai iterm2 restore``, the reboot relaunch) still delivers it.
    """
    monkeypatch.setenv("AI_CLI_LAUNCH_REASON", "host_reboot")
    kwargs = _base_launch_kwargs()
    if launch_reason is not None:
        kwargs["launch_reason"] = launch_reason
    with contextlib.ExitStack() as stack:
        for target, options in _STANDARD_LAUNCH_PATCHES:
            stack.enter_context(patch(target, **options))
        with pytest.raises(SystemExit):
            _do_session_launch(**kwargs)

    assert _new_session_reason(patched_subprocess) == expected


@pytest.fixture
def attached_caller(tmux_server):
    """A caller session on the launch's tmux server, with a real client attached to it.

    The client runs in a pane of a second server, standing in for the operator's
    terminal; from the caller's pane, ``TMUX`` and ``TMUX_PANE`` name this server.
    """
    socket = str(tmux_server.socket_path)
    outer = str(Path(socket).with_name("outer.sock"))
    # Taken before the launch's tmux calls are patched, so these always reach the real server.
    run = subprocess.run

    def tmux(*args):
        return run(["tmux", "-S", socket, *args], capture_output=True, text=True, check=False, timeout=10)

    assert tmux("-f", os.devnull, "new-session", "-d", "-s", "caller", _LIVE_CHILD_COMMAND).returncode == 0
    client = ["env", "-u", "TMUX", "tmux", "-S", socket, "attach-session", "-t", "=caller"]
    started = run(
        ["tmux", "-S", outer, "-f", os.devnull, "new-session", "-d", "-x", "120", "-y", "30", *client],
        capture_output=True,
        check=False,
        timeout=10,
    )
    try:
        assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + _DEAD_PANE_WAIT_SECONDS
        while not (clients := tmux("list-clients", "-t", "=caller")).stdout and time.monotonic() < deadline:
            time.sleep(0.05)
        assert clients.stdout, f"no client attached to the caller session: {clients.stderr}"
        pane = tmux("display-message", "-p", "-t", "=caller:", "#{pane_id}").stdout.strip()
        caller_id = tmux("display-message", "-p", "-t", "=caller:", "#{session_id}").stdout.strip()
        yield {"socket": socket, "pane": pane, "session_id": caller_id, "tmux": tmux}
    finally:
        run(["tmux", "-S", outer, "kill-server"], capture_output=True, check=False, timeout=10)


def _run_ai_c() -> object:
    """Run ``ai c -N ada`` through its click command, past every step above the launch itself."""
    from ai_cli import main

    with contextlib.ExitStack() as stack:
        stack.enter_context(_tmux_versions_agreeing())
        for target, options in _STANDARD_LAUNCH_PATCHES:
            stack.enter_context(patch(target, **options))
        for target in (
            "ai_cli.session_cli.services._ensure_dolt_server",
            "ai_cli.session_cli.services._ensure_wake_sidecar",
            "ai_cli.session_cli.install.trigger_background_update",
            "ai_cli.main._tunnel._ensure_nats_tunnel",
            "ai_cli.main._process_manager._start_stale_session_reaper_for_launch",
            "ai_cli.session_cli.command.run_launch_extensions",
        ):
            stack.enter_context(patch(target))
        stack.enter_context(patch("ai_cli.self_update._auto_update_if_stale", return_value=False))
        stack.enter_context(patch("ai_cli.config.load_config", return_value={"worktree": {"enabled": False}}))
        # A launch with no terminal to attach reports the detached session and returns.
        try:
            main.cmd_c.main(["-N", "ada", "--project-prefix", "myproject"], standalone_mode=False)
        except SystemExit as exited:
            return exited.code
    return None


@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        pytest.param(None, "host_reboot", id="relaunch-sets-it-for-this-command"),
        pytest.param("host_reboot", "", id="inherited-from-a-running-session"),
        pytest.param("manual_exit", "host_reboot", id="set-again-over-an-inherited-one"),
    ],
)
def test_given_a_launch_reason_in_the_environment_when_ai_c_runs_then_only_one_set_for_it_reaches_the_pane(
    patched_subprocess, monkeypatch, inherited, expected
):
    """``ai iterm2 restore`` types ``AI_CLI_LAUNCH_REASON=<cause> ai c ...``; that reason is this launch's.

    A shell or agent inside a relaunched session carries the reason its session was handed,
    marked as inherited. ``ai c <new-name>`` run there must start the new session fresh.
    """

    monkeypatch.setenv("AI_CLI_LAUNCH_REASON", "host_reboot")
    if inherited is None:
        monkeypatch.delenv(cli_install._INHERITED_LAUNCH_REASON_VAR, raising=False)
    else:
        monkeypatch.setenv(cli_install._INHERITED_LAUNCH_REASON_VAR, inherited)

    _run_ai_c()

    assert _new_session_reason(patched_subprocess) == expected
    assert "AI_CLI_LAUNCH_REASON" not in os.environ


def test_given_reinstall_continuation_inside_tmux_when_it_hands_off_then_the_client_switches_instead_of_refusing(
    attached_caller, patched_subprocess, monkeypatch, capsys
):
    """The launcher's self-restart after a reinstall re-runs `ai c` in the same pane.

    That continuation used to re-check the terminal, find TMUX set and refuse, leaving the
    operator in the tmux shell. It must hand the terminal's client to the new session and
    record where that client came from.
    """
    from ai_cli import main

    tmux = attached_caller["tmux"]
    monkeypatch.setenv("TMUX", f"{attached_caller['socket']},1,0")
    monkeypatch.setenv("TMUX_PANE", attached_caller["pane"])
    monkeypatch.setenv(cli_install._LAUNCH_REEXEC_ENV, "1")
    monkeypatch.setattr(main.sys.stdin, "isatty", lambda: True, raising=False)

    code = _run_ai_c()

    err = capsys.readouterr().err
    assert code in (0, None), err
    assert "Continuing Claude Code session" in err, err
    assert "already inside a tmux session" not in err, err
    assert patched_subprocess._execvp_calls == [], "the continuation tried to nest a tmux client"
    (session,) = [s for s in patched_subprocess.sessions if s.name == "c-myproject-tst-ada"]
    assert tmux("list-clients", "-F", "#{session_id}").stdout.split() == [session.id]
    shown = tmux("show-options", "-qv", "-t", session.id, "@ai_cli_return_session").stdout.strip()
    assert shown == attached_caller["session_id"]


_REAL_ENTRY_RUNNER = """\
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from ai_cli import main

# Everything above the launch itself is stubbed, as in _run_ai_c. The launch, its tmux
# session, its end-of-session configuration and the client handoff are the real ones; the
# session's program is a stand-in that ends on its own, as a supervisor that dies would.
stubs = [
    # The suite's hermetic host identity, as conftest gives every in-process launch.
    ("ai_cli.host_env.refresh_host_env", {"return_value": None}),
    ("ai_cli.session_naming.host_id", {"return_value": "test-host"}),
    ("ai_cli.session_naming.alias_sources", {"return_value": [Path(sys.argv[1])]}),
    ("ai_cli.config.validate_registry_completeness", {"return_value": True}),
    ("ai_cli.session.cleanup_stale_sessions", {}),
    ("ai_cli.config.get_current_project_name", {"return_value": "myproject"}),
    ("ai_cli.iterm2._load_iterm2_config", {"return_value": {}}),
    ("ai_cli.iterm2._assign_iterm2_color_slot", {"return_value": None}),
    ("ai_cli.iterm2._emit_iterm2_profile_setup", {}),
    ("ai_cli.iterm2._configure_tmux_for_iterm2", {}),
    ("ai_cli.session_script.get_engine_script", {"return_value": "sleep 4\\n"}),
    ("ai_cli.session._resolve_is_remote", {"return_value": False}),
    ("ai_cli.session_cli.services._ensure_dolt_server", {}),
    ("ai_cli.session_cli.services._ensure_wake_sidecar", {}),
    ("ai_cli.session_cli.install.trigger_background_update", {}),
    ("ai_cli.main._tunnel._ensure_nats_tunnel", {}),
    ("ai_cli.main._process_manager._start_stale_session_reaper_for_launch", {}),
    ("ai_cli.session_cli.command.run_launch_extensions", {}),
    ("ai_cli.self_update._auto_update_if_stale", {"return_value": False}),
    ("ai_cli.config.load_config", {"return_value": {"worktree": {"enabled": False}}}),
]
with ExitStack() as stack:
    for target, options in stubs:
        stack.enter_context(patch(target, **options))
    try:
        main.cmd_c.main(["-N", "ada", "--project-prefix", "myproject"], standalone_mode=False)
    except SystemExit as exited:
        sys.exit(exited.code)
"""


def test_given_ai_c_run_inside_tmux_when_its_session_ends_then_the_client_is_switched_and_returned(
    attached_caller, tmp_path
):
    """The real `ai c` entry, typed into a tmux pane whose terminal is a client of that server."""
    tmux = attached_caller["tmux"]
    caller = attached_caller["session_id"]
    runner = tmp_path / "ai_c.py"
    runner.write_text(_REAL_ENTRY_RUNNER, encoding="utf-8")
    aliases = tmp_path / "machine-host-aliases.toml"
    aliases.write_text('[aliases]\ntest-host = "tst"\n', encoding="utf-8")
    after = tmp_path / "after"
    errors = tmp_path / "ai-c.err"
    assert tmux("respawn-pane", "-k", "-t", "=caller:", "bash --norc -i").returncode == 0
    # The launch runs in a project of its own, named like every other launch in this file.
    project = tmp_path / "myproject"
    project.mkdir()
    (project / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n', encoding="utf-8")
    command = (
        f"cd {shlex.quote(str(project))} && "
        f"{shlex.quote(sys.executable)} {shlex.quote(str(runner))} {shlex.quote(str(aliases))}"
        f" 2> {shlex.quote(str(errors))}; "
        f"printf '%s' \"$?\" > {shlex.quote(str(after))}"
    )
    assert tmux("send-keys", "-t", "=caller:", command, "Enter").returncode == 0

    def sessions():
        listed = tmux("list-sessions", "-F", "#{session_id} #{session_name}").stdout.splitlines()
        return dict(line.split(" ", 1) for line in listed)

    def client_on():
        return tmux("list-clients", "-F", "#{session_id}").stdout.split()

    def launched_session():
        return next((sid for sid in sessions() if sid != caller and client_on() == [sid]), None)

    deadline = time.monotonic() + _DEAD_PANE_WAIT_SECONDS
    launched = launched_session()
    while launched is None and not after.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
        launched = launched_session()
    shown = errors.read_text(encoding="utf-8", errors="replace") if errors.exists() else ""
    assert launched is not None, (sessions(), client_on(), shown[-2000:])
    deadline = time.monotonic() + _DEAD_PANE_WAIT_SECONDS
    while not (after.exists() and after.read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert after.read_text() == "0", "ai c did not hand off and exit cleanly"
    assert tmux("show-options", "-qv", "-t", launched, "@ai_cli_return_session").stdout.strip() == caller

    deadline = time.monotonic() + _DEAD_PANE_WAIT_SECONDS
    while launched in sessions() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert launched not in sessions(), "the ended session stayed up in tmux"
    assert client_on() == [caller], "the client was not returned to the session it came from"


def test_given_ai_c_run_in_a_pane_no_client_shows_when_another_session_has_a_client_then_that_client_stays_put(
    attached_caller, tmp_path
):
    """`ai c` typed into a detached session's pane must not move a terminal showing another session.

    tmux expands ``#{client_tty}`` for a pane whose session has no client from some other
    client, so asking it that way named the operator's terminal, which was then switched.
    """
    tmux = attached_caller["tmux"]
    caller = attached_caller["session_id"]
    assert tmux("new-session", "-d", "-s", "launcher", "bash --norc -i").returncode == 0
    launcher = tmux("display-message", "-p", "-t", "=launcher:", "#{session_id}").stdout.strip()
    runner = tmp_path / "ai_c.py"
    runner.write_text(_REAL_ENTRY_RUNNER.replace("sleep 4", _LIVE_CHILD_COMMAND), encoding="utf-8")
    aliases = tmp_path / "machine-host-aliases.toml"
    aliases.write_text('[aliases]\ntest-host = "tst"\n', encoding="utf-8")
    after = tmp_path / "after"
    errors = tmp_path / "ai-c.err"
    project = tmp_path / "myproject"
    project.mkdir()
    (project / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n', encoding="utf-8")
    command = (
        f"cd {shlex.quote(str(project))} && "
        f"{shlex.quote(sys.executable)} {shlex.quote(str(runner))} {shlex.quote(str(aliases))}"
        f" 2> {shlex.quote(str(errors))}; "
        f"printf '%s' \"$?\" > {shlex.quote(str(after))}"
    )
    assert tmux("send-keys", "-t", "=launcher:", command, "Enter").returncode == 0

    deadline = time.monotonic() + _DEAD_PANE_WAIT_SECONDS
    while not (after.exists() and after.read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    shown = errors.read_text(encoding="utf-8", errors="replace") if errors.exists() else ""
    listed = tmux("list-sessions", "-F", "#{session_id} #{session_name}").stdout.splitlines()
    launched = [line.split(" ", 1) for line in listed if line.split(" ", 1)[0] not in (caller, launcher)]

    assert tmux("list-clients", "-F", "#{session_id}").stdout.split() == [caller], shown[-2000:]
    assert after.read_text() == "0", shown[-2000:]
    assert [name for _, name in launched] == ["c-myproject-tst-ada"], (listed, shown[-2000:])
    (launched_id, launched_name), *_ = launched
    assert tmux("display-message", "-p", "-t", launched_id, "#{pane_dead}").stdout.strip() == "0"
    assert tmux("show-options", "-qv", "-t", launched_id, "@ai_cli_return_session").stdout.strip() == ""
    assert f"tmux attach -t ={launched_name}" in shown, shown[-2000:]


def test_given_tmux_cuts_short_the_new_session_record_when_a_test_creates_a_session_then_it_is_still_created(
    tmux_server, monkeypatch
):
    """The macOS runner twice failed a test's setup inside libtmux's parse of the record
    `new-session -P` prints: `zip() argument 2 is shorter than argument 1`.
    A record cut short reproduces that parse failure on any host, so the setup helper is
    held to creating the session without depending on that record."""
    real_cmd = tmux_server.cmd

    def cut_short(*args, **kwargs):
        result = real_cmd(*args, **kwargs)
        if args and args[0] == "new-session" and "-P" in args and result.stdout:
            first = result.stdout[0]
            result.stdout = [first[: len(first) // 2], *result.stdout[1:]]
        return result

    monkeypatch.setattr(tmux_server, "cmd", cut_short)

    created = _new_live_session(tmux_server, "test-session")

    assert created.name == "test-session"
    assert [s.name for s in tmux_server.sessions] == ["test-session"]


def _launch_patches() -> contextlib.ExitStack:
    stack = contextlib.ExitStack()
    stack.enter_context(_tmux_versions_agreeing())
    for target, value in (
        ("ai_cli.config.validate_registry_completeness", True),
        ("ai_cli.config.get_current_project_name", "myproject"),
        ("ai_cli.iterm2._load_iterm2_config", {}),
        ("ai_cli.iterm2._assign_iterm2_color_slot", None),
        ("ai_cli.session_script.get_engine_script", f"{_LIVE_CHILD_COMMAND}\n"),
    ):
        stack.enter_context(patch(target, return_value=value))
    for target in (
        "ai_cli.session.cleanup_stale_sessions",
        "ai_cli.iterm2._emit_iterm2_profile_setup",
        "ai_cli.iterm2._configure_tmux_for_iterm2",
        "ai_cli.trust.ensure_workspace_trusted",
    ):
        stack.enter_context(patch(target))
    return stack


def _session_worktree_with_staged_work(tmp_path: Path) -> tuple[Path, Path, Callable[[], int]]:
    """A repository and its ``myproject-tst-2`` session worktree carrying 51 staged deletions.

    The launch's sync resets an index with more than 50 staged deletions, so the count
    left afterwards shows whether a launch synchronised the worktree.
    """
    repo = tmp_path / "myproject"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproject"\n')

    def git(*args, cwd=repo):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)

    git("init", "-q", "-b", "main")
    for index in range(51):
        (repo / f"file{index}.txt").write_text(f"{index}\n")
    git("add", ".")
    git("-c", "user.name=user", "-c", "user.email=test@example.com", "commit", "-q", "-m", "initial")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], capture_output=True, check=True)
    git("remote", "add", "origin", str(origin))
    git("push", "-q", "origin", "main")
    git("fetch", "-q", "origin")
    worktree = repo / ".worktrees" / "myproject-tst-2"
    git("worktree", "add", "-q", "-b", "wt-myproject-tst-2", str(worktree))
    git("rm", "-q", *[f"file{index}.txt" for index in range(51)], cwd=worktree)

    def staged_deletions() -> int:
        return len(git("diff", "--cached", "--name-only", "--diff-filter=D", cwd=worktree).stdout.splitlines())

    assert staged_deletions() == 51
    return repo, worktree, staged_deletions


def test_given_a_launch_in_flight_when_the_same_session_is_launched_then_it_waits_and_then_attaches_without_syncing(
    patched_subprocess, tmp_path, monkeypatch, capsys
):
    """Two launchers of one session started seconds apart both synchronised its worktree and
    both ran `tmux new-session`; the loser's cleanup then broke the winner's pane.

    The first launch is a child holding the launch lock. While it holds it, the second
    launch must neither sync nor create; once the first has created the session and gone,
    the second must find it and attach.
    """
    server = patched_subprocess
    server._real_git = True
    repo, worktree, staged_deletions = _session_worktree_with_staged_work(tmp_path)
    monkeypatch.chdir(repo)
    target = "c-myproject-tst-2"
    kwargs = _base_launch_kwargs(name="2")
    kwargs.update(no_worktree=False, config={"worktree": {"enabled": True}})
    released = threading.Event()

    with launch_lock_held_by_child(target) as first:

        def first_launch_finishes() -> None:
            time.sleep(1.0)
            _new_live_session(server, target, start_directory=str(worktree))
            first.kill()
            released.set()

        finisher = threading.Thread(target=first_launch_finishes)
        finisher.start()
        try:
            with _launch_patches(), pytest.raises(SystemExit) as exc_info:
                _do_session_launch(**kwargs)
        finally:
            finisher.join()

    assert released.is_set()
    _assert_launch_reached_exec(server, capsys)
    assert exc_info.value.code == 0
    assert not [cmd for cmd in server._tmux_commands if "new-session" in cmd]
    assert staged_deletions() == 51, "the waiting launch synchronised the worktree of a session it attached to"
    assert any(target in " ".join(args) for _file, args in server._execvp_calls if "attach-session" in args)


def test_given_a_launch_in_flight_when_the_wait_runs_out_then_the_launch_refuses_by_name_and_starts_nothing(
    patched_subprocess, capsys
):
    server = patched_subprocess
    target = "c-myproject-tst-ada"
    kwargs = _base_launch_kwargs()
    kwargs["config"] = {"worktree": {"enabled": False}, "session": {"launch_lock_timeout_seconds": 0.5}}

    with launch_lock_held_by_child(target) as first:
        with _launch_patches(), pytest.raises(SystemExit) as exc_info:
            _do_session_launch(**kwargs)

    shown = capsys.readouterr()
    assert exc_info.value.code == 1
    assert list(server.sessions) == []
    assert not [cmd for cmd in server._tmux_commands if "new-session" in cmd]
    assert target in shown.out + shown.err
    assert f"pid {first.pid}" in shown.out + shown.err


def test_given_a_launch_killed_holding_the_lock_when_the_session_is_launched_then_it_creates_it_without_waiting(
    patched_subprocess, capsys
):
    server = patched_subprocess
    target = "c-myproject-tst-ada"
    kwargs = _base_launch_kwargs()
    kwargs["config"] = {"worktree": {"enabled": False}, "session": {"launch_lock_timeout_seconds": 0.5}}

    with launch_lock_held_by_child(target) as first:
        first.kill()

    with _launch_patches(), pytest.raises(SystemExit):
        _do_session_launch(**kwargs)

    _assert_launch_reached_exec(server, capsys)
    assert [s.name for s in server.sessions] == [target]


def test_given_a_launch_that_finished_when_another_process_launches_the_session_then_the_lock_is_free(
    patched_subprocess, capsys
):
    """The lock is released on the way out of a launch, not only by the process ending."""
    server = patched_subprocess
    target = "c-myproject-tst-ada"
    kwargs = _base_launch_kwargs()

    with _launch_patches(), pytest.raises(SystemExit):
        _do_session_launch(**kwargs)
    _assert_launch_reached_exec(server, capsys)

    with launch_lock_held_by_child(target):
        pass
