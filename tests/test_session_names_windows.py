"""Windows cannot store two session names as distinct files when they differ only in case,
or when a name's stem is a reserved device name. The launch grammar already rules out both."""

import re
import shutil

import pytest
from conftest import run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from test_migrate_naming_validation import registered_repo as registered_repo

from ai_cli import name_registry, tmux_setup

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

RESERVED_STEMS = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


@pytest.fixture
def on_windows(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: None)
    monkeypatch.setattr(tmux_setup, "tmux_present", lambda: True)


@pytest.mark.parametrize("value", ["CON", "Aux", "Myrepo-tst-1", "myrepo-TST-1"])
def test_given_windows_when_launching_a_case_variant_name_then_refused_before_any_state(
    registered_repo, on_windows, value
):
    repo, settings = registered_repo
    code, out, err = run_cli(["ai", "c", value, "--dry-run"], config=settings)
    assert code != 0, f"accepted a case variant {value!r}: {out}{err}"
    assert "session charset" in err
    assert not (repo / ".worktrees").exists()


@pytest.mark.parametrize("value", ["con", "nul", "com1", "lpt9"])
def test_given_windows_when_launching_with_a_reserved_device_word_then_the_session_stem_is_not_reserved(
    registered_repo, on_windows, value, monkeypatch
):
    monkeypatch.setattr(name_registry, "common_words", lambda *_, **__: frozenset())
    _, settings = registered_repo
    code, out, err = run_cli(["ai", "c", value, "-N", "ada", "--dry-run"], config=settings)
    assert code == 0, f"{out}{err}"
    title = re.search(r"session\s+(\S+)", out).group(1)
    assert title.startswith("myrepo-")
    assert title.split(".", 1)[0] not in RESERVED_STEMS
