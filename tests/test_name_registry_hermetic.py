"""The suite cannot depend on a session-name registry policy the host happens to have.

The autouse ``projects_dir`` fixture points at the checkout's parent. For a main-tree
checkout at ``~/projects/<repo>`` that parent is the operator's real projects directory,
so registry discovery found a sibling repository's ``config/session-names.toml`` and
launch tests talked to that repository's git registry through their own subprocess stub.
A linked worktree's parent is a worktree container holding only checkouts of this repo,
so the same tests passed there and in CI.
"""

from __future__ import annotations

import conftest
import pytest

from ai_cli import name_registry
from ai_cli.name_registry import POLICY_MARKER, GitRegistry
from ai_cli.name_sqlite import SqliteRegistry


@pytest.fixture
def projects_dir_with_a_git_policy(tmp_path, monkeypatch):
    policy = tmp_path / "myhub" / POLICY_MARKER
    policy.parent.mkdir(parents=True)
    policy.write_text('registry_backend = "git"\nregistry_ref = "refs/heads/session-names"\n', encoding="utf-8")
    monkeypatch.delenv("PROJECTS_DIR", raising=False)
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: tmp_path)
    return tmp_path


def test_given_the_hosts_policy_beside_the_checkout_when_registry_discovered_then_local_registry_is_used(
    projects_dir_with_a_git_policy, monkeypatch
):
    monkeypatch.setattr(conftest, "naming_repo_is_the_hosts", lambda _repo: True)

    assert isinstance(name_registry.discover().registry, SqliteRegistry)


def test_given_a_policy_planted_in_the_test_temp_tree_when_registry_discovered_then_it_is_used(
    projects_dir_with_a_git_policy,
):
    registry = name_registry.discover().registry

    assert isinstance(registry, GitRegistry)
    assert registry.repo == projects_dir_with_a_git_policy / "myhub"
