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


def _launcher_wrapper(state, worktree):
    return get_engine_script(
        "c",
        NEW,
        f"c-{NEW}",
        "c-myrepo-",
        "myrepo",
        worktree_dir=str(worktree),
        project_name="myrepo",
        launch_log_path=str(state / "launch.log"),
    )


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

    script = _launcher_wrapper(state, repo / ".worktrees" / NEW)
    metadata_line = next(
        line
        for line in script.splitlines()
        if line.strip().startswith("printf '%s' ")
        and line.endswith('> "$_ai_state_dir/session-meta-$tmux_session.json"')
    )
    new_meta.write_text(shlex.split(metadata_line)[2], encoding="utf-8")
    new_script.write_text(script, encoding="utf-8")
    os.utime(new_script, ns=(new_meta.stat().st_mtime_ns,) * 2)
    return migrated, (old_meta, old_script), (new_meta, new_script)


@pytest.mark.parametrize(("entry", "older_template"), [("finish", False), ("launch", False), ("finish", True)])
def test_given_new_launched_first_when_migration_finishes_then_stale_state_is_archived(
    collision, entry, older_template
):
    migrated, sources, destinations = collision
    if older_template:
        wrapper = destinations[1]
        script = wrapper.read_text(encoding="utf-8")
        assert "python3 -c " in script
        wrapper.write_text(script.replace("python3 -c ", "/usr/bin/python3 -c ", 1), encoding="utf-8")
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


@pytest.mark.parametrize("unproven", ["metadata", "wrapper", "newer-source"])
def test_given_an_unproven_destination_when_finished_then_the_collision_names_both_paths(collision, unproven):
    migrated, sources, destinations = collision
    index = 0 if unproven == "metadata" else 1
    if unproven == "metadata":
        meta = json.loads(destinations[index].read_bytes())
        meta["worktree_dir"] = str(migrated["repo"])
        destinations[index].write_text(json.dumps(meta), encoding="utf-8")
    elif unproven == "wrapper":
        wrapper = destinations[index]
        script = wrapper.read_text(encoding="utf-8")
        worktree = json.loads(destinations[0].read_bytes())["worktree_dir"]
        expected = f'"worktree_dir": {json.dumps(worktree)}'
        embedded = [line for line in script.splitlines() if "--launch-metadata " in line]
        assert embedded and all(expected in line for line in embedded)
        lines = [
            line.replace(expected, f'"worktree_dir": {json.dumps(str(migrated["repo"]))}')
            if "--launch-metadata " in line
            else line
            for line in script.splitlines(keepends=True)
        ]
        wrapper.write_text("".join(lines), encoding="utf-8")
    else:
        for source in sources:
            os.utime(source, ns=(destinations[0].stat().st_mtime_ns,) * 2)
    before = {path: _snapshot(path) for path in (*sources, *destinations)}

    code, out, err = _finish(migrated["repo"], "-y", tmux=[f"c-{NEW}"])

    assert code == 1, out + err
    assert any(str(sources[index]) in line and str(destinations[index]) in line for line in (out + err).splitlines())
    assert all(_snapshot(path) == saved for path, saved in before.items())


@pytest.fixture(params=["matching", "different worktree"])
def wrapper_only(migrated, tmp_path, request):
    state, repo = migrated["state"], migrated["repo"]
    destination_meta = state / f"session-meta-c-{NEW}.json"
    destination_meta.rename(tmp_path / destination_meta.name)
    source = state / "sessions" / f"c-{OLD}.sh"
    destination = state / "sessions" / f"c-{NEW}.sh"
    matches = request.param == "matching"
    worktree = repo / (".worktrees" if matches else "other-worktrees") / NEW
    source.write_text(f"ai_name={OLD}\n", encoding="utf-8")
    os.utime(source, (1_700_000_000, 1_700_000_000))
    destination.write_text(_launcher_wrapper(state, worktree), encoding="utf-8")
    return migrated, source, destination, destination_meta, matches


def test_given_a_wrapper_only_collision_when_finished_then_only_an_attested_wrapper_is_kept(wrapper_only):
    migrated, source, destination, destination_meta, matches = wrapper_only
    state, repo = migrated["state"], migrated["repo"]
    old_before, new_before = _snapshot(source), _snapshot(destination)

    code, out, err = _finish(repo, "-y")

    assert _snapshot(destination) == new_before
    assert not destination_meta.exists()
    rows = test_session_migrate_on_launch._ledger(migrated)
    archived = [item for row in rows for item in row.get("archived", []) if item["source"] == str(source)]
    if matches:
        assert code == 0, out + err
        assert not source.exists()
        (item,) = archived
        assert item["kept"] == str(destination)
        saved = state / item["archive"]
        assert saved.is_relative_to(state / "session-migration-archive")
        assert saved.read_bytes() == old_before[0]
        assert rows[-1]["verified"] is True
    else:
        assert code == 1, out + err
        assert any(str(source) in line and str(destination) in line for line in (out + err).splitlines())
        assert _snapshot(source) == old_before
        assert not archived
