import gc
import json
import re
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ai_cli.messaging import NATSClient
from ai_cli.session_script import get_engine_script
from ai_cli.sync import (
    SyncConfig,
    _default_remote_bare_url,
    _detect_foreign_home,
    _detect_foreign_home_in_history,
    _home_relative,
    _parse_flags,
    _pre_pull_push_memories,
    _push_to_remote,
    _release_pid_file,
    _remote_newer_files,
    _replicate_to_worktrees,
    _sync_projects_root,
    _wait_for_dream_completion,
    apply_history_file,
    apply_pull_files,
    apply_task_files,
    auto_watch_enabled,
    clean_worktree_cc_dirs,
    denormalize_project_name,
    detect_jsonl_divergence,
    file_hash,
    get_local_prefix,
    get_source_machine,
    git_commit_staged,
    init_staging_repo,
    is_cc_active_locally,
    is_cc_active_on_server,
    is_jsonl_file,
    is_memory_file,
    load_sync_config,
    normalize_project_path,
    notify_conflicts,
    purge_phantom_history_entries,
    repair_worktree_cc_dir,
    replicate_history_to_worktrees,
    retranslate_project_jsonls,
    rewrite_transcript_for_local_projects,
    should_sync_file,
    stage_history_file,
    stage_project_files,
    stage_task_files,
    sync_pull,
    sync_push,
    sync_watch,
    translate_cwd_paths,
)

# Fixed prefix strings for tests — mirror what get_local_prefix() would return on each platform
_MAC_PREFIX = "-Users-user-projects-"
_SERVER_PREFIX = "-home-user-projects-"


# ---------------------------------------------------------------------------
# normalize_project_path
# ---------------------------------------------------------------------------


def test_given_cc_dir_names_when_normalized_and_denormalized_then_each_maps_as_tabled():
    normalize_rows = [
        ("-Users-user-projects-myproject", _MAC_PREFIX, "myproject"),
        ("-Users-user-projects-myproject--worktrees-session-1", _MAC_PREFIX, "myproject--worktrees-session-1"),
        ("-home-user-projects-myproject", _SERVER_PREFIX, "myproject"),
        ("-home-user-projects-myproject", _MAC_PREFIX, None),
        ("-Users-user-projects-aurion", _MAC_PREFIX, "aurion"),
        ("-home-user-projects-myproject--worktrees-session-2", _SERVER_PREFIX, "myproject--worktrees-session-2"),
    ]
    denormalize_rows = [
        ("myproject", _MAC_PREFIX, "-Users-user-projects-myproject"),
        ("myproject--worktrees-session-1", _MAC_PREFIX, "-Users-user-projects-myproject--worktrees-session-1"),
        ("aurion", _SERVER_PREFIX, "-home-user-projects-aurion"),
    ]
    wrong = [r for r in normalize_rows if normalize_project_path(r[0], r[1]) != r[2]]
    wrong += [r for r in denormalize_rows if denormalize_project_name(r[0], r[1]) != r[2]]
    cc_dir = "-Users-user-projects-myproject--worktrees-session-3"
    bare = normalize_project_path(cc_dir, _MAC_PREFIX)
    if bare is None or denormalize_project_name(bare, _MAC_PREFIX) != cc_dir:
        wrong.append(("roundtrip", cc_dir, bare))
    assert wrong == []


# ---------------------------------------------------------------------------
# denormalize_project_name
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# get_local_prefix
# ---------------------------------------------------------------------------


def test_get_local_prefix_consistent_with_home():
    """get_local_prefix should encode Path.home() and append -projects-."""
    import re

    home = str(Path.home())
    expected = re.sub(r"[^a-zA-Z0-9]", "-", home) + "-projects-"
    assert get_local_prefix() == expected


def test_given_windows_jsonl_path_when_foreign_home_detected_then_preserves_drive_prefix(tmp_path):
    jsonl_path = tmp_path / "conversation.jsonl"
    foreign_path = r"C:\Users\foreign\projects\myproject"
    local_home = r"D:\Users\local"
    jsonl_path.write_text(json.dumps({"cwd": foreign_path}) + "\n")

    with patch("pathlib.Path.home", return_value=Path(local_home)):
        assert _detect_foreign_home(jsonl_path) == r"C:\Users\foreign"
        translated = translate_cwd_paths(jsonl_path.read_bytes(), r"C:\Users\foreign")

    assert json.loads(translated)["cwd"] == r"D:\Users\local\projects\myproject"


# ---------------------------------------------------------------------------
# is_memory_file
# ---------------------------------------------------------------------------


def test_given_session_paths_when_classified_then_memory_and_jsonl_files_are_recognised():
    memory_rows = [
        ("MEMORY.md", True),
        ("memory/user_profile.md", True),
        ("myproject/memory/project_current_work.md", True),
        ("conversations.jsonl", False),
        ("tool-results/uuid/result.json", False),
        ("memory/MEMORY.md", True),
    ]
    jsonl_rows = [
        ("abc-uuid.jsonl", True),
        ("MEMORY.md", False),
        ("conflict-2026-03-23T14-30-00.jsonl", True),
    ]
    wrong = [r for r in memory_rows if is_memory_file(Path(r[0])) is not r[1]]
    wrong += [("jsonl", *r) for r in jsonl_rows if is_jsonl_file(Path(r[0])) is not r[1]]
    assert wrong == []


# ---------------------------------------------------------------------------
# is_jsonl_file
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# should_sync_file
# ---------------------------------------------------------------------------


def test_given_session_paths_when_filtered_for_sync_then_only_session_state_passes():
    """Only Claude session state, never project source, may enter the sync channel.

    Subagent files live inside session lock dirs: syncing them recreates the lock dir
    on the remote, making CC think the session is active and hiding it from /resume.
    Lock files in memory/ dirs are machine-local state and must not cross machines.
    """
    rows = [
        ("memory/project_current_work.md", True, True),
        ("abc.jsonl", True, False),
        ("tool-results/uuid123/result.json", False, False),
        ("abc.jsonl", False, True),
        ("memory/user_profile.md", False, True),
        ("tool-results/uuid/data.json", True, False),
        (".DS_Store", False, False),
        ("abc123/.DS_Store", False, False),
        ("c444508f/subagents/agent-abc123.jsonl", False, False),
        ("c444508f/subagents/agent-abc123.jsonl", True, False),
        ("memory/.consolidate-lock", False, False),
        ("memory/scratch.txt", False, False),
        ("src/myapp/service.py", False, False),
        ("config/settings.json", False, False),
    ]
    wrong = [r for r in rows if should_sync_file(Path(r[0]), memories_only=r[1]) is not r[2]]
    assert wrong == []


# ---------------------------------------------------------------------------
# translate_history_jsonl
# ---------------------------------------------------------------------------


def test_translate_history_jsonl_when_foreign_paths_then_replaces(tmp_path, monkeypatch, capsys):
    from ai_cli.sync import translate_history_jsonl

    history_path = tmp_path / ".claude" / "history.jsonl"
    history_path.parent.mkdir()
    mac_home = "/Users/user"
    history_path.write_text(
        '{"project":"/Users/user/projects/myproject","sessionId":"abc"}\n'
        '{"project":"/Users/user/projects/aurion","sessionId":"def"}\n'
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    with patch("pathlib.Path.home", return_value=tmp_path):
        count = translate_history_jsonl(verbose=True)

    lines = history_path.read_text().splitlines()
    assert Path(json.loads(lines[0])["project"]).is_relative_to(tmp_path)
    assert mac_home not in lines[0]
    assert count == 2
    assert "translate history" in capsys.readouterr().out


def test_given_no_foreign_history_when_translated_then_nothing_is_counted(tmp_path):
    from ai_cli.sync import translate_history_jsonl

    missing_home = tmp_path / "no-history"
    missing_home.mkdir()
    local_home = tmp_path / "local"
    (local_home / ".claude").mkdir(parents=True)
    (local_home / ".claude" / "history.jsonl").write_text(
        json.dumps({"project": str(local_home / "projects" / "myproject"), "sessionId": "abc"}) + "\n"
    )
    foreign_absent_home = tmp_path / "foreign-absent"
    (foreign_absent_home / ".claude").mkdir(parents=True)
    (foreign_absent_home / ".claude" / "history.jsonl").write_text(
        json.dumps({"project": str(Path.home() / "projects" / "test")}) + "\n"
    )

    counts = {}
    for name, home, detected in [
        ("no file", missing_home, None),
        ("local paths only", local_home, None),
        ("detected home absent from the text", foreign_absent_home, "/Users/other"),
    ]:
        with patch("pathlib.Path.home", return_value=home):
            if detected is None:
                counts[name] = translate_history_jsonl()
            else:
                with patch("ai_cli.sync._detect_foreign_home_in_history", return_value=detected):
                    counts[name] = translate_history_jsonl(verbose=False)

    assert counts == {"no file": 0, "local paths only": 0, "detected home absent from the text": 0}


# ---------------------------------------------------------------------------
# retranslate_project_jsonls
# ---------------------------------------------------------------------------


def test_retranslate_project_jsonls_when_foreign_cwd_then_translates(tmp_path, capsys):

    projects_dir = tmp_path / ".claude" / "projects"
    proj_dir = projects_dir / "-home-user-projects-mytools"
    proj_dir.mkdir(parents=True)
    mac_home = "/Users/user"
    conv = proj_dir / "abc123.jsonl"
    conv.write_text('{"type":"summary","cwd":"/Users/user/projects/mytools"}\n{"type":"user","content":"hello"}\n')

    with patch("pathlib.Path.home", return_value=tmp_path):
        count = retranslate_project_jsonls(verbose=True)

    assert count == 1
    content = conv.read_text()
    assert mac_home not in content
    # Compare against the JSON-escaped form: content is JSON, and on Windows
    # str(tmp_path) contains backslashes that get doubled when JSON-escaped,
    # so a raw substring check never matches there.
    assert json.dumps(str(tmp_path))[1:-1] in content
    assert "retranslate" in capsys.readouterr().out


def test_retranslate_project_jsonls_when_foreign_project_field_then_translates(tmp_path):

    projects_dir = tmp_path / ".claude" / "projects"
    proj_dir = projects_dir / "-home-user-projects-myproject"
    proj_dir.mkdir(parents=True)
    mac_home = "/Users/user"
    conv = proj_dir / "def456.jsonl"
    # File with no cwd field, only project field
    conv.write_text('{"type":"session","project":"/Users/user/projects/myproject"}\n{"type":"user","content":"hi"}\n')

    with patch("pathlib.Path.home", return_value=tmp_path):
        count = retranslate_project_jsonls()

    assert count == 1
    content = conv.read_text()
    assert mac_home not in content
    assert json.dumps(str(tmp_path))[1:-1] in content


def test_given_nothing_foreign_when_retranslating_project_jsonls_then_nothing_is_counted(tmp_path):

    translated_home = tmp_path / "translated"
    proj_dir = translated_home / ".claude" / "projects" / "-home-user-projects-mytools"
    proj_dir.mkdir(parents=True)
    (proj_dir / "abc123.jsonl").write_text(
        json.dumps({"type": "summary", "cwd": str(translated_home / "projects" / "mytools")}) + "\n"
    )
    empty_home = tmp_path / "empty"
    empty_home.mkdir()
    dir_named_jsonl = tmp_path / "cc"
    (dir_named_jsonl / "myproj" / "thing.jsonl").mkdir(parents=True)

    counts = {}
    with patch("pathlib.Path.home", return_value=translated_home):
        counts["already translated"] = retranslate_project_jsonls()
    with patch("pathlib.Path.home", return_value=empty_home):
        counts["no projects dir"] = retranslate_project_jsonls()
    with patch("ai_cli.sync._cc_projects_dir", return_value=dir_named_jsonl):
        counts["a directory named .jsonl"] = retranslate_project_jsonls(verbose=False)

    assert counts == {"already translated": 0, "no projects dir": 0, "a directory named .jsonl": 0}


def test_given_transcripts_when_detecting_a_foreign_home_then_each_resolves_as_tabled(tmp_path):
    rows = [
        ("project field fallback", '{"type":"session","project":"/Users/someuser/projects/foo"}\n', "/Users/someuser"),
        (
            "foreign cwd",
            f'{{"type":"user","cwd":"{_FOREIGN_HOME}/projects/myproject/.worktrees/session-1"}}\n',
            _FOREIGN_HOME,
        ),
        (
            "local cwd",
            json.dumps({"type": "user", "cwd": str(tmp_path / "projects" / "myproject" / ".worktrees" / "session-1")})
            + "\n",
            None,
        ),
        ("no cwd", '{"type":"custom-title","customTitle":"session-1"}\n', None),
        ("invalid line skipped", '{"cwd": invalid json}\n{"cwd": "/Users/other/projects/x"}\n', "/Users/other"),
    ]
    wrong = []
    for i, (name, text, expected) in enumerate(rows):
        f = tmp_path / f"conv{i}.jsonl"
        f.write_text(text)
        with patch("pathlib.Path.home", return_value=tmp_path):
            got = _detect_foreign_home(f)
        if got != expected:
            wrong.append((name, got))
    if _detect_foreign_home(tmp_path / "nonexistent.jsonl") is not None:
        wrong.append(("missing file", "not None"))
    assert wrong == []


# ---------------------------------------------------------------------------
# file_hash
# ---------------------------------------------------------------------------


def test_given_two_files_when_hashed_then_the_hash_follows_the_content(tmp_path):
    a, b, c = tmp_path / "a.txt", tmp_path / "b.txt", tmp_path / "c.txt"
    a.write_bytes(b"hello world\n")
    b.write_bytes(b"hello world\n")
    c.write_bytes(b"world")
    assert file_hash(a) == file_hash(b)
    assert file_hash(a) != file_hash(c)


# ---------------------------------------------------------------------------
# cwd path translation
# ---------------------------------------------------------------------------


_FOREIGN_HOME = "/home/foreign-user"  # Fake path — must not match actual home on any test machine


def test_translate_cwd_paths_replaces_foreign_home():
    content = f'{{"type":"user","cwd":"{_FOREIGN_HOME}/projects/myproject"}}\n'.encode()
    result = translate_cwd_paths(content, _FOREIGN_HOME)
    assert _FOREIGN_HOME.encode() not in result
    assert Path(json.loads(result)["cwd"]).is_relative_to(Path.home())


def test_given_foreign_transcript_when_rewritten_then_only_cwd_fields_use_local_projects_root(tmp_path):
    destination_root = tmp_path / "projects"
    content = (
        b'{"cwd":"/home/remote/projects/myproject/.worktrees/session-1","originalCwd":"/home/remote/projects/myproject"}\n'
        b'{"text":"keep /home/remote/projects/myproject exactly as recorded"}\n'
    )

    rewritten = rewrite_transcript_for_local_projects(content, destination_root)
    records = [json.loads(line) for line in rewritten.splitlines()]

    assert records[0]["cwd"] == f"{destination_root}/myproject/.worktrees/session-1"
    assert records[0]["originalCwd"] == f"{destination_root}/myproject"
    assert records[1]["text"] == "keep /home/remote/projects/myproject exactly as recorded"


def test_given_task_namespace_when_staged_and_applied_then_task_json_is_restored(tmp_path):
    tasks_dir = tmp_path / "source" / "tasks"
    namespace = tasks_dir / "myproject-1"
    namespace.mkdir(parents=True)
    (namespace / "1.json").write_text('{"id":"1","subject":"Implement sync"}')
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    staged = stage_task_files(staging_dir, tasks_dir, verbose=False, dry_run=False)
    destination_tasks = tmp_path / "destination" / "tasks"
    applied = apply_task_files(staging_dir, destination_tasks, verbose=False, dry_run=False)

    assert len(staged) == 1
    assert applied == 1
    assert (destination_tasks / "myproject-1" / "1.json").read_text() == '{"id":"1","subject":"Implement sync"}'


def test_given_divergent_history_files_when_applied_then_unions_entries(tmp_path):
    history = tmp_path / "source" / "history.jsonl"
    history.parent.mkdir()
    history.write_text('{"sessionId":"remote","timestamp":2}\n')
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    destination = tmp_path / "destination" / "history.jsonl"
    destination.parent.mkdir()
    destination.write_text('{"sessionId":"local","timestamp":1}\n')

    assert len(stage_history_file(staging_dir, history, dry_run=False)) == 1
    assert apply_history_file(staging_dir, destination, dry_run=False) == 1
    assert destination.read_text().splitlines() == [
        '{"sessionId":"local","timestamp":1}',
        '{"sessionId":"remote","timestamp":2}',
    ]


def test_given_missing_history_target_when_applied_then_creates_resume_index(tmp_path):
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "history.jsonl").write_text('{"sessionId":"remote","timestamp":2}\n')
    destination = tmp_path / "destination" / "history.jsonl"

    assert apply_history_file(staging_dir, destination, dry_run=False) == 1
    assert destination.read_text() == '{"sessionId":"remote","timestamp":2}\n'


def test_given_history_changes_when_dry_run_then_does_not_write(tmp_path):
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "history.jsonl").write_text('{"sessionId":"remote","timestamp":2}\n')
    destination = tmp_path / "destination" / "history.jsonl"
    destination.parent.mkdir()
    destination.write_text('{"sessionId":"local","timestamp":1}\n')

    assert apply_history_file(staging_dir, destination, dry_run=True) == 1
    assert destination.read_text() == '{"sessionId":"local","timestamp":1}\n'


def test_given_identical_history_files_when_applied_then_noops(tmp_path):
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    content = '{"sessionId":"shared","timestamp":1}\n'
    (staging_dir / "history.jsonl").write_text(content)
    destination = tmp_path / "destination" / "history.jsonl"
    destination.parent.mkdir()
    destination.write_text(content)

    assert apply_history_file(staging_dir, destination, dry_run=False) == 0
    assert destination.read_text() == content


def test_given_malformed_history_line_when_applied_then_preserves_it(tmp_path):
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    (staging_dir / "history.jsonl").write_text('not-json\n{"sessionId":"remote","timestamp":2}\n')
    destination = tmp_path / "destination" / "history.jsonl"
    destination.parent.mkdir()
    destination.write_text('{"sessionId":"local","timestamp":1}\n')

    assert apply_history_file(staging_dir, destination, dry_run=False) == 1
    assert destination.read_text().splitlines() == [
        '{"sessionId":"local","timestamp":1}',
        '{"sessionId":"remote","timestamp":2}',
        "not-json",
    ]


def test_given_missing_projects_root_when_resolving_sync_destination_then_raises_clear_error(tmp_path):
    missing = tmp_path / "missing-projects"

    with (
        patch("ai_cli.config._get_projects_dir", return_value=missing),
        pytest.raises(ValueError, match=r"projects root.*configure \[project\] projects_dir"),
    ):
        _sync_projects_root()


def test_apply_pull_files_translates_cwd_on_new_file(tmp_path):
    """JSONL files from a foreign machine should have cwd paths translated on apply."""
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"

    (staging_dir / "myproject").mkdir(parents=True)
    (staging_dir / "myproject" / "abc123.jsonl").write_text(
        f'{{"type":"user","cwd":"{_FOREIGN_HOME}/projects/myproject"}}\n'
    )

    with patch("ai_cli.sync._replicate_to_worktrees", return_value=0):
        result = apply_pull_files(
            staging_dir=staging_dir,
            cc_projects_dir=cc_projects_dir,
            local_prefix=_MAC_PREFIX,
            memories_only=False,
            verbose=False,
            dry_run=False,
        )

    dst = cc_projects_dir / "-Users-user-projects-myproject" / "abc123.jsonl"
    assert dst.exists()
    content = dst.read_text()
    assert _FOREIGN_HOME not in content
    assert Path(json.loads(content)["cwd"]).is_relative_to(Path.home())
    assert result["applied_count"] == 1


# ---------------------------------------------------------------------------
# detect_jsonl_divergence
# ---------------------------------------------------------------------------


def test_given_local_and_staged_transcripts_when_compared_then_divergence_is_classified(tmp_path):
    base = b'{"type":"human","text":"hello"}\n'
    extended = base + b'{"type":"assistant","text":"hi"}\n'
    rows = [
        ("identical", base, base, "identical"),
        ("local ahead", extended, base, "fast_forward_local"),
        ("remote ahead", base, extended, "fast_forward_remote"),
        (
            "both grew",
            base + b'{"type":"assistant","text":"hi from local"}\n',
            base + b'{"type":"assistant","text":"hi from server"}\n',
            "diverged",
        ),
        ("local missing", None, base, "fast_forward_remote"),
        ("staging missing", base, None, "fast_forward_local"),
        ("both missing", None, None, "identical"),
    ]
    wrong = []
    for i, (name, local, staged, expected) in enumerate(rows):
        a, b = tmp_path / f"local{i}.jsonl", tmp_path / f"staged{i}.jsonl"
        if local is not None:
            a.write_bytes(local)
        if staged is not None:
            b.write_bytes(staged)
        got = detect_jsonl_divergence(a, b)
        if got != expected:
            wrong.append((name, got))
    assert wrong == []


# ---------------------------------------------------------------------------
# stage_project_files
# ---------------------------------------------------------------------------


def test_stage_project_files_when_mac_project_then_stages_to_bare_name(tmp_path):
    cc_projects_dir = tmp_path / "cc_projects"
    project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    memory_dir = project_dir / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "user_profile.md").write_text("# Profile\nExample User")
    (project_dir / "abc123.jsonl").write_text('{"type":"human"}\n')

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert "myproject" in result["project_names"]
    assert (staging_dir / "myproject" / "memory" / "user_profile.md").exists()
    assert (staging_dir / "myproject" / "abc123.jsonl").exists()
    assert result["memory_count"] == 1
    assert result["jsonl_count"] == 1


def test_stage_project_files_when_memories_only_then_skips_jsonl(tmp_path, capsys):
    cc_projects_dir = tmp_path / "cc_projects"
    project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    memory_dir = project_dir / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "user_profile.md").write_text("# Profile")
    (project_dir / "abc123.jsonl").write_text('{"type":"human"}\n')

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=True,
        verbose=True,
        dry_run=False,
    )

    assert (staging_dir / "myproject" / "memory" / "user_profile.md").exists()
    assert not (staging_dir / "myproject" / "abc123.jsonl").exists()
    assert result["memory_count"] == 1
    assert result["jsonl_count"] == 0
    assert "stage:" in capsys.readouterr().out


def test_stage_project_files_when_tool_results_then_skipped(tmp_path):
    cc_projects_dir = tmp_path / "cc_projects"
    project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    tool_results_dir = project_dir / "tool-results" / "uuid123"
    tool_results_dir.mkdir(parents=True)
    (tool_results_dir / "result.json").write_text("{}")
    (project_dir / "abc123.jsonl").write_text('{"type":"human"}\n')

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert not (staging_dir / "myproject" / "tool-results").exists()
    assert (staging_dir / "myproject" / "abc123.jsonl").exists()


def test_stage_project_files_when_dry_run_then_no_files_written(tmp_path):
    cc_projects_dir = tmp_path / "cc_projects"
    project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    memory_dir = project_dir / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "user_profile.md").write_text("# Profile")

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=True,
    )

    assert len(result["staged_files"]) == 1
    assert not (staging_dir / "myproject").exists()


def test_stage_project_files_when_non_matching_prefix_then_skipped(tmp_path):
    cc_projects_dir = tmp_path / "cc_projects"
    # Server-prefixed dir should be ignored when running with _MAC_PREFIX
    project_dir = cc_projects_dir / "-home-user-projects-myproject"
    project_dir.mkdir(parents=True)
    (project_dir / "abc.jsonl").write_text('{"type":"human"}\n')

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert result["project_names"] == []
    assert result["staged_files"] == []


def test_stage_project_files_when_multiple_projects_then_all_staged(tmp_path):
    cc_projects_dir = tmp_path / "cc_projects"
    for proj in ["myproject", "aurion", "mytools"]:
        d = cc_projects_dir / f"-Users-user-projects-{proj}" / "memory"
        d.mkdir(parents=True)
        (d / "MEMORY.md").write_text(f"# {proj}")

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert set(result["project_names"]) == {"myproject", "aurion", "mytools"}


def test_stage_project_files_when_worktree_cc_dir_then_stages_with_bare_name(tmp_path):
    """Worktree CC dirs (containing '--worktrees-') are staged like any other CC dir.

    The prefix strip removes the machine-local home prefix; the '--worktrees-' suffix
    stays in the bare name so the staging dir has the full worktree identifier.
    """
    cc_projects_dir = tmp_path / "cc_projects"
    wt_dir = cc_projects_dir / "-home-user-projects-ai-cli-utils--worktrees-ai-cli-1"
    wt_dir.mkdir(parents=True)
    (wt_dir / "abc123.jsonl").write_text(
        '{"cwd":"/home/user/projects/ai-cli-utils/.worktrees/ai-cli-1","customTitle":"ai-cli-1"}\n'
    )

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_SERVER_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert "ai-cli-utils--worktrees-ai-cli-1" in result["project_names"]
    staged = staging_dir / "ai-cli-utils--worktrees-ai-cli-1" / "abc123.jsonl"
    assert staged.exists()


def test_stage_project_files_when_file_unchanged_then_not_staged(tmp_path):
    """Unchanged files (same hash in staging and CC dir) are skipped to avoid git blob churn."""
    cc_projects_dir = tmp_path / "cc_projects"
    project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    project_dir.mkdir(parents=True)
    (project_dir / "session.jsonl").write_text('{"type":"human"}\n')

    staging_dir = tmp_path / "staging"
    staged_project = staging_dir / "myproject"
    staged_project.mkdir(parents=True)
    # Pre-populate staging with identical content
    (staged_project / "session.jsonl").write_text('{"type":"human"}\n')

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    # Unchanged file must not appear in staged_files (no git blob created)
    assert result["staged_files"] == []


def test_stage_project_files_when_file_changed_then_staged(tmp_path):
    """Modified files (different hash) are staged even when they exist in staging."""
    cc_projects_dir = tmp_path / "cc_projects"
    project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    project_dir.mkdir(parents=True)
    (project_dir / "session.jsonl").write_text('{"type":"human"}\n{"type":"assistant"}\n')

    staging_dir = tmp_path / "staging"
    staged_project = staging_dir / "myproject"
    staged_project.mkdir(parents=True)
    # Staging has older content
    (staged_project / "session.jsonl").write_text('{"type":"human"}\n')

    result = stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert len(result["staged_files"]) == 1
    # Staging file must be updated
    assert (staged_project / "session.jsonl").read_text() == '{"type":"human"}\n{"type":"assistant"}\n'


# ---------------------------------------------------------------------------
# apply_pull_files — worktree CC dir cross-machine sync
# ---------------------------------------------------------------------------


def test_apply_pull_files_worktree_cc_dir_end_to_end_roundtrip(tmp_path):
    """Full roundtrip: foreign machine stages worktree CC dir, local machine applies with correct names and cwd."""
    _foreign_prefix = re.sub(r"[^a-zA-Z0-9]", "-", _FOREIGN_HOME) + "-projects-"

    # Remote has worktree CC dir with conversation
    remote_cc = tmp_path / "remote_cc"
    wt_cc = remote_cc / f"{_foreign_prefix}foo--worktrees-session-2"
    wt_cc.mkdir(parents=True)
    (wt_cc / "session.jsonl").write_text(
        f'{{"cwd":"{_FOREIGN_HOME}/projects/foo/.worktrees/session-2","customTitle":"session-2","type":"user"}}\n'
    )

    # Remote stages
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    stage_project_files(
        staging_dir=staging_dir,
        cc_projects_dir=remote_cc,
        local_prefix=_foreign_prefix,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )
    assert (staging_dir / "foo--worktrees-session-2" / "session.jsonl").exists()

    # Local machine applies with MAC_PREFIX
    local_cc = tmp_path / "local_cc"
    local_cc.mkdir()
    with patch("ai_cli.sync._replicate_to_worktrees", return_value=0):
        apply_pull_files(
            staging_dir=staging_dir,
            cc_projects_dir=local_cc,
            local_prefix=_MAC_PREFIX,
            memories_only=False,
            verbose=False,
            dry_run=False,
        )

    mac_wt_dir = local_cc / "-Users-user-projects-foo--worktrees-session-2"
    assert mac_wt_dir.is_dir()
    applied = (mac_wt_dir / "session.jsonl").read_text()
    assert _FOREIGN_HOME not in applied
    assert Path(json.loads(applied)["cwd"]).is_relative_to(Path.home())


# ---------------------------------------------------------------------------
# apply_pull_files
# ---------------------------------------------------------------------------


def test_apply_pull_files_when_clean_memory_file_then_applied(tmp_path, capsys):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    cc_projects_dir.mkdir()

    (staging_dir / "myproject" / "memory").mkdir(parents=True)
    (staging_dir / "myproject" / "memory" / "user_profile.md").write_text("# Profile\nUser")

    result = apply_pull_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=True,
        dry_run=False,
    )

    assert result["conflicts"] == []
    expected = cc_projects_dir / "-Users-user-projects-myproject" / "memory" / "user_profile.md"
    assert expected.exists()
    assert expected.read_text() == "# Profile\nUser"
    assert "apply:" in capsys.readouterr().out


def test_given_staging_memory_symlink_when_pulling_then_target_is_not_read_or_written(tmp_path):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    target = tmp_path / "secret.txt"
    target.write_text("do not copy")
    memory_dir = staging_dir / "myproject" / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        apply_pull_files(staging_dir, cc_projects_dir, _MAC_PREFIX, False, False, False)

    assert target.read_text() == "do not copy"


def test_apply_pull_files_when_jsonl_diverged_then_keep_both(tmp_path):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    conflict_dir = tmp_path / "conflicts"

    (staging_dir / "myproject").mkdir(parents=True)
    (staging_dir / "myproject" / "abc123.jsonl").write_text('{"type":"human","text":"server msg"}\n')

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    local_project_dir.mkdir(parents=True)
    (local_project_dir / "abc123.jsonl").write_text('{"type":"human","text":"local msg"}\n')

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        result = apply_pull_files(
            staging_dir=staging_dir,
            cc_projects_dir=cc_projects_dir,
            local_prefix=_MAC_PREFIX,
            memories_only=False,
            verbose=False,
            dry_run=False,
        )

    assert len(result["conflicts"]) == 1
    # Local file untouched
    assert (local_project_dir / "abc123.jsonl").read_text() == '{"type":"human","text":"local msg"}\n'
    # Remote version saved in conflict dir / bare_name (staging name), not the CC project dir
    conflict_files = list((conflict_dir / "myproject").glob("conflict-*.jsonl"))
    assert len(conflict_files) == 1
    assert not list(local_project_dir.glob("conflict-*.jsonl"))


def test_apply_pull_files_when_prefer_remote_and_diverged_then_overwrites(tmp_path, capsys):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"

    (staging_dir / "myproject").mkdir(parents=True)
    (staging_dir / "myproject" / "abc123.jsonl").write_text('{"type":"human","text":"remote msg"}\n')

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    local_project_dir.mkdir(parents=True)
    (local_project_dir / "abc123.jsonl").write_text('{"type":"human","text":"local msg"}\n')

    with patch("ai_cli.sync._replicate_to_worktrees", return_value=0):
        result = apply_pull_files(
            staging_dir=staging_dir,
            cc_projects_dir=cc_projects_dir,
            local_prefix=_MAC_PREFIX,
            memories_only=False,
            verbose=True,
            dry_run=False,
            prefer_remote=True,
        )

    assert len(result["conflicts"]) == 0
    assert result["applied_count"] == 1
    # Remote version overwrote local
    assert (local_project_dir / "abc123.jsonl").read_text() == '{"type":"human","text":"remote msg"}\n'
    # No conflict files created
    assert list(local_project_dir.glob("conflict-*.jsonl")) == []
    assert "apply (prefer-remote)" in capsys.readouterr().out


def test_apply_pull_files_when_jsonl_fast_forward_remote_then_applied(tmp_path, capsys):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"

    base = '{"type":"human","text":"hello"}\n'
    extended = base + '{"type":"assistant","text":"hi"}\n'

    (staging_dir / "myproject").mkdir(parents=True)
    (staging_dir / "myproject" / "abc123.jsonl").write_text(extended)

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    local_project_dir.mkdir(parents=True)
    (local_project_dir / "abc123.jsonl").write_text(base)

    result = apply_pull_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=True,
        dry_run=False,
    )

    assert result["conflicts"] == []
    assert (local_project_dir / "abc123.jsonl").read_text() == extended
    assert "apply (ff)" in capsys.readouterr().out


def test_apply_pull_files_when_jsonl_fast_forward_local_then_no_change(tmp_path, capsys):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"

    base = '{"type":"human","text":"hello"}\n'
    extended = base + '{"type":"assistant","text":"hi"}\n'

    (staging_dir / "myproject").mkdir(parents=True)
    (staging_dir / "myproject" / "abc123.jsonl").write_text(base)

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    local_project_dir.mkdir(parents=True)
    (local_project_dir / "abc123.jsonl").write_text(extended)

    result = apply_pull_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=True,
        dry_run=False,
    )

    assert result["conflicts"] == []
    # Local file should remain as the extended version
    assert (local_project_dir / "abc123.jsonl").read_text() == extended
    assert "skip (local ahead)" in capsys.readouterr().out


def test_apply_pull_files_when_jsonl_identical_then_no_action(tmp_path):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    content = '{"type":"human","text":"hello"}\n'

    (staging_dir / "myproject").mkdir(parents=True)
    (staging_dir / "myproject" / "abc123.jsonl").write_text(content)

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    local_project_dir.mkdir(parents=True)
    (local_project_dir / "abc123.jsonl").write_text(content)

    with patch("ai_cli.sync._replicate_to_worktrees", return_value=0):
        result = apply_pull_files(
            staging_dir=staging_dir,
            cc_projects_dir=cc_projects_dir,
            local_prefix=_MAC_PREFIX,
            memories_only=False,
            verbose=False,
            dry_run=False,
        )

    assert result["conflicts"] == []
    assert result["applied_count"] == 0


def test_apply_pull_files_when_memories_only_then_skips_jsonl(tmp_path):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    cc_projects_dir.mkdir()

    (staging_dir / "myproject" / "memory").mkdir(parents=True)
    (staging_dir / "myproject" / "memory" / "user_profile.md").write_text("# Profile")
    (staging_dir / "myproject" / "abc123.jsonl").write_text('{"type":"human"}\n')

    apply_pull_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=True,
        verbose=False,
        dry_run=False,
    )

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    assert (local_project_dir / "memory" / "user_profile.md").exists()
    assert not (local_project_dir / "abc123.jsonl").exists()


def test_apply_pull_files_when_dry_run_then_no_files_written(tmp_path):
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    cc_projects_dir.mkdir()

    (staging_dir / "myproject" / "memory").mkdir(parents=True)
    (staging_dir / "myproject" / "memory" / "user_profile.md").write_text("# Profile")

    apply_pull_files(
        staging_dir=staging_dir,
        cc_projects_dir=cc_projects_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=True,
    )

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    assert not local_project_dir.exists()


# ---------------------------------------------------------------------------
# _pre_pull_push_memories
# ---------------------------------------------------------------------------


def test_pre_pull_push_memories_when_no_staging_repo_then_does_not_raise(tmp_path, monkeypatch):
    """_pre_pull_push_memories is non-fatal — must not raise even if staging repo is missing."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        staging_dir=tmp_path / "nonexistent-staging",
        remote_url="file:///nonexistent/bare.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="localhost",
        source_machine="server",
    )
    cc_projects_dir = tmp_path / "cc_projects"
    cc_projects_dir.mkdir()

    # Should not raise — all errors are swallowed
    _pre_pull_push_memories(cfg, cc_projects_dir, verbose=False)


def test_pre_pull_push_memories_when_memory_changed_then_staged(tmp_path):
    """Local memory edits get staged into the staging repo so git can detect conflicts on pull."""
    import subprocess as _sp

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    _sp.run(["git", "init"], cwd=staging_dir, check=True, capture_output=True)
    _sp.run(["git", "config", "user.email", "test@test.com"], cwd=staging_dir, check=True, capture_output=True)
    _sp.run(["git", "config", "user.name", "Test"], cwd=staging_dir, check=True, capture_output=True)
    (staging_dir / ".gitkeep").write_text("")
    _sp.run(["git", "add", "."], cwd=staging_dir, check=True, capture_output=True)
    _sp.run(
        ["git", "commit", "-m", "init"],
        cwd=staging_dir,
        check=True,
        capture_output=True,
        env={
            **__import__("os").environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )

    # Local CC memory file
    cc_projects_dir = tmp_path / "cc_projects"
    project_dir = cc_projects_dir / "-home-user-projects-myproject"
    (project_dir / "memory").mkdir(parents=True)
    (project_dir / "memory" / "project_current_work.md").write_text("---\ntype: project\n---\nserver edits\n")

    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        staging_dir=staging_dir,
        remote_url="file:///nonexistent/bare.git",  # push will fail but that's fine
        local_prefix=_SERVER_PREFIX,
        remote_host="localhost",
        source_machine="server",
    )

    _pre_pull_push_memories(cfg, cc_projects_dir, verbose=False)

    # The memory file should have been staged into the staging repo (even if push failed)
    staged = staging_dir / "myproject" / "memory" / "project_current_work.md"
    assert staged.exists(), "memory file should be staged before pull"
    assert "server edits" in staged.read_text()


# ---------------------------------------------------------------------------
# git_commit_staged
# ---------------------------------------------------------------------------


def _init_git_repo(path: Path) -> None:
    """Initialize a git repo with an initial commit for testing."""
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True)
    (path / ".gitkeep").write_text("")
    subprocess.run(["git", "add", ".gitkeep"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=path,
        check=True,
        capture_output=True,
        env={
            **__import__("os").environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@test.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@test.com",
        },
    )


def test_git_commit_staged_when_no_changes_then_returns_false(tmp_path):
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    _init_git_repo(staging_dir)

    committed = git_commit_staged(
        staging_dir=staging_dir,
        source_machine="mac",
        project_names=[],
        memory_count=0,
        jsonl_count=0,
        total_count=0,
    )

    assert committed is False


def test_git_commit_staged_commit_message_contains_metadata(tmp_path):
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    _init_git_repo(staging_dir)

    (staging_dir / "myproject" / "memory").mkdir(parents=True)
    (staging_dir / "myproject" / "memory" / "user_profile.md").write_text("# Profile")
    (staging_dir / "aurion" / "memory").mkdir(parents=True)
    (staging_dir / "aurion" / "memory" / "MEMORY.md").write_text("# Aurion")

    committed = git_commit_staged(
        staging_dir=staging_dir,
        source_machine="server",
        project_names=["myproject", "aurion"],
        memory_count=2,
        jsonl_count=0,
        total_count=2,
    )

    res = subprocess.run(
        ["git", "log", "-1", "--format=%B"], cwd=staging_dir, capture_output=True, text=True, check=False
    )
    msg = res.stdout
    assert committed is True
    assert "sync push from server" in msg
    assert "myproject" in msg
    assert "aurion" in msg
    assert "memories: 2" in msg


# ---------------------------------------------------------------------------
# is_cc_active_on_server
# ---------------------------------------------------------------------------


def test_given_process_probe_answers_when_asking_whether_cc_is_active_then_each_maps_as_tabled():
    def probe(where, platform, returncode=None, process_name=None):
        proc = MagicMock()
        proc.info = {"name": process_name}
        with (
            patch("sys.platform", platform),
            patch("subprocess.run", return_value=MagicMock(returncode=returncode)),
            patch("psutil.process_iter", return_value=[proc]),
        ):
            return is_cc_active_on_server("user@host") if where == "server" else is_cc_active_locally()

    rows = [
        (("server", "linux", 0), True),
        (("server", "linux", 1), False),
        (("local", "linux", 0), True),
        (("local", "linux", 1), False),
        (("local", "win32", None, "claude.exe"), True),
        (("local", "win32", None, "python.exe"), False),
    ]
    wrong = [(args, expected) for args, expected in rows if probe(*args) is not expected]
    assert wrong == []


# ---------------------------------------------------------------------------
# notify_conflicts
# ---------------------------------------------------------------------------


def test_notify_conflicts_when_called_then_appends_to_log(tmp_path):
    log_path = tmp_path / ".claude-sync-conflicts.log"
    with patch("subprocess.run"), patch("ai_cli.sync.CONFLICT_LOG", log_path):
        notify_conflicts(["memory myproject/memory/file.md — .conflict file written"])

    log_content = log_path.read_text()
    assert "sync_conflict" in log_content
    assert "myproject/memory/file.md" in log_content


def test_notify_conflicts_when_structured_event_then_logs_path_direction_and_classification(tmp_path):
    log_path = tmp_path / ".claude-sync-conflicts.log"
    artifact = tmp_path / "conflict" / "MEMORY.md.conflict"
    event = {
        "path": "myproject/memory/MEMORY.md",
        "direction": "remote_to_local",
        "classification": "memory_merge_markers_unresolved",
        "artifact": str(artifact),
    }

    with patch("subprocess.run"), patch("ai_cli.sync.CONFLICT_LOG", log_path):
        notify_conflicts(["memory myproject/memory/MEMORY.md — .conflict file written"], [event])

    logged = json.loads(log_path.read_text())
    assert logged["event"] == "sync_conflict"
    assert logged["timestamp"].endswith("Z")
    assert logged["path"] == event["path"]
    assert logged["direction"] == event["direction"]
    assert logged["classification"] == event["classification"]
    assert Path(logged["artifact"]) == artifact


def test_given_conflict_counts_when_notifying_then_only_more_than_three_are_truncated(tmp_path):
    subtitles = {}
    for count in (3, 5):
        with (
            patch("subprocess.run") as mock_run,
            patch("ai_cli.sync.CONFLICT_LOG", tmp_path / f"conflicts{count}.log"),
            patch("sys.platform", "darwin"),
        ):
            notify_conflicts(list("abcde")[:count])
        osascript_calls = [c for c in mock_run.call_args_list if c[0][0][0] == "osascript"]
        assert len(osascript_calls) == 1
        subtitles[count] = osascript_calls[0][0][0][-1]

    assert "more" not in subtitles[3]
    assert "+2 more" in subtitles[5]


def test_notify_conflicts_when_appends_multiple_entries_then_all_logged(tmp_path):
    log_path = tmp_path / "conflicts.log"
    with patch("subprocess.run"), patch("ai_cli.sync.CONFLICT_LOG", log_path):
        notify_conflicts(["conflict1 — note", "conflict2 — note"])

    lines = [l for l in log_path.read_text().splitlines() if l.strip()]
    assert len(lines) == 2


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# sync_watch
# ---------------------------------------------------------------------------


def test_push_to_remote_when_stale_rebase_merge_then_aborts_before_rebase(tmp_path):
    """_push_to_remote aborts stale rebase-merge dir before attempting pull --rebase."""
    from unittest.mock import patch

    from ai_cli.sync import _push_to_remote

    # Simulate stale rebase-merge directory
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    rebase_merge = git_dir / "rebase-merge"
    rebase_merge.mkdir()

    run_calls = []

    def fake_run(cmd, **kwargs):
        run_calls.append(cmd)
        result = subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "push"] and len(run_calls) == 1:
            result.returncode = 1
            result.stderr = "rejected (non-fast-forward)"
        return result

    with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
        _push_to_remote(tmp_path, verbose=False)

    assert ["git", "rebase", "--abort"] in run_calls
    abort_idx = run_calls.index(["git", "rebase", "--abort"])
    rebase_idx = next(i for i, c in enumerate(run_calls) if c == ["git", "pull", "--rebase", "origin", "main"])
    assert abort_idx < rebase_idx


def test_push_to_remote_when_no_stale_rebase_then_skips_abort(tmp_path):
    """_push_to_remote does not run git rebase --abort when no stale state exists."""
    from unittest.mock import patch

    from ai_cli.sync import _push_to_remote

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    # No rebase-merge or rebase-apply dirs

    run_calls = []

    def fake_run(cmd, **kwargs):
        run_calls.append(cmd)
        result = subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "push"] and len(run_calls) == 1:
            result.returncode = 1
            result.stderr = "rejected (non-fast-forward)"
        return result

    with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
        _push_to_remote(tmp_path, verbose=False)

    assert ["git", "rebase", "--abort"] not in run_calls


def test_sync_watch_when_nats_unavailable_returns_nonzero():
    """sync_watch exits 1 when NATS is not reachable."""
    from unittest.mock import AsyncMock, patch

    from nats.errors import NoServersError

    from ai_cli.sync import sync_watch

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._holds_pid_file", return_value=True),
    ):
        with patch("ai_cli.sync._release_pid_file"):
            with patch("ai_cli.messaging.NATSClient._open_ssh_tunnel", new=AsyncMock()):
                with patch("nats.connect", new=AsyncMock(side_effect=NoServersError)):
                    with patch("asyncio.sleep", new=AsyncMock()):
                        result = sync_watch([])

    assert result == 1


def test_sync_watch_when_nats_available_runs_pull_on_message(tmp_path):
    """sync_watch subscribes and calls sync_pull when a message arrives."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from ai_cli.sync import sync_watch

    mock_nc = MagicMock()
    received_cb = {}

    async def fake_subscribe(subject, cb):
        received_cb["cb"] = cb
        # Simulate one message then cancel
        msg = MagicMock()
        msg.data = b'{"machine": "mac"}'
        await cb(msg)

    mock_nc.subscribe = fake_subscribe

    pull_calls = []

    def fake_sync_pull(flags):
        pull_calls.append(flags)
        return 0

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._holds_pid_file", return_value=True),
    ):
        with patch("ai_cli.sync._release_pid_file"):
            with patch("ai_cli.messaging.NATSClient._open_ssh_tunnel", new=AsyncMock()):
                with patch("nats.connect", new=AsyncMock(return_value=mock_nc)):
                    with patch("asyncio.sleep", side_effect=asyncio.CancelledError):
                        with patch("ai_cli.sync.sync_pull", side_effect=fake_sync_pull):
                            result = sync_watch([])

    assert result == 0
    assert pull_calls == [["--force"]]


# ---------------------------------------------------------------------------
# get_source_machine
# ---------------------------------------------------------------------------


def test_given_configured_remote_host_when_get_source_machine_then_returns_client():
    config = {"sync": {"remote_host": "user@host.example.com"}, "remote": {}}
    with patch("ai_cli.config.load_config", return_value=config), patch("sys.platform", "linux"):
        assert get_source_machine() == "client"


def test_given_no_configured_remote_when_get_source_machine_then_returns_server():
    config = {"sync": {}, "remote": {}}
    with patch("ai_cli.config.load_config", return_value=config), patch("sys.platform", "darwin"):
        assert get_source_machine() == "server"


def test_given_explicit_file_remote_url_when_get_source_machine_then_returns_server():
    config = {
        "sync": {
            "remote_host": "user@host.example.com",
            "remote_url": "file:///home/user/.claude-sync-staging.git",
        },
        "remote": {},
    }
    with patch("ai_cli.config.load_config", return_value=config), patch("sys.platform", "darwin"):
        assert get_source_machine() == "server"


# ---------------------------------------------------------------------------
# _default_remote_bare_url
# ---------------------------------------------------------------------------


def test_given_remote_hosts_when_deriving_the_bare_url_then_home_follows_the_user():
    rows = [
        ("user@server.com", "ssh://user@server.com/home/user/.claude-sync-staging.git"),
        ("root@server.com", "ssh://root@server.com/root/.claude-sync-staging.git"),
        ("server.com", "ssh://server.com/root/.claude-sync-staging.git"),
    ]
    wrong = [(host, _default_remote_bare_url(host)) for host, url in rows if _default_remote_bare_url(host) != url]
    assert wrong == []


# ---------------------------------------------------------------------------
# _parse_flags
# ---------------------------------------------------------------------------


def test_given_flag_lists_when_parsed_then_each_flag_maps_to_its_position():
    rows = [
        (["--memories-only", "--dry-run", "--verbose", "--force", "--prefer-remote"], (True, True, True, True, True)),
        ([], (False, False, False, False, False)),
        (["--verbose", "--force"], (False, False, True, True, False)),
    ]
    wrong = [(flags, _parse_flags(flags)) for flags, expected in rows if _parse_flags(flags) != expected]
    assert wrong == []


# ---------------------------------------------------------------------------
# load_sync_config
# ---------------------------------------------------------------------------


def test_given_sync_and_remote_config_when_loaded_then_the_remote_host_resolves_as_tabled():
    rows = [
        ({"sync": {"remote_host": "user@myhost"}, "remote": {}}, "user@myhost"),
        ({"sync": {}, "remote": {"host": "192.0.2.4", "user": "ubuntu"}}, "ubuntu@192.0.2.4"),
        (
            {
                "sync": {},
                "remote": {
                    "default": "fw",
                    "machines": {
                        "fw": {"host": "framework.example.com", "user": "dev"},
                        "hz": {"host": "server.example.com", "user": "root"},
                    },
                },
            },
            "dev@framework.example.com",
        ),
    ]
    wrong = []
    for config, expected in rows:
        with patch("ai_cli.config.load_config", return_value=config):
            cfg = load_sync_config()
        if cfg.remote_host != expected:
            wrong.append((expected, cfg.remote_host))
    assert wrong == []


def test_given_no_remote_and_no_local_bare_repo_when_load_sync_config_then_exits(tmp_path, capsys):
    config = {"sync": {}, "remote": {}}
    with (
        patch("ai_cli.config.load_config", return_value=config),
        patch("ai_cli.sync.Path.home", return_value=tmp_path),
    ):
        with pytest.raises(SystemExit) as exc_info:
            load_sync_config()
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "remote_host not set" in captured.err
    assert ".claude-sync-staging.git" in captured.err


def test_given_linux_client_with_remote_host_when_load_sync_config_then_uses_ssh_url():
    config = {
        "sync": {"remote_host": "user@host.example.com"},
        "remote": {},
    }
    with patch("ai_cli.config.load_config", return_value=config), patch("sys.platform", "linux"):
        cfg = load_sync_config()
    assert cfg.remote_url == "ssh://user@host.example.com/home/user/.claude-sync-staging.git"
    assert cfg.source_machine == "client"


def test_given_server_with_local_bare_repo_and_no_remote_when_load_sync_config_then_uses_file_url(tmp_path):
    bare_repo = tmp_path / ".claude-sync-staging.git"
    bare_repo.mkdir()
    config = {"sync": {}, "remote": {}}
    with (
        patch("ai_cli.config.load_config", return_value=config),
        patch("ai_cli.sync.Path.home", return_value=tmp_path),
        patch("sys.platform", "darwin"),
    ):
        cfg = load_sync_config()
    assert cfg.remote_url == bare_repo.as_uri()
    assert cfg.remote_host == ""
    assert cfg.source_machine == "server"


def test_given_explicit_file_url_with_remote_when_load_sync_config_then_server_keeps_file_url():
    config = {
        "sync": {"remote_url": "file:///home/user/.claude-sync-staging.git"},
        "remote": {"host": "peer.example.com", "user": "dev"},
    }
    with patch("ai_cli.config.load_config", return_value=config), patch("sys.platform", "darwin"):
        cfg = load_sync_config()
    assert cfg.remote_url == "file:///home/user/.claude-sync-staging.git"
    assert cfg.source_machine == "server"


def test_given_server_role_with_empty_remote_host_when_sync_push_then_skips_ssh_server_checks(tmp_path):
    staging = tmp_path / "staging"
    cc_projects = tmp_path / "projects"
    cc_projects.mkdir()
    cfg = SyncConfig(
        staging_dir=staging,
        remote_url=(tmp_path / ".claude-sync-staging.git").as_uri(),
        local_prefix="-home-user-projects-",
        remote_host="",
        source_machine="server",
    )
    with (
        patch("ai_cli.sync.load_sync_config", return_value=cfg),
        patch("ai_cli.sync.init_server_bare_repo") as mock_init_bare,
        patch("ai_cli.sync.init_staging_repo"),
        patch("ai_cli.sync.is_cc_active_on_server") as mock_cc_active,
        patch("ai_cli.sync._wait_for_dream_completion"),
        patch("ai_cli.sync._cc_projects_dir", return_value=cc_projects),
        patch("ai_cli.sync._cc_tasks_dir", return_value=tmp_path / "tasks"),
        patch(
            "ai_cli.sync.stage_project_files",
            return_value={"staged_files": [], "project_names": [], "memory_count": 0, "jsonl_count": 0},
        ),
        patch("ai_cli.sync.stage_task_files", return_value=[]),
        patch("ai_cli.sync.stage_history_file", return_value=[]),
        patch("ai_cli.sync._remote_newer_files", return_value=[]),
        patch("ai_cli.sync.git_commit_staged", return_value=False),
    ):
        rc = sync_push([])
    assert rc == 0
    mock_init_bare.assert_not_called()
    mock_cc_active.assert_not_called()


# ---------------------------------------------------------------------------
# init_staging_repo
# ---------------------------------------------------------------------------


def test_init_staging_repo_when_clone_succeeds_then_done(tmp_path):
    staging = tmp_path / "staging"

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        init_staging_repo(staging, "ssh://host/repo.git")
    mock_run.assert_called_once()
    assert "clone" in mock_run.call_args[0][0]


def test_init_staging_repo_when_clone_fails_then_inits_fresh(tmp_path):
    staging = tmp_path / "staging"

    clone_result = MagicMock(returncode=1)

    with patch("subprocess.run", return_value=clone_result):
        with patch("ai_cli.sync._git") as mock_git:
            init_staging_repo(staging, "ssh://host/repo.git")
    # Should have called git init, add, commit
    assert any("init" in str(c) for c in mock_git.call_args_list)
    assert any("commit" in str(c) for c in mock_git.call_args_list)


def test_init_staging_repo_when_origin_already_matches_then_leaves_it(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    subprocess.run(["git", "init"], cwd=staging, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "ssh://host/repo.git"], cwd=staging, check=True, capture_output=True
    )

    init_staging_repo(staging, "ssh://host/repo.git")

    result = subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=staging, check=True, capture_output=True, text=True
    )
    assert result.stdout.strip() == "ssh://host/repo.git"


def test_init_staging_repo_when_remote_host_switches_then_retargets_origin(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    subprocess.run(["git", "init"], cwd=staging, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "ssh://old-host/repo.git"], cwd=staging, check=True, capture_output=True
    )

    init_staging_repo(staging, "ssh://new-host/repo.git")

    result = subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=staging, check=True, capture_output=True, text=True
    )
    assert result.stdout.strip() == "ssh://new-host/repo.git"


# ---------------------------------------------------------------------------
# _detect_foreign_home_in_history
# ---------------------------------------------------------------------------


def test_given_history_files_when_detecting_a_foreign_home_then_each_resolves_as_tabled(tmp_path):
    rows = [
        ("foreign", b'{"project":"/Users/otheruser/projects/myapp","sessionId":"abc"}\n', "/Users/otheruser"),
        (
            "local",
            json.dumps({"project": str(tmp_path / "projects" / "myapp"), "sessionId": "abc"}).encode() + b"\n",
            None,
        ),
        ("no project field", b'{"sessionId":"abc","title":"My Session"}\n', None),
        ("empty file", b"", None),
        ("unparseable line", b'"project":invalid json\n', None),
    ]
    wrong = []
    for i, (name, data, expected) in enumerate(rows):
        history = tmp_path / f"history{i}.jsonl"
        history.write_bytes(data)
        with patch("pathlib.Path.home", return_value=tmp_path):
            got = _detect_foreign_home_in_history(history)
        if got != expected:
            wrong.append((name, got))
    unreadable = tmp_path / "unreadable.jsonl"
    unreadable.write_bytes(b'{"project":"/home/remote/projects/x"}')
    with patch("pathlib.Path.open", side_effect=OSError("permission denied")):
        if _detect_foreign_home_in_history(unreadable) is not None:
            wrong.append(("unreadable", "not None"))
    assert wrong == []


# ---------------------------------------------------------------------------
# _write_jsonl_translated
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _detect_foreign_home edge cases
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# init_server_bare_repo
# ---------------------------------------------------------------------------


def test_init_server_bare_repo_runs_ssh():
    from ai_cli.sync import init_server_bare_repo

    with patch("subprocess.run") as mock_run:
        init_server_bare_repo("user@host")
    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert "ssh" in cmd
    assert "user@host" in cmd


# ---------------------------------------------------------------------------
# is_cc_active detection
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# notify_conflicts
# ---------------------------------------------------------------------------


def test_notify_conflicts_when_empty_then_no_notification_and_no_log(tmp_path):
    """An empty call must shell out to nothing and leave no log behind.

    Regression: this fired a real macOS notification with an empty body on every
    pytest run, naming a log the patched CONFLICT_LOG meant it never wrote.
    """
    log_path = tmp_path / "conflicts.log"
    with (
        patch("subprocess.run") as mock_run,
        patch("ai_cli.sync.CONFLICT_LOG", log_path),
        patch("sys.platform", "darwin"),
    ):
        notify_conflicts([])

    assert mock_run.call_args_list == []
    assert not log_path.exists()


def test_notify_conflicts_when_notifying_then_log_is_written_first(tmp_path):
    """The notification names the log as the remedy, so the log must already exist."""
    log_path = tmp_path / "conflicts.log"
    existed_at_notify_time = []

    with (
        patch("subprocess.run", side_effect=lambda *a, **k: existed_at_notify_time.append(log_path.exists())),
        patch("ai_cli.sync.CONFLICT_LOG", log_path),
        patch("sys.platform", "darwin"),
    ):
        notify_conflicts(["memory myproject/memory/MEMORY.md — .conflict file written"])

    assert existed_at_notify_time == [True]


def test_notify_conflicts_when_log_relocated_then_notification_names_the_real_path(tmp_path):
    """The remedy text must name the log actually in use, not a hardcoded default."""
    log_path = tmp_path / "relocated-conflicts.log"
    with (
        patch("subprocess.run") as mock_run,
        patch("ai_cli.sync.CONFLICT_LOG", log_path),
        patch("sys.platform", "darwin"),
    ):
        notify_conflicts(["a"])

    body = mock_run.call_args_list[0][0][0][-1]
    assert body.endswith(str(log_path))


def test_given_paths_when_shown_home_relative_then_only_paths_under_home_collapse_to_tilde(tmp_path):
    outside = tmp_path / "outside-home.log"
    assert not outside.is_relative_to(Path.home())
    assert _home_relative(Path.home() / "sub" / "conflicts.log") == "~/sub/conflicts.log"
    assert _home_relative(outside) == str(outside)


# ---------------------------------------------------------------------------
# sync_push integration
# ---------------------------------------------------------------------------


def test_sync_push_when_dry_run_then_reports_files(tmp_path, capsys):
    from ai_cli.sync import sync_push

    cc_projects_dir = tmp_path / ".claude" / "projects"
    project_dir = cc_projects_dir / "-home-user-projects-myapp"
    memory_dir = project_dir / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text("# Memory")

    staging_dir = tmp_path / "staging"
    cfg = SyncConfig(
        staging_dir=staging_dir,
        remote_url="ssh://user@host/repo.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="user@host",
        source_machine="server",
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_projects_dir):
            result = sync_push(["--dry-run"])

    assert result == 0
    output = capsys.readouterr().out
    assert "Would sync" in output


def test_sync_push_when_no_cc_dir_then_returns_1(tmp_path):
    from ai_cli.sync import sync_push

    cfg = SyncConfig(
        staging_dir=tmp_path / "staging",
        remote_url="ssh://user@host/repo.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="user@host",
        source_machine="server",
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=False):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=tmp_path / "nonexistent"):
                            result = sync_push([])
    assert result == 1


# ---------------------------------------------------------------------------
# sync_pull integration
# ---------------------------------------------------------------------------


def test_sync_pull_when_dry_run_then_succeeds(tmp_path):
    from ai_cli.sync import sync_pull

    staging_dir = tmp_path / "staging"
    (staging_dir / "myapp" / "memory").mkdir(parents=True)
    (staging_dir / "myapp" / "memory" / "MEMORY.md").write_text("# Remote memory")

    cc_projects_dir = tmp_path / ".claude" / "projects"

    cfg = SyncConfig(
        staging_dir=staging_dir,
        remote_url="ssh://user@host/repo.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="user@host",
        source_machine="server",
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_projects_dir):
            with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
                result = sync_pull(["--dry-run"])

    assert result == 0


def test_sync_pull_when_dry_run_and_no_staging_repo_yet_then_returns_0(tmp_path):
    """A fresh machine that has never synced has no local staging repo. dry-run
    intentionally skips init_staging_repo (no mutation) -- it must not crash
    trying to preview a directory that doesn't exist yet."""
    from ai_cli.sync import sync_pull

    staging_dir = tmp_path / "staging"  # deliberately never created
    cc_projects_dir = tmp_path / ".claude" / "projects"

    cfg = SyncConfig(
        staging_dir=staging_dir,
        remote_url="ssh://user@host/repo.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="user@host",
        source_machine="server",
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_projects_dir):
            with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
                result = sync_pull(["--dry-run"])

    assert result == 0


def test_sync_pull_when_config_error_then_returns_1():
    from ai_cli.sync import sync_pull

    with patch("ai_cli.sync.load_sync_config", side_effect=RuntimeError("broken")):
        result = sync_pull([])
    assert result == 1


def test_sync_pull_when_full_run_then_applies_and_translates(tmp_path):
    from ai_cli.sync import sync_pull

    staging_dir = tmp_path / "staging"
    (staging_dir / "myapp" / "memory").mkdir(parents=True)
    (staging_dir / "myapp" / "memory" / "MEMORY.md").write_text("# Remote memory")

    cc_projects_dir = tmp_path / ".claude" / "projects"

    cfg = SyncConfig(
        staging_dir=staging_dir,
        remote_url="file:///tmp/test.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="user@host",
        source_machine="server",
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_projects_dir):
                            with patch("ai_cli.sync.translate_history_jsonl", return_value=0):
                                with patch("ai_cli.sync.retranslate_project_jsonls", return_value=0):
                                    with patch("ai_cli.sync.purge_phantom_history_entries", return_value=0):
                                        result = sync_pull(["--force"])

    assert result == 0


def test_given_the_pre_pull_push_fails_when_pulling_then_it_warns_that_local_edits_are_unprotected(tmp_path, capsys):
    """The pre-pull push is what keeps unpushed local memory edits from being overwritten.

    When it fails the pull still runs, so the user has to hear that the protection is off.
    """
    from ai_cli.sync import sync_pull

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    cc_projects_dir = tmp_path / ".claude" / "projects"
    cc_projects_dir.mkdir(parents=True)

    cfg = SyncConfig(
        staging_dir=staging_dir,
        remote_url="file:///tmp/test.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="user@host",
        source_machine="server",
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.stage_project_files", side_effect=OSError("disk full")):
                    with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_projects_dir):
                            with patch("ai_cli.sync.translate_history_jsonl", return_value=0):
                                with patch("ai_cli.sync.retranslate_project_jsonls", return_value=0):
                                    with patch("ai_cli.sync.purge_phantom_history_entries", return_value=0):
                                        result = sync_pull(["--force"])

    assert result == 0
    err = capsys.readouterr().err
    assert "Could not push local memory files before the pull (disk full)" in err
    assert "may be overwritten" in err


def test_sync_push_when_config_error_then_returns_1():
    from ai_cli.sync import sync_push

    with patch("ai_cli.sync.load_sync_config", side_effect=RuntimeError("broken")):
        result = sync_push([])
    assert result == 1


def test_sync_push_when_push_fails_then_returns_1(tmp_path):
    from ai_cli.sync import sync_push

    cc_projects_dir = tmp_path / ".claude" / "projects"
    cc_projects_dir.mkdir(parents=True)

    cfg = SyncConfig(
        staging_dir=tmp_path / "staging",
        remote_url="ssh://user@host/repo.git",
        local_prefix=_SERVER_PREFIX,
        remote_host="user@host",
        source_machine="server",
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=False):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_projects_dir):
                            with patch("ai_cli.sync.git_commit_staged", return_value=True):
                                with patch("ai_cli.sync._push_to_remote", return_value=False):
                                    with patch("ai_cli.sync._remote_newer_files", return_value=[]):
                                        result = sync_push([])
    assert result == 1


# ---------------------------------------------------------------------------
# sync_conflicts
# ---------------------------------------------------------------------------


def test_sync_conflicts_when_no_conflicts_then_returns_0(tmp_path, capsys):
    from ai_cli.sync import sync_conflicts

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)
    conflict_dir = tmp_path / "conflicts"

    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
        with patch("ai_cli.sync.CONFLICT_LOG", tmp_path / "nonexistent.log"):
            with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
                result = sync_conflicts([])
    assert result == 0
    assert "No unresolved" in capsys.readouterr().out


def test_sync_conflicts_when_conflict_files_exist_then_returns_2(tmp_path, capsys):
    from ai_cli.sync import sync_conflicts

    cc_dir = tmp_path / ".claude" / "projects"
    proj_dir = cc_dir / "myproject" / "memory"
    proj_dir.mkdir(parents=True)
    (proj_dir / "MEMORY.md.conflict").write_text("conflict content")

    log_file = tmp_path / "conflicts.log"
    log_file.write_text("2026-03-31T12:00:00 CONFLICT myproject/memory/MEMORY.md\n")

    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
        with patch("ai_cli.sync.CONFLICT_LOG", log_file):
            result = sync_conflicts([])
    assert result == 2
    output = capsys.readouterr().out
    assert "MEMORY.md.conflict" in output
    assert "Recent conflict log" in output


# ---------------------------------------------------------------------------
# _push_to_remote
# ---------------------------------------------------------------------------


def test_push_to_remote_when_success_then_true(tmp_path):
    from ai_cli.sync import _push_to_remote

    with patch("subprocess.run", return_value=MagicMock(returncode=0)):
        assert _push_to_remote(tmp_path, verbose=False) is True


def test_push_to_remote_when_rebase_conflict_then_aborts_the_rebase(tmp_path):
    """A failed pull --rebase (real content conflict) must not leave the repo mid-rebase --
    the caller (pre-pull memory push) is non-fatal and may swallow the False return, so the
    next git operation must find a clean repo, not an interrupted rebase."""
    from ai_cli.sync import _push_to_remote

    calls = []

    def mock_run(cmd, **kwargs):
        calls.append(cmd)
        m = MagicMock()
        if cmd == ["git", "push", "origin", "HEAD:main"]:
            m.returncode = 1
            m.stderr = "non-fast-forward rejected"
        elif cmd == ["git", "pull", "--rebase", "origin", "main"]:
            m.returncode = 1
            m.stderr = "CONFLICT: real content conflict"
        else:
            m.returncode = 0
        return m

    with patch("subprocess.run", side_effect=mock_run):
        assert _push_to_remote(tmp_path, verbose=False) is False

    assert ["git", "rebase", "--abort"] in calls
    # The abort must happen after the failed rebase, not before.
    assert calls.index(["git", "pull", "--rebase", "origin", "main"]) < calls.index(["git", "rebase", "--abort"])


def test_push_to_remote_when_rejected_and_rebase_succeeds_then_retries(tmp_path):
    from ai_cli.sync import _push_to_remote

    call_count = {"push": 0}

    def mock_run(cmd, **kwargs):
        m = MagicMock()
        if "push" in cmd:
            call_count["push"] += 1
            if call_count["push"] == 1:
                m.returncode = 1
                m.stderr = "non-fast-forward"
            else:
                m.returncode = 0
        elif "pull" in cmd:
            m.returncode = 0
        else:
            m.returncode = 0
        m.stdout = ""
        return m

    with patch("subprocess.run", side_effect=mock_run):
        assert _push_to_remote(tmp_path, verbose=False) is True
    assert call_count["push"] == 2


# ---------------------------------------------------------------------------
# Coverage gap tests: sync.py error branches
# ---------------------------------------------------------------------------


def test_detect_jsonl_divergence_when_foreign_cwd_then_translates_and_matches(tmp_path):
    """A staged file with a foreign machine's cwd is translated to the local
    projects root before comparing -- the same field-scoped rewrite that
    _write_jsonl_translated uses to actually apply the file, so this must
    predict exactly what applying it would produce on disk.

    The "local" (already-applied) fixture is built by calling the real rewrite
    function rather than hand-writing JSON text: on Windows, str(Path) contains
    backslashes, and json.dumps double-escapes them on the comparison side --
    a hand-written fixture with raw single backslashes would never match that,
    which is a test-fixture bug, not a bug in the code under test.
    """
    local_root = tmp_path / "projects"
    local_root.mkdir()
    local = local_root / "local.jsonl"
    staging = local_root / "staging.jsonl"
    staging_content = b'{"cwd":"/Users/foreign/projects/test"}\n'
    local.write_bytes(rewrite_transcript_for_local_projects(staging_content, local_root))
    staging.write_bytes(staging_content)

    result = detect_jsonl_divergence(local, staging, local_root)
    assert result == "identical"


def test_detect_jsonl_divergence_when_message_content_mentions_a_path_then_not_falsely_diverged(tmp_path):
    """A dev-session transcript whose CONVERSATION CONTENT happens to mention a path
    under the foreign machine's home (e.g. a tool call reading a file) must not be
    treated as diverged just because that path string appears outside the cwd field.
    The old comparison (a blanket substring replace of the foreign home prefix
    anywhere in the line) rewrote message content too, which the real on-disk apply
    never does -- causing mass false "diverged" results on self-referential
    transcripts (sessions about this very codebase)."""
    local_root = tmp_path / "projects"
    local_root.mkdir(parents=True)
    local = local_root / "local.jsonl"
    staging = local_root / "staging.jsonl"

    staging_content = (
        b'{"cwd":"/Users/foreign/projects/ai-cli-utils",'
        b'"message":{"content":"Read /Users/foreign/projects/ai-cli-utils/src/ai_cli/sync.py"}}\n'
    )
    local.write_bytes(rewrite_transcript_for_local_projects(staging_content, local_root))
    staging.write_bytes(staging_content)

    result = detect_jsonl_divergence(local, staging, local_root)

    assert result == "identical"
    # The message content itself must survive untouched -- only cwd/originalCwd move.
    assert b"/Users/foreign/projects/ai-cli-utils/src/ai_cli/sync.py" in local.read_bytes()


def test_init_staging_repo_when_remote_not_set_then_adds_remote(tmp_path):
    """Covers line 347: remote add when get-url fails."""
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / ".git").mkdir()

    calls = []

    def mock_git(cmd, cwd=None, check=True, **kwargs):
        calls.append(cmd)
        m = MagicMock()
        if "get-url" in cmd:
            m.returncode = 1  # no remote set
        else:
            m.returncode = 0
        return m

    with patch("ai_cli.sync._git", side_effect=mock_git):
        init_staging_repo(staging, "git@server:repo.git")
    add_calls = [c for c in calls if "add" in c and "origin" in c]
    assert len(add_calls) == 1


def test_stage_project_files_when_cc_dir_not_exists_then_returns_empty(tmp_path):
    """Covers lines 406-412: cc_projects_dir doesn't exist."""
    result = stage_project_files(
        staging_dir=tmp_path / "staging",
        cc_projects_dir=tmp_path / "nonexistent",
        local_prefix=_SERVER_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )
    assert result["staged_files"] == []
    assert result["memory_count"] == 0


def test_stage_project_files_when_non_dir_entry_then_skips(tmp_path):
    """Covers line 416: non-directory entry in cc_projects_dir."""
    cc_dir = tmp_path / "cc"
    cc_dir.mkdir()
    # Create a file instead of directory
    (cc_dir / "somefile.txt").write_text("not a dir")

    result = stage_project_files(
        staging_dir=tmp_path / "staging",
        cc_projects_dir=cc_dir,
        local_prefix=_SERVER_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )
    assert result["staged_files"] == []


def test_given_history_with_nothing_to_replicate_when_replicating_then_no_entry_is_added(tmp_path):
    def make_case(name, history_text, layout):
        home = tmp_path / name
        projects = home / "projects"
        projects.mkdir(parents=True)
        layout(projects)
        if history_text is not None:
            (home / ".claude").mkdir()
            text = history_text(projects) if callable(history_text) else history_text
            (home / ".claude" / "history.jsonl").write_text(text)
        return home, projects

    def history(*relatives):
        return lambda projects: "".join(
            json.dumps({"project": str(projects.joinpath(*relative.split("/")))}) + "\n" for relative in relatives
        )

    def worktree(projects, with_git=True):
        wt = projects / "myapp" / ".worktrees" / "myapp-1"
        wt.mkdir(parents=True)
        if with_git:
            (wt / ".git").write_text("gitdir: ../.git/worktrees/myapp-1")

    cases = [
        ("no-history", None, lambda p: None),
        ("blank-and-empty-lines", '\n{}\n{"project": "/home/u/projects/app"}\n\n', lambda p: (p / "app").mkdir()),
        ("bad-json", '"project":bad json\n', lambda p: None),
        ("project-missing", history("myapp"), lambda p: None),
        ("no-worktrees-dir", history("myapp"), lambda p: (p / "myapp").mkdir()),
        ("worktree-without-git", history("myapp"), lambda p: worktree(p, with_git=False)),
        (
            "worktree-already-listed",
            history("myapp", "myapp/.worktrees/myapp-1"),
            worktree,
        ),
    ]
    from ai_cli.sync import replicate_history_to_worktrees

    added = {}
    for name, history_text, layout in cases:
        home, projects = make_case(name, history_text, layout)
        with (
            patch("pathlib.Path.home", return_value=home),
            patch("ai_cli.config._get_projects_dir", return_value=projects),
        ):
            added[name] = replicate_history_to_worktrees()
    assert {name: count for name, count in added.items() if count} == {}


def test_replicate_history_to_worktrees_when_worktrees_exist_then_adds_entries(tmp_path, capsys):
    """Covers lines 577-637: full replicate path with worktrees."""
    import json as _json

    from ai_cli.sync import replicate_history_to_worktrees

    # Setup history
    history = tmp_path / ".claude" / "history.jsonl"
    history.parent.mkdir(parents=True)
    projects_base = tmp_path / "projects"
    main_cwd = str(projects_base / "myapp")
    entry = _json.dumps({"project": main_cwd, "sessionId": "s1"})
    history.write_text(entry + "\n")

    # Setup worktree
    wt_dir = projects_base / "myapp" / ".worktrees" / "wt-1"
    wt_dir.mkdir(parents=True)
    (wt_dir / ".git").write_text("gitdir: ...")

    with patch("pathlib.Path.home", return_value=tmp_path):
        with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
            result = replicate_history_to_worktrees(verbose=True)
    assert result >= 1
    assert "replicate history" in capsys.readouterr().out


def test_given_windows_history_path_when_replicating_then_writes_worktree_entry(tmp_path):
    history = tmp_path / ".claude" / "history.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text(json.dumps({"project": r"C:\Users\user\projects\myapp", "sessionId": "s1"}) + "\n")

    projects_base = tmp_path / "projects"
    worktree = projects_base / "myapp" / ".worktrees" / "wt-1"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: ...")

    with (
        patch("pathlib.Path.home", return_value=tmp_path),
        patch("ai_cli.config._get_projects_dir", return_value=projects_base),
    ):
        assert replicate_history_to_worktrees() == 1

    entries = [json.loads(line) for line in history.read_text().splitlines()]
    assert entries[-1]["project"] == str(worktree)


def test_apply_pull_files_when_staging_dir_has_dotdir_then_skips(tmp_path):
    """Covers line 691-692: skip entries starting with '.'."""
    staging = tmp_path / "staging"
    staging.mkdir()
    dot_dir = staging / ".git"
    dot_dir.mkdir(parents=True)
    (dot_dir / "somefile").write_text("data")

    cc_dir = tmp_path / "cc"
    cc_dir.mkdir()

    result = apply_pull_files(
        staging_dir=staging,
        cc_projects_dir=cc_dir,
        local_prefix=_SERVER_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )
    assert result["applied_count"] == 0


# ---------------------------------------------------------------------------
# _detect_foreign_home_in_history — exception branches
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# replicate_history_to_worktrees — uncovered paths
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# retranslate_project_jsonls — verbose branch
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# apply_pull_files — more verbose/path branches
# ---------------------------------------------------------------------------


def test_apply_pull_files_when_identical_text_file_then_skips(tmp_path):
    """Covers line 745: identical text file (same hash) → continue."""
    staging = tmp_path / "staging" / "testproj"
    staging.mkdir(parents=True)
    (staging / "MEMORY.md").write_text("same content")

    cc_dir = tmp_path / "cc"
    cc_proj = cc_dir / f"{_SERVER_PREFIX}testproj"
    cc_proj.mkdir(parents=True)
    (cc_proj / "MEMORY.md").write_text("same content")

    with patch("ai_cli.sync.denormalize_project_name", return_value=f"{_SERVER_PREFIX}testproj"):
        with patch("ai_cli.sync._replicate_to_worktrees", return_value=0):
            result = apply_pull_files(
                staging_dir=tmp_path / "staging",
                cc_projects_dir=cc_dir,
                local_prefix=_SERVER_PREFIX,
                memories_only=False,
                verbose=False,
                dry_run=False,
            )
    assert result["applied_count"] == 0


# ---------------------------------------------------------------------------
# _find_project_worktrees — no worktrees dir
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _replicate_to_worktrees — multiple branches
# ---------------------------------------------------------------------------


def test_given_cc_dirs_with_nothing_to_replicate_when_replicating_to_worktrees_then_none_is_copied(tmp_path):
    def project_with_worktree(projects):
        wt = projects / "myapp" / ".worktrees" / "myapp-1"
        wt.mkdir(parents=True)
        (wt / ".git").write_text("gitdir")

    cases = {
        "file entry": (lambda cc: (cc / "file.txt").write_text("not a dir"), lambda p: None),
        "foreign prefix": (lambda cc: (cc / "other-prefix-myapp").mkdir(), lambda p: None),
        "worktree cc dir": (lambda cc: (cc / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1").mkdir(), lambda p: None),
        "project not on disk": (lambda cc: (cc / f"{_SERVER_PREFIX}myapp").mkdir(), lambda p: None),
        "project without worktrees": (
            lambda cc: (cc / f"{_SERVER_PREFIX}myapp").mkdir(),
            lambda p: (p / "myapp").mkdir(),
        ),
    }
    counts = {}
    for i, (name, (make_cc, make_projects)) in enumerate(cases.items()):
        cc, projects = tmp_path / f"cc{i}", tmp_path / f"projects{i}"
        cc.mkdir()
        projects.mkdir()
        make_cc(cc)
        make_projects(projects)
        with patch("ai_cli.config._get_projects_dir", return_value=projects):
            counts[name] = _replicate_to_worktrees(cc, _SERVER_PREFIX, verbose=False)

    cc, projects = tmp_path / "cc-unreadable", tmp_path / "projects-unreadable"
    project_with_worktree(projects)
    unreadable = cc / f"{_SERVER_PREFIX}myapp" / "abc123.jsonl"
    unreadable.parent.mkdir(parents=True)
    unreadable.write_text('{"cwd":"/home/user/projects/myapp"}')
    unreadable.chmod(0o000)
    try:
        with patch("ai_cli.config._get_projects_dir", return_value=projects):
            counts["unreadable transcript"] = _replicate_to_worktrees(cc, _SERVER_PREFIX, verbose=False)
    finally:
        unreadable.chmod(0o644)

    assert {name: count for name, count in counts.items() if count} == {}


def test_replicate_to_worktrees_when_dst_exists_not_symlink_then_skips(tmp_path):
    """Covers line 854: dst exists and is not a symlink → skip."""
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    myapp.mkdir(parents=True)
    wt_dir = myapp / ".worktrees" / "myapp-1"
    wt_dir.mkdir(parents=True)
    (wt_dir / ".git").write_text("gitdir")

    cc_projects = tmp_path / "cc"
    cc_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    cc_dir.mkdir(parents=True)
    # Create a JSONL file with a matching title
    jsonl_content = f'{{"customTitle":"myapp-1","cwd":"{myapp}"}}\n'
    (cc_dir / "conv.jsonl").write_text(jsonl_content)

    # Pre-create dst (not a symlink) so it gets skipped
    wt_cc_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    wt_cc_dir.mkdir(parents=True)
    (wt_cc_dir / "conv.jsonl").write_text("existing content")

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        _replicate_to_worktrees(cc_projects, _SERVER_PREFIX, verbose=False)
    # File already existed, not a symlink → skipped
    assert (wt_cc_dir / "conv.jsonl").read_text() == "existing content"


def test_replicate_to_worktrees_when_matching_conv_then_replicates(tmp_path, capsys):
    """Covers lines 868-885, 891-897: full replication with title match and lock dir copy."""
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    myapp.mkdir(parents=True)
    wt_dir = myapp / ".worktrees" / "myapp-1"
    wt_dir.mkdir(parents=True)
    (wt_dir / ".git").write_text("gitdir")

    cc_projects = tmp_path / "cc"
    cc_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    cc_dir.mkdir(parents=True)

    # Create a JSONL file with matching customTitle
    main_cwd = str(myapp)
    jsonl_content = json.dumps({"customTitle": "myapp-1", "cwd": main_cwd}) + "\n"
    conv_file = cc_dir / "abc123.jsonl"
    conv_file.write_text(jsonl_content)

    # Create a lock dir that matches the replicated UUID
    lock_dir = cc_dir / "abc123"
    lock_dir.mkdir()
    (lock_dir / "lock").write_text("lock data")

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        result = _replicate_to_worktrees(cc_projects, _SERVER_PREFIX, verbose=True)

    # Should have replicated the JSONL file
    wt_cc_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    assert (wt_cc_dir / "abc123.jsonl").exists()
    # Should have copied the lock dir
    assert (wt_cc_dir / "abc123").exists()
    assert result >= 1
    output = capsys.readouterr().out
    assert "replicate to worktree" in output
    assert "replicate dir" in output


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _push_to_remote — post-rebase push failure
# ---------------------------------------------------------------------------


def test_push_to_remote_when_rebase_push_fails_then_returns_false(tmp_path, capsys):
    """Covers lines 1202-1203: push after rebase succeeds but second push fails."""
    call_count = 0

    def fake_run(cmd, **kwargs):
        nonlocal call_count
        call_count += 1
        if "push" in cmd and call_count == 1:
            # First push fails — triggers rebase
            return MagicMock(returncode=1, stderr="push rejected")
        if "rebase" in cmd or "pull" in cmd:
            return MagicMock(returncode=0, stderr="")
        if "push" in cmd and call_count > 1:
            # Second push (after rebase) fails
            return MagicMock(returncode=1, stderr="still rejected")
        return MagicMock(returncode=0, stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        result = _push_to_remote(tmp_path, verbose=False)
    assert result is False
    assert "after rebase" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# _release_pid_file — exception branch
# ---------------------------------------------------------------------------


def test_release_pid_file_when_unlink_raises_then_silent(tmp_path):
    """Covers lines 1604-1605: exception in unlink is silently swallowed."""
    with patch("ai_cli.sync._pid_file_path", return_value=tmp_path / "test.pid"):
        with patch("pathlib.Path.unlink", side_effect=OSError("busy")):
            _release_pid_file("test")  # Should not raise


# ---------------------------------------------------------------------------
# sync_push — various error and verbose paths
# ---------------------------------------------------------------------------


def test_sync_push_when_init_server_raises_oserror_then_continues(tmp_path, capsys):
    """Covers lines 1347-1348: init_server_bare_repo raises OSError → non-fatal, continues."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo", side_effect=OSError("no route")):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=False):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                            with patch(
                                "ai_cli.sync.stage_project_files",
                                return_value={
                                    "staged_files": [],
                                    "project_names": [],
                                    "memory_count": 0,
                                    "jsonl_count": 0,
                                },
                            ):
                                with patch("ai_cli.sync._remote_newer_files", return_value=[]):
                                    with patch("ai_cli.sync.git_commit_staged", return_value=False):
                                        result = sync_push([])
    assert result == 0


def test_sync_push_when_init_staging_raises_then_returns_1(tmp_path, capsys):
    """Covers lines 1351-1353: init_staging_repo raises → error printed, return 1."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo", side_effect=Exception("connection refused")):
                result = sync_push([])
    assert result == 1
    assert "Error initializing staging repo" in capsys.readouterr().err


def test_sync_push_when_cc_active_on_server_then_aborts(tmp_path, capsys):
    """Covers lines 1357-1363: CC active on server → print warning, return 1."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=True):
                    result = sync_push([])
    assert result == 1
    assert "[sync] push: Warning: " in capsys.readouterr().err


def test_sync_push_when_cc_check_times_out_then_proceeds(tmp_path, capsys):
    """Covers lines 1364-1365: is_cc_active_on_server raises TimeoutExpired → warning, continues."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", side_effect=subprocess.TimeoutExpired("ssh", 5)):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                            with patch(
                                "ai_cli.sync.stage_project_files",
                                return_value={
                                    "staged_files": [],
                                    "project_names": [],
                                    "memory_count": 0,
                                    "jsonl_count": 0,
                                },
                            ):
                                with patch("ai_cli.sync._remote_newer_files", return_value=[]):
                                    with patch("ai_cli.sync.git_commit_staged", return_value=False):
                                        result = sync_push([])
    assert result == 0
    assert "[sync] push: Warning: " in capsys.readouterr().err


def test_given_the_server_check_fails_when_pushing_then_it_warns_with_the_error_and_proceeds(tmp_path, capsys):
    """A failed check must not silently disable the active-session guard: the user is told why."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", side_effect=OSError("network gone")):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                            with patch(
                                "ai_cli.sync.stage_project_files",
                                return_value={
                                    "staged_files": [],
                                    "project_names": [],
                                    "memory_count": 0,
                                    "jsonl_count": 0,
                                },
                            ):
                                with patch("ai_cli.sync._remote_newer_files", return_value=[]):
                                    with patch("ai_cli.sync.git_commit_staged", return_value=False):
                                        result = sync_push([])
    assert result == 0
    err = capsys.readouterr().err
    assert "Could not check whether Claude Code is active on server (network gone)" in err


def test_sync_push_when_not_committed_verbose_then_prints(tmp_path, capsys):
    """Covers line 1426: nothing to commit, verbose prints message."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=False):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                            with patch(
                                "ai_cli.sync.stage_project_files",
                                return_value={
                                    "staged_files": [],
                                    "project_names": [],
                                    "memory_count": 0,
                                    "jsonl_count": 0,
                                },
                            ):
                                with patch("ai_cli.sync._remote_newer_files", return_value=[]):
                                    with patch("ai_cli.sync.git_commit_staged", return_value=False):
                                        result = sync_push(["--verbose"])
    assert result == 0
    assert "Nothing to commit" in capsys.readouterr().out


def test_sync_push_when_push_succeeds_and_nats_notified_then_returns_0(tmp_path, capsys):
    """Covers lines 1438, 1443: NATS notify and verbose success message."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    mock_client = MagicMock()
    mock_client.publish = AsyncMock(return_value=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=False):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                            with patch(
                                "ai_cli.sync.stage_project_files",
                                return_value={
                                    "staged_files": [("a", "b")],
                                    "project_names": ["proj"],
                                    "memory_count": 1,
                                    "jsonl_count": 0,
                                },
                            ):
                                with patch("ai_cli.sync._remote_newer_files", return_value=[]):
                                    with patch("ai_cli.sync.git_commit_staged", return_value=True):
                                        with patch("ai_cli.sync._push_to_remote", return_value=True):
                                            with patch("ai_cli.messaging.NATSClient", return_value=mock_client):
                                                result = sync_push(["--verbose"])
    assert result == 0
    output = capsys.readouterr().out
    assert "Pushed" in output


# ---------------------------------------------------------------------------
# _remote_newer_files — remote-is-newer guard
# ---------------------------------------------------------------------------


def _make_git_result(stdout: str = "", returncode: int = 0) -> MagicMock:
    result = MagicMock()
    result.returncode = returncode
    result.stdout = stdout.encode()
    return result


def test_given_staging_states_when_checking_for_remote_newer_files_then_only_a_newer_remote_is_reported(tmp_path):
    def run(status, fetch_rc=0, timestamps=None):
        log_answers = list(timestamps or [])
        log_calls = []

        def fake_git(args, *a, **kw):
            if args[0] == "fetch":
                return _make_git_result(returncode=fetch_rc)
            if args[0] == "status":
                return _make_git_result(status)
            if args[0] == "log":
                log_calls.append(args)
                return _make_git_result(log_answers.pop(0) if log_answers else "")
            return _make_git_result()

        with patch("ai_cli.sync._git", side_effect=fake_git):
            return _remote_newer_files(tmp_path), len(log_calls)

    rows = {
        "fetch fails": (run("", fetch_rc=1)[0], []),
        "nothing modified": (run("")[0], []),
        "remote newer": (
            run(" M some/project/session.jsonl\n", timestamps=["1700000100", "1700000000"])[0],
            ["some/project/session.jsonl"],
        ),
        "local newer": (run(" M some/project/session.jsonl\n", timestamps=["1700000000", "1700000100"])[0], []),
        "not on remote": (run(" M brand-new-project/session.jsonl\n")[0], []),
    }
    wrong = {name: got for name, (got, expected) in rows.items() if got != expected}
    untracked, log_calls = run("?? brand-new/session.jsonl\n")
    if untracked or log_calls:
        wrong["untracked"] = (untracked, log_calls)
    assert wrong == {}


def test_sync_push_when_remote_is_newer_then_returns_1_with_error(tmp_path, capsys):
    """Guard fires when remote has newer content — returns 1, prints error."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="mac",
        local_prefix=_MAC_PREFIX,
    )
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=False):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                            with patch(
                                "ai_cli.sync.stage_project_files",
                                return_value={
                                    "staged_files": [],
                                    "project_names": [],
                                    "memory_count": 0,
                                    "jsonl_count": 0,
                                },
                            ):
                                with patch(
                                    "ai_cli.sync._remote_newer_files",
                                    return_value=["proj/session.jsonl"],
                                ):
                                    result = sync_push([])
    assert result == 1
    err = capsys.readouterr().err
    assert "remote has newer content" in err
    assert "proj/session.jsonl" in err
    assert "ai sync pull" in err


def test_sync_push_when_remote_is_newer_and_force_then_proceeds(tmp_path):
    """--force bypasses the remote-is-newer guard."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="mac",
        local_prefix=_MAC_PREFIX,
    )
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.init_server_bare_repo"):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync.is_cc_active_on_server", return_value=False):
                    with patch("ai_cli.sync._wait_for_dream_completion"):
                        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                            with patch(
                                "ai_cli.sync.stage_project_files",
                                return_value={
                                    "staged_files": [],
                                    "project_names": [],
                                    "memory_count": 0,
                                    "jsonl_count": 0,
                                },
                            ):
                                with patch("ai_cli.sync._remote_newer_files") as mock_guard:
                                    with patch("ai_cli.sync.git_commit_staged", return_value=False):
                                        result = sync_push(["--force"])
    assert result == 0
    mock_guard.assert_not_called()


# ---------------------------------------------------------------------------
# sync_pull — various paths
# ---------------------------------------------------------------------------


def test_sync_pull_when_cc_active_locally_then_prints_warning(tmp_path, capsys):
    """Covers lines 1463-1467: CC active locally → print warning, continue."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=True):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                            with patch(
                                "ai_cli.sync.apply_pull_files", return_value={"conflicts": [], "applied_count": 0}
                            ):
                                with patch("ai_cli.sync.translate_history_jsonl"):
                                    with patch("ai_cli.sync.retranslate_project_jsonls"):
                                        with patch("ai_cli.sync.purge_phantom_history_entries"):
                                            result = sync_pull([])
    assert result == 0
    assert "[sync] pull: Warning: " in capsys.readouterr().err


def test_sync_pull_when_init_staging_raises_then_returns_1(tmp_path, capsys):
    """Covers lines 1472-1474: init_staging_repo raises → error, return 1."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo", side_effect=Exception("no connection")):
                result = sync_pull([])
    assert result == 1
    assert "Error initializing staging repo" in capsys.readouterr().err


def test_sync_pull_when_fetch_fails_then_returns_1(tmp_path, capsys):
    """Covers lines 1490-1491: git fetch fails → error, return 1."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("subprocess.run", return_value=MagicMock(returncode=1, stderr="fetch error")):
                        result = sync_pull([])
    assert result == 1
    assert "Error fetching" in capsys.readouterr().err


def test_sync_pull_when_verbose_then_prints_applied_count(tmp_path, capsys):
    """Covers lines 1514, 1524, 1533: verbose output for applied counts."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                            with patch(
                                "ai_cli.sync.apply_pull_files", return_value={"conflicts": [], "applied_count": 3}
                            ):
                                with patch("ai_cli.sync.translate_history_jsonl"):
                                    with patch("ai_cli.sync.retranslate_project_jsonls"):
                                        with patch("ai_cli.sync.purge_phantom_history_entries"):
                                            result = sync_pull(["--verbose"])
    assert result == 0
    output = capsys.readouterr().out
    assert "Applied" in output


def test_sync_pull_when_conflicts_then_notifies_and_returns_2(tmp_path):
    """Covers lines 1541-1543: conflicts present → notify_conflicts, return 2."""
    from ai_cli.sync import SyncConfig

    cfg = SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="server",
        local_prefix=_SERVER_PREFIX,
    )

    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                            with patch(
                                "ai_cli.sync.apply_pull_files",
                                return_value={
                                    "conflicts": ["memory /proj/x.md — .conflict file written"],
                                    "applied_count": 0,
                                },
                            ):
                                with patch("ai_cli.sync.translate_history_jsonl"):
                                    with patch("ai_cli.sync.retranslate_project_jsonls"):
                                        with patch("ai_cli.sync.purge_phantom_history_entries"):
                                            with patch("ai_cli.sync.notify_conflicts") as mock_notify:
                                                result = sync_pull([])
    assert result == 2
    mock_notify.assert_called_once()


# ---------------------------------------------------------------------------
# sync_watch — already-running, result variants, verbose, KeyboardInterrupt
# ---------------------------------------------------------------------------


def test_sync_watch_when_already_running_then_returns_2(capsys):
    """Covers lines 1621-1622: PID guard prevents duplicate instance."""
    with patch("ai_cli.sync._acquire_pid_file", return_value=False):
        result = sync_watch([])
    assert result == 2
    assert "already running" in capsys.readouterr().err


def test_sync_watch_when_pull_returns_2_then_prints_conflict_message(tmp_path, capsys):
    """Covers lines 1632-1633: sync_pull returns 2 → conflict preserved message."""
    import asyncio
    from unittest.mock import AsyncMock as AM

    mock_nc = MagicMock()
    received_cb = {}

    async def fake_subscribe(subject, cb):
        received_cb["cb"] = cb
        msg = MagicMock()
        msg.data = b'{"machine": "mac"}'
        await cb(msg)

    mock_nc.subscribe = fake_subscribe

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._holds_pid_file", return_value=True),
    ):
        with patch("ai_cli.sync._release_pid_file"):
            with patch("ai_cli.messaging.NATSClient._open_ssh_tunnel", new=AM()):
                with patch("nats.connect", new=AM(return_value=mock_nc)):
                    with patch("asyncio.sleep", side_effect=asyncio.CancelledError):
                        with patch("ai_cli.sync.sync_pull", return_value=2):
                            result = sync_watch([])

    assert result == 0
    assert "conflicts preserved" in capsys.readouterr().out


def test_sync_watch_when_pull_fails_then_prints_failure_message(tmp_path, capsys):
    """Covers lines 1634-1635: sync_pull returns non-0/2 → failure message."""
    import asyncio
    from unittest.mock import AsyncMock as AM

    mock_nc = MagicMock()

    async def fake_subscribe(subject, cb):
        msg = MagicMock()
        msg.data = b'{"machine": "mac"}'
        await cb(msg)

    mock_nc.subscribe = fake_subscribe

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._holds_pid_file", return_value=True),
    ):
        with patch("ai_cli.sync._release_pid_file"):
            with patch("ai_cli.messaging.NATSClient._open_ssh_tunnel", new=AM()):
                with patch("nats.connect", new=AM(return_value=mock_nc)):
                    with patch("asyncio.sleep", side_effect=asyncio.CancelledError):
                        with patch("ai_cli.sync.sync_pull", return_value=1):
                            result = sync_watch([])

    assert result == 0
    assert "pull failed" in capsys.readouterr().err


def test_sync_watch_when_verbose_then_prints_connected(tmp_path, capsys):
    """Covers line 1644: verbose print when connected to NATS."""
    import asyncio
    from unittest.mock import AsyncMock as AM

    mock_nc = MagicMock()

    async def fake_subscribe(subject, cb):
        pass  # Don't trigger any messages

    mock_nc.subscribe = fake_subscribe

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._holds_pid_file", return_value=True),
    ):
        with patch("ai_cli.sync._release_pid_file"):
            with patch("ai_cli.messaging.NATSClient._open_ssh_tunnel", new=AM()):
                with patch("nats.connect", new=AM(return_value=mock_nc)):
                    with patch("asyncio.sleep", side_effect=asyncio.CancelledError):
                        result = sync_watch(["--verbose"])

    assert result == 0
    assert "connected to NATS" in capsys.readouterr().out


@pytest.mark.filterwarnings("error::RuntimeWarning")
@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
def test_sync_watch_when_keyboard_interrupt_during_run_then_returns_0(capsys):
    """Covers lines 1651-1652: KeyboardInterrupt during asyncio.run → ok=True, return 0."""

    def interrupted_run(coro):
        coro.close()
        raise KeyboardInterrupt

    with (
        patch("ai_cli.sync._acquire_pid_file", return_value=True),
        patch("ai_cli.sync._holds_pid_file", return_value=True),
    ):
        with patch("ai_cli.sync._release_pid_file"):
            with patch("asyncio.run", side_effect=interrupted_run):
                result = sync_watch([])
    assert result == 0
    gc.collect()


# ---------------------------------------------------------------------------
# Group C: sync.py verbose/edge branches (592, 658, 831, 892, 1014, 1134-1136, 1244)
# ---------------------------------------------------------------------------


def test_purge_phantom_history_entries_when_no_history_then_returns_zero():
    """Early exit when history.jsonl doesn't exist."""
    with patch("pathlib.Path.home", return_value=Path("/tmp/nonexistent_purge_test")):
        result = purge_phantom_history_entries()
    assert result == 0


def test_purge_phantom_history_entries_when_no_phantoms_then_returns_zero(tmp_path):
    """Genuine worktree entries (UUID only in worktree) are kept."""
    import json as _json

    history = tmp_path / ".claude" / "history.jsonl"
    history.parent.mkdir(parents=True)
    # A genuine worktree conversation — UUID not in any main-project entry
    wt_cwd = str(tmp_path / "projects" / "myapp" / ".worktrees" / "wt-1")
    history.write_text(_json.dumps({"project": wt_cwd, "sessionId": "genuine-uuid"}) + "\n")

    with patch("pathlib.Path.home", return_value=tmp_path):
        result = purge_phantom_history_entries()

    assert result == 0
    assert "genuine-uuid" in history.read_text()


def test_purge_phantom_history_entries_when_phantoms_exist_then_removes_them(tmp_path, capsys):
    """Phantom entries (worktree path, UUID also in main-project) are removed."""
    import json as _json

    history = tmp_path / ".claude" / "history.jsonl"
    history.parent.mkdir(parents=True)

    main_cwd = str(tmp_path / "projects" / "myapp")
    wt_cwd = str(tmp_path / "projects" / "myapp" / ".worktrees" / "wt-1")

    main_entry = _json.dumps({"project": main_cwd, "sessionId": "shared-uuid"})
    phantom_entry = _json.dumps({"project": wt_cwd, "sessionId": "shared-uuid"})
    genuine_wt_entry = _json.dumps({"project": wt_cwd, "sessionId": "wt-only-uuid"})
    history.write_text("\n".join([main_entry, phantom_entry, genuine_wt_entry]) + "\n")

    with patch("pathlib.Path.home", return_value=tmp_path):
        result = purge_phantom_history_entries(verbose=True)

    assert result == 1
    assert "purge phantom history" in capsys.readouterr().out
    remaining = history.read_text()
    assert "shared-uuid" in remaining  # main-project entry kept
    assert "wt-only-uuid" in remaining  # genuine worktree entry kept
    # Phantom (worktree path + shared UUID) is gone
    lines = [_json.loads(l) for l in remaining.strip().split("\n") if l]
    wt_shared = [l for l in lines if l["project"] == wt_cwd and l["sessionId"] == "shared-uuid"]
    assert wt_shared == []
    assert any(Path(line["project"]) == Path(main_cwd) for line in lines)


def test_purge_phantom_history_entries_when_malformed_json_then_keeps_line(tmp_path):
    """Malformed JSON lines are kept (exception path)."""
    history = tmp_path / ".claude" / "history.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text('{"project": "ok", "sessionId": "s1"}\nnot-json\n')

    with patch("pathlib.Path.home", return_value=tmp_path):
        result = purge_phantom_history_entries()

    assert result == 0
    assert "not-json" in history.read_text()


def test_replicate_to_worktrees_when_lock_dir_not_in_replicated_then_skips(tmp_path):
    """Covers line 892: continue when lock dir UUID not in replicated_uuids."""
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    myapp.mkdir(parents=True)
    wt_dir = myapp / ".worktrees" / "myapp-1"
    wt_dir.mkdir(parents=True)
    (wt_dir / ".git").write_text("gitdir")

    cc_projects = tmp_path / "cc"
    cc_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    cc_dir.mkdir(parents=True)

    # JSONL that doesn't match worktree (no title/cwd match) → not replicated
    conv = cc_dir / "abc123.jsonl"
    conv.write_text('{"cwd":"/somewhere/else"}\n')

    # Lock dir for that UUID — will NOT be in replicated_uuids since conv wasn't copied
    lock_dir = cc_dir / "abc123"
    lock_dir.mkdir()

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        _replicate_to_worktrees(cc_projects, _SERVER_PREFIX, verbose=False)
    # Lock dir was skipped (UUID not in replicated set)
    wt_cc_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    assert not (wt_cc_dir / "abc123").exists()


# ---------------------------------------------------------------------------
# Group D: dream safety guard (sync.py:1285-1292, 1298-1319, 1322-1323)
# ---------------------------------------------------------------------------


def test_wait_for_dream_completion_when_no_pid_file_then_returns_immediately(tmp_path):
    """Pid file missing → returns immediately without connecting to NATS."""
    with patch("ai_cli.sync._pid_file_path", return_value=tmp_path / "nonexistent.pid"):
        with patch("ai_cli.messaging.NATSClient") as mock_cls:
            _wait_for_dream_completion(verbose=False)
    mock_cls.assert_not_called()


def test_wait_for_dream_completion_when_no_recent_write_then_closes_and_returns(tmp_path):
    """Covers lines 1285-1292, 1294-1296: MEMORY.md mtime is old → close and return."""
    pid_file = tmp_path / "memory-watch.pid"
    pid_file.write_text("12345")

    mock_client = MagicMock()
    mock_client.nc = MagicMock()

    async def fake_connect():
        pass

    async def fake_close():
        pass

    mock_client.connect = fake_connect
    mock_client.close = AsyncMock()

    # cc_projects with a MEMORY.md that's old (mtime 60s ago)
    cc_projects = tmp_path / ".claude" / "projects"
    cc_projects.mkdir(parents=True)
    old_mem = cc_projects / "myproj" / "MEMORY.md"
    old_mem.parent.mkdir()
    old_mem.write_text("old content")
    import os as _os

    _os.utime(old_mem, (0, 0))  # epoch — definitely old

    with (
        patch("ai_cli.sync._pid_file_path", return_value=pid_file),
        patch("ai_cli.messaging.NATSClient", return_value=mock_client),
        patch("pathlib.Path.home", return_value=tmp_path),
    ):
        _wait_for_dream_completion(verbose=False)

    mock_client.close.assert_awaited_once()


@pytest.mark.filterwarnings("error::RuntimeWarning")
@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
def test_wait_for_dream_completion_when_recent_write_and_timeout_then_proceeds(tmp_path):
    """Covers lines 1314-1316: asyncio.TimeoutError path in dream guard."""

    pid_file = tmp_path / "memory-watch.pid"
    pid_file.write_text("12345")

    mock_sub = AsyncMock()
    mock_nc = MagicMock()
    mock_nc.subscribe = AsyncMock(return_value=mock_sub)

    mock_client = NATSClient()
    mock_client.nc = mock_nc

    async def fake_connect():
        pass

    mock_client.connect = fake_connect
    mock_client.close = AsyncMock()

    cc_projects = tmp_path / ".claude" / "projects"
    cc_projects.mkdir(parents=True)
    recent_mem = cc_projects / "myproj" / "MEMORY.md"
    recent_mem.parent.mkdir()
    recent_mem.write_text("fresh")

    async def fake_wait_for_timeout(coro, timeout):
        coro.close()
        raise TimeoutError

    with (
        patch("ai_cli.sync._pid_file_path", return_value=pid_file),
        patch("ai_cli.messaging.NATSClient", return_value=mock_client),
        patch("pathlib.Path.home", return_value=tmp_path),
        patch("asyncio.wait_for", fake_wait_for_timeout),
    ):
        _wait_for_dream_completion(verbose=True)

    mock_sub.unsubscribe.assert_awaited()
    mock_client.close.assert_awaited()
    gc.collect()


def test_wait_for_dream_completion_when_stat_raises_then_continues(tmp_path):
    """Line 1293: stat() raises in rglob loop — recent_write stays False, returns early."""
    pid_file = tmp_path / "memory-watch.pid"
    pid_file.write_text("12345")

    mock_client = MagicMock()
    mock_client.nc = MagicMock()

    async def fake_connect():
        pass

    mock_client.connect = fake_connect
    mock_client.close = AsyncMock()

    # Create a MEMORY.md so rglob finds it, then make stat() raise
    cc_projects = tmp_path / ".claude" / "projects"
    cc_projects.mkdir(parents=True)
    mem = cc_projects / "myproj" / "MEMORY.md"
    mem.parent.mkdir()
    mem.write_text("content")

    # Only break stat on MEMORY.md files, not on directories (needed for .exists())
    _real_stat = Path.stat.__wrapped__ if hasattr(Path.stat, "__wrapped__") else None

    def broken_stat(self):
        if self.name == "MEMORY.md":
            raise PermissionError("no access")
        return type(self).stat.__wrapped__(self) if _real_stat else Path.stat(self)

    # Use a simpler approach: patch at module level within the async function
    import os as _os

    original_os_stat = _os.stat

    def broken_os_stat(path, *args, **kwargs):
        if str(path).endswith("MEMORY.md"):
            raise PermissionError("no access")
        return original_os_stat(path, *args, **kwargs)

    with (
        patch("ai_cli.sync._pid_file_path", return_value=pid_file),
        patch("ai_cli.messaging.NATSClient", return_value=mock_client),
        patch("pathlib.Path.home", return_value=tmp_path),
        patch("os.stat", broken_os_stat),
    ):
        _wait_for_dream_completion(verbose=False)

    # recent_write stays False → closes and returns
    mock_client.close.assert_awaited_once()


def test_wait_for_dream_completion_when_on_completed_fires_then_event_set(tmp_path):
    """Line 1305-1306: on_completed callback fires via subscribe, sets completed event."""
    pid_file = tmp_path / "memory-watch.pid"
    pid_file.write_text("12345")

    mock_sub = AsyncMock()

    # Capture the subscribe callback and invoke it immediately
    captured_cb = None

    async def fake_subscribe(subject, cb):
        nonlocal captured_cb
        captured_cb = cb
        # Immediately invoke the callback to simulate a NATS message arriving
        msg = MagicMock()
        msg.data = b"{}"
        await cb(msg)
        return mock_sub

    mock_nc = MagicMock()
    mock_nc.subscribe = fake_subscribe

    mock_client = NATSClient()
    mock_client.nc = mock_nc

    async def fake_connect():
        pass

    mock_client.connect = fake_connect
    mock_client.close = AsyncMock()

    # MEMORY.md with current mtime (recent write)
    cc_projects = tmp_path / ".claude" / "projects"
    cc_projects.mkdir(parents=True)
    recent_mem = cc_projects / "myproj" / "MEMORY.md"
    recent_mem.parent.mkdir()
    recent_mem.write_text("fresh")

    with (
        patch("ai_cli.sync._pid_file_path", return_value=pid_file),
        patch("ai_cli.messaging.NATSClient", return_value=mock_client),
        patch("pathlib.Path.home", return_value=tmp_path),
    ):
        _wait_for_dream_completion(verbose=True)

    mock_sub.unsubscribe.assert_awaited()
    mock_client.close.assert_awaited()


def test_wait_for_dream_completion_when_asyncio_run_raises_then_nonfatal():
    """Line 1324: outermost except catches asyncio.run failure."""
    with patch("ai_cli.sync._pid_file_path", return_value=Path("/tmp/fake.pid")):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("asyncio.run", side_effect=RuntimeError("event loop broken")):
                _wait_for_dream_completion(verbose=False)  # must not raise


# ---------------------------------------------------------------------------
# clean_worktree_cc_dirs
# ---------------------------------------------------------------------------


def test_clean_worktree_cc_dirs_when_no_cc_dir_then_returns_zeros(tmp_path):
    cc_projects = tmp_path / "cc"
    result = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX)
    assert result == (0, 0)


def test_clean_worktree_cc_dirs_when_duplicate_untitled_then_removes(tmp_path):
    """Removes a JSONL copy whose UUID exists in the main CC dir, has no matching title,
    and is not larger than the main copy (i.e. not extended by a resumed conversation)."""
    cc_projects = tmp_path / "cc"
    main_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    wt_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    main_dir.mkdir(parents=True)
    wt_dir.mkdir(parents=True)

    # File exists in BOTH dirs with identical content — unmodified stale copy
    content = '{"cwd": "/projects/myapp", "msg": "hello"}\n'
    (main_dir / "abc123.jsonl").write_text(content)
    wt_copy = wt_dir / "abc123.jsonl"
    wt_copy.write_text(content)

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX)
    assert removed_jsonl == 1
    assert removed_lock == 0
    assert not wt_copy.exists()
    # Original in main dir untouched
    assert (main_dir / "abc123.jsonl").exists()


def test_clean_worktree_cc_dirs_when_worktree_copy_extended_then_keeps(tmp_path):
    """Keeps a JSONL copy in the worktree if it is larger than the main copy
    (conversation was resumed and extended in the worktree — in-progress work)."""
    cc_projects = tmp_path / "cc"
    main_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    wt_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    main_dir.mkdir(parents=True)
    wt_dir.mkdir(parents=True)

    # Main copy is shorter; worktree copy has more messages appended
    (main_dir / "abc123.jsonl").write_text('{"cwd": "/projects/myapp"}\n')
    wt_copy = wt_dir / "abc123.jsonl"
    wt_copy.write_text('{"cwd": "/projects/myapp"}\n{"role":"user","content":"hello"}\n')

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX)
    assert removed_jsonl == 0
    assert wt_copy.exists()


def test_clean_worktree_cc_dirs_when_correct_title_then_keeps(tmp_path):
    """Keeps a JSONL file with the correct customTitle for this worktree."""
    cc_projects = tmp_path / "cc"
    main_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    wt_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    main_dir.mkdir(parents=True)
    wt_dir.mkdir(parents=True)

    (main_dir / "abc123.jsonl").write_text('{"customTitle": "myapp-1", "cwd": "/projects/myapp"}\n')
    wt_file = wt_dir / "abc123.jsonl"
    wt_file.write_text('{"customTitle": "myapp-1", "cwd": "/projects/myapp/.worktrees/myapp-1"}\n')

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX)
    assert removed_jsonl == 0
    assert wt_file.exists()


def test_clean_worktree_cc_dirs_when_unique_to_worktree_then_keeps(tmp_path):
    """Keeps a JSONL file that only exists in the worktree (not a copy of main)."""
    cc_projects = tmp_path / "cc"
    main_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    wt_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    main_dir.mkdir(parents=True)
    wt_dir.mkdir(parents=True)

    # Only in worktree, not in main — not a duplicate, keep it
    wt_file = wt_dir / "unique99.jsonl"
    wt_file.write_text('{"cwd": "/projects/myapp/.worktrees/myapp-1"}\n')

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX)
    assert removed_jsonl == 0
    assert wt_file.exists()


def test_clean_worktree_cc_dirs_when_orphan_lock_dir_then_removes(tmp_path):
    """Removes a UUID lock directory that has no corresponding .jsonl file."""
    cc_projects = tmp_path / "cc"
    wt_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    wt_dir.mkdir(parents=True)

    # Orphan lock dir — no matching .jsonl
    lock = wt_dir / "deadbeef-0000"
    lock.mkdir()
    (lock / "lock").write_text("lock data")

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX)
    assert removed_lock == 1
    assert not lock.exists()


def test_clean_worktree_cc_dirs_when_lock_has_jsonl_then_keeps_lock(tmp_path):
    """Keeps a lock dir when a matching .jsonl exists in the same CC dir."""
    cc_projects = tmp_path / "cc"
    wt_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    wt_dir.mkdir(parents=True)

    jsonl = wt_dir / "abc123.jsonl"
    jsonl.write_text('{"customTitle": "myapp-1"}\n')
    lock = wt_dir / "abc123"
    lock.mkdir()

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX)
    assert removed_lock == 0
    assert lock.exists()


def test_clean_worktree_cc_dirs_when_dry_run_then_no_deletions(tmp_path, capsys):
    """dry_run=True counts removals but does not delete files."""
    cc_projects = tmp_path / "cc"
    main_dir = cc_projects / f"{_SERVER_PREFIX}myapp"
    wt_dir = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    main_dir.mkdir(parents=True)
    wt_dir.mkdir(parents=True)

    # Identical content — stale unmodified copy
    content = '{"cwd": "/projects/myapp", "x": 1}\n'
    (main_dir / "abc123.jsonl").write_text(content)
    wt_copy = wt_dir / "abc123.jsonl"
    wt_copy.write_text(content)
    orphan = wt_dir / "deadbeef"
    orphan.mkdir()

    removed_jsonl, removed_lock = clean_worktree_cc_dirs(cc_projects, _SERVER_PREFIX, dry_run=True, verbose=True)
    assert removed_jsonl == 1
    assert removed_lock == 1
    # Files still exist — dry run did not delete
    assert wt_copy.exists()
    assert orphan.exists()
    out = capsys.readouterr().out
    assert "stale copy" in out
    assert "orphan lock" in out


# ---------------------------------------------------------------------------
# repair_worktree_cc_dir
# ---------------------------------------------------------------------------


def test_repair_worktree_cc_dir_when_project_missing_then_returns_zero(tmp_path, capsys):
    cc_projects = tmp_path / "cc"
    cc_projects.mkdir(parents=True)
    projects_base = tmp_path / "projects"
    projects_base.mkdir()

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        result = repair_worktree_cc_dir("missing-project", "session-1", cc_projects, _SERVER_PREFIX)
    assert result == 0
    assert "not found" in capsys.readouterr().err


def test_repair_worktree_cc_dir_when_worktree_missing_then_returns_zero(tmp_path, capsys):
    cc_projects = tmp_path / "cc"
    cc_projects.mkdir(parents=True)
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    myapp.mkdir(parents=True)

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        result = repair_worktree_cc_dir("myapp", "no-such-wt", cc_projects, _SERVER_PREFIX)
    assert result == 0
    assert "not found" in capsys.readouterr().err


def test_repair_worktree_cc_dir_when_no_main_cc_dir_then_returns_zero(tmp_path, capsys):
    cc_projects = tmp_path / "cc"
    cc_projects.mkdir(parents=True)
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    wt_dir = myapp / ".worktrees" / "myapp-1"
    wt_dir.mkdir(parents=True)

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        result = repair_worktree_cc_dir("myapp", "myapp-1", cc_projects, _SERVER_PREFIX)
    assert result == 0
    assert "no CC dir" in capsys.readouterr().err


def test_repair_worktree_cc_dir_when_conversations_exist_then_copies(tmp_path, capsys):
    """Copies all main project JSONL files to the worktree CC dir with cwd translation."""
    cc_projects = tmp_path / "cc"
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    wt_path = myapp / ".worktrees" / "myapp-1"
    wt_path.mkdir(parents=True)

    main_cc = cc_projects / f"{_SERVER_PREFIX}myapp"
    main_cc.mkdir(parents=True)

    main_cwd = str(myapp)
    wt_cwd = str(wt_path)
    conv = main_cc / "abc123.jsonl"
    conv.write_text(f'{{"cwd":"{main_cwd}", "msg":"hello"}}\n')

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        result = repair_worktree_cc_dir("myapp", "myapp-1", cc_projects, _SERVER_PREFIX, verbose=True)

    assert result == 1
    wt_cc = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    dst = wt_cc / "abc123.jsonl"
    assert dst.exists()
    content = dst.read_text()
    # cwd should be translated to worktree path; original standalone cwd value replaced
    assert f'"cwd":"{wt_cwd}"' in content
    assert f'"cwd":"{main_cwd}"' not in content
    out = capsys.readouterr().out
    assert "copy" in out


def test_repair_worktree_cc_dir_when_file_already_exists_then_skips(tmp_path):
    """Does not overwrite a file that already exists in the worktree CC dir."""
    cc_projects = tmp_path / "cc"
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    wt_path = myapp / ".worktrees" / "myapp-1"
    wt_path.mkdir(parents=True)

    main_cc = cc_projects / f"{_SERVER_PREFIX}myapp"
    main_cc.mkdir(parents=True)
    wt_cc = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    wt_cc.mkdir(parents=True)

    (main_cc / "abc123.jsonl").write_text('{"cwd": "/projects/myapp"}\n')
    existing = wt_cc / "abc123.jsonl"
    existing.write_text("already here\n")

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        result = repair_worktree_cc_dir("myapp", "myapp-1", cc_projects, _SERVER_PREFIX)

    assert result == 0
    assert existing.read_text() == "already here\n"


def test_repair_worktree_cc_dir_when_orphan_lock_exists_then_removes(tmp_path):
    """Removes orphan lock dirs before copying conversations."""
    cc_projects = tmp_path / "cc"
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    wt_path = myapp / ".worktrees" / "myapp-1"
    wt_path.mkdir(parents=True)

    main_cc = cc_projects / f"{_SERVER_PREFIX}myapp"
    main_cc.mkdir(parents=True)
    wt_cc = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    wt_cc.mkdir(parents=True)

    (main_cc / "abc123.jsonl").write_text('{"cwd": "/projects/myapp"}\n')
    # Orphan lock dir — no matching .jsonl in worktree
    orphan = wt_cc / "deadbeef-0000"
    orphan.mkdir()

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        repair_worktree_cc_dir("myapp", "myapp-1", cc_projects, _SERVER_PREFIX)

    assert not orphan.exists()


def test_repair_worktree_cc_dir_when_dry_run_then_no_writes(tmp_path, capsys):
    cc_projects = tmp_path / "cc"
    projects_base = tmp_path / "projects"
    myapp = projects_base / "myapp"
    wt_path = myapp / ".worktrees" / "myapp-1"
    wt_path.mkdir(parents=True)

    main_cc = cc_projects / f"{_SERVER_PREFIX}myapp"
    main_cc.mkdir(parents=True)
    (main_cc / "abc123.jsonl").write_text('{"cwd": "/projects/myapp"}\n')

    with patch("ai_cli.config._get_projects_dir", return_value=projects_base):
        result = repair_worktree_cc_dir("myapp", "myapp-1", cc_projects, _SERVER_PREFIX, dry_run=True)

    assert result == 1
    wt_cc = cc_projects / f"{_SERVER_PREFIX}myapp--worktrees-myapp-1"
    assert not wt_cc.exists()
    assert "dry-run" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# _has_conflict_markers / _leaves_conflict_marker — line-anchored marker detection
# ---------------------------------------------------------------------------


def test_given_texts_when_checked_for_conflict_markers_then_only_line_anchored_markers_count():
    """A file whose PROSE mentions marker characters (a memory note about conflict hygiene,
    a shell command example) must not be misclassified as conflicted: a bare substring
    search false-positives on this and previously corrupted such a file when the
    LLM-merge path rewrote it. The LLM-output check must use the same detection, or a
    clean merge that quotes marker characters is rejected as still conflicted."""
    from ai_cli.sync import _has_conflict_markers, _leaves_conflict_marker

    prose = (
        "Before staging, run `grep -c '^\\(<<<<<<<\\|=======\\|>>>>>>>\\)' .beads/*.jsonl`"
        " and require 0. Nothing draws the eye to a `<<<<<<<` among them.\n"
    )
    rows = [
        (_has_conflict_markers, "<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> main\n", True),
        (_has_conflict_markers, prose, False),
        (
            _leaves_conflict_marker,
            "Related: a rebase conflict shows `<<<<<<<` and `>>>>>>>` markers in the diff.\n",
            False,
        ),
        (_leaves_conflict_marker, "<<<<<<< HEAD\nstill conflicted\n>>>>>>> main\n", True),
    ]
    wrong = [(fn.__name__, text) for fn, text, expected in rows if fn(text) is not expected]
    assert wrong == []


# ---------------------------------------------------------------------------
# _llm_merge_memory_conflict
# ---------------------------------------------------------------------------


def test_llm_merge_memory_conflict_when_content_has_no_real_markers_then_returns_unchanged():
    """A file with no genuine conflict markers (only prose that quotes marker characters)
    must never reach an LLM merge attempt — there is nothing to resolve, and sending it
    anyway risks a nonsensical response corrupting the file (measured)."""
    from ai_cli.sync import _llm_merge_memory_conflict

    content = "See the example: `<<<<<<<` then `>>>>>>>` in a rebase.\n"

    with (
        patch("ai_cli.sync._codex_merge_memory_conflict") as mock_codex,
        patch("ai_cli.sync._gemini_merge_memory_conflict") as mock_gemini,
    ):
        result = _llm_merge_memory_conflict(content, "note.md")

    assert result == content
    mock_codex.assert_not_called()
    mock_gemini.assert_not_called()


def test_llm_merge_memory_conflict_when_no_api_key_then_returns_none(monkeypatch):
    from ai_cli.sync import _llm_merge_memory_conflict

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with patch("ai_cli.sync._codex_merge_memory_conflict", return_value=None):
        result = _llm_merge_memory_conflict("<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> main\n", "test.md")
    assert result is None


def test_llm_merge_memory_conflict_when_api_exception_then_returns_none(monkeypatch):
    from ai_cli.sync import _llm_merge_memory_conflict

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = RuntimeError("network error")

    with (
        patch("ai_cli.sync._codex_merge_memory_conflict", return_value=None),
        patch("google.genai.Client", return_value=mock_client),
    ):
        result = _llm_merge_memory_conflict("<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> main\n", "test.md")

    assert result is None


def test_llm_merge_memory_conflict_when_llm_leaves_markers_then_returns_none(monkeypatch):
    """If the LLM output still contains conflict markers, we must reject it — applying it would corrupt the file."""
    from ai_cli.sync import _llm_merge_memory_conflict

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")

    mock_response = MagicMock()
    mock_response.text = "<<<<<<< HEAD\nstill has markers\n>>>>>>> main\n"
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = mock_response

    with (
        patch("ai_cli.sync._codex_merge_memory_conflict", return_value=None),
        patch("google.genai.Client", return_value=mock_client),
    ):
        result = _llm_merge_memory_conflict("<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> main\n", "test.md")

    assert result is None


def test_llm_merge_memory_conflict_when_llm_succeeds_then_returns_merged_content(monkeypatch):
    """Successful merge via the Gemini fallback: both sides preserved, no conflict markers in output."""
    from ai_cli.sync import _llm_merge_memory_conflict

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")

    merged_text = "# Memory\n- local entry\n- remote entry\n"
    mock_response = MagicMock()
    mock_response.text = merged_text
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = mock_response

    conflict_content = "<<<<<<< HEAD\n- local entry\n=======\n- remote entry\n>>>>>>> main\n"

    with (
        patch("ai_cli.sync._codex_merge_memory_conflict", return_value=None),
        patch("google.genai.Client", return_value=mock_client),
    ):
        result = _llm_merge_memory_conflict(conflict_content, "memory.md")

    assert result == merged_text
    # Verify the prompt included the conflict content and filename
    call_args = mock_client.models.generate_content.call_args
    prompt = call_args[1]["contents"] if "contents" in call_args[1] else call_args[0][1]
    assert "memory.md" in prompt
    assert conflict_content in prompt


# ---------------------------------------------------------------------------
# _codex_merge_memory_conflict / Codex-first orchestration in _llm_merge_memory_conflict
# ---------------------------------------------------------------------------


def test_given_codex_failures_when_merging_a_memory_conflict_then_codex_returns_none():
    from ai_cli.sync import _codex_merge_memory_conflict

    conflict = "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> main\n"
    cx = "/usr/local/bin/cx"
    rows = {
        "cx unavailable": {"which": None, "run": None},
        "cx exits nonzero": {"which": cx, "run": MagicMock(returncode=1, stdout="", stderr="codex: error")},
        "output leaves markers": {
            "which": cx,
            "run": MagicMock(returncode=0, stdout="<<<<<<< HEAD\nstill conflicted\n>>>>>>> main\n", stderr=""),
        },
        "subprocess error": {"which": cx, "run": OSError("no such file")},
    }
    results = {}
    for name, row in rows.items():
        run_kwargs = {"side_effect": row["run"]} if isinstance(row["run"], Exception) else {"return_value": row["run"]}
        with (
            patch("shutil.which", return_value=row["which"]),
            patch("pathlib.Path.exists", return_value=False)
            if row["which"] is None
            else patch("ai_cli.sync.subprocess.run", **run_kwargs),
        ):
            results[name] = _codex_merge_memory_conflict(conflict, "test.md")
    assert {name: got for name, got in results.items() if got is not None} == {}


def test_codex_merge_memory_conflict_when_cx_succeeds_then_returns_merged_content_via_mechanical_role():
    from ai_cli.sync import _codex_merge_memory_conflict

    merged_text = "# Memory\n- local entry\n- remote entry\n"
    mock_result = MagicMock(returncode=0, stdout=merged_text, stderr="")
    conflict_content = "<<<<<<< HEAD\n- local entry\n=======\n- remote entry\n>>>>>>> main\n"

    with (
        patch("shutil.which", return_value="/usr/local/bin/cx"),
        patch("ai_cli.sync.subprocess.run", return_value=mock_result) as mock_run,
    ):
        result = _codex_merge_memory_conflict(conflict_content, "memory.md")

    assert result == merged_text
    argv = mock_run.call_args[0][0]
    assert argv[0] == "/usr/local/bin/cx"
    assert "mechanical" in argv
    prompt = argv[-1]
    assert "memory.md" in prompt
    assert conflict_content in prompt


def test_llm_merge_memory_conflict_when_codex_succeeds_then_gemini_not_called():
    """Codex is the primary path — a successful Codex merge must never invoke Gemini."""
    from ai_cli.sync import _llm_merge_memory_conflict

    merged_text = "# Memory\n- codex merged this\n"
    mock_genai_client = MagicMock()

    with (
        patch("ai_cli.sync._codex_merge_memory_conflict", return_value=merged_text) as mock_codex,
        patch("google.genai.Client", return_value=mock_genai_client) as mock_gemini_client,
    ):
        result = _llm_merge_memory_conflict("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> main\n", "memory.md")

    assert result == merged_text
    mock_codex.assert_called_once()
    mock_gemini_client.assert_not_called()


# ---------------------------------------------------------------------------
# apply_pull_files — LLM auto-merge path for conflict markers
# ---------------------------------------------------------------------------


def test_apply_pull_files_when_conflict_markers_and_llm_succeeds_then_file_written_no_conflict_file(tmp_path, capsys):
    """When LLM successfully merges conflict markers, the merged content goes to dst and staging is updated.
    No .conflict file should be created. applied_count should reflect the merge."""
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    conflict_dir = tmp_path / "conflicts"

    (staging_dir / "myproject" / "memory").mkdir(parents=True)
    conflict_content = "<<<<<<< HEAD\n- local note\n=======\n- remote note\n>>>>>>> main\n"
    staging_mem = staging_dir / "myproject" / "memory" / "project_notes.md"
    staging_mem.write_text(conflict_content)

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    local_project_dir.mkdir(parents=True)

    merged_content = "- local note\n- remote note\n"

    with (
        patch("ai_cli.sync.CONFLICT_DIR", conflict_dir),
        patch("ai_cli.sync._llm_merge_memory_conflict", return_value=merged_content),
    ):
        result = apply_pull_files(
            staging_dir=staging_dir,
            cc_projects_dir=cc_projects_dir,
            local_prefix=_MAC_PREFIX,
            memories_only=False,
            verbose=True,
            dry_run=False,
        )

    # No conflicts — the LLM resolved it
    assert result["conflicts"] == []
    assert staging_mem in result["staging_to_commit"]
    out = capsys.readouterr().out
    assert "auto-merged" in out
    assert "memory/project_notes.md" in out.replace("\\", "/")
    # Merged content written to the local CC file
    local_mem = local_project_dir / "memory" / "project_notes.md"
    assert local_mem.exists()
    assert local_mem.read_text() == merged_content
    # Staging file also updated so future pulls don't re-detect
    assert staging_mem.read_text() == merged_content
    # No conflict file created
    assert not conflict_dir.exists() or not list(conflict_dir.rglob("*.conflict"))


def test_apply_pull_files_when_conflict_markers_and_llm_fails_then_conflict_file_written(tmp_path):
    """When LLM fails (no key), conflict file is written and local CC file is NOT modified."""
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    conflict_dir = tmp_path / "conflicts"

    (staging_dir / "myproject" / "memory").mkdir(parents=True)
    conflict_content = "<<<<<<< HEAD\nlocal content\n=======\nremote content\n>>>>>>> origin/main\n"
    (staging_dir / "myproject" / "memory" / "project_current_work.md").write_text(conflict_content)

    local_project_dir = cc_projects_dir / "-Users-user-projects-myproject"
    local_mem_dir = local_project_dir / "memory"
    local_mem_dir.mkdir(parents=True)
    local_mem = local_mem_dir / "project_current_work.md"
    local_mem.write_text("original local content\n")

    with (
        patch("ai_cli.sync.CONFLICT_DIR", conflict_dir),
        patch("ai_cli.sync._llm_merge_memory_conflict", return_value=None),
    ):
        result = apply_pull_files(
            staging_dir=staging_dir,
            cc_projects_dir=cc_projects_dir,
            local_prefix=_MAC_PREFIX,
            memories_only=False,
            verbose=False,
            dry_run=False,
            local_projects_root=tmp_path / "projects",
        )

    assert len(result["conflicts"]) == 1
    staging_mem = staging_dir / "myproject" / "memory" / "project_current_work.md"
    assert staging_mem in [staging_dst for _, staging_dst in result["staging_to_overwrite"]]
    # Conflict file written
    conflict_path = conflict_dir / "myproject" / "memory" / "project_current_work.md.conflict"
    assert conflict_path.exists()
    # Local CC file untouched — conflict markers must not overwrite good data
    assert local_mem.read_text() == "original local content\n"


def test_apply_pull_files_when_conflict_markers_and_dry_run_then_llm_not_called(tmp_path):
    """In dry-run mode, LLM is never called and nothing is written."""
    staging_dir = tmp_path / "staging"
    cc_projects_dir = tmp_path / "cc_projects"
    conflict_dir = tmp_path / "conflicts"

    (staging_dir / "myproject" / "memory").mkdir(parents=True)
    conflict_content = "<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> main\n"
    (staging_dir / "myproject" / "memory" / "note.md").write_text(conflict_content)
    cc_projects_dir.mkdir()

    mock_llm = MagicMock()

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._llm_merge_memory_conflict", mock_llm):
            apply_pull_files(
                staging_dir=staging_dir,
                cc_projects_dir=cc_projects_dir,
                local_prefix=_MAC_PREFIX,
                memories_only=False,
                verbose=False,
                dry_run=True,
            )

    mock_llm.assert_not_called()
    assert not conflict_dir.exists()


# ---------------------------------------------------------------------------
# sync_resolve
# ---------------------------------------------------------------------------


def test_sync_resolve_when_no_conflict_files_then_returns_0_and_prints_clean(tmp_path, capsys):
    from ai_cli.sync import sync_resolve

    conflict_dir = tmp_path / "conflicts"
    cc_dir = tmp_path / "cc"
    cc_dir.mkdir()

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
            with patch("ai_cli.sync.load_sync_config", return_value=MagicMock(local_prefix=_MAC_PREFIX)):
                result = sync_resolve([])

    assert result == 0
    assert "No conflict files found" in capsys.readouterr().out


def test_given_jsonl_backups_and_cascading_artifacts_when_resolving_then_both_and_their_empty_dir_are_removed(
    tmp_path, capsys
):
    """JSONL conflict backups are deleted because local already won; files with
    .conflict.conflict in the name are bug artifacts and are deleted unconditionally."""
    from ai_cli.sync import sync_resolve

    conflict_dir = tmp_path / "conflicts"
    project_dir = conflict_dir / "myproject"
    project_dir.mkdir(parents=True)
    backup = project_dir / "conflict-abc123.jsonl"
    backup.write_text('{"type":"human"}\n')
    artifact = project_dir / "MEMORY.md.conflict.conflict"
    artifact.write_text("cascading junk")
    cc_dir = tmp_path / "cc"
    cc_dir.mkdir()

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
            with patch("ai_cli.sync.load_sync_config", return_value=MagicMock(local_prefix=_MAC_PREFIX)):
                result = sync_resolve(["--verbose"])

    assert result == 0
    assert not backup.exists()
    assert not artifact.exists()
    assert not project_dir.exists()
    out = capsys.readouterr().out
    assert "jsonl backup" in out
    assert "cascading artifact" in out


def test_sync_resolve_when_memory_conflict_file_and_llm_succeeds_then_local_file_updated(tmp_path):
    """LLM merge writes merged content to the local CC file and removes the .conflict file."""
    from ai_cli.sync import sync_resolve

    conflict_dir = tmp_path / "conflicts"
    project_conflict_dir = conflict_dir / "myproject" / "memory"
    project_conflict_dir.mkdir(parents=True)
    conflict_file = project_conflict_dir / "MEMORY.md.conflict"
    conflict_content = "<<<<<<< HEAD\n- local\n=======\n- remote\n>>>>>>> main\n"
    conflict_file.write_text(conflict_content)

    cc_dir = tmp_path / "cc"
    local_project = cc_dir / "-Users-user-projects-myproject" / "memory"
    local_project.mkdir(parents=True)
    local_mem = local_project / "MEMORY.md"
    local_mem.write_text("old local content")

    merged = "- local\n- remote\n"

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
            with patch("ai_cli.sync.load_sync_config", return_value=MagicMock(local_prefix=_MAC_PREFIX)):
                with patch("ai_cli.sync._llm_merge_memory_conflict", return_value=merged):
                    result = sync_resolve([])

    assert result == 0
    # Local CC file updated with merged content
    assert local_mem.read_text() == merged
    # Conflict file removed after successful merge
    assert not conflict_file.exists()


def test_sync_resolve_when_memory_conflict_file_and_llm_fails_then_returns_1(tmp_path, capsys):
    """When LLM can't merge (no key), mem_failed is counted and exit code is 1."""
    from ai_cli.sync import sync_resolve

    conflict_dir = tmp_path / "conflicts"
    project_conflict_dir = conflict_dir / "myproject" / "memory"
    project_conflict_dir.mkdir(parents=True)
    conflict_file = project_conflict_dir / "notes.md.conflict"
    conflict_file.write_text("<<<<<<< HEAD\nlocal\n=======\nremote\n>>>>>>> main\n")

    cc_dir = tmp_path / "cc"
    cc_dir.mkdir()

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
            with patch("ai_cli.sync.load_sync_config", return_value=MagicMock(local_prefix=_MAC_PREFIX)):
                with patch("ai_cli.sync._llm_merge_memory_conflict", return_value=None):
                    result = sync_resolve([])

    # Exit code 1 when unresolved memory files remain
    assert result == 1
    # Conflict file preserved so user can resolve manually
    assert conflict_file.exists()
    err = capsys.readouterr().err
    assert "Could not auto-merge" in err


def test_sync_resolve_when_conflict_file_has_no_markers_then_treated_as_artifact(tmp_path):
    """.conflict files without actual conflict markers are stale artifacts — delete them."""
    from ai_cli.sync import sync_resolve

    conflict_dir = tmp_path / "conflicts"
    project_conflict_dir = conflict_dir / "myproject" / "memory"
    project_conflict_dir.mkdir(parents=True)
    stale = project_conflict_dir / "old_note.md.conflict"
    stale.write_text("no markers here — just old content")

    cc_dir = tmp_path / "cc"
    cc_dir.mkdir()

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
            with patch("ai_cli.sync.load_sync_config", return_value=MagicMock(local_prefix=_MAC_PREFIX)):
                result = sync_resolve([])

    assert result == 0
    assert not stale.exists()


def test_sync_resolve_when_dry_run_then_nothing_deleted(tmp_path, capsys):
    """Dry run must not delete or modify any files."""
    from ai_cli.sync import sync_resolve

    conflict_dir = tmp_path / "conflicts"
    project_dir = conflict_dir / "myproject"
    project_dir.mkdir(parents=True)
    backup = project_dir / "conflict-abc.jsonl"
    backup.write_text('{"type":"human"}\n')
    artifact = project_dir / "MEMORY.md.conflict.conflict"
    artifact.write_text("junk")

    cc_dir = tmp_path / "cc"
    cc_dir.mkdir()

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
            with patch("ai_cli.sync.load_sync_config", return_value=MagicMock(local_prefix=_MAC_PREFIX)):
                result = sync_resolve(["--dry-run"])

    assert result == 0
    assert backup.exists()
    assert artifact.exists()
    out = capsys.readouterr().out
    assert "[dry-run]" in out


def test_sync_resolve_handles_legacy_conflict_files_in_cc_projects_dir(tmp_path):
    """Legacy .conflict files inside the CC projects dir (old location) are also cleaned up."""
    from ai_cli.sync import sync_resolve

    conflict_dir = tmp_path / "conflicts"  # new location — empty

    cc_dir = tmp_path / "cc"
    legacy_project = cc_dir / "-Users-user-projects-myproject" / "memory"
    legacy_project.mkdir(parents=True)
    legacy_conflict = legacy_project / "MEMORY.md.conflict"
    legacy_conflict.write_text("no markers here")

    with patch("ai_cli.sync.CONFLICT_DIR", conflict_dir):
        with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
            with patch("ai_cli.sync.load_sync_config", return_value=MagicMock(local_prefix=_MAC_PREFIX)):
                result = sync_resolve([])

    assert result == 0
    # Legacy conflict file removed (no markers → artifact)
    assert not legacy_conflict.exists()


# ---------------------------------------------------------------------------
# apply_pull_files — staging_to_commit populated on LLM merge success
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# sync_pull — staging commit+push after conflict resolution
# ---------------------------------------------------------------------------


def _make_pull_cfg(tmp_path):
    from ai_cli.sync import SyncConfig

    return SyncConfig(
        remote_host="host",
        remote_url="ssh://host/repo.git",
        staging_dir=tmp_path / "staging",
        source_machine="mac",
        local_prefix=_MAC_PREFIX,
    )


def test_sync_pull_when_jsonl_conflict_then_staging_commit_and_push(tmp_path):
    """After a JSONL divergence, sync_pull must commit the staging overwrite AND push it
    to remote. Without the push the next pull re-fetches the diverged content and re-fires
    the notification — the double-fire bug observed in the April 20 conflict log."""
    cfg = _make_pull_cfg(tmp_path)
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    local_file = cc_dir / "conflict.jsonl"
    local_file.write_text('{"type":"human"}\n')
    staging_file = cfg.staging_dir / "conflict.jsonl"
    (cfg.staging_dir).mkdir(parents=True)
    staging_file.write_text('{"type":"human"}\n{"type":"ai"}\n')

    push_called = []

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                            with patch(
                                "ai_cli.sync.apply_pull_files",
                                return_value={
                                    "conflicts": ["jsonl myproject/conv.jsonl — remote saved as ..."],
                                    "applied_count": 0,
                                    "staging_to_overwrite": [(local_file, staging_file)],
                                    "staging_to_commit": [],
                                },
                            ):
                                with patch("ai_cli.sync.translate_history_jsonl"):
                                    with patch("ai_cli.sync.retranslate_project_jsonls"):
                                        with patch("ai_cli.sync.purge_phantom_history_entries"):
                                            with patch("ai_cli.sync.notify_conflicts"):
                                                with patch(
                                                    "ai_cli.sync._push_to_remote",
                                                    side_effect=lambda *a, **kw: push_called.append(True),
                                                ):
                                                    result = sync_pull([])

    assert result == 2
    # Push must be called so the remote staging repo reflects "take local"
    assert push_called, "staging remote push was not called after JSONL conflict resolution"


def test_sync_pull_when_llm_merge_succeeded_then_staging_commit_and_push(tmp_path):
    """When LLM merge succeeded (no conflicts in result), sync_pull must still commit
    and push the staging_to_commit files. Without this the merged content lives only in
    the staging working directory; the next git fetch+merge overwrites it from the remote,
    re-introducing the conflict markers."""
    cfg = _make_pull_cfg(tmp_path)
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)
    (cfg.staging_dir).mkdir(parents=True)
    staging_file = cfg.staging_dir / "merged.md"
    staging_file.write_text("merged content\n")

    push_called = []

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                            with patch(
                                "ai_cli.sync.apply_pull_files",
                                return_value={
                                    "conflicts": [],
                                    "applied_count": 1,
                                    "staging_to_overwrite": [],
                                    "staging_to_commit": [staging_file],
                                },
                            ):
                                with patch("ai_cli.sync.translate_history_jsonl"):
                                    with patch("ai_cli.sync.retranslate_project_jsonls"):
                                        with patch("ai_cli.sync.purge_phantom_history_entries"):
                                            with patch(
                                                "ai_cli.sync._push_to_remote",
                                                side_effect=lambda *a, **kw: push_called.append(True),
                                            ):
                                                result = sync_pull([])

    assert result == 0  # No unresolved conflicts
    assert push_called, "staging remote push was not called after LLM merge commit"


def test_sync_pull_when_staged_file_has_conflict_markers_then_refuses_commit(tmp_path, capsys):
    """The commit backstop must inspect the index, not trust the queued path's prior content."""
    cfg = _make_pull_cfg(tmp_path)
    _make_git_repo(cfg.staging_dir)
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)
    staging_file = cfg.staging_dir / "myproject" / "memory" / "notes.md"
    staging_file.parent.mkdir(parents=True)
    staging_file.write_text("<<<<<<< ours\nlocal\n=======\nremote\n>>>>>>> theirs\n")
    push_called = []
    real_run = subprocess.run

    def skip_network_git(args, **kwargs):
        if args[:2] in (["git", "fetch"], ["git", "merge"]):
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)

    with (
        patch("ai_cli.sync.load_sync_config", return_value=cfg),
        patch("ai_cli.sync.is_cc_active_locally", return_value=False),
        patch("ai_cli.sync._sync_projects_root", return_value=tmp_path / "projects"),
        patch("ai_cli.sync.init_staging_repo"),
        patch("ai_cli.sync._pre_pull_push_memories"),
        patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir),
        patch("ai_cli.sync.subprocess.run", side_effect=skip_network_git),
        patch(
            "ai_cli.sync.apply_pull_files",
            return_value={
                "conflicts": [],
                "applied_count": 0,
                "staging_to_overwrite": [],
                "staging_to_commit": [staging_file],
            },
        ),
        patch("ai_cli.sync.apply_task_files", return_value=0),
        patch("ai_cli.sync.apply_history_file", return_value=0),
        patch("ai_cli.sync.translate_history_jsonl"),
        patch("ai_cli.sync.retranslate_project_jsonls"),
        patch("ai_cli.sync.purge_phantom_history_entries"),
        patch("ai_cli.sync.notify_conflicts"),
        patch("ai_cli.sync._push_to_remote", side_effect=lambda *args, **kwargs: push_called.append(True)),
    ):
        result = sync_pull([])

    assert result == 2
    assert not push_called
    assert "refusing to commit" in capsys.readouterr().err
    assert (
        "sync: update staging after conflict resolution"
        not in subprocess.run(
            ["git", "log", "-1", "--format=%s"], cwd=cfg.staging_dir, capture_output=True, text=True, check=True
        ).stdout
    )


def test_given_concurrent_index_mutation_when_sync_pull_commits_then_refuses_conflicted_blobs(tmp_path, capsys):
    """A competing sync used to inject marker-laden blobs into pull's final commit."""
    cfg = _make_pull_cfg(tmp_path)
    _make_git_repo(cfg.staging_dir)
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)
    staging_file = cfg.staging_dir / "myproject" / "memory" / "notes.md"
    staging_file.parent.mkdir(parents=True)
    staging_file.write_text("clean merge result\n")
    foreign_file = cfg.staging_dir / "myproject" / "subagents" / "agent.jsonl"
    push_called = []
    race_triggered = False
    real_run = subprocess.run

    def interleave_competing_sync(args, **kwargs):
        nonlocal race_triggered
        if args[:2] in (["git", "fetch"], ["git", "merge"]):
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["git", "add"] and not race_triggered:
            race_triggered = True
            markers = "<<<<<<< ours\nlocal\n=======\nremote\n>>>>>>> theirs\n"
            staging_file.write_text(markers)
            foreign_file.parent.mkdir(parents=True)
            foreign_file.write_text(markers)
            # Model the concurrent push's `git add -A`: it stages every current
            # working-tree mutation, including paths this pull never selected.
            real_run(["git", "add", "-A"], cwd=cfg.staging_dir, check=True)
        return real_run(args, **kwargs)

    with (
        patch("ai_cli.sync.load_sync_config", return_value=cfg),
        patch("ai_cli.sync.is_cc_active_locally", return_value=False),
        patch("ai_cli.sync._sync_projects_root", return_value=tmp_path / "projects"),
        patch("ai_cli.sync.init_staging_repo"),
        patch("ai_cli.sync._pre_pull_push_memories"),
        patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir),
        patch("ai_cli.sync.subprocess.run", side_effect=interleave_competing_sync),
        patch(
            "ai_cli.sync.apply_pull_files",
            return_value={
                "conflicts": [],
                "applied_count": 0,
                "staging_to_overwrite": [],
                "staging_to_commit": [staging_file],
            },
        ),
        patch("ai_cli.sync.apply_task_files", return_value=0),
        patch("ai_cli.sync.apply_history_file", return_value=0),
        patch("ai_cli.sync.translate_history_jsonl"),
        patch("ai_cli.sync.retranslate_project_jsonls"),
        patch("ai_cli.sync.purge_phantom_history_entries"),
        patch("ai_cli.sync.notify_conflicts"),
        patch("ai_cli.sync._push_to_remote", side_effect=lambda *args, **kwargs: push_called.append(True)),
    ):
        result = sync_pull([])

    assert race_triggered
    assert result == 2
    assert not push_called
    assert "refusing to commit" in capsys.readouterr().err
    assert subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=cfg.staging_dir, check=False).returncode == 0
    assert (
        "sync: update staging after conflict resolution"
        not in subprocess.run(
            ["git", "log", "-1", "--format=%s"], cwd=cfg.staging_dir, capture_output=True, text=True, check=True
        ).stdout
    )


def test_given_sync_pull_when_staging_lock_is_held_then_git_initialization_runs_inside_it(tmp_path):
    """All pull-side staging mutations must share one local repository lock."""
    cfg = _make_pull_cfg(tmp_path)
    events = []

    class RecordingLock:
        def __enter__(self):
            events.append("acquired")

        def __exit__(self, *args):
            events.append("released")

    def fail_initialization(*args):
        events.append("init")
        raise RuntimeError("stop after lock-scope check")

    with (
        patch("ai_cli.sync.load_sync_config", return_value=cfg),
        patch("ai_cli.sync._staging_repo_lock", return_value=RecordingLock()),
        patch("ai_cli.sync.init_staging_repo", side_effect=fail_initialization),
    ):
        assert sync_pull([]) == 1

    assert events == ["acquired", "init", "released"]


def test_given_sync_push_when_staging_lock_is_held_then_git_initialization_runs_inside_it(tmp_path):
    """Push must use the same lock before changing the shared staging repository."""
    cfg = _make_pull_cfg(tmp_path)
    events = []

    class RecordingLock:
        def __enter__(self):
            events.append("acquired")

        def __exit__(self, *args):
            events.append("released")

    def fail_initialization(*args):
        events.append("init")
        raise RuntimeError("stop after lock-scope check")

    with (
        patch("ai_cli.sync.load_sync_config", return_value=cfg),
        patch("ai_cli.sync._staging_repo_lock", return_value=RecordingLock()),
        patch("ai_cli.sync.init_server_bare_repo"),
        patch("ai_cli.sync.init_staging_repo", side_effect=fail_initialization),
    ):
        assert sync_push([]) == 1

    assert events == ["acquired", "init", "released"]


def test_sync_pull_when_no_staging_changes_then_no_push(tmp_path):
    """When apply_pull_files reports no staging changes, sync_pull must not call push.
    Pushing on every clean pull would add unnecessary latency."""
    cfg = _make_pull_cfg(tmp_path)
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    push_called = []

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                            with patch(
                                "ai_cli.sync.apply_pull_files",
                                return_value={
                                    "conflicts": [],
                                    "applied_count": 2,
                                    "staging_to_overwrite": [],
                                    "staging_to_commit": [],
                                },
                            ):
                                with patch("ai_cli.sync.translate_history_jsonl"):
                                    with patch("ai_cli.sync.retranslate_project_jsonls"):
                                        with patch("ai_cli.sync.purge_phantom_history_entries"):
                                            with patch(
                                                "ai_cli.sync._push_to_remote",
                                                side_effect=lambda *a, **kw: push_called.append(True),
                                            ):
                                                result = sync_pull([])

    assert result == 0
    assert not push_called, "push was called on a clean pull with no staging changes"


def test_sync_pull_when_dry_run_with_conflicts_then_no_staging_commit_or_push(tmp_path):
    """Dry-run must never write to staging or push, even when conflicts are reported."""
    cfg = _make_pull_cfg(tmp_path)
    cfg.staging_dir.mkdir(parents=True)  # a machine that has synced before and has a real conflict
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)

    push_called = []

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                with patch(
                    "ai_cli.sync.apply_pull_files",
                    return_value={
                        "conflicts": ["memory proj/notes.md — .conflict file written"],
                        "applied_count": 0,
                        "staging_to_overwrite": [],
                        "staging_to_commit": [],
                    },
                ):
                    with patch(
                        "ai_cli.sync._push_to_remote",
                        side_effect=lambda *a, **kw: push_called.append(True),
                    ):
                        result = sync_pull(["--dry-run"])

    assert result == 2
    assert not push_called, "push was called in dry-run mode"


# ---------------------------------------------------------------------------
# sync_repos
# ---------------------------------------------------------------------------


def _make_git_repo(path: Path) -> None:
    """Create a minimal real git repo at path."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], capture_output=True, check=True)
    (path / "README.md").write_text("hi")
    subprocess.run(["git", "-C", str(path), "add", "."], capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
            "--allow-empty-message",
        ],
        capture_output=True,
        check=True,
    )


def test_sync_repos_when_clean_main_tree_then_pulls(tmp_path):
    """Clean main tree triggers git pull --rebase."""
    from ai_cli.sync import sync_repos

    project = tmp_path / "myproject"
    _make_git_repo(project)

    pulled = []

    def fake_run(args, **kwargs):
        if args[:3] == ["git", "-C", str(project)] and "pull" in args:
            pulled.append(args)
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        m.stderr = ""
        return m

    with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
        sync_repos({"myproject"}, tmp_path, verbose=False)

    assert any("pull" in str(a) for a in pulled), "pull not called for clean main tree"


def test_sync_repos_when_dirty_main_tree_then_stash_pull_pop(tmp_path):
    """Dirty main tree triggers stash+pull+pop in that order."""
    from ai_cli.sync import sync_repos

    project = tmp_path / "myproject"
    _make_git_repo(project)

    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        m.stderr = ""
        # Report dirty status only for status --porcelain call
        if "status" in args and "--porcelain" in args:
            m.stdout = " M README.md"
        return m

    with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
        sync_repos({"myproject"}, tmp_path, verbose=False)

    git_args = [" ".join(str(a) for a in c) for c in calls]
    stash_idx = next((i for i, a in enumerate(git_args) if "stash push" in a), None)
    pull_idx = next((i for i, a in enumerate(git_args) if "pull --rebase" in a), None)
    pop_idx = next((i for i, a in enumerate(git_args) if "stash pop" in a), None)
    assert stash_idx is not None, "stash push not called"
    assert pull_idx is not None, "pull --rebase not called"
    assert pop_idx is not None, "stash pop not called"
    assert stash_idx < pull_idx < pop_idx, "stash+pull+pop not in order"


def test_sync_repos_when_clean_worktree_then_pulls(tmp_path):
    """Clean worktree under .worktrees/ is pulled."""
    from ai_cli.sync import sync_repos

    project = tmp_path / "myproject"
    _make_git_repo(project)
    wt = project / ".worktrees" / "session-1"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: ../../.git")  # minimal worktree marker

    pulled_paths = []

    def fake_run(args, **kwargs):
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        m.stderr = ""
        if "pull" in args and "--rebase" in args:
            pulled_paths.append(str(args[args.index("-C") + 1]) if "-C" in args else "")
        return m

    with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
        sync_repos({"myproject"}, tmp_path, verbose=False)

    assert any(str(wt) in p for p in pulled_paths), "worktree not pulled"


def test_given_a_dirty_worktree_when_syncing_repos_then_it_is_skipped_and_the_session_state_is_named(tmp_path, capsys):
    from ai_cli.sync import sync_repos

    rows = [
        ("session-2", 1, "", "no active CC session", "out"),
        ("session-3", 0, "S", "idle", "out"),
        ("session-4", 0, "R", "actively executing", "err"),
    ]
    wrong = []
    for name, has_session_rc, ps_state, expected, stream in rows:
        project = tmp_path / name / "myproject"
        _make_git_repo(project)
        wt = project / ".worktrees" / name
        wt.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: ../../.git")
        pulled = []

        def fake_run(args, wt=wt, has_session_rc=has_session_rc, ps_state=ps_state, pulled=pulled, **kwargs):
            m = MagicMock(returncode=0, stdout="", stderr="")
            if "status" in args and "--porcelain" in args and str(wt) in args:
                m.stdout = " M file.txt"
            if "pull" in args and "--rebase" in args and str(wt) in args:
                pulled.append(True)
            if args[0] == "tmux" and "has-session" in args:
                m.returncode = has_session_rc
            if args[0] == "tmux" and "list-panes" in args:
                m.stdout = "12345\n"
            if args[0] == "pgrep":
                m.stdout = "99999\n"
            if args[0] == "ps":
                m.stdout = ps_state
            return m

        with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
            sync_repos({"myproject"}, tmp_path / name, verbose=False)
        captured = capsys.readouterr()
        if pulled or expected not in getattr(captured, stream):
            wrong.append((name, pulled, getattr(captured, stream)))
    assert wrong == []


def test_given_a_missing_or_non_git_project_when_syncing_repos_then_it_is_skipped_silently(tmp_path, capsys):
    from ai_cli.sync import sync_repos

    (tmp_path / "notarepo").mkdir()

    def fake_run(args, **kwargs):
        return MagicMock(returncode=1 if "rev-parse" in args else 0, stdout="", stderr="")

    with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
        sync_repos({"ghost-project", "notarepo"}, tmp_path, verbose=False)

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


def test_sync_repos_when_worktree_bare_name_then_maps_to_base_project(tmp_path):
    """Bare name with --worktrees- suffix is mapped to the base project name."""
    from ai_cli.sync import sync_repos

    project = tmp_path / "myproject"
    _make_git_repo(project)

    pulled = []

    def fake_run(args, **kwargs):
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        m.stderr = ""
        if "pull" in args and "--rebase" in args:
            pulled.append(args)
        return m

    with patch("ai_cli.sync.subprocess.run", side_effect=fake_run):
        sync_repos({"myproject--worktrees-session-1"}, tmp_path, verbose=False)

    assert any(Path(args[2]) == project for args in pulled), "base project not pulled from worktree bare name"


def test_sync_pull_when_session_state_updated_then_never_syncs_project_repositories(tmp_path):
    """A session pull must not turn into a pull, stash, or write in a project repo."""
    cfg = _make_pull_cfg(tmp_path)
    cc_dir = tmp_path / ".claude" / "projects"
    cc_dir.mkdir(parents=True)
    cfg.staging_dir.mkdir()

    with patch("ai_cli.sync.load_sync_config", return_value=cfg):
        with patch("ai_cli.sync.is_cc_active_locally", return_value=False):
            with patch("ai_cli.sync.init_staging_repo"):
                with patch("ai_cli.sync._pre_pull_push_memories"):
                    with patch("ai_cli.sync._cc_projects_dir", return_value=cc_dir):
                        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
                            with patch(
                                "ai_cli.sync.apply_pull_files",
                                return_value={
                                    "conflicts": [],
                                    "conflict_events": [],
                                    "applied_count": 1,
                                    "staging_to_overwrite": [],
                                    "staging_to_commit": [],
                                    "updated_bare_names": {"myproject"},
                                },
                            ):
                                with patch("ai_cli.sync.translate_history_jsonl"):
                                    with patch("ai_cli.sync.retranslate_project_jsonls"):
                                        with patch("ai_cli.sync.purge_phantom_history_entries"):
                                            with patch("ai_cli.sync.sync_repos") as sync_repos_mock:
                                                assert sync_pull([]) == 0

    sync_repos_mock.assert_not_called()


def test_apply_pull_files_when_file_applied_then_updated_bare_names_populated(tmp_path):
    """apply_pull_files returns updated_bare_names containing bare names of projects with applied files."""
    from ai_cli.sync import apply_pull_files

    staging = tmp_path / "staging"
    cc_dir = tmp_path / "cc"

    project_staging = staging / "myproject"
    project_staging.mkdir(parents=True)
    (project_staging / "MEMORY.md").write_text("# Memory\n\nsome content")

    result = apply_pull_files(
        staging_dir=staging,
        cc_projects_dir=cc_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert "myproject" in result["updated_bare_names"]


def test_apply_pull_files_when_no_files_applied_then_updated_bare_names_empty(tmp_path):
    """apply_pull_files returns empty updated_bare_names when no files are written."""
    from ai_cli.sync import apply_pull_files

    staging = tmp_path / "staging"
    cc_dir = tmp_path / "cc"

    project_staging = staging / "myproject"
    project_staging.mkdir(parents=True)
    local_mem = cc_dir / (_MAC_PREFIX + "myproject") / "MEMORY.md"
    local_mem.parent.mkdir(parents=True)
    local_mem.write_text("# Memory\n\nsome content")
    (project_staging / "MEMORY.md").write_text("# Memory\n\nsome content")

    result = apply_pull_files(
        staging_dir=staging,
        cc_projects_dir=cc_dir,
        local_prefix=_MAC_PREFIX,
        memories_only=False,
        verbose=False,
        dry_run=False,
    )

    assert "myproject" not in result["updated_bare_names"]


# ---------------------------------------------------------------------------
# credential-prompt containment
#
# sync.py builds its own _GIT_ENV and passes it to every git subprocess it runs,
# several of which talk to a remote. git writes its credential prompt to /dev/tty,
# which capture_output=True does not contain, so a remote it cannot authenticate to
# hangs `ai sync` silently -- the same defect PR #164 fixed for git_repair.
# ---------------------------------------------------------------------------


def test_git_env_when_sync_runs_git_then_real_git_refuses_to_prompt(tmp_path):
    """Drives the real `git` CLI with sync's own env, because the defect IS git's
    prompting behaviour: a mocked subprocess would assert only what the mock said."""
    from ai_cli.sync import _GIT_ENV

    result = subprocess.run(
        # An empty `credential.helper` resets the helper list, so the only route
        # left to git is its own terminal prompt -- the mechanism under test, and
        # the same on every OS regardless of which helper is installed.
        ["git", "-c", "credential.helper=", "credential", "fill"],
        input="protocol=https\nhost=git.example\n\n",
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=_GIT_ENV,
        check=False,
    )

    assert result.returncode != 0
    assert "terminal prompts disabled" in result.stderr, result.stderr


def test_git_env_when_containment_added_then_ai_sync_identity_is_preserved():
    """The containment must not cost the author/committer identity: sync commits on
    a staging repo that has no user.name configured, so dropping these breaks it."""
    from ai_cli.sync import _GIT_ENV

    assert _GIT_ENV["GIT_AUTHOR_NAME"] == "ai-sync"
    assert _GIT_ENV["GIT_AUTHOR_EMAIL"] == "ai-sync@local"
    assert _GIT_ENV["GIT_COMMITTER_NAME"] == "ai-sync"
    assert _GIT_ENV["GIT_COMMITTER_EMAIL"] == "ai-sync@local"


@pytest.mark.timeout(180)
def test_push_to_remote_when_remote_demands_credentials_then_fails_without_prompting(
    tmp_path, remote_demanding_credentials
):
    """The real network path, against a real 401 remote. _PUSH_TIMEOUT is 300s, so an
    unfixed git prompting on /dev/tty stalls `ai sync` for five minutes per push; the
    cap here fails the test rather than letting the suite absorb the hang.

    180s, not 60s: the budget has to cover a real git CLI's wall clock on a loaded host,
    and the sibling test in test_workspace.py timed out at 60s in a full parallel run
    while passing in 15-48s alone on the same machine. Still well inside _PUSH_TIMEOUT,
    so a genuine prompt-driven hang is still caught here rather than absorbed."""
    from ai_cli.sync import _push_to_remote

    staging = tmp_path / "staging"
    staging.mkdir()
    _init_git_repo(staging)
    for args in (
        ["config", "credential.helper", ""],
        ["remote", "add", "origin", remote_demanding_credentials],
    ):
        subprocess.run(["git", "-C", str(staging), *args], capture_output=True, check=True)

    assert _push_to_remote(staging, verbose=False) is False


# ---------------------------------------------------------------------------
# [sync] auto_watch — the launch-path gate
# ---------------------------------------------------------------------------


def test_given_no_sync_config_when_auto_watch_is_asked_then_it_defaults_to_enabled():
    """The default has to stay on, or adding this gate would silently disable sync
    everywhere it currently works."""
    with patch("ai_cli.config.load_config", return_value={}):
        assert auto_watch_enabled() is True


def test_given_auto_watch_disabled_when_the_launch_path_runs_then_no_watcher_starts():
    """A machine that does not sync must not have a watcher started for it.

    Asserted through the PID file, not just the return code: acquiring it is the first
    side effect `sync_watch` has, so proving it was never touched proves nothing was
    started rather than started-and-stopped.
    """
    with (
        patch("ai_cli.config.load_config", return_value={"sync": {"auto_watch": False}}),
        patch("ai_cli.sync._acquire_pid_file") as acquire,
    ):
        assert sync_watch(["--auto"]) == 0

    acquire.assert_not_called()


def test_given_auto_watch_disabled_when_watch_is_run_by_hand_then_the_gate_does_not_apply():
    """Turning off an unattended background process is not removing the command.

    Without `--auto` the gate must not fire, so `ai sync watch` keeps working on a
    machine whose launches do not start it. Anti-vacuity control for the test above:
    if the gate were keyed on config alone, this would return 0 too and the case above
    would prove nothing.
    """
    with (
        patch("ai_cli.config.load_config", return_value={"sync": {"auto_watch": False}}),
        patch("ai_cli.sync._acquire_pid_file", return_value=False),
    ):
        assert sync_watch([]) == 2  # reached the real body and hit the PID-file guard


def test_given_the_session_script_when_it_starts_the_watcher_then_it_marks_the_launch_path():
    """The gate is only reachable if the launch actually passes --auto."""
    script = get_engine_script(
        "c",
        "session-1",
        "c-session-1",
        "c-session-",
        "session",
        worktree_dir="/tmp/wt",
        project_name="myproject",
    )

    assert "ai sync watch --auto" in script


def test_make_git_repo_when_called_then_writes_no_identity_to_any_config(tmp_path):
    repo = tmp_path / "repo"
    _make_git_repo(repo)

    local = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--get-regexp", r"^user\."],
        capture_output=True,
        text=True,
        check=False,
    )
    assert local.stdout == ""
