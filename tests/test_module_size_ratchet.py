"""Hold each ratcheted module at or under its line ceiling, and keep each ceiling tight."""

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "module-size.toml"


def _ratchet() -> tuple[dict[str, int], int]:
    data = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    return data["ceilings"], data["ratchet"]["slack"]


def _lines(path: str) -> int:
    return len((ROOT / path).read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize("path", sorted(_ratchet()[0]))
def test_given_a_ratcheted_module_when_counted_then_it_is_at_or_under_its_ceiling(path):
    ceiling = _ratchet()[0][path]
    lines = _lines(path)
    assert lines <= ceiling, (
        f"{path} has {lines} lines, over its ceiling of {ceiling} in config/module-size.toml. "
        "Put new code in a module of its own, or move code out of this one, instead of raising the "
        "ceiling (docs/plans/main-py-refactor-plan.md, Phase 3)."
    )


@pytest.mark.parametrize("path", sorted(_ratchet()[0]))
def test_given_a_ratcheted_module_when_it_shrinks_past_the_slack_then_its_ceiling_must_come_down(path):
    ceilings, slack = _ratchet()
    lines = _lines(path)
    assert ceilings[path] - lines <= slack, (
        f"{path} has {lines} lines, more than {slack} under its ceiling of {ceilings[path]}. "
        f"Lower its ceiling in config/module-size.toml to {lines} in this change."
    )
