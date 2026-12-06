"""Real Git transport and durable publication retries."""

import logging
import math
import plistlib
import subprocess
import tomllib

import pytest
from click.testing import CliRunner
from process_wait import scaled

from ai_cli import session_publish_timer as timer
from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli import session_state_publish as publish
from ai_cli.main import _cli_group


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def publishing(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()
    git(remote, "init", "--bare")
    git(repo, "init")
    git(repo, "config", "user.name", "Example User")
    git(repo, "config", "user.email", "user@example.com")
    git(repo, "remote", "add", "origin", str(remote))
    # A publisher gets a quarter of the debounce to finish its calls, on the real
    # clock, while the debounce gate itself runs on the fake one below. The shipped
    # debounce, stretched by how busy the host is, keeps that deadline derived from
    # the configured value; tests advance the fake clock in debounce intervals.
    # Whole seconds, so one interval added to the fake clock is exactly one interval:
    # with a fractional value, (1000 + d) - 1000 can round to just below d.
    debounce = float(math.ceil(scaled(state.PUBLISH_DEFAULTS["debounce_seconds"])))
    cfg = {
        "machine": {"host_id": "host-a"},
        "session_relaunch": {"publish": {"repo": str(repo), "debounce_seconds": debounce}},
    }
    monkeypatch.setattr(state.config, "load_config", lambda **_kwargs: cfg)
    clock = [1000.0]
    monkeypatch.setattr(publish.time, "time", lambda: clock[0])
    state.register("c-session-1", recipe={"argv": ["ai", "c", "1"], "cwd": "/work/myproject"}, host="host-a")
    state.begin("c-session-1")
    assert state.mark_running("c-session-1")
    return repo, remote, cfg, clock


def _debounce(cfg) -> float:
    return cfg["session_relaunch"]["publish"]["debounce_seconds"]


def snapshot(remote):
    return tomllib.loads(git(remote, "show", "refs/heads/fleet-sessions/host-a:sessions/host-a.toml"))


@pytest.mark.parametrize("previous", ["never", "other-host"])
def test_given_clean_state_when_tick_lacks_a_host_snapshot_then_it_publishes(publishing, previous):
    _, remote, cfg, clock = publishing
    runner = CliRunner()
    if previous == "other-host":
        cfg["session_relaunch"]["publish"]["host"] = "host-b"
        assert "session state published" in runner.invoke(_cli_group, ["sessions", "publish"]).output
        cfg["session_relaunch"]["publish"]["host"] = "host-a"
    else:

        def mark_clean(doc):
            doc.update(published_revision=doc["dirty_revision"], publish_attempt_at=clock[0], published_host="host-a")
            return True

        registry._mutate(mark_clean, dirty=False)

    result = runner.invoke(_cli_group, ["sessions", "publish", "-t"])

    assert result.exit_code == 0
    assert "session state published" in result.output
    assert "c-session-1" in snapshot(remote)["sessions"]
    assert "no dirty session state" in runner.invoke(_cli_group, ["sessions", "publish", "-t"]).output


def test_given_clean_state_when_publication_remote_is_unreachable_then_tick_reports_failure(publishing):
    _, _, cfg, _ = publishing
    runner = CliRunner()
    assert "session state published" in runner.invoke(_cli_group, ["sessions", "publish"]).output
    cfg["session_relaunch"]["publish"]["remote"] = "missing"

    result = runner.invoke(_cli_group, ["sessions", "publish", "-t"])

    assert "session publication failed (git ls-remote failed)" in result.output


def test_given_a_marked_running_probe_when_listed_and_published_then_only_regular_sessions_appear(publishing):
    _, remote, _, _ = publishing
    state.register("c-probe-1", recipe={"argv": ["ai", "c", "1"], "cwd": "/work/myproject"}, host="host-a", probe=True)
    assert state.mark_running("c-probe-1")
    runner = CliRunner()

    assert "session state published" in runner.invoke(_cli_group, ["sessions", "publish"]).output
    assert set(snapshot(remote)["sessions"]) == {"c-session-1"}
    listed = runner.invoke(_cli_group, ["sessions", "list", "-j"])
    assert listed.exit_code == 0
    assert "c-session-1" in listed.output and "c-probe-1" not in listed.output


def test_started_session_when_ticks_run_then_state_published_within_two_intervals(publishing):
    repo, remote, cfg, clock = publishing
    assert publish.publish(tick=True).published
    doc = snapshot(remote)
    assert doc["sessions"]["c-session-1"]["run_state"] == "running"
    assert doc["sessions"]["c-session-1"]["changed_at"]
    previous = git(remote, "rev-parse", "refs/heads/fleet-sessions/host-a")
    clock[0] += 1
    assert state.mark_exited("c-session-1", "manual_exit", {})
    assert not publish.publish(tick=True).published
    clock[0] += _debounce(cfg)
    assert publish.publish(tick=True).published
    assert snapshot(remote)["sessions"]["c-session-1"]["cause"] == "manual_exit"
    assert git(remote, "rev-parse", "refs/heads/fleet-sessions/host-a^") == previous
    assert not (repo / ".git/index").exists()
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("failure", ["offline", "refused"])
def test_final_push_failed_when_next_tick_recovers_then_dirty_state_retries(publishing, failure):
    repo, remote, cfg, clock = publishing
    if failure == "offline":
        cfg["session_relaunch"]["publish"]["remote"] = "missing"
    else:
        git(remote, "config", "receive.denyCurrentBranch", "refuse")
        git(remote, "config", "core.bare", "false")
        git(remote, "symbolic-ref", "HEAD", "refs/heads/fleet-sessions/host-a")
    assert not publish.publish(tick=True).published
    doc = registry.load_registry()
    assert doc["dirty_revision"] > doc.get("published_revision", 0)
    assert doc["sessions"][0]["run_state"] == "running"
    cfg["session_relaunch"]["publish"]["remote"] = "origin"
    git(remote, "config", "core.bare", "true")
    clock[0] += _debounce(cfg)
    assert publish.publish(tick=True).published
    assert snapshot(remote)["sessions"]["c-session-1"]["run_state"] == "running"


def test_mutation_during_push_when_snapshot_acknowledged_then_later_revision_stays_dirty(publishing, monkeypatch):
    _, remote, cfg, clock = publishing
    push = publish.Publisher.push

    def mutate_during_push(self, text):
        state.mark_exited("c-session-1", "manual_exit", {})
        push(self, text)

    monkeypatch.setattr(publish.Publisher, "push", mutate_during_push)
    assert publish.publish(tick=True).published
    doc = registry.load_registry()
    assert doc["dirty_revision"] > doc["published_revision"]
    monkeypatch.setattr(publish.Publisher, "push", push)
    clock[0] += 1.5 * _debounce(cfg)
    assert publish.publish(tick=True).published
    assert snapshot(remote)["sessions"]["c-session-1"]["run_state"] == "exited"


def test_empty_repo_when_publishing_then_no_git_operations(monkeypatch):
    monkeypatch.setattr(state.config, "load_config", dict)
    monkeypatch.setattr(publish.Publisher, "push", lambda *args: pytest.fail("unexpected git operation"))
    assert not publish.publish(tick=True).published


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_boot_relaunch_off_when_timer_installed_then_trailing_worker_is_enabled(publishing, monkeypatch, platform):
    _, _, cfg, _ = publishing
    # The timer interval follows the debounce; this checks the shipped one.
    cfg["session_relaunch"]["publish"]["debounce_seconds"] = state.PUBLISH_DEFAULTS["debounce_seconds"]
    monkeypatch.setattr(timer.sys, "platform", platform)
    monkeypatch.setattr(timer.os, "getuid", lambda: 1000, raising=False)
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    assert timer.manage("install", runner=runner) == "installed"
    files = timer.render(
        state.settings()["publish"],
        platform=platform,
        home=timer.Path.home(),
        path=timer.os.environ["PATH"],
        executable="ai",
    )
    contents = {p: p.read_bytes() for p in files}
    mtimes = {p: p.stat().st_mtime_ns for p in files}
    if platform == "darwin":
        doc = plistlib.loads(next(iter(contents.values())))
        assert doc["RunAtLoad"] and doc["StartInterval"] <= 30
        assert doc["ProgramArguments"][-1] == "--tick"
        assert doc["EnvironmentVariables"]["HOME"] == str(timer.Path.home())
    else:
        assert any(b"OnStartupSec=0" in text and b"OnUnitActiveSec=30s" in text for text in contents.values())
        assert any(b"sessions publish --tick" in text and b"HOME=" in text for text in contents.values())
    assert timer.manage("install", runner=runner) == "installed"
    assert mtimes == {p: p.stat().st_mtime_ns for p in files}
    assert timer.manage("status", runner=runner) == "installed"
    assert calls
    assert timer.manage("uninstall", runner=runner) == "uninstalled"
    count = len(calls)
    assert timer.manage("uninstall", runner=runner) == "absent"
    assert len(calls) == count


def test_publisher_dies_when_restarted_then_unacknowledged_revision_retries(publishing, monkeypatch):
    _, remote, cfg, clock = publishing
    original = publish.Publisher.push

    def die(*args):
        raise SystemExit(1)

    monkeypatch.setattr(publish.Publisher, "push", die)
    with pytest.raises(SystemExit):
        publish.publish(tick=True)
    assert registry.load_registry().get("published_revision", 0) == 0
    monkeypatch.setattr(publish.Publisher, "push", original)
    clock[0] += 1.5 * _debounce(cfg)
    assert publish.publish(tick=True).published
    assert snapshot(remote)["sessions"]["c-session-1"]["run_state"] == "running"


def test_remote_ref_moves_when_pushing_then_retry_is_parented_on_new_tip(publishing, monkeypatch):
    _, remote, _, _ = publishing
    original = publish.Publisher.git
    moved = []

    def race(self, *args, **kwargs):
        if args[0] == "push" and not moved:
            moved.append(True)
            competitor = publish.Publisher(state.settings()["publish"])
            # Distinct snapshot ensures the first push is rejected as non-fast-forward.
            monkeypatch.setattr(publish.Publisher, "git", original)
            competitor.push(publish.render(registry.load_registry(), "host-a") + "\n# concurrent update\n")
            moved.append(git(remote, "rev-parse", "refs/heads/fleet-sessions/host-a"))
            monkeypatch.setattr(publish.Publisher, "git", race)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(publish.Publisher, "git", race)
    assert publish.publish(tick=True).published
    assert git(remote, "rev-parse", "refs/heads/fleet-sessions/host-a^") == moved[1]


def test_publisher_lock_held_when_tick_runs_then_returns_without_waiting(publishing):
    import portalocker

    path = registry.registry_path().with_name("session-publish.lock")
    with portalocker.Lock(path, mode="a", timeout=0):
        assert not publish.publish(tick=True).published
    assert registry.load_registry().get("published_revision", 0) == 0


def test_publication_deadline_missed_when_push_returns_then_snapshot_is_not_acknowledged(publishing, monkeypatch):
    _, remote, cfg, clock = publishing
    moment = [1000.0]
    monkeypatch.setattr(publish.time, "monotonic", lambda: moment[0])
    original = publish.Publisher.git

    def slow_push(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if args[0] == "push":
            # One second past the publisher's deadline, a quarter of the debounce.
            moment[0] += _debounce(cfg) / 4 + 1
        return result

    monkeypatch.setattr(publish.Publisher, "git", slow_push)
    assert not publish.publish(tick=True).published
    doc = registry.load_registry()
    assert doc["dirty_revision"] > doc.get("published_revision", 0)
    clock[0] += 1.5 * _debounce(cfg)
    monkeypatch.setattr(publish.Publisher, "git", original)
    assert publish.publish(tick=True).published
    assert snapshot(remote)["sessions"]["c-session-1"]["run_state"] == "running"


def test_publish_host_override_when_rendering_then_local_records_remain_visible(publishing):
    doc = registry.load_registry()
    doc["sessions"].append({"name": "c-remote-1", "kind": "remote"})
    rendered = tomllib.loads(publish.render(doc, "host-alias"))
    assert rendered["host"] == "host-alias"
    assert set(rendered["sessions"]) == {"c-session-1"}


def test_nothing_to_publish_when_ticks_run_then_routine_outcomes_log_below_warning(publishing, caplog):
    _, _, _, clock = publishing
    with caplog.at_level("DEBUG", logger="ai_cli.session_state_publish"):
        assert publish.publish(tick=True).published
        assert publish.publish(tick=True).reason == "no dirty session state"
        clock[0] += 1
        assert state.mark_exited("c-session-1", "manual_exit", {})
        assert publish.publish(tick=True).reason == "publication debounced"

    assert not [record for record in caplog.records if record.levelno >= logging.WARNING], caplog.text


def test_push_refused_when_tick_runs_then_the_failure_stays_a_warning(publishing, caplog):
    _, remote, _, _ = publishing
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    with caplog.at_level("DEBUG", logger="ai_cli.session_state_publish"):
        result = publish.publish(tick=True)

    assert not result.published
    failures = [record for record in caplog.records if "session publication failed" in record.getMessage()]
    assert failures and all(record.levelno == logging.WARNING for record in failures), caplog.text
