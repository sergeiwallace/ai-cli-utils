"""Finish archives superseded launcher files and preserves unproven collisions."""

from __future__ import annotations

import json
import os
import shlex

import pytest
import test_session_migrate_on_launch
from test_session_migrate import NEW, OLD, _finish

from ai_cli.session_script import get_engine_script

slot = test_session_migrate_on_launch.slot
migrated = test_session_migrate_on_launch.migrated
_launch = test_session_migrate_on_launch._launch


def _snapshot(path):
    return path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns


@pytest.fixture
def collision(migrated):
    state = migrated["state"]
    repo = migrated["repo"]
    old_meta = state / f"session-meta-c-{OLD}.json"
    old_script = state / "sessions" / f"c-{OLD}.sh"
    new_meta = state / f"session-meta-c-{NEW}.json"
    new_script = state / "sessions" / f"c-{NEW}.sh"
    old_meta.write_text(
        json.dumps(
            {
                **json.loads(new_meta.read_bytes()),
                "ai_name": OLD,
                "session": f"c-{OLD}",
                "worktree_dir": str(repo / ".worktrees" / OLD),
            }
        ),
        encoding="utf-8",
    )
    old_script.write_text(f"ai_name={OLD}\n", encoding="utf-8")
    for path in (old_meta, old_script):
        os.utime(path, (1_700_000_000, 1_700_000_000))

    script = get_engine_script(
        "c",
        NEW,
        f"c-{NEW}",
        "c-myrepo-",
        "myrepo",
        worktree_dir=str(repo / ".worktrees" / NEW),
        project_name="myrepo",
        launch_log_path=str(state / "launch.log"),
    )
    metadata_line = next(
        line
        for line in script.splitlines()
        if line.strip().startswith("printf '%s' ")
        and line.endswith('> "$_ai_state_dir/session-meta-$tmux_session.json"')
    )
    new_script.write_text(script, encoding="utf-8")
    new_meta.write_text(shlex.split(metadata_line)[2], encoding="utf-8")
    return migrated, (old_meta, old_script), (new_meta, new_script)


@pytest.mark.parametrize("entry", ["finish", "launch"])
def test_given_new_launched_first_when_migration_finishes_then_stale_state_is_archived(collision, entry):
    migrated, sources, destinations = collision
    before = {path: _snapshot(path) for path in (*sources, *destinations)}
    state, repo = migrated["state"], migrated["repo"]
    archive = state / "session-migration-archive"
    live = [f"c-{NEW}"] if entry == "finish" else []

    code, out, err = _finish(repo, "--dry-run", tmux=live)
    assert code == 0, out + err
    assert out.count("archive OLD, keep NEW") == 2
    assert all(_snapshot(path) == saved for path, saved in before.items())
    assert not archive.exists()

    if entry == "finish":
        code, out, err = _finish(repo, "-y", tmux=live)
        assert code == 0, out + err
        assert out.count("archived OLD, NEW kept") == 2
    else:
        code, out, err, launched = _launch(migrated)
        assert code == 0 and len(launched) == 1, out + err
    rows = test_session_migrate_on_launch._ledger(migrated)
    archived = {item["source"]: item for row in rows for item in row.get("archived", [])}
    for source, destination in zip(sources, destinations, strict=True):
        assert not source.exists()
        assert _snapshot(destination) == before[destination]
        item = archived[str(source)]
        assert item["kept"] == str(destination)
        saved = state.joinpath(item["archive"])
        assert saved.is_relative_to(archive)
        assert saved.read_bytes() == before[source][0]
    assert rows[-1]["verified"] is True

    assert _finish(repo, "-y", tmux=live)[0] == 0
    assert all(_snapshot(path) == before[path] for path in destinations)
    assert test_session_migrate_on_launch._ledger(migrated) == rows


@pytest.mark.parametrize("unproven", ["metadata", "wrapper"])
def test_given_an_unproven_destination_when_finished_then_the_collision_names_both_paths(collision, unproven):
    migrated, sources, destinations = collision
    index = 0 if unproven == "metadata" else 1
    if unproven == "metadata":
        meta = json.loads(destinations[index].read_bytes())
        meta["worktree_dir"] = str(migrated["repo"])
        destinations[index].write_text(json.dumps(meta), encoding="utf-8")
    else:
        with destinations[index].open("a", encoding="utf-8") as file:
            file.write("\ninvalid artifact\n")
    before = {path: _snapshot(path) for path in (*sources, *destinations)}

    code, out, err = _finish(migrated["repo"], "-y", tmux=[f"c-{NEW}"])

    assert code == 1, out + err
    assert any(str(sources[index]) in line and str(destinations[index]) in line for line in (out + err).splitlines())
    assert all(_snapshot(path) == saved for path, saved in before.items())
