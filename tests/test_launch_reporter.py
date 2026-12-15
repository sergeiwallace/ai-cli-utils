from __future__ import annotations

import ast
import io
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import direnv_setup as direnv_setup_module
from ai_cli import launch_reporter, output
from ai_cli import main as main_module
from ai_cli import session as session_module
from ai_cli import tmux_setup as tmux_setup_module
from ai_cli.launch_reporter import InstallOrigin, LaunchReporter
from ai_cli.main import cli
from ai_cli.session_cli import command as command_module
from ai_cli.session_cli.install import _launch_install_origin
from ai_cli.session_launch import launch as launch_module
from ai_cli.session_launch.launch import _do_session_launch

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


def test_given_a_launch_phase_when_reported_then_it_uses_prefixed_stderr_grammar(capsys):
    reporter = LaunchReporter()

    reporter.start(engine="Claude Code", mode="local, tmux")
    with reporter.phase("install", "checking installed version") as phase:
        phase.outcome("editable checkout 0.8.0; current")
    reporter.handoff(engine="Claude Code", session="c-myproject-1")

    assert capsys.readouterr().err.splitlines() == [
        "[launch] start: Starting Claude Code session (local, tmux)",
        "[launch] install: checking installed version",
        "[launch] install: editable checkout 0.8.0; current",
        "[launch] handoff: ready, handing off to Claude Code (c-myproject-1)",
    ]


def test_given_quiet_launch_when_reported_then_it_emits_no_progress(capsys):
    reporter = LaunchReporter(quiet=True)

    reporter.start(engine="Gemini", mode="remote, bare")
    reporter.handoff(engine="Gemini", session="g-r-myproject-1")

    assert capsys.readouterr().err == ""


def test_given_editable_tool_environment_when_origin_is_detected_then_it_is_not_reported_as_pypi(tmp_path):
    with (
        patch("ai_cli.self_update._running_uv_tool_venv", return_value=tmp_path),
        patch("ai_cli.self_update._install_is_editable", return_value=True),
    ):
        assert _launch_install_origin() is InstallOrigin.EDITABLE_CHECKOUT


def test_given_unproven_install_origin_when_reported_then_it_remains_unknown():
    with patch("ai_cli.self_update._running_uv_tool_venv", return_value=None):
        assert _launch_install_origin() is InstallOrigin.UNKNOWN


def test_given_local_launch_when_worktree_and_handoff_run_then_they_are_reported(tmp_path, capsys):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    reporter = LaunchReporter()
    reporter.start(engine="Claude Code", mode="local, bare")
    with (
        patch("ai_cli.main._direnv_setup.ensure_direnv"),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch(
            "ai_cli.session_launch.identity._resolve_session_identity", return_value=("c-myproject-1", "myproject-1")
        ),
        patch("ai_cli.session.detect_repo_root", return_value=None),
        patch("ai_cli.session.create_worktree", return_value=(worktree, False)),
        patch("ai_cli.session_launch.launch.pull_rebase_autostash", return_value=(MagicMock(returncode=0), None)),
        patch("ai_cli.session_launch.launch.detect_missing_tracked_symlinks", return_value=[]),
        patch("ai_cli.session_launch.launch.detect_phantom_deleted_files", return_value=[]),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.main.subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
        patch("ai_cli.session_launch.terminal._exec_with_direnv", side_effect=SystemExit(0)),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(
                engine="c",
                name="1",
                resume=False,
                once=False,
                bare=True,
                notify=False,
                sandbox=False,
                no_worktree=False,
                remote=False,
                project="",
                is_remote=False,
                project_prefix_override="myproject",
                extra_args=[],
                config={"worktree": {"enabled": True}},
                reporter=reporter,
            )

    err = capsys.readouterr().err
    assert "[launch] session: resolved myproject-1" in err
    assert f"[launch] worktree: reusing {worktree}" in err
    assert "[launch] handoff: ready, handing off to Claude Code (myproject-1)" in err


def test_given_reexec_marker_when_session_command_starts_then_it_reports_continuing(capsys, monkeypatch):
    monkeypatch.setenv("AI_CLI_LAUNCH_REEXEC", "1")
    with (
        patch("sys.argv", ["ai", "c"]),
        patch("ai_cli.self_update._auto_update_if_stale", return_value=False),
        patch("ai_cli.session_launch.launch._do_session_launch"),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.tunnel._ensure_nats_tunnel"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli()

    assert exc_info.value.code == 0
    assert "[launch] start: Continuing Claude Code session (local, tmux)" in capsys.readouterr().err
    assert "AI_CLI_LAUNCH_REEXEC" not in os.environ


# --- styling ------------------------------------------------------------------


class _TtyStream(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_given_a_tty_stream_when_reported_then_tokens_are_styled(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    stream = _TtyStream()

    reporter = LaunchReporter(stream=stream)
    reporter.phase("install").outcome("current")
    reporter.handoff(engine="Claude Code", session="c-myproject-1")

    out = stream.getvalue()
    # Rich renders each element: the tag bold blue, an operation bold cyan, handoff bold green.
    assert "\x1b[1;34m[launch]\x1b[0m" in out
    assert "\x1b[1;36minstall:\x1b[0m" in out
    assert "\x1b[1;32mhandoff:\x1b[0m" in out


def test_given_a_non_tty_stream_when_reported_then_no_escape_sequence_reaches_it(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    stream = io.StringIO()

    reporter = LaunchReporter(stream=stream)
    reporter.start(engine="Claude Code", mode="local, tmux")
    with reporter.phase("worktree", "creating isolated worktree") as phase:
        phase.outcome("created /home/user/src/myproject/.worktrees/c-myproject-1")
    reporter.warning("worktree", "something to know")
    reporter.error("worktree", "something went wrong")
    reporter.handoff(engine="Claude Code", session="c-myproject-1")

    out = stream.getvalue()
    assert "\x1b" not in out
    assert out.splitlines() == [
        "[launch] start: Starting Claude Code session (local, tmux)",
        "[launch] worktree: creating isolated worktree",
        "[launch] worktree: created /home/user/src/myproject/.worktrees/c-myproject-1",
        "[launch] worktree: Warning: something to know",
        "[launch] worktree: Error: something went wrong",
        "[launch] handoff: ready, handing off to Claude Code (c-myproject-1)",
    ]


@pytest.mark.parametrize(
    ("variable", "value"),
    [("NO_COLOR", "1"), ("TERM", "dumb")],
    ids=["no-color", "term-dumb"],
)
def test_given_a_colour_opt_out_when_the_stream_is_a_tty_then_no_escape_sequence_is_emitted(
    monkeypatch, variable, value
):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv(variable, value)
    stream = _TtyStream()

    LaunchReporter(stream=stream).phase("install").outcome("current")

    assert "\x1b" not in stream.getvalue()
    # A terminal record ends in CR LF on POSIX; a Windows console keeps LF.
    assert stream.getvalue() == "[launch] install: current" + ("\n" if os.name == "nt" else "\r\n")


def test_given_a_tty_stream_when_reported_then_the_log_file_receives_plain_text(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    logged: list[str] = []
    output.attach_file_sink(logged.append)

    LaunchReporter(stream=_TtyStream()).phase("install").outcome("current")

    [line] = logged
    assert line.endswith(" [launch] install: current")
    assert "\x1b" not in line


# --- quiet policy ---------------------------------------------------------------


def test_given_quiet_launch_when_a_warning_or_error_is_reported_then_it_is_still_emitted(capsys):
    reporter = LaunchReporter(quiet=True)

    reporter.phase("install").outcome("current")
    reporter.warning("update", "auto-update failed; the existing installation is intact")
    reporter.error("tmux", "tmux client is 3.5a but the running server is 3.4")

    assert capsys.readouterr().err.splitlines() == [
        "[launch] update: Warning: auto-update failed; the existing installation is intact",
        "[launch] tmux: Error: tmux client is 3.5a but the running server is 3.4",
    ]


def test_given_a_quiet_launch_when_a_warning_or_error_is_logged_then_the_file_carries_its_level():
    logged: list[str] = []
    output.attach_file_sink(logged.append)
    reporter = LaunchReporter(quiet=True, stream=io.StringIO())

    reporter.phase("install").outcome("current")
    reporter.warning("update", "w")
    reporter.error("update", "e")

    assert [line.split(" ", 3)[3] for line in logged] == [
        "[launch] install: current",
        "[launch] update: Warning: w",
        "[launch] update: Error: e",
    ]


# --- elapsed time and heartbeat -------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr("ai_cli.launch_reporter.monotonic", fake)
    return fake


def test_given_a_slow_started_phase_when_its_outcome_is_recorded_then_elapsed_is_shown(clock, capsys):
    reporter = LaunchReporter(heartbeat_seconds=3600)

    with reporter.phase("worktree", "synchronizing") as phase:
        clock.now += 12.4
        phase.outcome("ready")

    assert capsys.readouterr().err.splitlines()[-1] == "[launch] worktree: ready (12.4s)"


def test_given_a_fast_started_phase_when_its_outcome_is_recorded_then_elapsed_is_omitted_unless_verbose(clock, capsys):
    for verbose, expected in ((False, "[launch] remote: host ready"), (True, "[launch] remote: host ready (0.3s)")):
        reporter = LaunchReporter(verbose=verbose, heartbeat_seconds=3600)
        with reporter.phase("remote", "probing configured host") as phase:
            clock.now += 0.3
            phase.outcome("host ready")
        assert capsys.readouterr().err.splitlines()[-1] == expected


def test_given_a_phase_without_a_start_line_when_its_outcome_is_slow_then_no_elapsed_is_appended(clock, capsys):
    reporter = LaunchReporter(verbose=True, heartbeat_seconds=3600)
    phase = reporter.phase("session")
    clock.now += 5
    phase.outcome("resolved c-myproject-1")

    assert capsys.readouterr().err == "[launch] session: resolved c-myproject-1\n"


def test_given_a_started_phase_when_no_outcome_is_recorded_then_done_is_reported(capsys):
    reporter = LaunchReporter(heartbeat_seconds=3600)

    with reporter.phase("update", "syncing remote"):
        pass

    assert capsys.readouterr().err.splitlines() == [
        "[launch] update: syncing remote",
        "[launch] update: done",
    ]


def test_given_a_started_phase_when_it_outlives_the_heartbeat_threshold_then_heartbeats_persist_until_outcome(
    capsys,
):
    reporter = LaunchReporter(heartbeat_seconds=0.05)

    with reporter.phase("worktree", "creating isolated worktree") as phase:
        time.sleep(0.3)
        phase.outcome("created")
    err = capsys.readouterr().err
    beats = [line for line in err.splitlines() if "still creating isolated worktree (" in line]
    assert beats, err
    assert all(line.endswith("s elapsed)") for line in beats)
    assert err.splitlines()[-1].startswith("[launch] worktree: created")

    time.sleep(0.2)
    assert capsys.readouterr().err == "", "a heartbeat fired after the phase had ended"


def test_given_a_phase_without_a_start_line_when_it_takes_long_then_no_heartbeat_is_emitted(capsys):
    reporter = LaunchReporter(heartbeat_seconds=0.05)

    phase = reporter.phase("session")
    time.sleep(0.2)
    phase.outcome("resolved c-myproject-1")

    assert capsys.readouterr().err == "[launch] session: resolved c-myproject-1\n"


# --- failure paths --------------------------------------------------------------


def test_given_an_exception_inside_a_started_phase_when_it_escapes_then_the_phase_is_named_and_it_propagates(
    clock, capsys
):
    reporter = LaunchReporter(quiet=True, heartbeat_seconds=3600)

    def _create_worktree() -> None:
        with reporter.phase("worktree", "creating isolated worktree"):
            clock.now += 3.2
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _create_worktree()

    # Quiet suppresses progress, never failures.
    assert capsys.readouterr().err == "[launch] worktree: Error: failed after 3.2s: boom\n"


def test_given_an_interrupt_inside_a_started_phase_when_it_escapes_then_the_cancelled_phase_is_named(clock, capsys):
    reporter = LaunchReporter(heartbeat_seconds=3600)

    def _probe() -> None:
        with reporter.phase("remote", "probing configured host"):
            clock.now += 4
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _probe()

    assert capsys.readouterr().err.splitlines()[-1] == "[launch] remote: Warning: interrupted after 4.0s"


def test_given_a_system_exit_inside_a_started_phase_when_it_escapes_then_nothing_extra_is_reported(capsys):
    reporter = LaunchReporter(heartbeat_seconds=3600)

    def _allocate() -> None:
        with reporter.phase("session", "allocating remote session"):
            reporter.error("session", "no free slot")
            sys.exit(1)

    with pytest.raises(SystemExit):
        _allocate()

    assert capsys.readouterr().err.splitlines() == [
        "[launch] session: allocating remote session",
        "[launch] session: Error: no free slot",
    ]


# --- active reporter --------------------------------------------------------------


def test_given_no_activated_reporter_when_active_is_asked_then_a_default_reporter_still_prints(monkeypatch, capsys):
    monkeypatch.setattr(launch_reporter, "_active", None)

    launch_reporter.active().phase("worktree").outcome("relocated")

    assert capsys.readouterr().err == "[launch] worktree: relocated\n"


def test_given_an_activated_reporter_when_active_is_asked_then_its_policy_applies_and_can_be_restored(
    monkeypatch, capsys
):
    monkeypatch.setattr(launch_reporter, "_active", None)
    default = launch_reporter.active()
    quiet = LaunchReporter(quiet=True)

    previous = quiet.activate()
    launch_reporter.active().phase("worktree").outcome("relocated")
    assert previous is default
    assert launch_reporter.active() is quiet
    assert capsys.readouterr().err == ""

    assert previous is not None
    previous.activate()
    assert launch_reporter.active() is default


def test_given_no_launch_when_installed_is_asked_then_none_even_after_active_made_its_default(monkeypatch):
    monkeypatch.setattr(launch_reporter, "_active", None)
    monkeypatch.setattr(launch_reporter, "_fallback", None)
    assert launch_reporter.installed() is None

    default = launch_reporter.active()
    assert launch_reporter.installed() is None

    launched = LaunchReporter(quiet=True)
    previous = launched.activate()
    assert launch_reporter.installed() is launched

    assert previous is default
    previous.activate()
    assert launch_reporter.installed() is None


# --- the launch path uses one reporter ---------------------------------------------


def _launch_functions() -> list[ast.FunctionDef]:
    """``_session_command`` in the engine command module, and every function of the launch module but its two plan printers."""
    cli_tree = ast.parse(Path(command_module.__file__).read_text(encoding="utf-8"))
    launch_tree = ast.parse(Path(launch_module.__file__).read_text(encoding="utf-8"))
    return [
        node for node in ast.walk(cli_tree) if isinstance(node, ast.FunctionDef) and node.name == "_session_command"
    ] + [
        node
        for node in launch_tree.body
        if isinstance(node, ast.FunctionDef) and node.name not in {"_print_launch_plan", "_print_agy_tmux_launch"}
    ]


def test_given_the_launch_path_when_scanned_then_no_line_bypasses_the_reporter():
    """Every launcher-owned line goes through the reporter, never a bare print.

    The two dry-run plan printers are the deliberate exception: they are a stdout
    report of resolved values, not progress, and stdout is the right stream for it.
    """
    functions = _launch_functions()
    assert {"_do_session_launch", "_session_command", "_exit_missing_project_dir"} <= {node.name for node in functions}
    prints = [
        f"{node.name}:{call.lineno}"
        for node in functions
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "print"
    ]
    assert prints == []
    for module in (main_module, command_module, launch_module):
        assert "if reporter is not None" not in Path(module.__file__).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("module", "forbidden"),
    [
        (session_module, '"[launch]'),
        (tmux_setup_module, "ai-cli-utils: "),
        (tmux_setup_module, "ai-cli: "),
        (direnv_setup_module, "ai-cli-utils: "),
    ],
)
def test_given_a_launch_adjacent_module_when_scanned_then_no_copied_prefix_remains(module, forbidden):
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert forbidden not in source


def test_given_no_reporter_when_launching_then_the_active_reporter_is_used(tmp_path, monkeypatch, capsys):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(launch_reporter, "_active", None)
    with (
        patch("ai_cli.main._direnv_setup.ensure_direnv", return_value=MagicMock(installed=True, detail="")),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch(
            "ai_cli.session_launch.identity._resolve_session_identity", return_value=("c-myproject-1", "myproject-1")
        ),
        patch("ai_cli.session.detect_repo_root", return_value=None),
        patch("ai_cli.session.create_worktree", return_value=(worktree, True)),
        patch("ai_cli.session_launch.launch.pull_rebase_autostash", return_value=(MagicMock(returncode=0), None)),
        patch("ai_cli.session_launch.launch.detect_missing_tracked_symlinks", return_value=[]),
        patch("ai_cli.session_launch.launch.detect_phantom_deleted_files", return_value=[]),
        patch("ai_cli.config.get_current_project_name", return_value="myproject"),
        patch("ai_cli.main.subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")),
        patch("ai_cli.session_launch.terminal._exec_with_direnv", side_effect=SystemExit(0)),
    ):
        with pytest.raises(SystemExit):
            _do_session_launch(
                engine="c",
                name="1",
                resume=False,
                once=False,
                bare=True,
                notify=False,
                sandbox=False,
                no_worktree=False,
                remote=False,
                project="",
                is_remote=False,
                project_prefix_override="myproject",
                extra_args=[],
                config={"worktree": {"enabled": True}},
            )

    err = capsys.readouterr().err
    assert "[launch] worktree: creating isolated worktree" in err
    assert f"[launch] worktree: created {worktree} (disable with -W/--no-worktree" in err
    assert "[launch] handoff: ready, handing off to Claude Code (myproject-1)" in err


def test_given_a_resume_with_no_matching_session_when_launching_then_the_refusal_is_an_error_line(capsys):
    reporter = LaunchReporter()
    with (
        patch("ai_cli.main._direnv_setup.ensure_direnv", return_value=MagicMock(installed=True, detail="")),
        patch("ai_cli.session._resolve_is_remote", return_value=False),
        patch("ai_cli.main._tmux_setup.tmux_runs", return_value=True),
        patch("ai_cli.main._tmux_setup.formats_expand", return_value=True),
        patch("ai_cli.main._tmux_setup.probe", return_value=MagicMock(versions_disagree=False)),
        patch("ai_cli.main._tmux_setup.report_lines", return_value=[]),
        patch("ai_cli.trust.ensure_workspace_trusted"),
        patch("ai_cli.session.resolve_session", return_value=None),
        patch("ai_cli.session.detect_repo_root", return_value=None),
        patch("ai_cli.session._tmux_session_names", return_value=[]),
    ):
        with pytest.raises(SystemExit) as exc_info:
            _do_session_launch(
                engine="c",
                name="7",
                resume=True,
                once=False,
                bare=False,
                notify=False,
                sandbox=False,
                no_worktree=True,
                remote=False,
                project="",
                is_remote=False,
                project_prefix_override="myproject",
                extra_args=[],
                config={},
                reporter=reporter,
            )

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[launch] session: Error: no session named myproject-tst-7 exists on" in captured.err
    assert "Nothing was reserved or created." in captured.err


def test_given_quiet_session_command_when_it_starts_then_the_active_reporter_carries_the_policy(monkeypatch):
    monkeypatch.setattr(launch_reporter, "_active", None)
    seen: dict[str, LaunchReporter] = {}

    def _capture(**kwargs):
        seen["active"] = launch_reporter.active()
        seen["passed"] = kwargs["reporter"]

    with (
        patch("sys.argv", ["ai", "c", "-q"]),
        patch("ai_cli.session_cli.services._ensure_dolt_server"),
        patch("ai_cli.self_update._auto_update_if_stale", return_value=False),
        patch("ai_cli.session_launch.launch._do_session_launch", side_effect=_capture),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.tunnel._ensure_nats_tunnel"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli()

    assert exc_info.value.code == 0
    assert seen["active"] is seen["passed"]
    assert seen["active"].quiet is True
    # The launch's reporter is bound to this process's stderr and launch log; once
    # the launch has unwound it must not stay active for whatever runs next.
    assert launch_reporter.active() is not seen["active"]


class _FlushRecorder(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.flushed_after: list[str] = []

    def flush(self) -> None:
        super().flush()
        self.flushed_after.append(self.getvalue())


def test_given_a_handoff_when_reported_then_the_line_is_flushed_before_returning():
    """The exec that follows replaces the process; a buffered line would vanish."""
    stream = _FlushRecorder()

    LaunchReporter(stream=stream).handoff(engine="Claude Code", session="c-myproject-1")

    assert stream.flushed_after[-1] == "[launch] handoff: ready, handing off to Claude Code (c-myproject-1)\n"


def test_given_the_launch_path_when_scanned_then_every_started_phase_is_a_with_block_holding_no_exec():
    """A started phase arms a self-re-arming heartbeat that only ``__exit__`` cancels.

    Two shapes would let it print onto a terminal the engine already owns: a phase
    started outside a ``with`` (never exited), or an exec/attach inside the block.
    """
    starts_outside_with: list[str] = []
    execs_inside_with: list[str] = []
    for function in _launch_functions():
        with_starts = set()
        for node in ast.walk(function):
            if not isinstance(node, ast.With):
                continue
            for item in node.items:
                call = item.context_expr
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "phase":
                    with_starts.add(id(call))
                    if len(call.args) < 2:
                        starts_outside_with.append(f"{function.name}:{call.lineno} with-phase has no start line")
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr in {"execvp", "handoff", "run_ssh_with_reconnect", "_run_transport_loop"}
                ):
                    execs_inside_with.append(f"{function.name}:{inner.lineno} {inner.func.attr}")
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "phase"
                and len(node.args) >= 2
                and id(node) not in with_starts
            ):
                starts_outside_with.append(f"{function.name}:{node.lineno} started phase outside a with block")
    assert starts_outside_with == []
    assert execs_inside_with == []
