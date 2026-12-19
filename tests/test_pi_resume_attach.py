"""Regression tests for resuming and attaching to live Pi sessions without forking duplicates."""

from __future__ import annotations

import json
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from conftest import make_subprocess_result, run_cli
from name_fleet import REPO, build_fleet, git

from ai_cli import config, pi_adopt, session, session_naming
from ai_cli import name_registry as reg
from ai_cli.git_repair import WorktreeSyncResult

HOST = "test-host"
STEM = f"{REPO}-tst"
LOCAL_PI = ["ai", "p", "--project-prefix", REPO, "-D"]


class _PiEnv:
    def __init__(self, fleet, repo: Path, live: list[str], *, log_dir: Path):
        self.fleet = fleet
        self.repo = repo
        self.live = live
        self.log_dir = log_dir
        self.live_pi_pids: list[int] = []
        self.attached: list[list[str]] = []
        self.new_sessions: list[list[str]] = []
        self.bare_execs: list[list[str]] = []
        self.worktree_synced = False
        self.panes_output = ""
        self.generation = ""
        self.created_name = ""

    def worktree(self, title: str) -> Path:
        path = self.repo / ".worktrees" / title
        path.mkdir(parents=True, exist_ok=True)
        return path

    def reserve(self, name: str, title: str, *, label: str | None = None) -> None:
        row = {
            "token": name,
            "kind": "session",
            "name": name,
            "label": label,
            "title": title,
            "machine": HOST,
            "repo": REPO,
            "repo_alias": REPO,
            "host_alias": "tst",
            "client": "pi",
            "source": "picked",
            "worktree": f".worktrees/{title}",
            "reserved_at": "2026-11-10T19:22:38Z",
        }
        registry = self.fleet.registry
        change = reg.Change({f"names/{name}.json": (json.dumps(row) + "\n").encode()}, f"reserve {name}")
        registry._push(registry._commit(registry.snapshot().tip, change))

    def read_launch_logs(self) -> str:
        logs = sorted(self.log_dir.glob("*.log"))
        return "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in logs)


@pytest.fixture
def pi_env(tmp_path, monkeypatch, interactive_terminal, register_repo):
    own_host_id = session_naming.host_id
    fleet = build_fleet(tmp_path, monkeypatch)
    monkeypatch.setattr(session_naming, "host_id", own_host_id)
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    repo = fleet.projects / REPO
    repo.mkdir()
    git(repo.parent, "init", "-q", "-b", "main", str(repo))
    register_repo(repo, REPO)
    monkeypatch.chdir(repo)
    live: list[str] = []
    log_dir = config.get_xdg_state_home() / "launch-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    state = _PiEnv(fleet, repo, live, log_dir=log_dir)
    real_run = subprocess.run
    real_which = shutil.which

    def fake_which(cmd: str, *args, **kwargs):
        if cmd in {"pi", "tmux"}:
            return f"/usr/bin/{cmd}"
        return real_which(cmd, *args, **kwargs)

    def fake_run(*args, **kwargs):
        command = list(args[0] if args else kwargs["args"])
        if command and Path(command[0]).name == "tmux":
            if "list-sessions" in command:
                return make_subprocess_result(0, "\n".join(live) + ("\n" if live else ""))
            if "has-session" in command:
                target = command[-1].lstrip("=").rstrip(":")
                return make_subprocess_result(0 if target in live else 1)
            if "list-panes" in command:
                if "-a" in command:
                    return make_subprocess_result(0, state.panes_output)
                target = command[command.index("-t") + 1].lstrip("=").rstrip(":") if "-t" in command else ""
                if target in live:
                    return make_subprocess_result(0, "0\n")
                return make_subprocess_result(1, "")
            if "set-option" in command and "@ai_cli_session_generation" in command:
                idx = command.index("@ai_cli_session_generation")
                state.generation = command[idx + 1]
                return make_subprocess_result(0, "")
            if "display-message" in command:
                fmt = command[-1]
                if "@ai_cli_session_generation" in fmt:
                    return make_subprocess_result(0, f"$1\t{state.created_name}\t{state.generation}\n")
                if "pane_id" in fmt:
                    return make_subprocess_result(0, "%1\n")
                return make_subprocess_result(0, "main\n")
            if "new-session" in command:
                state.new_sessions.append(command)
                if "-s" in command:
                    state.created_name = command[command.index("-s") + 1]
                return make_subprocess_result(0, "$1\n")
            return make_subprocess_result(0, "")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(pi_adopt, "find_live_pi_pids", lambda *_a, **_kw: list(state.live_pi_pids))

    def fake_handoff(program, argv):
        if program == "tmux":
            state.attached.append(list(argv))
        else:
            state.bare_execs.append(list(argv))
        raise SystemExit(0)

    def fake_create_worktree(ai_name, **_kwargs):
        wt = state.worktree(ai_name)
        return wt, False

    def fake_sync_worktree(*_args, **_kwargs):
        state.worktree_synced = True
        return WorktreeSyncResult(arm="local", process=make_subprocess_result(0, ""), stranded=None, summary="")

    patches: list[tuple[str, dict[str, Any]]] = [
        (
            "ai_cli.tmux_setup._probe_output",
            {"side_effect": lambda argv, _timeout: "tmux 3.7c" if argv[:2] == ["tmux", "-V"] else None},
        ),
        ("ai_cli.session.create_worktree", {"side_effect": fake_create_worktree}),
        ("ai_cli.session_launch.launch.sync_worktree_branch", {"side_effect": fake_sync_worktree}),
        ("ai_cli.session_launch.launch.detect_missing_tracked_symlinks", {"return_value": []}),
        ("ai_cli.session_launch.launch.detect_phantom_deleted_files", {"return_value": []}),
        ("ai_cli.session_launch.launch.repair_bare_worktree_config", {}),
        ("ai_cli.windows_ownership.repair_refused_repository", {"return_value": []}),
        ("ai_cli.canonical_worktrees.register_canonical_worktree", {"return_value": ("kept", repo / ".worktrees")}),
        ("ai_cli.session_launch.terminal._exec_handoff", {"side_effect": fake_handoff}),
        ("ai_cli.session_launch.terminal._bare_agent_handoff", {"side_effect": lambda *_a, **_kw: fake_handoff}),
        (
            "ai_cli.session_launch.terminal._exec_with_direnv",
            {"side_effect": lambda _root, cmd, handoff=None: fake_handoff(cmd[0], cmd)},
        ),
        ("ai_cli.session_launch.terminal._prepare_project_environment", {}),
        ("ai_cli.session_launch.claude_resume._resume_suspended_panes", {}),
        ("ai_cli.session_launch_state.reattach", {}),
        ("ai_cli.session_launch_state.register_launch", {}),
        ("ai_cli.session_launch_state.handoff", {"side_effect": lambda _sid, h: h}),
        ("ai_cli.session.cleanup_stale_sessions", {}),
        ("ai_cli.session_cli.services._ensure_dolt_server", {}),
        ("ai_cli.session_cli.services._ensure_wake_sidecar", {}),
        ("ai_cli.session_cli.install._launch_install_origin", {}),
        ("ai_cli.session_cli.install._sync_launch_client", {"return_value": None}),
        ("ai_cli.main._tunnel._ensure_nats_tunnel", {}),
        ("ai_cli.main._process_manager._start_stale_session_reaper_for_launch", {}),
        ("ai_cli.main._iterm2._configure_tmux_for_iterm2", {}),
        ("ai_cli.main._iterm2._rename_tmux_window", {}),
        ("ai_cli.session_launch.launch._track_launch", {}),
        ("ai_cli.stale_session_reaper.SubprocessTmuxAdapter.sessions", {"return_value": []}),
    ]

    with ExitStack() as stack:
        for target, kwargs in patches:
            stack.enter_context(patch(target, **kwargs))
        yield state


def test_given_live_remote_labelled_index_pi_session_when_resumed_locally_then_attaches_without_relaunch(pi_env):
    pi_env.worktree(f"{STEM}-pi-1")
    pi_env.live.append(f"p-r-{STEM}-pi-1")

    code, _out, err = run_cli([*LOCAL_PI, "pi-1", "-r"])

    assert code == 0, err
    assert pi_env.attached == [["tmux", "attach-session", "-t", f"p-r-{STEM}-pi-1"]]
    assert pi_env.new_sessions == []
    assert pi_env.worktree_synced is False


def test_given_live_remote_labelled_human_pi_session_when_reattached_by_name_then_attaches_without_relaunch(pi_env):
    pi_env.reserve("ada", f"{STEM}-review-ada", label="review")
    pi_env.worktree(f"{STEM}-review-ada")
    pi_env.live.append(f"p-r-{STEM}-review-ada")

    code, _out, err = run_cli([*LOCAL_PI, "ada"])

    assert code == 0, err
    assert pi_env.attached == [["tmux", "attach-session", "-d", "-t", f"p-r-{STEM}-review-ada"]]
    assert pi_env.new_sessions == []
    assert pi_env.worktree_synced is False


def test_given_live_remote_labelled_human_pi_session_when_resumed_with_flag_by_name_then_attaches_directly(pi_env):
    pi_env.reserve("ada", f"{STEM}-review-ada", label="review")
    pi_env.worktree(f"{STEM}-review-ada")
    pi_env.live.append(f"p-r-{STEM}-review-ada")

    code, _out, err = run_cli([*LOCAL_PI, "ada", "-r"])

    assert code == 0, err
    assert pi_env.attached == [["tmux", "attach-session", "-t", f"p-r-{STEM}-review-ada"]]
    assert pi_env.new_sessions == []
    assert pi_env.worktree_synced is False


def test_given_live_pi_tmux_session_when_launched_bare_then_attaches_instead_of_forking(pi_env):
    pi_env.reserve("ada", f"{STEM}-ada")
    pi_env.worktree(f"{STEM}-ada")
    pi_env.live.append(f"p-r-{STEM}-ada")
    pi_env.live_pi_pids = [4242]

    code, _out, err = run_cli([*LOCAL_PI, "ada", "-b"])

    assert code == 0, err
    assert pi_env.attached == [["tmux", "attach-session", "-d", "-t", f"p-r-{STEM}-ada"]]
    assert pi_env.bare_execs == []
    assert pi_env.new_sessions == []
    assert pi_env.worktree_synced is False


def test_given_live_bare_pi_process_when_launched_bare_then_refuses_in_output_and_log(pi_env):
    pi_env.reserve("ada", f"{STEM}-ada")
    wt = pi_env.worktree(f"{STEM}-ada")
    pi_env.live_pi_pids = [4242]

    code, _out, err = run_cli([*LOCAL_PI, "ada", "-b"])

    assert code == 1
    assert pi_env.bare_execs == []
    assert pi_env.new_sessions == []
    assert pi_env.worktree_synced is False
    for text in (err, pi_env.read_launch_logs()):
        assert f"Pi session '{STEM}-ada' is already running (pid 4242)" in text
        assert str(wt) in text
        assert "Launch aborted to avoid starting a duplicate Pi process" in text


def test_given_live_pi_in_other_tmux_session_when_launched_then_refuses_naming_tmux_session_and_pid(
    pi_env, monkeypatch
):
    pi_env.reserve("ada", f"{STEM}-ada")
    wt = pi_env.worktree(f"{STEM}-ada")
    pi_env.panes_output = "c-other-1\t3000\n"
    pi_env.live_pi_pids = [4242]
    fake_proc = MagicMock()
    fake_proc.parents.return_value = [SimpleNamespace(pid=3000)]
    monkeypatch.setattr("psutil.Process", lambda _pid: fake_proc)

    code, _out, err = run_cli([*LOCAL_PI, "ada"])

    assert code == 1
    assert pi_env.new_sessions == []
    assert pi_env.worktree_synced is False
    for text in (err, pi_env.read_launch_logs()):
        assert "pid 4242" in text
        assert str(wt) in text
        assert "c-other-1" in text
        assert "tmux attach -t c-other-1" in text


def test_given_no_live_pi_session_when_launched_then_starts_fresh_tmux_session(pi_env):
    pi_env.reserve("ada", f"{STEM}-ada")
    pi_env.worktree(f"{STEM}-ada")

    code, _out, err = run_cli([*LOCAL_PI, "ada"])

    assert code == 0, err
    assert len(pi_env.new_sessions) == 1
    assert f"p-{STEM}-ada" in pi_env.new_sessions[0]
    assert pi_env.attached == [["tmux", "attach-session", "-d", "-t", "$1"]]


def test_given_live_pi_process_matching_cwd_or_name_when_find_live_pi_pids_runs_then_returns_matching_pids(
    tmp_path, monkeypatch
):
    ws = tmp_path / "wt"
    ws.mkdir()
    other = tmp_path / "other"
    other.mkdir()

    def make_proc(pid: int, name: str, cmdline: list[str], cwd: Path, status: str = "running"):
        proc = MagicMock()
        proc.pid = pid
        proc.status.return_value = status
        proc.name.return_value = name
        proc.cmdline.return_value = cmdline
        proc.cwd.return_value = str(cwd)
        return proc

    procs = [
        make_proc(101, "node", ["node", "/opt/lib/pi-coding-agent/cli.js", "--continue"], ws),
        make_proc(102, "pi", ["pi", "--continue", "--name", "myrepo-tst-ada"], other),
        make_proc(103, "pi", ["pi", "--continue", "--name", "myrepo-tst-other"], other),
        make_proc(104, "python", ["python", "script.py"], ws),
        make_proc(105, "pi", ["pi", "--continue"], ws, status="zombie"),
    ]
    monkeypatch.setattr(pi_adopt.psutil, "process_iter", lambda: iter(procs))

    assert pi_adopt.find_live_pi_pids(ws, session_name="myrepo-tst-ada") == [101, 102]


def test_given_labelled_index_remote_slot_when_resolve_session_runs_locally_then_returns_remote_session():
    has_session = make_subprocess_result(1, "")
    list_sessions = make_subprocess_result(0, "p-r-myrepo-tst-pi-1\n")
    with patch("subprocess.run", side_effect=[has_session, list_sessions]):
        assert session.resolve_session("p-myrepo-tst-", "pi-1") == "p-r-myrepo-tst-pi-1"


def test_given_ambiguous_case_variants_when_resolve_session_runs_then_raises_ambiguity():
    has_session = make_subprocess_result(1, "")
    list_sessions = make_subprocess_result(0, "p-myrepo-pi-1\np-MYREPO-pi-1\n")
    with patch("subprocess.run", side_effect=[has_session, list_sessions]):
        with pytest.raises(session.SessionSlotAmbiguityError, match="ambiguous existing sessions"):
            session.resolve_session("p-MyRepo-", "pi-1")
