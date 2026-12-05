import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from ai_cli import adopt_migrate, config, name_registry, session, session_migrate, session_naming
from ai_cli.main import _cli_group
from ai_cli.name_sqlite import SqliteRegistry
from ai_cli.session_adopt import AdoptionError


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

    repeated = _run("migrate-session", repo, "--yes")
    assert repeated.exit_code == 0, repeated.output
    assert issues["issue-1"]["assignee"] == worktree.name
    assert set(session.registered_worktrees(repo)) == {repo, worktree}
