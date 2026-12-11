"""A task-prefix conflict only matters for projects that exist on this host.

Registries are shared across machines, so a registry can name a project that has no
checkout here. When such an absent project shares a prefix with a project that IS
here, the clash cannot mislead anything on this machine: only the present project can
be launched. Refusing every launch over it blocks the user for a conflict that is
someone else's host to resolve. These tests pin the host-presence rule: a conflict
between two present projects is still refused, a conflict with an absent project
warns once and the present project owns the prefix.

Every case reads real registry files and real directories; the registry reader is not
mocked, so the rule cannot pass while the reader disagrees.
"""

from __future__ import annotations

import tempfile
import tomllib
from pathlib import Path

import pytest
from conftest import run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import config
from ai_cli.config import FLEET_REGISTRY_MARKER, ProjectPrefixError, registered_project_names


def _write_registry(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            f'[[projects]]\nname = "{name}"\ntask_prefix = "{prefix}"\ntype = "tool"\nactive = true\n\n'
            for name, prefix in entries.items()
        ),
        encoding="utf-8",
    )


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A projects directory, a fleet registry and a separate per-machine registry."""
    projects_dir = tmp_path / "projects"
    fleet_registry = projects_dir / "myconfig" / FLEET_REGISTRY_MARKER
    local_registry = tmp_path / "local" / "local.toml"
    xdg = tmp_path / "xdg"
    xdg.mkdir()

    def _load_config():
        config_file = xdg / "config.toml"
        if not config_file.is_file():
            return {}
        with config_file.open("rb") as handle:
            return tomllib.load(handle)

    monkeypatch.setattr("ai_cli.config.get_xdg_config_home", lambda: xdg)
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: projects_dir)
    monkeypatch.setattr("ai_cli.config.load_config", _load_config)
    monkeypatch.setattr("ai_cli.config._get_project_registry_path", lambda: local_registry)
    monkeypatch.setattr("ai_cli.config._registry_cache", None)
    monkeypatch.setattr("ai_cli.config._warned_absent_alias_conflicts", set(), raising=False)
    monkeypatch.setattr("ai_cli.config._warned_unrelated_alias_conflicts", set(), raising=False)
    (projects_dir / "myconfig").mkdir(parents=True)
    return projects_dir, fleet_registry, local_registry


def _present(projects_dir, *names):
    for name in names:
        (projects_dir / name).mkdir(parents=True, exist_ok=True)


def _symlinks_supported() -> bool:
    with tempfile.TemporaryDirectory() as scratch:
        try:
            (Path(scratch) / "link").symlink_to(Path(scratch), target_is_directory=True)
        except OSError:
            return False
    return True


@pytest.fixture
def linked_projects(request):
    if not _symlinks_supported():
        pytest.skip("this host cannot create directory symlinks")
    projects_dir, fleet_registry, local_registry = request.getfixturevalue("host")
    _present(projects_dir, "myproject")
    (projects_dir / "old-project").symlink_to(projects_dir / "myproject", target_is_directory=True)
    return fleet_registry, local_registry


@pytest.mark.parametrize("layout", ["fleet-first", "local-first", "fleet-only", "local-only"])
def test_given_registered_symlink_and_target_when_listing_aliases_then_the_real_name_wins(
    linked_projects, layout, capsys
):
    fleet_registry, local_registry = linked_projects
    if layout == "fleet-first":
        _write_registry(fleet_registry, {"old-project": "mp"})
        _write_registry(local_registry, {"myproject": "mp"})
    elif layout == "local-first":
        _write_registry(fleet_registry, {"myproject": "mp"})
        _write_registry(local_registry, {"old-project": "mp"})
    else:
        registry = fleet_registry if layout == "fleet-only" else local_registry
        _write_registry(registry, {"old-project": "mp", "myproject": "mp"})

    assert config.get_project_aliases() == {"mp": "myproject"}
    assert capsys.readouterr() == ("", "")


def test_given_launcher_selects_a_symlink_when_validating_then_the_same_project_is_accepted(linked_projects, capsys):
    fleet_registry, _ = linked_projects
    _write_registry(fleet_registry, {"myproject": "mp"})

    config.validate_remote_project("old-project", "mp")

    assert capsys.readouterr() == ("", "")


def test_given_conflict_with_project_absent_here_when_listing_names_then_present_project_owns_prefix(host, capsys):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})
    _present(projects_dir, "myapp")

    names = registered_project_names()

    assert names["ws"] == "myapp"
    captured = capsys.readouterr()
    assert "myworkspace" in captured.out + captured.err


def test_given_conflict_with_absent_project_when_listing_twice_then_warns_once(host, capsys):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})
    _present(projects_dir, "myapp")

    registered_project_names()
    first = capsys.readouterr()
    config._registry_cache = None
    registered_project_names()
    second = capsys.readouterr()

    assert "myworkspace" in first.out + first.err
    assert "myworkspace" not in second.out + second.err


def test_given_conflict_between_two_present_projects_when_listing_names_then_it_is_refused(host):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})
    _present(projects_dir, "myapp", "myworkspace")

    with pytest.raises(ProjectPrefixError, match="Conflicting project aliases"):
        registered_project_names()


def test_given_conflict_where_neither_project_is_here_when_listing_names_then_it_warns_without_refusing(host, capsys):
    _projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})

    names = registered_project_names()

    assert names["ws"] in {"myworkspace", "myapp"}
    captured = capsys.readouterr()
    assert "myworkspace" in captured.out + captured.err
    assert "myapp" in captured.out + captured.err


def test_given_absent_project_conflict_when_validating_launcher_pair_then_present_project_is_accepted(host):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})
    _present(projects_dir, "myapp")

    config.validate_remote_project("myapp", "ws")


@pytest.mark.usefixtures("refuse_the_hosts_naming_registry")
@pytest.mark.parametrize(("project", "status"), [("myapp", 0), ("ap", 0), ("myworkspace", 1), ("ws", 1)])
def test_given_checked_out_projects_clash_when_planning_remote_launch_then_only_affected_projects_are_refused(
    host, project, status
):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws", "myapp": "ap"})
    _write_registry(local_registry, {"mytool": "ws"})
    _present(projects_dir, "myworkspace", "mytool", "myapp")

    code, out, err = run_cli(
        ["ai", "c", "7", "-p", project, "-R", "-D", "--dry-run"],
        config={"remote": {"host": "host-a.example.com", "transport": "ssh"}},
        env={"AI_HOST": "host-b"},
    )

    assert code == status, err
    assert (out + err).count("Conflicting project aliases for prefix 'ws'") == 1
    assert ("target host" in out) == (status == 0)
    if status == 0:
        assert "myapp" in out


def _doctor():
    from unittest.mock import patch

    with patch("ai_cli.direnv_setup.is_bypassed", return_value=True):
        return run_cli(["ai", "doctor", "--dry-run"])


def _alias_rows(stdout):
    return [line for line in stdout.splitlines() if " aliases " in line]


def test_given_two_present_projects_share_a_prefix_when_refused_then_the_message_names_both_registry_files(host):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})
    _present(projects_dir, "myapp", "myworkspace")

    with pytest.raises(ProjectPrefixError) as refused:
        registered_project_names()

    assert str(fleet_registry) in str(refused.value)
    assert str(local_registry) in str(refused.value)
    assert "The fleet registry wins" in str(refused.value)


def test_given_two_present_projects_share_a_prefix_when_doctor_runs_then_it_reports_the_conflict(host):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})
    _present(projects_dir, "myapp", "myworkspace")

    code, stdout, err = _doctor()

    assert code == 0, err
    rows = _alias_rows(stdout)
    assert len(rows) == 1, stdout
    assert "WARN" in rows[0]
    assert "'ws'" in rows[0] and "myapp" in rows[0] and "myworkspace" in rows[0]
    assert str(local_registry) in rows[0]


def test_given_a_local_prefix_disagrees_with_the_fleet_registry_when_doctor_runs_then_it_reports_the_local_file(host):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myapp": "ap"})
    _write_registry(local_registry, {"myapp": "mya"})
    _present(projects_dir, "myapp")

    _code, stdout, _err = _doctor()

    rows = _alias_rows(stdout)
    assert len(rows) == 1, stdout
    assert "WARN" in rows[0] and "'mya'" in rows[0] and "'ap'" in rows[0]
    assert str(local_registry) in rows[0]


def test_given_consistent_registries_when_doctor_runs_then_aliases_read_ok(host):
    projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myapp": "ap"})
    _write_registry(local_registry, {"mytool": "mt"})
    _present(projects_dir, "myapp", "mytool")

    _code, stdout, _err = _doctor()

    rows = _alias_rows(stdout)
    assert len(rows) == 1, stdout
    assert "OK" in rows[0] and "WARN" not in rows[0]


def test_given_a_conflict_already_warned_at_load_when_doctor_runs_then_it_is_still_reported(host, capsys):
    _projects_dir, fleet_registry, local_registry = host
    _write_registry(fleet_registry, {"myworkspace": "ws"})
    _write_registry(local_registry, {"myapp": "ws"})
    registered_project_names()
    capsys.readouterr()

    _code, stdout, _err = _doctor()

    rows = _alias_rows(stdout)
    assert len(rows) == 1 and "WARN" in rows[0], stdout
