"""Session health sampling is observe-only: it reads numbers, asserts with hysteresis and never acts."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli import config, session_health
from ai_cli import session_restart as restart

KIB_PER_GIB = 1024 * 1024
TICKS = 100


def settings(**overrides):
    return {**config.HEALTH_DEFAULTS, **overrides}


def fold(samples, *, health=None, age=None, latency=None, step=60, transcript=lambda index: 1000):
    """Feed ``(rss_gib, swap_gib, ticks)`` samples ``step`` seconds apart; return every verdict."""
    health = health or settings()
    state: dict = {}
    verdicts = []
    for index, sample in enumerate(samples):
        tree = (
            None
            if sample is None
            else session_health.TreeSample(int(sample[0] * KIB_PER_GIB), int(sample[1] * KIB_PER_GIB), sample[2])
        )
        state, verdict = session_health.advance(
            state,
            tree,
            age_seconds=age,
            latency_ms=latency,
            now=index * step,
            settings=health,
            ticks_per_second=TICKS,
            transcript_bytes=transcript(index),
        )
        verdicts.append(verdict)
    return verdicts


def fake_proc(tmp_path, pid, *, rss_kib, swap_kib, utime, stime, cutime=0, cstime=0):
    root = tmp_path / "proc" / str(pid)
    root.mkdir(parents=True)
    (root / "status").write_text(f"Name:\tagent\nVmRSS:\t{rss_kib} kB\nVmSwap:\t{swap_kib} kB\n", encoding="ascii")
    fields = ["S", "1", "1", "1", "0", "-1", "0", "0", "0", "0", "0", str(utime), str(stime), str(cutime), str(cstime)]
    (root / "stat").write_text(f"{pid} (a b) " + " ".join(fields) + "\n", encoding="ascii")
    (root / "environ").write_text("SECRET_MARKER=hunter2", encoding="ascii")
    (root / "cmdline").write_text("agent --token CMDLINE_MARKER", encoding="ascii")
    (root / "io").write_text("rchar: 1\n", encoding="ascii")
    return tmp_path / "proc"


def test_given_ac_7_1_a_process_tree_when_sampled_then_only_status_and_stat_are_opened(tmp_path):
    proc = fake_proc(tmp_path, 10, rss_kib=2048, swap_kib=512, utime=5, stime=6)
    opened = []
    original = Path.read_text

    def spy(self, *args, **kwargs):
        opened.append(self.name)
        return original(self, *args, **kwargs)

    with patch.object(Path, "read_text", spy):
        sample = session_health.sample_tree([10], 10, proc)

    assert sample == session_health.TreeSample(2048, 512, 11)
    assert sorted(set(opened)) == ["stat", "status"]


def test_given_ac_7_1_reaped_children_when_sampled_then_their_ticks_stay_in_the_total(tmp_path):
    proc = fake_proc(tmp_path, 10, rss_kib=100, swap_kib=0, utime=5, stime=5, cutime=70, cstime=20)

    sample = session_health.sample_tree([10], 10, proc)

    assert sample is not None
    assert sample.ticks == 100


def test_given_ac_7_2_an_unreadable_root_when_sampled_then_there_is_no_sample(tmp_path):
    proc = fake_proc(tmp_path, 10, rss_kib=100, swap_kib=0, utime=1, stime=1)

    assert session_health.sample_tree([99], 99, proc) is None
    assert session_health.sample_tree([10, 99], 99, proc) is None


def test_given_ac_7_2_unknown_metrics_when_folded_then_no_trigger_ever_asserts():
    verdicts = fold([None] * 10, age=None, latency=None)

    assert all(not any(verdict["triggers"].values()) for verdict in verdicts)
    assert all(not verdict["would_recycle"] for verdict in verdicts)
    assert "tree" in verdicts[-1]["metrics"]["unknown"]


def test_given_ac_7_3_rss_over_the_limit_when_folded_then_it_asserts_only_after_the_streak():
    verdicts = fold([(4.0, 0, 0)] * 3)

    assert [verdict["triggers"]["rss"] for verdict in verdicts] == [False, False, True]
    assert verdicts[-1]["would_recycle"] is True


def test_given_ac_7_3_an_asserted_trigger_when_the_value_hovers_then_it_does_not_flap():
    """With a 3 GiB limit and clear ratio 0.8 the verdict clears at 2.4 GiB, so 2.7 GiB holds it."""
    verdicts = fold([(4.0, 0, 0)] * 3 + [(2.7, 0, 0)] * 3 + [(2.0, 0, 0)])

    assert [verdict["triggers"]["rss"] for verdict in verdicts] == [False, False, True, True, True, True, False]


def test_given_ac_7_3_a_one_sample_spike_when_folded_then_it_never_asserts():
    verdicts = fold([(4.0, 0, 0), (1.0, 0, 0), (4.0, 0, 0), (1.0, 0, 0), (4.0, 0, 0)])

    assert not any(verdict["triggers"]["rss"] for verdict in verdicts)


def test_given_ac_7_3_a_zero_threshold_when_folded_then_that_trigger_is_off():
    verdicts = fold([(50.0, 50.0, 0)] * 5, health=settings(rss_gib=0, swap_gib=0))

    assert not any(verdict["would_recycle"] for verdict in verdicts)


def test_given_ac_7_3_slow_connects_when_folded_then_responsiveness_asserts():
    verdicts = fold([(1.0, 0, 0)] * 3, latency=5000)

    assert verdicts[-1]["triggers"]["responsiveness"] is True
    assert verdicts[-1]["would_recycle"] is True


def wasted_run(*, age_hours, minutes=31, settled_pct=12, busy_pct=30, transcript=lambda index: 1000):
    settled = [(1.0, 0.0, index * settled_pct * 60) for index in range(8)]
    base = settled[-1][2]
    wasted = [(1.0, 0.0, base + index * busy_pct * 60) for index in range(1, minutes + 1)]
    return fold(settled + wasted, age=age_hours * 3600, transcript=transcript)


def test_given_ac_7_4_old_and_wasting_cpu_when_folded_then_age_proposes_a_recycle():
    verdict = wasted_run(age_hours=49)[-1]

    assert verdict["triggers"]["wasted_cpu"] and verdict["triggers"]["age"]
    assert verdict["would_recycle"] is True


def test_given_ac_7_4_wasting_but_young_when_folded_then_wasted_cpu_alone_never_proposes():
    verdict = wasted_run(age_hours=1)[-1]

    assert verdict["triggers"]["wasted_cpu"] is True
    assert verdict["would_recycle"] is False


def test_given_a_session_settled_at_a_high_level_when_folded_then_it_is_never_wasting():
    steady = [(1.0, 0.0, index * 14 * 60) for index in range(60)]

    verdict = fold(steady, age=49 * 3600)[-1]

    assert verdict["triggers"]["wasted_cpu"] is False
    assert verdict["metrics"]["cpu_baseline_pct"] == 14.0
    assert verdict["would_recycle"] is False


def test_given_a_growing_transcript_when_folded_then_busy_cpu_is_not_waste():
    verdict = wasted_run(age_hours=49, transcript=lambda index: 1000 + index)[-1]

    assert verdict["triggers"]["wasted_cpu"] is False
    assert verdict["would_recycle"] is False


def test_given_a_margin_not_exceeded_when_folded_then_cpu_is_not_waste():
    verdict = wasted_run(age_hours=49, settled_pct=12, busy_pct=16)[-1]

    assert verdict["triggers"]["wasted_cpu"] is False


def test_given_no_full_baseline_when_folded_then_the_session_is_unknown_never_idle():
    verdicts = fold([(1.0, 0.0, index * 90 * 60) for index in range(5)], age=49 * 3600)

    assert verdicts[-1]["metrics"]["cpu_baseline_pct"] is None
    assert "cpu_baseline" in verdicts[-1]["metrics"]["unknown"]
    assert not any(verdict["triggers"]["wasted_cpu"] for verdict in verdicts)


def test_given_an_unknown_transcript_size_when_folded_then_no_waste_is_asserted():
    verdict = wasted_run(age_hours=49, transcript=lambda index: None)[-1]

    assert verdict["triggers"]["wasted_cpu"] is False
    assert "transcript" in verdict["metrics"]["unknown"]


def test_given_a_sustained_excursion_when_folded_then_the_baseline_does_not_drift_up_to_meet_it():
    verdicts = wasted_run(age_hours=49, minutes=40)

    assert verdicts[-1]["metrics"]["cpu_baseline_pct"] == 12.0
    assert verdicts[-1]["triggers"]["wasted_cpu"] is True


def test_given_the_baseline_size_and_margin_in_config_when_folded_then_they_apply():
    wide = settings(idle_margin_pct=25.0)
    short = settings(idle_baseline_samples=2)

    assert config.read_health_config({"restart_session": {"health": {"idle_baseline_samples": 3}}})
    with pytest.raises(ValueError, match="idle_baseline_samples"):
        config.read_health_config({"restart_session": {"health": {"idle_baseline_samples": 0}}})
    with pytest.raises(ValueError, match="idle_margin_pct"):
        config.read_health_config({"restart_session": {"health": {"idle_margin_pct": -1}}})
    settled = [(1.0, 0.0, index * 12 * 60) for index in range(4)]
    busy = [(1.0, 0.0, settled[-1][2] + index * 30 * 60) for index in range(1, 40)]
    assert fold(settled + busy, health=wide)[-1]["triggers"]["wasted_cpu"] is False
    assert fold(settled + busy, health=short)[-1]["triggers"]["wasted_cpu"] is True


def test_given_ac_7_4_ticks_that_fall_when_folded_then_the_window_restarts_and_is_never_negative():
    verdicts = fold([(1.0, 0, 6000), (1.0, 0, 1000), (1.0, 0, 1000), (1.0, 0, 7000)])

    rates = [verdict["metrics"]["cpu_pct"] for verdict in verdicts]
    assert rates[0] is None and rates[1] is None
    assert rates[2] == 0.0
    assert all(rate is None or rate >= 0 for rate in rates)


def test_given_ac_7_5_the_shipped_defaults_when_read_then_health_is_observe():
    assert config.read_health_config({})["mode"] == "observe"
    assert config.read_restart_config({})["auto"] is False


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "reap"},
        {"mode": True},
        {"never_sessions": "gil"},
        {"never_sessions": ["a b"]},
        {"assert_samples": 0},
        {"assert_samples": 1.5},
        {"clear_ratio": 0},
        {"clear_ratio": 1.5},
        {"rss_gib": -1},
        {"rss_gib": float("inf")},
        {"swap_gib": True},
    ],
)
def test_given_ac_7_5_an_invalid_health_value_when_read_then_it_is_refused(bad):
    with pytest.raises(ValueError, match=r"restart_session\.health"):
        config.read_health_config({"restart_session": {"health": bad}})


def test_given_ac_7_5_an_invalid_health_table_when_settings_resolve_then_the_mode_is_off():
    assert restart._health_settings({"restart_session": {"health": {"mode": "reap"}}})["mode"] == "off"
    assert restart._health_settings({"restart_session": {"health": []}})["mode"] == "off"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: tmp_path)
    monkeypatch.setattr(restart.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(restart.session_health, "host_pressure", lambda: {"memory_some_avg10": 0.0, "swap_pages": 0})
    return tmp_path


class FakeAgent:
    def __init__(self, pid):
        self.pid = pid

    def create_time(self):
        return 0.0

    def parent(self):
        return None

    def children(self, recursive=False):
        return []


def evaluate(home, monkeypatch, *, health=None, gates=None, session="session-1"):
    monkeypatch.setattr(restart.psutil, "Process", FakeAgent)
    monkeypatch.setattr(
        restart.session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0)
    )
    monkeypatch.setattr(restart, "_check", lambda record, settings, commands: {"gates": gates or {"context": "PASS"}})
    record = {"pid": os.getpid(), "messagingSocketPath": None}
    return restart.observe_health(
        session, record, config.read_restart_config({}), settings(**(health or {})), commands={}
    )


def test_given_ac_7_6_an_observed_session_when_evaluated_then_nothing_is_signalled_or_restarted(home, monkeypatch):
    with (
        patch.object(restart.os, "kill", side_effect=AssertionError("signal")),
        patch.object(restart, "restart", side_effect=AssertionError("restart")),
    ):
        entry = evaluate(home, monkeypatch, health={"rss_gib": 0.0001, "assert_samples": 1})

    assert entry["triggers"]["rss"] is True
    assert entry["would_recycle"] is True
    assert "health-observe" in entry["refusals"]


CANDIDATE = {"rss_gib": 0.0001, "assert_samples": 1}


def test_given_ac_7_6_a_refusing_gate_when_evaluated_then_its_reason_is_logged(home, monkeypatch):
    entry = evaluate(
        home,
        monkeypatch,
        health=CANDIDATE,
        gates={"background-descendants": "background-work", "context": "PASS"},
    )

    assert "background-work" in entry["refusals"]
    assert "PASS" not in entry["refusals"]
    assert entry["evaluated"] is True


def test_given_ac_7_6_an_unavailable_check_when_evaluated_then_check_unavailable_is_logged(home, monkeypatch):
    monkeypatch.setattr(restart.psutil, "Process", FakeAgent)
    monkeypatch.setattr(
        restart.session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0)
    )

    def broken(record, settings, commands):
        raise restart.Refusal("target")

    monkeypatch.setattr(restart, "_check", broken)
    entry = restart.observe_health(
        "session-1", {"pid": os.getpid()}, config.read_restart_config({}), settings(**CANDIDATE), commands={}
    )

    assert "check-unavailable" in entry["refusals"]


def test_given_a_session_with_no_candidate_when_evaluated_then_the_full_check_never_runs(home, monkeypatch):
    monkeypatch.setattr(restart, "_sample_turn", lambda session, settings: False)
    monkeypatch.setattr(restart, "_check", lambda *args: (_ for _ in ()).throw(AssertionError("full check")))
    monkeypatch.setattr(restart.psutil, "Process", FakeAgent)
    monkeypatch.setattr(
        restart.session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0)
    )

    entry = restart.observe_health(
        "session-1", {"pid": os.getpid(), "messagingSocketPath": None}, config.read_restart_config({}), settings(), {}
    )

    assert entry["evaluated"] is False
    assert "not-evaluated" in entry["refusals"]
    assert entry["would_recycle"] is False


def test_given_a_candidate_when_evaluated_then_the_full_check_runs_once(home, monkeypatch):
    calls = []
    monkeypatch.setattr(restart, "_check", lambda *args: calls.append(args) or {"gates": {"context": "PASS"}})
    monkeypatch.setattr(restart.psutil, "Process", FakeAgent)
    monkeypatch.setattr(
        restart.session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0)
    )

    entry = restart.observe_health(
        "session-1",
        {"pid": os.getpid(), "messagingSocketPath": None},
        config.read_restart_config({}),
        settings(**CANDIDATE),
        {},
    )

    assert len(calls) == 1
    assert entry["evaluated"] is True
    assert "not-evaluated" not in entry["refusals"]


def test_given_a_never_session_that_is_a_candidate_when_evaluated_then_the_full_check_never_runs(home, monkeypatch):
    monkeypatch.setattr(restart, "_check", lambda *args: (_ for _ in ()).throw(AssertionError("full check")))
    monkeypatch.setattr(restart.psutil, "Process", FakeAgent)
    monkeypatch.setattr(
        restart.session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0)
    )

    entry = restart.observe_health(
        "session-1",
        {"pid": os.getpid(), "messagingSocketPath": None},
        config.read_restart_config({}),
        settings(never_sessions=["session-1"], **CANDIDATE),
        {},
    )

    assert entry["evaluated"] is False
    assert "never-session" in entry["refusals"]


def test_given_the_host_under_pressure_when_evaluated_then_pressure_and_freshness_are_logged(home, monkeypatch):
    monkeypatch.setattr(restart.session_health, "host_pressure", lambda: {"memory_some_avg10": 12.5, "swap_pages": 7})

    entry = evaluate(home, monkeypatch)

    assert entry["host"]["memory_some_avg10"] == 12.5
    assert entry["host"]["swap_pages"] == 7
    assert entry["host"]["read_at"] == entry["at"]


@pytest.mark.parametrize(
    ("pressure", "bound", "runs"),
    [(12.5, 10.0, False), (10.0, 10.0, False), (9.9, 10.0, True), (None, 10.0, True), (50.0, 0, True)],
)
def test_given_host_memory_pressure_when_a_candidate_is_evaluated_then_the_full_check_runs_only_below_the_bound(
    home, monkeypatch, pressure, bound, runs
):
    calls = []
    monkeypatch.setattr(
        restart.session_health, "host_pressure", lambda: {"memory_some_avg10": pressure, "swap_pages": 0}
    )
    monkeypatch.setattr(restart, "_check", lambda *args: calls.append(args) or {"gates": {"context": "PASS"}})
    monkeypatch.setattr(restart.psutil, "Process", FakeAgent)
    monkeypatch.setattr(
        restart.session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0)
    )

    entry = restart.observe_health(
        "session-1",
        {"pid": os.getpid(), "messagingSocketPath": None},
        config.read_restart_config({}),
        settings(pressure_skip_avg10=bound, **CANDIDATE),
        {},
    )

    assert (len(calls) == 1) is runs
    assert entry["evaluated"] is runs
    assert ("host-pressure" in entry["refusals"]) is not runs
    assert entry["triggers"]["rss"] is True
    assert entry["host"]["memory_some_avg10"] == pressure


def test_given_ac_7_5_a_negative_pressure_bound_when_read_then_it_is_refused():
    with pytest.raises(ValueError, match="pressure_skip_avg10"):
        config.read_health_config({"restart_session": {"health": {"pressure_skip_avg10": -1}}})


def test_given_no_proc_filesystem_when_sampled_then_the_tree_is_unknown_never_healthy(tmp_path):
    assert session_health.sample_tree([os.getpid()], os.getpid(), proc=tmp_path / "absent") is None
    assert session_health.host_pressure(proc=tmp_path / "absent") == {"memory_some_avg10": None, "swap_pages": None}


def test_given_a_missing_sample_mid_run_when_folded_then_the_waste_streak_restarts():
    settled = [(1.0, 0.0, index * 12 * 60) for index in range(8)]
    busy = [(1.0, 0.0, settled[-1][2] + index * 30 * 60) for index in range(1, 27)]
    gap = [None]
    after = [(1.0, 0.0, 0)] + [(1.0, 0.0, index * 30 * 60) for index in range(1, 8)]

    verdict = fold(settled + busy + gap + after, age=49 * 3600)[-1]

    assert verdict["triggers"]["wasted_cpu"] is False
    assert verdict["would_recycle"] is False


def test_given_an_unbroken_run_when_folded_then_the_streak_still_asserts():
    assert wasted_run(age_hours=49, minutes=40)[-1]["triggers"]["wasted_cpu"] is True


def advance_in(state, generation, *, rss_gib=1.0):
    return session_health.advance(
        state,
        session_health.TreeSample(int(rss_gib * KIB_PER_GIB), 0, 0),
        age_seconds=1,
        latency_ms=None,
        now=0,
        settings=settings(rss_gib=0.5, assert_samples=1),
        ticks_per_second=TICKS,
        generation=generation,
    )


def test_given_a_replacement_generation_when_folded_then_it_inherits_no_streak_or_idle_time():
    state, first = advance_in({}, [100, 5.0])
    state["idle_since"] = -4000
    state["baseline"] = [12.0]

    state, second = advance_in(state, [200, 9.0], rss_gib=0.1)

    assert first["triggers"]["rss"] is True
    assert second["triggers"]["rss"] is False
    assert "idle_since" not in state
    assert state["generation"] == [200, 9.0]


def test_given_the_same_generation_when_folded_then_the_streak_carries_over():
    state, _ = advance_in({}, [100, 5.0])

    state, second = advance_in(state, [100, 5.0])

    assert second["triggers"]["rss"] is True


def test_given_an_unknown_generation_when_folded_then_no_old_state_is_inherited():
    state, _ = advance_in({}, [100, 5.0])

    state, second = advance_in(state, None, rss_gib=0.1)

    assert second["triggers"]["rss"] is False


def test_given_ac_7_7_a_never_session_when_evaluated_then_it_is_never_proposed(home, monkeypatch):
    entry = evaluate(
        home, monkeypatch, health={"never_sessions": ["session-1"], "rss_gib": 0.0001, "assert_samples": 1}
    )

    assert entry["would_recycle"] is False
    assert "never-session" in entry["refusals"]


def test_given_ac_7_8_an_unreadable_tree_when_evaluated_then_metric_unknown_and_no_proposal(home, monkeypatch):
    monkeypatch.setattr(restart.psutil, "Process", lambda pid: (_ for _ in ()).throw(restart.psutil.NoSuchProcess(pid)))
    monkeypatch.setattr(restart, "_check", lambda record, settings, commands: {"gates": {}})

    entry = restart.observe_health(
        "session-1", {"pid": 2**22 + 1}, config.read_restart_config({}), settings(), commands={}
    )

    assert "metric-unknown" in entry["refusals"]
    assert entry["would_recycle"] is False


def test_given_ac_7_9_planted_secrets_when_evaluated_then_no_log_line_carries_them(home, monkeypatch):
    monkeypatch.setenv("PLANTED_ENV", "ENV_MARKER_9f3a")
    evaluate(home, monkeypatch)
    evaluate(home, monkeypatch)

    log = (home / "restart-session" / "health.log").read_text(encoding="utf-8")
    lines = [json.loads(line) for line in log.splitlines()]

    assert len(lines) == 2
    assert "ENV_MARKER_9f3a" not in log
    assert set(lines[0]) == {
        "session",
        "at",
        "mode",
        "metrics",
        "triggers",
        "would_recycle",
        "refusals",
        "evaluated",
        "sample",
        "host",
    }
    assert (home / "restart-session" / "session-1.health.json").exists()


def test_given_ac_7_9_two_evaluations_when_folded_then_the_streak_persists_between_processes(home, monkeypatch):
    for _ in range(3):
        entry = evaluate(home, monkeypatch, health={"rss_gib": 0.0001, "assert_samples": 3})

    assert entry["triggers"]["rss"] is True


def test_given_health_log_exceeds_limit_when_evaluated_then_rotates_and_caps_backups(home, monkeypatch):
    monkeypatch.setattr(restart, "HEALTH_LOG_BACKUP_COUNT", 2)
    first = evaluate(home, monkeypatch)
    log_path = home / "restart-session" / "health.log"
    entry_size = log_path.stat().st_size
    monkeypatch.setattr(restart, "HEALTH_LOG_MAX_BYTES", entry_size)

    second = evaluate(home, monkeypatch)
    third = evaluate(home, monkeypatch)
    fourth = evaluate(home, monkeypatch)

    active = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    backup1 = [json.loads(line) for line in log_path.with_name("health.log.1").read_text(encoding="utf-8").splitlines()]
    backup2 = [json.loads(line) for line in log_path.with_name("health.log.2").read_text(encoding="utf-8").splitlines()]

    assert active == [fourth]
    assert backup1 == [third]
    assert backup2 == [second]
    assert not log_path.with_name("health.log.3").exists()
    assert first["session"] == "session-1"


def test_given_action_log_exceeds_limit_when_appended_then_rotates_via_shared_helper(home, monkeypatch):
    monkeypatch.setattr(restart, "HEALTH_LOG_MAX_BYTES", 40)
    monkeypatch.setattr(restart, "HEALTH_LOG_BACKUP_COUNT", 1)

    restart._health_log({"event": "first", "payload": "a" * 30})
    restart._health_log({"event": "second", "payload": "b" * 30})

    log_path = home / "restart-session" / "health.log"
    active = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    backup1 = [json.loads(line) for line in log_path.with_name("health.log.1").read_text(encoding="utf-8").splitlines()]

    assert active == [{"event": "second", "payload": "b" * 30}]
    assert backup1 == [{"event": "first", "payload": "a" * 30}]
    assert not log_path.with_name("health.log.2").exists()


def heartbeat_spawns(home, configuration):
    with patch.object(restart.subprocess, "Popen") as spawn:
        restart.schedule_auto("session-1", configuration)
    return spawn.call_count


def test_given_ac_7_10_default_config_when_a_heartbeat_arrives_then_one_observe_evaluator_is_spawned(home):
    assert heartbeat_spawns(home, {}) == 1


def test_given_ac_7_10_health_off_and_auto_off_when_a_heartbeat_arrives_then_nothing_is_spawned(home):
    assert heartbeat_spawns(home, {"restart_session": {"health": {"mode": "off"}}}) == 0


def test_given_ac_7_10_an_invalid_health_table_when_a_heartbeat_arrives_then_nothing_is_spawned(home):
    assert heartbeat_spawns(home, {"restart_session": {"health": {"mode": "reap"}}}) == 0


def test_given_ac_7_10_observe_mode_when_the_evaluator_runs_then_it_does_not_enter_the_restart_path(home, monkeypatch):
    monkeypatch.setattr(config, "load_config", lambda: {"restart_session": {"auto": False}})
    record = {"pid": os.getpid(), "sessionId": "id-1"}
    monkeypatch.setattr(restart, "resolve_target", lambda session: (None, record))
    monkeypatch.setattr(restart, "_pane", lambda rec: ("session-1",))
    monkeypatch.setattr(restart, "load_commands", dict)
    seen = []
    monkeypatch.setattr(restart, "observe_health", lambda *args: seen.append(args) or {})

    with (
        patch.object(restart, "restart", side_effect=AssertionError("restart")),
        patch.object(restart, "trigger_verdicts", side_effect=AssertionError("triggers")),
    ):
        report = restart.restart_auto("session-1")

    assert len(seen) == 1
    assert report["reason"] == "disabled"


def test_given_a_platform_without_sysconf_when_ticks_are_read_then_the_linux_default_is_used(monkeypatch):
    monkeypatch.delattr(session_health.os, "sysconf", raising=False)

    assert session_health.clock_ticks_per_second() == session_health.LINUX_USER_HZ


def test_given_the_sample_slot_when_a_non_candidate_is_evaluated_then_it_is_marked_and_never_acted_on(
    home, monkeypatch
):
    monkeypatch.setattr(restart, "_sample_turn", lambda session, settings: True)

    entry = evaluate(home, monkeypatch, gates={"context": "PASS", "background-descendants": "background-work"})

    assert entry["sample"] is True
    assert entry["evaluated"] is True
    assert entry["would_recycle"] is False
    assert "background-work" in entry["refusals"]


def test_given_a_candidate_when_evaluated_then_it_is_not_marked_as_a_sample(home, monkeypatch):
    monkeypatch.setattr(restart, "_sample_turn", lambda session, settings: True)

    entry = evaluate(home, monkeypatch, health=CANDIDATE)

    assert entry["sample"] is False
    assert entry["evaluated"] is True


def test_given_a_never_session_in_the_sample_slot_when_evaluated_then_the_full_check_never_runs(home, monkeypatch):
    monkeypatch.setattr(restart, "_sample_turn", lambda session, settings: True)
    monkeypatch.setattr(restart, "_check", lambda *args: (_ for _ in ()).throw(AssertionError("full check")))
    monkeypatch.setattr(restart.psutil, "Process", FakeAgent)
    monkeypatch.setattr(
        restart.session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0)
    )

    entry = restart.observe_health(
        "session-1",
        {"pid": os.getpid(), "messagingSocketPath": None},
        config.read_restart_config({}),
        settings(never_sessions=["session-1"]),
        {},
    )

    assert entry["sample"] is False
    assert entry["evaluated"] is False


def test_given_several_sessions_when_the_interval_turns_then_exactly_one_holds_the_slot_round_robin(home, monkeypatch):
    names = ["alpha", "beta", "gamma"]
    for name in names:
        (home / "restart-session").mkdir(exist_ok=True)
        (home / "restart-session" / f"{name}.health.json").write_text("{}", encoding="utf-8")
    interval = config.read_restart_config({})["auto_interval_seconds"]
    holders = []
    for tick in range(6):
        monkeypatch.setattr(restart.time, "time", lambda tick=tick: tick * interval + 1.0)
        turn = [name for name in names if restart._sample_turn(name, {"auto_interval_seconds": interval})]
        assert len(turn) == 1
        holders.append(turn[0])

    assert holders == names + names


def test_given_a_session_with_no_state_file_yet_when_the_slot_turns_then_it_still_gets_its_turn(home, monkeypatch):
    interval = 600
    turns = set()
    for tick in range(4):
        monkeypatch.setattr(restart.time, "time", lambda tick=tick: tick * interval + 1.0)
        if restart._sample_turn("fresh", {"auto_interval_seconds": interval}):
            turns.add(tick)

    assert turns == {0, 1, 2, 3}


def stub_check_world(monkeypatch, tmp_path, read):
    """Every collaborator of the guarded check except the transcript read is a pass."""
    from contextlib import nullcontext

    for gate in ("managed_gate", "boot_recipe_gate", "activation_gate", "descendants_gate"):
        monkeypatch.setattr(restart, gate, lambda *args: None)
    monkeypatch.setattr(restart, "idle_gate", lambda record, rows, settings: None)
    monkeypatch.setattr(restart, "context_gate", lambda rows, settings: True)
    monkeypatch.setattr(restart, "transcript_path", lambda record: tmp_path / "transcript.jsonl")
    monkeypatch.setattr(restart, "transcript_tail", read)
    monkeypatch.setattr(restart, "_pane", lambda record: ("session", "%1"))
    monkeypatch.setattr(restart, "state_paths", lambda session: (tmp_path, tmp_path / "result", tmp_path / "request"))
    monkeypatch.setattr(restart, "session_lock", lambda session: nullcontext(object()))
    monkeypatch.setattr(restart, "_reconcile_failed_request", lambda record, lock: True)
    monkeypatch.setattr(restart, "trigger_verdicts", lambda record, commands: {})
    monkeypatch.setattr(restart, "_signal_supported", lambda: True)


def test_given_a_guarded_check_when_it_runs_then_the_transcript_is_read_once_for_both_gates(monkeypatch, tmp_path):
    reads = []
    stub_check_world(
        monkeypatch,
        tmp_path,
        lambda path, since=None, incremental=False, retention_days=0: reads.append(incremental) or [{"type": "user"}],
    )

    report = restart._check(
        {"cwd": str(tmp_path), "pid": 1}, config.read_restart_config(config.load_config()), {"inject": ["x"]}
    )

    assert reads == [True]
    assert report["gates"]["idle-background-transcript"] == "PASS"
    assert report["gates"]["context"] == "PASS"


def test_given_an_unfinished_background_launch_when_checked_then_both_transcript_gates_refuse_after_one_read(
    monkeypatch, tmp_path
):
    reads = []

    def read(path, since=None, incremental=False, retention_days=0):
        reads.append(path)
        raise restart.Refusal("background-work", "unfinished background launch")

    stub_check_world(monkeypatch, tmp_path, read)

    report = restart._check(
        {"cwd": str(tmp_path), "pid": 1}, config.read_restart_config(config.load_config()), {"inject": ["x"]}
    )

    assert len(reads) == 1
    assert report["gates"]["idle-background-transcript"] == "background-work"
    assert report["gates"]["context"] == "background-work"
    assert report["reason"] == "refused"
