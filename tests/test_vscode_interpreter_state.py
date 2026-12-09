"""Regression tests for VS Code per-folder Python interpreter state on migration and reap."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from ai_cli import session_migrate as sm
from ai_cli import session_migrate_references as refs
from ai_cli import session_retire as retire
from ai_cli import vscode_interpreter_state as vscode


def _seed_vscdb(storage_root: Path, workspace_hash: str, items: dict[str, object]) -> Path:
    db = storage_root / workspace_hash / "state.vscdb"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    try:
        con.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        for key, value in items.items():
            encoded = value if isinstance(value, (str, bytes)) else json.dumps(value)
            con.execute("INSERT INTO ItemTable (key, value) VALUES (?, ?)", (key, encoded))
        con.commit()
    finally:
        con.close()
    return db


def _read_vscdb_json(db: Path, key: str) -> dict:
    con = sqlite3.connect(str(db))
    try:
        raw = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()[0]
    finally:
        con.close()
    return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)


def _storage_root_for_current_os(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    if vscode.sys.platform == "darwin":
        root = home / "Library" / "Application Support" / "Code" / "User" / "workspaceStorage"
    elif vscode.sys.platform == "win32":
        root = home / "AppData" / "Roaming" / "Code" / "User" / "workspaceStorage"
    else:
        root = home / ".config" / "Code" / "User" / "workspaceStorage"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_retireable_repo(tmp_path: Path, session_name: str) -> tuple[Path, Path]:
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
    repo = tmp_path / "myproject"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
    wt = repo / ".worktrees" / session_name
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", f"wt-{session_name}", str(wt), "origin/main"],
        check=True,
        capture_output=True,
    )
    return repo, wt


def test_given_platform_roots_when_resolved_then_macos_linux_and_windows_paths_are_discovered(tmp_path, monkeypatch):
    mac_root = tmp_path / "mac" / "Library" / "Application Support" / "Code" / "User" / "workspaceStorage"
    mac_root.mkdir(parents=True)
    assert vscode.workspace_storage_roots(home=tmp_path / "mac", platform="darwin") == [mac_root]

    linux_xdg = tmp_path / "xdg"
    linux_root = linux_xdg / "Code" / "User" / "workspaceStorage"
    linux_root.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(linux_xdg))
    assert vscode.workspace_storage_roots(home=tmp_path / "linux", platform="linux") == [linux_root]

    win_appdata = tmp_path / "appdata"
    win_root = win_appdata / "Code" / "User" / "workspaceStorage"
    win_root.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(win_appdata))
    assert vscode.workspace_storage_roots(home=tmp_path / "win", platform="win32") == [win_root]


def test_given_moved_agent_worktree_when_migrate_references_sweep_runs_then_vscode_selection_is_rewritten(
    tmp_path, monkeypatch
):
    repo = tmp_path / "myproject"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    old_wt = repo / ".worktrees" / "session-old"
    new_wt = repo / ".worktrees" / "session-new"
    new_wt.mkdir(parents=True)
    new_leaf = repo / ".worktrees" / "session-new-agents" / "worker-1"
    new_leaf.mkdir(parents=True)
    old_python = str(repo / ".worktrees" / "session-old-agents" / "worker-1" / ".venv" / "bin" / "python")
    new_python = str(new_leaf / ".venv" / "bin" / "python")
    other_python = str(tmp_path / "other-project" / ".venv" / "bin" / "python")

    storage = _storage_root_for_current_os(tmp_path, monkeypatch)
    db = _seed_vscdb(
        storage,
        "ws-1",
        {
            "ms-python.python": {
                f"WORKSPACE_FOLDER_INTERPRETER_PATH_{repo}": old_python,
                "userSelectedEnvPath": old_python,
                "WORKSPACE_FOLDER_INTERPRETER_PATH_/other": other_python,
            },
            "ms-python.vscode-python-envs": {
                "ms-python.vscode-python-envs:venv:WORKSPACE_SELECTED": {
                    str(repo): old_python,
                    "/other": other_python,
                }
            },
        },
    )
    monkeypatch.setattr(vscode, "is_vscode_running", lambda: False)
    result = sm.MigrationResult(old="session-old", new="session-new", old_worktree=old_wt, new_worktree=new_wt)

    refs.sweep(result, repo)

    assert result.references_left == []
    assert any("rewrote" in note and str(db) in note for note in result.reference_notes)
    python_data = _read_vscdb_json(db, "ms-python.python")
    assert python_data[f"WORKSPACE_FOLDER_INTERPRETER_PATH_{repo}"] == new_python
    assert python_data["userSelectedEnvPath"] == new_python
    assert python_data["WORKSPACE_FOLDER_INTERPRETER_PATH_/other"] == other_python
    envs_data = _read_vscdb_json(db, "ms-python.vscode-python-envs")
    assert envs_data["ms-python.vscode-python-envs:venv:WORKSPACE_SELECTED"][str(repo)] == new_python
    assert envs_data["ms-python.vscode-python-envs:venv:WORKSPACE_SELECTED"]["/other"] == other_python


def test_given_vscode_running_when_migrate_references_sweep_runs_then_write_is_refused_and_reported(
    tmp_path, monkeypatch, caplog
):
    repo = tmp_path / "myproject"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    old_wt = repo / ".worktrees" / "session-old"
    new_wt = repo / ".worktrees" / "session-new"
    new_wt.mkdir(parents=True)
    old_python = str(old_wt / ".venv" / "bin" / "python")

    storage = _storage_root_for_current_os(tmp_path, monkeypatch)
    db = _seed_vscdb(
        storage,
        "ws-running",
        {"ms-python.python": {f"WORKSPACE_FOLDER_INTERPRETER_PATH_{repo}": old_python}},
    )
    monkeypatch.setattr(vscode, "is_vscode_running", lambda: True)
    result = sm.MigrationResult(old="session-old", new="session-new", old_worktree=old_wt, new_worktree=new_wt)

    with caplog.at_level("WARNING", logger=vscode.LOGGER.name):
        refs.sweep(result, repo)

    assert len(result.references_left) == 1
    leftover = result.references_left[0]
    assert str(db) in leftover
    assert "VS Code is running" in leftover
    assert "ai migrate-session --finish" in leftover
    assert any("VS Code is running" in rec.getMessage() for rec in caplog.records)
    assert _read_vscdb_json(db, "ms-python.python")[f"WORKSPACE_FOLDER_INTERPRETER_PATH_{repo}"] == old_python


@pytest.mark.parametrize("lock_mode", ["BEGIN IMMEDIATE", "BEGIN EXCLUSIVE"])
def test_given_locked_state_vscdb_when_rewriting_then_write_is_refused_and_reported(tmp_path, lock_mode):
    old_wt = tmp_path / "repo" / ".worktrees" / "session-old"
    new_wt = tmp_path / "repo" / ".worktrees" / "session-new"
    new_wt.mkdir(parents=True)
    old_python = str(old_wt / ".venv" / "bin" / "python")
    storage = tmp_path / "workspaceStorage"
    db = _seed_vscdb(
        storage,
        "ws-locked",
        {"ms-python.python": {"userSelectedEnvPath": old_python}},
    )

    locker = sqlite3.connect(str(db), isolation_level=None)
    try:
        locker.execute(lock_mode)
        notes, leftovers = vscode.rewrite_moved_worktrees(
            [(old_wt, new_wt)],
            storage_roots=[storage],
            vscode_running=lambda: False,
        )
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    assert notes == []
    assert len(leftovers) == 1
    assert str(db) in leftovers[0]
    assert "write refused" in leftovers[0]
    assert _read_vscdb_json(db, "ms-python.python")["userSelectedEnvPath"] == old_python


def test_given_missing_destination_leaf_when_rewriting_then_leftover_is_reported_without_rewriting(tmp_path):
    repo = tmp_path / "myproject"
    old_agents = repo / ".worktrees" / "session-old-agents"
    new_agents = repo / ".worktrees" / "session-new-agents"
    new_agents.mkdir(parents=True)
    old_python = str(old_agents / "reaped-leaf" / ".venv" / "bin" / "python")
    storage = tmp_path / "workspaceStorage"
    db = _seed_vscdb(
        storage,
        "ws-reaped-leaf",
        {"ms-python.python": {"userSelectedEnvPath": old_python}},
    )

    notes, leftovers = vscode.rewrite_moved_worktrees(
        [(old_agents, new_agents)],
        storage_roots=[storage],
        vscode_running=lambda: False,
    )

    assert notes == []
    assert len(leftovers) == 1
    assert "removed worktree" in leftovers[0]
    assert "Python: Select Interpreter" in leftovers[0]
    assert _read_vscdb_json(db, "ms-python.python")["userSelectedEnvPath"] == old_python


def test_given_vscode_selection_in_retired_worktree_when_retire_session_runs_then_warning_is_reported(
    tmp_path, monkeypatch, caplog
):
    repo, wt = _make_retireable_repo(tmp_path, "session-retire-1")
    stale_python = str(wt.resolve() / ".venv" / "bin" / "python")
    storage = _storage_root_for_current_os(tmp_path, monkeypatch)
    db = _seed_vscdb(
        storage,
        "ws-retire",
        {
            "ms-python.python": {
                f"WORKSPACE_FOLDER_INTERPRETER_PATH_{repo}": stale_python,
                "userSelectedEnvPath": stale_python,
            }
        },
    )
    claude_home = tmp_path / "claude"
    state_dir = tmp_path / "state"
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()

    with caplog.at_level("WARNING", logger=vscode.LOGGER.name):
        dry = retire.retire_session(
            repo,
            "session-retire-1",
            dry_run=True,
            claude_home=claude_home,
            state_dir=state_dir,
            proc_dir=proc_dir,
            tmux_names=list,
            config={},
        )
        real = retire.retire_session(
            repo,
            "session-retire-1",
            dry_run=False,
            claude_home=claude_home,
            state_dir=state_dir,
            proc_dir=proc_dir,
            tmux_names=list,
            config={},
        )

    assert not wt.exists()
    for outcome in (dry, real):
        assert len(outcome.warnings) == 2
        assert all(str(db) in warning for warning in outcome.warnings)
        assert all(stale_python in warning for warning in outcome.warnings)
        assert all("Python: Select Interpreter" in warning for warning in outcome.warnings)
    assert any(stale_python in rec.getMessage() for rec in caplog.records)
    assert _read_vscdb_json(db, "ms-python.python")["userSelectedEnvPath"] == stale_python
