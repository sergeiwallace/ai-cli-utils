from __future__ import annotations

import sys
import time
from types import SimpleNamespace

import portalocker
import psutil
import pytest
from conftest import run_cli, snapshot_tree
from name_fleet import HOST, HOST_ALIAS, REPO, STEM, build_fleet, clone, git
from process_ownership import reap, spawn_owned_sleeper

from ai_cli import launch_lock, name_registry, session_registry, session_run_state
from ai_cli.config import get_xdg_state_home
from ai_cli.name_sqlite import SqliteRegistry
from ai_cli.stale_session_reaper import heartbeat_path, write_heartbeat

TOKEN = "cleo"
TITLE = f"{STEM}-{TOKEN}"
CONFIG = {
    "machine": {"host_id": HOST, "host_alias": HOST_ALIAS},
    "session_relaunch": {"on_boot": True, "network_probe": "", "on_boot_by_family": {"antigravity": True}},
}


@pytest.fixture
def session(tmp_path, monkeypatch, request):
    client, engine, *backend = request.param
    fleet = build_fleet(tmp_path, monkeypatch, backend=backend[0] if backend else "sqlite")
    repo = clone(fleet.remote, fleet.projects / REPO)
    worktree = repo / ".worktrees" / TITLE
    git(repo, "worktree", "add", "-qb", "test-session", str(worktree))
    (repo / "pyproject.toml").write_text(f'[tool.ai-cli]\ntask_prefix = "{REPO}"\n', encoding="utf-8")
    (worktree / "notes.txt").write_text("unfinished work\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AI_HOST", HOST)
    monkeypatch.setattr("ai_cli.session_naming.resolve_host_alias", lambda: HOST_ALIAS)
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    monkeypatch.setattr("ai_cli.session_registry._local_session_alive", lambda _name: False)
    monkeypatch.setattr("ai_cli.session_reconcile._process_alive", lambda _record: False)
    name_registry.reserve_hand_chosen(
        fleet.registry,
        TOKEN,
        name_registry.Slot(REPO, REPO, HOST_ALIAS, None, HOST, client),
        add=False,
        via="test",
        added_by="user",
        words=frozenset(),
    )
    name = f"{engine}-{TITLE}"
    recipe = {
        "argv": ["ai", engine, TITLE],
        "command": [client],
        "session_name": name,
        "engine": engine,
        "cwd": str(worktree),
        "owning_host": HOST,
    }
    session_run_state.register(name, recipe=recipe, host=HOST)
    state = get_xdg_state_home()
    assert write_heartbeat(state, name, "old", monotonic_clock=lambda: time.monotonic() - 3600)
    assert write_heartbeat(state, "c-other-session", "old", monotonic_clock=lambda: time.monotonic() - 3600)
    return SimpleNamespace(fleet=fleet, repo=repo, worktree=worktree, name=name, state=state)


def _retire():
    return run_cli(["ai", "retire-identity", TITLE], config=CONFIG)


@pytest.mark.parametrize("session", [("claude-code", "c"), ("codex", "cx"), ("agy", "g")], indirect=True)
def test_given_a_supported_client_when_identity_is_retired_then_its_name_stays_held_and_run_rows_are_gone(session):
    before = session.fleet.rows()[TOKEN]
    tree = snapshot_tree(session.worktree)
    refs = git(session.repo, "for-each-ref")
    worktrees = git(session.repo, "worktree", "list", "--porcelain")
    db_before = name_registry.local_registry_path().stat()

    code, out, err = _retire()

    assert code == 0, out + err
    assert len(out.splitlines()) == 4
    assert out.splitlines()[-1] == f"retired: {TITLE}"
    assert session_registry.load_registry()["sessions"] == []
    assert not heartbeat_path(session.state, session.name, "old").exists()
    assert heartbeat_path(session.state, "c-other-session", "old").is_file()
    assert session.fleet.rows()[TOKEN]["client"] == before["client"]
    assert snapshot_tree(session.worktree) == tree
    assert git(session.repo, "for-each-ref") == refs
    assert git(session.repo, "worktree", "list", "--porcelain") == worktrees
    assert session.name not in run_cli(["ai", "sessions", "relaunch", "-b", "-d"], config=CONFIG)[1]

    state = snapshot_tree(session.state)
    db = name_registry.local_registry_path().stat()
    assert db.st_mtime_ns != db_before.st_mtime_ns
    code, out, err = _retire()
    assert (code, out, err) == (0, f"already retired: {TITLE}\n", "")
    assert snapshot_tree(session.state) == state
    after = name_registry.local_registry_path().stat()
    assert (after.st_ino, after.st_mtime_ns) == (db.st_ino, db.st_mtime_ns)


@pytest.mark.parametrize("session", [("pi", "p"), ("claude-code", "c")], indirect=True)
def test_given_pi_or_a_fresh_heartbeat_when_retired_then_the_identity_is_left_intact(session):
    if session.name.startswith("p-"):
        expected = "pi identity retirement is not supported"
    else:
        assert write_heartbeat(session.state, session.name, "current")
        expected = "may still be running"
    before = session.fleet.rows()
    state = snapshot_tree(session.state)

    code, out, err = _retire()

    assert code == 1, out + err
    assert expected in err
    assert session.fleet.rows() == before
    assert snapshot_tree(session.state) == state


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_a_retired_identity_when_reconciled_and_reused_then_the_reservation_still_wins(session):
    code, out, err = _retire()
    assert code == 0, out + err
    code, out, err = run_cli(["ai", "reconcile-names", "-t", TITLE], config=CONFIG)
    assert code == 0, out + err
    assert f"held: {TOKEN}: retired" in out
    code, out, err = run_cli(["ai", "release-name", TOKEN], config=CONFIG)
    assert code != 0 and "retired" in err, out + err
    code, out, err = run_cli(["ai", "c", "-p", REPO, "--name", TOKEN, "-d"], config=CONFIG)
    assert code == 2 and "held by" in out + err, out + err
    code, out, err = run_cli(["ai", "c", "-p", REPO, "--bare", "-r", TITLE], config=CONFIG)
    assert code == 1 and "is retired and its name stays reserved" in out + err, out + err


@pytest.mark.parametrize("session", [("codex", "cx")], indirect=True)
def test_given_a_live_verified_supervisor_without_a_fresh_heartbeat_when_retired_then_it_stops(session):
    supervisor = spawn_owned_sleeper()
    try:
        session_run_state.begin(
            session.name,
            supervisor={"pid": supervisor.pid, "started_at": psutil.Process(supervisor.pid).create_time()},
        )
        code, out, err = _retire()
        assert code == 0, out + err
        assert supervisor.poll() is not None
        assert session_registry.load_registry()["sessions"] == []
    finally:
        reap(supervisor)


@pytest.mark.skipif(sys.platform == "win32", reason="boot relaunch is supported on macOS and Linux")
@pytest.mark.parametrize("session", [("agy", "g")], indirect=True)
def test_given_cleanup_write_failure_when_reboot_is_previewed_then_relaunch_is_vetoed_and_retry_finishes(
    session, monkeypatch
):
    original = session_registry._write

    def write(path, doc):
        if not doc["sessions"]:
            raise OSError("test registry write failure")
        original(path, doc)

    with monkeypatch.context() as failure:
        failure.setattr(session_registry, "_write", write)
        code, out, err = _retire()
        assert code == 1 and "test registry write failure" in err, out + err
        assert "stop: session stopped" in out and "reserve:" not in out
    code, out, err = run_cli(["ai", "sessions", "relaunch", "-b", "-d"], config=CONFIG)
    assert code == 0 and session.name in out and "policy never forbids boot relaunch" in out, out + err
    code, out, err = _retire()
    assert code == 0 and out.splitlines()[-1] == f"retired: {TITLE}", out + err


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_a_failed_final_name_write_when_retried_then_the_existing_hold_protects_the_title(session, monkeypatch):
    original = SqliteRegistry.connect

    def connect(registry):
        connection = original(registry)
        connection.execute(
            """
            create temp trigger block_retirement before update on holds
            when new.source = 'retired'
            begin
                select raise(abort, 'test final name write failure');
            end
            """
        )
        return connection

    with monkeypatch.context() as failure:
        failure.setattr(SqliteRegistry, "connect", connect)
        code, out, err = _retire()
        assert code == 1 and "test final name write failure" in err, out + err
    assert session_registry.load_registry()["sessions"] == []
    assert not heartbeat_path(session.state, session.name, "old").exists()
    code, out, err = run_cli(["ai", "c", "-p", REPO, "--bare", "-r", TITLE], config=CONFIG)
    assert code == 1 and "is retiring and its name stays reserved" in out + err, out + err
    code, out, err = _retire()
    assert code == 0 and out.splitlines()[-1] == f"retired: {TITLE}", out + err


@pytest.mark.parametrize("session", [("codex", "cx", "git"), ("codex", "cx", "dolt")], indirect=True)
def test_given_a_shared_name_registry_when_retired_twice_then_the_second_run_publishes_nothing(session):
    code, out, err = _retire()
    assert code == 0 and out.splitlines()[-1] == f"retired: {TITLE}", out + err
    row = session.fleet.rows()[TOKEN]
    assert (row["source"], row["client"]) == ("retired", "codex")
    tip = session.fleet.tip()
    assert _retire() == (0, f"already retired: {TITLE}\n", "")
    assert session.fleet.tip() == tip


def _unretire(*flags, config=CONFIG):
    return run_cli(["ai", "unretire-identity", TITLE, *flags], config=config)


@pytest.mark.parametrize(
    "session",
    [("claude-code", "c"), ("claude-code", "c", "git"), ("claude-code", "c", "dolt")],
    indirect=True,
)
def test_given_a_retired_identity_when_restored_then_only_the_hold_changes(session, monkeypatch):
    before = session.fleet.rows()[TOKEN]
    if session.fleet.backend != "sqlite":
        before = {**before, "source": "picked"}
        session.fleet.registry.transact(
            lambda _: name_registry.Change({name_registry.row_path(TOKEN): name_registry.checked_row(before)}, "pick")
        )
    code, out, err = _retire()
    assert code == 0, out + err
    if session.fleet.backend == "git":
        name_registry.reassign_name(
            session.fleet.registry, TOKEN, "box-two", "host replacement", known_hosts=frozenset({"box-two"})
        )
        before = {**before, "machine": "box-two"}
        monkeypatch.setattr("ai_cli.session_naming.host_id", lambda: "box-two")
    state_before = session_registry.load_registry()
    worktree_before = snapshot_tree(session.worktree)

    code, out, err = _unretire()

    assert code == 0, out + err
    assert f"restored: {TITLE}" in out and f"ai c {TITLE}" in out and "re-enables relaunch" in out
    assert session.fleet.rows()[TOKEN] == before
    assert session_registry.load_registry() == state_before
    assert snapshot_tree(session.worktree) == worktree_before
    tip = session.fleet.tip()
    code, out, err = _unretire()
    assert code == 0 and out == f"[sessions] restore: not retired: {TITLE}\n", out + err
    assert session.fleet.tip() == tip


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_an_active_identity_when_restored_then_it_is_a_noop(session):
    before = session.fleet.rows()
    state_before = snapshot_tree(session.state)
    path = name_registry.local_registry_path()
    stat_before = path.stat()

    assert _unretire() == (0, f"[sessions] restore: not retired: {TITLE}\n", "")
    assert _unretire() == (0, f"[sessions] restore: not retired: {TITLE}\n", "")
    stat_after = path.stat()
    assert (stat_after.st_ino, stat_after.st_mtime_ns) == (stat_before.st_ino, stat_before.st_mtime_ns)
    assert session.fleet.rows() == before
    assert snapshot_tree(session.state) == state_before


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_a_retired_identity_when_restored_elsewhere_then_it_is_refused(session, monkeypatch):
    code, out, err = _retire()
    assert code == 0, out + err
    monkeypatch.setattr("ai_cli.session_naming.host_id", lambda: "box-two")

    code, out, err = _unretire(config={**CONFIG, "machine": {"host_id": "box-two", "host_alias": "other"}})

    assert code == 1 and f"owning host ({HOST})" in err, out + err
    assert session.fleet.rows()[TOKEN]["source"] == name_registry.RETIRED


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
@pytest.mark.parametrize("live", ["heartbeat", "process"])
def test_given_a_retired_identity_with_live_activity_when_restored_then_it_is_refused(session, monkeypatch, live):
    code, out, err = _retire()
    assert code == 0, out + err
    if live == "heartbeat":
        assert write_heartbeat(session.state, session.name, "current")
    else:
        monkeypatch.setattr("ai_cli.session._tmux_session_names", lambda: [session.name])

    code, out, err = _unretire()

    assert code == 1 and ("may still be running" if live == "heartbeat" else "still running") in err, out + err
    assert session.fleet.rows()[TOKEN]["source"] == name_registry.RETIRED


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_a_retired_identity_without_a_run_state_record_when_restored_then_it_is_restored(session):
    code, out, err = _retire()
    assert code == 0, out + err
    session_registry._mutate(lambda doc: doc.update(sessions=[]) or True, timeout=2)

    code, out, err = _unretire()

    assert code == 0 and f"restored: {TITLE}" in out, out + err
    assert session.fleet.rows()[TOKEN]["source"] != name_registry.RETIRED


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_a_launch_lock_when_restoration_is_attempted_then_the_hold_stays_retired(session):
    code, out, err = _retire()
    assert code == 0, out + err
    config = {**CONFIG, "session": {"launch_lock_timeout_seconds": 0.1}}

    with portalocker.Lock(launch_lock.lock_path(session.name), mode="a", timeout=0):
        code, out, err = _unretire(config=config)

    assert code == 1 and f"another launch of {session.name}" in err, out + err
    assert session.fleet.rows()[TOKEN]["source"] == name_registry.RETIRED


@pytest.mark.parametrize(
    "session",
    [("claude-code", "c"), ("claude-code", "c", "git"), ("claude-code", "c", "dolt")],
    indirect=True,
)
def test_given_a_retired_identity_when_restoration_is_previewed_then_nothing_is_written(session):
    code, out, err = _retire()
    assert code == 0, out + err
    registry_before = session.fleet.tip()
    state_before = snapshot_tree(session.state)
    data_home = name_registry.local_registry_path().parent
    data_before = snapshot_tree(data_home)
    checkout_before = snapshot_tree(session.fleet.repo / ".git")

    code, out, err = _unretire("--dry-run")

    assert code == 0 and f"would restore: {TITLE}" in out and "held" in out, out + err
    assert session.fleet.tip() == registry_before
    assert snapshot_tree(session.state) == state_before
    assert snapshot_tree(data_home) == data_before
    assert snapshot_tree(session.fleet.repo / ".git") == checkout_before
    assert session.fleet.rows()[TOKEN]["source"] == name_registry.RETIRED


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_an_interrupted_retirement_when_restored_then_a_named_launch_can_continue(session, monkeypatch):
    before = session.fleet.rows()[TOKEN]
    name_registry.mark_identity_retirement(session.fleet.registry, TOKEN, before, name_registry.RETIRING)
    launch = ["ai", "c", "-p", REPO, "--bare", "-r", TITLE]
    code, out, err = run_cli(launch, config=CONFIG)
    assert code == 1 and "is retiring and its name stays reserved" in out + err, out + err

    code, out, err = _unretire()
    assert code == 0 and f"restored: {TITLE}" in out, out + err

    def handoff(*args, **kwargs):
        assert f"c-{TITLE}" in args
        raise SystemExit(0)

    monkeypatch.setattr("ai_cli.session_launch.terminal._bare_agent_handoff", handoff)
    code, out, err = run_cli(launch, config=CONFIG)
    assert code == 0, out + err


@pytest.mark.parametrize("session", [("claude-code", "c")], indirect=True)
def test_given_retirement_failed_to_drop_run_state_when_restored_then_the_existing_policy_is_reported(
    session, monkeypatch
):
    write = session_registry._write

    def refuse_drop(path, doc):
        if not doc["sessions"]:
            raise OSError("test registry write failure")
        write(path, doc)

    with monkeypatch.context() as failure:
        failure.setattr(session_registry, "_write", refuse_drop)
        code, out, err = _retire()
        assert code == 1 and "test registry write failure" in err, out + err
    state = session_registry.load_registry()
    assert state["sessions"][0]["relaunch"] == "never"
    assert session.fleet.rows()[TOKEN]["source"] == name_registry.RETIRING

    code, out, err = _unretire()

    assert code == 0 and f"ai c {TITLE}" in out, out + err
    assert f"ai sessions policy {session.name} auto" in out
    assert session_registry.load_registry() == state
    assert session.fleet.rows()[TOKEN]["source"] == "custom"


def test_given_the_cli_when_help_is_requested_then_unretire_identity_is_listed():
    code, out, err = run_cli(["ai", "-h"])
    assert code == 0 and "unretire-identity" in out, out + err
    code, out, err = run_cli(["ai", "unretire-identity", "--help"])
    assert code == 0 and "-d, --dry-run" in out, out + err
