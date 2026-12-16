"""Remote-origin relaunch preservation and cross-repo -R project inference."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from conftest import run_cli

from ai_cli import config, main, name_registry, session_commands, session_enrol, session_naming
from ai_cli.session_launch import launch as session_launch


def _two_repo_env(tmp_path, monkeypatch, *, cwd_outside: bool = False):
    projects = tmp_path / "projects"
    repo_a = projects / "repo-a"
    repo_b = projects / "repo-b"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    fleet = tmp_path / "fleet.toml"
    fleet.write_text(
        '[[projects]]\nname = "repo-a"\ntask_prefix = "ra"\n[[projects]]\nname = "repo-b"\ntask_prefix = "rb"\n',
        encoding="utf-8",
    )
    aliases = tmp_path / "machine-host-aliases.toml"
    aliases.write_text('[aliases]\nlocal-host = "loc"\nremote-host = "box"\n', encoding="utf-8")
    monkeypatch.delenv("AI_TMUX_SESSION", raising=False)
    monkeypatch.delenv("AI_SESSION_NAME", raising=False)
    monkeypatch.setenv("PROJECTS_DIR", str(projects))
    monkeypatch.setattr(config, "_get_projects_dir", lambda: projects)
    monkeypatch.setattr(main._session, "_get_projects_dir", lambda: projects)
    monkeypatch.setattr(config, "get_fleet_registry_path", lambda: fleet)
    monkeypatch.setattr(config, "load_project_registry", list)
    monkeypatch.setattr(config, "_registry_entries", dict)
    monkeypatch.setattr(session_naming, "alias_sources", lambda: [aliases])
    if cwd_outside:
        outside = tmp_path / "outside"
        outside.mkdir()
        monkeypatch.chdir(outside)
    else:
        monkeypatch.chdir(repo_a)
    settings = {
        "machine": {"host_id": "local-host"},
        "remote": {"host": "192.0.2.10", "user": "user", "port": 22, "transport": "ssh"},
    }
    return repo_a, repo_b, settings


def test_given_remote_origin_recipe_missing_is_remote_option_when_relaunched_then_remote_origin_marker_is_preserved(
    tmp_path, monkeypatch
):
    worktree = tmp_path / "myrepo-tst-alpha"
    worktree.mkdir()
    captured = {}

    def fake_launch(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(session_launch, "_do_session_launch", fake_launch)
    monkeypatch.setattr(session_commands.state.config, "load_config", lambda **_kwargs: {})
    monkeypatch.setattr(config, "get_xdg_state_home", lambda: tmp_path / "state")
    record = {
        "name": "cx-r-myrepo-tst-alpha",
        "boot_recipe": {
            "engine": "cx",
            "session_name": "cx-r-myrepo-tst-alpha",
            "owning_host": "test-host",
            "cwd": str(worktree),
            "project": "myrepo",
            "options": {"once": False, "bare": False, "sandbox": False, "is_remote": False},
            "extra_args": [],
            "argv": ["ai", "cx", "cx-r-myrepo-tst-alpha", "--project-prefix", "myrepo"],
        },
    }

    session_commands._launch_recipe(record, cause="remote_request")

    assert captured["name"] == "cx-r-myrepo-tst-alpha"
    assert captured["is_remote"] is True


def test_given_remote_origin_session_record_without_flag_when_enrolled_then_recipe_preserves_is_remote():
    record = {
        "name": "cx-r-myrepo-tst-alpha",
        "cwd": "/tmp/myrepo/.worktrees/myrepo-tst-alpha",
        "relaunch_argv": ["ai", "cx", "cx-r-myrepo-tst-alpha"],
    }

    recipe = session_enrol._record_recipe(record, "cx", "test-host")

    assert recipe["session_name"] == "cx-r-myrepo-tst-alpha"
    assert recipe["options"]["is_remote"] is True


def test_given_remote_origin_session_when_begin_recovers_recipe_then_is_remote_is_preserved(tmp_path, monkeypatch):
    worktree = tmp_path / "myrepo-tst-alpha"
    worktree.mkdir()
    captured = {}

    monkeypatch.setattr(session_commands, "heal_live_sessions", lambda: None)
    monkeypatch.setattr(session_commands.state.config, "load_config", lambda **_kwargs: {"machine": {"host_id": "h1"}})
    monkeypatch.setattr(
        session_commands.state,
        "begin",
        lambda name, *, recovery_recipe=None, supervisor=None, **_kw: (
            captured.update(name=name, recipe=recovery_recipe) or "gen-1"
        ),
    )
    meta = json.dumps(
        {
            "engine": "cx",
            "ai_name": "myrepo-tst-alpha",
            "session": "cx-r-myrepo-tst-alpha",
            "project_prefix": "myrepo",
            "project_name": "myrepo",
            "worktree_dir": str(worktree),
        }
    )

    code, out, err = run_cli(
        ["ai", "sessions", "_begin", "cx-r-myrepo-tst-alpha", "--launch-metadata", meta],
        config={"machine": {"host_id": "h1"}},
    )

    assert code == 0, out + err
    assert captured["recipe"]["options"]["is_remote"] is True
    assert "--is-remote" in captured["recipe"]["argv"]


@pytest.mark.parametrize("requested", ["rb-box-alpha", "cx-r-rb-box-alpha", "cx-rb-box-alpha"])
@pytest.mark.parametrize("resume", [True, False])
def test_given_qualified_other_repo_name_when_launching_remote_without_project_then_owning_repo_is_inferred(
    tmp_path, monkeypatch, requested, resume
):
    _, _, settings = _two_repo_env(tmp_path, monkeypatch)
    argv = ["ai", "cx", requested, "-R", "--dry-run"]
    if resume:
        argv.append("-r")

    with patch("shutil.which", return_value="/usr/bin/codex"):
        code, out, err = run_cli(argv, config=settings)

    assert code == 0, out + err
    assert "repo-b" in out
    assert "repo-a" not in out


def test_given_qualified_other_repo_name_and_explicit_project_when_launching_remote_then_explicit_project_wins(
    tmp_path, monkeypatch
):
    _, _, settings = _two_repo_env(tmp_path, monkeypatch)

    with patch("shutil.which", return_value="/usr/bin/codex"):
        code, out, err = run_cli(["ai", "cx", "rb-box-alpha", "-p", "repo-a", "-R", "-r", "--dry-run"], config=settings)

    assert code == 0, out + err
    assert "repo-a" in out
    assert "repo-b" not in out


def test_given_unqualified_label_with_other_alias_prefix_when_launching_remote_then_cwd_repo_is_kept(
    tmp_path, monkeypatch
):
    _, _, settings = _two_repo_env(tmp_path, monkeypatch)

    with patch("shutil.which", return_value="/usr/bin/codex"):
        code, out, err = run_cli(["ai", "cx", "rb-review", "-R", "--dry-run"], config=settings)

    assert code == 0, out + err
    assert "repo-a" in out
    assert "repo-b" not in out


def test_given_qualified_other_repo_name_outside_any_repo_when_launching_remote_resume_then_owning_repo_is_inferred(
    tmp_path, monkeypatch
):
    _, _, settings = _two_repo_env(tmp_path, monkeypatch, cwd_outside=True)

    with patch("shutil.which", return_value="/usr/bin/codex"):
        code, out, err = run_cli(["ai", "cx", "rb-box-alpha", "-R", "-r", "--dry-run"], config=settings)

    assert code == 0, out + err
    assert "repo-b" in out


def test_given_hyphenated_and_short_aliases_when_inferring_remote_project_then_longest_alias_wins(
    tmp_path, monkeypatch
):
    projects = tmp_path / "projects"
    for name in ("short-repo", "long-repo"):
        (projects / name).mkdir(parents=True)
    fleet = tmp_path / "fleet.toml"
    fleet.write_text(
        '[[projects]]\nname = "short-repo"\ntask_prefix = "my"\n[[projects]]\nname = "long-repo"\ntask_prefix = "my-cli"\n',
        encoding="utf-8",
    )
    aliases = tmp_path / "machine-host-aliases.toml"
    aliases.write_text('[aliases]\nremote-host = "box"\n', encoding="utf-8")
    monkeypatch.delenv("AI_TMUX_SESSION", raising=False)
    monkeypatch.delenv("AI_SESSION_NAME", raising=False)
    monkeypatch.setenv("PROJECTS_DIR", str(projects))
    monkeypatch.setattr(config, "_get_projects_dir", lambda: projects)
    monkeypatch.setattr(main._session, "_get_projects_dir", lambda: projects)
    monkeypatch.setattr(config, "get_fleet_registry_path", lambda: fleet)
    monkeypatch.setattr(config, "load_project_registry", list)
    monkeypatch.setattr(config, "_registry_entries", dict)
    monkeypatch.setattr(session_naming, "alias_sources", lambda: [aliases])

    assert session_launch._infer_remote_project_from_name("my-cli-box-alpha", resume=True) == "long-repo"
    assert session_launch._infer_remote_project_from_name("my-box-alpha", resume=True) == "short-repo"


def test_given_inferred_project_when_remote_allocator_resumes_stopped_worktree_then_remote_origin_session_is_returned(
    tmp_path, monkeypatch
):
    _, repo_b, _ = _two_repo_env(tmp_path, monkeypatch)
    (repo_b / ".worktrees" / "rb-box-alpha").mkdir(parents=True)
    monkeypatch.setattr(main._session, "_tmux_session_names", list)
    monkeypatch.setattr(main._session, "resolve_session", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(session_naming, "host_id", lambda: "remote-host")
    owner = {"token": "alpha", "kind": "session", "client": "codex", "machine": "remote-host", "title": "rb-box-alpha"}
    monkeypatch.setattr(name_registry, "check_reserved_client", lambda *_args, **_kwargs: owner)
    inferred = session_launch._infer_remote_project_from_name("rb-box-alpha", resume=True)
    assert inferred == "repo-b"
    prefix = config.resolve_project_prefix_by_name(inferred)

    code, out, err = run_cli(
        ["ai", "internal", "allocate-session-name", "cx", prefix, "rb-box-alpha", "--project", inferred, "--resume"],
        config={"machine": {"host_id": "remote-host"}, "naming": {"alias_convention": True}},
    )

    assert code == 0, out + err
    reply = json.loads(out)
    assert reply == {"session_id": "cx-r-rb-box-alpha", "ai_name": "rb-box-alpha"}


def test_given_a_stopped_worktree_with_no_registry_row_when_remote_allocator_resumes_it_then_the_fix_is_printed(
    tmp_path, monkeypatch
):
    _, repo_b, _ = _two_repo_env(tmp_path, monkeypatch)
    (repo_b / ".worktrees" / "rb-box-alpha").mkdir(parents=True)
    monkeypatch.setattr(main._session, "_tmux_session_names", list)
    monkeypatch.setattr(main._session, "resolve_session", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(session_naming, "host_id", lambda: "remote-host")
    prefix = config.resolve_project_prefix_by_name("repo-b")

    code, out, err = run_cli(
        ["ai", "internal", "allocate-session-name", "cx", prefix, "rb-box-alpha", "--project", "repo-b", "--resume"],
        config={"machine": {"host_id": "remote-host"}, "naming": {"alias_convention": True}},
    )

    assert code != 0, out + err
    assert "cannot establish ownership of alpha" in err
    assert "ai adopt-session SELECTOR -e cx -r REPO_ROOT -m alpha" in err
    assert "ai cx -p REPO" in err
