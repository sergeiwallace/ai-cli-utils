"""Tiered prefix resolution.

Two prefix registries existed and did not know about each other: the
repository-root keyed ``[project_registry]`` table in the user's ``config.toml``,
which is what resolution read, and the ``[[projects]]`` registry named by
``[project] main_project``, which held the answers. A repository listed only in
the second one failed to resolve with "No task prefix is registered", while the
first accumulated one key per agent worktree as a side effect of being written on
every successful resolution.

These tests pin the resolution chain that replaced it: a persistent registry
first, the main-project registry, the config table, the repository's own
``[tool.ai-cli]`` metadata, then an interactive prompt that persists what it is
told. Every case is written against the public resolution functions rather than
the tier helpers, so a re-shuffle of the internals cannot pass a test that
resolution actually broke.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli.config import (
    FLEET_REGISTRY_MARKER,
    ProjectPrefixError,
    _append_projects_entry,
    get_fleet_registry_path,
    get_project_aliases,
    register_project,
    registered_project_names,
    resolve_project_prefix,
    resolve_project_prefix_by_name,
    validate_remote_project,
)

_PROJECTS = ("myproject", "myapp", "mytool", "myservice", "mylib", "myworkspace", "mygraph")


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """A projects directory with a config repository holding the persistent registry.

    Mirrors the real shape: sibling repositories under one projects directory, one
    of which carries ``config/fleet-projects.toml``. The XDG config home is
    redirected too, so nothing here can read or write the developer's real config.
    """
    projects_dir = tmp_path / "projects"
    for name in _PROJECTS:
        (projects_dir / name).mkdir(parents=True)
    config_repo = projects_dir / "myconfig"
    registry = config_repo / FLEET_REGISTRY_MARKER
    registry.parent.mkdir(parents=True)

    xdg = tmp_path / "xdg"
    xdg.mkdir()

    def _load_redirected_config():
        """Read the redirected config for real, so a persisted write is visible.

        Returning a fixed dict instead would make every round-trip assertion
        vacuous: the tier could write anywhere at all and the read-back would
        still report the stub.
        """
        import tomllib

        config_file = xdg / "config.toml"
        if not config_file.is_file():
            return {}
        with config_file.open("rb") as handle:
            return tomllib.load(handle)

    monkeypatch.setattr("ai_cli.config.get_xdg_config_home", lambda: xdg)
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: projects_dir)
    monkeypatch.setattr("ai_cli.config.load_config", _load_redirected_config)
    monkeypatch.setattr("ai_cli.config._get_project_registry_path", lambda: None)
    return projects_dir, registry


def _write_projects_registry(path: Path, entries: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            f'[[projects]]\nname = "{name}"\ntask_prefix = "{prefix}"\ntype = "tool"\nactive = true\n\n'
            for name, prefix in entries.items()
        ),
        encoding="utf-8",
    )


@pytest.fixture
def alias_registries(fleet, monkeypatch):
    projects_dir, registry = fleet
    monkeypatch.setattr("ai_cli.config._warned_stale_project_aliases", set(), raising=False)
    _write_projects_registry(registry, {"myworkspace": "ws", "myapp": "ap"})
    local = projects_dir / "myconfig" / "local.toml"
    monkeypatch.setattr("ai_cli.config._get_project_registry_path", lambda: local)
    return registry, local


@pytest.mark.parametrize("local_name", ["myworkspace", "MYWORKSPACE"])
@pytest.mark.parametrize("include_owner", [False, True])
def test_given_stale_local_alias_when_selecting_projects_then_fleet_wins_and_warns_once(
    alias_registries, capsys, local_name, include_owner
):
    registry, local = alias_registries
    entries = {local_name: "AP"}
    if include_owner:
        entries["myapp"] = "ap"
    _write_projects_registry(local, entries)
    before = local.read_text(encoding="utf-8")

    assert registered_project_names() == {"ws": "myworkspace", "ap": "myapp"}
    aliases = get_project_aliases()
    for alias, name in (("ap", "myapp"), ("ws", "myworkspace")):
        assert aliases[alias] == name
        assert resolve_project_prefix_by_name(aliases[alias]) == alias

    warning = capsys.readouterr().err
    assert warning.count("Warning:") == 1
    assert local_name in warning and "AP" in warning and "ws" in warning
    assert str(local) in warning and "task_prefix" in warning
    assert local.read_text(encoding="utf-8") == before
    assert 'task_prefix = "ws"' in registry.read_text(encoding="utf-8")


def test_given_stale_local_alias_when_warning_then_it_says_to_pull_before_editing(alias_registries, capsys):
    _, local = alias_registries
    _write_projects_registry(local, {"myworkspace": "AP"})

    registered_project_names()

    warning = capsys.readouterr().err
    assert "pull" in warning
    assert warning.index("pull") < warning.index("edit")


@pytest.mark.parametrize("entries", [{}, {"myworkspace": "WS"}])
def test_given_no_stale_local_alias_when_selecting_projects_then_no_warning_is_emitted(
    alias_registries, capsys, entries
):
    _, local = alias_registries
    _write_projects_registry(local, entries)

    assert registered_project_names() == {"ws": "myworkspace", "ap": "myapp"}
    assert capsys.readouterr().err == ""


def test_given_unowned_local_projects_sharing_an_alias_when_selecting_then_conflict_is_reported(
    alias_registries, monkeypatch
):
    _, local = alias_registries
    _write_projects_registry(local, {"mytool": "other"})
    monkeypatch.setattr("ai_cli.config._registry_entries", lambda: {str(local.parent / "mylib"): {"prefix": "OTHER"}})

    with pytest.raises(ProjectPrefixError, match=r"mytool.*mylib"):
        registered_project_names()


@pytest.mark.parametrize(("project", "prefix"), [("myapp", "ap"), ("ap", "ap"), ("myworkspace", "ws"), ("ws", "ws")])
def test_given_stale_local_alias_when_validating_remote_project_then_fleet_pair_is_accepted(
    alias_registries, project, prefix
):
    _, local = alias_registries
    _write_projects_registry(local, {"myworkspace": "ap"})

    validate_remote_project(project, prefix)


def test_given_stale_local_alias_when_remote_project_uses_old_prefix_then_mismatch_is_reported(alias_registries):
    _, local = alias_registries
    _write_projects_registry(local, {"myworkspace": "ap"})

    with pytest.raises(ProjectPrefixError, match=r"launcher selected.*myworkspace.*this host registers.*myapp"):
        validate_remote_project("myworkspace", "ap")


# --- AC-1 / AC-2: the persistent registry resolves, and wins ---


def test_given_a_project_under_home_when_appending_then_it_writes_a_home_relative_path(tmp_path, monkeypatch):
    import tomllib

    home = tmp_path / "home"
    root = home / "projects" / "myproject"
    root.mkdir(parents=True)
    registry = tmp_path / "registry.toml"
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))

    _append_projects_entry(registry, root, "myproj")

    with registry.open("rb") as handle:
        project = tomllib.load(handle)["projects"][0]
    assert project["path"] == "~/projects/myproject"


def test_given_a_missing_project_when_appending_then_it_fails_without_writing(tmp_path):
    registry = tmp_path / "registry.toml"

    with pytest.raises(ProjectPrefixError, match="does not resolve to an existing directory"):
        _append_projects_entry(registry, tmp_path / "missing", "MISSING")

    assert not registry.exists()


def test_given_a_repo_in_the_persistent_registry_when_resolving_then_returns_its_prefix(fleet):
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})

    assert resolve_project_prefix(projects_dir / "myproject") == "myproj"


def test_given_a_repo_in_the_persistent_registry_when_resolving_from_elsewhere_then_still_resolves(
    fleet, tmp_path, monkeypatch
):
    """AC-2: the registry is found without its own repository being the cwd."""
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})
    unrelated = tmp_path / "somewhere-else"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)

    assert resolve_project_prefix(projects_dir / "myproject") == "myproj"


def test_given_all_three_tiers_disagree_when_resolving_then_the_persistent_registry_wins(fleet, monkeypatch):
    """Precedence, asserted where the tiers give DIFFERENT answers.

    With every tier agreeing, this test would pass against any precedence order at
    all -- including one that reads only the tier the bug read.
    """
    projects_dir, registry = fleet
    repo = projects_dir / "myproject"
    _write_projects_registry(registry, {"myproject": "fleet"})
    local = projects_dir / "myconfig" / "local.toml"
    _write_projects_registry(local, {"myproject": "FROM-LOCAL"})
    monkeypatch.setattr("ai_cli.config._get_project_registry_path", lambda: local)
    monkeypatch.setattr(
        "ai_cli.config.load_config",
        lambda: {"project_registry": {str(repo): {"prefix": "FROM-XDG", "type": "tool"}}},
    )

    assert resolve_project_prefix(repo) == "fleet"


def test_given_no_persistent_registry_when_resolving_then_the_main_project_registry_answers(fleet, monkeypatch):
    projects_dir, registry = fleet
    local = projects_dir / "myconfig" / "local.toml"
    _write_projects_registry(local, {"myproject": "FROM-LOCAL"})
    monkeypatch.setattr("ai_cli.config._get_project_registry_path", lambda: local)

    assert resolve_project_prefix(projects_dir / "myproject") == "FROM-LOCAL"


def test_given_only_the_config_table_when_resolving_then_it_answers(fleet, monkeypatch):
    projects_dir, _registry = fleet
    repo = projects_dir / "myproject"
    monkeypatch.setattr(
        "ai_cli.config.load_config",
        lambda: {"project_registry": {str(repo): {"prefix": "FROM-XDG", "type": "tool"}}},
    )

    assert resolve_project_prefix(repo) == "FROM-XDG"


def test_given_an_explicitly_configured_registry_path_when_resolving_then_it_is_used(fleet, monkeypatch, tmp_path):
    """``[project] fleet_registry`` overrides discovery, including its location."""
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "found"})
    explicit = tmp_path / "elsewhere" / "registry.toml"
    _write_projects_registry(explicit, {"myproject": "named"})
    monkeypatch.setattr(
        "ai_cli.config.load_config",
        lambda: {"project": {"fleet_registry": str(explicit)}},
    )

    assert get_fleet_registry_path() == explicit
    assert resolve_project_prefix(projects_dir / "myproject") == "named"


# --- AC-6: every repository resolves from scratch, with no [project_registry] ---


def test_given_a_config_with_no_project_registry_section_when_resolving_then_every_listed_repo_resolves(fleet):
    """AC-6: a freshly provisioned machine resolves every repository out of the box.

    The ``load_config`` stub returns ``{}`` -- literally no ``[project_registry]``
    section -- so any answer here comes from the persistent registry alone.
    """
    projects_dir, registry = fleet
    expected = {name: name[:6] for name in _PROJECTS}
    _write_projects_registry(registry, expected)

    resolved = {name: resolve_project_prefix(projects_dir / name) for name in _PROJECTS}

    assert resolved == expected


def test_given_a_repo_absent_from_every_tier_when_resolving_without_a_terminal_then_it_still_fails(fleet):
    """Positive control for the AC-6 case: resolution can still come out negative.

    Without this, the from-scratch test above would pass against an implementation
    that returned a prefix for any name whatsoever.
    """
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})

    with patch("ai_cli.config._can_prompt", return_value=False):
        with pytest.raises(ProjectPrefixError, match="ai register"):
            resolve_project_prefix(projects_dir / "myapp")


# --- AC-4: worktree paths resolve to their owner and are not registered ---


@pytest.mark.parametrize("worktree_parent", [".worktrees", ".claude/worktrees"])
def test_given_a_path_inside_a_worktree_when_resolving_then_the_owning_repo_prefix_is_returned(fleet, worktree_parent):
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})
    worktree = projects_dir / "myproject" / worktree_parent / "session-1"
    worktree.mkdir(parents=True)

    assert resolve_project_prefix(worktree) == "myproj"


@pytest.mark.parametrize("worktree_parent", [".worktrees", ".claude/worktrees"])
def test_given_a_worktree_path_when_resolving_then_no_registry_entry_is_written_for_it(fleet, worktree_parent):
    """AC-4's second half: resolution must not key an entry on the worktree path.

    Writing one is what filled the real config with per-agent-worktree junk.
    """
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})
    worktree = projects_dir / "myproject" / worktree_parent / "session-1"
    worktree.mkdir(parents=True)

    resolve_project_prefix(worktree)

    registry_path = get_fleet_registry_path()
    assert registry_path is not None
    config_file = registry_path.parent.parent / "config.toml"
    assert not config_file.exists()
    assert "session-1" not in registry.read_text(encoding="utf-8")


def test_given_a_worktree_of_a_self_describing_repo_when_resolving_then_the_owner_is_registered(fleet):
    """The ``[tool.ai-cli]`` tier must key its write on the owner, not the worktree."""
    import tomllib

    from ai_cli.config import get_xdg_config_home

    projects_dir, _registry = fleet
    repo = projects_dir / "myproject"
    (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "myproj"\n', encoding="utf-8")
    worktree = repo / ".claude" / "worktrees" / "agent-1"
    worktree.mkdir(parents=True)

    assert resolve_project_prefix(worktree) == "myproj"

    with (get_xdg_config_home() / "config.toml").open("rb") as handle:
        table = tomllib.load(handle)["project_registry"]
    assert list(table) == [str(repo)]


# --- AC-5: an entry naming a directory that is not there is reported ---


def test_given_a_registry_entry_whose_repo_directory_is_absent_when_resolving_then_it_is_reported(fleet):
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"deleted-project": "gone"})

    with pytest.raises(ProjectPrefixError, match="does not exist"):
        resolve_project_prefix(projects_dir / "deleted-project")


def test_given_a_registry_entry_whose_repo_directory_is_absent_when_resolving_then_no_prefix_is_returned(fleet):
    """The report must replace the answer, not accompany it.

    A resolution that both warns and returns "gone" would satisfy a message-only
    assertion while still minting session names against a repository that is not
    on disk.
    """
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"deleted-project": "gone"})

    with pytest.raises(ProjectPrefixError) as exc:
        resolve_project_prefix(projects_dir / "deleted-project")
    assert str(projects_dir / "deleted-project") in str(exc.value)


# --- AC-3 + the interactivity trap: prompt with a terminal, fail loudly without ---


def test_given_no_registry_at_any_tier_and_a_terminal_when_resolving_then_it_prompts_and_persists(fleet):
    projects_dir, registry = fleet
    registry.unlink(missing_ok=True)
    repo = projects_dir / "myproject"

    with (
        patch("ai_cli.config._can_prompt", return_value=True),
        patch("builtins.input", return_value="myproj") as prompt,
    ):
        assert resolve_project_prefix(repo) == "myproj"

    prompt.assert_called_once()
    # Persisted, so the next resolution needs no prompt at all.
    assert resolve_project_prefix(repo) == "myproj"


def test_given_a_configured_registry_path_that_does_not_exist_when_prompted_then_the_file_is_created(
    fleet, monkeypatch, tmp_path
):
    """AC-3: create the file at the first writable tier, rather than erroring.

    A configured path names the intended location even before anything is there,
    so the persistent tier is writable and the prompt's answer lands in it.
    """
    projects_dir, registry = fleet
    registry.unlink(missing_ok=True)
    target = tmp_path / "new-config-repo" / "config" / "fleet-projects.toml"
    monkeypatch.setattr(
        "ai_cli.config.load_config",
        lambda: {"project": {"fleet_registry": str(target)}},
    )
    assert not target.exists()

    with (
        patch("ai_cli.config._can_prompt", return_value=True),
        patch("builtins.input", return_value="myproj"),
    ):
        assert resolve_project_prefix(projects_dir / "myproject") == "myproj"

    assert target.is_file()
    assert 'task_prefix = "myproj"' in target.read_text(encoding="utf-8")


def test_given_no_registry_location_is_known_when_prompted_then_the_user_config_is_created_and_used(fleet):
    """With no persistent registry configured or discoverable, the user config is the tier.

    Nothing here can invent which repository should hold a fleet-wide registry, and
    guessing one would write into a repository the user never nominated. The user's
    own config always exists or can be created, which is what lets create-and-prompt
    complete instead of dead-ending.
    """
    import tomllib

    from ai_cli.config import get_xdg_config_home

    projects_dir, registry = fleet
    registry.unlink(missing_ok=True)
    config_file = get_xdg_config_home() / "config.toml"
    assert not config_file.exists()

    with (
        patch("ai_cli.config._can_prompt", return_value=True),
        patch("builtins.input", return_value="myproj"),
    ):
        assert resolve_project_prefix(projects_dir / "myproject") == "myproj"

    assert config_file.is_file()
    with config_file.open("rb") as handle:
        assert tomllib.load(handle)["project_registry"][str(projects_dir / "myproject")]["prefix"] == "myproj"


def test_given_an_existing_persistent_registry_when_prompted_then_the_answer_lands_in_it(fleet):
    """A discoverable registry is the first writable tier, so the answer goes there."""
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myapp": "myapp"})

    with (
        patch("ai_cli.config._can_prompt", return_value=True),
        patch("builtins.input", return_value="myproj"),
    ):
        assert resolve_project_prefix(projects_dir / "myproject") == "myproj"

    text = registry.read_text(encoding="utf-8")
    assert 'task_prefix = "myproj"' in text
    # The pre-existing entry must survive: appending is not rewriting.
    assert 'task_prefix = "myapp"' in text


def test_given_no_terminal_when_resolving_an_unregistered_repo_then_it_fails_loudly_without_prompting(fleet):
    """The interactivity trap: a prompt with no TTY hangs the caller forever.

    ``ai c`` runs from git hooks, agent shells and ``ai update``. ``input`` is
    patched to raise so a regression that prompts anyway fails as a call to a
    forbidden boundary rather than blocking the suite until it times out.
    """
    projects_dir, registry = fleet
    registry.unlink(missing_ok=True)

    def _must_not_prompt(*_args, **_kwargs):
        raise AssertionError("resolution prompted with no terminal attached")

    with (
        patch("ai_cli.config._can_prompt", return_value=False),
        patch("builtins.input", _must_not_prompt),
    ):
        with pytest.raises(ProjectPrefixError, match=r"ai register -p .* -x PREFIX"):
            resolve_project_prefix(projects_dir / "myproject")


def test_given_an_empty_answer_at_the_prompt_when_resolving_then_it_fails_with_the_remedy(fleet):
    projects_dir, registry = fleet
    registry.unlink(missing_ok=True)

    with (
        patch("ai_cli.config._can_prompt", return_value=True),
        patch("builtins.input", return_value="  "),
    ):
        with pytest.raises(ProjectPrefixError, match="ai register"):
            resolve_project_prefix(projects_dir / "myproject")


def test_given_a_closed_stdin_when_asking_whether_to_prompt_then_the_answer_is_no(fleet):
    """A replaced or closed stdin is not a terminal and must not raise."""
    from ai_cli.config import _can_prompt

    class _Closed:
        def isatty(self):
            raise ValueError("I/O operation on closed file")

    with patch("sys.stdin", _Closed()):
        assert _can_prompt() is False


# --- AC-8: stale config entries are ignored rather than fatal ---


def test_given_stale_worktree_and_duplicate_keys_in_the_config_table_when_resolving_then_it_still_works(
    fleet, monkeypatch
):
    """AC-8: keys that collapse onto one root are redundant, not ambiguous.

    Reproduces the real config's shape -- two agent worktree paths, a throwaway
    probe directory, and the repository root itself, all carrying one prefix.
    """
    projects_dir, _registry = fleet
    repo = projects_dir / "myproject"
    (repo / ".git").mkdir()
    table = {
        str(repo / ".claude" / "worktrees" / "agent-aaaa"): {"prefix": "myproj", "type": "tool"},
        str(repo): {"prefix": "myproj", "type": "tool"},
        str(projects_dir / "throwaway-probe"): {"prefix": "myproj", "type": "tool"},
        str(repo / ".claude" / "worktrees" / "agent-bbbb"): {"prefix": "myproj", "type": "tool"},
    }
    monkeypatch.setattr("ai_cli.config.load_config", lambda: {"project_registry": table})

    assert resolve_project_prefix(repo) == "myproj"


def test_given_two_config_keys_for_one_root_that_disagree_when_resolving_then_it_is_reported(fleet, monkeypatch):
    """Collapsing duplicates must not swallow a real contradiction.

    Without this, the tolerance added for AC-8 would silently pick whichever
    conflicting prefix happened to be read last.
    """
    projects_dir, _registry = fleet
    repo = projects_dir / "myproject"
    (repo / ".git").mkdir()
    table = {
        str(repo): {"prefix": "ONE", "type": "tool"},
        str(repo / ".worktrees" / "session-1"): {"prefix": "TWO", "type": "tool"},
    }
    monkeypatch.setattr("ai_cli.config.load_config", lambda: {"project_registry": table})

    with pytest.raises(ProjectPrefixError, match="Ambiguous"):
        resolve_project_prefix(repo)


# --- Registry validation: a malformed persistent registry must not be guessed past ---


@pytest.mark.parametrize(
    "content",
    [
        '[[projects]]\nname = "myproject"\n',
        '[[projects]]\ntask_prefix = "myproj"\n',
        '[[projects]]\nname = "myproject"\ntask_prefix = ""\n',
        '[[projects]]\nname = "myproject"\ntask_prefix = "a"\n\n[[projects]]\nname = "myproject"\ntask_prefix = "b"\n',
        '[[projects]]\nname = "myproject"\ntask_prefix = "a"\n\n[[projects]]\nname = "myapp"\ntask_prefix = "a"\n',
        "not valid toml {{{",
    ],
)
def test_given_a_malformed_persistent_registry_when_resolving_then_it_is_reported(fleet, content):
    projects_dir, registry = fleet
    registry.write_text(content, encoding="utf-8")

    with pytest.raises(ProjectPrefixError):
        resolve_project_prefix(projects_dir / "myproject")


def test_given_two_persistent_registries_when_locating_one_then_the_ambiguity_is_reported(fleet):
    """Discovery by shape must not silently pick one of two candidates."""
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})
    _write_projects_registry(projects_dir / "myapp" / FLEET_REGISTRY_MARKER, {"myapp": "myapp"})

    with pytest.raises(ProjectPrefixError, match="Multiple persistent project registries"):
        get_fleet_registry_path()


# --- resolve_project_prefix_by_name reads the same tiers ---


def test_given_a_repo_in_the_persistent_registry_when_resolving_by_name_then_it_returns_that_prefix(fleet):
    _projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})

    assert resolve_project_prefix_by_name("myproject") == "myproj"


def test_given_a_name_absent_from_every_tier_when_resolving_by_name_without_a_terminal_then_it_fails(fleet):
    _projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})

    with patch("ai_cli.config._can_prompt", return_value=False):
        with pytest.raises(ProjectPrefixError, match="ai register"):
            resolve_project_prefix_by_name("myapp")


def test_given_only_worktree_keys_for_a_name_in_the_config_table_when_resolving_by_name_then_it_resolves(
    fleet, monkeypatch
):
    """Name lookup must not see one repository as several just because of worktrees."""
    projects_dir, _registry = fleet
    repo = projects_dir / "myproject"
    (repo / ".git").mkdir()
    table = {
        str(repo / ".worktrees" / "session-1"): {"prefix": "myproj", "type": "tool"},
        str(repo / ".claude" / "worktrees" / "agent-1"): {"prefix": "myproj", "type": "tool"},
    }
    monkeypatch.setattr("ai_cli.config.load_config", lambda: {"project_registry": table})

    assert resolve_project_prefix_by_name("myproject") == "myproj"


# --- The registered-prefix path still writes to config.toml, unchanged ---


def test_given_ai_register_when_run_for_a_repo_then_resolution_returns_that_prefix(fleet):
    """Parity: the explicit ``ai register`` path keeps working across the change."""
    projects_dir, registry = fleet
    registry.unlink(missing_ok=True)
    repo = projects_dir / "myproject"
    (repo / ".git").mkdir()

    register_project(repo, "myproj", "tool")

    assert resolve_project_prefix(repo) == "myproj"


# --- The repo alias is capped and shaped where the persistent registry sets it ---


@pytest.mark.parametrize("prefix", ["abcde", "Abc", "-abc", "abc-", "a--b", "1ab", "a_b"])
def test_given_a_registry_with_a_max_length_when_an_entry_breaks_the_cap_or_charset_then_resolution_refuses(
    fleet, prefix
):
    projects_dir, registry = fleet
    registry.write_text(f'max_length = 4\n\n[[projects]]\nname = "myproject"\ntask_prefix = "{prefix}"\n')

    with pytest.raises(ProjectPrefixError) as exc:
        resolve_project_prefix(projects_dir / "myproject")

    assert f"Repo alias {prefix!r} is invalid" in str(exc.value)
    assert "at most 4 characters" in str(exc.value)
    assert f"max_length in {registry}" in str(exc.value)


def test_given_a_registry_with_no_max_length_when_an_entry_is_seven_characters_then_the_default_six_refuses(fleet):
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "abcdefg"})

    with pytest.raises(ProjectPrefixError, match="at most 6 characters"):
        resolve_project_prefix(projects_dir / "myproject")


def test_given_a_registry_with_no_max_length_when_an_entry_is_six_characters_with_a_hyphen_then_it_resolves(fleet):
    """Parity: the longest live prefix is a hyphenated six, and it must keep resolving."""
    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "ai-cli", "myapp": "a1", "mytool": "abc"})

    assert resolve_project_prefix(projects_dir / "myproject") == "ai-cli"
    assert resolve_project_prefix(projects_dir / "myapp") == "a1"
    assert resolve_project_prefix(projects_dir / "mytool") == "abc"


def test_given_a_prefix_over_the_cap_when_ai_register_runs_then_it_refuses_with_the_same_message(fleet):
    from conftest import run_cli

    projects_dir, registry = fleet
    registry.write_text('max_length = 4\n\n[[projects]]\nname = "myapp"\ntask_prefix = "app"\n')
    repo = projects_dir / "myproject"

    code, _out, err = run_cli(["ai", "register", "-p", str(repo), "-x", "abcde"])

    assert code == 1
    assert "Repo alias 'abcde' is invalid" in err
    assert f"max_length in {registry}" in err
    assert not (projects_dir.parent / "xdg" / "config.toml").exists()


def test_given_a_prefix_over_the_cap_when_typed_at_the_prompt_then_it_refuses_and_persists_nothing(fleet):
    projects_dir, registry = fleet
    registry.write_text('max_length = 4\n\n[[projects]]\nname = "myapp"\ntask_prefix = "app"\n')
    before = registry.read_text()

    with (
        patch("ai_cli.config._can_prompt", return_value=True),
        patch("builtins.input", return_value="abcde") as prompt,
        pytest.raises(ProjectPrefixError, match="at most 4 characters"),
    ):
        resolve_project_prefix(projects_dir / "myproject")

    assert "prefer 3 or fewer, at most 4" in prompt.call_args.args[0]
    assert registry.read_text() == before


def test_given_an_uppercase_prefix_in_a_per_machine_tier_when_resolving_then_it_still_resolves(fleet, monkeypatch):
    """Parity: the per-machine tiers keep the looser task-prefix form."""
    projects_dir, registry = fleet
    registry.unlink(missing_ok=True)
    repo = projects_dir / "myproject"
    (repo / ".git").mkdir()
    monkeypatch.setattr(
        "ai_cli.config.load_config", lambda: {"project_registry": {str(repo): {"prefix": "LEGACY_PREFIX"}}}
    )

    assert resolve_project_prefix(repo) == "LEGACY_PREFIX"


def test_given_a_linked_worktree_outside_the_repo_when_resolving_then_the_owning_repo_prefix_is_returned(
    fleet, tmp_path
):
    """A probe worktree lives under the state directory, outside the repository, so
    resolution must follow git's own pointers back to the repository that owns it."""

    projects_dir, registry = fleet
    _write_projects_registry(registry, {"myproject": "myproj"})
    repo = projects_dir / "myproject"
    git = ["git", "-c", "user.name=user", "-c", "user.email=user@example.com"]
    subprocess.run([*git, "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    probe = tmp_path / "state" / "probe-worktrees" / "myproject-0a1b2c3d" / "session-1"
    subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", "-b", "probe-session-1", str(probe)], check=True)

    with patch("ai_cli.config._can_prompt", return_value=False):
        assert resolve_project_prefix(probe) == "myproj"
