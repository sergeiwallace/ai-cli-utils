"""The acting health mode recycles one idle, gated session through the guarded restart path (AI-CLI-4jh5j).

The gates are the rails: the existing guarded check (chief, lander, busy, background work), the
canary allowlist, cooldown, the no-benefit record, a fresh host-pressure read just before the
signal, and host-wide pacing. Every test drives ``restart_auto``, the entry point the heartbeat
spawns, with the guarded ``restart`` replaced by a recorder.
"""

import json
import os
import time

import pytest

from ai_cli import config, health_pacing, session_health
from ai_cli import session_restart as restart

SESSION = "session-1"
CANDIDATE_ENTRY = {
    "would_recycle": True,
    "evaluated": True,
    "refusals": ["health-act"],
    "triggers": {"rss": True, "age": False},
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: tmp_path)
    monkeypatch.setattr(restart.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(session_health, "host_pressure", lambda: {"memory_some_avg10": 0.0, "swap_pages": 0})
    return tmp_path


class World:
    """One session, the config around it, and a recorder standing in for the guarded restart."""

    def __init__(self, home, monkeypatch, health=None, entry=None, outcome="restarted", sets_result=True):
        self.home = home
        self.calls: list[dict] = []
        self.entry = entry or CANDIDATE_ENTRY
        self.outcome = outcome
        self.sets_result = sets_result
        configuration = {"restart_session": {"auto": False, "health": {"mode": "act", **(health or {})}}}
        record = {"pid": os.getpid(), "sessionId": "id-1"}
        monkeypatch.setattr(config, "load_config", lambda: configuration)
        monkeypatch.setattr(restart, "resolve_target", lambda session: (None, record))
        monkeypatch.setattr(restart, "_pane", lambda rec: (SESSION,))
        monkeypatch.setattr(restart, "load_commands", dict)
        monkeypatch.setattr(restart, "observe_health", lambda *args: self.entry)
        monkeypatch.setattr(restart, "restart", self.fake_restart)

    def fake_restart(self, target, **kwargs):
        self.calls.append({"target": target, **kwargs})
        if self.sets_result:
            _, result_path, _ = restart.state_paths(SESSION)
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps({"session_id": "id-1", "last_restart": time.time(), "failed": False}))
        return restart._report(self.outcome)

    def log_lines(self) -> list[dict]:
        path = self.home / "restart-session" / "health.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def last_action(self) -> dict:
        return [line for line in self.log_lines() if "action" in line][-1]

    def record_path(self):
        lock_path, _, _ = restart.state_paths(SESSION)
        return lock_path.with_suffix(".health-recycle.json")

    def ledger(self) -> list[dict]:
        path = self.home / "restart-session" / "health-host.json"
        return json.loads(path.read_text())["actions"] if path.exists() else []


def test_given_the_shipped_act_defaults_when_read_then_the_new_keys_are_safe():
    health = config.read_health_config({"restart_session": {"health": {"mode": "act"}}})

    assert health["mode"] == "act"
    assert health["canary_sessions"] == []
    assert health["health_cooldown_seconds"] == 21600
    assert health["no_benefit_window_seconds"] == 7200
    assert health["max_concurrent"] == 1
    assert health["min_gap_seconds"] == 900
    assert health["max_per_hour"] == 2


@pytest.mark.parametrize(
    "bad",
    [
        {"max_concurrent": 0},
        {"max_per_hour": 0},
        {"max_concurrent": 1.5},
        {"canary_sessions": "gil"},
        {"canary_sessions": ["a b"]},
        {"health_cooldown_seconds": -1},
        {"no_benefit_window_seconds": float("inf")},
        {"min_gap_seconds": True},
    ],
)
def test_given_an_invalid_act_setting_when_read_then_it_is_refused(bad):
    with pytest.raises(ValueError, match=r"restart_session\.health"):
        config.read_health_config({"restart_session": {"health": bad}})


def test_given_an_unknown_mode_when_read_then_it_is_refused():
    with pytest.raises(ValueError, match=r"restart_session\.health\.mode"):
        config.read_health_config({"restart_session": {"health": {"mode": "reap"}}})


def test_given_act_mode_when_observed_then_the_refusal_is_health_act_not_health_observe(home, monkeypatch):
    class Agent:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            return 0.0

        def parent(self):
            return None

        def children(self, recursive=False):
            return []

    monkeypatch.setattr(restart.psutil, "Process", Agent)
    monkeypatch.setattr(session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0))
    monkeypatch.setattr(restart, "_check", lambda record, settings, commands: {"gates": {"context": "PASS"}})
    health = {**config.HEALTH_DEFAULTS, "mode": "act", "rss_gib": 0.0001, "assert_samples": 1}

    entry = restart.observe_health(SESSION, {"pid": os.getpid()}, config.read_restart_config({}), health, commands={})

    assert entry["would_recycle"] is True
    assert "health-act" in entry["refusals"]
    assert "health-observe" not in entry["refusals"]


@pytest.fixture
def observed_tree(monkeypatch):
    class Agent:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            return 0.0

        def parent(self):
            return None

        def children(self, recursive=False):
            return []

    monkeypatch.setattr(restart.psutil, "Process", Agent)
    monkeypatch.setattr(session_health, "sample_tree", lambda pids, root: session_health.TreeSample(1024 * 1024, 0, 0))
    monkeypatch.setattr(restart, "_check", lambda record, settings, commands: {"gates": {"context": "PASS"}})


def observe(health):
    merged = {**config.HEALTH_DEFAULTS, "mode": "act", "assert_samples": 1, **health}
    return restart.observe_health(SESSION, {"pid": os.getpid()}, config.read_restart_config({}), merged, commands={})


def test_given_rss_asserted_and_cpu_baseline_unknown_when_observed_then_only_the_act_gate_stands_in_the_way(
    home, monkeypatch, observed_tree
):
    entry = observe({"rss_gib": 0.0001})

    assert entry["triggers"]["rss"] is True
    assert entry["metrics"]["cpu_baseline_pct"] is None
    assert "cpu_baseline" in entry["metrics"]["unknown"]
    assert entry["refusals"] == ["health-act"]
    assert restart._health_candidate(entry)
    logged = [json.loads(line) for line in (home / "restart-session" / "health.log").read_text().splitlines()]
    assert "cpu_baseline" in logged[-1]["metrics"]["unknown"]


def test_given_wasted_cpu_the_only_asserted_trigger_and_cpu_baseline_unknown_when_observed_then_it_is_refused(
    home, monkeypatch, observed_tree
):
    verdict = {
        "metrics": {"unknown": ["cpu_baseline"]},
        "triggers": {"rss": False, "swap": False, "responsiveness": False, "wasted_cpu": True, "age": False},
        "would_recycle": False,
    }
    monkeypatch.setattr(session_health, "advance", lambda state, sample, **kwargs: (state, verdict))
    monkeypatch.setattr(restart, "_sample_turn", lambda session, settings: True)

    entry = observe({})

    assert "metric-unknown" in entry["refusals"]
    assert not restart._health_candidate(entry)


def test_given_age_asserted_without_wasted_cpu_when_rss_is_asserted_then_an_unknown_baseline_does_not_veto():
    result = {
        "metrics": {"unknown": ["cpu_baseline"]},
        "triggers": {"rss": True, "swap": False, "responsiveness": False, "wasted_cpu": False, "age": True},
    }

    assert not session_health.unknown_metric_vetoes(result)


def test_given_a_missing_process_tree_when_rss_is_asserted_then_the_tree_metric_still_vetoes():
    result = {
        "metrics": {"unknown": ["tree", "cpu_baseline"]},
        "triggers": {"rss": True, "swap": False, "responsiveness": False, "wasted_cpu": False, "age": False},
    }

    assert session_health.unknown_metric_vetoes(result)


def test_given_a_gated_candidate_when_evaluated_then_the_guarded_restart_runs_once_detached_and_automatic(
    home, monkeypatch
):
    world = World(home, monkeypatch)

    report = restart.restart_auto(SESSION)

    assert report["reason"] == "restarted"
    assert len(world.calls) == 1
    call = world.calls[0]
    assert call["target"] == "id-1"
    assert call["detached"] is True
    assert call["automatic"] is True
    assert call["expected_tmux_session"] == SESSION
    assert callable(call["pre_signal"])
    assert world.last_action()["action"] == "recycle"


@pytest.mark.parametrize(
    "refusals",
    [
        ["health-act", "chief"],
        ["health-act", "busy"],
        ["health-act", "background-work"],
        ["health-act", "metric-unknown"],
        ["health-act", "check-unavailable"],
        ["health-act", "never-session"],
        ["health-act", "host-pressure"],
        ["health-observe"],
    ],
)
def test_given_any_other_refusal_when_evaluated_then_nothing_is_signalled(home, monkeypatch, refusals):
    world = World(home, monkeypatch, entry={**CANDIDATE_ENTRY, "refusals": refusals})

    restart.restart_auto(SESSION)

    assert world.calls == []


@pytest.mark.parametrize(
    "entry",
    [
        {**CANDIDATE_ENTRY, "would_recycle": False},
        {**CANDIDATE_ENTRY, "evaluated": False},
    ],
)
def test_given_no_recycle_proposal_when_evaluated_then_nothing_is_signalled(home, monkeypatch, entry):
    world = World(home, monkeypatch, entry=entry)

    restart.restart_auto(SESSION)

    assert world.calls == []


def test_given_observe_mode_when_a_candidate_is_evaluated_then_nothing_is_signalled(home, monkeypatch):
    world = World(
        home, monkeypatch, health={"mode": "observe"}, entry={**CANDIDATE_ENTRY, "refusals": ["health-observe"]}
    )

    restart.restart_auto(SESSION)

    assert world.calls == []


def test_given_a_canary_list_when_another_session_is_a_candidate_then_it_is_skipped_and_logged(home, monkeypatch):
    world = World(home, monkeypatch, health={"canary_sessions": ["other-session"]})

    restart.restart_auto(SESSION)

    assert world.calls == []
    assert world.last_action() == {**world.last_action(), "action": "skip", "reason": "not-canary"}


def test_given_a_canary_list_naming_this_session_when_a_candidate_then_it_is_recycled(home, monkeypatch):
    world = World(home, monkeypatch, health={"canary_sessions": [SESSION]})

    restart.restart_auto(SESSION)

    assert len(world.calls) == 1


def test_given_a_recent_restart_when_a_candidate_is_evaluated_then_the_health_cooldown_refuses(home, monkeypatch):
    world = World(home, monkeypatch)
    _, result_path, _ = restart.state_paths(SESSION)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps({"session_id": "id-1", "last_restart": time.time() - 60, "failed": False}))

    restart.restart_auto(SESSION)

    assert world.calls == []
    assert world.last_action()["reason"] == "health-cooldown"


def test_given_an_old_restart_when_a_candidate_is_evaluated_then_the_cooldown_has_passed(home, monkeypatch):
    world = World(home, monkeypatch)
    _, result_path, _ = restart.state_paths(SESSION)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps({"session_id": "id-0", "last_restart": time.time() - 22000, "failed": False}))

    restart.restart_auto(SESSION)

    assert len(world.calls) == 1


def test_given_a_recycle_that_did_not_help_when_the_same_trigger_asserts_again_then_no_benefit_refuses(
    home, monkeypatch
):
    world = World(home, monkeypatch, health={"health_cooldown_seconds": 0})
    world.record_path().parent.mkdir(parents=True, exist_ok=True)
    world.record_path().write_text(json.dumps({"at": time.time() - 600, "triggers": ["rss"]}))

    restart.restart_auto(SESSION)

    assert world.calls == []
    assert world.last_action()["reason"] == "no-benefit"


def test_given_a_recycle_for_another_trigger_when_this_one_asserts_then_no_benefit_does_not_refuse(home, monkeypatch):
    world = World(home, monkeypatch, health={"health_cooldown_seconds": 0})
    world.record_path().parent.mkdir(parents=True, exist_ok=True)
    world.record_path().write_text(json.dumps({"at": time.time() - 600, "triggers": ["age"]}))

    restart.restart_auto(SESSION)

    assert len(world.calls) == 1


def test_given_an_old_no_benefit_record_when_the_window_has_passed_then_it_no_longer_refuses(home, monkeypatch):
    world = World(home, monkeypatch, health={"health_cooldown_seconds": 0})
    world.record_path().parent.mkdir(parents=True, exist_ok=True)
    world.record_path().write_text(json.dumps({"at": time.time() - 8000, "triggers": ["rss"]}))

    restart.restart_auto(SESSION)

    assert len(world.calls) == 1


def test_given_a_corrupt_no_benefit_record_when_evaluated_then_it_fails_closed(home, monkeypatch):
    world = World(home, monkeypatch, health={"health_cooldown_seconds": 0})
    world.record_path().parent.mkdir(parents=True, exist_ok=True)
    world.record_path().write_text("not json")

    restart.restart_auto(SESSION)

    assert world.calls == []
    assert world.last_action()["reason"] == "no-benefit"


def test_given_a_restarted_recycle_when_it_finishes_then_the_no_benefit_record_names_its_triggers(home, monkeypatch):
    world = World(home, monkeypatch)

    restart.restart_auto(SESSION)

    record = json.loads(world.record_path().read_text())
    assert record["triggers"] == ["rss"]
    assert abs(record["at"] - time.time()) < 30


def test_given_a_refused_recycle_when_it_finishes_then_no_no_benefit_record_is_written(home, monkeypatch):
    world = World(home, monkeypatch, outcome="busy", sets_result=False)

    restart.restart_auto(SESSION)

    assert len(world.calls) == 1
    assert not world.record_path().exists()
    assert world.last_action()["reason"] == "busy"


def test_given_host_pressure_at_the_signal_when_the_pre_signal_check_runs_then_it_refuses_with_pressure(
    home, monkeypatch
):
    world = World(home, monkeypatch)
    restart.restart_auto(SESSION)
    pre_signal = world.calls[0]["pre_signal"]

    monkeypatch.setattr(session_health, "host_pressure", lambda: {"memory_some_avg10": 40.0, "swap_pages": 0})

    with pytest.raises(restart.Refusal) as refusal:
        pre_signal()
    assert refusal.value.reason == "pressure"


def test_given_calm_host_pressure_at_the_signal_when_the_pre_signal_check_runs_then_it_passes(home, monkeypatch):
    world = World(home, monkeypatch)
    restart.restart_auto(SESSION)

    world.calls[0]["pre_signal"]()


def test_given_an_unreadable_pressure_at_the_signal_when_the_pre_signal_check_runs_then_it_passes_like_observe(
    home, monkeypatch
):
    world = World(home, monkeypatch)
    restart.restart_auto(SESSION)
    monkeypatch.setattr(session_health, "host_pressure", lambda: {"memory_some_avg10": None, "swap_pages": None})

    world.calls[0]["pre_signal"]()


def test_given_a_recycle_in_flight_on_the_host_when_a_candidate_is_evaluated_then_pacing_refuses(home, monkeypatch):
    world = World(home, monkeypatch)
    health_pacing.reserve(home / "restart-session", "someone-else", config.HEALTH_DEFAULTS, time.time())

    restart.restart_auto(SESSION)

    assert world.calls == []
    assert world.last_action()["reason"] == "stagger-concurrent"


def test_given_a_signalled_recycle_when_it_finishes_then_its_reservation_stays_as_a_done_entry(home, monkeypatch):
    world = World(home, monkeypatch)

    restart.restart_auto(SESSION)

    assert [entry["done"] for entry in world.ledger()] == [True]


def test_given_a_recycle_refused_before_any_signal_when_it_finishes_then_its_reservation_is_dropped(home, monkeypatch):
    world = World(home, monkeypatch, outcome="busy", sets_result=False)

    restart.restart_auto(SESSION)

    assert world.ledger() == []


def test_given_a_restart_that_raises_when_a_recycle_runs_then_the_reservation_is_still_released(home, monkeypatch):
    world = World(home, monkeypatch)

    def boom(target, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(restart, "restart", boom)

    with pytest.raises(RuntimeError):
        restart.restart_auto(SESSION)

    assert world.ledger() == []


def test_given_a_recycle_when_it_runs_then_the_manual_trigger_path_is_not_also_taken(home, monkeypatch):
    world = World(home, monkeypatch)
    monkeypatch.setattr(restart, "trigger_verdicts", lambda *args: (_ for _ in ()).throw(AssertionError("triggers")))

    report = restart.restart_auto(SESSION)

    assert report["reason"] == "restarted"
    assert len(world.calls) == 1
