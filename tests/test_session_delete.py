"""``ai delete-session NAME`` removes every artifact of one session and frees its name.

Every test drives the real command against a projects directory holding a repository
with an ``origin`` remote, a session home ``.worktrees/<title>`` on branch ``wt-<title>``
contained in ``origin/main``, its Claude Code transcript, and its row in the shared
name registry. tmux is a fake: a list of live session names and a recorder of the
exact kill commands sent.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

import psutil
import pytest
from click.testing import CliRunner
from name_fleet import OTHER_HOST, REPO, git
from process_ownership import reap, spawn_owned_sleeper
from session_delete_world import BRANCH, TITLE, TMUX_KEY, TOKEN, world

from ai_cli import name_registry as reg
from ai_cli import session_registry as run_registry
from ai_cli import session_run_state as state
from ai_cli.main import _cli_group

ANCHORS = "refs/preserved/retire-session"
__all__ = ["world"]


def _ref(repo: Path, ref: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref], capture_output=True, text=True, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _run_state_host() -> str:
    return (
        state.config.load_config(read_only=True).get("machine", {}).get("host_id")
        or run_registry.load_registry()["machine"]
    )


def _register_run(world, supervisor: subprocess.Popen, *, stale_identity: bool = False) -> str:
    """A run-state row for the session, its supervisor bound to ``supervisor``."""
    state.register(TMUX_KEY, recipe={"argv": ["ai", "c"], "cwd": str(world["wt"])}, host=_run_state_host())
    generation = state.begin(TMUX_KEY)
    assert state.mark_running(TMUX_KEY, generation=generation)
    started = psutil.Process(supervisor.pid).create_time()

    def bind(doc):
        doc["sessions"][0]["supervisor_identity"] = {
            "pid": supervisor.pid,
            "started_at": started,
            "generation": "earlier-run" if stale_identity else generation,
        }
        return True

    run_registry._mutate(bind)
    return generation


def _delete(*args: str, input: str | None = None):
    return CliRunner().invoke(_cli_group, ["delete-session", TITLE, *args], input=input)


def _everything(world) -> dict:
    """Every tree, ref and record a deletion may touch, for a nothing-changed check."""
    files = {
        path.as_posix(): path.read_bytes()
        for root in (world["tmp"], Path.home() / ".claude", world["state"])
        if root.is_dir()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "/.git/" not in path.as_posix() and not path.name.endswith(".lock")
    }
    return {
        "files": files,
        "refs": git(world["repo"], "for-each-ref"),
        "worktrees": git(world["repo"], "worktree", "list", "--porcelain"),
        "rows": world["fleet"].rows(),
        "run_state": run_registry.registry_path().read_bytes() if run_registry.registry_path().exists() else None,
    }


def _assert_fully_removed(world) -> None:
    repo = world["repo"]
    assert not world["wt"].exists()
    assert f"worktree {world['wt'].as_posix()}\n" not in git(repo, "worktree", "list", "--porcelain") + "\n"
    assert _ref(repo, f"refs/heads/{BRANCH}") is None
    assert _ref(repo, f"{ANCHORS}/{BRANCH}") is not None
    assert not world["project"].exists()
    assert TOKEN not in world["fleet"].rows()


@pytest.mark.usefixtures("registry_backend")
def test_given_a_registered_dead_session_when_deleted_then_every_artifact_is_removed_and_its_name_freed(world):
    supervisor = spawn_owned_sleeper()
    _register_run(world, supervisor)
    reap(supervisor)
    tip = _ref(world["repo"], f"refs/heads/{BRANCH}")

    result = _delete("-y", "-t", "0.1")

    assert result.exit_code == 0, result.output
    _assert_fully_removed(world)
    assert _ref(world["repo"], f"{ANCHORS}/{BRANCH}") == tip
    rows = run_registry.load_registry()["sessions"]
    assert not [r for r in rows if r.get("name") == TMUX_KEY]
    for step in ("stop", "retire", "branch", "transcript", "release"):
        assert f"{step}:" in result.output, result.output
    assert f"released {TOKEN}" in result.output


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_live_session_with_unverifiable_identity_when_deleted_then_it_is_refused_at_stop_with_nothing_removed(
    world,
):
    supervisor = spawn_owned_sleeper()
    try:
        _register_run(world, supervisor, stale_identity=True)
        before = _everything(world)

        result = _delete("-y", "-t", "0.1")

        assert result.exit_code == 2, result.output
        assert "stop: refused" in result.output
        assert "supervisor identity is missing or stale" in result.output
        assert _everything(world) == before
        assert supervisor.poll() is None
    finally:
        reap(supervisor)


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_dry_run_when_deleting_then_the_plan_names_every_artifact_and_nothing_changes(world):
    before = _everything(world)

    result = _delete("-n")

    assert result.exit_code == 0, result.output
    assert _everything(world) == before
    for expected in (
        f"retire: would retire {world['wt']}",
        f"branch: would delete {BRANCH}",
        f"transcript: would archive and remove {world['project']}",
        f"release: would release {TOKEN}",
    ):
        assert expected in result.output, f"{expected!r} missing from:\n{result.output}"


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_no_yes_flag_when_the_prompt_is_declined_then_the_plan_is_shown_and_nothing_changes(world):
    before = _everything(world)

    result = _delete(input="n\n")

    assert result.exit_code == 1, result.output
    assert f"retire: would retire {world['wt']}" in result.output
    assert "Aborted" in result.output
    assert _everything(world) == before


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_an_unregistered_tmux_session_held_by_this_host_when_deleted_then_it_is_stopped_by_its_exact_name(world):
    world["tmux"].live[:] = [TMUX_KEY, f"c-{TITLE}-2"]

    result = _delete("-y")

    assert result.exit_code == 0, result.output
    assert world["tmux"].sent == [["kill-session", "-t", f"={TMUX_KEY}"]]
    assert world["tmux"].live == [f"c-{TITLE}-2"]
    _assert_fully_removed(world)


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_tmux_session_named_in_another_sessions_record_when_deleted_then_it_is_refused(world):
    world["tmux"].live[:] = [TMUX_KEY]
    state.register(
        "c-session-2",
        recipe={"argv": ["ai", "c"], "cwd": str(world["tmp"]), "session_name": TMUX_KEY},
        host=_run_state_host(),
    )

    def rename_recipe(doc):
        doc["sessions"][0]["boot_recipe"]["session_name"] = TMUX_KEY
        return True

    run_registry._mutate(rename_recipe)
    before = _everything(world)

    result = _delete("-y")

    assert result.exit_code == 2, result.output
    assert "stop: refused" in result.output
    assert "c-session-2" in result.output
    assert world["tmux"].sent == []
    assert _everything(world) == before


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_host_without_tmux_when_deleted_then_the_tmux_check_is_skipped_with_its_reason(world, monkeypatch):
    monkeypatch.setattr("ai_cli.tmux_binary.which", lambda config=None: None)

    result = _delete("-y")

    assert result.exit_code == 0, result.output
    assert "tmux is not installed on this host" in result.output
    _assert_fully_removed(world)


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_an_unmerged_wt_branch_beside_the_checked_out_one_when_deleted_then_it_is_kept_and_reported(world):
    repo, wt = world["repo"], world["wt"]
    git(wt, "checkout", "-q", "-b", "feature-1")
    git(wt, "push", "-q", "-u", "origin", "feature-1")
    git(repo, "branch", "-f", BRANCH, "main")
    git(repo, "checkout", "-q", BRANCH)
    (repo / "notes.txt").write_text("unpushed\n")
    git(repo, "add", "notes.txt")
    git(repo, "commit", "-qm", "unpushed")
    git(repo, "checkout", "-q", "main")
    unmerged = _ref(repo, f"refs/heads/{BRANCH}")

    result = _delete("-y")

    assert result.exit_code == 0, result.output
    assert _ref(repo, f"refs/heads/{BRANCH}") == unmerged
    assert _ref(repo, "refs/heads/feature-1") is None
    assert f"kept: branch {BRANCH}" in result.output
    assert "neither" in result.output
    assert TOKEN not in world["fleet"].rows()


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_transcript_when_deleted_then_it_is_archived_read_back_and_a_restore_command_is_printed(world):
    original = world["transcript"].read_bytes()

    result = _delete("-y")

    assert result.exit_code == 0, result.output
    assert not world["project"].exists()
    archives = sorted((world["state"] / "session-deletions").glob(f"{TITLE}-*"))
    assert len(archives) == 1
    copies = list(archives[0].rglob(world["transcript"].name))
    assert [copy.read_bytes() for copy in copies] == [original]
    manifest = json.loads((archives[0] / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["artifacts"][0]["original"] == str(world["project"])
    assert f"archive: {archives[0]}" in result.output
    assert "restore:" in result.output


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_an_archive_copy_that_reads_back_different_when_deleted_then_the_transcript_stays(world, monkeypatch):
    import shutil

    real_copy = shutil.copy2

    def corrupting_copy(src, dst, **kwargs):
        copied = real_copy(src, dst, **kwargs)
        Path(copied).write_bytes(b"truncated")
        return copied

    monkeypatch.setattr(shutil, "copy2", corrupting_copy)

    result = _delete("-y")

    assert result.exit_code == 2, result.output
    assert "transcript: refused" in result.output
    assert "read back" in result.output
    assert world["transcript"].is_file()
    assert TOKEN in world["fleet"].rows()


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_run_refused_at_retire_when_re_run_then_it_continues_from_that_step(world):
    world["tmux"].live[:] = [TMUX_KEY]
    draft = world["wt"] / "draft.txt"
    draft.write_text("not committed\n")

    first = _delete("-y")

    assert first.exit_code == 2, first.output
    assert "retire: refused" in first.output
    assert "untracked: draft.txt" in first.output
    assert "done: stop" in first.output
    assert world["tmux"].live == []
    assert world["wt"].is_dir() and world["project"].is_dir()
    assert TOKEN in world["fleet"].rows()

    draft.unlink()
    second = _delete("-y")

    assert second.exit_code == 0, second.output
    assert "stop: skipped" in second.output
    _assert_fully_removed(world)


@pytest.fixture
def remote_world(world, tmp_path, monkeypatch):
    """This host has only a remote mirror of the session; its owning host is reached over a fake SSH."""
    owner_path = tmp_path / "owner" / "registry.json"
    monkeypatch.setattr(run_registry, "get_remote_machine", lambda *a: {"host": "example.com", "user": "user"})
    monkeypatch.setattr(state.config, "get_remote_machine", run_registry.get_remote_machine)

    def mirror(doc):
        doc["sessions"].append(
            {
                "id": "mirror",
                "name": f"c-r-{TITLE}",
                "kind": "remote",
                "run_state": "running",
                "remote": {"alias": "server", "session": TMUX_KEY},
            }
        )
        return True

    run_registry._mutate(mirror)
    calls: list[list[str]] = []
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] != "ssh":
            return real_run(argv, **kwargs)
        calls.append(argv)
        args = shlex.split(argv[-1].partition("; ")[2] or argv[-1])
        with monkeypatch.context() as owner:
            owner.setattr(run_registry, "registry_path", lambda: owner_path)
            result = CliRunner().invoke(_cli_group, args[1:])
        return subprocess.CompletedProcess(argv, result.exit_code, result.output, "")

    monkeypatch.setattr(subprocess, "run", run)
    return {**world, "calls": calls}


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_remote_mirror_when_deleted_then_the_owning_host_acts_and_its_result_is_reported(remote_world):
    result = _delete("-y")

    assert result.exit_code == 0, result.output
    (call,) = remote_world["calls"]
    assert shlex.split(call[-1].partition("; ")[2])[:3] == ["ai", "delete-session", TITLE]
    _assert_fully_removed(remote_world)
    assert "owning host" in result.output
    assert "release:" in result.output
    assert not [r for r in run_registry.load_registry()["sessions"] if r.get("id") == "mirror"]


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_remote_mirror_when_dry_run_then_the_owning_hosts_plan_is_shown_and_nothing_changes(remote_world):
    before = _everything(remote_world)

    result = _delete("-n")

    assert result.exit_code == 0, result.output
    assert f"retire: would retire {remote_world['wt']}" in result.output
    assert _everything(remote_world) == before


@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_name_held_by_another_host_and_no_mirror_when_deleted_then_it_refuses_with_the_owning_host_command(
    world,
):
    other = world["fleet"].other_machine("m-dora")
    slot = reg.Slot(
        repo=REPO,
        repo_alias=REPO,
        host_alias="box",
        label=None,
        machine=OTHER_HOST,
        client="claude-code",
        worktree=True,
    )
    row = reg.reserve_hand_chosen(
        other, "dora", slot, add=True, via="add-name", added_by="t@box", words=frozenset()
    ).row
    before = _everything(world)

    result = CliRunner().invoke(_cli_group, ["delete-session", row["title"], "-y"])

    assert result.exit_code == 2, result.output
    assert OTHER_HOST in result.output
    assert f"ai delete-session {row['title']}" in result.output
    assert _everything(world) == before
