"""``-t/--probe`` launches a throwaway session that nothing treats as a canonical session home.

A probe or test session launched as an ordinary ``ai c`` slot used to be indistinguishable
from a real one: it reserved a first name in the shared registry, its worktree under
``<repo>/.worktrees/`` was recorded in the canonical-worktree registry (which deletion
guards read as "never reap this"), and its run-state row carried a boot recipe that
``ai sessions relaunch --boot`` replays after every restart.

Every test here runs a command line through ``cli()`` against a real name registry (a
bare git remote), a real git repository with an ``origin``, the real canonical-worktree
registry and the real session registry (both redirected per test by conftest), with tmux
and the engine faked at the process boundary. The launch is bare (``-b``), so it ends in
``_exec_with_direnv``, after every write a launch makes.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from conftest import make_subprocess_result, run_cli
from name_fleet import REPO, build_fleet, git
from test_cli import tmux_available  # noqa: F401

from ai_cli import iterm2_restore, session, session_naming
from ai_cli import session_registry as registry
from ai_cli import session_run_state as run_state
from ai_cli.canonical_worktrees import get_canonical_worktree_registry_path

STEM = f"{REPO}-tst"
TMUX_LAUNCH = ["ai", "c", "--project-prefix", REPO, "-D"]
LAUNCH = [*TMUX_LAUNCH, "-b"]


class Env:
    def __init__(self, fleet, repo):
        self.fleet = fleet
        self.repo = repo
        self.started: list[tuple[Path, list[str]]] = []
        self.live: list[str] = []
        self.attached: list[list[str]] = []
        self.tracked: list[str] = []

    def canonical_paths(self) -> list[str]:
        path = get_canonical_worktree_registry_path()
        if not path.exists():
            return []
        return [entry["path"] for entry in json.loads(path.read_text(encoding="utf-8"))["worktrees"]]

    def session_rows(self) -> list[dict]:
        return registry.load_registry()["sessions"] if registry.registry_path().exists() else []

    def name_rows(self) -> dict:
        return {token: row for token, row in self.fleet.rows().items() if row["kind"] != "spare"}

    def legacy_probe_row(self) -> None:
        name = f"c-{STEM}-probe-1"
        run_state.register(
            name,
            recipe={"argv": ["ai", "c", name], "cwd": str(self.repo), "options": {"bare": True}},
            host="test-host",
            probe=True,
        )


@pytest.fixture
def env(tmp_path, monkeypatch, interactive_terminal, tmux_available, register_repo):  # noqa: F811
    own_host_id = session_naming.host_id
    fleet = build_fleet(tmp_path, monkeypatch)
    monkeypatch.setattr(session_naming, "host_id", own_host_id)
    monkeypatch.setenv("AI_HOST", "test-host")
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = fleet.projects / REPO
    git(repo.parent, "init", "-q", "-b", "main", str(repo))
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    register_repo(repo, REPO)
    (repo / "README.md").write_text("myrepo\n", encoding="utf-8")
    git(repo, "add", "README.md", "pyproject.toml")
    git(repo, "commit", "-q", "-m", "initial")
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    monkeypatch.chdir(repo)
    state = Env(fleet, repo)
    guarded_run = subprocess.run

    def fake_run(*args, **kwargs):
        command = list(args[0] if args else kwargs["args"])
        if command[:1] == ["tmux"]:
            target = command[-1].lstrip("=") if len(command) > 2 else ""
            if command[1] == "has-session":
                return make_subprocess_result(*((0,) if target in state.live else (1, "", "can't find session")))
            if command[1] == "list-sessions":
                return make_subprocess_result(0, "\n".join(state.live) + "\n")
            if command[1] == "list-panes":
                session = command[command.index("-t") + 1].lstrip("=")
                return make_subprocess_result(*((0, "0\n") if session in state.live else (1, "", "can't find session")))
            if command[1] == "new-session":
                state.live.append(command[command.index("-s") + 1])
                return make_subprocess_result(0, "$42\n")
            return make_subprocess_result(0)
        return guarded_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    def start_engine(target_root, command, **_kwargs):
        # The supervisor's first step, as the real handoff takes it: the engine command is
        # written into the boot recipe. The engine then "runs" until the host goes down, so
        # each row is left exactly as a reboot would find it.
        name = f"c-{command[command.index('--name') + 1]}"
        if any(row["name"] == name for row in state.session_rows()):
            run_state.begin(name, command=list(command))
        state.started.append((Path(target_root), list(command)))
        raise SystemExit(0)

    def handoff(_program, argv):
        if "new-session" in argv:
            # --once hands the terminal to `tmux new-session` itself.
            state.live.append(argv[argv.index("-s") + 1])
        state.attached.append(list(argv))
        raise SystemExit(0)

    real_track = registry.track_launch

    def track(**kwargs):
        state.tracked.append(kwargs["name"])
        return real_track(**kwargs)

    monkeypatch.setattr(registry, "track_launch", track)

    with ExitStack() as stack:
        for target, kwargs in (
            ("ai_cli.session_launch.terminal._exec_with_direnv", {"side_effect": start_engine}),
            ("ai_cli.session_launch.terminal._exec_handoff", {"side_effect": handoff}),
            (
                "ai_cli.tmux_ownership.capture_tmux_session_identity",
                {"return_value": SimpleNamespace(session_id="$42")},
            ),
            ("ai_cli.main._iterm2._emit_iterm2_profile_setup", {}),
            ("ai_cli.main._iterm2._configure_tmux_for_iterm2", {}),
            ("ai_cli.main._iterm2._rename_tmux_window", {}),
            ("ai_cli.session_launch.terminal._start_session_wake_watcher", {}),
            ("ai_cli.session_launch.claude_resume._resume_suspended_panes", {}),
            ("ai_cli.session_launch.launch.pull_rebase_autostash", {"return_value": (make_subprocess_result(0), None)}),
            ("ai_cli.session_launch.terminal._refresh_claude_plugins", {}),
            ("ai_cli.session.cleanup_stale_sessions", {}),
            ("ai_cli.trust.ensure_workspace_trusted", {}),
            ("ai_cli.session_cli.services._ensure_dolt_server", {}),
            ("ai_cli.session_cli.services._ensure_wake_sidecar", {}),
            ("ai_cli.session_cli.install._launch_install_origin", {}),
            ("ai_cli.session_cli.install._sync_launch_client", {"return_value": None}),
            ("ai_cli.main._tunnel._ensure_nats_tunnel", {}),
            ("ai_cli.main._process_manager._start_stale_session_reaper_for_launch", {}),
        ):
            stack.enter_context(patch(target, **kwargs))
        yield state


def _boot_relaunchable(rows: list[dict]) -> list[str]:
    """The rows ``ai sessions relaunch --boot`` would replay after the host restarts."""
    cfg = {**run_state.settings(), "on_boot": True}
    return [
        row["name"]
        for row in rows
        if run_state.boot_veto(row, cfg=cfg, host=row.get("owning_host", ""), boot_id="next-boot", alive=False) is None
    ]


# --- AC-1: a probe launch reserves no name, registers no canonical worktree, enrols no boot relaunch ---


def test_given_an_ordinary_launch_when_it_starts_then_it_holds_a_name_a_canonical_worktree_and_a_boot_row(env):
    """The baseline the probe mode departs from, pinned so the contrast below means something."""
    code, _out, err = run_cli([*LAUNCH])

    assert code == 0, err
    assert len(env.started) == 1
    cwd = env.started[0][0]
    assert cwd.parent == env.repo / ".worktrees"
    assert env.name_rows(), "an ordinary launch reserves a first name"
    assert [Path(p) for p in env.canonical_paths()] == [cwd.resolve()]
    assert _boot_relaunchable(env.session_rows()) == [f"c-{cwd.name}"]


def test_given_a_probe_launch_when_it_starts_then_it_reserves_no_name_registers_nothing_and_enrols_no_relaunch(env):
    tip = env.fleet.tip()

    code, _out, err = run_cli([*LAUNCH, "-t"])

    assert code == 0, err
    assert len(env.started) == 1
    cwd, command = env.started[0]
    assert cwd.name == f"{STEM}-probe-1"
    assert command[command.index("--name") + 1] == f"{STEM}-probe-1"
    assert env.fleet.tip() == tip and env.name_rows() == {}
    assert env.canonical_paths() == []
    assert env.session_rows() == []


def test_given_a_probe_launch_with_a_label_when_it_starts_then_the_label_follows_probe(env):
    code, _out, err = run_cli([*LAUNCH, "--probe", "smoke"])

    assert code == 0, err
    assert env.started[0][0].name == f"{STEM}-probe-smoke-1"
    assert env.name_rows() == {}
    assert f"probe session {STEM}-probe-smoke-1" in err
    assert "to resume an existing session" not in err


@pytest.mark.parametrize("mode", [[], ["-b"], ["--once"]], ids=["tmux", "bare", "once"])
def test_given_a_probe_launch_when_listed_and_published_then_no_probe_rows_exist(env, mode, monkeypatch):
    code, _, err = run_cli([*TMUX_LAUNCH, *mode, "-t", "smoke"])
    assert code == 0, err
    cfg = run_state.config.load_config()
    cfg["session_relaunch"] = {"publish": {"repo": str(env.repo), "host": "host-a"}}

    code, listed, err = run_cli(["ai", "sessions", "list", "-a", "-j"])
    assert code == 0, err
    assert json.loads(listed) == []
    if mode == ["--once"]:
        pane_argv = shlex.split(env.attached[-1][-1])
        commands = []

        def run_agent(command):
            commands.append(command)
            return 0

        monkeypatch.setattr("ai_cli.session_commands._run_on_this_terminal", run_agent)
        code, _, err = run_cli(["ai", *pane_argv[pane_argv.index("sessions") :]])
        assert code == 0, err
        assert commands and commands[0][0] == "claude"
    code, out, err = run_cli(["ai", "sessions", "publish"], config=cfg)
    assert code == 0, err
    assert "session state published" in out + err
    snapshot = git(env.repo, "show", "refs/session-state/host-a:sessions/host-a.toml")
    assert "[sessions." not in snapshot
    assert env.session_rows() == env.canonical_paths() == []


def test_given_a_legacy_probe_when_its_process_ends_then_listing_removes_its_row(env, monkeypatch):
    name = f"c-{STEM}-probe-1"
    run_state.register(name, recipe={"argv": ["ai", "c", name], "cwd": str(env.repo)}, host="test-host", probe=True)
    assert run_state.mark_running(name)
    monkeypatch.setattr("ai_cli.session_reconcile._process_alive", lambda _record: False)
    env.live.append(name)
    code, _listed, err = run_cli(["ai", "sessions", "list", "-j"])
    assert code == 0, err
    assert [row["name"] for row in env.session_rows()] == [name]

    env.live.clear()
    code, listed, err = run_cli(["ai", "sessions", "list", "-j"])
    assert code == 0, err
    assert env.session_rows() == []
    assert json.loads(listed) == []


# --- AC-2: a probe's leftovers live outside .worktrees/ and are reapable once it exits ---------


def test_given_a_probe_launch_when_it_starts_then_its_worktree_lives_outside_the_repository(env):
    from ai_cli.session import probe_worktree_base

    code, _out, err = run_cli([*LAUNCH, "-t"])

    assert code == 0, err
    cwd = env.started[0][0]
    assert cwd.parent == probe_worktree_base(env.repo)
    assert env.repo not in cwd.parents
    assert not (env.repo / ".worktrees").exists()
    listed = git(env.repo, "worktree", "list", "--porcelain")
    assert f"worktree {cwd.resolve().as_posix()}" in listed.replace("\\", "/")


def test_given_a_probe_that_exited_when_dead_records_are_pruned_then_its_row_is_removed(env):
    env.legacy_probe_row()

    removed = registry.prune()

    assert [record["name"] for record, _reason in removed] == [f"c-{STEM}-probe-1"]
    assert env.session_rows() == []


def test_given_a_bare_probe_still_running_when_dead_records_are_pruned_then_its_row_is_kept(env):
    """A bare session has no tmux session, so "tmux has none" alone would prune a live probe."""
    env.legacy_probe_row()
    assert run_state.mark_running(f"c-{STEM}-probe-1")

    assert registry.prune() == []
    assert [row["name"] for row in env.session_rows()] == [f"c-{STEM}-probe-1"]


def test_given_an_ordinary_session_that_exited_when_dead_records_are_pruned_then_its_boot_row_is_kept(env):
    code, _out, err = run_cli([*LAUNCH])
    assert code == 0, err

    assert registry.prune() == []
    assert len(env.session_rows()) == 1


def test_given_a_probe_row_when_an_iterm2_restore_selects_sessions_then_the_probe_is_skipped(env):
    env.legacy_probe_row()
    settings = {"include_local": True, "include_remote": True, "include": [], "exclude": [], "remote_hosts": []}

    rule = iterm2_restore._skip_rule(env.session_rows()[0], settings, None)

    assert rule == "probe session"


# --- Refusals: a probe never becomes, reaches or names a canonical session ---------------------


@pytest.mark.parametrize(
    "extra",
    [["-r", "ada"], ["-N", "ada"], ["-w"], ["-u"], ["-S"], ["-F"], ["-R"]],
    ids=["resume", "name", "with-name", "no-name", "session-names", "chief", "remote"],
)
def test_given_a_probe_launch_with_a_canonical_naming_flag_when_run_then_it_refuses_creating_nothing(env, extra):
    tip = env.fleet.tip()

    code, _out, err = run_cli([*LAUNCH, "-t", *extra])

    assert code == 1, err
    assert "-t/--probe" in err
    assert env.started == []
    assert env.fleet.tip() == tip
    assert env.canonical_paths() == [] and env.session_rows() == []


def test_given_a_probe_launch_when_dry_run_then_the_plan_names_the_probe_and_writes_nothing(env):
    tip = env.fleet.tip()

    code, out, err = run_cli([*LAUNCH, "-t", "-d"])

    assert code == 0, err
    assert f"{STEM}-probe-1" in out
    assert env.started == [] and env.fleet.tip() == tip
    assert env.canonical_paths() == [] and env.session_rows() == []


def test_given_a_probe_launch_when_dry_run_then_the_plan_names_its_worktree_outside_the_repository(env):
    from ai_cli.session import probe_worktree_base

    code, out, err = run_cli([*LAUNCH, "-t", "-d"])

    assert code == 0, err
    assert f"worktree   {probe_worktree_base(env.repo) / f'{STEM}-probe-1'}" in out
    assert f"branch     probe-{STEM}-probe-1" in out
    assert str(env.repo / ".worktrees") not in out


def test_given_an_exited_probe_when_retired_by_name_then_its_worktree_is_removed_and_its_tip_anchored(env):
    code, _out, err = run_cli([*LAUNCH, "-t"])
    assert code == 0, err
    worktree = env.started[0][0]
    branch = f"probe-{STEM}-probe-1"
    tip = git(env.repo, "rev-parse", f"refs/heads/{branch}").strip()
    os.chdir(env.repo)

    code, out, err = run_cli(["ai", "retire-session", f"{STEM}-probe-1", "-r", str(env.repo), "-y"])

    assert code == 0, out + err
    assert not worktree.exists()
    assert worktree.resolve().as_posix() not in git(env.repo, "worktree", "list", "--porcelain").replace("\\", "/")
    assert git(env.repo, "rev-parse", f"refs/preserved/retire-session/{branch}").strip() == tip
    assert env.session_rows() == []


def test_given_an_exited_probe_whose_record_was_pruned_when_retired_by_name_then_its_worktree_is_removed(env):
    code, _out, err = run_cli([*LAUNCH, "-t"])
    assert code == 0, err
    worktree = env.started[0][0]
    branch = f"probe-{STEM}-probe-1"
    tip = git(env.repo, "rev-parse", f"refs/heads/{branch}").strip()
    env.legacy_probe_row()
    assert [record["name"] for record, _reason in registry.prune()] == [f"c-{STEM}-probe-1"]
    os.chdir(env.repo)

    code, out, err = run_cli(["ai", "retire-session", f"{STEM}-probe-1", "-r", str(env.repo), "-y"])

    assert code == 0, out + err
    assert not worktree.exists()
    assert worktree.resolve().as_posix() not in git(env.repo, "worktree", "list", "--porcelain").replace("\\", "/")
    assert git(env.repo, "rev-parse", f"refs/preserved/retire-session/{branch}").strip() == tip


@pytest.mark.parametrize("flags", [[], ["-t"]], ids=["ordinary", "probe"])
def test_given_a_user_supplied_probe_segment_when_launched_then_it_is_refused(env, flags):
    code, _out, err = run_cli([*LAUNCH, *flags, "probe-1"])

    assert code == 1, err
    assert "noncanonical rule refused 'probe-1'" in err
    assert env.started == []
    assert env.canonical_paths() == [] and env.session_rows() == []


# --- Review fixes ------------------------------------------------------------------------------


def test_given_a_running_bare_probe_when_a_second_bare_probe_launches_then_it_takes_the_next_slot(env):
    """A bare launch finds free slots from worktrees on disk; a probe's live there, outside .worktrees/."""
    code, _out, err = run_cli([*LAUNCH, "-t"])
    assert code == 0, err
    first = env.started[0][0]

    with patch(
        "ai_cli.session._worktree_has_live_session", side_effect=lambda path: Path(path).resolve() == first.resolve()
    ):
        code, _out, err = run_cli([*LAUNCH, "-t"])

    assert code == 0, err
    assert [cwd.name for cwd, _command in env.started] == [f"{STEM}-probe-1", f"{STEM}-probe-2"]


def test_given_a_canonical_session_with_the_probe_title_when_a_probe_launches_then_it_refuses_and_keeps_the_row(
    env,
):
    # An older release could give an ordinary launch this title.
    name = f"c-{STEM}-probe-1"
    run_state.register(
        name,
        recipe={
            "session_name": name,
            "owning_host": "test-host",
            "engine": "c",
            "cwd": str(env.repo),
            "project": REPO,
            "options": {},
            "extra_args": [],
            "argv": ["ai", "c", name],
        },
        host="test-host",
        new_start=True,
    )
    before = env.session_rows()

    code, _out, err = run_cli([*LAUNCH, "-t"])

    assert code == 1, err
    assert f"c-{STEM}-probe-1" in err and "-t/--probe" in err
    assert env.started == []
    assert env.session_rows() == before
    [row] = env.session_rows()
    assert not row.get("probe") and row["relaunch"] == "auto"
    assert _boot_relaunchable([row]) == [name]


def test_given_a_probe_row_when_an_ordinary_launch_takes_its_title_then_the_row_is_canonical_again(env):
    # Seed a diagnostic row with a title the ordinary launcher can still use.
    name = f"c-{STEM}-cleo"
    run_state.register(name, recipe={"argv": ["ai", "c", name], "cwd": str(env.repo)}, host="test-host", probe=True)

    code, _out, err = run_cli([*LAUNCH, "-N", "cleo"], config={"machine": {"host_id": "test-host"}})

    assert code == 0, err
    [row] = env.session_rows()
    assert not row.get("probe") and row["relaunch"] == "auto"
    assert _boot_relaunchable([row]) == [name]


def test_given_a_state_directory_inside_the_repository_when_a_probe_launches_then_it_refuses_creating_nothing(
    env, monkeypatch
):
    monkeypatch.setattr("ai_cli.session.get_xdg_state_home", lambda: env.repo / ".state")

    code, _out, err = run_cli([*LAUNCH, "-t"])

    assert code == 1, err
    assert "inside the repository" in err
    assert env.started == []
    assert not (env.repo / ".state").exists()
    assert env.session_rows() == []


@pytest.mark.parametrize("extra", [[], ["-o"]], ids=["supervised", "once"])
def test_given_a_tmux_launch_when_it_starts_then_only_an_ordinary_session_is_tracked_for_iterm2(env, extra):
    code, _out, err = run_cli([*TMUX_LAUNCH, *extra, "-N", "cleo"])
    assert code == 0, err
    assert env.tracked == [f"c-{STEM}-cleo"]

    code, _out, err = run_cli([*TMUX_LAUNCH, *extra, "-t"])

    assert code == 0, err
    assert f"c-{STEM}-probe-1" in env.live
    assert env.tracked == [f"c-{STEM}-cleo"]
    assert env.canonical_paths() and all("probe" not in path for path in env.canonical_paths())


def test_given_a_running_tmux_probe_when_its_slot_is_launched_again_then_it_attaches_untracked(env):
    code, _out, err = run_cli([*TMUX_LAUNCH, "-t"])
    assert code == 0, err
    attaches = len(env.attached)

    code, _out, err = run_cli([*TMUX_LAUNCH, "-t", "1"])

    assert code == 0, err
    assert env.attached[attaches:] == [["tmux", "attach-session", "-d", "-t", f"c-{STEM}-probe-1"]]
    assert env.tracked == []


def test_given_a_canonical_worktree_with_the_probe_title_and_no_record_when_a_probe_launches_then_it_stays_put(env):
    """A session's checkout under .worktrees/ is never moved into the probe directory."""
    title = f"{STEM}-probe-1"
    canonical = env.repo / ".worktrees" / title
    git(env.repo, "worktree", "add", "-q", "-b", f"wt-{title}", str(canonical), "origin/main")

    code, _out, err = run_cli([*LAUNCH, "-t"])

    assert code == 1, err
    assert "-t/--probe" in err
    assert env.started == []
    assert (canonical / "README.md").is_file()
    assert canonical.resolve().as_posix() in git(env.repo, "worktree", "list", "--porcelain").replace("\\", "/")


def test_given_a_probe_worktree_when_an_ordinary_launch_takes_its_title_then_neither_checkout_moves(env):
    """A probe's branch is its own: the session gets a fresh checkout, the probe's stays where it was.

    Sharing ``wt-<title>`` made the ordinary launch relocate the probe's checkout into
    ``.worktrees/``: Linux allowed it (moving a directory a process stands in), and
    Windows refused it with "Permission denied", failing the launch.
    """
    # Seed a scratch checkout with a title the ordinary launcher can still use.
    title = f"{STEM}-cleo"
    probe = session.probe_worktree_base(env.repo) / title
    git(env.repo, "worktree", "add", "-q", "-b", f"probe-{title}", str(probe), "origin/main")

    code, _out, err = run_cli([*LAUNCH, "-N", "cleo"])

    assert code == 0, err
    canonical = env.started[0][0]
    assert canonical == env.repo / ".worktrees" / title
    assert (probe / "README.md").is_file()
    listed = git(env.repo, "worktree", "list", "--porcelain").replace("\\", "/")
    assert f"worktree {probe.resolve().as_posix()}" in listed
    assert git(probe, "branch", "--show-current") != git(canonical, "branch", "--show-current")
