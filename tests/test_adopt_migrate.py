import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import portalocker
import pytest
from click.testing import CliRunner
from conftest import run_cli
from test_agy_session import CONV_1, CONV_2, _seed_agy_home

from ai_cli import (
    adopt_migrate,
    agy_adopt,
    agy_session,
    cc_adopt,
    config,
    name_registry,
    pi_adopt,
    session,
    session_migrate,
    session_naming,
    session_registry,
    tmux_binary,
)
from ai_cli.cc_migrate import cc_project_dir, transcript_agent_name, transcript_title
from ai_cli.main import _cli_group
from ai_cli.name_sqlite import SqliteRegistry
from ai_cli.session_adopt import AdoptionError
from ai_cli.session_clients import pi_directory


class FakeClient:
    client = "codex"
    engine = "cx"

    def plan(self, selector, source, destination):
        workspace = source or Path.cwd()
        original = workspace / selector
        target = destination.worktree / ".conversation"
        files = {"transcript": "record", "memory": "notes", "task namespace": "tasks"}
        for artifact, filename in files.items():
            if not (original / filename).is_file():
                raise AdoptionError(f"missing {artifact} {original / filename}")

        def apply():
            target.mkdir(exist_ok=True)
            for filename in files.values():
                dest = target / filename
                if not dest.exists():
                    dest.write_bytes((original / filename).read_bytes())
            (target / "workspace").write_text(str(destination.worktree), encoding="utf-8")

        return adopt_migrate.Transfer(selector, workspace, tuple(files), apply, assignee=selector)


@pytest.fixture
def outside_session(tmp_path, monkeypatch):
    repo = (tmp_path / "myrepo").resolve()
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=user@example.com",
            "-c",
            "user.name=User",
            "commit",
            "-qm",
            "Initial",
            "--allow-empty",
        ],
        cwd=seed,
        check=True,
    )
    subprocess.run(["git", "clone", "-q", str(seed), str(repo)], cwd=tmp_path, check=True)
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myrepo"\n', encoding="utf-8")
    (repo / ".beads").mkdir()
    outside = tmp_path / "documents"
    original = outside / "session-1"
    original.mkdir(parents=True)
    for filename in ("record", "notes", "tasks"):
        (original / filename).write_text(f"example {filename}", encoding="utf-8")
    monkeypatch.chdir(outside)
    assert session.detect_repo_root() is None
    registry = SqliteRegistry(tmp_path / "registry" / "names.sqlite")
    monkeypatch.setattr(name_registry, "discover", lambda: name_registry.Discovery(registry))
    monkeypatch.setattr(session_naming, "host_id", lambda: "test-machine")
    monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "box")
    monkeypatch.setattr(config, "_get_projects_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: tmp_path / "state")
    monkeypatch.setitem(adopt_migrate.ADAPTERS, "fake", FakeClient())
    monkeypatch.setattr(session_migrate, "_tmux_names", list)
    monkeypatch.setattr(session_migrate._hooks, "load_beads_publish", lambda: None)
    issues = {"issue-1": {"id": "issue-1", "assignee": "session-1", "status": "open"}}
    comments = []

    def beads(store, *args):
        assert store == repo
        if args[0] == "list":
            data = [row for row in issues.values() if row["assignee"] == args[2]]
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
        if args[:3] == ("--actor", "session-1", "update"):
            assert args[4:] == ("--assignee", "myrepo-box-ada", "--if-assignee", "session-1")
            issues[args[3]]["assignee"] = args[5]
        elif args[:2] == ("comments", "add"):
            comments.append({"text": args[3]})
        else:
            assert args == ("comments", "issue-1", "--json")
            return subprocess.CompletedProcess(args, 0, json.dumps(comments), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(session_migrate, "_bd", beads)
    return repo, original, registry, issues


def _run(command, repo, *flags):
    name_option = "--to-name" if command == "migrate-session" else "--name"
    return CliRunner().invoke(
        _cli_group,
        [command, "session-1", "--repo", str(repo), "--engine", "fake", name_option, "ada", *flags],
        catch_exceptions=False,
    )


def _assert_verified_status(title: str) -> None:
    runner = CliRunner()
    status = runner.invoke(_cli_group, ["migrate-session", "--status", title], catch_exceptions=False)
    assert status.exit_code == 0, status.output
    assert "verified finished" in status.output
    full = runner.invoke(_cli_group, ["migrate-session", "--status", "--all", title], catch_exceptions=False)
    assert full.exit_code == 0, full.output
    assert "complete" in full.output


@pytest.mark.parametrize("command", ["adopt-session", "migrate-session"])
def test_given_session_outside_git_when_adopted_then_named_slot_carries_its_state(outside_session, command):
    repo, original, registry, issues = outside_session
    worktree = repo / ".worktrees" / "myrepo-box-ada"
    preview = _run(command, repo, "--dry-run")
    assert preview.exit_code == 0, preview.output
    assert str(worktree) in preview.output
    assert "issue-1" in preview.output
    assert not worktree.exists()
    assert not registry.path.exists()
    assert issues["issue-1"]["assignee"] == "session-1"

    applied = _run(command, repo, "--yes")
    assert applied.exit_code == 0, applied.output
    assert worktree in session.registered_worktrees(repo)
    assert registry.inspect().rows["ada"]["title"] == worktree.name
    target = worktree / ".conversation"
    for filename in ("record", "notes", "tasks"):
        assert (target / filename).read_bytes() == (original / filename).read_bytes()
    assert (target / "workspace").read_text(encoding="utf-8") == str(worktree)
    assert issues["issue-1"]["assignee"] == worktree.name
    _assert_verified_status(worktree.name)
    repeated = _run(command, repo, "--yes")
    assert repeated.exit_code == 0, repeated.output


def test_given_unmanaged_session_without_transcript_when_migrating_then_refusal_names_it(outside_session):
    repo, original, registry, _ = outside_session
    (original / "record").rename(original / "backup")
    refused = _run("migrate-session", repo, "--yes")
    assert refused.exit_code != 0
    assert f"missing transcript {original / 'record'}" in refused.output
    assert not (repo / ".worktrees").exists()
    assert not registry.path.exists()


def test_given_non_repo_destination_when_adopting_then_refusal_names_it(outside_session):
    _, original, registry, _ = outside_session
    refused = _run("adopt-session", original.parent, "--yes")
    assert refused.exit_code != 0
    assert f"--repo {original.parent.resolve()} is not the root of a Git repository" in refused.output
    assert not registry.path.exists()


def test_given_existing_checkout_when_migrating_then_refusal_preserves_slot(outside_session):
    repo, original, registry, _ = outside_session
    worktree = repo / ".worktrees" / "myrepo-box-ada"
    worktree.mkdir(parents=True)
    marker = worktree / "keep.txt"
    marker.write_text("existing slot content", encoding="utf-8")

    refused = _run("migrate-session", repo, "--yes")
    assert refused.exit_code != 0
    assert f"worktree slot {worktree}" in refused.output
    assert marker.read_text(encoding="utf-8") == "existing slot content"
    assert (original / "record").is_file()
    assert not registry.path.exists()


def test_given_failed_beads_rekey_when_retried_then_the_same_worktree_is_used(outside_session, monkeypatch):
    repo, _, registry, issues = outside_session
    original_bd = session_migrate._bd

    def unavailable(store, *args):
        if args[0] == "--actor":
            return subprocess.CompletedProcess(args, 1, "", "store unavailable")
        return original_bd(store, *args)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(session_migrate, "_bd", unavailable)
        partial = _run("migrate-session", repo, "--yes")
    assert partial.exit_code != 0
    assert "store unavailable" in partial.output
    assert issues["issue-1"]["assignee"] == "session-1"
    worktree = repo / ".worktrees" / registry.inspect().rows["ada"]["title"]
    assert (worktree / ".conversation" / "record").is_file()
    pending = CliRunner().invoke(_cli_group, ["migrate-session", "--status", worktree.name], catch_exceptions=False)
    assert pending.exit_code == 1, pending.output
    assert "partial" in pending.output
    assert "beads issue" in pending.output

    repeated = _run("migrate-session", repo, "--yes")
    assert repeated.exit_code == 0, repeated.output
    assert issues["issue-1"]["assignee"] == worktree.name
    assert set(session.registered_worktrees(repo)) == {repo, worktree}
    _assert_verified_status(worktree.name)


def test_given_partial_adoption_when_migrate_finish_runs_then_status_reports_verified_finished(
    outside_session, monkeypatch
):
    repo, _, registry, issues = outside_session
    original_bd = session_migrate._bd

    def unavailable(store, *args):
        if args[0] == "--actor":
            return subprocess.CompletedProcess(args, 1, "", "store unavailable")
        return original_bd(store, *args)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(session_migrate, "_bd", unavailable)
        partial = _run("adopt-session", repo, "--yes")
    assert partial.exit_code != 0
    title = registry.inspect().rows["ada"]["title"]
    runner = CliRunner()
    before = runner.invoke(_cli_group, ["migrate-session", "--status", title], catch_exceptions=False)
    assert before.exit_code == 1, before.output
    assert "partial" in before.output

    finished = runner.invoke(
        _cli_group,
        ["migrate-session", "session-1", title, "--finish", "--repo", str(repo), "--yes"],
        catch_exceptions=False,
    )
    assert finished.exit_code == 0, finished.output
    assert issues["issue-1"]["assignee"] == title
    _assert_verified_status(title)


CC_ID = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def bare_claude(outside_session):
    repo, original, registry, issues = outside_session
    workspace = original.parent.resolve()
    home = Path.home() / ".claude"
    project = cc_project_dir(workspace, home)
    project.mkdir(parents=True)
    transcript = project / f"{CC_ID}.jsonl"
    records = [
        {"type": "user", "cwd": str(workspace), "sessionId": CC_ID, "message": {"content": str(workspace)}},
        {"type": "custom-title", "customTitle": "session-1", "sessionId": CC_ID},
        {"type": "agent-name", "agentName": "session-1", "sessionId": CC_ID},
        {"type": "worktree-state", "worktreeSession": {"originalCwd": str(workspace)}, "sessionId": CC_ID},
    ]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    for parent, name, content in [
        (project / "memory", "MEMORY.md", "Example memory"),
        (project / CC_ID / "tool-results", "result.txt", "Example sidecar"),
        (home / "tasks" / CC_ID, "1.json", '{"id": "1", "subject": "Example task"}'),
    ]:
        parent.mkdir(parents=True)
        (parent / name).write_text(content, encoding="utf-8")
    return repo, transcript, registry, issues


def _claude(command, selector, repo, *flags):
    name_option = "--to-name" if command == "migrate-session" else "--name"
    return CliRunner().invoke(
        _cli_group,
        [command, selector, "--repo", str(repo), "--engine", "claude", name_option, "ada", *flags],
        catch_exceptions=False,
    )


@pytest.mark.parametrize(("command", "selector"), [("adopt-session", "session-1"), ("migrate-session", CC_ID)])
def test_given_bare_claude_outside_git_when_transferred_then_first_name_resumes_it(
    bare_claude, command, selector, monkeypatch
):
    repo, original, registry, issues = bare_claude
    preview = _claude(command, selector, repo, "--dry-run")
    assert preview.exit_code == 0, preview.output
    assert str(original) in preview.output
    assert not registry.path.exists()

    result = _claude(command, selector, repo, "--yes")
    assert result.exit_code == 0, result.output
    title = registry.inspect().rows["ada"]["title"]
    assert title == "myrepo-box-ada"
    assert issues["issue-1"]["assignee"] == title
    worktree = repo / ".worktrees" / title
    assert worktree in session.registered_worktrees(repo)
    project = cc_project_dir(worktree)
    moved = project / original.name
    assert not original.exists()
    assert transcript_title(moved) == transcript_agent_name(moved) == title
    records = [json.loads(line) for line in moved.read_text(encoding="utf-8").splitlines()]
    assert records[0]["cwd"] == str(worktree)
    assert records[0]["message"]["content"] == str(Path.cwd())
    assert records[3]["worktreeSession"] is None
    assert (project / CC_ID / "tool-results" / "result.txt").read_text() == "Example sidecar"
    assert (project / "memory" / "MEMORY.md").read_text() == "Example memory"
    assert (original.parent / "memory" / "MEMORY.md").read_text() == "Example memory"
    tasks = Path.home() / ".claude" / "tasks"
    assert json.loads((tasks / title / "1.json").read_text())["subject"] == "Example task"
    assert not (tasks / CC_ID / "1.json").exists()

    status, stdout, stderr = run_cli(["ai", "internal", "resolve-continue-target", str(worktree), title])
    assert status == 0, stderr
    assert stdout.strip() == str(moved)
    with monkeypatch.context() as launch:
        launch.chdir(repo)
        launch.setattr(session, "_get_projects_dir", lambda: repo.parent)
        launch.setattr(session, "resolve_session", lambda *_: "")
        status, stdout, stderr = run_cli(["ai", "c", "ada", "-r", "-d"])
    assert status == 0, stdout + stderr
    assert title in stdout + stderr
    assert str(worktree) in stdout + stderr
    before = moved.stat()
    _assert_verified_status(title)
    repeated = _claude(command, selector, repo, "--yes")
    assert repeated.exit_code == 0, repeated.output
    assert (moved.stat().st_ino, moved.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_given_unknown_claude_title_when_migrating_then_refusal_names_missing_transcript(bare_claude):
    repo, _, registry, _ = bare_claude
    result = _claude("migrate-session", "missing-session", repo, "--yes")
    assert result.exit_code != 0
    assert "no Claude Code transcript matches 'missing-session'" in result.output
    assert not registry.path.exists()


def test_given_duplicate_claude_titles_when_adopting_then_refusal_names_both_records(bare_claude):
    repo, original, registry, _ = bare_claude
    duplicate = original.with_name("22222222-3333-4444-8555-666666666666.jsonl")
    duplicate.write_bytes(original.read_bytes())
    result = _claude("adopt-session", "session-1", repo, "--yes")
    assert result.exit_code != 0
    assert "ambiguous Claude Code session 'session-1'" in result.output
    assert str(original) in result.output
    assert str(duplicate) in result.output
    assert not registry.path.exists()


def test_given_live_claude_uuid_when_adopting_then_refusal_names_its_pid(bare_claude):
    repo, original, registry, _ = bare_claude
    sessions = Path.home() / ".claude" / "sessions"
    sessions.mkdir()
    pid = os.getpid()
    (sessions / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": CC_ID}), encoding="utf-8")
    result = _claude("adopt-session", "session-1", repo, "--yes")
    assert result.exit_code != 0
    assert f"is still running (pid {pid})" in result.output
    assert original.is_file()
    assert not registry.path.exists()


def test_given_interrupted_claude_publication_when_retried_then_artifacts_are_carried_once(bare_claude, monkeypatch):
    repo, original, registry, _ = bare_claude
    publish = cc_adopt._publish_transcript

    def unavailable(*args):
        publish(*args)
        raise OSError("transcript publication interrupted")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(cc_adopt, "_publish_transcript", unavailable)
        result = _claude("adopt-session", "session-1", repo, "--yes")
    assert result.exit_code != 0
    assert "transcript publication interrupted" in result.output
    assert original.is_file()
    title = registry.inspect().rows["ada"]["title"]
    target = cc_project_dir(repo / ".worktrees" / title) / original.name
    before = target.stat()

    result = _claude("adopt-session", "session-1", repo, "--yes")
    assert result.exit_code == 0, result.output
    assert not original.exists()
    assert (target.stat().st_ino, target.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert [path.name for path in (Path.home() / ".claude" / "tasks" / title).glob("*.json")] == ["1.json"]


@pytest.fixture
def outside_agy(outside_session, tmp_path, monkeypatch):
    repo, original, registry, _ = outside_session
    home = tmp_path / "home"
    workspace = original.parent
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(session_registry, "_local_session_alive", lambda _: False)
    monkeypatch.setattr(agy_adopt.psutil, "process_iter", lambda: iter(()))
    monkeypatch.setattr(agy_session, "_detect_version", lambda _: "1.5.14")
    store = _seed_agy_home(
        home,
        db_rows=[(CONV_1, [str(workspace)], "example conversation")],
        cache={str(workspace): CONV_1},
        conv_files=[CONV_1],
        oauth=False,
    )
    return repo, registry, store


@pytest.mark.parametrize(("command", "name_option"), [("adopt-session", "--name"), ("migrate-session", "--to-name")])
def test_given_agy_outside_git_when_adopted_into_named_slot_then_first_name_resumes_it(
    outside_agy, monkeypatch, command, name_option
):
    repo, registry, store = outside_agy
    native = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    worktree = repo / ".worktrees" / "myrepo-box-ada"
    args = [command, CONV_1, "--engine", "agy", "--repo", str(repo), name_option, "ada"]
    runner = CliRunner()
    preview = runner.invoke(_cli_group, [*args, "--dry-run"], catch_exceptions=False)
    assert preview.exit_code == 0, preview.output
    assert str(worktree) in preview.output
    canceled = runner.invoke(_cli_group, args, input="n\n", catch_exceptions=False)
    assert canceled.exit_code == 1, canceled.output
    assert "Adoption canceled" in canceled.output
    assert not worktree.exists()
    assert not registry.path.exists()

    applied = runner.invoke(_cli_group, [*args, "--yes"], catch_exceptions=False)
    assert applied.exit_code == 0, applied.output
    assert worktree in session.registered_worktrees(repo)
    assert registry.inspect().rows["ada"]["client"] == "agy"
    assert {path: path.read_bytes() for path in store.rglob("*") if path.is_file()} == native

    target = f"g-{worktree.name}"
    record = config.get_xdg_state_home() / "sessions" / f"{target}.agy.json"
    assert json.loads(record.read_bytes())["adopted_from"] == str(Path.cwd())
    stamp = record.stat().st_mtime_ns
    repeated = runner.invoke(_cli_group, [*args, "--yes"], catch_exceptions=False)
    assert repeated.exit_code == 0, repeated.output
    assert record.stat().st_mtime_ns == stamp

    monkeypatch.chdir(repo)
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    monkeypatch.setattr(session, "_get_projects_dir", lambda: repo.parent)
    monkeypatch.setattr(session, "_resolve_is_remote", lambda *_, **__: False)
    monkeypatch.setattr(session, "_tmux_session_names", list)
    monkeypatch.setattr("ai_cli.tmux_setup.tmux_present", lambda: True)
    run = subprocess.run

    def no_live_tmux(command, **kwargs):
        if command[:2] == tmux_binary.argv("has-session"):
            return subprocess.CompletedProcess(command, 1)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", no_live_tmux)
    code, out, err = run_cli(["ai", "g", "ada", "-r", "-d"])
    assert code == 0, out + err
    assert target in out
    assert str(worktree) in out
    assert "attach-session" in out
    assert agy_session.bound_slot_conversation(record, worktree, target) == CONV_1
    _assert_verified_status(worktree.name)


def test_given_agy_missing_native_data_when_migrating_then_refusal_names_the_uuid(outside_agy):
    repo, registry, _ = outside_agy
    args = ["migrate-session", CONV_2, "-e", "agy", "-r", str(repo), "-t", "ada", "-y"]
    refused = CliRunner().invoke(_cli_group, args, catch_exceptions=False)
    assert refused.exit_code != 0
    assert f"no native Antigravity conversation data exists for {CONV_2}" in refused.output
    assert not (repo / ".worktrees").exists()
    assert not registry.path.exists()


def test_given_agy_presence_lock_is_held_when_migrating_then_refusal_precedes_reservation(outside_agy):
    repo, registry, store = outside_agy
    lock = store / "presence" / f"{CONV_1}.lock"
    lock.parent.mkdir()
    args = ["migrate-session", CONV_1, "-e", "agy", "-r", str(repo), "-t", "ada", "-y"]
    with lock.open("wb") as handle:
        portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
        refused = CliRunner().invoke(_cli_group, args, catch_exceptions=False)
    assert refused.exit_code != 0
    assert f"Antigravity conversation {CONV_1} still holds its presence lock" in refused.output
    assert not (repo / ".worktrees").exists()


@pytest.fixture
def pi_record(outside_session, tmp_path, monkeypatch):
    _, original, _, _ = outside_session
    agent = tmp_path / "pi-agent"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR", raising=False)
    monkeypatch.setattr(pi_adopt.psutil, "process_iter", lambda *_: iter(()))
    path = agent / "sessions" / pi_directory(str(original.parent.resolve())) / "2026-01-01T00-00-00_pi-id.jsonl"
    path.parent.mkdir(parents=True)
    entries = [
        {"type": "session", "version": 3, "id": "pi-id", "cwd": str(original.parent.resolve())},
        {"type": "message", "id": "00000001", "parentId": None, "message": {"role": "user", "content": "Example"}},
        {"type": "custom", "id": "00000002", "parentId": "00000001", "customType": "todo", "data": ["Example task"]},
        {"type": "session_info", "id": "00000003", "parentId": "00000002", "name": "session-1"},
    ]
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    return path, entries


@pytest.mark.parametrize(("command", "option"), [("adopt-session", "--name"), ("migrate-session", "--to-name")])
def test_given_pi_outside_git_when_transferred_then_first_name_resumes_its_history(
    outside_session, pi_record, command, option, monkeypatch
):
    repo, _, registry, issues = outside_session
    path, entries = pi_record
    sessions = path.parents[1]
    if command == "migrate-session":
        custom = sessions.parent / "custom"
        custom.mkdir()
        path = path.rename(custom / path.name)
    selector = str(path) if command == "migrate-session" else "pi-id"
    runner = CliRunner()
    argv = [command, selector, "--engine", "pi", "--repo", str(repo), option, "ada"]
    preview = runner.invoke(_cli_group, [*argv, "--dry-run"], catch_exceptions=False)
    assert preview.exit_code == 0, preview.output
    assert "issue-1" in preview.output
    assert not registry.path.exists()
    assert not (repo / ".worktrees").exists()

    applied = runner.invoke(_cli_group, [*argv, "--yes"], catch_exceptions=False)
    assert applied.exit_code == 0, applied.output
    row = registry.inspect().rows["ada"]
    assert row["client"] == "pi"
    worktree = repo / ".worktrees" / row["title"]
    target = sessions / pi_directory(str(worktree)) / path.name
    assert list(target.parent.glob("*.jsonl")) == [target]
    migrated = [json.loads(line) for line in target.read_bytes().splitlines()]
    assert migrated == [{**entries[0], "cwd": str(worktree)}, *entries[1:]]
    assert issues["issue-1"]["assignee"] == worktree.name
    assert path.is_file()

    before = target.stat()
    repeated = runner.invoke(_cli_group, [*argv, "--yes"], catch_exceptions=False)
    assert repeated.exit_code == 0, repeated.output
    assert (target.stat().st_ino, target.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    monkeypatch.chdir(repo)
    monkeypatch.setattr(session, "_get_projects_dir", lambda: repo.parent)
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "pi" if name == "pi" else real_which(name, *a, **k))
    resume = runner.invoke(_cli_group, ["p", "ada", "-r", "-b", "-d"], catch_exceptions=False)
    assert resume.exit_code == 0, resume.output
    assert str(worktree) in resume.output
    assert "reused worktree keeps its branch" in resume.output
    _assert_verified_status(worktree.name)


def test_given_pi_selector_without_record_when_migrating_then_refusal_names_it(outside_session):
    repo, _, registry, _ = outside_session
    refused = CliRunner().invoke(
        _cli_group, ["migrate-session", "missing-id", "-e", "pi", "-r", str(repo), "-t", "ada", "-y"]
    )
    assert refused.exit_code != 0
    assert "no Pi session record for 'missing-id'" in refused.output
    assert not registry.path.exists()


def test_given_pi_opened_from_another_directory_when_adopting_then_refusal_names_pid(
    outside_session, pi_record, monkeypatch
):
    repo, _, registry, _ = outside_session
    path, _ = pi_record
    process = SimpleNamespace(
        pid=123,
        info={
            "name": "node",
            "status": "sleeping",
            "cmdline": ["node", "/example/pi-coding-agent/dist/cli.js", "--session", str(path)],
        },
        cwd=lambda: str(repo),
    )
    monkeypatch.setattr(pi_adopt.psutil, "process_iter", lambda *_: iter([process]))
    refused = CliRunner().invoke(_cli_group, ["adopt-session", "pi-id", "-e", "pi", "-r", str(repo), "-m", "ada", "-y"])
    assert refused.exit_code != 0
    assert f"Pi session {path.resolve()} may be live in pid 123" in refused.output
    assert not registry.path.exists()
