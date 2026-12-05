"""Host-wide pacing for acting health recycles (AI-CLI-4jh5j)."""

from __future__ import annotations

import threading

import pytest

from ai_cli import health_pacing

NOW = 1_000_000.0
HEALTH = {"max_concurrent": 1, "min_gap_seconds": 900, "max_per_hour": 2}


def test_given_an_empty_ledger_when_reserved_then_the_recycle_is_admitted_and_recorded(tmp_path):
    assert health_pacing.reserve(tmp_path, "a", HEALTH, NOW) is None

    assert (tmp_path / "health-host.json").exists()


def test_given_one_in_flight_when_another_reserves_then_it_is_refused_as_concurrent(tmp_path):
    health_pacing.reserve(tmp_path, "a", HEALTH, NOW)

    assert health_pacing.reserve(tmp_path, "b", HEALTH, NOW + 5) == "stagger-concurrent"


def test_given_a_finished_recycle_when_another_follows_too_soon_then_the_gap_refuses(tmp_path):
    health_pacing.reserve(tmp_path, "a", HEALTH, NOW)
    health_pacing.release(tmp_path, "a", NOW, acted=True)

    assert health_pacing.reserve(tmp_path, "b", HEALTH, NOW + 899) == "stagger-gap"
    assert health_pacing.reserve(tmp_path, "b", HEALTH, NOW + 900) is None


def test_given_the_hourly_budget_spent_when_another_reserves_then_it_is_rate_limited(tmp_path):
    health = {**HEALTH, "min_gap_seconds": 0}
    for index, session in enumerate(("a", "b")):
        at = NOW + index
        assert health_pacing.reserve(tmp_path, session, health, at) is None
        health_pacing.release(tmp_path, session, at, acted=True)

    assert health_pacing.reserve(tmp_path, "c", health, NOW + 10) == "rate-limit"
    assert health_pacing.reserve(tmp_path, "c", health, NOW + 3601) is None


def test_given_a_refused_recycle_when_released_unacted_then_it_spends_no_budget(tmp_path):
    health_pacing.reserve(tmp_path, "a", HEALTH, NOW)
    health_pacing.release(tmp_path, "a", NOW, acted=False)

    assert health_pacing.reserve(tmp_path, "b", HEALTH, NOW + 1) is None


def test_given_a_dead_evaluator_when_its_entry_goes_stale_then_it_stops_blocking(tmp_path):
    health_pacing.reserve(tmp_path, "a", HEALTH, NOW)

    assert health_pacing.reserve(tmp_path, "b", HEALTH, NOW + health_pacing.STALE_IN_FLIGHT_SECONDS) is None


@pytest.mark.parametrize("content", ["not json", '{"actions": 3}', '{"actions": [{"session": "a"}]}', "[]"])
def test_given_a_corrupt_ledger_when_reserved_then_it_fails_closed(tmp_path, content):
    (tmp_path / "health-host.json").write_text(content)

    assert health_pacing.reserve(tmp_path, "a", HEALTH, NOW) == "stagger-unavailable"


def test_given_an_unwritable_root_when_reserved_then_it_fails_closed(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")

    assert health_pacing.reserve(blocker / "sub", "a", HEALTH, NOW) == "stagger-unavailable"


def test_given_concurrent_reservers_when_they_race_then_exactly_the_cap_is_admitted(tmp_path):
    health = {"max_concurrent": 3, "min_gap_seconds": 0, "max_per_hour": 100}
    results: list[str | None] = []
    guard = threading.Lock()
    barrier = threading.Barrier(10)

    def worker(index: int) -> None:
        barrier.wait()
        outcome = health_pacing.reserve(tmp_path, f"s{index}", health, NOW)
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results.count(None) == 3
    assert results.count("stagger-concurrent") == 7
