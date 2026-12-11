from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from conftest import remote_allocation_reply
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli.main import (
    _find_project_dir,
    _get_main_project_dir,
    _get_main_project_name,
    _get_project_prefix_by_name,
    _get_project_registry_path,
    _get_projects_dir,
    get_current_project_name,
    get_project_aliases,
    get_project_prefix,
    load_project_registry,
    resolve_project_prefix_by_name,
    validate_registry_completeness,
)
from ai_cli.self_update import _find_aicli_project_path
from ai_cli.session_cli import chief as cli_chief

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

# --- _find_project_dir tests ---


def test_given_projects_dirs_on_disk_when_finding_a_project_then_it_is_always_the_lowercase_join(tmp_path):
    """_find_project_dir is a pure path-join with no filesystem probing, so a Projects/ dir
    on disk changes nothing on case-sensitive and case-insensitive filesystems alike;
    exist_ok keeps the setup portable where projects/ and Projects/ are one directory."""
    rows = [
        ("lowercase", ["projects/myapp"], "myapp"),
        ("uppercase only", ["Projects/myapp"], "myapp"),
        ("both", ["projects/myapp", "Projects/myapp"], "myapp"),
        ("neither", [], "nonexistent"),
    ]
    wrong = []
    for label, dirs, name in rows:
        home = tmp_path / label
        for d in dirs:
            (home / d).mkdir(parents=True, exist_ok=True)
        got = _find_project_dir(name, _home=home)
        if got != home / "projects" / name:
            wrong.append((label, got))
    assert wrong == []
    with patch("ai_cli.config._get_projects_dir", return_value=Path("/srv/projects")):
        assert _find_project_dir("foo") == Path("/srv/projects/foo")


# --- get_current_project_name tests ---


def test_given_a_cwd_when_naming_the_current_project_then_a_worktree_maps_to_its_project():
    rows = [
        ("/home/user/projects/myapp", "myapp"),
        ("/home/user/projects/myproject/.worktrees/session-2", "myproject"),
        ("/home/user/projects/myapp/.worktrees/feature-1", "myapp"),
    ]
    wrong = []
    for cwd, expected in rows:
        with patch("pathlib.Path.cwd", return_value=Path(cwd)):
            got = get_current_project_name()
        if got != expected:
            wrong.append((cwd, got))
    assert wrong == []


# --- Project helpers ---


class TestProjectHelpers:
    def test_given_projects_dir_config_or_a_broken_config_when_read_then_custom_or_default(self):
        with patch("ai_cli.config.load_config", return_value={"project": {"projects_dir": "/tmp/custom"}}):
            assert _get_projects_dir() == Path("/tmp/custom")
        with patch("ai_cli.config.load_config", side_effect=RuntimeError("broken")):
            assert _get_projects_dir() == Path.home() / "projects"

    def test_given_main_project_name_or_none_when_resolving_its_dir_then_path_or_none(self):
        with patch("ai_cli.config._get_main_project_name", return_value="myproject"):
            with patch("ai_cli.config._find_project_dir", return_value=Path("/home/u/projects/myproject")):
                assert _get_main_project_dir() == Path("/home/u/projects/myproject")
        with patch("ai_cli.config._get_main_project_name", return_value=None):
            assert _get_main_project_dir() is None
        with patch("ai_cli.config.load_config", side_effect=RuntimeError("broken")):
            assert _get_main_project_name() is None

    def test_given_main_project_dir_or_none_when_locating_the_registry_then_its_name_toml_or_none(self, tmp_path):
        # Registry file is named {project_name}.toml, not a fixed "registry.toml"
        toml_file = tmp_path / "myproject.toml"
        toml_file.write_text("[projects]\n")
        with patch("ai_cli.config._get_main_project_dir", return_value=tmp_path):
            with patch("ai_cli.config._get_main_project_name", return_value="myproject"):
                assert _get_project_registry_path() == toml_file
        with patch("ai_cli.config._get_main_project_dir", return_value=None):
            assert _get_project_registry_path() is None

    def test_given_registry_and_overrides_when_resolving_a_prefix_by_name_then_each_maps_as_tabled(self, tmp_path):
        """An override wins over the registry and is used verbatim (never truncated);
        anything unresolvable, including an unreadable registry, names the remedy."""
        rows = {
            "registry hit": ('[[projects]]\nname = "myapp"\ntask_prefix = "MA"\n', {}, "myapp", "MA"),
            "no registry": (None, {}, "myproject", ValueError),
            "override": (None, {"project_prefixes": {"myapp-long-name": "mln"}}, "myapp-long-name", "mln"),
            "override beats registry": (
                '[[projects]]\nname = "myapp-long-name"\ntask_prefix = "WRONG"\n',
                {"project_prefixes": {"myapp-long-name": "mln"}},
                "myapp-long-name",
                "mln",
            ),
            "long override kept": (None, {"project_prefixes": {"myservice": "msvc"}}, "myservice", "msvc"),
            "not in override map": (None, {"project_prefixes": {"other": "oth"}}, "myproject-two", ValueError),
            "unreadable registry": ("not valid toml {{{", {}, "myproject", ValueError),
        }
        wrong = {}
        for label, (body, config, name, expected) in rows.items():
            registry = None
            if body is not None:
                registry = tmp_path / f"{len(wrong)}-{label}.toml"
                registry.write_text(body)
            with (
                patch("ai_cli.config._get_project_registry_path", return_value=registry),
                patch("ai_cli.config.load_config", return_value=config),
            ):
                try:
                    got = _get_project_prefix_by_name(name)
                except ValueError as exc:
                    got = ValueError if "ai register" in str(exc) else exc
            if got != expected:
                wrong[label] = got
        assert wrong == {}

    def test_given_legacy_and_fleet_registries_when_building_aliases_then_each_maps_as_tabled(self, tmp_path):
        """Both sources contribute (the fleet one is the populated one; the legacy one must
        not be dropped); a prefix equal to the name is no alias; an unreadable registry
        yields no aliases. Both paths are always patched: get_fleet_registry_path discovers
        a registry from the projects directory, so leaving it unpatched reads live state."""
        rows = {
            "legacy, two projects": (
                '[[projects]]\nname = "myproject"\ntask_prefix = "MP"\n\n'
                '[[projects]]\nname = "example-app"\ntask_prefix = "AD"\n',
                None,
                {"mp": "myproject", "ad": "example-app"},
            ),
            "no registry": (None, None, {}),
            "fleet prefix": (None, '[[projects]]\nname = "myproject"\ntask_prefix = "mp"\n', {"mp": "myproject"}),
            "legacy only": ('[[projects]]\nname = "webapp"\ntask_prefix = "WA"\n', None, {"wa": "webapp"}),
            "prefix equals name": (None, '[[projects]]\nname = "app"\ntask_prefix = "app"\n', {}),
            "unreadable legacy": ("not valid toml {{{", None, {}),
        }
        wrong = {}
        for i, (label, (legacy_body, fleet_body, expected)) in enumerate(rows.items()):
            legacy = fleet = None
            if legacy_body is not None:
                legacy = tmp_path / f"legacy-{i}.toml"
                legacy.write_text(legacy_body)
            if fleet_body is not None:
                fleet = self._write_fleet_registry(tmp_path / f"fleet-{i}", fleet_body)
            with (
                patch("ai_cli.config._get_project_registry_path", return_value=legacy),
                patch("ai_cli.config.get_fleet_registry_path", return_value=fleet),
                patch("ai_cli.config._registry_cache", None),
            ):
                got = get_project_aliases()
            if got != expected:
                wrong[label] = got
        assert wrong == {}

    def _write_fleet_registry(self, tmp_path, body: str) -> Path:
        tmp_path.mkdir(parents=True, exist_ok=True)
        path = tmp_path / "fleet-projects.toml"
        path.write_text(body)
        return path

    def test_get_project_aliases_when_prefix_used_then_resolves_same_prefix_as_full_name(self, tmp_path):
        # The user-visible behaviour. `ai c -p mp` must land on the same
        # project as `ai c -p myproject`, so assert the pair the call sites actually compose:
        # alias lookup, then prefix resolution.
        fleet = self._write_fleet_registry(tmp_path, '[[projects]]\nname = "myproject"\ntask_prefix = "mp"\n')
        with (
            patch("ai_cli.config._get_project_registry_path", return_value=None),
            patch("ai_cli.config.get_fleet_registry_path", return_value=fleet),
        ):
            aliases = get_project_aliases()
            by_prefix = resolve_project_prefix_by_name(aliases.get("mp", "mp"))
            by_name = resolve_project_prefix_by_name(aliases.get("myproject", "myproject"))
        assert by_prefix == "mp"
        assert by_name == "mp"

    def test_given_conflicting_registries_when_aliases_resolve_then_both_projects_are_reported(self, tmp_path):
        fleet = self._write_fleet_registry(tmp_path, '[[projects]]\nname = "myproject"\ntask_prefix = "mp"\n')
        legacy = tmp_path / "legacy.toml"
        legacy.write_text('[[projects]]\nname = "other-project"\ntask_prefix = "MP"\n')
        # Both projects are checked out here, so the clash is a real one for this host.
        projects_dir = tmp_path / "projects"
        for name in ("myproject", "other-project"):
            (projects_dir / name).mkdir(parents=True)
        with (
            patch("ai_cli.config._get_project_registry_path", return_value=legacy),
            patch("ai_cli.config.get_fleet_registry_path", return_value=fleet),
            patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
        ):
            with pytest.raises(ValueError, match=r"myproject.*other-project|other-project.*myproject") as error:
                get_project_aliases()
        assert "unique" in str(error.value)


# --- _find_aicli_project_path ---


class TestFindAicliProjectPath:
    def test_when_config_has_project_path_then_returns_it(self, tmp_path):
        result = _find_aicli_project_path({"deploy": {"project_path": str(tmp_path)}})
        assert result == tmp_path

    def test_when_no_config_then_detects_via_package_file(self, tmp_path):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('name = "ai-cli-utils"\nversion = "0.1.0"\n')
        fake_origin = str(tmp_path / "ai_cli" / "main.py")
        import importlib.util as _ilu

        mock_spec = MagicMock()
        mock_spec.origin = fake_origin
        with patch.object(_ilu, "find_spec", return_value=mock_spec):
            result = _find_aicli_project_path({})
        assert result == tmp_path

    def test_given_no_package_spec_when_finding_the_project_then_only_a_cwd_naming_the_package_matches(self, tmp_path):
        import importlib.util as _ilu

        ours = tmp_path / "ours"
        ours.mkdir()
        (ours / "pyproject.toml").write_text('name = "ai-cli-utils"\nversion = "0.1.0"\n')
        other = tmp_path / "other"
        other.mkdir()
        (other / "pyproject.toml").write_text(
            'name = "other-project"\nversion = "0.1.0"\ndependencies = ["ai-cli-utils"]\n'
        )
        rows = [(ours, ours), (other, None), (Path("/nonexistent/path"), None)]
        wrong = []
        for cwd, expected in rows:
            with (
                patch.object(_ilu, "find_spec", return_value=None),
                patch("ai_cli.main.Path.cwd", return_value=cwd),
            ):
                got = _find_aicli_project_path({})
            if got != expected:
                wrong.append((cwd, got))
        assert wrong == []


# --- load_project_registry ---


class TestLoadProjectRegistry:
    def test_load_project_registry_when_valid_then_returns_projects_and_caches_them(self, tmp_path):
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        with patch("ai_cli.config._get_project_registry_path", return_value=registry):
            r1 = load_project_registry(_force=True)
            r2 = load_project_registry()
        assert [p["name"] for p in r1] == ["app"]
        assert r1 is r2

    def test_given_no_registry_or_an_unparseable_one_when_loading_then_returns_empty(self, tmp_path):
        with patch("ai_cli.config._get_project_registry_path", return_value=None):
            assert load_project_registry(_force=True) == []
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b"not valid toml {{{{")
        with patch("ai_cli.config._get_project_registry_path", return_value=registry):
            assert load_project_registry(_force=True) == []

    def test_given_an_invalid_registry_entry_when_loading_then_exits_1(self, tmp_path):
        rows = {
            "missing name": b'[[projects]]\ntask_prefix = "APP"\n',
            "missing task_prefix": b'[[projects]]\nname = "app"\n',
            "duplicate name": b'[[projects]]\nname = "app"\ntask_prefix = "A1"\n[[projects]]\nname = "app"\ntask_prefix = "A2"\n',
            "duplicate prefix": (
                b'[[projects]]\nname = "app1"\ntask_prefix = "AP"\n[[projects]]\nname = "app2"\ntask_prefix = "AP"\n'
            ),
        }
        wrong = {}
        for i, (label, body) in enumerate(rows.items()):
            registry = tmp_path / f"registry-{i}.toml"
            registry.write_bytes(body)
            with patch("ai_cli.config._get_project_registry_path", return_value=registry):
                try:
                    load_project_registry(_force=True)
                except SystemExit as exc:
                    if exc.code != 1:
                        wrong[label] = exc.code
                else:
                    wrong[label] = "loaded"
        assert wrong == {}


# --- validate_registry_completeness ---


class TestValidateRegistryCompleteness:
    def test_given_nothing_unregistered_when_validating_then_returns_true(self, tmp_path):
        """No registry, every project registered, only hidden extras, or no projects dir."""
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        registered = tmp_path / "registered"
        (registered / "app").mkdir(parents=True)
        hidden = tmp_path / "hidden"
        (hidden / "app").mkdir(parents=True)
        (hidden / ".hidden").mkdir()
        rows = {
            "no registry": (None, registered),
            "all registered": (registry, registered),
            "hidden dir": (registry, hidden),
            "no projects dir": (registry, tmp_path / "nonexistent"),
        }
        wrong = []
        for label, (path, projects_dir) in rows.items():
            with (
                patch("ai_cli.config._get_project_registry_path", return_value=path),
                patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
            ):
                if validate_registry_completeness(interactive=False) is not True:
                    wrong.append(label)
        assert wrong == []

    def test_validate_when_unregistered_noninteractive_then_returns_false(self, tmp_path, monkeypatch):
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        projects_dir = tmp_path / "projects"
        (projects_dir / "app").mkdir(parents=True)
        (projects_dir / "newapp").mkdir(parents=True)
        monkeypatch.chdir(projects_dir / "newapp")
        with (
            patch("ai_cli.config._get_project_registry_path", return_value=registry),
            patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
        ):
            assert validate_registry_completeness(interactive=False) is False

    def test_validate_when_user_registers_then_returns_true(self, tmp_path, monkeypatch):
        import tomllib

        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        home = tmp_path / "home"
        projects_dir = home / "projects"
        (projects_dir / "app").mkdir(parents=True)
        (projects_dir / "newapp").mkdir(parents=True)
        monkeypatch.chdir(projects_dir / "newapp")
        monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
        with (
            patch("ai_cli.config._get_project_registry_path", return_value=registry),
            patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
            patch("builtins.input", return_value="y"),
        ):
            assert validate_registry_completeness(interactive=True) is True
        with registry.open("rb") as handle:
            new_project = tomllib.load(handle)["projects"][1]
        assert new_project["name"] == "newapp"
        assert new_project["path"] == "~/projects/newapp"

    def test_given_the_user_declines_or_closes_input_when_validating_then_returns_false(self, tmp_path, monkeypatch):
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        projects_dir = tmp_path / "projects"
        (projects_dir / "app").mkdir(parents=True)
        (projects_dir / "newapp").mkdir(parents=True)
        monkeypatch.chdir(projects_dir / "newapp")
        wrong = []
        for answer in ({"return_value": "n"}, {"side_effect": EOFError}):
            with (
                patch("ai_cli.config._get_project_registry_path", return_value=registry),
                patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
                patch("builtins.input", **answer),
            ):
                if validate_registry_completeness(interactive=True) is not False:
                    wrong.append(answer)
        assert wrong == []

    def test_validate_when_interrupted_then_preserves_registry_and_propagates_interrupt(self, tmp_path, monkeypatch):
        registry = tmp_path / "registry.toml"
        original = b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n'
        registry.write_bytes(original)
        projects_dir = tmp_path / "projects"
        (projects_dir / "app").mkdir(parents=True)
        (projects_dir / "newapp").mkdir(parents=True)
        monkeypatch.chdir(projects_dir / "newapp")
        (projects_dir / "anotherapp").mkdir(parents=True)
        with (
            patch("ai_cli.config._get_project_registry_path", return_value=registry),
            patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
            patch("builtins.input", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            validate_registry_completeness(interactive=True)
        assert registry.read_bytes() == original

    def test_validate_when_custom_prefix_then_uses_it(self, tmp_path, monkeypatch):
        registry = tmp_path / "registry.toml"
        registry.write_bytes(b'[[projects]]\nname = "app"\ntask_prefix = "APP"\n')
        projects_dir = tmp_path / "projects"
        (projects_dir / "app").mkdir(parents=True)
        (projects_dir / "newapp").mkdir(parents=True)
        monkeypatch.chdir(projects_dir / "newapp")
        with (
            patch("ai_cli.config._get_project_registry_path", return_value=registry),
            patch("ai_cli.config._get_projects_dir", return_value=projects_dir),
            patch("builtins.input", return_value="CUSTOM"),
        ):
            assert validate_registry_completeness(interactive=True) is True
        content = registry.read_text()
        assert "CUSTOM" in content


# --- get_project_prefix — project found in registry ---


# --- Project path separator validation ---


class TestProjectPathSeparatorValidation:
    """Tests for --project path separator guard."""

    def test_when_project_contains_slash_then_exits_1(self, capsys):
        with patch("sys.argv", ["ai", "c", "1", "-R", "--project", "../evil"]):
            with patch("ai_cli.config.load_config", return_value={"remote": {"host": "h", "user": "u"}}):
                with patch("ai_cli.config.get_project_aliases", return_value={}):
                    with patch("ai_cli.config.get_current_project_name", return_value=""):
                        from ai_cli.main import cli

                        with pytest.raises(SystemExit) as exc:
                            cli()
        assert exc.value.code == 1
        assert "path separator" in capsys.readouterr().err

    def test_when_project_has_no_separator_then_proceeds(self, capsys):
        async def fake_transport_loop(*args, **kwargs):
            pass

        def remote_ssh(command, *_args, **_kwargs):
            allocation = remote_allocation_reply(command)
            return allocation if allocation is not None else MagicMock(returncode=1, stdout="", stderr="")

        with (
            patch("sys.argv", ["ai", "c", "1", "-R", "--project", "myproject"]),
            patch("ai_cli.main.subprocess.run", side_effect=remote_ssh),
        ):
            with patch("ai_cli.config.load_config", return_value={"remote": {"host": "h", "user": "u"}}):
                with patch("ai_cli.config.get_project_aliases", return_value={}):
                    with patch("ai_cli.config.get_current_project_name", return_value=""):
                        with patch("ai_cli.config.resolve_project_prefix_by_name", return_value="my"):
                            with patch("ai_cli.transport._run_transport_loop", side_effect=fake_transport_loop):
                                with patch("ai_cli.transport._ensure_vpn_watcher"):
                                    with patch("ai_cli.transport._maybe_stop_vpn_watcher"):
                                        from ai_cli.main import cli

                                        with pytest.raises(SystemExit) as exc:
                                            cli()
        assert exc.value.code == 0


# --- Coverage gap tests: project registry / alias error branches ---


class TestProjectRegistryExceptionBranches:
    def test_get_project_prefix_when_repo_unregistered_then_raises_registration_remedy(self, tmp_path, monkeypatch):
        """An unregistered repository must name the remedy, never invent a prefix.

        This replaces a test that corrupted the *legacy* name-keyed
        registry TOML and expected that to break prefix resolution. Since the registry move
        made the config-backed ``[project_registry]`` the single source of truth,
        that file no longer participates: ``resolve_project_prefix`` consults the
        config table and then ``pyproject.toml``, so the old test asserted a
        dependency the code deliberately no longer has.

        The contract asserted here is the one that move actually promises and is
        the reason the original test existed -- an unresolvable prefix fails loudly
        with an actionable remedy rather than silently degrading to a truncated,
        default, or empty prefix. ``tmp_path`` is registered nowhere and carries no
        ``pyproject.toml``, so resolution genuinely has no answer.
        """
        monkeypatch.chdir(tmp_path)
        with patch("ai_cli.config.load_config", return_value={}):
            with pytest.raises(ValueError, match="ai register") as exc:
                get_project_prefix()

        # The remedy must be actionable: it names the flags, not just the tool.
        message = str(exc.value)
        assert "-x PREFIX" in message
        # And it must not have quietly produced a prefix from the directory name.
        assert tmp_path.name[:3] not in message.replace(str(tmp_path), "")

    def test_get_project_prefix_when_registry_table_is_corrupt_then_raises_remedy(self, tmp_path, monkeypatch):
        """A corrupt ``[project_registry]`` must raise, never yield a wrong prefix.

        The failure mode that matters: if a malformed registry
        silently degraded to a default, display ids could be minted against the
        wrong project. Each case below is a distinct way the table can be wrong.
        """
        monkeypatch.chdir(tmp_path)
        corrupt_tables = [
            "not-a-table",
            {str(tmp_path): "not-an-entry"},
            {str(tmp_path): {"prefix": ""}},
            {str(tmp_path): {"type": "tool"}},
        ]
        for table in corrupt_tables:
            with patch("ai_cli.config.load_config", return_value={"project_registry": table}):
                with pytest.raises(ValueError, match="ai register"):
                    get_project_prefix()

    def test_get_project_prefix_when_registered_then_returns_that_prefix(self, tmp_path, monkeypatch):
        """Positive control: the same call really can succeed.

        Without this, the two tests above would pass equally well against a
        function that raised unconditionally.
        """
        monkeypatch.chdir(tmp_path)
        table = {str(tmp_path): {"prefix": "MYPROJECT", "type": "tool"}}
        with patch("ai_cli.config.load_config", return_value={"project_registry": table}):
            assert get_project_prefix() == "MYPROJECT"


class TestCaseInsensitiveProjectAliasLookup:
    def test_given_mixed_case_aliases_when_resolved_then_match_lowercase_and_unknowns_keep_their_casing(self):
        """AC-1, AC-2, AC-3: any casing of a registered alias resolves; an unknown name keeps
        the operator's original casing for diagnostics."""
        from ai_cli.config import resolve_project_alias

        rows = [("mp", "myproject"), ("MP", "myproject"), ("Mp", "myproject"), ("mP", "myproject")]
        rows.append(("NoSuchProj", "NoSuchProj"))
        with patch("ai_cli.config.get_project_aliases", return_value={"mp": "myproject"}):
            wrong = [
                (raw, resolve_project_alias(raw)) for raw, expected in rows if resolve_project_alias(raw) != expected
            ]
        assert wrong == []

    def test_given_uppercase_alias_when_local_launch_runs_with_dash_p_then_enters_project_dir(
        self, tmp_path, monkeypatch
    ):
        """AC-1 + AC-3: local _do_session_launch with -p MP resolves mp and chdirs into myproject."""
        from ai_cli.session_launch.launch import _do_session_launch

        projects_dir = tmp_path / "projects"
        target_repo = projects_dir / "myproject"
        target_repo.mkdir(parents=True)
        monkeypatch.chdir(tmp_path)

        with (
            patch("ai_cli.config.get_project_aliases", return_value={"mp": "myproject"}),
            patch("ai_cli.config.resolve_project_prefix_by_name", return_value="MP"),
            patch("ai_cli.config._find_project_dir", side_effect=lambda name: projects_dir / name),
            patch("ai_cli.main._direnv_setup.ensure_direnv", return_value=MagicMock(installed=True, detail="")),
            patch("ai_cli.session._resolve_is_remote", return_value=False),
            patch("ai_cli.session_launch.identity._resolve_session_identity", return_value=("c-mp-1", "mp-1")),
            patch("ai_cli.session.detect_repo_root", return_value=None),
        ):
            _do_session_launch(
                engine="c",
                name="1",
                resume=False,
                once=False,
                bare=True,
                notify=False,
                sandbox=False,
                no_worktree=True,
                remote=False,
                project="MP",
                is_remote=False,
                project_prefix_override="",
                extra_args=[],
                dry_run=True,
                config={"worktree": {"enabled": False}},
            )

        assert Path.cwd().resolve() == target_repo.resolve()

    def test_given_unknown_mixed_case_dash_p_when_local_launch_refuses_then_error_echoes_raw_input(
        self, tmp_path, capsys
    ):
        """AC-2: unknown -p NoSuchProj echoes 'NoSuchProj' verbatim rather than lowercasing input."""
        from ai_cli.session_launch.launch import _do_session_launch

        with (
            patch("ai_cli.config.get_project_aliases", return_value={"mp": "myproject"}),
            patch("ai_cli.config._find_project_dir", side_effect=lambda name: tmp_path / name),
            patch("ai_cli.config.load_config", return_value={"project_registry": {}}),
            patch("ai_cli.main._direnv_setup.ensure_direnv", return_value=MagicMock(installed=True, detail="")),
            patch("ai_cli.session._resolve_is_remote", return_value=False),
        ):
            with pytest.raises(SystemExit) as exc:
                _do_session_launch(
                    engine="c",
                    name="1",
                    resume=False,
                    once=False,
                    bare=True,
                    notify=False,
                    sandbox=False,
                    no_worktree=True,
                    remote=False,
                    project="NoSuchProj",
                    is_remote=False,
                    project_prefix_override="",
                    extra_args=[],
                    dry_run=True,
                    config={"worktree": {"enabled": False}},
                )

        assert exc.value.code == 1
        assert "NoSuchProj" in capsys.readouterr().err

    def test_given_mixed_case_alias_when_checking_chief_and_session_registry_then_resolves(self):
        """Chief project matching and session_registry remote lookup honor case-insensitive aliases."""
        from ai_cli import config as config_mod
        from ai_cli import session_registry

        registered_prefixes = {"myproject": "MP", "myhub": "HUB"}

        def fake_prefix(name: str) -> str:
            if name not in registered_prefixes:
                raise config_mod.ProjectPrefixError(f"No task prefix is registered for project {name!r}.")
            return registered_prefixes[name]

        with (
            patch("ai_cli.config.get_project_aliases", return_value={"hub": "myhub", "mp": "myproject"}),
            patch("ai_cli.config.resolve_project_prefix_by_name", side_effect=fake_prefix),
        ):
            assert cli_chief._names_chief_project("HUB", "myhub") is True
            assert cli_chief._names_chief_project("Hub", "myhub") is True
            session_name, reason = session_registry._remote_session("Mp", "1")
            assert session_name == "c-r-mp-1"
            assert reason == ""
