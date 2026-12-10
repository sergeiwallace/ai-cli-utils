"""Every client shares one registry, and a remote launch is named by the remote host (T-3.7)."""

from __future__ import annotations

import json

import pytest
from name_fleet import HOST, OTHER_HOST, REPO, STEM, build_fleet, quiet_reporter

from ai_cli import internal_dispatch, main
from ai_cli.session_launch import identity as launch_identity

CLIENTS = {"c": "claude-code", "g": "agy", "p": "pi", "cx": "codex"}


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    result = build_fleet(tmp_path, monkeypatch)
    owner = result.projects / REPO
    owner.mkdir()
    (owner / "pyproject.toml").write_text(f'[tool.ai-cli]\ntask_prefix = "{REPO}"\n')
    return result


def _launch_name(engine: str) -> str:
    reporter, _stream = quiet_reporter()
    _session_id, title = launch_identity._resolve_session_identity(
        engine,
        STEM,
        "",
        {},
        is_remote=False,
        use_tmux=True,
        legacy_prefix=REPO,
        naming=launch_identity._NamingRequest(),
        repo=REPO,
        repo_alias=REPO,
        host_alias="box",
        worktree=True,
        dry_run=False,
        reporter=reporter,
    )
    return title


def test_given_each_client_when_it_launches_then_it_reserves_through_one_registry_recording_its_client(fleet):
    titles = {engine: _launch_name(engine) for engine in CLIENTS}

    rows = fleet.rows()
    for engine, title in titles.items():
        row = rows[title.rsplit("-", 1)[-1]]
        assert row["client"] == CLIENTS[engine]
        assert row["title"] == title
    assert len(set(titles.values())) == len(CLIENTS)


def test_given_codex_and_claude_in_one_repo_when_both_launch_then_their_titles_differ(fleet):
    assert _launch_name("cx") != _launch_name("c")


def test_given_a_remote_launch_when_the_remote_host_allocates_then_it_reserves_and_owns_the_row(
    fleet, monkeypatch, capsys
):
    # This process plays the remote host.
    monkeypatch.setattr("ai_cli.session_naming.host_id", lambda: OTHER_HOST)
    monkeypatch.setattr("ai_cli.session_naming.resolve_or_prompt_host_alias", lambda **_: "two")
    monkeypatch.setattr("ai_cli.tmux_setup.config_opts_out", lambda config: False)
    monkeypatch.setattr("ai_cli.host_env.resolve_host_env", lambda _config: ("inherited", OTHER_HOST))

    with pytest.raises(SystemExit) as caught:
        internal_dispatch.handle_internal(["allocate-session-name", "c", REPO, "", "--project", REPO])

    assert caught.value.code == 0
    reply = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    token = reply["ai_name"].rsplit("-", 1)[-1]
    assert reply["ai_name"] == f"{REPO}-two-{token}"
    assert reply["session_id"] == f"c-r-{reply['ai_name']}"
    row = fleet.rows()[token]
    assert row["machine"] == OTHER_HOST != HOST
    assert row["repo"] == REPO


def test_given_naming_flags_when_forwarded_to_the_remote_allocator_then_they_read_back_unchanged():
    naming = launch_identity._NamingRequest(custom="cleo", with_name=True, session_names=True)

    read_back, project = main._naming_from_internal_args([*launch_identity._naming_cli_args(naming), "--project", REPO])

    assert read_back == naming
    assert project == REPO


@pytest.mark.parametrize(
    "naming",
    [launch_identity._NamingRequest(session_names=True), launch_identity._NamingRequest(custom="cleo")],
    ids=["session-names-flag", "custom-name"],
)
def test_given_index_names_on_the_remote_host_when_a_named_remote_launch_starts_its_reserved_title_then_no_index_is_appended(
    fleet, monkeypatch, capsys, naming
):
    # This process plays the remote host, which keeps index names by default.
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "0")
    monkeypatch.setattr("ai_cli.session_naming.host_id", lambda: OTHER_HOST)
    monkeypatch.setattr("ai_cli.session_naming.resolve_or_prompt_host_alias", lambda **_: "two")
    monkeypatch.setattr("ai_cli.tmux_setup.config_opts_out", lambda config: False)
    monkeypatch.setattr("ai_cli.host_env.resolve_host_env", lambda _config: ("inherited", OTHER_HOST))
    with pytest.raises(SystemExit) as caught:
        internal_dispatch.handle_internal(
            ["allocate-session-name", "c", REPO, "", *launch_identity._naming_cli_args(naming), "--project", REPO]
        )
    assert caught.value.code == 0
    reply = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    # The launch command the -R path runs on the remote host after allocating.
    remote_naming, _ = main._naming_from_internal_args(launch_identity._remote_launch_naming_args(naming))
    reporter, _stream = quiet_reporter()
    session_id, title = launch_identity._resolve_session_identity(
        "c",
        f"{REPO}-two",
        reply["session_id"],
        {},
        is_remote=True,
        use_tmux=True,
        legacy_prefix=REPO,
        naming=remote_naming,
        repo=REPO,
        repo_alias=REPO,
        host_alias="two",
        worktree=True,
        dry_run=False,
        reporter=reporter,
    )

    assert (session_id, title) == (reply["session_id"], reply["ai_name"])


def test_given_no_naming_choice_when_the_remote_launch_command_is_built_then_it_forwards_none():
    assert launch_identity._remote_launch_naming_args(launch_identity._NamingRequest()) == []
    assert launch_identity._remote_launch_naming_args(launch_identity._NamingRequest(session_names=False)) == []
