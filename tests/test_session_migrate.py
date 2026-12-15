"""``ai migrate-session OLD NEW`` moves a registered session to a new name, losing nothing.

Every test drives the real command against a fake slot in a temp HOME that carries
each artifact the session's name or worktree path keys: the worktree and its branch,
the session-home markers, the canonical registry entry, the transcript (title, cwd,
worktree binding, sidecar, memory), the task namespace, the resume tree, the
launcher's metadata, wrapper script, resume prompt and session map, and the iTerm2
restore record.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from process_ownership import exited_pid
from process_wait import scaled
from session_state_isolation import require_isolated_session_state

from ai_cli import session_migrate, session_registry, session_run_state
from ai_cli.canonical_worktrees import get_canonical_worktree_registry_path, register_canonical_worktree
from ai_cli.cc_migrate import cc_project_dir, transcript_title
from ai_cli.config import get_xdg_config_home, get_xdg_data_home, get_xdg_state_home

OLD, NEW = "myrepo-3", "myrepo-box-3"
UUID = "3a3a3a3a-0000-4000-8000-000000000003"
OUTBOX_KEYED = f"{OLD}-1791218749.md"
CONFIRMED_KEYED = f"{OLD}-{'ab' * 16}.md"


def run_cli(argv, config=None, env=None):
    """``conftest.run_cli`` with the environment's marker prefix and chief homes configured."""
    import conftest

    return conftest.run_cli(argv, config=conftest.with_environment_config(config), env=env)


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _dead_pid() -> int:
    """The pid of a process that has already exited."""
    return exited_pid()


@pytest.fixture
def slot(tmp_path, monkeypatch, request, tmp_path_factory):
    """A repo whose slot ``.worktrees/myrepo-3`` carries every artifact a migration moves."""
    require_isolated_session_state(request, tmp_path_factory)
    home = Path.home()
    claude = home / ".claude"
    state = get_xdg_state_home()

    repo = tmp_path / "myrepo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("config", "user.email", "t@example.com", cwd=repo)
    _git("config", "user.name", "T", cwd=repo)
    (repo / "README.md").write_text("hi\n")
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myrepo"\n')
    monkeypatch.setattr("ai_cli.session_naming.resolve_host_alias", lambda: "box")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "init", cwd=repo)
    repo = repo.resolve()
    wt = repo / ".worktrees" / OLD
    _git("worktree", "add", "-q", str(wt), "-b", f"wt-{OLD}", cwd=repo)
    (wt / "uncommitted.txt").write_text("work in progress\n")
    _git("config", f"branch.wt-{OLD}.hub-session-home", str(wt), cwd=repo)
    _git("config", f"branch.wt/{OLD}/task.hub-session-home", str(wt), cwd=repo)
    register_canonical_worktree(wt, engine="c", session_name=f"c-{OLD}")

    project = cc_project_dir(wt, claude)
    _jsonl(
        project / f"{UUID}.jsonl",
        [
            {"type": "user", "cwd": str(wt), "message": {"content": f"look at {wt}/README.md"}},
            {"type": "custom-title", "customTitle": OLD},
            {
                "type": "worktree-state",
                "worktreeSession": {"originalCwd": str(wt), "worktreePath": str(wt / "x"), "worktreeBranch": "b"},
            },
            {"type": "assistant", "cwd": str(wt / "src")},
        ],
    )
    _jsonl(project / UUID / "subagents" / "agent-1.jsonl", [{"cwd": str(wt)}])
    (project / "memory").mkdir()
    (project / "memory" / "MEMORY.md").write_text("# slot memory\n")

    tasks = claude / "tasks" / OLD
    tasks.mkdir(parents=True)
    for task_id in (1, 2):
        (tasks / f"{task_id}.json").write_text(json.dumps({"id": str(task_id), "subject": f"task {task_id}"}))
    (tasks / ".highwatermark").write_text("7")

    resume = claude / "resume"
    for sub, name in (("outbox", OUTBOX_KEYED), ("confirmed", CONFIRMED_KEYED)):
        (resume / sub).mkdir(parents=True, exist_ok=True)
        (resume / sub / name).write_text("hand-off\n")

    meta = {
        "engine": "c",
        "ai_name": OLD,
        "session": f"c-{OLD}",
        "prefix": "c-myrepo-",
        "project_prefix": "myrepo",
        "session_id_uuid": "",
        "worktree_dir": str(wt),
        "project_name": "myrepo",
    }
    (state / "sessions").mkdir(parents=True, exist_ok=True)
    (state / f"session-meta-c-{OLD}.json").write_text(json.dumps(meta))
    (state / "sessions" / f"c-{OLD}.sh").write_text(f"ai_name={OLD}\n")
    (state / f"cc-resume-prompt-c-{OLD}").write_text("resume me\n")
    (state / f"ai-watcher-lock-c-{OLD}").write_text(str(_dead_pid()))
    (claude / "cc-sessions.json").write_text(json.dumps({OLD: UUID, "other-1": "x"}))
    (state / "iterm2-sessions.json").write_text(
        json.dumps(
            {
                "schema": session_registry.SCHEMA_VERSION,
                "machine": "m",
                "sessions": [
                    {
                        "id": "r1",
                        "kind": "local",
                        "name": f"c-{OLD}",
                        "owning_host": "m",
                        "relaunch_argv": ["ai", "c", "3"],
                        "boot_recipe": {
                            "session_name": f"c-{OLD}",
                            "owning_host": "m",
                            "cwd": str(wt),
                            "project": "myrepo",
                            "engine": "c",
                            "options": {"once": False, "bare": False, "is_remote": False},
                            "extra_args": [],
                            "shell": "/bin/zsh",
                            "argv": ["ai", "c", f"c-{OLD}", "-p", "myrepo", "--project-prefix", "myrepo"],
                        },
                    }
                ],
            }
        )
    )
    return {"repo": repo, "wt": wt, "claude": claude, "state": state, "project": project}


def _migrate(repo: Path, *flags: str, tmux: list[str] | None = None):
    # The agent-worktree scan reads every repo under projects_dir; keep it inside the fixture.
    with (
        patch("ai_cli.session._tmux_session_names", return_value=list(tmux or [])),
        patch("ai_cli.config._get_projects_dir", return_value=repo.parent),
    ):
        return run_cli(["ai", "migrate-session", OLD, NEW, "-r", str(repo), *flags])


def _without_registry_cache(tree: dict | None, root: Path) -> dict | None:
    """``tree`` less the Dolt name registry's local clone, when it lives under ``root``.

    The clone is a cache that every registry read, a preview's included, fetches into.
    On Windows the data directory is the state directory, so the clone sits in the state
    tree; elsewhere it has its own directory. Whether a preview wrote the registry is
    checked against the remote tip instead.
    """
    if tree is None:
        return None
    try:
        prefix = (get_xdg_data_home().relative_to(root) / "session-names.dolt").as_posix()
    except ValueError:
        return tree
    return {path: entry for path, entry in tree.items() if not path.startswith(prefix)}


def _everything(slot) -> dict:
    """A snapshot of every tree the migration may touch, for a nothing-changed check."""
    from conftest import snapshot_tree

    trees: dict = {name: snapshot_tree(slot[name]) for name in ("repo", "claude", "state")}
    trees["state"] = _without_registry_cache(trees["state"], slot["state"])
    trees["git-config"] = (slot["repo"] / ".git" / "config").read_text(encoding="utf-8")
    trees["registry"] = get_canonical_worktree_registry_path().read_text(encoding="utf-8")
    return trees


@pytest.mark.parametrize("finish", [False, True])
@pytest.mark.parametrize("argument", [f"c-{OLD}", "3"])
def test_given_saved_launch_directory_when_migrated_then_restore_uses_the_new_worktree(slot, finish, argument):
    path = slot["state"] / "iterm2-sessions.json"
    doc = json.loads(path.read_text())
    record = doc["sessions"][0]
    record["cwd"] = str(slot["wt"])
    record["relaunch_argv"] = ["ai", "c", argument, "-p", "myrepo", "-D"]
    path.write_text(json.dumps(doc))
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    if finish:
        doc = json.loads(path.read_text())
        doc["sessions"][0]["cwd"] = str(slot["wt"])
        path.write_text(json.dumps(doc))
        code, out, err = _migrate(slot["repo"], "--finish", "-y")
        assert code == 0, out + err
    record = json.loads(path.read_text())["sessions"][0]
    new_wt = slot["repo"] / ".worktrees" / NEW
    assert record["cwd"] == record["boot_recipe"]["cwd"] == str(new_wt)
    assert record["relaunch_argv"] == [
        "ai",
        "c",
        f"c-{NEW}" if argument.startswith("c-") else NEW,
        "-p",
        "myrepo",
        "-D",
    ]
    assert _git("branch", "--show-current", cwd=new_wt).strip() == f"wt-{NEW}"
    assert (slot["claude"] / "tasks" / NEW).is_dir()


def test_given_remote_origin_slot_when_migrated_then_boot_and_wrapper_keep_remote_names(slot):
    meta_path = slot["state"] / f"session-meta-c-{OLD}.json"
    meta = json.loads(meta_path.read_text())
    meta.update(session=f"c-r-{OLD}", is_remote=True, prefix="c-r-myrepo-")
    remote_meta = slot["state"] / f"session-meta-c-r-{OLD}.json"
    meta_path.rename(remote_meta)
    remote_meta.write_text(json.dumps(meta))
    registry_path = slot["state"] / "iterm2-sessions.json"
    doc = json.loads(registry_path.read_text())
    record = doc["sessions"][0]
    record["name"] = record["boot_recipe"]["session_name"] = f"c-r-{OLD}"
    record["boot_recipe"]["options"]["is_remote"] = True
    record["boot_recipe"]["argv"][2] = f"c-r-{OLD}"
    record["boot_recipe"]["argv"].append("--is-remote")
    registry_path.write_text(json.dumps(doc))
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    meta = json.loads((slot["state"] / f"session-meta-c-r-{NEW}.json").read_text())
    record = json.loads(registry_path.read_text())["sessions"][0]
    assert meta["session"] == record["name"] == record["boot_recipe"]["session_name"] == f"c-r-{NEW}"
    assert meta["is_remote"] is record["boot_recipe"]["options"]["is_remote"] is True


def test_given_renamed_record_with_stale_numeric_resume_when_finished_then_launch_argument_is_repaired(slot):
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    path = slot["state"] / "iterm2-sessions.json"
    doc = json.loads(path.read_text())
    doc["sessions"][0]["relaunch_argv"] = ["ai", "c", "3", "-p", "myrepo", "-D"]
    path.write_text(json.dumps(doc))
    code, out, err = _migrate(slot["repo"], "--finish", "-y")
    assert code == 0, out + err
    record = json.loads(path.read_text())["sessions"][0]
    assert record["relaunch_argv"] == ["ai", "c", NEW, "-p", "myrepo", "-D"]


def test_given_exited_old_row_beside_new_row_when_finished_then_exited_old_row_is_pruned(slot):
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    path = slot["state"] / "iterm2-sessions.json"
    doc = json.loads(path.read_text())
    stale_exited = {
        **doc["sessions"][0],
        "id": "stale-exited-old",
        "name": f"c-{OLD}",
        "run_state": "exited",
        "ended_at": "2026-01-01T00:00:00Z",
        "relaunch_argv": ["ai", "c", f"c-{OLD}"],
    }
    doc["sessions"].append(stale_exited)
    path.write_text(json.dumps(doc))
    code, out, err = _migrate(slot["repo"], "--finish", "-y")
    assert code == 0, out + err
    sessions = json.loads(path.read_text())["sessions"]
    assert [row["name"] for row in sessions] == [f"c-{NEW}"]
    assert sessions[0]["id"] != "stale-exited-old"


def test_given_running_restore_record_when_migrated_then_refused_before_any_artifact_moves(slot):
    path = slot["state"] / "iterm2-sessions.json"
    document = json.loads(path.read_text())
    document["sessions"][0]["run_state"] = "running"
    path.write_text(json.dumps(document))
    before = _everything(slot)
    code, out, err = _migrate(slot["repo"], "-y")
    assert code != 0
    assert "run state is still running" in out + err
    assert _everything(slot) == before


@pytest.fixture
def vanished_run(slot, monkeypatch):
    stamp = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    path = slot["state"] / "iterm2-sessions.json"
    document = json.loads(path.read_text())
    boot = session_registry.current_boot_id()
    document["sessions"][0].update(
        run_state="running",
        launcher_pid=_dead_pid(),
        launched_at=stamp,
        changed_at=stamp,
        refreshed_at=stamp,
        ended_at=None,
        relaunch="auto",
        boot_id=boot,
        relaunched_boot_id=boot,
        boot_decision={"cause": "terminal_quit_or_crash", "reason": "already attempted in this boot"},
    )
    path.write_text(json.dumps(document))
    monkeypatch.setattr(session_registry, "_local_session_alive", lambda _name: False)
    monkeypatch.setattr("psutil.process_iter", lambda *a, **kw: iter(()))
    return path


@pytest.mark.parametrize("list_first", [False, True])
def test_given_vanished_relaunched_run_when_migration_plans_then_liveness_is_reconciled(slot, vanished_run, list_first):
    from conftest import with_environment_config

    config = {"machine": {"host_id": "m"}}
    if list_first:
        code, out, err = run_cli(["ai", "sessions", "list", "-j"], config=config)
        assert code == 0, out + err
        assert json.loads(vanished_run.read_text())["sessions"][0]["run_state"] == "exited"
    with patch("ai_cli.config.load_config", return_value=with_environment_config(config)):
        code, out, err = _migrate(slot["repo"], "-n")
    assert code == 0, out + err
    record = json.loads(vanished_run.read_text())["sessions"][0]
    assert record["run_state"] == "exited"
    assert record["ended_at"]
    assert record["boot_recipe"]["session_name"] == f"c-{OLD}"
    assert slot["wt"].exists()
    assert not (slot["repo"] / ".worktrees" / NEW).exists()


def test_given_a_registered_slot_when_migrated_then_every_artifact_follows_the_new_name(slot):
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err

    repo, old_wt, claude, state = slot["repo"], slot["wt"], slot["claude"], slot["state"]
    new_wt = repo / ".worktrees" / NEW

    # worktree, uncommitted work, branch and markers
    assert not old_wt.exists()
    assert (new_wt / "uncommitted.txt").read_text(encoding="utf-8") == "work in progress\n"
    listed = _git("worktree", "list", "--porcelain", cwd=repo)
    # git prints worktree paths with forward slashes on every OS, Windows included.
    assert f"worktree {new_wt.as_posix()}\n" in listed
    assert f"worktree {old_wt.as_posix()}\n" not in listed
    assert _git("symbolic-ref", "--short", "HEAD", cwd=new_wt).strip() == f"wt-{NEW}"
    markers = _git("config", "--get-regexp", r"hub-session-home$", cwd=repo)
    assert f"branch.wt-{NEW}.hub-session-home {new_wt}" in markers
    assert f"branch.wt/{OLD}/task.hub-session-home {new_wt}" in markers
    assert str(old_wt) + "\n" not in markers

    # canonical registry
    entries = json.loads(get_canonical_worktree_registry_path().read_text(encoding="utf-8"))["worktrees"]
    assert [(e["path"], e["session_name"]) for e in entries] == [(str(new_wt), f"c-{NEW}")]

    # transcript: project dir, title, cwd, binding; history text untouched
    new_project = cc_project_dir(new_wt, claude)
    assert not slot["project"].exists()
    transcript = new_project / f"{UUID}.jsonl"
    assert transcript_title(transcript) == NEW
    records = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    assert records[0]["cwd"] == str(new_wt)
    assert records[0]["message"]["content"] == f"look at {old_wt}/README.md"
    assert records[2]["worktreeSession"] is None
    assert records[3]["cwd"] == str(new_wt / "src")
    assert (new_project / UUID / "subagents" / "agent-1.jsonl").is_file()
    assert (new_project / "memory" / "MEMORY.md").read_text(encoding="utf-8") == "# slot memory\n"
    assert f"resolve probe: `ai c` finds {transcript}" in out

    # task namespace, keeping its high-water mark
    new_ns = claude / "tasks" / NEW
    assert sorted(p.name for p in new_ns.glob("*.json")) == ["1.json", "2.json"]
    assert (new_ns / ".highwatermark").read_text(encoding="utf-8") == "7"
    assert not list((claude / "tasks" / OLD).glob("*.json"))

    # resume tree
    assert (claude / "resume" / "outbox" / OUTBOX_KEYED.replace(OLD, NEW, 1)).is_file()
    assert (claude / "resume" / "confirmed" / CONFIRMED_KEYED.replace(OLD, NEW, 1)).is_file()
    assert not (claude / "resume" / "outbox" / OUTBOX_KEYED).exists()

    # launcher state: metadata, regenerated wrapper (pinned task list), resume prompt, maps
    meta = json.loads((state / f"session-meta-c-{NEW}.json").read_text(encoding="utf-8"))
    assert (meta["ai_name"], meta["session"], meta["worktree_dir"]) == (NEW, f"c-{NEW}", str(new_wt))
    script = (state / "sessions" / f"c-{NEW}.sh").read_text(encoding="utf-8")
    assert f"ai_name={NEW}" in script
    assert 'CLAUDE_CODE_TASK_LIST_ID="$ai_name"' in script
    assert str(new_wt) in script
    assert not (state / "sessions" / f"c-{OLD}.sh").exists()
    assert (state / f"cc-resume-prompt-c-{NEW}").read_text(encoding="utf-8") == "resume me\n"
    assert json.loads((claude / "cc-sessions.json").read_text(encoding="utf-8")) == {NEW: UUID, "other-1": "x"}
    record = json.loads((state / "iterm2-sessions.json").read_text(encoding="utf-8"))["sessions"][0]
    assert (record["name"], record["relaunch_argv"]) == (f"c-{NEW}", ["ai", "c", NEW])
    # the boot recipe follows the rename, so `ai sessions relaunch` accepts the record
    recipe = record["boot_recipe"]
    assert (recipe["session_name"], recipe["cwd"], recipe["argv"][2]) == (f"c-{NEW}", str(new_wt), f"c-{NEW}")
    assert session_run_state.valid_boot_recipe(record)

    # a lock is never carried to the new name, and one whose pid is gone is removed
    assert not (state / f"ai-watcher-lock-c-{OLD}").exists()
    assert not (state / f"ai-watcher-lock-c-{NEW}").exists()


def test_given_another_marker_prefix_configured_when_migrated_then_these_markers_are_not_rewritten(slot):
    """The marker namespace is ``[worktree] marker_prefix``; markers outside it are not this tool's."""
    repo, old_wt = slot["repo"], slot["wt"]
    with (
        patch("ai_cli.session._tmux_session_names", return_value=[]),
        patch("ai_cli.config._get_projects_dir", return_value=repo.parent),
    ):
        code, out, err = run_cli(
            ["ai", "migrate-session", OLD, NEW, "-r", str(repo), "-y"], config={"worktree": {"marker_prefix": "other"}}
        )
    assert code == 0, out + err

    markers = _git("config", "--get-regexp", r"hub-session-home$", cwd=repo)
    assert f"branch.wt/{OLD}/task.hub-session-home {old_wt}" in markers


def test_given_a_dry_run_when_migrating_then_every_move_is_printed_and_nothing_changes(slot):
    before = _everything(slot)
    code, out, err = _migrate(slot["repo"], "--dry-run")
    assert code == 0, out + err
    assert _everything(slot) == before

    new_wt = slot["repo"] / ".worktrees" / NEW
    for expected in (
        f"worktree: {slot['wt']} -> {new_wt}",
        f"branch: wt-{OLD} -> wt-{NEW}",
        f"session-home marker: branch.wt/{OLD}/task.hub-session-home",
        "canonical registry:",
        f"project dir: {slot['project']} -> {cc_project_dir(new_wt, slot['claude'])}",
        f"transcript title: {UUID}.jsonl",
        "task: ",
        f"resume: outbox/{OUTBOX_KEYED} -> {OUTBOX_KEYED.replace(OLD, NEW, 1)}",
        f"session meta: {slot['state'] / f'session-meta-c-{OLD}.json'}",
        f"wrapper script: {slot['state'] / 'sessions' / f'c-{OLD}.sh'}",
        f"session state: {slot['state'] / f'cc-resume-prompt-c-{OLD}'}",
        "session map:",
        "iTerm2 restore record:",
        "watcher lock:",
    ):
        assert expected in out, f"{expected!r} missing from:\n{out}"


def test_given_the_session_is_running_when_migrating_then_it_is_refused_and_nothing_moves(slot):
    sessions = slot["claude"] / "sessions"
    sessions.mkdir()
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "name": OLD, "cwd": str(slot["wt"]), "sessionId": UUID})
    )
    before = _everything(slot)
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 2
    assert "still running" in err
    assert _everything(slot) == before


def test_given_its_tmux_session_still_exists_when_migrating_then_it_is_refused(slot):
    before = _everything(slot)
    code, _out, err = _migrate(slot["repo"], "-y", tmux=[f"c-{OLD}"])
    assert code == 2
    assert f"tmux session c-{OLD} still hosts {OLD}" in err
    assert _everything(slot) == before


def test_given_a_running_session_when_migrating_then_the_refusal_names_the_stop_verb(slot):
    sessions = slot["claude"] / "sessions"
    sessions.mkdir()
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "name": OLD, "cwd": str(slot["wt"]), "sessionId": UUID})
    )
    _code, _out, err = _migrate(slot["repo"], "-y")
    assert f"ai sessions stop {OLD}" in err
    (sessions / f"{os.getpid()}.json").unlink()
    code, _out, err = _migrate(slot["repo"], "-y", tmux=[f"c-{OLD}"])
    assert code == 2
    assert f"ai sessions stop {OLD}" in err


def test_given_the_new_slot_exists_when_migrating_then_it_is_refused(slot):
    (slot["repo"] / ".worktrees" / NEW).mkdir()
    code, _out, err = _migrate(slot["repo"], "-y")
    assert code == 2
    assert "already exists" in err
    assert slot["wt"].is_dir()


def test_given_an_unregistered_slot_when_migrating_then_it_points_at_session_adopt(slot, tmp_path):
    code, _out, err = run_cli(["ai", "migrate-session", "myrepo-9", NEW, "-r", str(slot["repo"]), "-y"])
    assert code == 2
    assert "not a registered worktree" in err and "adopt-session" in err


def test_given_a_new_name_that_is_not_a_session_name_when_migrating_then_it_is_refused(slot):
    code, _out, err = run_cli(["ai", "migrate-session", OLD, "My Repo", "-r", str(slot["repo"]), "-y"])
    assert code == 2
    assert "session charset rule" in err


def test_given_a_dry_run_or_a_refusal_when_migrating_then_every_line_carries_the_migrate_tag(slot):
    code, out, err = _migrate(slot["repo"], "--dry-run")
    assert code == 0, out + err
    lines = [line for line in (out + err).splitlines() if line.strip()]
    assert lines
    assert all("[migrate]" in line for line in lines), out + err

    code, out, err = run_cli(["ai", "migrate-session", "myrepo-9", NEW, "-r", str(slot["repo"]), "-y"])
    assert code == 2
    assert "[migrate]" in err and "[adopt]" not in out + err


def test_given_either_verb_when_help_is_printed_then_it_names_the_other_verb():
    code, out, _err = run_cli(["ai", "migrate-session", "--help"])
    assert code == 0 and "adopt-session" in out
    code, out, _err = run_cli(["ai", "adopt-session", "--help"])
    assert code == 0 and "migrate-session" in out


ANCHOR = f"refs/preserved/migrate-session/wt-{OLD}"


def _ref(repo: Path, ref: str) -> str | None:
    res = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref], cwd=repo, capture_output=True, text=True, check=False
    )
    return res.stdout.strip() if res.returncode == 0 else None


@pytest.fixture
def topic_slot(slot):
    """The slot with a topic branch checked out, so ``wt-<old>`` is parked."""
    _git("switch", "-q", "-c", "topic", cwd=slot["wt"])
    _git("commit", "-q", "--allow-empty", "-m", "topic work", cwd=slot["wt"])
    return slot


def test_given_a_parked_canonical_branch_when_migrated_then_it_is_renamed_through_an_anchor(topic_slot):
    repo = topic_slot["repo"]
    tip = _ref(repo, f"refs/heads/wt-{OLD}")
    code, out, err = _migrate(repo, "--dry-run")
    assert code == 0, out + err
    assert f"branch: wt-{OLD} -> wt-{NEW}" in out
    assert f"branch anchor: {ANCHOR} (write: {tip})" in out

    code, out, err = _migrate(repo, "-y")
    assert code == 0, out + err
    new_wt = repo / ".worktrees" / NEW
    assert _ref(repo, f"refs/heads/wt-{NEW}") == tip
    assert _ref(repo, ANCHOR) == tip
    assert _ref(repo, f"refs/heads/wt-{OLD}") is None
    assert _git("symbolic-ref", "--short", "HEAD", cwd=new_wt).strip() == "topic"
    markers = _git("config", "--get-regexp", r"hub-session-home$", cwd=repo)
    assert f"branch.wt-{NEW}.hub-session-home {new_wt}" in markers
    assert f"branch.wt-{OLD}." not in markers


def test_given_the_checked_out_canonical_branch_when_migrated_then_it_is_anchored_too(slot):
    tip = _ref(slot["repo"], f"refs/heads/wt-{OLD}")
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    assert _ref(slot["repo"], ANCHOR) == tip == _ref(slot["repo"], f"refs/heads/wt-{NEW}")


def test_given_the_new_canonical_branch_exists_when_migrated_then_the_parked_one_keeps_its_name(topic_slot):
    repo = topic_slot["repo"]
    _git("branch", f"wt-{NEW}", "main", cwd=repo)
    tip = _ref(repo, f"refs/heads/wt-{OLD}")
    code, out, err = _migrate(repo, "-y")
    assert code == 1, out + err
    assert f"branch wt-{NEW} already exists, so it keeps the name wt-{OLD}" in err
    assert _ref(repo, f"refs/heads/wt-{OLD}") == tip
    assert _ref(repo, ANCHOR) is None


def test_given_git_refuses_the_branch_rename_when_migrated_then_stderr_is_quoted_and_the_anchor_remains(topic_slot):
    repo = topic_slot["repo"]
    # A branch under wt-<new>/ makes `git branch -m ... wt-<new>` fail on a ref D/F conflict.
    _git("branch", f"wt-{NEW}/child", "main", cwd=repo)
    tip = _ref(repo, f"refs/heads/wt-{OLD}")
    code, out, err = _migrate(repo, "-y")
    assert code == 1, out + err
    assert f"branch rename to wt-{NEW} FAILED: git branch -m wt-{OLD} wt-{NEW} was refused: " in err
    assert f"the tip stays anchored at {ANCHOR}" in err
    assert _ref(repo, f"refs/heads/wt-{OLD}") == tip == _ref(repo, ANCHOR)
    markers = _git("config", "--get-regexp", r"hub-session-home$", cwd=repo)
    assert f"branch.wt-{OLD}.hub-session-home {repo / '.worktrees' / NEW}" in markers


HELD_BODY = b"# replay\r\nverbatim \xe2\x80\x94 bytes\n\x00tail"


@pytest.fixture
def held_slot(slot):
    """The slot plus held-output replay files in the main tree's and the slot's memory dirs."""
    main_memory = cc_project_dir(slot["repo"], slot["claude"]) / "memory"
    main_memory.mkdir(parents=True)
    (main_memory / f".held-output-{OLD}-01-review-queue.md").write_bytes(HELD_BODY)
    (main_memory / ".held-output-myrepo-30-01-other-session.md").write_bytes(b"not ours\n")
    (slot["project"] / "memory" / f".held-output-{OLD}-02-summary.md").write_bytes(HELD_BODY + b"2")
    slot["main_memory"] = main_memory
    return slot


def test_given_held_output_files_when_migrated_then_only_their_prefix_changes(held_slot):
    main_memory = held_slot["main_memory"]
    new_memory = cc_project_dir(held_slot["repo"] / ".worktrees" / NEW, held_slot["claude"]) / "memory"
    code, out, err = _migrate(held_slot["repo"], "--dry-run")
    assert code == 0, out + err
    old_main = main_memory / f".held-output-{OLD}-01-review-queue.md"
    new_main = main_memory / f".held-output-{NEW}-01-review-queue.md"
    assert f"held output: {old_main} -> {new_main}" in out
    old_slot = held_slot["project"] / "memory" / f".held-output-{OLD}-02-summary.md"
    assert f"held output: {old_slot} -> {new_memory / f'.held-output-{NEW}-02-summary.md'}" in out
    assert "other-session" not in out

    code, out, err = _migrate(held_slot["repo"], "-y")
    assert code == 0, out + err
    assert not old_main.exists()
    assert new_main.read_bytes() == HELD_BODY
    assert (new_memory / f".held-output-{NEW}-02-summary.md").read_bytes() == HELD_BODY + b"2"
    assert not list(new_memory.glob(f".held-output-{OLD}-*"))
    assert (main_memory / ".held-output-myrepo-30-01-other-session.md").read_bytes() == b"not ours\n"


def test_given_the_held_output_target_exists_when_migrated_then_both_files_are_left_alone(held_slot):
    main_memory = held_slot["main_memory"]
    old_main = main_memory / f".held-output-{OLD}-01-review-queue.md"
    new_main = main_memory / f".held-output-{NEW}-01-review-queue.md"
    new_main.write_bytes(b"belongs to the new name\n")
    code, out, err = _migrate(held_slot["repo"], "-y")
    assert code == 1, out + err
    assert f"held output: {old_main} -> {new_main} SKIPPED (target exists)" in out
    assert old_main.read_bytes() == HELD_BODY
    assert new_main.read_bytes() == b"belongs to the new name\n"
    new_memory = cc_project_dir(held_slot["repo"] / ".worktrees" / NEW, held_slot["claude"]) / "memory"
    assert (new_memory / f".held-output-{NEW}-02-summary.md").is_file()


def test_given_only_bookkeeping_is_left_in_the_old_task_namespace_when_migrated_then_it_is_removed(slot):
    old_ns, new_ns = slot["claude"] / "tasks" / OLD, slot["claude"] / "tasks" / NEW
    (old_ns / ".lock").write_text("")
    new_ns.mkdir()
    (new_ns / ".highwatermark").write_text("4")
    code, out, err = _migrate(slot["repo"], "--dry-run")
    assert code == 0, out + err
    assert f"task namespace: {old_ns} (removed after rekey)" in out

    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    assert not old_ns.exists()
    assert (new_ns / ".highwatermark").read_text(encoding="utf-8") == "7"
    assert sorted(p.name for p in new_ns.glob("*.json")) == ["1.json", "2.json"]


def test_given_idle_task_watcher_locks_in_the_old_task_namespace_when_migrated_then_they_are_removed(slot):
    old_ns = slot["claude"] / "tasks" / OLD
    for task_id in (735, 881):
        (old_ns / f".{task_id}.shadow-watcher.lock").write_text("")
    code, out, err = _migrate(slot["repo"], "--dry-run")
    assert code == 0, out + err
    assert f"task namespace: {old_ns} (removed after rekey)" in out

    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    assert not old_ns.exists()


def test_given_a_task_watcher_lock_with_content_when_migrated_then_it_stays_and_is_named(slot):
    old_ns = slot["claude"] / "tasks" / OLD
    (old_ns / ".735.shadow-watcher.lock").write_text("in use\n")
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 1, out + err
    assert f"task namespace {old_ns} left in place: it still holds .735.shadow-watcher.lock" in err
    assert (old_ns / ".735.shadow-watcher.lock").read_text(encoding="utf-8") == "in use\n"


def test_given_another_entry_in_the_old_task_namespace_when_migrated_then_it_stays_and_is_named(slot):
    old_ns = slot["claude"] / "tasks" / OLD
    (old_ns / "notes.txt").write_text("keep me\n")
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 1, out + err
    assert f"task namespace {old_ns} left in place: it still holds notes.txt" in err
    assert (old_ns / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert (old_ns / ".highwatermark").is_file()


def test_given_a_live_session_when_migrating_then_no_new_artifact_class_is_touched(held_slot, tmp_path):
    _git("switch", "-q", "-c", "topic", cwd=held_slot["wt"])
    (held_slot["claude"] / "tasks" / OLD / ".lock").write_text("")
    log = tmp_path / "hook-calls.jsonl"
    hooks = get_xdg_config_home() / "migrate-session.d"
    hooks.mkdir(parents=True)
    script = tmp_path / "record.py"
    script.write_text(f"open({str(log)!r}, 'a').write('called')\n")
    (hooks / "record.toml").write_text(f'name = "record"\nargv = [{json.dumps(str(script))}]\n')
    sessions = held_slot["claude"] / "sessions"
    sessions.mkdir()
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "name": OLD, "cwd": str(held_slot["wt"]), "sessionId": UUID})
    )
    before = _everything(held_slot)
    refs = _git("for-each-ref", cwd=held_slot["repo"])
    code, _out, err = _migrate(held_slot["repo"], "-y")
    assert code == 2
    assert "still running" in err
    assert _everything(held_slot) == before
    assert _git("for-each-ref", cwd=held_slot["repo"]) == refs
    assert not log.exists()


def test_given_a_transcript_record_with_a_lone_surrogate_when_migrated_then_it_completes_and_keeps_the_text(slot):
    # Claude Code can persist half an emoji as an escaped lone surrogate (`\ud83d`); a
    # migration crashed re-serializing such a record, leaving the slot half-moved.
    transcript = slot["project"] / f"{UUID}.jsonl"
    with transcript.open("a", encoding="utf-8") as out:
        # json.dumps escapes the path, whose Windows backslashes are not valid JSON verbatim.
        out.write(
            '{"type":"user","cwd":' + json.dumps(str(slot["wt"])) + ',"message":{"content":"cut \\ud83d here"}}\n'
        )

    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err

    new_wt = slot["repo"] / ".worktrees" / NEW
    moved = cc_project_dir(new_wt, slot["claude"]) / f"{UUID}.jsonl"
    last = json.loads(moved.read_text(encoding="utf-8").splitlines()[-1])
    assert last["cwd"] == str(new_wt)
    assert last["message"]["content"] == "cut \ud83d here"
    assert not (slot["claude"] / "tasks" / OLD).exists()


# --- leftovers named for the old session -------------------------------------


def _leftovers(slot) -> dict:
    """The old-name artifacts two real migrations left behind, recreated on the fixture."""
    repo, claude = slot["repo"], slot["claude"]
    container = repo / ".worktrees" / f"{OLD}-agents"
    (container / "reaped-leaf").mkdir(parents=True)
    slot_lock = repo / ".worktrees" / f".{OLD}.lock"
    slot_lock.write_text("")
    memory = cc_project_dir(repo, claude) / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    (memory / f"active-work-{OLD}.md").write_text("my state\n")
    (memory / f".resume-{OLD}-12.md").write_text("old resume\n")
    (claude / "tasks" / f"kg-{OLD}").mkdir(parents=True)
    (memory / f"active-work-kg-{OLD}.md").write_text("another session's state\n")
    (memory / "MEMORY.md").write_text(
        f"- **{OLD}** -- [state](active-work-{OLD}.md) and [[active-work-{OLD}]]\n"
        f"- **kg-{OLD}** -- [state](active-work-kg-{OLD}.md)\n"
    )
    return {"container": container, "slot_lock": slot_lock, "memory": memory}


def _assert_leftovers_carried(slot, left: dict) -> None:
    memory = left["memory"]
    assert not left["container"].exists()
    assert not left["slot_lock"].exists()
    assert not (memory / f"active-work-{OLD}.md").exists()
    assert (memory / f"active-work-{NEW}.md").read_text(encoding="utf-8") == "my state\n"
    assert (memory / f".resume-{NEW}-12.md").read_text(encoding="utf-8") == "old resume\n"
    assert (memory / f"active-work-kg-{OLD}.md").read_text(encoding="utf-8") == "another session's state\n"
    assert (memory / "MEMORY.md").read_text(encoding="utf-8") == (
        f"- **{OLD}** -- [state](active-work-{NEW}.md) and [[active-work-{NEW}]]\n"
        f"- **kg-{OLD}** -- [state](active-work-kg-{OLD}.md)\n"
    )
    assert not (slot["state"] / f"ai-watcher-lock-c-{OLD}").exists()


def test_given_old_name_leftovers_when_migrated_then_each_is_carried_or_removed_and_another_sessions_file_is_kept(
    slot,
):
    left = _leftovers(slot)

    code, out, err = _migrate(slot["repo"], "-y")

    assert code == 0, out + err
    _assert_leftovers_carried(slot, left)
    assert f"memory file: {left['memory'] / f'active-work-{OLD}.md'}" in out
    assert f"agent container: {left['container']}" in out


def test_given_old_name_leftovers_when_dry_run_then_each_is_planned_and_nothing_changes(slot):
    left = _leftovers(slot)
    before = _everything(slot)

    code, out, err = _migrate(slot["repo"], "--dry-run")

    assert code == 0, out + err
    assert _everything(slot) == before
    for expected in (
        f"agent container: {left['container']} (removed once empty)",
        f"slot lock: {left['slot_lock']} (removed: no live holder)",
        f"memory file: {left['memory'] / f'active-work-{OLD}.md'} -> ",
        f"memory index: {left['memory'] / 'MEMORY.md'} (rewrite: active-work-{OLD}.md)",
        f"watcher lock: {slot['state'] / f'ai-watcher-lock-c-{OLD}'} (removed: no live holder)",
    ):
        assert expected in out, f"{expected!r} missing from:\n{out}"


def test_given_an_empty_old_agent_container_when_dry_run_then_its_removal_is_named_and_it_stays(slot):
    container = slot["repo"] / ".worktrees" / f"{OLD}-agents"
    (container / "reaped-leaf").mkdir(parents=True)

    code, out, err = _migrate(slot["repo"], "-n")

    assert code == 0, out + err
    assert f"agent container: {container} (would be removed: empty)" in out
    assert (container / "reaped-leaf").is_dir()


def test_given_an_old_agent_container_holding_a_moving_agent_worktree_when_dry_run_then_its_removal_is_named(slot):
    container = slot["repo"] / ".worktrees" / f"{OLD}-agents"
    leaf = container / "leaf"
    _git("worktree", "add", "-q", str(leaf), "-b", f"wt/{OLD}/leaf", cwd=slot["repo"])

    code, out, err = _migrate(slot["repo"], "-n")

    assert code == 0, out + err
    assert f"agent container: {container} (would be removed: empty)" in out
    assert (leaf / "README.md").is_file()


@pytest.mark.parametrize("flags", [("-n",), ("-y",)])
def test_given_an_old_agent_container_holding_a_file_when_migrated_or_dry_run_then_its_move_is_reported(slot, flags):
    container = slot["repo"] / ".worktrees" / f"{OLD}-agents"
    container.mkdir(parents=True)
    (container / "notes.txt").write_text("keep me\n")

    code, out, err = _migrate(slot["repo"], *flags)

    assert code == 0, out + err
    target = container.with_name(f"{NEW}-agents") / "notes.txt"
    assert f"agent container file: {container / 'notes.txt'} -> {target}" in out
    location = container / "notes.txt" if "-n" in flags else target
    assert location.read_text(encoding="utf-8") == "keep me\n"


def test_given_a_watcher_lock_naming_a_live_pid_when_migrated_then_it_is_left_alone(slot):
    lock = slot["state"] / f"ai-watcher-lock-c-{OLD}"
    lock.write_text(str(os.getpid()))

    code, out, err = _migrate(slot["repo"], "-y")

    assert code == 1, out + err
    assert lock.read_text(encoding="utf-8") == str(os.getpid())
    assert f"its pid {os.getpid()} is running" in out


def test_given_a_slot_lock_a_process_holds_when_migrated_then_it_is_left_alone(slot):
    import portalocker

    lock = slot["repo"] / ".worktrees" / f".{OLD}.lock"
    with portalocker.Lock(str(lock), mode="a", timeout=0):
        code, out, err = _migrate(slot["repo"], "-y")
        assert code == 1, out + err
        assert lock.exists()
    assert "slot lock" in out and "left alone: a process holds it" in out


def _finish(repo: Path, *flags: str, tmux: list[str] | None = None):
    with (
        patch("ai_cli.session._tmux_session_names", return_value=list(tmux or [])),
        patch("ai_cli.config._get_projects_dir", return_value=repo.parent),
    ):
        return run_cli(["ai", "migrate-session", OLD, NEW, "-r", str(repo), "--finish", *flags])


def test_given_a_slot_migrated_before_these_steps_when_finished_then_every_leftover_is_carried_or_removed(slot):
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    left = _leftovers(slot)
    (slot["state"] / f"ai-watcher-lock-c-{OLD}").write_text(str(_dead_pid()))

    code, out, err = _finish(slot["repo"], "-y")

    assert code == 0, out + err
    _assert_leftovers_carried(slot, left)
    assert (slot["repo"] / ".worktrees" / NEW).is_dir()


def test_given_a_boot_recipe_left_naming_the_old_session_when_finished_then_it_relaunches_as_new(slot):
    """A record renamed before the recipe fix kept a recipe booting OLD; --finish repoints it at NEW."""
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    registry = slot["state"] / "iterm2-sessions.json"
    doc = json.loads(registry.read_text(encoding="utf-8"))
    stale = doc["sessions"][0]["boot_recipe"]
    stale.update(session_name=f"c-{OLD}", cwd=str(slot["wt"]))
    stale["argv"][2] = f"c-{OLD}"
    registry.write_text(json.dumps(doc), encoding="utf-8")
    assert not session_run_state.valid_boot_recipe(doc["sessions"][0])

    code, out, err = _finish(slot["repo"], "-y")

    assert code == 0, out + err
    record = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    recipe = record["boot_recipe"]
    new_wt = slot["repo"] / ".worktrees" / NEW
    assert (record["name"], recipe["session_name"], recipe["cwd"]) == (f"c-{NEW}", f"c-{NEW}", str(new_wt))
    assert session_run_state.valid_boot_recipe(record)


def test_given_leftovers_when_finish_dry_runs_then_nothing_changes(slot):
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    _leftovers(slot)
    before = _everything(slot)

    code, out, err = _finish(slot["repo"], "--dry-run")

    assert code == 0, out + err
    assert _everything(slot) == before
    assert "memory file:" in out and "slot lock:" in out


def test_given_the_old_slot_is_still_registered_when_finished_then_it_is_refused(slot):
    before = _everything(slot)

    code, _out, err = _finish(slot["repo"], "-y")

    assert code == 2
    assert "migrate it without --finish first" in err
    assert _everything(slot) == before


def test_given_the_new_session_runs_in_tmux_when_finished_then_its_leftovers_are_carried(slot):
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    left = _leftovers(slot)

    code, out, err = _finish(slot["repo"], "-y", tmux=[f"c-{NEW}"])

    # None of these leftovers is a file the running NEW holds open, so nothing is deferred.
    assert code == 0, out + err
    assert f"hosts {NEW}" in out
    assert not left["slot_lock"].exists()


# A stand-in for ``bd``: it serves each store's issues from one JSON file and logs every call,
# both outside the stores, so a real Beads store is never read or written.
_FAKE_BD = """\
import json, os, sys, time
from pathlib import Path

db = Path(os.environ["FAKE_BD_DB"])
data = json.loads(db.read_text())
store = str(Path.cwd().resolve())
with open(os.environ["FAKE_BD_LOG"], "a") as log:
    log.write(json.dumps({"store": store, "argv": sys.argv[1:]}) + "\\n")
if data["fail"].get(store) == "error":
    sys.exit("Error: no beads database found")
if data["fail"].get(store) == "hang":
    # Past any timeout the test sets: the migration must give up on this store, not wait it out.
    time.sleep(3600)
args = [a for a in sys.argv[1:] if a != "--sandbox"]
actor = "tester"
if args[0] == "--actor":
    actor, args = args[1], args[2:]
issues = data["stores"][store]


def opt(name):
    return args[args.index(name) + 1]


if args[0] == "list":
    # Looser than an exact match on purpose: the caller must check the assignee itself.
    print(json.dumps([i for i in issues if opt("--assignee") in (i.get("assignee") or "")]))
elif args[0] == "update":
    # The two refusals real bd makes (bd 1.3.0).
    if "--force" in args and "--if-assignee" in args:
        sys.exit("Error: if any flags in the group [force if-assignee] are set none of the others can be")
    issue = next(i for i in issues if i["id"] == args[1])
    if issue["status"] == "in_progress" and issue["assignee"] != actor and "--force" not in args:
        sys.exit(f"Error: held by {issue['assignee']}; coordinate with the holder")
    if data["fail"].get(store) == "reassigned":
        issue["assignee"] = "other-1"
        db.write_text(json.dumps(data))
    if issue["assignee"] != opt("--if-assignee"):
        sys.exit(13)
    issue["assignee"] = opt("--assignee")
elif args[:2] == ["comments", "add"]:
    next(i for i in issues if i["id"] == args[2]).setdefault("comments", []).append(" ".join(args[3:]))
elif args[0] == "comments":
    comments = next(i for i in issues if i["id"] == args[1]).get("comments", [])
    print(json.dumps([c if isinstance(c, dict) else {"text": c} for c in comments]))
db.write_text(json.dumps(data))
"""


@pytest.fixture
def stores(slot, tmp_path, monkeypatch):
    """Two Beads stores under the projects dir, the slot's repo and a workspace with no ``.worktrees/``."""
    workspace = tmp_path / "workspace"
    for store in (slot["repo"], workspace):
        (store / ".beads").mkdir(parents=True)
    fake = tmp_path / "fakebd"
    fake.mkdir()
    script = fake / "bd"
    script.write_text(f"#!{sys.executable}\n{_FAKE_BD}", encoding="utf-8")
    script.chmod(0o755)
    db = fake / "db.json"
    issues = {
        str(slot["repo"]): [
            {"id": "TST-1", "status": "open", "assignee": OLD},
            {"id": "TST-2", "status": "in_progress", "assignee": OLD},
            {"id": "TST-3", "status": "closed", "assignee": OLD},
            {"id": "TST-4", "status": "open", "assignee": f"{OLD}3"},
            {"id": "TST-5", "status": "open", "assignee": "other-1"},
        ],
        str(workspace.resolve()): [{"id": "WS-1", "status": "blocked", "assignee": OLD}],
    }
    db.write_text(json.dumps({"stores": issues, "fail": {}}), encoding="utf-8")
    monkeypatch.setenv("FAKE_BD_DB", str(db))
    monkeypatch.setenv("FAKE_BD_LOG", str(fake / "calls.jsonl"))
    # Run the fake through this interpreter: Windows cannot execute an extensionless shebang script.
    monkeypatch.setattr("ai_cli.session_migrate.BD_COMMAND", (sys.executable, str(script)))
    return {"repo": slot["repo"], "workspace": workspace.resolve(), "db": db, "log": fake / "calls.jsonl"}


def _assignees(stores) -> dict[str, str]:
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    return {i["id"]: i["assignee"] for store in data["stores"].values() for i in store}


def _bd_writes(stores) -> list[list[str]]:
    if not stores["log"].exists():
        return []
    calls = [json.loads(line)["argv"] for line in stores["log"].read_text(encoding="utf-8").splitlines()]
    return [argv for argv in calls if "list" not in argv]


def test_given_issues_assigned_to_old_when_migrated_then_new_holds_each_and_the_report_names_it(stores):
    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    held = _assignees(stores)
    assert (held["TST-1"], held["TST-2"], held["WS-1"]) == (NEW, NEW, NEW)
    for issue, store in (("TST-1", stores["repo"]), ("TST-2", stores["repo"]), ("WS-1", stores["workspace"])):
        assert f"beads issue: {issue} [{OLD}] ({store}) -> {NEW}" in out, out
    comments = json.loads(stores["db"].read_text(encoding="utf-8"))["stores"][str(stores["workspace"])][0]["comments"]
    assert comments == [f"Re-keyed from {OLD} to {NEW} by `ai migrate-session`."]
    for store in (stores["repo"], stores["workspace"]):
        assert f"beads store: {store} (publish needed" in out, out


# A stand-in for the configured publish command: it logs its argv, its cwd and the assignees the
# fake bd store holds when it runs, then exits with the code ``exit`` names (``revert`` first
# hands TST-1 back to the old name, as a pull of someone else's change would; ``sleep`` holds it
# that many seconds first, as a slow push would).
_FAKE_PUBLISH = """\
import json, os, sys, time
from pathlib import Path

db = Path(os.environ["FAKE_BD_DB"])
data = json.loads(db.read_text())
control = json.loads(Path(os.environ["FAKE_PUBLISH_CONTROL"]).read_text())
store = sys.argv[sys.argv.index("--repo") + 1]
held = {i["id"]: i["assignee"] for i in data["stores"].get(store, [])}
with open(os.environ["FAKE_PUBLISH_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "cwd": str(Path.cwd().resolve()), "held": held}) + "\\n")
peer = control.get("peer")
if peer and peer["store"] == store:
    calls = [json.loads(line) for line in Path(os.environ["FAKE_PUBLISH_LOG"]).read_text().splitlines()]
    count = sum(1 for call in calls if call["argv"][-1] == store)
    if count <= peer["rounds"]:
        data["stores"][store].append({"id": f"PEER-{count}", "status": "open", "assignee": peer["assignee"]})
        db.write_text(json.dumps(data))
if control.get("revert"):
    next(i for i in data["stores"][store] if i["id"] == "TST-1")["assignee"] = control["revert"]
    db.write_text(json.dumps(data))
if control.get("sleep"):
    time.sleep(control["sleep"])
if control["exit"]:
    print(control.get("stdout", ""))
    print(control.get("stderr", f"publish refused: exit {control['exit']}"), file=sys.stderr)
    sys.exit(control["exit"])
"""


@pytest.fixture
def publish(stores, tmp_path, monkeypatch):
    """A configured publish command for each store the run re-keys, logged outside the stores."""
    root = tmp_path / "fakepublish"
    root.mkdir()
    program = root / "publish_store.py"
    program.write_text(_FAKE_PUBLISH, encoding="utf-8")
    control = root / "control.json"
    control.write_text(json.dumps({"exit": 0}), encoding="utf-8")
    monkeypatch.setenv("FAKE_PUBLISH_CONTROL", str(control))
    monkeypatch.setenv("FAKE_PUBLISH_LOG", str(root / "calls.jsonl"))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    config = get_xdg_config_home() / "migrate-session-publish.d"
    config.mkdir(parents=True)
    (config / "beads.toml").write_text(
        f"argv = [{json.dumps(str(program))}, {json.dumps('--repo')}, {json.dumps('{store}')}]\n", encoding="utf-8"
    )
    return {"control": control, "log": root / "calls.jsonl", "config": config / "beads.toml"}


def _publish_calls(publish) -> list[dict]:
    if not publish["log"].exists():
        return []
    return [json.loads(line) for line in publish["log"].read_text(encoding="utf-8").splitlines()]


def _part(out: str, part: str) -> str:
    return next(line.split(" | ", 1)[1] for line in out.splitlines() if f": {part} | " in line)


def _ledger_finished(slot) -> list[dict]:
    ledger = slot["state"] / "session-migrations.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()] if ledger.exists() else []
    return [row for row in rows if row.get("finished")]


def test_given_a_publish_command_when_migrated_then_it_runs_once_per_changed_store_after_the_re_key(stores, publish):
    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    calls = _publish_calls(publish)
    assert sorted(call["argv"][-1] for call in calls) == sorted([str(stores["repo"]), str(stores["workspace"])])
    for call in calls:
        assert call["argv"][-2:] == ["--repo", call["cwd"]]
        assert NEW in call["held"].values() and OLD not in {
            assignee for issue, assignee in call["held"].items() if issue in ("TST-1", "TST-2", "WS-1")
        }
    for store in (stores["repo"], stores["workspace"]):
        assert f"beads store: {store} (published" in out, out
    assert _part(out, "beads store") == "done now"


def test_given_a_publish_that_exits_non_zero_when_finished_then_the_run_exits_1_with_no_finished_row(
    stores, publish, slot
):
    publish["control"].write_text(json.dumps({"exit": 6}), encoding="utf-8")
    code, out, err = _migrate(stores["repo"], "-y")
    assert code == 1, out + err

    code, out, err = _finish(stores["repo"], "-y")

    assert code == 1, out + err
    assert f"beads store {stores['repo']} publish FAILED (exit 6): publish refused: exit 6" in err
    assert _part(out, "beads store").startswith("failed: ")
    assert _ledger_finished(slot) == []
    # The issues were already re-keyed: the second run publishes each store again on its own record.
    assert len(_publish_calls(publish)) == 4

    publish["control"].write_text(json.dumps({"exit": 0}), encoding="utf-8")
    code, out, err = _finish(stores["repo"], "-y")

    assert code == 0, out + err
    assert len(_publish_calls(publish)) == 6
    assert _part(out, "beads store") == "done now"
    assert len(_ledger_finished(slot)) == 1


def test_given_a_publish_slower_than_its_configured_timeout_when_migrated_then_the_store_reads_timed_out(
    stores, publish, slot
):
    publish["config"].write_text(publish["config"].read_text(encoding="utf-8") + "timeout_s = 1\n", encoding="utf-8")
    publish["control"].write_text(json.dumps({"exit": 0, "sleep": 30}), encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 1, out + err
    assert f"beads store {stores['repo']} publish FAILED (timed out after 1 s)" in err
    assert "exit 127" not in out + err
    assert f"beads store: {stores['repo']} (publish failed: timed out after 1 s)" in out, out
    assert _part(out, "beads store").startswith("failed: ")
    assert _ledger_finished(slot) == []


@pytest.mark.parametrize("value", ["0", "-5", '"600"', "true"])
def test_given_a_publish_file_with_a_bad_timeout_when_migrated_then_the_store_reads_failed_naming_the_field(
    stores, publish, value
):
    publish["config"].write_text(
        publish["config"].read_text(encoding="utf-8") + f"timeout_s = {value}\n", encoding="utf-8"
    )

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 1, out + err
    assert "field 'timeout_s' must be a positive number of seconds" in err
    assert _publish_calls(publish) == []


def test_given_a_published_store_still_holding_an_issue_on_old_when_migrated_then_the_run_exits_1(stores, publish):
    publish["control"].write_text(json.dumps({"exit": 0, "revert": OLD}), encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 1, out + err
    assert f"beads store {stores['repo']} was published but still holds TST-1 on {OLD}: NOT converged" in err
    assert _part(out, "beads store").startswith("failed: ")
    assert len([call for call in _publish_calls(publish) if call["argv"][-1] == str(stores["repo"])]) == 1


def _repo_publishes(stores, publish) -> list[dict]:
    return [call for call in _publish_calls(publish) if call["argv"][-1] == str(stores["repo"])]


def test_given_a_peer_filing_on_old_during_the_publish_when_migrated_then_the_newcomer_is_re_keyed_and_published(
    stores, publish, slot
):
    """The fake publish files ``PEER-1`` on OLD in the slot's store, as a peer would between the plan and the publish."""
    peer = {"store": str(stores["repo"]), "rounds": 1, "assignee": OLD}
    publish["control"].write_text(json.dumps({"exit": 0, "peer": peer}), encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    assert _assignees(stores)["PEER-1"] == NEW
    assert len(_repo_publishes(stores, publish)) == 2
    assert _repo_publishes(stores, publish)[-1]["held"]["PEER-1"] == NEW
    assert "NOT converged" not in err
    assert f"beads store: {stores['repo']} (published: 3 re-keyed)" in out, out
    assert len(_ledger_finished(slot)) == 1


def test_given_a_peer_filing_on_old_at_every_publish_when_migrated_then_the_run_stops_at_the_bound_and_names_finish(
    stores, publish, slot
):
    peer = {"store": str(stores["repo"]), "rounds": 99, "assignee": OLD}
    publish["control"].write_text(json.dumps({"exit": 0, "peer": peer}), encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 1, out + err
    rounds = 1 + session_migrate.PUBLISH_CONVERGE_ROUNDS
    assert len(_repo_publishes(stores, publish)) == rounds
    last = f"PEER-{rounds}"
    assert f"beads store {stores['repo']} was published but still holds {last} on {OLD}: NOT converged" in err
    assert f"`ai migrate-session {OLD} {NEW} --finish -r {stores['repo']}`" in err
    assert _assignees(stores)[f"PEER-{rounds - 1}"] == NEW
    assert _ledger_finished(slot) == []


def test_given_a_publish_file_without_the_store_placeholder_when_migrated_then_the_store_reads_failed(stores, publish):
    publish["config"].write_text('argv = ["publish"]\n', encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 1, out + err
    assert "must name the {store} placeholder" in err
    assert _publish_calls(publish) == []
    assert _assignees(stores)["TST-1"] == NEW


def test_given_no_publish_command_when_migrated_then_each_store_reads_publish_needed_and_the_run_exits_0(stores):
    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    for store in (stores["repo"], stores["workspace"]):
        assert f"beads store: {store} (publish needed" in out, out
    assert _part(out, "beads store") == "skipped: publish needed, no publish command is configured"


def test_given_closed_and_similarly_named_issues_when_migrated_then_neither_is_rewritten(stores):
    code, out, err = _migrate(stores["repo"], "-y")

    assert code == 0, out + err
    held = _assignees(stores)
    assert (held["TST-3"], held["TST-4"], held["TST-5"]) == (OLD, f"{OLD}3", "other-1")
    touched = {argv[argv.index("update") + 1] for argv in _bd_writes(stores) if "update" in argv}
    assert touched == {"TST-1", "TST-2", "WS-1"}
    update = next(argv for argv in _bd_writes(stores) if "update" in argv)
    assert update == ["--sandbox", "--actor", OLD, "update", "TST-1", "--assignee", NEW, "--if-assignee", OLD]


def test_given_issues_assigned_to_old_when_dry_run_then_each_is_listed_per_store_and_nothing_is_written(stores):
    before = stores["db"].read_text(encoding="utf-8")

    code, out, err = _migrate(stores["repo"], "--dry-run")

    assert code == 0, out + err
    for issue, store in (("TST-1", stores["repo"]), ("TST-2", stores["repo"]), ("WS-1", stores["workspace"])):
        assert f"beads issue: {issue} [{OLD}] ({store}) -> {NEW}" in out, out
    assert "TST-3" not in out and "TST-4" not in out
    assert _bd_writes(stores) == []
    assert stores["db"].read_text(encoding="utf-8") == before


@pytest.mark.parametrize("failure", ["error", "hang"])
def test_given_an_unreadable_store_when_migrated_then_it_is_named_and_the_run_exits_1(stores, failure):
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    data["fail"][str(stores["workspace"])] = failure
    stores["db"].write_text(json.dumps(data), encoding="utf-8")

    # The bound covers every bd call, the healthy store's too, so it must outlast a healthy call
    # on a loaded host. Only a hang needs a bound shorter than the production one to finish.
    timeout = scaled(5) if failure == "hang" else session_migrate._BD_TIMEOUT
    with patch("ai_cli.session_migrate._BD_TIMEOUT", timeout):
        code, out, err = _migrate(stores["repo"], "-y")

    assert code == 1, out + err
    assert f"beads store {stores['workspace']} FAILED to read" in err
    assert f"beads store: {stores['workspace']} (unreadable" in out
    assert _assignees(stores)["WS-1"] == OLD
    assert _assignees(stores)["TST-1"] == NEW


def test_given_a_store_unreadable_during_the_migration_when_finished_then_its_issues_are_re_keyed(stores):
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    data["fail"][str(stores["workspace"])] = "error"
    stores["db"].write_text(json.dumps(data), encoding="utf-8")
    code, out, err = _migrate(stores["repo"], "-y")
    assert code == 1, out + err
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    data["fail"] = {}
    stores["db"].write_text(json.dumps(data), encoding="utf-8")

    code, out, err = _finish(stores["repo"], "-y")

    assert code == 0, out + err
    assert _assignees(stores)["WS-1"] == NEW
    assert "session-migrations.jsonl records it" in out


def test_given_a_migration_from_before_the_re_key_when_finished_then_only_a_ledger_row_naming_the_pair_re_keys(
    stores, slot
):
    code, out, err = _migrate(stores["repo"], "-y")
    assert code == 0, out + err
    ledger = slot["state"] / "session-migrations.jsonl"
    ledger.unlink()
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    for store in data["stores"].values():
        for issue in store:
            if issue["assignee"] == NEW:
                issue["assignee"] = OLD
    stores["db"].write_text(json.dumps(data), encoding="utf-8")
    before = stores["db"].read_text(encoding="utf-8")

    # The session metadata and registry bind NEW to the slot but never name OLD: not evidence.
    assert (slot["state"] / f"session-meta-c-{NEW}.json").exists()
    code, out, err = _finish(stores["repo"], "-y")
    assert code == 1, out + err
    assert stores["db"].read_text(encoding="utf-8") == before
    assert f"beads issues on {OLD} were NOT re-keyed to {NEW}" in err

    # A row for another pair is not evidence either.
    ledger.write_text(json.dumps({"old": f"{OLD}x", "new": NEW}) + "\n", encoding="utf-8")
    code, out, err = _finish(stores["repo"], "-y")
    assert code == 1, out + err
    assert stores["db"].read_text(encoding="utf-8") == before

    with ledger.open("a", encoding="utf-8") as rows:
        rows.write(json.dumps({"old": OLD, "new": NEW, "source": "hand-written"}) + "\n")
    code, out, err = _finish(stores["repo"], "-y")

    assert code == 0, out + err
    held = _assignees(stores)
    assert (held["TST-1"], held["TST-2"], held["WS-1"], held["TST-3"]) == (NEW, NEW, NEW, OLD)
    assert "session-migrations.jsonl records it" in out


def test_given_no_record_of_the_migration_on_this_host_when_finished_then_nothing_is_re_keyed_and_it_says_why(
    stores, slot
):
    # Moved by hand: no ledger row, and the metadata and canonical registry still bind the old slot.
    _git("worktree", "move", str(slot["wt"]), str(stores["repo"] / ".worktrees" / NEW), cwd=stores["repo"])
    before = stores["db"].read_text(encoding="utf-8")

    code, out, err = _finish(stores["repo"], "-y")

    assert code == 1, out + err
    assert stores["db"].read_text(encoding="utf-8") == before
    assert _bd_writes(stores) == []
    reason = f"this host holds no record that {OLD} was migrated to {NEW} here"
    assert f"beads issue: TST-1 [{OLD}] ({stores['repo']}) (left alone: {reason}" in out, out
    assert f"beads issues on {OLD} were NOT re-keyed to {NEW}: {reason}" in err


def test_given_new_is_running_when_re_keyed_beads_only_then_only_the_issues_move(stores, slot):
    code, out, err = _migrate(stores["repo"], "-y")
    assert code == 0, out + err
    data = json.loads(stores["db"].read_text(encoding="utf-8"))
    for store in data["stores"].values():
        for issue in store:
            if issue["assignee"] == NEW:
                issue["assignee"] = OLD
    stores["db"].write_text(json.dumps(data), encoding="utf-8")
    sessions = slot["claude"] / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps(
            {"pid": os.getpid(), "name": NEW, "cwd": str(stores["repo"] / ".worktrees" / NEW), "sessionId": UUID}
        )
    )

    with patch("ai_cli.config._get_projects_dir", return_value=stores["repo"].parent):
        code, out, err = run_cli(["ai", "migrate-session", OLD, NEW, "-r", str(stores["repo"]), "--beads-only", "-y"])

    assert code == 0, out + err
    held = _assignees(stores)
    assert (held["TST-1"], held["TST-2"], held["WS-1"], held["TST-3"], held["TST-4"]) == (NEW, NEW, NEW, OLD, f"{OLD}3")
    assert "session-migrations.jsonl records it" in out


def test_given_no_ledger_row_when_re_keyed_beads_only_then_nothing_is_written(stores, slot):
    before = stores["db"].read_text(encoding="utf-8")
    with patch("ai_cli.config._get_projects_dir", return_value=stores["repo"].parent):
        code, out, err = run_cli(["ai", "migrate-session", OLD, NEW, "-r", str(stores["repo"]), "--beads-only", "-y"])
    assert code == 1, out + err
    assert stores["db"].read_text(encoding="utf-8") == before
    assert _bd_writes(stores) == []
    assert f"beads issues on {OLD} were NOT re-keyed to {NEW}" in err


# -- the chief's registration, launch logs and resume evidence -----------------

LAUNCH_SUFFIX = "20261012T192719.410821Z-4063408.log"
EVIDENCE_ID = "6caa27dd582811e0"


def _chief_home() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "myhub" / "firstmate" / "m-test"


def _seed_chief(name: str = OLD, tmux_target: str | None = None) -> dict[str, Path]:
    """A chief registration naming ``name``, as `ai c -F` writes it."""
    home = _chief_home()
    (home / "state").mkdir(parents=True, exist_ok=True)
    registration = home / "state" / "chief-session.json"
    registration.write_text(
        json.dumps(
            {
                "native_agent_name": name,
                "session": f"{name}@host",
                "tmux_target": tmux_target or f"c-r-{name}",
                "machine_name": "host",
                "chief_generation": 2,
            }
        )
    )
    registry = home / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "firstmate_session": f"{name}@host",
                "chief_generation": 2,
                "chief_routes": {"native_agent_name": name, "route_revision": 2},
                "vp_sessions": [{"vp_id": "other-1@host"}],
            }
        )
    )
    return {"registration": registration, "registry": registry}


def _seed_logs_and_evidence(slot) -> dict[str, Path]:
    logs = slot["state"] / "launch-logs"
    logs.mkdir(parents=True, exist_ok=True)
    seeded = {
        "bare": logs / f"{OLD}-{LAUNCH_SUFFIX}",
        "tmux": logs / f"c-r-{OLD}-{LAUNCH_SUFFIX}",
        "longer": logs / f"{OLD}0-{LAUNCH_SUFFIX}",
        "slot": logs / f"3-{LAUNCH_SUFFIX}",
    }
    evidence = slot["claude"] / "resume" / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    seeded["evidence"] = evidence / f"{OLD}-{EVIDENCE_ID}-stage-verify-mismatch.txt"
    seeded["not-an-id"] = evidence / f"{OLD}-generic-dragon.txt"
    for path in seeded.values():
        path.write_text("x\n")
    return seeded


def _assert_chief_names_new(chief: dict[str, Path]) -> None:
    registration = json.loads(chief["registration"].read_text(encoding="utf-8"))
    assert (registration["native_agent_name"], registration["session"], registration["tmux_target"]) == (
        NEW,
        f"{NEW}@host",
        f"c-r-{NEW}",
    )
    assert registration["chief_generation"] == 2
    registry = json.loads(chief["registry"].read_text(encoding="utf-8"))
    assert registry["firstmate_session"] == f"{NEW}@host"
    assert registry["chief_routes"] == {"native_agent_name": NEW, "route_revision": 2}
    assert registry["vp_sessions"] == [{"vp_id": "other-1@host"}]


def _assert_logs_and_evidence_follow_new(slot, seeded: dict[str, Path]) -> None:
    logs = slot["state"] / "launch-logs"
    assert (logs / f"{NEW}-{LAUNCH_SUFFIX}").is_file() and not seeded["bare"].exists()
    assert (logs / f"c-r-{NEW}-{LAUNCH_SUFFIX}").is_file() and not seeded["tmux"].exists()
    assert seeded["longer"].is_file(), "another session's log"
    assert seeded["slot"].is_file(), "a slot-number launch names no session"
    evidence = seeded["evidence"].with_name(f"{NEW}-{EVIDENCE_ID}-stage-verify-mismatch.txt")
    assert evidence.is_file() and not seeded["evidence"].exists()
    assert seeded["not-an-id"].is_file()


def test_given_the_chief_registration_names_old_when_migrated_then_it_and_the_registry_name_new(slot):
    chief = _seed_chief()

    code, out, err = _migrate(slot["repo"], "-y")

    assert code == 0, out + err
    _assert_chief_names_new(chief)
    assert f"chief registration: {chief['registration']}" in out


def test_given_launch_logs_and_evidence_keyed_by_old_when_migrated_then_they_follow_new(slot):
    seeded = _seed_logs_and_evidence(slot)

    code, out, err = _migrate(slot["repo"], "-y")

    assert code == 0, out + err
    _assert_logs_and_evidence_follow_new(slot, seeded)
    assert f"launch log: {seeded['bare']} -> " in out
    assert f"evidence/{seeded['evidence'].name} -> " in out


def test_given_the_new_classes_when_dry_run_then_each_is_listed_and_nothing_changes(slot):
    chief = _seed_chief()
    seeded = _seed_logs_and_evidence(slot)
    before = _everything(slot)

    code, out, err = _migrate(slot["repo"], "--dry-run")

    assert code == 0, out + err
    assert _everything(slot) == before
    assert f"chief registration: {chief['registration']} (rewrite: {OLD} -> {NEW})" in out
    assert f"launch log: {seeded['tmux']} -> " in out
    assert f"evidence/{seeded['evidence'].name} -> " in out


def test_given_a_migration_run_before_these_classes_when_finished_then_each_follows_new(slot):
    code, out, err = _migrate(slot["repo"], "-y")
    assert code == 0, out + err
    chief = _seed_chief()
    seeded = _seed_logs_and_evidence(slot)

    code, out, err = _finish(slot["repo"], "-y")

    assert code == 0, out + err
    _assert_chief_names_new(chief)
    _assert_logs_and_evidence_follow_new(slot, seeded)


def test_given_an_unreadable_chief_registration_when_migrating_then_it_is_named_and_nothing_moves(slot):
    chief = _seed_chief()
    chief["registration"].write_text("{not json")
    before = _everything(slot)

    code, _out, err = _migrate(slot["repo"], "-y")

    assert code == 2
    assert str(chief["registration"]) in err
    assert _everything(slot) == before


def test_given_the_chief_registration_targets_a_live_tmux_session_when_migrated_then_it_is_left_and_named(slot):
    chief = _seed_chief(tmux_target="cos-chief")
    before = chief["registration"].read_bytes()

    code, out, err = _migrate(slot["repo"], "-y", tmux=["cos-chief"])

    assert code == 1, "a claim left for --finish fails the run"
    assert chief["registration"].read_bytes() == before
    assert "tmux target cos-chief is live" in out + err


def _fake_venv(wt: Path) -> Path:
    """A virtual environment whose files name the worktree it was created in."""
    venv = wt / ".venv"
    (venv / "bin").mkdir(parents=True)
    script = venv / "bin" / "tool"
    script.write_text(f"#!{venv}/bin/python3\nprint('hi')\n", encoding="utf-8")
    script.chmod(0o755)
    (venv / "bin" / "native").write_bytes(b"\x00\x01" + str(venv).encode())
    # A sibling slot whose name merely starts with the old one must never be rewritten.
    (venv / "bin" / "sibling").write_text(f"#!{wt}0/.venv/bin/python3\n", encoding="utf-8")
    (venv / "pyvenv.cfg").write_text(f"home = /usr/bin\ncommand = python -m venv {venv}\n", encoding="utf-8")
    site = venv / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (site / "__editable__.pkg.pth").write_text(f"{wt}/src\n", encoding="utf-8")
    return venv


def test_given_a_slot_with_a_venv_when_migrated_then_the_venv_names_the_new_path(slot):
    _fake_venv(slot["wt"])
    old_wt = slot["wt"]

    code, out, err = _migrate(slot["repo"], "-y")

    assert code == 0, out + err
    new_wt = slot["repo"] / ".worktrees" / NEW
    venv = new_wt / ".venv"
    assert (venv / "bin" / "tool").read_text(encoding="utf-8") == f"#!{venv}/bin/python3\nprint('hi')\n"
    assert str(new_wt) in (venv / "pyvenv.cfg").read_text(encoding="utf-8")
    assert (venv / "lib" / "python3.12" / "site-packages" / "__editable__.pkg.pth").read_text(
        encoding="utf-8"
    ) == f"{new_wt}/src\n"
    assert (venv / "bin" / "sibling").read_text(encoding="utf-8") == f"#!{old_wt}0/.venv/bin/python3\n"
    assert (venv / "bin" / "native").read_bytes() == b"\x00\x01" + str(old_wt / ".venv").encode()
    assert "recreate" not in out + err
    if os.name != "nt":
        assert os.access(venv / "bin" / "tool", os.X_OK)


def test_given_a_slot_with_a_venv_when_dry_run_then_it_is_listed_and_nothing_changes(slot):
    venv = _fake_venv(slot["wt"])
    before = (venv / "bin" / "tool").read_text(encoding="utf-8")

    code, out, err = _migrate(slot["repo"], "-n")

    assert code == 0, out + err
    assert "virtual environment" in out + err
    assert (venv / "bin" / "tool").read_text(encoding="utf-8") == before


def test_given_an_already_relocated_venv_when_relocated_again_then_no_file_changes(tmp_path):
    from ai_cli.venv_relocate import relocate_venv

    old_root, new_root = tmp_path / "slot-old", tmp_path / "slot-new"
    venv = _fake_venv(old_root)
    new_root.mkdir()
    venv = old_root.rename(new_root / "x").joinpath(".venv")
    moved_root = new_root / "x"

    first = relocate_venv(venv, old_root, moved_root)
    second = relocate_venv(venv, old_root, moved_root)

    assert {p.name for p in first} == {"tool", "pyvenv.cfg", "__editable__.pkg.pth"}
    assert second == []


def test_given_host_without_bd_on_path_when_migrating_then_beads_stores_emit_info_and_exit_0(stores, monkeypatch):
    monkeypatch.setattr("ai_cli.session_migrate.BD_COMMAND", ("bd-not-installed-here",))

    dry_code, dry_out, dry_err = _migrate(stores["repo"], "-n")
    assert dry_code == 0, dry_out + dry_err
    for store_path in (stores["repo"], stores["workspace"]):
        assert f"beads store: {store_path} (not read: bd-not-installed-here is not installed on this host" in dry_out, (
            dry_out
        )
    assert f"bd list --assignee {OLD} --all" in dry_out
    assert f"bd update ID --assignee {NEW} --if-assignee {OLD}" in dry_out
    assert "FAILED" not in dry_err

    code, out, err = _migrate(stores["repo"], "-y")
    assert code == 0, out + err
    for store_path in (stores["repo"], stores["workspace"]):
        assert f"beads store: {store_path} (not read: bd-not-installed-here is not installed on this host" in out, out
    assert f"bd list --assignee {OLD} --all" in out
    assert f"bd update ID --assignee {NEW} --if-assignee {OLD}" in out
    assert "FAILED" not in err and "warning:" not in err.lower()
    assert _assignees(stores)["TST-1"] == OLD
    assert (stores["repo"] / ".worktrees" / NEW).is_dir()
