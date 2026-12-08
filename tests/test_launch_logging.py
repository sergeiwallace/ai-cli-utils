from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_cli import output as _out
from ai_cli.launch_logging import _MAX_LOGS_PER_SESSION, create_launch_log, record_agent_exit
from ai_cli.launch_reporter import LaunchReporter


@pytest.mark.parametrize(
    ("status", "logged"),
    [
        pytest.param(0, False, id="clean"),
        pytest.param(7, True, id="failed"),
    ],
)
def test_given_an_exit_after_startup_when_recorded_then_only_failures_are_logged(tmp_path, status, logged):
    launch_log = tmp_path / "launch.log"
    remote_log = tmp_path / "remote.log"
    launch_log.touch()
    remote_log.touch()

    record_agent_exit(
        str(launch_log),
        "session-1",
        "agent",
        status,
        15,
        diagnostic_path=str(remote_log),
        terminal_output="Agent terminal output",
    )

    lines = launch_log.read_text(encoding="utf-8").splitlines()
    if logged:
        [line] = lines
        assert line.endswith(
            f"[session] exit: Warning: session-1: agent exited with status {status} after 15.0s; cause: agent exit"
        )
    else:
        assert not lines
    assert remote_log.read_text(encoding="utf-8") == ""


def test_given_launch_reporter_when_a_launch_log_is_created_then_it_persists_timestamped_phase_output(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path)

    launch_log = create_launch_log("session-1")
    _out.attach_file_sink(launch_log.write_line)
    reporter = LaunchReporter(stream=launch_log.live_stderr)
    reporter.start(engine="Claude Code", mode="local, tmux")
    reporter.detail("request", "configuration loaded")

    launch_log.close()
    assert launch_log.path is not None
    lines = launch_log.path.read_text(encoding="utf-8").splitlines()

    assert launch_log.path.parent == tmp_path / "launch-logs"
    assert launch_log.path.name.startswith("session-1-")
    # The file always leads with the time, even while the terminal's datetime is off.
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [A-Z]{2,5} launch log started for session session-1", lines[0]
    )
    assert lines[1].endswith(" [launch] start: Starting Claude Code session (local, tmux)")
    assert lines[2].endswith(" [launch] request: configuration loaded")


def test_given_more_than_retention_limit_when_launch_logs_are_created_then_only_recent_logs_remain(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path)

    for _ in range(_MAX_LOGS_PER_SESSION + 2):
        launch_log = create_launch_log("session-1")
        launch_log.close()

    assert len(list((tmp_path / "launch-logs").glob("session-1-*.log"))) == _MAX_LOGS_PER_SESSION


def test_given_a_coarse_clock_when_logs_are_created_then_each_gets_its_own_path(tmp_path, monkeypatch):
    """Two launches inside one clock tick must not resolve to the same file.

    The path embeds a microsecond timestamp, but a timestamp is only as unique as the
    platform clock is fine-grained: `time()` granularity is about 15.6 ms on Windows,
    so a loop like the retention test's collides and several iterations reopen one
    file. That is what made the retention count report fewer files than the limit,
    varying from run to run.

    The frozen clock reproduces that without needing the slow platform: it is the
    coarsest clock there is, so distinctness here cannot come from the timestamp.
    """
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path)
    frozen = datetime(2026, 9, 24, 12, 0, 0, tzinfo=UTC)

    class _StoppedClock:
        @staticmethod
        def now(tz=None):
            return frozen

    monkeypatch.setattr("ai_cli.launch_logging.datetime", _StoppedClock)

    paths = []
    for _ in range(4):
        launch_log = create_launch_log("session-1")
        paths.append(launch_log.path)
        launch_log.close()

    assert len(set(paths)) == 4, f"the clock alone decided these paths: {paths}"
    assert len(list((tmp_path / "launch-logs").glob("session-1-*.log"))) == 4


def test_given_a_log_that_cannot_be_deleted_when_pruning_then_the_launch_still_proceeds(tmp_path, monkeypatch):
    """A log held open by a live session must be kept, not fatal.

    POSIX unlinks an open file happily, so this was invisible there. Windows raises
    `PermissionError: [WinError 32]`, which `missing_ok=True` does not suppress, so
    `ai c` died inside log setup the moment a prune candidate belonged to a still-
    running session. Simulated by refusing the unlink outright, which is the same
    condition the OS presents, and asserted on both halves: the launch survives, and
    the undeletable log is still there afterwards.
    """
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path)

    for _ in range(_MAX_LOGS_PER_SESSION + 1):
        launch_log = create_launch_log("session-1")
        launch_log.close()

    log_dir = tmp_path / "launch-logs"
    locked = sorted(log_dir.glob("session-1-*.log"), key=lambda item: item.stat().st_mtime)[0]
    real_unlink = Path.unlink

    def _refuse_locked(self, *args, **kwargs):
        if self == locked:
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _refuse_locked)

    survived = create_launch_log("session-1")

    assert survived.path is not None and survived.path.exists()
    assert locked.exists(), "a log still in use must be kept rather than reported as pruned"
    survived.close()


def test_given_rekey_to_resolved_session_when_two_prefixes_share_a_number_then_logs_and_buckets_stay_separate(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path)

    beta = create_launch_log("1")
    beta.write_line("before-rekey-beta")
    beta_path = beta.rekey("c-r-beta-1")
    beta.write_line("after-rekey-beta")
    beta.close()

    for idx in range(_MAX_LOGS_PER_SESSION + 2):
        alpha = create_launch_log("1")
        alpha.write_line(f"before-rekey-alpha-{idx}")
        alpha.rekey("c-r-alpha-1")
        alpha.write_line(f"after-rekey-alpha-{idx}")
        alpha.close()

    log_dir = tmp_path / "launch-logs"
    alpha_logs = list(log_dir.glob("c-r-alpha-1-*.log"))
    beta_logs = list(log_dir.glob("c-r-beta-1-*.log"))
    bare_logs = list(log_dir.glob("1-*.log"))

    assert len(alpha_logs) == _MAX_LOGS_PER_SESSION
    assert len(beta_logs) == 1
    assert bare_logs == []
    assert beta_path is not None and beta_path == beta_logs[0]
    beta_text = beta_path.read_text(encoding="utf-8")
    assert "before-rekey-beta" in beta_text
    assert "after-rekey-beta" in beta_text


def test_given_session_name_is_prefix_of_another_when_pruning_then_longer_session_logs_are_untouched(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path)

    longer = create_launch_log("app-1")
    longer_path = longer.path
    longer.close()

    for _ in range(_MAX_LOGS_PER_SESSION + 2):
        shorter = create_launch_log("app")
        shorter.close()

    log_dir = tmp_path / "launch-logs"
    assert longer_path is not None and longer_path.exists()
    assert len(list(log_dir.glob("app-1-*.log"))) == 1
    assert len(list(log_dir.glob("app-*.log"))) == _MAX_LOGS_PER_SESSION + 1


def test_given_cli_dry_run_with_two_project_prefixes_and_same_number_when_invoked_then_each_gets_resolved_launch_log(
    tmp_path, monkeypatch
):
    from click.testing import CliRunner

    from ai_cli import main

    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path)
    monkeypatch.setattr("ai_cli.config.load_config", lambda **_kwargs: {"naming": {"host_alias": "host"}})
    monkeypatch.setattr("ai_cli.session._tmux_session_names", lambda: set())
    monkeypatch.setattr("ai_cli.main._config.get_current_project_name", lambda: "myproject")

    runner = CliRunner()
    res_alpha = runner.invoke(main._cli_group, ["c", "--name", "demo", "-P", "alpha", "-d"])
    res_beta = runner.invoke(main._cli_group, ["c", "--name", "demo", "-P", "beta", "-d"])

    assert res_alpha.exit_code == 0, res_alpha.output
    assert res_beta.exit_code == 0, res_beta.output

    log_dir = tmp_path / "launch-logs"
    names = sorted(p.name for p in log_dir.glob("*.log"))
    assert len(names) == 2, names
    assert any("alpha-demo-" in name for name in names), names
    assert any("beta-demo-" in name for name in names), names
    assert not any(name.startswith("c-2") for name in names), names
