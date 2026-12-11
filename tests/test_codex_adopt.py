import json
import sqlite3
import subprocess
from types import SimpleNamespace

import portalocker
import pytest
from click.testing import CliRunner

from ai_cli import codex_adopt, codex_session, config, main, name_registry, session, session_migrate, session_naming
from ai_cli.launch_reporter import LaunchReporter
from ai_cli.name_sqlite import SqliteRegistry
from ai_cli.session_clients import PRESENT
from ai_cli.session_launch import engine_command as launch_engine_command
from ai_cli.session_launch import identity as launch_identity

THREAD = "11111111-2222-4333-8444-555555555555"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OLD_NAME = "example thread"


@pytest.fixture
def external_codex(tmp_path, monkeypatch, register_repo):
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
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
    repo = (tmp_path / "myrepo").resolve()
    subprocess.run(["git", "clone", "-q", str(seed), str(repo)], check=True)
    register_repo(repo, "myrepo")
    outside = (tmp_path / "documents").resolve()
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert session.detect_repo_root() is None

    home = tmp_path / "codex"
    folder = home / "sessions" / "2026" / "12" / "05"
    folder.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    monkeypatch.setattr(config, "_get_projects_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: tmp_path / "state")
    monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "tst")
    registry = SqliteRegistry(tmp_path / "registry" / "names.sqlite")
    monkeypatch.setattr(name_registry, "discover", lambda: name_registry.Discovery(registry))
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    monkeypatch.setattr(session_migrate, "_tmux_names", list)

    processes = []
    monkeypatch.setattr("psutil.process_iter", lambda *args, **kwargs: iter(processes))
    return SimpleNamespace(
        home=home,
        outside=outside,
        repo=repo,
        worktree=repo / ".worktrees" / "myrepo-tst-ada",
        registry=registry,
        rollout=folder / f"rollout-2026-12-05T00-00-00-{THREAD}.jsonl",
        index=home / "session_index.jsonl",
        db=home / "state_5.sqlite",
        processes=processes,
    )


def _write_rollout(env, launcher):
    rows = [
        {
            "type": "session_meta",
            "payload": {
                "id": THREAD,
                "cwd": str(env.outside),
                "originator": {
                    "cli": "codex_cli_rs",
                    "desktop": "Codex Desktop",
                    "remote": "codex_cli_rs",
                }[launcher],
                "source": "vscode" if launcher != "cli" else "cli",
            },
        },
        {"type": "turn_context", "payload": {"cwd": str(env.outside / "notes")}},
        {"type": "response_item", "payload": {"text": str(env.outside)}},
    ]
    env.rollout.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _index_entry(thread, title):
    return json.dumps({"id": thread, "thread_name": title, "updated_at": "2026-12-05T00:00:00Z"}) + "\n"


def _run(env, command="migrate-session", selector=THREAD, *flags):
    name_option = "--to-name" if command == "migrate-session" else "--name"
    return CliRunner().invoke(
        main._cli_group,
        [command, selector, "--repo", str(env.repo), "--engine", "cx", name_option, "ada", *flags],
        catch_exceptions=False,
    )


@pytest.mark.parametrize("command", ["adopt-session", "migrate-session"])
@pytest.mark.parametrize("launcher", ["cli", "desktop", "remote"])
def test_given_codex_outside_git_when_transferred_then_the_same_thread_resumes(external_codex, command, launcher):
    env = external_codex
    _write_rollout(env, launcher)
    selector = THREAD
    if launcher == "cli":
        env.index.write_text(_index_entry(THREAD, OLD_NAME), encoding="utf-8")
        selector = OLD_NAME
    elif launcher == "desktop":
        with sqlite3.connect(env.db) as db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, name TEXT)")
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, NULL)", (THREAD, str(env.rollout), str(env.outside), OLD_NAME)
            )
        selector = OLD_NAME

    preview = _run(env, command, selector, "--dry-run")
    assert preview.exit_code == 0, preview.output
    assert str(env.rollout) in preview.output
    assert not env.worktree.exists()
    assert not env.registry.path.exists()

    result = _run(env, command, selector, "--yes")
    assert result.exit_code == 0, result.output
    assert env.worktree in session.registered_worktrees(env.repo)
    title = env.registry.inspect().rows["ada"]["title"]
    assert title == env.worktree.name
    rows = [json.loads(line) for line in env.rollout.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["payload"]["cwd"] == str(env.worktree)
    assert rows[1]["payload"]["cwd"] == str(env.worktree / "notes")
    assert rows[2]["payload"]["text"] == str(env.outside)
    assert codex_session._client().probe_thread(env.worktree, THREAD).state == PRESENT
    resume = launch_identity._resolve_resume_target(
        "cx", "myrepo-tst", None, "ada", is_remote=False, bare=True, repo_root=env.repo, reporter=LaunchReporter()
    )
    assert resume.title == title
    assert launch_engine_command._bare_engine_command("cx", resume.title, env.worktree, None, "", [], resume=True) == [
        "codex",
        "--dangerously-bypass-approvals-and-sandbox",
        "resume",
        THREAD,
    ]
    if launcher == "desktop":
        with sqlite3.connect(env.db) as db:
            assert db.execute("SELECT cwd, name FROM threads WHERE id = ?", (THREAD,)).fetchone() == (
                str(env.worktree),
                title,
            )
    before = [(p.stat().st_ino, p.stat().st_mtime_ns) for p in (env.rollout, env.index)]
    runner = CliRunner()
    status = runner.invoke(main._cli_group, ["migrate-session", "--status", title], catch_exceptions=False)
    assert status.exit_code == 0, status.output
    assert "verified finished" in status.output
    full = runner.invoke(main._cli_group, ["migrate-session", "--status", "--all", title], catch_exceptions=False)
    assert full.exit_code == 0, full.output
    assert "complete" in full.output
    repeated = _run(env, command, selector, "--yes")
    assert repeated.exit_code == 0, repeated.output
    assert [(p.stat().st_ino, p.stat().st_mtime_ns) for p in (env.rollout, env.index)] == before


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing", f"missing Codex rollout for {THREAD}"),
        ("ambiguous", f"ambiguous Codex name {OLD_NAME!r}"),
        ("live", "Codex writer PID 123 is still live"),
    ],
)
def test_given_unproven_codex_thread_when_migrating_then_refusal_names_the_blocker(external_codex, case, reason):
    env = external_codex
    selector = THREAD
    if case == "ambiguous":
        env.index.write_text(_index_entry(THREAD, OLD_NAME) + _index_entry(OTHER, OLD_NAME), encoding="utf-8")
        selector = OLD_NAME
    if case == "live":
        import psutil

        _write_rollout(env, "remote")
        env.processes.append(
            SimpleNamespace(
                pid=123, info={"name": "codex", "username": psutil.Process().username(), "status": "sleeping"}
            )
        )

    result = _run(env, "migrate-session", selector, "--yes")
    assert result.exit_code != 0
    assert reason in result.output
    assert not env.worktree.exists()
    assert not env.registry.path.exists()


def test_given_codex_adoption_interrupted_after_repointing_when_retried_then_the_original_name_still_selects_it(
    external_codex, monkeypatch
):
    env = external_codex
    _write_rollout(env, "cli")
    env.index.write_text(_index_entry(THREAD, OLD_NAME), encoding="utf-8")
    write = codex_adopt._write_migration_file

    def unavailable(path, data, **kwargs):
        if path == env.index:
            raise OSError("index unavailable")
        write(path, data, **kwargs)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(codex_adopt, "_write_migration_file", unavailable)
        partial = _run(env, "migrate-session", OLD_NAME, "--yes")
    assert partial.exit_code != 0
    assert "index unavailable" in partial.output
    assert env.worktree in session.registered_worktrees(env.repo)
    assert codex_session._client().probe_thread(env.worktree, THREAD).state == PRESENT

    repeated = _run(env, "migrate-session", OLD_NAME, "--yes")
    assert repeated.exit_code == 0, repeated.output
    assert codex_session.find_thread(env.worktree.name) == THREAD


def test_given_a_held_native_writer_lock_when_migrating_then_refusal_identifies_the_thread(external_codex):
    env = external_codex
    _write_rollout(env, "remote")
    lock = env.home / "thread-writer-locks" / f"{THREAD}.lock"
    lock.parent.mkdir()
    with portalocker.Lock(str(lock), mode="a"):
        refusal = _run(env, "migrate-session", THREAD, "--yes")
    assert refusal.exit_code != 0
    assert f"Codex thread {THREAD} is still live; writer lock is held at {lock}" in refusal.output
    assert not env.registry.path.exists()
