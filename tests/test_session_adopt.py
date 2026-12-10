"""Tests for ai_cli.session_adopt — full adoption of an unmanaged CC session.

Derived from the acceptance criteria, not from the implementation:

* the worktree is created when absent and reused (never clobbered) when present;
* a duplicate title is an unconditional human gate — non-zero exit, nothing
  written, and ``-y/--yes`` does not cover it;
* the transcript move is delegated to ``cc_migrate``;
* task ids are namespace-scoped, so a merge renumbers instead of clobbering;
* auto-memory is copied (never moved, never overwritten);
* a live session is refused;
* a re-run adopts nothing;
* the free-space precheck fails cleanly before writing;
* the post-adopt probe asserts that ``ai c`` really resolves the transcript.

Everything writes inside ``tmp_path``: the fake ``~/.claude`` home, the fake repo
and its worktrees. No test touches the real user state or this repository's tree.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import psutil
import pytest
from cc_worktree_replay import cc_relocation_on_exit, worktree_state_record
from conftest import run_cli
from process_ownership import reap, spawn_owned_python, spawn_owned_sleeper

from ai_cli.cc_migrate import cc_project_dir, transcript_title
from ai_cli.session_adopt import (
    AdoptionError,
    AdoptionResult,
    InsufficientSpaceError,
    LiveSessionError,
    TitleCollision,
    adopt_all,
    adopt_memory,
    adopt_session,
    check_free_space,
    find_title_candidates,
    live_sessions,
    merge_task_namespace,
    migrate_resume_artifacts,
    neutralise_worktree_state,
    next_free_index,
    probe_resolves,
    resume_artifacts,
    resume_source_keys,
    retitle_transcript,
    split_ai_name,
    task_namespace_candidates,
    titled_sessions,
    used_indexes,
)

UUID = "11111111-2222-4333-8444-555555555555"
OTHER_UUID = "99999999-8888-4777-8666-555555555555"


def _record(**kw) -> str:
    return json.dumps(kw, separators=(",", ":"))


def _write_transcript(project_dir: Path, uuid: str, title: str, cwd: Path, extra_lines: int = 0) -> Path:
    project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines = [
        _record(type="user", sessionId=uuid, cwd=str(cwd), customTitle=title),
        _record(type="assistant", sessionId=uuid, cwd=str(cwd), customTitle=title),
        _record(type="user", sessionId=uuid, cwd=str(cwd / "docs")),
    ]
    lines += [_record(type="user", sessionId=uuid, cwd=str(cwd), n=i) for i in range(extra_lines)]
    path = project_dir / f"{uuid}.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_repo(path: Path) -> Path:
    """A real clone of a bare remote at ``path``, so worktrees can be registered.

    Adoption verifies that its destination really is a worktree of the repository
    rather than merely a directory of that name, so the fixture repo has to be a
    genuine one. A plain ``mkdir`` destination is exactly the collision case, and
    it now has its own tests.
    """
    remote = path.parent / f"{path.name}-origin.git"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=path.parent)

    seed = path.parent / f"{path.name}-seed"
    seed.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=seed)
    _git("config", "user.email", "t@example.com", cwd=seed)
    _git("config", "user.name", "T", cwd=seed)
    (seed / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myrepo"\n')
    (seed / "README.md").write_text("base\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "init", cwd=seed)
    _git("push", "-q", str(remote), "main", cwd=seed)

    _git("clone", "-q", str(remote), str(path), cwd=path.parent)
    _git("config", "user.email", "t@example.com", cwd=path)
    _git("config", "user.name", "T", cwd=path)
    return path


def _add_worktree(repo: Path, ai_name: str) -> Path:
    """Register ``<repo>/.worktrees/<ai_name>`` as a real worktree of ``repo``."""
    path = repo / ".worktrees" / ai_name
    _git("worktree", "add", "-q", "--detach", str(path), cwd=repo)
    return path


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A real repo with .worktrees/, a fake ~/.claude, and one adoptable session.

    The session ``myrepo-tst-2`` was started at the repo root (the mistake this
    command exists to correct), so its transcript sits in the *root's* project
    directory. Nothing is live: ``proc`` is an empty fake /proc. ``projects_dir`` is
    the temp ``projects`` directory, so a retitle's Beads and agent-worktree scans
    never reach this checkout or its siblings.
    """
    (tmp_path / "projects").mkdir()
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: tmp_path / "projects")
    repo = _init_repo(tmp_path / "projects" / "myproject")
    (repo / ".worktrees").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "claude-home"
    (home / "sessions").mkdir(parents=True)
    proc = tmp_path / "proc"
    proc.mkdir()

    src_dir = cc_project_dir(repo, home)
    _write_transcript(src_dir, UUID, "myrepo-tst-2", repo)
    return {"repo": repo, "home": home, "proc": proc, "src_dir": src_dir, "tmp": tmp_path}


@pytest.fixture
def adopt(world):
    """Call ``adopt_session`` with this world's fake home and /proc pre-bound."""

    def _adopt(name="myrepo-tst-2", **kw):
        kw.setdefault("claude_home", world["home"])
        kw.setdefault("proc_dir", world["proc"])
        return adopt_session(world["repo"], name, **kw)

    return _adopt


@pytest.fixture
def existing_worktree(world):
    """Pre-register .worktrees/myrepo-tst-2 so no worktree ever has to be created."""
    return _add_worktree(world["repo"], "myrepo-tst-2")


def _mark_live(world, pid: int, name: str, cwd: Path) -> None:
    (world["proc"] / str(pid)).mkdir()
    (world["home"] / "sessions" / f"{pid}.json").write_text(json.dumps({"pid": pid, "name": name, "cwd": str(cwd)}))


# ---- a real live process, and a real-shaped registry entry for it ------------
#
# The tests above prove the refusal against a *fake* /proc: a directory the test
# creates by hand. That is enough to pin the parsing branches, but it cannot
# distinguish "the registry lookup works" from "the registry lookup was bypassed
# and something probed a pid directly" — both print the same PASS. The tests
# below close that gap by driving the refusal through the production liveness
# path (``proc_dir`` left unset, so the real ``/proc``/``psutil`` is consulted)
# against a process the test itself spawns, owns and reaps.
#
# The discriminating shape is a *matched pair*: the same live process and the
# same real registry file, differing only in the payload's ``name`` /
# ``sessionId`` / ``cwd``. One must refuse and the other must succeed, so the
# outcome can only be explained by the code having read that payload.


def _registry_payload(pid: int, name: str, cwd: Path, session_id: str) -> dict:
    """A full-shaped ``~/.claude/sessions/<pid>.json`` payload.

    Claude Code writes thirteen fields, not the three the fake-``/proc`` tests
    above supply. The extras are inert to the refusal, which is the point: a
    realistic entry proves the code picks the fields it needs out of a real
    record rather than only parsing a minimal one hand-built to suit it.
    """
    now_ms = int(time.time() * 1000)
    proc_start = "142302"
    if sys.platform.startswith("linux"):
        stat = Path("/proc") / str(pid) / "stat"
        if stat.is_file():
            # Claude Code stores the raw field 22 token as a decimal string.
            proc_start = stat.read_text(encoding="utf-8").rpartition(")")[2].split()[19]
    return {
        "pid": pid,
        "sessionId": session_id,
        "cwd": str(cwd),
        "startedAt": now_ms - 60_000,
        "procStart": proc_start,
        "version": "2.1.223",
        "peerProtocol": 1,
        "kind": "interactive",
        "entrypoint": "cli",
        "name": name,
        "updatedAt": now_ms,
        "status": "busy",
        "statusUpdatedAt": now_ms,
    }


def _register(world, pid: int, *, name: str, cwd: Path, session_id: str) -> Path:
    """Write a realistic registry entry into the *redirected* sessions dir."""
    record = world["home"] / "sessions" / f"{pid}.json"
    record.write_text(json.dumps(_registry_payload(pid, name, cwd, session_id)), encoding="utf-8")
    return record


@pytest.fixture
def owned_process():
    """A real process this test owns, spawned in its own session and reaped here.

    The group ownership and the group reap both come from
    ``tests/process_ownership.py``, which is the single implementation of the
    rule for the whole suite and is the only place that knows how the reap
    differs on Windows. Never a pattern-matched ``pkill``, which would also
    match processes this suite does not own.
    """
    proc = spawn_owned_sleeper()
    # Assert liveness with psutil rather than with the code under test, so a
    # process that failed to start cannot be mistaken for a passing refusal.
    assert psutil.pid_exists(proc.pid), "the spawned process must really be running"
    try:
        yield proc
    finally:
        reap(proc)


@pytest.fixture
def reaped_pid():
    """The pid of a process this test spawned and then fully reaped — really dead.

    Fully reaped matters: a killed-but-unwaited child is a zombie and still has
    a ``/proc/<pid>`` entry, so an unreaped pid would read as live and the
    negative control would pass for the wrong reason.
    """
    proc = spawn_owned_python("")
    pid = proc.pid
    reap(proc)
    deadline = time.monotonic() + 5
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not psutil.pid_exists(pid), "the reaped pid must really be gone before it is used as a dead pid"
    return pid


@pytest.fixture
def adopt_real_proc(world):
    """``adopt_session`` with the redirected home but the REAL liveness path.

    ``proc_dir`` is deliberately not passed: these tests exercise the same
    ``/proc``/``psutil`` probe production uses. Only ``claude_home`` is
    redirected, so no test here reads or writes the real registry.
    """

    def _adopt(name="myrepo-tst-2", **kw):
        kw.setdefault("claude_home", world["home"])
        return adopt_session(world["repo"], name, **kw)

    return _adopt


def test_adopt_given_a_real_live_process_named_in_the_registry_when_adopted_then_refused(
    world, adopt_real_proc, existing_worktree, owned_process
):
    """AC-1/AC-2: a real-shaped registry entry for a real, test-owned process."""
    _register(world, owned_process.pid, name="myrepo-tst-2", cwd=world["tmp"] / "elsewhere", session_id=UUID)

    with pytest.raises(LiveSessionError, match=str(owned_process.pid)):
        adopt_real_proc()

    assert (world["src_dir"] / f"{UUID}.jsonl").is_file(), "source transcript must be untouched"
    assert not cc_project_dir(existing_worktree, world["home"]).exists()


def test_adopt_given_the_same_live_process_registered_under_an_unrelated_name_when_adopted_then_allowed(
    world, adopt_real_proc, existing_worktree, owned_process
):
    """AC-3, the matched control for the refusal above.

    Identical live process, identical real ``/proc`` state, identical registry
    file — only ``name``/``sessionId``/``cwd`` differ. The refusal must not fire.
    An implementation that ignored the registry and merely probed pids would give
    the same answer to both halves of this pair, so the pair is what makes the
    refusal falsifiable.
    """
    _register(world, owned_process.pid, name="myapp-7", cwd=world["tmp"] / "other-repo", session_id=OTHER_UUID)

    result = adopt_real_proc()

    assert result.resolved is not None, "an unrelated live session must not block the adoption"


def test_adopt_given_a_real_live_process_with_no_registry_entry_when_adopted_then_allowed(
    world, adopt_real_proc, existing_worktree, owned_process
):
    """AC-3: liveness alone is not the trigger — the registry entry is."""
    assert not list((world["home"] / "sessions").glob("*.json")), "no entry for the live process"

    result = adopt_real_proc()

    assert result.resolved is not None


def test_adopt_given_a_registry_entry_naming_a_reaped_pid_when_adopted_then_allowed(
    world, adopt_real_proc, existing_worktree, reaped_pid
):
    """AC-3: a real-shaped entry for the session being adopted, but a dead pid.

    Everything that makes the refusal fire is present except the liveness, so a
    refusal here would mean the code stopped checking whether the pid still runs.
    """
    _register(world, reaped_pid, name="myrepo-tst-2", cwd=world["repo"], session_id=UUID)

    result = adopt_real_proc()

    assert result.resolved is not None


def test_adopt_given_a_real_live_process_matched_only_by_session_id_when_adopted_then_refused(
    world, adopt_real_proc, existing_worktree, owned_process
):
    """The ``sessionId`` field is load-bearing: a renamed session is still this one."""
    _register(world, owned_process.pid, name="renamed-since", cwd=world["tmp"], session_id=UUID)

    with pytest.raises(LiveSessionError, match="being adopted"):
        adopt_real_proc()


def test_adopt_given_a_real_live_process_matched_only_by_destination_cwd_when_adopted_then_refused(
    world, adopt_real_proc, existing_worktree, owned_process
):
    """The ``cwd`` field is load-bearing: a stranger sitting in the destination blocks it."""
    _register(world, owned_process.pid, name="myapp-7", cwd=existing_worktree, session_id=OTHER_UUID)

    with pytest.raises(LiveSessionError, match="destination worktree"):
        adopt_real_proc()


def test_live_sessions_given_a_realistic_entry_for_a_real_process_when_scanned_then_every_field_is_read(
    world, owned_process
):
    """The whole payload round-trips out of a real-shaped record, via the real /proc."""
    _register(world, owned_process.pid, name="myrepo-tst-2", cwd=world["repo"], session_id=UUID)

    found = live_sessions(world["home"])

    assert [(s.pid, s.name, s.cwd, s.session_id) for s in found] == [
        (owned_process.pid, "myrepo-tst-2", str(world["repo"]), UUID)
    ]


# ---- helpers: names and indexes ---------------------------------------------


def test_split_given_prefixed_name_when_split_then_prefix_and_index_returned():
    assert split_ai_name("myrepo-tst-12") == ("myrepo-tst", 12)


def test_split_given_hyphenated_prefix_when_split_then_only_trailing_number_is_the_index():
    assert split_ai_name("my-long-project-3") == ("my-long-project", 3)


def test_split_given_name_without_index_when_split_then_none():
    assert split_ai_name("myproject") is None


def test_used_indexes_given_worktrees_and_titles_when_scanned_then_both_sources_counted(world):
    (world["repo"] / ".worktrees" / "myrepo-tst-5").mkdir()
    (world["repo"] / ".worktrees" / "otherproject-9").mkdir()
    used = used_indexes(world["repo"], "myrepo-tst", world["home"])
    assert used == {2, 5}, "index 2 comes from the transcript title, 5 from the worktree"


def test_next_free_index_given_lower_indexes_taken_when_computed_then_lowest_gap_returned(world):
    (world["repo"] / ".worktrees" / "myrepo-tst-1").mkdir()
    (world["repo"] / ".worktrees" / "myrepo-tst-3").mkdir()
    assert next_free_index(world["repo"], "myrepo-tst", world["home"]) == 4


def test_next_free_index_given_a_gap_below_the_top_when_computed_then_the_gap_is_used(world):
    (world["repo"] / ".worktrees" / "myrepo-tst-3").mkdir()
    assert next_free_index(world["repo"], "myrepo-tst", world["home"]) == 1


# ---- live-session refusal ----------------------------------------------------


@pytest.mark.parametrize(
    ("recorded_start", "actual_start", "expected_pids"),
    [
        pytest.param("142302", "142302", [4242], id="matching-ticks"),
        pytest.param("142302", "243201", [], id="reused-pid"),
        pytest.param("0", "142302", [4242], id="zero-marker"),
        pytest.param(-1, "142302", [4242], id="negative-marker"),
        pytest.param(None, "142302", [4242], id="missing-marker"),
        pytest.param(142302.5, "142302", [4242], id="unknown-units"),
        pytest.param("142302", None, [4242], id="unreadable-stat"),
        pytest.param("142302", "0", [4242], id="invalid-procfs-marker"),
    ],
)
def test_live_sessions_given_a_procfs_pid_when_scanned_then_only_comparable_ticks_prove_reuse(
    tmp_path, recorded_start, actual_start, expected_pids
):
    proc_pid = tmp_path / "proc" / "4242"
    proc_pid.mkdir(parents=True)
    if actual_start is not None:
        # Field 22 of /proc/<pid>/stat is a count of clock ticks since boot.
        (proc_pid / "stat").write_text("4242 (worker (test)) S" + " 0" * 18 + f" {actual_start}\n", encoding="utf-8")
    home = tmp_path / "claude-home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    record = {"pid": 4242, "name": "session-1"}
    if recorded_start is not None:
        record["procStart"] = recorded_start
    (sessions / "4242.json").write_text(json.dumps(record), encoding="utf-8")

    assert [session.pid for session in live_sessions(home, proc_pid.parent)] == expected_pids


def test_live_sessions_given_a_record_whose_pid_is_gone_when_scanned_then_not_reported(world):
    (world["home"] / "sessions" / "4242.json").write_text(json.dumps({"pid": 4242, "name": "session-1", "cwd": "/x"}))
    assert live_sessions(world["home"], world["proc"]) == []


@pytest.fixture
def unreadable_proc(world):
    """A procfs root this process may not search, as under a restrictive mount or sandbox.

    ``stat`` of ``<root>/<pid>`` then fails with EACCES, not ENOENT, so nothing it
    returns says the pid is gone.
    """
    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("needs POSIX permission bits that bind this user (root bypasses them)")
    (world["proc"] / "4242").mkdir()
    world["proc"].chmod(0o000)
    try:
        yield world["proc"]
    finally:
        world["proc"].chmod(0o755)


def test_live_sessions_given_an_unreadable_proc_when_scanned_then_the_session_counts_as_live(world, unreadable_proc):
    """An adoption must not move files out from under a session it merely cannot see."""
    (world["home"] / "sessions" / "4242.json").write_text(json.dumps({"pid": 4242, "name": "session-1", "cwd": "/x"}))
    found = live_sessions(world["home"], unreadable_proc)
    assert [(s.pid, s.name) for s in found] == [(4242, "session-1")]


def test_record_liveness_given_an_unreadable_proc_when_classified_then_never_gone(world, unreadable_proc):
    """``gone`` authorises pruning the record, so an unreadable probe must never produce it."""
    from ai_cli.session_launch.claude_resume import _cc_record_liveness

    assert _cc_record_liveness({"pid": 4242, "procStart": 1}, unreadable_proc) != "gone"


def test_live_sessions_given_a_running_pid_when_scanned_then_reported_with_name_and_cwd(world):
    _mark_live(world, 4242, "session-1", world["repo"])
    found = live_sessions(world["home"], world["proc"])
    assert [(s.pid, s.name) for s in found] == [(4242, "session-1")]


def test_adopt_given_the_named_session_is_live_when_adopted_then_refused_and_nothing_written(
    world, adopt, existing_worktree
):
    _mark_live(world, 4242, "myrepo-tst-2", world["tmp"] / "elsewhere")
    with pytest.raises(LiveSessionError, match="4242"):
        adopt()
    assert (world["src_dir"] / f"{UUID}.jsonl").is_file(), "source transcript must be untouched"
    assert not cc_project_dir(existing_worktree, world["home"]).exists()


def test_adopt_given_a_live_session_holding_the_destination_worktree_when_adopted_then_refused(
    world, adopt, existing_worktree
):
    _mark_live(world, 4242, "some-other-name", existing_worktree)
    with pytest.raises(LiveSessionError, match="destination worktree"):
        adopt()


def test_adopt_given_a_live_session_sharing_the_transcript_uuid_when_adopted_then_refused(
    world, adopt, existing_worktree
):
    """A renamed live session is still the session being adopted — match on UUID too."""
    (world["proc"] / "4242").mkdir()
    (world["home"] / "sessions" / "4242.json").write_text(
        json.dumps({"pid": 4242, "name": "renamed-since", "cwd": str(world["tmp"]), "sessionId": UUID})
    )
    with pytest.raises(LiveSessionError, match="being adopted"):
        adopt()


def test_adopt_given_an_unrelated_live_session_in_the_source_root_when_adopted_then_allowed(
    world, adopt, existing_worktree
):
    """A sibling session sharing the source root must not block the adoption.

    Memory is copied rather than moved and each transcript is its own file, so the
    sibling is unaffected. Refusing here would report "still running" for every
    error, including an unknown title — masking the real cause.
    """
    (world["proc"] / "4242").mkdir()
    (world["home"] / "sessions" / "4242.json").write_text(
        json.dumps({"pid": 4242, "name": "myrepo-tst-8", "cwd": str(world["repo"]), "sessionId": OTHER_UUID})
    )
    result = adopt()
    assert result.resolved is not None


def test_adopt_given_an_unknown_title_and_an_unrelated_live_session_when_adopted_then_the_real_error_surfaces(
    world, adopt, existing_worktree
):
    """The refusal must not mask a different failure (probe-adequacy regression)."""
    (world["proc"] / "4242").mkdir()
    (world["home"] / "sessions" / "4242.json").write_text(
        json.dumps({"pid": 4242, "name": "myrepo-tst-8", "cwd": str(world["repo"]), "sessionId": OTHER_UUID})
    )
    with pytest.raises(AdoptionError, match="no transcript titled"):
        adopt(name="myrepo-tst-99")


def test_adopt_given_a_dead_session_record_when_adopted_then_allowed(world, adopt, existing_worktree):
    (world["home"] / "sessions" / "4242.json").write_text(
        json.dumps({"pid": 4242, "name": "myrepo-tst-2", "cwd": str(world["repo"])})
    )
    result = adopt()
    assert result.resolved is not None


# ---- free-space precheck -----------------------------------------------------


def test_check_space_given_more_needed_than_free_when_checked_then_raises_naming_the_shortfall(tmp_path):
    with pytest.raises(InsufficientSpaceError, match="refusing to start"):
        check_free_space(tmp_path, needed=10**15)


def test_check_space_given_ample_room_when_checked_then_returns_free_bytes(tmp_path):
    assert check_free_space(tmp_path, needed=1, margin=0) > 0


def test_adopt_given_insufficient_space_when_adopted_then_fails_before_writing(
    world, adopt, existing_worktree, monkeypatch
):
    monkeypatch.setattr("ai_cli.session_adopt._free_bytes", lambda path: 1024)
    with pytest.raises(InsufficientSpaceError):
        adopt()
    assert (world["src_dir"] / f"{UUID}.jsonl").is_file()
    assert not cc_project_dir(existing_worktree, world["home"]).exists()


# ---- duplicate-title collision: the hard gate -------------------------------


@pytest.fixture
def collision(world):
    """A second transcript in an existing worktree claiming the same title."""
    wt = _add_worktree(world["repo"], "myrepo-tst-2")
    other_dir = cc_project_dir(wt, world["home"])
    other = _write_transcript(other_dir, OTHER_UUID, "myrepo-tst-2", wt, extra_lines=40)
    return {"worktree": wt, "path": other, "project_dir": other_dir}


def test_find_candidates_given_two_transcripts_with_one_title_when_scanned_then_both_returned(world, collision):
    found = find_title_candidates(world["repo"], "myrepo-tst-2", world["home"])
    assert len(found) == 2
    assert {c.path for c in found} == {world["src_dir"] / f"{UUID}.jsonl", collision["path"]}


def test_find_candidates_given_candidates_when_described_then_size_lines_cwd_and_mtime_present(world, collision):
    found = find_title_candidates(world["repo"], "myrepo-tst-2", world["home"])
    small = min(found, key=lambda c: c.lines)
    large = max(found, key=lambda c: c.lines)
    assert small.lines == 3 and large.lines == 43
    assert large.size > small.size
    assert small.cwd == str(world["repo"])
    assert large.cwd == str(collision["worktree"])
    assert all(c.mtime > 0 for c in found)


def test_find_candidates_given_transcript_renamed_away_when_scanned_then_no_phantom_collision(world):
    """A transcript that *used* to hold the title must not claim it against the live owner.

    The collision check refuses to adopt when two transcripts claim one title,
    so a transcript resolving under a name it no longer holds does not merely
    report a cosmetic duplicate -- it blocks the adoption of the session that
    legitimately owns that name, and the operator's only escape is to retitle.
    Measured before this was fixed: a 16-line abandoned stub, renamed away two
    days earlier, blocked a live 21 MB session from being adopted.
    """
    retired_dir = cc_project_dir(world["repo"], world["home"])
    retired = retired_dir / f"{OTHER_UUID}.jsonl"
    retired.write_text(
        "\n".join(
            [
                _record(type="user", sessionId=OTHER_UUID, cwd=str(world["repo"]), customTitle="myrepo-tst-2"),
                _record(type="assistant", sessionId=OTHER_UUID, cwd=str(world["repo"])),
                _record(type="user", sessionId=OTHER_UUID, cwd=str(world["repo"]), customTitle="myrepo-tst-2-retired"),
            ]
        )
        + "\n"
    )

    found = find_title_candidates(world["repo"], "myrepo-tst-2", world["home"])

    assert [c.path for c in found] == [world["src_dir"] / f"{UUID}.jsonl"]
    assert retired not in {c.path for c in found}
    # ...and it is still reachable under the name it actually holds now.
    renamed = find_title_candidates(world["repo"], "myrepo-tst-2-retired", world["home"])
    assert [c.path for c in renamed] == [retired]


def test_adopt_given_a_duplicate_title_when_adopted_then_gated_with_both_candidates(world, adopt, collision):
    with pytest.raises(TitleCollision) as caught:
        adopt()
    assert len(caught.value.candidates) == 2
    assert caught.value.prefix == "myrepo-tst"
    assert caught.value.free_index == 1, "index 1 is claimed by neither a worktree nor a title"


def test_adopt_given_a_duplicate_title_when_gated_then_nothing_is_written(world, adopt, collision):
    before = {
        "source": (world["src_dir"] / f"{UUID}.jsonl").read_bytes(),
        "other": collision["path"].read_bytes(),
    }
    with pytest.raises(TitleCollision):
        adopt()
    assert (world["src_dir"] / f"{UUID}.jsonl").read_bytes() == before["source"]
    assert collision["path"].read_bytes() == before["other"]
    assert not (world["home"] / "tasks").exists()


def test_adopt_given_a_collision_and_a_free_index_when_scanned_then_the_index_collides_with_neither(world, collision):
    (world["repo"] / ".worktrees" / "myrepo-tst-1").mkdir()
    _write_transcript(
        cc_project_dir(world["repo"] / ".worktrees" / "myrepo-tst-1", world["home"]),
        "22222222-2222-4333-8444-555555555555",
        "myrepo-tst-3",
        world["repo"] / ".worktrees" / "myrepo-tst-1",
    )
    # 1 taken by a worktree, 2 by the collision, 3 by a title in another worktree.
    assert next_free_index(world["repo"], "myrepo-tst", world["home"]) == 4


def test_adopt_given_a_new_title_without_retitle_mode_when_adopted_then_refused(world, adopt, existing_worktree):
    with pytest.raises(AdoptionError, match="on_collision"):
        adopt(new_title="myrepo-tst-4")


# ---- retitle-to-free-index ---------------------------------------------------


def test_retitle_given_a_transcript_when_retitled_then_every_matching_record_is_rewritten(world):
    path = world["src_dir"] / f"{UUID}.jsonl"
    changed = retitle_transcript(path, "myrepo-tst-2", "myrepo-tst-7")
    assert changed == 2
    assert transcript_title(path) == "myrepo-tst-7"
    assert "myrepo-tst-2" not in path.read_text()


def test_retitle_given_a_transcript_when_retitled_then_mtime_is_preserved(world):

    path = world["src_dir"] / f"{UUID}.jsonl"
    os.utime(path, (1_000_000_000, 1_000_000_000))
    retitle_transcript(path, "myrepo-tst-2", "myrepo-tst-7")
    assert path.stat().st_mtime == pytest.approx(1_000_000_000)


def test_retitle_given_an_unrelated_title_when_retitled_then_nothing_changes(world):
    path = world["src_dir"] / f"{UUID}.jsonl"
    before = path.read_bytes()
    assert retitle_transcript(path, "myrepo-tst-9", "myrepo-tst-7") == 0
    assert path.read_bytes() == before


def test_adopt_given_a_confirmed_new_title_when_retitled_then_new_index_resolves(world, adopt, collision):
    target = _add_worktree(world["repo"], "myrepo-tst-1")
    result = adopt(on_collision="retitle", new_title="myrepo-tst-1")
    assert result.retitled_from == "myrepo-tst-2"
    assert result.dest_root == target
    assert probe_resolves(target, "myrepo-tst-1", world["home"]) == result.migration.dest_jsonl


def test_adopt_given_a_retitle_when_done_then_the_original_title_still_resolves(world, adopt, collision):
    _add_worktree(world["repo"], "myrepo-tst-1")
    adopt(on_collision="retitle", new_title="myrepo-tst-1")
    still = probe_resolves(collision["worktree"], "myrepo-tst-2", world["home"])
    assert still == collision["path"], "the transcript that kept the original title must still resolve"


# ---- transcript adoption + the resolve probe --------------------------------


def test_adopt_given_an_unmanaged_session_when_adopted_then_probe_resolves_the_transcript(
    world, adopt, existing_worktree
):
    result = adopt()
    dest = cc_project_dir(existing_worktree, world["home"]) / f"{UUID}.jsonl"
    assert result.migration.dest_jsonl == dest and dest.is_file()
    assert result.resolved == dest
    assert not result.warnings


def test_probe_given_nothing_adopted_when_probed_then_returns_none(world, existing_worktree):
    assert probe_resolves(existing_worktree, "myrepo-tst-2", world["home"]) is None


def test_probe_given_the_transcript_in_the_wrong_project_dir_when_probed_then_returns_none(world, existing_worktree):
    """The probe must fail when a transcript exists but not where resume looks."""
    assert (world["src_dir"] / f"{UUID}.jsonl").is_file()
    assert probe_resolves(existing_worktree, "myrepo-tst-2", world["home"]) is None


def test_probe_given_the_transcript_under_a_different_title_when_probed_then_returns_none(world, existing_worktree):
    dest_dir = cc_project_dir(existing_worktree, world["home"])
    _write_transcript(dest_dir, UUID, "myrepo-tst-9", existing_worktree)
    assert probe_resolves(existing_worktree, "myrepo-tst-2", world["home"]) is None


def test_adopt_given_the_probe_finds_the_wrong_file_when_adopted_then_reported_as_failed(
    world, adopt, existing_worktree, monkeypatch
):
    """The post-adopt probe must be able to fail, and say so.

    Standing in for the real defect class the probe exists to catch — a transcript
    written where ``ai c`` does not look — by making the probe return a different
    path than the one adoption wrote.
    """
    decoy = world["tmp"] / "decoy.jsonl"
    monkeypatch.setattr("ai_cli.session_adopt.probe_resolves", lambda *a, **k: decoy)
    result = adopt()
    assert any("post-adopt check FAILED" in w for w in result.warnings)


def test_cli_given_a_failed_probe_when_invoked_then_exits_nonzero(world, existing_worktree, monkeypatch):
    import ai_cli.session_adopt as module

    real = module.adopt_session

    def _adopt(repo_root, name, **kw):
        kw.setdefault("claude_home", world["home"])
        kw.setdefault("proc_dir", world["proc"])
        return real(world["repo"], name, **kw)

    monkeypatch.setattr(module, "adopt_session", _adopt)
    monkeypatch.setattr("ai_cli.session.detect_repo_root", lambda: world["repo"])
    monkeypatch.setattr(module, "probe_resolves", lambda *a, **k: world["tmp"] / "decoy.jsonl")
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-y"])
    assert code == 1
    assert "post-adopt check FAILED" in err


def test_adopt_given_a_retitle_whose_original_stops_resolving_when_adopted_then_warned(
    world, adopt, collision, monkeypatch
):
    """The both-directions check must also report the reverse failure.

    Adopting under a new title must leave the original title still resolving; if
    it does not, the transcript that kept it is not where it should be.
    """
    _add_worktree(world["repo"], "myrepo-tst-1")

    def _probe(dest_root, title, home=None):
        return None if title == "myrepo-tst-2" else probe_resolves(dest_root, title, home)

    monkeypatch.setattr("ai_cli.session_adopt.probe_resolves", _probe)
    result = adopt(on_collision="retitle", new_title="myrepo-tst-1")
    assert any("no longer resolves" in w for w in result.warnings)


def test_adopt_given_the_title_holder_is_a_bare_session_when_retitled_then_it_is_not_reported_as_lost(world, adopt):
    """A holder that never had a worktree still counts as resolving.

    The probe used to look only in ``.worktrees/<old title>``. A bare session — the
    population this command exists to migrate — never had a worktree, so that path
    cannot exist and the warning fired on every successful bare adoption. Measured
    on a real adoption before the fix.

    A warning that always fires is worse than none: it trains the operator to
    ignore the channel meant to carry real failures. Deliberately does NOT patch
    ``probe_resolves`` -- the whole point is which directories the real one is
    pointed at.
    """
    _add_worktree(world["repo"], "myrepo-tst-1")
    # A SECOND claimant on the same title, in the repo ROOT's project dir rather
    # than in a worktree. That is what makes it the bare case: the `collision`
    # fixture puts its claimant inside .worktrees/myrepo-tst-2, where the old probe
    # happened to be looking.
    _write_transcript(world["src_dir"], OTHER_UUID, "myrepo-tst-2", world["repo"], extra_lines=40)

    result = adopt(on_collision="retitle", new_title="myrepo-tst-1")

    assert result.retitled_from == "myrepo-tst-2"
    assert not (world["repo"] / ".worktrees" / "myrepo-tst-2").exists()
    assert not any("no longer resolves" in w for w in result.warnings), result.warnings


def test_adopt_given_a_retitle_with_no_collision_when_adopted_then_the_old_title_is_not_reported_as_lost(world, adopt):
    """With no other claimant there is nothing for the old title to lose.

    ``-c retitle`` is also how an operator corrects a title ``ai c <n>`` can never
    address — a generated name carrying a leading dash or a doubled index. In that
    use there is exactly one claimant, so after the retitle the old title is
    *expected* to resolve nowhere, and the check fired anyway and told the operator
    to go verify a transcript that never existed. The warning describes a resolved
    collision: whoever kept the title should still resolve. With no collision
    there is no such party, so there is nothing to check.

    Deliberately does NOT patch ``probe_resolves`` — what is under test is whether
    the check runs at all, not where it looks.
    """
    _add_worktree(world["repo"], "myrepo-tst-1")
    assert len(find_title_candidates(world["repo"], "myrepo-tst-2", world["home"])) == 1

    result = adopt(on_collision="retitle", new_title="myrepo-tst-1")

    assert result.retitled_from == "myrepo-tst-2"
    assert result.resolved is not None
    assert not any("no longer resolves" in w for w in result.warnings), result.warnings


def test_adopt_given_move_semantics_when_adopted_then_source_transcript_is_gone(world, adopt, existing_worktree):
    adopt()
    assert not (world["src_dir"] / f"{UUID}.jsonl").exists()


# ---- malformed and unreadable inputs ----------------------------------------


def test_live_sessions_given_an_unparseable_record_when_scanned_then_skipped(world):
    (world["home"] / "sessions" / "bad.json").write_text("not json at all")
    _mark_live(world, 4242, "session-1", world["repo"])
    assert [s.pid for s in live_sessions(world["home"], world["proc"])] == [4242]


def test_live_sessions_given_a_record_that_is_not_an_object_when_scanned_then_skipped(world):
    (world["home"] / "sessions" / "list.json").write_text("[1, 2, 3]")
    assert live_sessions(world["home"], world["proc"]) == []


def test_live_sessions_given_a_nonnumeric_pid_when_scanned_then_skipped(world):
    (world["home"] / "sessions" / "weird.json").write_text(json.dumps({"pid": "not-a-pid", "name": "session-1"}))
    assert live_sessions(world["home"], world["proc"]) == []


def test_live_sessions_given_no_sessions_dir_when_scanned_then_empty(tmp_path):
    assert live_sessions(tmp_path / "absent", tmp_path / "proc") == []


def test_pid_live_given_a_nonpositive_pid_when_checked_then_not_live(world):
    from ai_cli.session_adopt import _pid_is_live

    assert _pid_is_live(0, world["proc"]) is False


def test_pid_live_given_no_proc_filesystem_when_checked_then_psutil_answers(tmp_path, monkeypatch):
    """macOS and Windows have no /proc, so the check falls through to psutil."""
    import psutil

    from ai_cli.session_adopt import _pid_is_live

    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid == 777)
    assert _pid_is_live(777, tmp_path / "no-proc-here") is True
    assert _pid_is_live(778, tmp_path / "no-proc-here") is False


def test_pid_live_given_psutil_unavailable_when_checked_then_assumed_live(tmp_path, monkeypatch):
    """Unable to tell must mean "live" — the other guess moves files under a running session.

    ``ai_cli.process_probe`` is dropped from ``sys.modules`` as well as hiding
    ``psutil``: it imports psutil at module scope, so a machine without psutil fails
    at *that* import, and leaving the already-imported module cached would simulate
    nothing.
    """
    import builtins

    from ai_cli.session_adopt import _pid_is_live

    real_import = builtins.__import__

    def _no_psutil(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError("no psutil")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "ai_cli.process_probe", raising=False)
    monkeypatch.setattr(builtins, "__import__", _no_psutil)
    assert _pid_is_live(778, tmp_path / "no-proc-here") is True


def test_dir_size_given_a_file_that_vanishes_mid_scan_when_measured_then_skipped(tmp_path, monkeypatch):
    from ai_cli.session_adopt import _dir_size

    (tmp_path / "a.txt").write_text("12345")
    real_stat = Path.stat

    def _flaky_stat(self, *args, **kwargs):
        if self.name == "a.txt":
            raise OSError("vanished")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _flaky_stat)
    assert _dir_size(tmp_path) == 0


def test_describe_given_a_transcript_with_no_recorded_cwd_when_described_then_cwd_is_empty(world):
    path = world["src_dir"] / "e0000000-0000-4000-8000-000000000000.jsonl"
    path.write_text(_record(type="user", customTitle="myrepo-tst-8") + "\n")
    from ai_cli.session_adopt import describe_candidate

    candidate = describe_candidate(path)
    assert candidate.cwd == "" and "<unrecorded>" in candidate.describe()


def test_describe_given_a_transcript_with_unparseable_lines_when_described_then_they_are_skipped(world):
    path = world["src_dir"] / "e1000000-0000-4000-8000-000000000000.jsonl"
    path.write_text("not json\n\n" + _record(type="user", cwd="/somewhere", customTitle="myrepo-tst-8") + "\n")
    from ai_cli.session_adopt import describe_candidate

    assert describe_candidate(path).cwd == "/somewhere"


def test_describe_given_a_missing_file_when_described_then_zeroed_rather_than_raising(tmp_path):
    from ai_cli.session_adopt import describe_candidate

    candidate = describe_candidate(tmp_path / "absent.jsonl")
    assert candidate.size == 0 and candidate.lines == 0 and candidate.mtime == 0.0


def test_retitle_given_unparseable_lines_when_retitled_then_they_are_byte_preserved(world):
    path = world["src_dir"] / "e2000000-0000-4000-8000-000000000000.jsonl"
    path.write_text("not json at all\n" + _record(type="user", customTitle="myrepo-tst-8") + "\n")
    retitle_transcript(path, "myrepo-tst-8", "myrepo-tst-9")
    assert path.read_text().splitlines()[0] == "not json at all"
    assert transcript_title(path) == "myrepo-tst-9"


def test_retitle_given_a_write_failure_when_retitled_then_the_temp_file_is_removed(world, monkeypatch):
    path = world["src_dir"] / f"{UUID}.jsonl"
    before = path.read_bytes()

    def _boom(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr("ai_cli.session_adopt.os.replace", _boom)
    with pytest.raises(OSError):
        retitle_transcript(path, "myrepo-tst-2", "myrepo-tst-9")
    assert path.read_bytes() == before
    assert not list(world["src_dir"].glob("*.retitle-tmp"))


def test_merge_tasks_given_a_source_with_no_numeric_task_files_when_merged_then_no_op(world):
    source = world["home"] / "tasks" / "session-11111111"
    source.mkdir(parents=True)
    (source / "notes.txt").write_text("not a task")
    dest = world["home"] / "tasks" / "myrepo-tst-2"
    assert merge_task_namespace(source, dest) == []
    assert not dest.exists()


def test_merge_tasks_given_an_unparseable_task_file_when_merged_then_moved_verbatim(world):
    source = world["home"] / "tasks" / "session-11111111"
    source.mkdir(parents=True)
    (source / "1.json").write_text("not json at all")
    dest = _tasks(world["home"], "myrepo-tst-2", {"1": "dest one"})
    merge_task_namespace(source, dest)
    assert (dest / "2.json").read_text() == "not json at all"
    assert not (source / "1.json").exists()


def test_merge_tasks_given_the_same_namespace_for_source_and_dest_when_merged_then_no_op(world):
    same = _tasks(world["home"], "myrepo-tst-2", {"1": "one"})
    assert merge_task_namespace(same, same) == []
    assert json.loads((same / "1.json").read_text())["subject"] == "one"


def test_adopt_given_an_adoption_when_recorded_cwds_checked_then_they_point_at_the_worktree(
    world, adopt, existing_worktree
):
    result = adopt()
    first = json.loads(result.migration.dest_jsonl.read_text().splitlines()[0])
    assert first["cwd"] == str(existing_worktree)


# ---- worktree handling -------------------------------------------------------


def test_adopt_given_an_existing_worktree_when_adopted_then_it_is_reused_not_recreated(
    world, adopt, existing_worktree, monkeypatch
):
    sentinel = existing_worktree / "uncommitted.txt"
    sentinel.write_text("work in progress\n")
    calls = []

    def _reuse(*args, **kwargs):
        calls.append((args, kwargs))
        return existing_worktree, False

    monkeypatch.setattr("ai_cli.session.create_worktree", _reuse)
    result = adopt()
    assert not result.worktree_created
    assert sentinel.read_text() == "work in progress\n"
    assert calls == [(("myrepo-tst-2",), {"with_status": True, "repo_root": world["repo"]})]


def test_adopt_given_a_missing_worktree_when_adopted_then_it_is_created(world, adopt, monkeypatch):
    target = world["repo"] / ".worktrees" / "myrepo-tst-2"

    def _create(ai_name, *, with_status, repo_root):
        return _add_worktree(world["repo"], ai_name), True

    monkeypatch.setattr("ai_cli.session.create_worktree", _create)
    result = adopt()
    assert result.worktree_created and result.dest_root == target


def test_adopt_given_worktree_creation_fails_when_adopted_then_raises_without_moving(world, adopt, monkeypatch):
    monkeypatch.setattr("ai_cli.session.create_worktree", lambda *args, **kwargs: None)
    with pytest.raises(AdoptionError, match="could not create"):
        adopt()
    assert (world["src_dir"] / f"{UUID}.jsonl").is_file()


# ---- the destination must BE a worktree, not merely a directory of that name --
#
# ``.worktrees/<name>`` carries two incompatible meanings. This launcher wants it
# to be the session's own checkout; per-task agent worktrees are nested INSIDE it
# as ``<name>/<task>/<leaf>``. A session started from a repository ROOT — exactly
# the population this command exists to migrate — therefore finds its agent
# container sitting where its own checkout must go.
#
# The old check was ``wt_dir.is_dir()``, which cannot tell a checkout from any
# other directory. Adoption reported success into a destination holding no
# repository content at all, and the only signal in the dry run was the ABSENCE
# of a "worktree to create" line.


def test_adopt_given_a_destination_of_mere_debris_when_adopted_then_the_slot_is_self_healed(world, adopt):
    """A plain directory of debris is MOVED ASIDE and adoption proceeds.

    This asserted ``AdoptionError`` until 2026-09-06. That contract was superseded
    deliberately by ``56ca234`` — *"feat: self-heal orphaned
    worktree slots instead of refusing"* — so the refusal it asserted is the behaviour
    the fleet chose to remove, not a guard that regressed. The earlier revision of this
    docstring records the same thing happening once before, at ``0165e25`` for the EMPTY
    slot; debris was added to keep it reaching the guard. Self-healing has since
    subsumed the debris case too.

    Discriminating, and this is why the test is still worth having: self-healing is
    scoped to slots holding nothing of value. The very next test puts NESTED AGENT
    WORKTREES carrying unpushed commits in the same slot and still requires
    ``AdoptionError``. So the pair asserts the real contract — recover what is
    disposable, refuse what would endanger work — rather than either half alone.

    Asserted by CONTENT, not by absence of an exception: the debris must be findable
    in the timestamped sibling afterwards. A self-heal that deleted the directory
    would satisfy "adoption succeeded" and is exactly the failure worth catching.

    The transcript is asserted to have ARRIVED, not to have been left alone. The
    superseded refusal version checked ``src_dir`` was untouched, which was right for a
    refusal and is wrong here: a successful adoption is supposed to move the transcript,
    so the old assertion would now pass only if adoption had silently done nothing.
    """
    plain = world["repo"] / ".worktrees" / "myrepo-tst-2"
    plain.mkdir(parents=True)
    (plain / "debris.txt").write_text("not a checkout", encoding="utf-8")

    result = adopt()

    recovered = [p for p in (world["repo"] / ".worktrees").iterdir() if p.name.startswith("myrepo-tst-2-orphaned-")]
    assert len(recovered) == 1, (
        "the debris slot must be moved aside exactly once, not deleted and not left "
        f"in place; found: {sorted(p.name for p in (world['repo'] / '.worktrees').iterdir())}"
    )
    assert (recovered[0] / "debris.txt").read_text(encoding="utf-8") == "not a checkout", (
        "the recovered directory must still hold its contents — self-healing relocates, it does not discard"
    )
    dest = cc_project_dir(plain, world["home"]) / f"{UUID}.jsonl"
    assert result.migration.dest_jsonl == dest and dest.is_file(), (
        "adoption must actually complete into the healed slot, not merely decline to "
        f"raise; dest_jsonl={result.migration.dest_jsonl}"
    )


def test_adopt_given_a_destination_holding_nested_agent_worktrees_when_adopted_then_refused(world, adopt):
    """The real shape: the slot is a CONTAINER of per-task agent worktrees."""
    nested = world["repo"] / ".worktrees" / "myrepo-tst-2" / "task-1" / "leaf"
    _git("worktree", "add", "-q", "--detach", str(nested), cwd=world["repo"])
    (nested / "agent-work.md").write_text("only here\n")
    _git("add", "-A", cwd=nested)
    _git("commit", "-q", "-m", "unpushed agent work", cwd=nested)

    with pytest.raises(AdoptionError, match="not a worktree"):
        adopt()

    assert (nested / "agent-work.md").read_text() == "only here\n", "nested work must be untouched"
    assert (world["src_dir"] / f"{UUID}.jsonl").is_file()


def test_adopt_given_a_collided_destination_when_refused_then_the_error_says_what_to_do(world, adopt):
    """The refusal must be actionable — which path, and the relocation to run."""
    nested = world["repo"] / ".worktrees" / "myrepo-tst-2" / "task-1" / "leaf"
    _git("worktree", "add", "-q", "--detach", str(nested), cwd=world["repo"])

    with pytest.raises(AdoptionError) as caught:
        adopt()

    message = str(caught.value)
    assert str(world["repo"] / ".worktrees" / "myrepo-tst-2") in message
    assert "git worktree move" in message


def test_adopt_given_a_collided_destination_when_previewed_then_the_dry_run_also_refuses(world, adopt):
    """The dry run must refuse too, or the collision is discovered only after writing.

    A preview that reports success is how this defect stayed invisible: the only
    difference in the output was a line that did *not* appear.
    """
    (world["repo"] / ".worktrees" / "myrepo-tst-2").mkdir(parents=True)

    with pytest.raises(AdoptionError, match="not a worktree"):
        adopt(dry_run=True)


def test_adopt_given_a_registered_destination_worktree_when_adopted_then_it_proceeds(world, adopt, existing_worktree):
    """Positive control: a genuine worktree in the slot must still be adopted into.

    Without this the refusals above would pass just as well against an
    implementation that refuses every destination.
    """
    result = adopt()
    assert result.dest_root == existing_worktree
    assert result.resolved == result.migration.dest_jsonl


# ---- CC task namespaces ------------------------------------------------------


def test_namespace_candidates_given_a_uuid_when_derived_then_short_and_full_forms_offered():
    assert task_namespace_candidates(UUID) == [f"session-{UUID[:8]}", UUID]


def test_namespace_candidates_given_no_uuid_when_derived_then_empty():
    assert task_namespace_candidates("") == []


def _tasks(base: Path, ns: str, ids_to_subjects: dict[str, str], blocks=None) -> Path:
    directory = base / "tasks" / ns
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for task_id, subject in ids_to_subjects.items():
        payload = {"id": task_id, "subject": subject, "status": "pending", "blocks": (blocks or {}).get(task_id, [])}
        (directory / f"{task_id}.json").write_text(json.dumps(payload))
    return directory


def test_merge_tasks_given_colliding_ids_when_merged_then_existing_files_are_not_clobbered(world):
    source = _tasks(world["home"], "session-11111111", {"1": "source one", "2": "source two"})
    dest = _tasks(world["home"], "myrepo-tst-2", {"1": "dest one"})
    moves = merge_task_namespace(source, dest)
    assert json.loads((dest / "1.json").read_text())["subject"] == "dest one"
    subjects = {json.loads(p.read_text())["subject"] for p in dest.glob("*.json")}
    assert subjects == {"dest one", "source one", "source two"}
    assert len(moves) == 2 and sum(1 for m in moves if m.renumbered_from) == 1


def test_merge_tasks_given_a_renumbered_task_when_merged_then_its_id_field_matches_its_filename(world):
    source = _tasks(world["home"], "session-11111111", {"1": "source one"})
    dest = _tasks(world["home"], "myrepo-tst-2", {"1": "dest one"})
    merge_task_namespace(source, dest)
    moved = json.loads((dest / "2.json").read_text())
    assert moved["subject"] == "source one" and moved["id"] == "2"


def test_merge_tasks_given_references_between_moved_tasks_when_renumbered_then_references_are_remapped(world):
    source = _tasks(world["home"], "session-11111111", {"1": "a", "2": "b"}, blocks={"1": ["2"]})
    dest = _tasks(world["home"], "myrepo-tst-2", {"1": "dest one", "2": "dest two"})
    merge_task_namespace(source, dest)
    remapped = next(
        json.loads(p.read_text()) for p in dest.glob("*.json") if json.loads(p.read_text())["subject"] == "a"
    )
    blocked = next(p.stem for p in dest.glob("*.json") if json.loads(p.read_text())["subject"] == "b")
    assert remapped["blocks"] == [blocked]


def test_merge_tasks_given_no_collision_when_merged_then_ids_are_preserved(world):
    source = _tasks(world["home"], "session-11111111", {"3": "keep three"})
    dest = _tasks(world["home"], "myrepo-tst-2", {"1": "dest one"})
    moves = merge_task_namespace(source, dest)
    assert (dest / "3.json").is_file()
    assert moves[0].renumbered_from is None


def test_merge_tasks_given_a_missing_source_namespace_when_merged_then_no_op(world):
    dest = world["home"] / "tasks" / "myrepo-tst-2"
    assert merge_task_namespace(world["home"] / "tasks" / "nope", dest) == []
    assert not dest.exists()


def test_merge_tasks_given_a_dry_run_when_merged_then_files_stay_put(world):
    source = _tasks(world["home"], "session-11111111", {"1": "source one"})
    dest = _tasks(world["home"], "myrepo-tst-2", {"1": "dest one"})
    moves = merge_task_namespace(source, dest, dry_run=True)
    assert len(moves) == 1
    assert (source / "1.json").is_file()
    assert json.loads((dest / "1.json").read_text())["subject"] == "dest one"
    assert not (dest / "2.json").exists()


def test_adopt_given_a_uuid_task_namespace_when_adopted_then_tasks_land_in_the_pinned_namespace(
    world, adopt, existing_worktree
):
    _tasks(world["home"], f"session-{UUID[:8]}", {"1": "unpinned work"})
    result = adopt()
    pinned = world["home"] / "tasks" / "myrepo-tst-2"
    assert json.loads((pinned / "1.json").read_text())["subject"] == "unpinned work"
    assert len(result.tasks_moved) == 1


def test_adopt_given_an_explicit_task_namespace_when_adopted_then_that_namespace_is_used(
    world, adopt, existing_worktree
):
    _tasks(world["home"], "some-other-namespace", {"1": "explicit"})
    adopt(task_namespace="some-other-namespace")
    assert json.loads((world["home"] / "tasks" / "myrepo-tst-2" / "1.json").read_text())["subject"] == "explicit"


# ---- auto-memory -------------------------------------------------------------


def test_memory_given_a_source_memory_dir_when_adopted_then_copied_not_moved(tmp_path):
    source, dest = tmp_path / "src", tmp_path / "dst"
    (source / "memory").mkdir(parents=True)
    (source / "memory" / "MEMORY.md").write_text("state\n")
    copied, conflicts = adopt_memory(source, dest)
    assert (dest / "memory" / "MEMORY.md").read_text() == "state\n"
    assert (source / "memory" / "MEMORY.md").read_text() == "state\n", "the source root may still have sessions"
    assert copied and not conflicts


def test_memory_given_a_file_already_in_the_destination_when_adopted_then_kept_and_reported(tmp_path):
    source, dest = tmp_path / "src", tmp_path / "dst"
    (source / "memory").mkdir(parents=True)
    (source / "memory" / "MEMORY.md").write_text("incoming\n")
    (dest / "memory").mkdir(parents=True)
    (dest / "memory" / "MEMORY.md").write_text("the worktree's own\n")
    copied, conflicts = adopt_memory(source, dest)
    assert (dest / "memory" / "MEMORY.md").read_text() == "the worktree's own\n"
    assert not copied and len(conflicts) == 1


def test_memory_given_nested_memory_files_when_adopted_then_the_tree_shape_is_kept(tmp_path):
    source, dest = tmp_path / "src", tmp_path / "dst"
    (source / "memory" / "topics").mkdir(parents=True)
    (source / "memory" / "topics" / "a.md").write_text("a\n")
    adopt_memory(source, dest)
    assert (dest / "memory" / "topics" / "a.md").read_text() == "a\n"


def test_memory_given_no_source_memory_when_adopted_then_no_op(tmp_path):
    source, dest = tmp_path / "src", tmp_path / "dst"
    source.mkdir()
    assert adopt_memory(source, dest) == ([], [])
    assert not dest.exists()


def test_memory_given_a_dry_run_when_adopted_then_reported_but_not_written(tmp_path):
    source, dest = tmp_path / "src", tmp_path / "dst"
    (source / "memory").mkdir(parents=True)
    (source / "memory" / "MEMORY.md").write_text("state\n")
    copied, _ = adopt_memory(source, dest, dry_run=True)
    assert len(copied) == 1
    assert not (dest / "memory").exists()


def test_adopt_given_a_session_with_memory_when_adopted_then_memory_is_copied_into_the_worktree(
    world, adopt, existing_worktree
):
    (world["src_dir"] / "memory").mkdir()
    (world["src_dir"] / "memory" / "MEMORY.md").write_text("carried over\n")
    result = adopt()
    dest_memory = cc_project_dir(existing_worktree, world["home"]) / "memory" / "MEMORY.md"
    assert dest_memory.read_text() == "carried over\n"
    assert (world["src_dir"] / "memory" / "MEMORY.md").is_file()
    assert len(result.memory_copied) == 1


# ---- dry run and idempotence -------------------------------------------------


def test_adopt_given_a_dry_run_when_previewed_then_nothing_is_written(world, adopt, existing_worktree):
    _tasks(world["home"], f"session-{UUID[:8]}", {"1": "unpinned work"})
    (world["src_dir"] / "memory").mkdir()
    (world["src_dir"] / "memory" / "MEMORY.md").write_text("state\n")
    result = adopt(dry_run=True)
    assert result.dry_run
    assert (world["src_dir"] / f"{UUID}.jsonl").is_file()
    assert not cc_project_dir(existing_worktree, world["home"]).exists()
    assert (world["home"] / "tasks" / f"session-{UUID[:8]}" / "1.json").is_file()
    assert not (world["home"] / "tasks" / "myrepo-tst-2").exists()
    assert result.tasks_moved and result.memory_copied


def test_adopt_given_a_missing_worktree_and_a_dry_run_when_previewed_then_no_worktree_is_created(world, adopt):
    result = adopt(dry_run=True)
    assert result.worktree_created and not result.dest_root.exists()
    assert result.source_lines == 3


def test_adopt_given_an_already_adopted_session_when_rerun_then_it_is_a_no_op(world, adopt, existing_worktree):
    first = adopt()
    dest = first.migration.dest_jsonl
    before = dest.read_bytes()
    second = adopt()
    assert second.already_adopted
    assert second.migration is None and not second.tasks_moved and not second.memory_copied
    assert dest.read_bytes() == before


def test_adopt_given_nothing_to_adopt_and_nothing_adopted_when_run_then_raises(world, adopt, existing_worktree):
    with pytest.raises(AdoptionError, match="no transcript titled"):
        adopt(name="myrepo-tst-9")


# ---- bulk mode ---------------------------------------------------------------


def test_titled_sessions_given_several_transcripts_when_listed_then_each_title_once(world):
    _write_transcript(world["src_dir"], OTHER_UUID, "myrepo-tst-3", world["repo"])
    assert sorted(titled_sessions(world["repo"], world["home"])) == ["myrepo-tst-2", "myrepo-tst-3"]


def test_adopt_all_given_one_collision_when_run_then_the_batch_continues(world, monkeypatch):
    _write_transcript(world["src_dir"], OTHER_UUID, "myrepo-tst-3", world["repo"])
    # myrepo-tst-2 collides with a transcript already in its worktree.
    wt2 = _add_worktree(world["repo"], "myrepo-tst-2")
    _write_transcript(cc_project_dir(wt2, world["home"]), "33333333-2222-4333-8444-555555555555", "myrepo-tst-2", wt2)
    _add_worktree(world["repo"], "myrepo-tst-3")

    outcomes = dict(adopt_all(world["repo"], claude_home=world["home"], proc_dir=world["proc"]))
    assert isinstance(outcomes["myrepo-tst-2"], TitleCollision)
    adopted = outcomes["myrepo-tst-3"]
    assert isinstance(adopted, AdoptionResult)
    assert adopted.resolved is not None, "the rest of the batch must still be adopted"


def test_adopt_all_given_no_titled_sessions_when_run_then_empty(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert adopt_all(repo, claude_home=tmp_path / "home", proc_dir=tmp_path / "proc") == []


# ---- CLI surface -------------------------------------------------------------


@pytest.fixture
def cli_world(world, existing_worktree, monkeypatch):
    """Bind the CLI's implicit home/proc/repo lookups to the fake world."""
    import ai_cli.session_adopt as module

    real_adopt_session = module.adopt_session
    real_adopt_all = module.adopt_all

    def _adopt_session(repo_root, name, **kw):
        kw.setdefault("claude_home", world["home"])
        kw.setdefault("proc_dir", world["proc"])
        return real_adopt_session(world["repo"], name, **kw)

    def _adopt_all(repo_root, **kw):
        kw.setdefault("claude_home", world["home"])
        kw.setdefault("proc_dir", world["proc"])
        return real_adopt_all(world["repo"], **kw)

    monkeypatch.setattr(module, "adopt_session", _adopt_session)
    monkeypatch.setattr(module, "adopt_all", _adopt_all)
    monkeypatch.setattr("ai_cli.session.detect_repo_root", lambda: world["repo"])
    return world


def test_cli_given_a_dry_run_when_invoked_then_reports_the_plan_and_exits_zero(cli_world):
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-n"])
    assert code == 0
    assert "Would adopt myrepo-tst-2" in out
    assert "resume:" not in out


def test_cli_given_dry_run_with_resume_artifacts_when_invoked_then_lists_move_conflict_and_stale_lock(
    cli_world, monkeypatch
):
    wt = cli_world["repo"] / ".worktrees" / "myrepo-tst-2"
    _write_transcript(cc_project_dir(wt, cli_world["home"]), OTHER_UUID, "myrepo-tst-2", wt)
    _add_worktree(cli_world["repo"], "myrepo-tst-4")
    root = _adopt_resume_tree(cli_world["home"], "myrepo-tst-2")
    conflict_target = root / "outbox" / "myrepo-tst-4.md"
    conflict_target.write_text("existing\n", encoding="utf-8")
    stale_lock = root / "pollers" / f"myrepo-tst-2__{ATTEMPT}.lock"
    stale_lock.write_text("", encoding="utf-8")
    monkeypatch.setattr("ai_cli.session_adopt._lock_state", lambda *_args, **_kwargs: "stale")

    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-c", "retitle", "-I", "4", "-n"])

    assert code == 0, err
    assert "resume: 5 artifact(s)" in out
    assert "history/myrepo-tst-2.jsonl -> myrepo-tst-4.jsonl" in out
    assert "outbox/myrepo-tst-2.md -> myrepo-tst-4.md SKIPPED (target exists)" in out
    assert f"pollers/myrepo-tst-2__{ATTEMPT}.lock removed (lock, no live holder)" in out
    assert (root / "history" / "myrepo-tst-2.jsonl").exists()
    assert not (root / "history" / "myrepo-tst-4.jsonl").exists()
    assert stale_lock.exists()


def test_cli_given_an_adoption_when_confirmed_then_reports_the_resolve_probe(cli_world):
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-y"])
    assert code == 0
    assert "resolve probe" in out and f"{UUID}.jsonl" in out


def test_cli_given_a_collision_when_invoked_then_exits_nonzero_printing_both_candidates(cli_world):
    wt = cli_world["repo"] / ".worktrees" / "myrepo-tst-2"
    _write_transcript(cc_project_dir(wt, cli_world["home"]), OTHER_UUID, "myrepo-tst-2", wt, extra_lines=40)
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2"])
    assert code == 1
    assert UUID in err and OTHER_UUID in err
    assert "MB" in err and "lines=" in err and "cwd=" in err
    assert "-c retitle" in err


def test_cli_given_a_collision_and_yes_when_invoked_then_the_gate_still_holds(cli_world):
    wt = cli_world["repo"] / ".worktrees" / "myrepo-tst-2"
    other = _write_transcript(cc_project_dir(wt, cli_world["home"]), OTHER_UUID, "myrepo-tst-2", wt)
    before = (cli_world["src_dir"] / f"{UUID}.jsonl").read_bytes()
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-y"])
    assert code == 1, "-y must not bypass the duplicate-title gate"
    assert "-y/--yes does not cover it" in err
    assert (cli_world["src_dir"] / f"{UUID}.jsonl").read_bytes() == before
    assert other.is_file()


def test_cli_given_retitle_without_a_title_or_index_when_invoked_then_refused(cli_world):
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-c", "retitle", "-y"])
    assert code == 1
    assert "human-confirmed title" in err


def test_cli_given_retitle_with_a_confirmed_index_when_invoked_then_the_new_title_is_derived(cli_world):
    wt = cli_world["repo"] / ".worktrees" / "myrepo-tst-2"
    _write_transcript(cc_project_dir(wt, cli_world["home"]), OTHER_UUID, "myrepo-tst-2", wt)
    _add_worktree(cli_world["repo"], "myrepo-tst-4")
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-c", "retitle", "-I", "4", "-y"])
    assert code == 0, err
    assert "retitled 'myrepo-tst-2' -> 'myrepo-tst-4'" in out
    assert probe_resolves(cli_world["repo"] / ".worktrees" / "myrepo-tst-4", "myrepo-tst-4", cli_world["home"])


def test_cli_given_no_name_and_no_all_flag_when_invoked_then_refused(cli_world):
    code, out, err = run_cli(["ai", "adopt-session"])
    assert code == 1
    assert "NAME is required" in err


def test_cli_given_session_ran_in_worktree_when_adopted_without_source_flag_then_auto_detects_worktree_slug(cli_world):
    wt = cli_world["repo"] / ".claude" / "worktrees" / "feature-a"
    _git("worktree", "add", "-q", "-b", "wt-feature-a", str(wt), "origin/main", cwd=cli_world["repo"])
    wt_slug_dir = cc_project_dir(wt, cli_world["home"])
    _write_transcript(wt_slug_dir, OTHER_UUID, "myrepo-tst-7", wt)

    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-7", "-y"])

    assert code == 0, err
    assert "Adopted myrepo-tst-7" in out
    assert probe_resolves(cli_world["repo"] / ".worktrees" / "myrepo-tst-7", "myrepo-tst-7", cli_world["home"])


def test_cli_given_matching_title_in_two_worktrees_when_adopted_without_source_then_refuses_listing_both(cli_world):
    wt_a = cli_world["repo"] / ".claude" / "worktrees" / "feature-a"
    wt_b = cli_world["repo"] / ".claude" / "worktrees" / "feature-b"
    _git("worktree", "add", "-q", "-b", "wt-feature-a", str(wt_a), "origin/main", cwd=cli_world["repo"])
    _git("worktree", "add", "-q", "-b", "wt-feature-b", str(wt_b), "origin/main", cwd=cli_world["repo"])
    _write_transcript(cc_project_dir(wt_a, cli_world["home"]), OTHER_UUID, "myrepo-tst-7", wt_a)
    _write_transcript(
        cc_project_dir(wt_b, cli_world["home"]), "cccccccc-0000-4000-8000-000000000003", "myrepo-tst-7", wt_b
    )

    code, _out, err = run_cli(["ai", "adopt-session", "myrepo-tst-7", "-y"])

    assert code == 1
    assert "multiple worktrees" in err
    assert str(wt_a.resolve()) in err
    assert str(wt_b.resolve()) in err
    assert "-s/--source" in err


def test_cli_given_wrong_title_in_source_dir_when_adopted_then_error_lists_available_titles(cli_world):
    wt = cli_world["repo"] / ".claude" / "worktrees" / "feature-a"
    _git("worktree", "add", "-q", "-b", "wt-feature-a", str(wt), "origin/main", cwd=cli_world["repo"])
    _write_transcript(cc_project_dir(wt, cli_world["home"]), OTHER_UUID, "actual-title", wt)

    code, _out, err = run_cli(["ai", "adopt-session", "wrong-title", "-s", str(wt), "-y"])

    assert code == 1
    assert "found titles: 'actual-title'" in err
    assert "-t/--transcript" in err


@pytest.fixture
def orphaned_transcript(cli_world):
    """The session's transcript lives only under a project directory whose source is gone.

    The repo-root copy is removed, and the transcript is written under the project
    directory of a path that never existed on disk, so ``-s/--source`` has nothing
    to point at.
    """
    (cli_world["src_dir"] / f"{UUID}.jsonl").unlink()
    gone = cli_world["tmp"] / "projects" / "myproject-deleted-checkout"
    assert not gone.exists()
    return _write_transcript(cc_project_dir(gone, cli_world["home"]), UUID, "myrepo-tst-2", gone)


def test_cli_given_a_transcript_whose_source_is_gone_when_adopted_without_t_then_not_found(
    cli_world, orphaned_transcript
):
    """The control: with neither -s nor -t the adoption cannot find the transcript."""
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-y"])
    assert code == 1
    assert f"{UUID}.jsonl" not in out


def test_cli_given_a_transcript_whose_source_is_gone_when_adopted_with_t_then_it_resolves(
    cli_world, orphaned_transcript
):
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-t", str(orphaned_transcript), "-y"])
    assert code == 0, err
    assert "resolve probe" in out and f"{UUID}.jsonl" in out
    adopted = cc_project_dir(cli_world["repo"] / ".worktrees" / "myrepo-tst-2", cli_world["home"]) / f"{UUID}.jsonl"
    assert adopted.is_file()


def test_cli_given_both_t_and_s_when_invoked_then_refused_before_anything_is_written(cli_world, orphaned_transcript):
    code, out, err = run_cli(
        ["ai", "adopt-session", "myrepo-tst-2", "--transcript", str(orphaned_transcript), "-s", str(cli_world["repo"])]
    )
    assert code == 1
    assert "-t/--transcript" in err and "-s/--source" in err
    assert orphaned_transcript.is_file()


def test_cli_given_t_naming_a_transcript_with_another_title_when_invoked_then_refused(cli_world, orphaned_transcript):
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-7", "-t", str(orphaned_transcript), "-y"])
    assert code == 1
    assert "myrepo-tst-7" in err and str(orphaned_transcript) in err


def test_cli_given_a_live_session_when_invoked_then_exits_nonzero(cli_world):
    _mark_live(cli_world, 4242, "myrepo-tst-2", cli_world["repo"])
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2", "-y"])
    assert code == 1
    assert "still" in err and "running" in err


def test_cli_given_bulk_mode_when_invoked_then_each_session_is_reported(cli_world):
    _write_transcript(cli_world["src_dir"], OTHER_UUID, "myrepo-tst-3", cli_world["repo"])
    _add_worktree(cli_world["repo"], "myrepo-tst-3")
    code, out, err = run_cli(["ai", "adopt-session", "-a", "-n"])
    assert code == 0
    assert "myrepo-tst-2" in out and "myrepo-tst-3" in out
    assert "2 adopted, 0 skipped" in out


def test_cli_given_bulk_mode_with_a_collision_when_invoked_then_the_rest_still_adopt(cli_world):
    _write_transcript(cli_world["src_dir"], OTHER_UUID, "myrepo-tst-3", cli_world["repo"])
    _add_worktree(cli_world["repo"], "myrepo-tst-3")
    wt = cli_world["repo"] / ".worktrees" / "myrepo-tst-2"
    _write_transcript(cc_project_dir(wt, cli_world["home"]), "33333333-2222-4333-8444-555555555555", "myrepo-tst-2", wt)
    code, out, err = run_cli(["ai", "adopt-session", "-a", "-y"])
    assert code == 1
    assert "Paused on myrepo-tst-2" in err
    assert "Adopted myrepo-tst-3" in out
    assert "1 adopted, 1 skipped" in out


def test_cli_given_bulk_mode_with_nothing_titled_when_invoked_then_reports_nothing_to_adopt(cli_world, monkeypatch):
    monkeypatch.setattr("ai_cli.session_adopt.titled_sessions", lambda *a, **k: [])
    code, out, err = run_cli(["ai", "adopt-session", "-a"])
    assert code == 0
    assert "No titled sessions" in out


def test_cli_given_a_declined_confirmation_when_prompted_then_nothing_is_adopted(cli_world, monkeypatch):
    monkeypatch.setattr("click.confirm", lambda *a, **k: False)
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2"])
    assert code == 1
    assert "Aborted" in err
    assert (cli_world["src_dir"] / f"{UUID}.jsonl").is_file()


def test_cli_given_an_accepted_confirmation_when_prompted_then_the_session_is_adopted(cli_world, monkeypatch):
    monkeypatch.setattr("click.confirm", lambda *a, **k: True)
    code, out, err = run_cli(["ai", "adopt-session", "myrepo-tst-2"])
    assert code == 0
    assert "Adopted myrepo-tst-2" in out


def test_cli_given_an_index_on_an_unindexed_name_when_invoked_then_refused(cli_world):
    code, out, err = run_cli(["ai", "adopt-session", "noindex", "-I", "4", "-y"])
    assert code == 1
    assert "cannot derive a prefix" in err


def test_cli_given_every_option_when_help_requested_then_each_has_a_short_and_long_form():
    """CLI convention: no long-only flags (CLAUDE.md)."""
    from ai_cli.main import cmd_adopt_session

    for param in cmd_adopt_session.params:
        if not isinstance(param, __import__("click").Option):
            continue
        shorts = [o for o in param.opts if len(o) == 2 and o.startswith("-") and not o.startswith("--")]
        longs = [o for o in param.opts if o.startswith("--")]
        assert shorts and longs, f"{param.name} needs both a short and a long form, has {param.opts}"


# --- the worktree binding: adoption must SURVIVE a resume ---------------------
#
# The bug these cover: adoption moved the transcript into the slot, every
# adoption test passed, and yet the session came back un-adopted hours later. A
# transcript that ever entered a worktree mid-session carries a ``worktree-state``
# record holding an absolute ``originalCwd``. Claude Code restores that binding on
# resume and, when the worktree is left, returns the session to ``originalCwd``
# and renames the transcript into *that* directory's project directory — undoing
# the move. So these exercise the resume-AFTER-adopt transition, not adoption
# alone; adoption-only coverage is precisely what let the defect ship.


def _write_worktree_transcript(project_dir: Path, uuid: str, title: str, cwd: Path) -> Path:
    """A transcript that entered a since-deleted agent worktree mid-session.

    The tail has the shape the real defect had: an entry into an agent worktree,
    then a relocation back to ``cwd``, leaving a stale binding that points at a
    directory which is not the adopted slot.
    """
    project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stale_worktree = cwd / ".claude" / "worktrees" / "agent-deleted"
    lines = [
        _record(type="user", sessionId=uuid, cwd=str(cwd), customTitle=title),
        _record(type="assistant", sessionId=uuid, cwd=str(cwd), customTitle=title),
        worktree_state_record(uuid, cwd, stale_worktree),
        _record(type="relocated", relocatedCwd=str(stale_worktree), sessionId=uuid),
        _record(type="assistant", sessionId=uuid, cwd=str(stale_worktree)),
        _record(type="relocated", relocatedCwd=str(cwd), sessionId=uuid),
    ]
    path = project_dir / f"{uuid}.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.fixture
def worktree_world(world):
    """``world``, but the adoptable session carries a stale worktree binding."""
    (world["src_dir"] / f"{UUID}.jsonl").unlink()
    _write_worktree_transcript(world["src_dir"], UUID, "myrepo-tst-2", world["repo"])
    return world


def test_relocation_replay_given_an_unadopted_worktree_transcript_when_resumed_then_it_leaves_the_slot(
    worktree_world, existing_worktree
):
    """Positive control for the probe: on an un-neutralised file the replay DOES move it.

    Without this the passing tests below prove nothing — a replay that never
    relocates anything would 'pass' against any implementation at all.
    """
    home = worktree_world["home"]
    slot_dir = cc_project_dir(existing_worktree, home)
    planted = _write_worktree_transcript(slot_dir, UUID, "myrepo-tst-2", worktree_world["repo"])

    after = cc_relocation_on_exit(planted, home)

    assert after != planted
    assert after.parent == cc_project_dir(worktree_world["repo"], home)
    assert not planted.exists()


def test_adopt_given_a_transcript_carrying_worktree_state_when_adopted_then_the_binding_is_cleared(
    worktree_world, adopt, existing_worktree
):
    result = adopt()

    assert result.worktree_records_cleared > 0
    records = [
        json.loads(line)
        for line in result.migration.dest_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    bindings = [r for r in records if r.get("type") == "worktree-state"]
    assert bindings, "the worktree-state records are kept, only neutralised"
    assert all(r["worktreeSession"] is None for r in bindings)
    stamps = [r for r in records if r.get("type") == "relocated"]
    assert stamps and all(r["relocatedCwd"] == str(existing_worktree) for r in stamps)


def test_adopt_given_a_worktree_state_session_when_resumed_after_adoption_then_the_transcript_stays_in_the_slot(
    worktree_world, adopt, existing_worktree
):
    """The adopted state survives the resume that used to undo it."""
    home = worktree_world["home"]
    adopted = adopt().migration.dest_jsonl

    after = cc_relocation_on_exit(adopted, home)

    assert after == adopted
    assert adopted.is_file()
    assert adopted.parent == cc_project_dir(existing_worktree, home)
    assert probe_resolves(existing_worktree, "myrepo-tst-2", home) == adopted


def test_adopt_given_a_worktree_state_session_when_resumed_twice_then_it_stays_in_the_slot_both_times(
    worktree_world, adopt, existing_worktree
):
    """Stability across repeated resumes — one clean resume is not enough."""
    home = worktree_world["home"]
    adopted = adopt().migration.dest_jsonl

    for _ in range(2):
        assert cc_relocation_on_exit(adopted, home) == adopted
        assert probe_resolves(existing_worktree, "myrepo-tst-2", home) == adopted


def test_adopt_given_a_worktree_state_session_when_adopted_then_the_conversation_is_preserved(
    worktree_world, adopt, existing_worktree
):
    """No data loss: only session-metadata records change, never conversation records."""
    source = worktree_world["src_dir"] / f"{UUID}.jsonl"
    metadata = ("worktree-state", "relocated")
    before = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]

    adopted = adopt().migration.dest_jsonl

    after = [json.loads(line) for line in adopted.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(after) == len(before)
    assert [r.get("type") for r in after] == [r.get("type") for r in before]
    assert [r for r in after if r.get("type") in metadata] != [r for r in before if r.get("type") in metadata]
    assert transcript_title(adopted) == "myrepo-tst-2"


def test_neutralise_given_a_transcript_without_worktree_state_when_called_then_nothing_changes(world):
    """A session that never entered a worktree is not rewritten, not even to a temp file."""
    path = world["src_dir"] / f"{UUID}.jsonl"
    before = path.read_bytes()
    identity = (path.stat().st_ino, path.stat().st_mtime_ns)
    listing = sorted(path.parent.iterdir())

    assert neutralise_worktree_state(path, world["repo"] / ".worktrees" / "myrepo-tst-2") == 0
    assert path.read_bytes() == before
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == identity, "a no-op must not replace the file"
    assert sorted(path.parent.iterdir()) == listing


def test_neutralise_given_an_unparseable_line_when_called_then_it_survives_byte_identical(world):
    """A malformed line is never rewritten or dropped."""
    slot = world["repo"] / ".worktrees" / "myrepo-tst-2"
    path = world["src_dir"] / "broken.jsonl"
    path.write_text(
        "not json at all\n" + worktree_state_record(UUID, world["repo"], world["repo"] / "wt") + "\n",
        encoding="utf-8",
    )

    assert neutralise_worktree_state(path, slot) == 1
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "not json at all"
    assert json.loads(lines[1])["worktreeSession"] is None


def test_neutralise_given_the_replace_failing_when_called_then_the_original_survives_with_no_debris(world, monkeypatch):
    """Failure path: an interrupted rewrite leaves the original intact and no temp file."""
    from ai_cli import session_adopt

    _write_worktree_transcript(world["src_dir"], UUID, "myrepo-tst-2", world["repo"])
    path = world["src_dir"] / f"{UUID}.jsonl"
    before = path.read_bytes()

    def boom(*a, **k):
        raise OSError("disk went away")

    monkeypatch.setattr(session_adopt.os, "replace", boom)
    with pytest.raises(OSError):
        neutralise_worktree_state(path, world["repo"] / ".worktrees" / "myrepo-tst-2")

    assert path.read_bytes() == before
    assert not list(world["src_dir"].glob("*.worktree-tmp"))


# ---- the resume hand-off tree ----------------------------------
#
# The resume tree is keyed by session *name*, so a retitle orphans it. Every tree
# below is built under tmp_path: no test reads or writes the real ~/.claude/resume,
# which is live, hot and swept by a running supervisor.

OLD_KEY = "oldname"
NEW_KEY = "newname"

#: A 32-hex attempt id and a 10-digit unix timestamp, the shapes the real tree uses.
ATTEMPT = "3c2b4d35e474e4d970d849bd8f141fb4"
OTHER_ATTEMPT = "b4a1493472762251eaa8b27bca72e483"
STAMP = "1789956827"


def _no_holders(_target: str) -> str:
    """An ``lsof`` that reports the lock is held by nobody."""
    return "\n"


def _one_holder(_target: str) -> str:
    """An ``lsof`` that reports a live pid holding the lock."""
    return "4242\n"


@pytest.fixture
def resume_tree(tmp_path):
    """A resume tree with every keying shape the real one was measured to use.

    Includes three populations that must survive untouched: a *different* session
    whose name merely extends this one's (``oldname-generic-dragon``, a shape
    measured in the real tree), the hash-keyed and UUID-named files that share the
    tree, and a ``disarmed/`` latch.
    """
    root = tmp_path / "resume"
    files = {
        # bare key, plus a compound suffix
        "outbox": [f"{OLD_KEY}.md"],
        "logs": [f"{OLD_KEY}.log"],
        "history": [f"{OLD_KEY}.jsonl"],
        "notices": [f"{OLD_KEY}.delivered.md", f"{OLD_KEY}.md"],
        # hyphen separator
        "attempts": [f"{OLD_KEY}-{ATTEMPT}.json", f"{OLD_KEY}-{OTHER_ATTEMPT}.json"],
        "confirmed": [f"{OLD_KEY}-{STAMP}.md"],
        "failed": [f"{OLD_KEY}-1790019934.md"],
        "injected": [f"{OLD_KEY}-1790458317.md"],
        # double underscore separator — missed entirely by a `<key>-` match
        "pollers": [f"{OLD_KEY}__{ATTEMPT}.json"],
    }
    for subdir, names in files.items():
        (root / subdir).mkdir(parents=True)
        for name in names:
            (root / subdir / name).write_text(f"content of {name}\n", encoding="utf-8")

    # A different session whose name extends this key.
    foreign = [
        ("logs", f"{OLD_KEY}-generic-dragon.log"),
        ("confirmed", f"{OLD_KEY}-generic-dragon-{STAMP}.md"),
        ("pollers", f"{OLD_KEY}-generic-dragon__{ATTEMPT}.json"),
        # `oldname-3` is a plausible sibling index, and `-3` is not an id.
        ("logs", f"{OLD_KEY}-3.log"),
    ]
    # Not session-keyed at all: an attempt hash, a digest, a stage, a UUID log.
    unkeyed = [
        ("consumed", ATTEMPT),
        ("sensing", "2a3e558d1f6eecefc4d3851c43b2a50e1f27051603201d704b9054575ef9330e.history"),
        ("state", "stage-0.stage"),
        ("logs", "038d5e2a-348f-4480-9c18-b571e79fe9e1.log"),
    ]
    for subdir, name in foreign + unkeyed:
        (root / subdir).mkdir(parents=True, exist_ok=True)
        (root / subdir / name).write_text(f"content of {name}\n", encoding="utf-8")

    # Latch state, not a record.
    (root / "disarmed").mkdir()
    (root / "disarmed" / OLD_KEY).write_text(f"{int(time.time())} compact-budget\n", encoding="utf-8")

    (root / "debug").mkdir()
    return root


@pytest.fixture
def migrate(resume_tree):
    """Migrate this tree's key, with the lock probe injected so no lsof is spawned."""

    def _migrate(old=OLD_KEY, new=NEW_KEY, **kw):
        kw.setdefault("resume_root", resume_tree)
        kw.setdefault("lsof_fn", _no_holders)
        return migrate_resume_artifacts(old, new, **kw)

    return _migrate


def _relative(paths, root) -> set[str]:
    """Paths relative to ``root``, always with ``/`` separators.

    `as_posix()` rather than `str()`: on Windows `str()` yields `attempts\\key.json`, which
    never equals the `attempts/key.json` literals these tests compare against, so three
    assertions failed there for a reason that has nothing to do with the behaviour under
    test. The separator is an artefact of the assertion, so it is normalised in the helper
    rather than by writing platform-specific expectations at every call site.
    """
    return {p.relative_to(root).as_posix() for p in paths}


def test_artifacts_given_every_keying_shape_when_scanned_then_all_of_them_are_found(resume_tree):
    """AC1: discovery covers every subdirectory, including both separators."""
    found = _relative(resume_artifacts(resume_tree, OLD_KEY), resume_tree)

    assert found == {
        f"outbox/{OLD_KEY}.md",
        f"logs/{OLD_KEY}.log",
        f"history/{OLD_KEY}.jsonl",
        f"notices/{OLD_KEY}.delivered.md",
        f"notices/{OLD_KEY}.md",
        f"attempts/{OLD_KEY}-{ATTEMPT}.json",
        f"attempts/{OLD_KEY}-{OTHER_ATTEMPT}.json",
        f"confirmed/{OLD_KEY}-{STAMP}.md",
        "failed/oldname-1790019934.md",
        "injected/oldname-1790458317.md",
        f"pollers/{OLD_KEY}__{ATTEMPT}.json",
    }


def test_artifacts_given_a_session_whose_name_extends_the_key_when_scanned_then_its_files_are_not_claimed(
    resume_tree,
):
    """A prefix match is not a key match: `oldname-generic-dragon` is someone else."""
    found = _relative(resume_artifacts(resume_tree, OLD_KEY), resume_tree)

    assert not [name for name in found if "generic-dragon" in name]
    assert f"logs/{OLD_KEY}-3.log" not in found


def test_artifacts_given_hash_and_uuid_named_files_when_scanned_then_they_are_not_claimed(resume_tree):
    """`consumed/`, `sensing/`, `state/` and the UUID logs are not session-keyed."""
    found = _relative(resume_artifacts(resume_tree, OLD_KEY), resume_tree)

    assert not [name for name in found if name.startswith(("consumed/", "sensing/", "state/"))]
    assert "logs/038d5e2a-348f-4480-9c18-b571e79fe9e1.log" not in found


def test_artifacts_given_a_disarm_latch_when_scanned_then_it_is_excluded(resume_tree):
    """A disarm marker suppresses arming, so re-keying it would carry the latch over."""
    found = _relative(resume_artifacts(resume_tree, OLD_KEY), resume_tree)

    assert f"disarmed/{OLD_KEY}" not in found
    assert (resume_tree / "disarmed" / OLD_KEY).exists()


def test_migrate_given_a_retitled_key_when_migrated_then_every_artifact_is_reachable_under_it(migrate, resume_tree):
    """AC1: after the migration the new key finds everything and the old key nothing."""
    migrate()

    assert _relative(resume_artifacts(resume_tree, NEW_KEY), resume_tree) == {
        f"outbox/{NEW_KEY}.md",
        f"logs/{NEW_KEY}.log",
        f"history/{NEW_KEY}.jsonl",
        f"notices/{NEW_KEY}.delivered.md",
        f"notices/{NEW_KEY}.md",
        f"attempts/{NEW_KEY}-{ATTEMPT}.json",
        f"attempts/{NEW_KEY}-{OTHER_ATTEMPT}.json",
        f"confirmed/{NEW_KEY}-{STAMP}.md",
        "failed/newname-1790019934.md",
        "injected/newname-1790458317.md",
        f"pollers/{NEW_KEY}__{ATTEMPT}.json",
    }
    assert resume_artifacts(resume_tree, OLD_KEY) == []


def test_migrate_given_an_append_only_history_when_migrated_then_it_is_moved_not_copied(migrate, resume_tree):
    """A copy would leave two partial series that both look authoritative."""
    migrate()

    assert not (resume_tree / "history" / f"{OLD_KEY}.jsonl").exists()
    assert (resume_tree / "history" / f"{NEW_KEY}.jsonl").read_text() == f"content of {OLD_KEY}.jsonl\n"


def test_migrate_given_archival_subdirs_when_migrated_then_they_are_rekeyed_too(migrate, resume_tree):
    """The key is a lookup index: an audit trail no reader can find has failed."""
    migrate()

    assert (resume_tree / "confirmed" / f"{NEW_KEY}-{STAMP}.md").exists()
    assert (resume_tree / "failed" / "newname-1790019934.md").exists()


def test_migrate_given_a_foreign_session_when_migrated_then_its_files_are_untouched(migrate, resume_tree):
    foreign = resume_tree / "pollers" / f"{OLD_KEY}-generic-dragon__{ATTEMPT}.json"
    migrate()

    assert foreign.exists()
    assert (resume_tree / "logs" / f"{OLD_KEY}-generic-dragon.log").exists()
    assert (resume_tree / "logs" / f"{OLD_KEY}-3.log").exists()


def test_migrate_given_a_lock_with_no_live_holder_when_migrated_then_it_is_removed_not_rekeyed(migrate, resume_tree):
    """AC2: a re-keyed stale lock blocks the very mechanism being repaired."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")

    moves = migrate(lsof_fn=_no_holders)

    assert not lock.exists()
    assert not (resume_tree / "pollers" / f"{NEW_KEY}__{ATTEMPT}.lock").exists()
    assert [m.action for m in moves if m.source == lock] == ["remove-stale-lock"]


def test_migrate_given_a_lock_with_a_live_holder_when_migrated_then_it_follows_the_new_key(migrate, resume_tree):
    """AC2's converse: deleting a held lock would break a running poller."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")

    migrate(lsof_fn=_one_holder)

    assert not lock.exists()
    assert (resume_tree / "pollers" / f"{NEW_KEY}__{ATTEMPT}.lock").exists()


def test_migrate_given_a_lock_whose_holder_cannot_be_probed_when_migrated_then_it_is_left_alone(migrate, resume_tree):
    """Failure path: neither migrated (cannot block the new key) nor deleted."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")

    def unavailable(_target: str) -> str:
        raise OSError("lsof is not on PATH")

    moves = migrate(lsof_fn=unavailable)

    assert lock.exists()
    assert not (resume_tree / "pollers" / f"{NEW_KEY}__{ATTEMPT}.lock").exists()
    assert [m.action for m in moves if m.source == lock] == ["unprovable-lock"]


posix_lsof = pytest.mark.skipif(sys.platform == "win32", reason="lsof probes POSIX hosts only")


def _attempt_locks(resume_tree, count):
    locks = [resume_tree / "attempts" / f"{OLD_KEY}-{n:032x}.lock" for n in range(count)]
    for lock in locks:
        lock.write_text("", encoding="utf-8")
    return locks


@posix_lsof
def test_migrate_given_many_locks_and_lsof_on_path_when_migrated_then_one_lsof_run_classifies_them_all(
    resume_tree, tmp_path, monkeypatch
):
    """One lsof per lock cost minutes per plan for a session with hundreds of locks."""
    locks = _attempt_locks(resume_tree, 3)
    held = locks[1]
    calls = tmp_path / "lsof-calls.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "lsof"
    fake.write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\nprintf "p4242\\nf3\\nn%s\\n" "{os.path.realpath(held)}"\nexit 1\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1
    actions = {m.source: m.action for m in moves if m.source.suffix == ".lock"}
    assert actions == {locks[0]: "remove-stale-lock", held: "move", locks[2]: "remove-stale-lock"}
    assert (resume_tree / "attempts" / f"{NEW_KEY}{held.name[len(OLD_KEY) :]}").exists()
    assert not locks[0].exists() and not locks[2].exists()


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs a real lsof")
def test_migrate_given_a_lock_this_process_holds_open_when_migrated_with_real_lsof_then_only_it_follows_the_new_key(
    resume_tree,
):
    """The batched probe against the real lsof: an open handle is a holder, an unopened lock is stale."""
    locks = _attempt_locks(resume_tree, 2)
    with locks[0].open("r", encoding="utf-8"):
        moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    actions = {m.source: m.action for m in moves if m.source.suffix == ".lock"}
    assert actions == {locks[0]: "move", locks[1]: "remove-stale-lock"}


def _fake_proc(tmp_path, *, nspid="4242", locks=""):
    """A ``/proc`` stand-in: a ``self/status`` and a ``locks`` table, no processes yet."""
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "status").write_text(f"Name:\tpython\nNSpid:\t{nspid}\n", encoding="utf-8")
    (proc / "locks").write_text(locks, encoding="utf-8")
    return proc


def _visible_process(proc, pid, *targets):
    """A process whose fd table is readable, each fd a symlink to one of ``targets``."""
    fd = proc / str(pid) / "fd"
    fd.mkdir(parents=True)
    for n, target in enumerate(targets):
        (fd / str(n)).symlink_to(target)


def _hidden_process(proc, pid):
    """A process whose fd table cannot be listed, as another user's is to a non-root caller.

    A regular file where the directory should be fails ``listdir`` for any caller,
    root included, so the test does not depend on who runs it.
    """
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "fd").write_text("", encoding="utf-8")


def _locks_line(path, pid=4243):
    """A ``/proc/locks`` row for an exclusive ``flock`` on ``path``, in the kernel's format."""
    st = Path(path).stat()
    return f"1: FLOCK  ADVISORY  WRITE {pid} {os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino} 0 EOF\n"


@pytest.fixture
def no_lsof(monkeypatch):
    """No ``lsof`` on PATH; the returned setter points the fallback at a fake ``/proc``."""
    from ai_cli import session_adopt

    monkeypatch.setattr(session_adopt.shutil, "which", lambda _name: None)

    def _use(proc):
        monkeypatch.setattr(session_adopt, "_PROC", proc)

    return _use


linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the /proc fallback is Linux-only")


@linux_only
def test_migrate_given_no_lsof_and_a_process_with_the_lock_open_when_migrated_then_it_follows_the_new_key(
    resume_tree, tmp_path, no_lsof
):
    """A holder found in a readable fd table proves the lock held."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")
    proc = _fake_proc(tmp_path)
    _visible_process(proc, 100, resume_tree / "outbox" / f"{OLD_KEY}.md")
    _visible_process(proc, 101, "/dev/null", lock)
    _hidden_process(proc, 1)
    no_lsof(proc)

    moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    assert [m.action for m in moves if m.source == lock] == ["move"]
    assert (resume_tree / "pollers" / f"{NEW_KEY}__{ATTEMPT}.lock").exists()


@linux_only
def test_migrate_given_no_lsof_and_a_hidden_process_holding_the_flock_when_migrated_then_it_follows_the_new_key(
    resume_tree, tmp_path, no_lsof
):
    """``/proc/locks`` lists every holder's lock by device and inode, readable fd table or not."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")
    proc = _fake_proc(tmp_path, locks=_locks_line(lock))
    _hidden_process(proc, 4243)
    no_lsof(proc)

    moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    assert [m.action for m in moves if m.source == lock] == ["move"]


@linux_only
def test_migrate_given_no_lsof_and_no_holder_anywhere_when_migrated_then_the_stale_lock_is_removed(
    resume_tree, tmp_path, no_lsof
):
    """The reported defect: with no lsof every lock was left in place though none was held.

    A hidden fd table does not block the answer here, because the caller is in the
    host's own pid namespace, where ``/proc/locks`` shows every lock on the machine.
    """
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")
    other = tmp_path / "unrelated.lock"
    other.write_text("", encoding="utf-8")
    proc = _fake_proc(tmp_path, locks=_locks_line(other))
    _visible_process(proc, 100, other)
    _hidden_process(proc, 1)
    no_lsof(proc)

    moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    assert [m.action for m in moves if m.source == lock] == ["remove-stale-lock"]
    assert not lock.exists()
    assert not (resume_tree / "pollers" / f"{NEW_KEY}__{ATTEMPT}.lock").exists()


@linux_only
@pytest.mark.parametrize(
    ("nspid", "locks_readable"),
    [("4242\t7", True), ("4242", False)],
    ids=["nested-pid-namespace", "no-proc-locks"],
)
def test_migrate_given_no_lsof_and_a_hidden_process_that_could_hold_it_when_migrated_then_the_lock_is_left_alone(
    resume_tree, tmp_path, no_lsof, nspid, locks_readable
):
    """An unreadable fd table counts as a possible holder once ``/proc/locks`` cannot vouch for it."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")
    proc = _fake_proc(tmp_path, nspid=nspid)
    if not locks_readable:
        (proc / "locks").unlink()
    _visible_process(proc, 100, "/dev/null")
    _hidden_process(proc, 1)
    no_lsof(proc)

    moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    assert lock.exists()
    assert not (resume_tree / "pollers" / f"{NEW_KEY}__{ATTEMPT}.lock").exists()
    assert [m.action for m in moves if m.source == lock] == ["unprovable-lock"]


def test_migrate_given_no_lsof_and_no_proc_when_migrated_then_the_lock_is_left_alone(resume_tree, tmp_path, no_lsof):
    """A host without ``/proc`` has no probe at all, so nothing is proved."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")
    no_lsof(tmp_path / "no-proc-here")

    moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    assert lock.exists()
    assert [m.action for m in moves if m.source == lock] == ["unprovable-lock"]


def test_migrate_given_windows_when_migrated_then_the_lock_is_left_alone(resume_tree, tmp_path, no_lsof, monkeypatch):
    """Windows stays unprovable even where a ``/proc``-shaped directory happens to exist."""
    from ai_cli import session_adopt

    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")
    no_lsof(_fake_proc(tmp_path))
    monkeypatch.setattr(session_adopt.sys, "platform", "win32")

    moves = migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=resume_tree)

    assert lock.exists()
    assert [m.action for m in moves if m.source == lock] == ["unprovable-lock"]


def test_migrate_given_an_existing_target_when_migrated_then_it_is_kept_and_reported(migrate, resume_tree):
    """AC3: the target belongs to whoever holds the new name and may be its only copy."""
    occupied = resume_tree / "outbox" / f"{NEW_KEY}.md"
    occupied.write_text("the new name's own hand-off\n", encoding="utf-8")

    moves = migrate()

    assert occupied.read_text() == "the new name's own hand-off\n"
    assert (resume_tree / "outbox" / f"{OLD_KEY}.md").exists()
    conflicts = [m for m in moves if m.action == "conflict"]
    assert [m.source.name for m in conflicts] == [f"{OLD_KEY}.md"]
    assert "SKIPPED (target exists)" in conflicts[0].describe()


def test_migrate_given_a_dry_run_when_planned_then_the_plan_is_returned_and_nothing_moves(migrate, resume_tree):
    """AC4: a migration that cannot be previewed is worse than none."""
    before = sorted(p.name for p in resume_tree.rglob("*") if p.is_file())

    moves = migrate(dry_run=True)

    assert sorted(p.name for p in resume_tree.rglob("*") if p.is_file()) == before
    assert len(moves) == 11
    assert all(m.action == "move" for m in moves)
    assert f"outbox/{OLD_KEY}.md -> {NEW_KEY}.md" in [m.describe() for m in moves]


def test_migrate_given_a_dry_run_with_a_stale_lock_when_planned_then_the_lock_survives(migrate, resume_tree):
    """AC4 covers the destructive branch too: a preview deletes nothing."""
    lock = resume_tree / "pollers" / f"{OLD_KEY}__{ATTEMPT}.lock"
    lock.write_text("", encoding="utf-8")

    moves = migrate(dry_run=True, lsof_fn=_no_holders)

    assert lock.exists()
    assert [m.action for m in moves if m.source == lock] == ["remove-stale-lock"]


def test_migrate_given_an_absent_tree_when_migrated_then_it_succeeds_silently(tmp_path):
    """AC5: a machine that never wrote a resume artifact is not an error."""
    assert migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=tmp_path / "nothing-here") == []


def test_migrate_given_an_empty_tree_when_migrated_then_it_succeeds_silently(tmp_path):
    root = tmp_path / "resume"
    (root / "outbox").mkdir(parents=True)

    assert migrate_resume_artifacts(OLD_KEY, NEW_KEY, resume_root=root) == []


def test_migrate_given_an_unchanged_key_when_migrated_then_nothing_is_touched(resume_tree):
    """An adoption that keeps the name leaves a tree that is already correct."""
    before = sorted(p.name for p in resume_tree.rglob("*") if p.is_file())

    assert migrate_resume_artifacts(OLD_KEY, OLD_KEY, resume_root=resume_tree) == []
    assert sorted(p.name for p in resume_tree.rglob("*") if p.is_file()) == before


def _adopt_resume_tree(home: Path, key: str) -> Path:
    """One artifact per shape under a *fake* home's resume tree."""
    root = home / "resume"
    for subdir, name in (
        ("outbox", f"{key}.md"),
        ("history", f"{key}.jsonl"),
        ("attempts", f"{key}-{ATTEMPT}.json"),
        ("pollers", f"{key}__{ATTEMPT}.json"),
    ):
        (root / subdir).mkdir(parents=True, exist_ok=True)
        (root / subdir / name).write_text(f"content of {name}\n", encoding="utf-8")
    return root


def test_adopt_given_a_retitle_when_adopted_then_the_resume_artifacts_follow_the_new_name(world, adopt, collision):
    """AC1 through the command: the adopted session's next window still gets its hand-off."""
    root = _adopt_resume_tree(world["home"], "myrepo-tst-2")

    result = adopt(on_collision="retitle", new_title="myrepo-tst-1")

    assert resume_artifacts(root, "myrepo-tst-2") == []
    assert _relative(resume_artifacts(root, "myrepo-tst-1"), root) == {
        "outbox/myrepo-tst-1.md",
        "history/myrepo-tst-1.jsonl",
        f"attempts/myrepo-tst-1-{ATTEMPT}.json",
        f"pollers/myrepo-tst-1__{ATTEMPT}.json",
    }
    assert {m.action for m in result.resume_moves} == {"move"}


def test_adopt_given_a_dry_run_retitle_when_planned_then_the_resume_tree_is_untouched(world, adopt, collision):
    """AC4 through the command."""
    root = _adopt_resume_tree(world["home"], "myrepo-tst-2")

    result = adopt(on_collision="retitle", new_title="myrepo-tst-1", dry_run=True)

    assert len(resume_artifacts(root, "myrepo-tst-2")) == 4
    assert resume_artifacts(root, "myrepo-tst-1") == []
    assert len(result.resume_moves) == 4


def test_adopt_given_a_resume_target_that_exists_when_adopted_then_it_is_kept_and_warned_about(world, adopt, collision):
    """AC3 and AC6 through the command: the conflict reaches the operator."""
    root = _adopt_resume_tree(world["home"], "myrepo-tst-2")
    occupied = root / "outbox" / "myrepo-tst-1.md"
    occupied.write_text("myrepo-tst-1's own hand-off\n", encoding="utf-8")

    result = adopt(on_collision="retitle", new_title="myrepo-tst-1")

    assert occupied.read_text() == "myrepo-tst-1's own hand-off\n"
    assert (root / "outbox" / "myrepo-tst-2.md").exists()
    assert any("was NOT re-keyed" in w for w in result.warnings)


def test_adopt_given_no_resume_tree_when_adopted_then_it_succeeds_with_no_moves(world, adopt, collision):
    """AC5 through the command."""
    result = adopt(on_collision="retitle", new_title="myrepo-tst-1")

    assert result.resume_moves == []
    assert not (world["home"] / "resume").exists()


# ---- artifacts under an EARLIER key, with no retitle in sight ---------------
#
# Migrating only `old_key -> new_key` covered the retitle path and quietly did
# nothing for every other case. Measured on a real adoption whose title was already
# correct: 1 artifact under the current key and 46 under three older ones, every one
# of which the retitle-only version left behind.


def _give_transcript_a_naming_history(world, *earlier_titles: str) -> Path:
    """Rewrite this world's transcript so it carries ``earlier_titles`` before its current one."""
    path = world["src_dir"] / f"{UUID}.jsonl"
    prelude = "\n".join(
        _record(type="user", sessionId=UUID, cwd=str(world["repo"]), customTitle=title) for title in earlier_titles
    )
    path.write_text(prelude + "\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    return path


def test_source_keys_given_a_renamed_transcript_when_collected_then_history_and_uuid_are_included(world):
    """The naming history IS the record of where older artifacts were filed."""
    path = _give_transcript_a_naming_history(world, "myrepo-tst-7", "myrepo-tst-8")

    keys = resume_source_keys(path, "myrepo-tst-2")

    # Oldest first, the current title dropped as the target, and the UUID last
    # because a bare session's key falls back to it.
    assert keys == ["myrepo-tst-7", "myrepo-tst-8", UUID]


def test_adopt_given_no_retitle_when_adopted_then_an_earlier_name_s_artifacts_still_move(world, adopt):
    """The regression this exists for: no rename happens, and the hand-off must STILL follow."""
    _give_transcript_a_naming_history(world, "myrepo-tst-9")
    root = _adopt_resume_tree(world["home"], "myrepo-tst-9")

    result = adopt()  # adopting under its CURRENT title, so nothing is retitled

    assert resume_artifacts(root, "myrepo-tst-9") == [], "artifacts were left under the old key"
    assert len(resume_artifacts(root, "myrepo-tst-2")) == 4
    assert {m.action for m in result.resume_moves} == {"move"}


def test_adopt_given_uuid_keyed_artifacts_when_adopted_then_they_move_to_the_name(world, adopt):
    """A bare session has no registry name, so its key is the session id."""
    root = _adopt_resume_tree(world["home"], UUID)

    result = adopt()

    assert resume_artifacts(root, UUID) == []
    assert len(resume_artifacts(root, "myrepo-tst-2")) == 4
    assert {m.action for m in result.resume_moves} == {"move"}


def test_adopt_given_two_earlier_names_sharing_a_filename_when_dry_run_then_the_second_is_a_conflict(world, adopt):
    """A dry run must predict what the real run does, including collisions between two old keys.

    Nothing moves during a dry run, so without tracking claims the second key would
    not see the destination the first already planned and both would report as
    moves — while a real run performs one move, one concat for the append-only
    history series, and conflicts for the non-append-only artifacts.
    """
    _give_transcript_a_naming_history(world, "myrepo-tst-7", "myrepo-tst-8")
    _adopt_resume_tree(world["home"], "myrepo-tst-7")
    _adopt_resume_tree(world["home"], "myrepo-tst-8")

    result = adopt(dry_run=True)

    actions = Counter(m.action for m in result.resume_moves)
    assert actions["move"] == 4, actions
    assert actions["concat"] == 1, actions
    assert actions["conflict"] == 3, actions


def test_migrate_given_append_only_series_under_both_keys_when_migrated_then_concatenated_with_target_last(
    migrate, resume_tree
):
    """Append-only history and log series concatenate on conflict instead of skipping."""
    old_hist = resume_tree / "history" / f"{OLD_KEY}.jsonl"
    new_hist = resume_tree / "history" / f"{NEW_KEY}.jsonl"
    old_hist.write_text('{"seq":1}', encoding="utf-8")
    new_hist.write_text('{"seq":2}\n', encoding="utf-8")

    old_log = resume_tree / "logs" / f"{OLD_KEY}.log"
    new_log = resume_tree / "logs" / f"{NEW_KEY}.log"
    old_log.write_text("earlier stage\n", encoding="utf-8")
    new_log.write_text("current stage\n", encoding="utf-8")

    preview = migrate(dry_run=True)
    preview_concats = [m for m in preview if m.action == "concat"]
    assert {m.source.name for m in preview_concats} == {old_hist.name, old_log.name}
    assert all("concatenated (append-only series)" in m.describe() for m in preview_concats)
    assert old_hist.exists() and new_hist.read_text(encoding="utf-8") == '{"seq":2}\n'

    moves = migrate()
    concats = [m for m in moves if m.action == "concat"]
    assert {m.source.name for m in concats} == {old_hist.name, old_log.name}
    assert not old_hist.exists() and not old_log.exists()
    assert new_hist.read_text(encoding="utf-8") == '{"seq":1}\n{"seq":2}\n'
    assert new_log.read_text(encoding="utf-8") == "earlier stage\ncurrent stage\n"


@pytest.mark.parametrize(
    ("old_text", "new_text", "expected"),
    [
        ("", '{"seq":2}\n', '{"seq":2}\n'),
        ('{"seq":1}\n', "", '{"seq":1}\n'),
    ],
    ids=["empty-source", "empty-target"],
)
def test_migrate_given_empty_series_side_when_concatenated_then_no_spurious_blank_line(
    migrate, resume_tree, old_text, new_text, expected
):
    old_hist = resume_tree / "history" / f"{OLD_KEY}.jsonl"
    new_hist = resume_tree / "history" / f"{NEW_KEY}.jsonl"
    old_hist.write_text(old_text, encoding="utf-8")
    new_hist.write_text(new_text, encoding="utf-8")

    moves = migrate()

    assert [m.action for m in moves if m.source == old_hist] == ["concat"]
    assert not old_hist.exists()
    assert new_hist.read_text(encoding="utf-8") == expected


def _symlinks_supported() -> bool:
    with tempfile.TemporaryDirectory() as scratch:
        try:
            (Path(scratch) / "link").symlink_to(Path(scratch))
        except OSError:
            return False
    return True


needs_symlinks = pytest.mark.skipif(not _symlinks_supported(), reason="this host cannot create symlinks")


@needs_symlinks
def test_migrate_given_symlink_series_target_when_migrated_then_conflicts_instead_of_overwriting(
    migrate, resume_tree, tmp_path
):
    """Fail closed when either side of a colliding series is a symlink."""
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"outside":true}\n', encoding="utf-8")
    new_hist = resume_tree / "history" / f"{NEW_KEY}.jsonl"
    new_hist.symlink_to(outside)

    moves = migrate()

    assert [m.action for m in moves if m.source == resume_tree / "history" / f"{OLD_KEY}.jsonl"] == ["conflict"]
    assert (resume_tree / "history" / f"{OLD_KEY}.jsonl").exists()
    assert outside.read_text(encoding="utf-8") == '{"outside":true}\n'


def test_adopt_given_two_earlier_names_and_current_series_when_adopted_then_concatenated_in_order(world, adopt):
    """Multiple earlier keys plus an existing target concatenate chronologically and match dry-run."""
    first, second, current = "myrepo-tst-7", "myrepo-tst-8", "myrepo-tst-2"
    _give_transcript_a_naming_history(world, first, second)
    history = world["home"] / "resume" / "history"
    history.mkdir(parents=True)
    (history / f"{first}.jsonl").write_text('{"step":1}\n', encoding="utf-8")
    (history / f"{second}.jsonl").write_text('{"step":2}\n', encoding="utf-8")
    (history / f"{current}.jsonl").write_text('{"step":3}\n', encoding="utf-8")

    preview = adopt(dry_run=True)
    result = adopt()

    plan = [(m.source.name, m.action) for m in preview.resume_moves]
    assert plan == [(f"{first}.jsonl", "concat"), (f"{second}.jsonl", "concat")]
    assert [(m.source.name, m.action) for m in result.resume_moves] == plan
    assert sorted(p.name for p in history.iterdir()) == [f"{current}.jsonl"]
    assert (history / f"{current}.jsonl").read_text(encoding="utf-8") == '{"step":1}\n{"step":2}\n{"step":3}\n'
    assert not any("NOT re-keyed" in w for w in result.warnings)


def test_adopt_given_two_earlier_names_without_current_series_when_adopted_then_second_appends_to_first(world, adopt):
    """When target did not pre-exist, earlier keys land in chronological order (first then second)."""
    first, second, current = "myrepo-tst-7", "myrepo-tst-8", "myrepo-tst-2"
    _give_transcript_a_naming_history(world, first, second)
    history = world["home"] / "resume" / "history"
    history.mkdir(parents=True)
    (history / f"{first}.jsonl").write_text('{"step":1}\n', encoding="utf-8")
    (history / f"{second}.jsonl").write_text('{"step":2}\n', encoding="utf-8")

    preview = adopt(dry_run=True)
    result = adopt()

    plan = [(m.source.name, m.action) for m in preview.resume_moves]
    assert plan == [(f"{first}.jsonl", "move"), (f"{second}.jsonl", "concat")]
    assert [(m.source.name, m.action) for m in result.resume_moves] == plan
    assert sorted(p.name for p in history.iterdir()) == [f"{current}.jsonl"]
    assert (history / f"{current}.jsonl").read_text(encoding="utf-8") == '{"step":1}\n{"step":2}\n'
    assert not any("NOT re-keyed" in w for w in result.warnings)


def test_adopt_given_two_earlier_names_each_with_a_notified_marker_when_adopted_then_the_latest_epoch_is_kept(
    world, adopt
):
    """Poller markers under every key merge onto the target, and the preview predicts each merge."""
    first, second, current = "myrepo-tst-7", "myrepo-tst-8", "myrepo-tst-2"
    _give_transcript_a_naming_history(world, first, second)
    pollers = world["home"] / "resume" / "pollers"
    pollers.mkdir(parents=True)
    marker = f"__{ATTEMPT}.notified"
    for key, epoch in ((first, 1700200000), (second, 1700000000), (current, 1700100000)):
        (pollers / f"{key}{marker}").write_text(f"{epoch}\n", encoding="utf-8")

    preview = adopt(dry_run=True)
    result = adopt()

    plan = [(m.source.name, m.action, m.kept) for m in preview.resume_moves]
    assert plan == [(f"{first}{marker}", "merge", 1700200000), (f"{second}{marker}", "merge", 1700200000)]
    assert [(m.source.name, m.action, m.kept) for m in result.resume_moves] == plan
    assert sorted(p.name for p in pollers.iterdir()) == [f"{current}{marker}"]
    assert (pollers / f"{current}{marker}").read_text(encoding="utf-8") == "1700200000\n"
    assert not any("NOT re-keyed" in w for w in result.warnings)
