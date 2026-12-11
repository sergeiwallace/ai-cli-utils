"""A recorded migration must protect both histories and explain any refusal across the remote handoff."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from conftest import remote_allocation_reply, run_cli, snapshot_tree
from posix_shell import bash, require_bash
from test_remote_refusal_visible import _nats
from test_session_migrate import NEW, OLD, UUID, _git, _migrate
from test_session_migrate_on_launch import FINISH, _launch
from test_session_migrate_on_launch import migrated as migrated
from test_session_migrate_on_launch import slot as slot

from ai_cli.cc_migrate import cc_project_dir
from ai_cli.session_launch.remote import _REMOTE_SHELL_PROBE_CMD
from ai_cli.session_migrate import MIGRATION_ARCHIVE, _record_migration


def test_given_disjoint_projects_and_a_nested_worktree_when_launched_then_it_finishes_and_starts(slot):
    repo, old_worktree, old_project = slot["repo"], slot["wt"], slot["project"]
    new_worktree = repo / ".worktrees" / NEW
    new_project = cc_project_dir(new_worktree, slot["claude"])
    _git("add", "uncommitted.txt", cwd=old_worktree)
    _git("commit", "-qm", "save work", cwd=old_worktree)
    tip = _git("rev-parse", "HEAD", cwd=old_worktree).strip()
    _record_migration(slot["state"], OLD, NEW, repo, new_worktree)
    _git("worktree", "add", "-q", str(new_worktree), "-b", f"wt-{NEW}", tip, cwd=repo)
    _git("worktree", "move", str(old_worktree), str(new_worktree), cwd=repo)
    nested = new_worktree / OLD
    assert nested.is_dir()

    archive = old_project / f"{UUID}.jsonl.zst"
    (old_project / f"{UUID}.jsonl").rename(archive)
    archive.write_bytes(b"archived history")
    fresh = "4a4a4a4a-0000-4000-8000-000000000004"
    new_project.mkdir()
    (new_project / f"{fresh}.jsonl").write_bytes(b'{"type":"user","message":"new history"}\n')
    (new_project / fresh).mkdir()
    (new_project / fresh / "sidecar").write_bytes(b"new sidecar")

    code, out, err, launched = _launch(slot, None, "--is-remote", "-p", "myrepo")

    assert code == 0, out + err
    assert [launch["ai_name"] for launch in launched] == [NEW]
    assert any(row.get("finished") for row in launched[0]["ledger"])
    assert not old_project.exists()
    assert not nested.exists()
    assert _git("rev-parse", f"refs/preserved/migrate-session/wt-{OLD}", cwd=repo).strip() == tip
    assert (new_project / archive.name).read_bytes() == b"archived history"
    assert (new_project / UUID / "subagents" / "agent-1.jsonl").is_file()
    assert (new_project / "memory" / "MEMORY.md").read_text() == "# slot memory\n"
    assert (new_project / fresh / "sidecar").read_bytes() == b"new sidecar"
    transcript = new_project / f"{fresh}.jsonl"
    assert transcript.read_bytes() == b'{"type":"user","message":"new history"}\n'
    before = transcript.stat()
    code, out, err, _ = _launch(slot, None, "--is-remote", "-p", "myrepo")
    assert code == 0, out + err
    assert (transcript.stat().st_ino, transcript.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_given_identical_entries_and_append_only_series_when_finished_then_it_preserves_both_histories(migrated):
    old_project = migrated["project"]
    new_project = cc_project_dir(migrated["repo"] / ".worktrees" / NEW, migrated["claude"])
    filename = f"{UUID}.jsonl"
    old_project.mkdir()
    shutil.copy2(new_project / filename, old_project / filename)
    duplicate = new_project / filename
    before = duplicate.stat()
    for project, data in ((old_project, b'{"event":"old"}'), (new_project, b'{"event":"new"}\n')):
        series = project / "history" / "session.jsonl"
        series.parent.mkdir()
        series.write_bytes(data)

    code, out, err = _migrate(migrated["repo"], "--finish", "-y")

    assert code == 0, out + err
    assert not old_project.exists()
    assert (new_project / "history" / "session.jsonl").read_bytes() == b'{"event":"old"}\n{"event":"new"}\n'
    assert (duplicate.stat().st_ino, duplicate.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_given_a_conflict_after_disjoint_entries_when_finished_then_neither_directory_changes(migrated):
    old_project = migrated["project"]
    new_project = cc_project_dir(migrated["repo"] / ".worktrees" / NEW, migrated["claude"])
    old_project.mkdir()
    (old_project / "a-old-only").write_bytes(b"move candidate")
    (old_project / "z-conflict").write_bytes(b"old value")
    (new_project / "z-conflict").write_bytes(b"new value")
    paths = old_project, new_project
    before = {path: (snapshot_tree(path), path.stat().st_mtime_ns) for path in paths}

    code, out, err = _migrate(migrated["repo"], "--finish", "-y")

    assert code == 2, out + err
    assert str(old_project / "z-conflict") in out + err
    assert str(new_project / "z-conflict") in out + err
    assert {path: (snapshot_tree(path), path.stat().st_mtime_ns) for path in paths} == before


@pytest.mark.parametrize("duplicate", ["old-empty", "new-empty", "identical"])
def test_given_redundant_project_directories_when_migrated_session_launches_then_history_is_preserved(
    migrated, duplicate
):
    old_project = migrated["project"]
    new_project = cc_project_dir(migrated["repo"] / ".worktrees" / NEW, migrated["claude"])
    transcript = new_project / f"{UUID}.jsonl"
    before = transcript.read_bytes()
    if duplicate == "identical":
        shutil.copytree(new_project, old_project)
    elif duplicate == "new-empty":
        new_project.rename(old_project)
        new_project.mkdir()
    else:
        old_project.mkdir()

    code, out, err, launched = _launch(migrated)

    assert code == 0, out + err
    assert [launch["ai_name"] for launch in launched] == [NEW]
    assert transcript.read_bytes() == before
    assert not old_project.exists()
    redundant_name = new_project.name if duplicate == "new-empty" else old_project.name
    (backup,) = (migrated["state"] / MIGRATION_ARCHIVE).glob(f"*/*/project-dir/{redundant_name}")
    if duplicate == "identical":
        assert (backup / transcript.name).read_bytes() == before
    else:
        assert list(backup.iterdir()) == []
    kept = transcript.stat()
    code, out, err, _ = _launch(migrated)
    assert code == 0, out + err
    assert (transcript.stat().st_ino, transcript.stat().st_mtime_ns) == (kept.st_ino, kept.st_mtime_ns)


def test_given_different_project_histories_when_remote_session_launches_then_it_refuses_with_the_repair_command(
    migrated,
):
    old_project = migrated["project"]
    new_project = cc_project_dir(migrated["repo"] / ".worktrees" / NEW, migrated["claude"])
    shutil.copytree(new_project, old_project)
    old_transcript = old_project / f"{UUID}.jsonl"
    old_transcript.write_bytes(old_transcript.read_bytes().replace(b"custom-title", b"customTitleX", 1))
    old_text, new_text = old_transcript.read_bytes(), (new_project / old_transcript.name).read_bytes()
    assert old_text != new_text

    code, out, err, launched = _launch(migrated, None, "--is-remote", "-p", "myrepo")

    assert code == 78, out + err
    assert launched == []
    assert "both project directories exist" in err
    assert "reconcile" in err
    assert f"{FINISH} {migrated['repo']}" in err
    assert old_transcript.read_bytes() == old_text
    assert (new_project / old_transcript.name).read_bytes() == new_text


@pytest.mark.skipif(sys.platform == "win32" or bash() is None, reason="runs the generated remote shell wrapper")
@pytest.mark.parametrize(
    ("transport", "vpn", "relay_status"),
    [("mosh", True, True), ("mosh", True, False), ("mosh", False, False), ("ssh", False, True)],
)
def test_given_a_remote_migration_refusal_when_transport_ends_then_cli_reports_one_intact_error(
    tmp_path, monkeypatch, transport, vpn, relay_status
):
    reason = (
        "migrate: Error: both project directories exist; reconcile them, then run "
        "`ai migrate-session session-1 session-2 --finish -r /home/user/myproject`"
    )
    remote_ai = tmp_path / "ai"
    remote_ai.write_text(
        "#!/bin/sh\n"
        'if [ -n "${AI_CLI_REMOTE_DIAGNOSTIC_FILE:-}" ]; then\n'
        f'  printf "%s\\n" {shlex.quote(reason)} >> "$AI_CLI_REMOTE_DIAGNOSTIC_FILE"\n'
        "fi\n"
        'printf "stdout line\\n"\n'
        '(printf "Error: both project direc" >&2; printf "inserted stdout"; printf "tories exist\\n" >&2) >&2\n'
        "exit 78\n",
        encoding="utf-8",
    )
    remote_ai.chmod(0o700)
    remote_env = {**os.environ, "HOME": str(tmp_path), "PATH": str(tmp_path) + os.pathsep + os.defpath}
    shell = require_bash()
    real_run, real_popen = subprocess.run, subprocess.Popen
    dials = []

    def run(command, *args, **kwargs):
        if command[0] == "ssh":
            if command[-1] == _REMOTE_SHELL_PROBE_CMD:
                return subprocess.CompletedProcess(command, 0, stdout=f"{shell}\n", stderr="")
            if reply := remote_allocation_reply(command):
                return reply
            if "ai update" in command[-1]:
                return subprocess.CompletedProcess(command, 0, stdout="current", stderr="")
            if "diagnostic_file=" in command[-1]:
                return real_run([shell, "-c", command[-1]], *args, **kwargs, env=remote_env)
        if command[:3] == ["ai", "internal", "cleanup-session-files"]:
            return subprocess.CompletedProcess(command, 0)
        return real_run(command, *args, **kwargs)

    def dial(command):
        dials.append(command[0])
        if len(dials) > 1:
            pytest.fail("a migration refusal must never be retried")
        wrapper = command[-1] if command[0] == "mosh" else shlex.split(command[-1])[-1]
        returncode = real_run(
            [shell, "-c", wrapper], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, env=remote_env, timeout=10
        ).returncode
        return returncode if relay_status else 0

    def popen(command, *args, **kwargs):
        if command[0] in ("ssh", "mosh"):
            result = dial(command)
            child = MagicMock(pid=1, returncode=result, poll=lambda: result)
            child.wait.return_value = result
            child.__enter__.return_value = child
            return child
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr("ai_cli.session.get_project_prefix", lambda: "myproject")
    monkeypatch.setattr("ai_cli.config.resolve_project_prefix_by_name", lambda _project: "myproject")
    monkeypatch.setattr("ai_cli.transport._is_vpn_active", lambda *_args: vpn)
    monkeypatch.setattr("ai_cli.transport._ensure_vpn_watcher", lambda _config: None)
    monkeypatch.setattr("ai_cli.session_launch.launch._track_launch", lambda *_args, **_kwargs: None)
    with (
        patch("ai_cli.messaging.NATSClient", return_value=_nats()),
        patch("subprocess.run", side_effect=run),
        patch("subprocess.Popen", side_effect=popen),
    ):
        code, out, err = run_cli(
            ["ai", "c", "1", "-p", "myproject", "-R"],
            config={"remote": {"host": "example.com", "user": "user", "transport": transport}},
        )

    assert code == 78, out + err
    assert dials == ["ssh" if vpn or transport == "ssh" else "mosh"]
    assert err.count(reason) == 1
    assert "refused to launch" in err
    assert "inserted stdout" not in err
    assert "Remote command error" not in err
