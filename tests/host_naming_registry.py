"""Keep session-name registry discovery off the host's sibling repositories.

``name_registry.discover()`` reads ``config/session-names.toml`` from every repository under
the projects roots, and the autouse ``projects_dir`` fixture makes the checkout's parent one
of them. For a main-tree checkout that parent is the real projects directory, so a sibling's
git-backend policy turns a launch test's registry into a ``GitRegistry`` whose git calls run
through the test's own subprocess stub. A linked worktree's parent holds only worktrees of
this repo, and CI has no siblings, so the same tests pass there.

A module whose tests reach discovery imports ``refuse_the_hosts_naming_registry`` and names it
in ``pytestmark = pytest.mark.usefixtures(...)``. Repositories a test plants under its own temp
tree still count.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import _test_temp_roots


def naming_repo_is_the_hosts(repo: Path) -> bool:
    """Whether a repository registry discovery would read lives outside this run's temp tree."""
    resolved = os.path.normcase(os.path.realpath(repo))
    return not any(resolved == root or resolved.startswith(root + os.sep) for root in _test_temp_roots())


@pytest.fixture
def refuse_the_hosts_naming_registry(monkeypatch):
    """Drop every repository outside this run's temp tree from registry discovery."""
    import ai_cli.name_registry as _name_registry_module

    real = _name_registry_module._sibling_repos

    def hermetic():
        return [repo for repo in real() if not naming_repo_is_the_hosts(repo)]

    monkeypatch.setattr(_name_registry_module, "_sibling_repos", hermetic)
