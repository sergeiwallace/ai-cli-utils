"""Exercise the local session evidence and retirement through the CLI."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import snapshot_tree
from test_session_registry import state_home as state_home
from test_sessions_list_table import _git, _record
from test_sessions_list_table import host as host

from ai_cli import name_registry, session_registry
from ai_cli.canonical_worktrees import register_canonical_worktree
from ai_cli.cc_migrate import cc_project_dir
from ai_cli.iterm2 import _PERSISTENCE_DEFAULTS
from ai_cli.main import _cli_group
from ai_cli.stale_session_reaper import write_heartbeat


@pytest.fixture
def inventory(host, tmp_path, monkeypatch):
    _, write = host
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = tmp_path / "myproject"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "-c", "user.name=Example", "-c", "user.email=user@example.com", "commit", "--allow-empty", "-m", "init")
    _git(repo, "branch", "probe-myproject-2")
    cwd = repo / ".worktrees/myproject-1"
    _git(repo, "worktree", "add", "-b", "wt-myproject-1", str(cwd))
    gone = repo / ".worktrees/myproject-3"
    register_canonical_worktree(cwd, engine="c", session_name="c-myproject-1")
    register_canonical_worktree(gone, engine="c", session_name="c-myproject-3")

    def record(name, **fields):
        return {**_record(name, "exited"), **fields}

    write(
        record("c-myproject-1", cwd=str(cwd)),
        record("c-myproject-2", probe=True, cwd=str(repo / ".worktrees/myproject-2")),
        record("c-myproject-3", cwd=str(gone)),
        record("c-myproject-4"),
        record("c-r-myproject-4"),
        record("myproject-5", family="codex", cwd=str(cwd)),
        record("c-test-myproject-6"),
        record("c-myproject-7", cwd=str(repo / ".worktrees/myproject-7")),
        record("myproject-8"),
        record("c-myproject-9", owning_host="host-b"),
        record("c-test-myproject-10"),
        record("c-myproject-11", cwd=str(repo / ".worktrees/myproject-11")),
    )
    assert write_heartbeat(session_registry.registry_path().parent, "c-test-myproject-10", "fresh")
    catalog = name_registry.discover().registry
    writes = {}
    for token, number, source in (("example", 11, name_registry.RETIRED), ("sample", 12, "manual")):
        title = f"myproject-{number}"
        row = name_registry.session_row(
            name=token,
            title=title,
            repo="myproject",
            repo_alias="project",
            host_alias="host",
            machine="host-a",
            client="claude-code",
            label=None,
            source=source,
            tier=None,
            worktree=f".worktrees/{title}",
        )
        writes[name_registry.row_path(token)] = name_registry.checked_row(row)
    catalog.transact(lambda _: name_registry.Change(writes, "Seed test identities"))
    project = cc_project_dir(repo / ".worktrees/myproject-7", Path.home() / ".claude")
    project.mkdir(parents=True)
    (project / "session.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        session_registry,
        "local_tmux_inventory",
        lambda: ({"c-r-myproject-4", "c-test-myproject-6"}, True),
    )
    monkeypatch.setattr("ai_cli.session_reconcile._process_alive", lambda _: False)
    monkeypatch.setattr("ai_cli.session_naming._projects_roots", lambda *args: [tmp_path])
    return repo


def _rows(output, header):
    lines = output.splitlines()
    at = next(i for i, line in enumerate(lines) if header in line.split())
    keys = lines[at].split()
    starts = [lines[at].index(key) for key in keys]
    bounds = list(zip(starts, [*starts[1:], None], strict=True))
    return {
        row["SESSION"]: row
        for line in lines[at + 2 :]
        if line[: starts[0] + 1].strip()
        for row in [dict(zip(keys, [line[a:b].strip() for a, b in bounds], strict=True))]
    }


def invoke(*args):
    result = CliRunner().invoke(_cli_group, ["sessions", *args], terminal_width=180, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize("flags", [(), ("-d",)])
def test_given_local_sources_when_prune_previews_then_proof_is_reported_without_writes(inventory, flags):
    state = session_registry.registry_path().parent
    before = [snapshot_tree(path) for path in (state, inventory, Path.home() / ".claude")]
    report = invoke("prune", *flags)
    rows = _rows(report, "CLASS")
    assert rows["c-myproject-1"]["CLASS"] == "LIVE"
    assert rows["c-myproject-1"]["CHECKOUT"] == "present"
    assert rows["c-myproject-2"]["CLASS"] == "PROBE/TEST"
    assert rows["c-myproject-3"]["CLASS"] == "GONE"
    assert rows["c-myproject-4"]["CLASS"] == "CANONICAL-DUPLICATE"
    assert rows["c-test-myproject-6"]["CLASS"] == "LIVE"
    assert rows["c-myproject-7"]["TRANSCRIPT"] == "present"
    assert rows["c-test-myproject-10"]["HEARTBEAT"] == "fresh"
    assert rows["c-myproject-11"]["CLASS"] == "HELD"
    assert rows["c-myproject-12"]["IDENTITY"] == "registered"
    assert rows["myproject-5"]["CLIENT"] == "codex"
    assert rows["myproject-8"]["CLIENT"] == "unknown"
    assert "c-myproject-9" not in rows
    assert [snapshot_tree(path) for path in (state, inventory, Path.home() / ".claude")] == before


def test_given_prunable_records_when_applied_then_anchored_rows_leave_and_live_rows_survive(inventory):
    invoke("prune", "-a")
    rows = {row["name"] for row in session_registry.load_registry()["sessions"]}
    assert {"c-myproject-2", "c-myproject-3"}.isdisjoint(rows)
    assert {"c-test-myproject-10", "c-myproject-11"} <= rows
    catalog = name_registry.discover().registry.inspect()
    assert catalog.retirement_for("myproject-11") == name_registry.RETIRED
    assert catalog.retirement_for("myproject-12") == name_registry.RETIRED
    assert "c-myproject-12" not in invoke("list", "-S", "host")
    archived = session_registry.load_registry()["retired_sessions"]
    assert {row["name"] for row in archived} == {"c-myproject-2", "c-myproject-3"}
    assert {"c-myproject-1", "c-myproject-4", "c-r-myproject-4", "c-test-myproject-6", "c-myproject-9"} <= rows
    assert _git(inventory, "rev-parse", "refs/preserved/retire-session/probe-myproject-2") == _git(
        inventory, "rev-parse", "probe-myproject-2"
    )
    ledger = session_registry.registry_path().parent / "session-retirements.jsonl"
    assert {json.loads(line)["name"] for line in ledger.read_text().splitlines()} == {
        "c-myproject-2",
        "c-myproject-3",
        "c-myproject-12",
    }
    state_before = snapshot_tree(ledger.parent)
    invoke("prune", "-a")
    assert snapshot_tree(ledger.parent) == state_before


def test_given_gone_checkout_and_recorded_family_when_listed_then_both_are_reported(inventory):
    listing = invoke("list", "-S", "host", "-g", "none", "-C", "name,client,status,cause")
    rows = _rows(listing, "CAUSE")
    assert rows["c-myproject-3"]["CAUSE"] == "no local session evidence"
    assert rows["c-myproject-3"]["STATUS"] == "stale"
    assert rows["myproject-5"]["CLIENT"] == "Codex"


def test_given_tmux_absence_is_unprovable_when_applied_then_no_candidate_is_removed(inventory, monkeypatch):
    monkeypatch.setattr(session_registry, "local_tmux_inventory", lambda: (set(), False))
    before = snapshot_tree(session_registry.registry_path().parent)
    report = invoke("prune", "--apply")
    assert _rows(report, "CLASS")["c-myproject-2"]["CLASS"] == "UNVERIFIED"
    assert "Archived " not in report
    assert snapshot_tree(session_registry.registry_path().parent) == before


def test_given_conflicting_options_when_prune_runs_then_it_refuses_without_writing(inventory):
    state = session_registry.registry_path().parent
    before = snapshot_tree(state)
    result = CliRunner().invoke(_cli_group, ["sessions", "prune", "--dry-run", "--apply"])
    assert result.exit_code == 2
    assert "mutually exclusive" in result.output
    assert snapshot_tree(state) == before


def test_given_a_transcript_when_it_is_moved_then_list_marks_the_row_gone(inventory, tmp_path):
    args = ("list", "-S", "host", "-g", "none", "-C", "name,cause")
    assert _rows(invoke(*args), "CAUSE")["c-myproject-7"]["CAUSE"] == "manual_exit"
    project = cc_project_dir(inventory / ".worktrees/myproject-7", Path.home() / ".claude")
    (project / "session.jsonl").rename(tmp_path / "saved-transcript.jsonl")
    assert _rows(invoke(*args), "CAUSE")["c-myproject-7"]["CAUSE"] == "no local session evidence"


def test_given_a_launch_name_with_no_engine_prefix_when_recorded_then_list_displays_the_launch_client(inventory):
    name = "myproject-14"
    session_registry.record_launch(
        kind="local",
        name=name,
        relaunch_argv=["ai", "p", name],
        cwd=str(inventory),
        remote=None,
        tty="",
        iterm_session_id=None,
        launcher_pid=0,
        config=_PERSISTENCE_DEFAULTS,
    )
    listing = invoke("list", "-S", "host", "-g", "none", "-C", "name,client")
    assert _rows(listing, "CLIENT")[name]["CLIENT"] == "Pi"
