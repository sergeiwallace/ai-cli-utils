"""Tests for platform-aware XDG path helpers, _pid_alive(), and machine profile detection."""

import os
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli.config import (
    DEFAULT_CONFIG,
    ProjectPrefixError,
    _pid_alive,
    detect_machine_profile,
    ensure_machine_profile_registered,
    get_environment_repo,
    get_sidecar_config,
    get_worktree_marker_prefix,
    get_xdg_cache_home,
    get_xdg_config_home,
    get_xdg_state_home,
    load_config,
    register_project,
    resolve_project_prefix,
    restart_stop_window_seconds,
)


def test_given_default_config_when_read_then_sidecar_is_off():
    sidecar = tomllib.loads(DEFAULT_CONFIG)["sidecar"]

    assert sidecar == {"enabled": False, "mode": "machine", "boot": False}


def test_given_default_config_when_parsed_then_advertises_only_the_agy_launcher():
    config = tomllib.loads(DEFAULT_CONFIG)

    assert "agy" in config
    assert not any(table.startswith("gemini") for table in config)


def test_given_malformed_sidecar_values_when_read_then_each_warns_and_disables():
    wrong = []
    for key, value in (("enabled", "yes"), ("mode", "invalid"), ("boot", 1)):
        with patch("ai_cli.config._out.warning") as warning:
            sidecar = get_sidecar_config({"sidecar": {"enabled": True, key: value}})
        if sidecar["enabled"] is not False or f"sidecar.{key}" not in warning.call_args.args[2]:
            wrong.append(key)
    assert wrong == []


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX umask and 0700/0600 mode bits do not apply on NTFS",
)
def test_given_umask_022_when_config_created_then_owner_only(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    previous = os.umask(0o022)
    try:
        load_config()
    finally:
        os.umask(previous)
    config_dir = tmp_path / "xdg" / "ai-cli-utils"
    config_path = config_dir / "config.toml"
    assert config_dir.stat().st_mode & 0o777 == 0o700
    assert config_path.stat().st_mode & 0o777 == 0o600


def test_given_config_symlink_when_loading_then_refuses_target(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "xdg"))
    config_dir = tmp_path / "xdg" / "ai-cli-utils"
    config_dir.mkdir(parents=True)
    target = tmp_path / "target.toml"
    target.write_text("[notifications]\nos_fallback = false\n")
    (config_dir / "config.toml").symlink_to(target)
    assert load_config() == {}
    assert target.read_text() == "[notifications]\nos_fallback = false\n"
    assert "Config file is not a regular file" in capsys.readouterr().err


def test_given_config_dir_symlink_when_loading_then_refuses_target(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "xdg"))
    real_dir = tmp_path / "real-target"
    real_dir.mkdir()
    (real_dir / "config.toml").write_text("[notifications]\nos_fallback = false\n")
    (tmp_path / "xdg").mkdir()
    (tmp_path / "xdg" / "ai-cli-utils").symlink_to(real_dir, target_is_directory=True)
    assert load_config() == {}
    assert "Config directory is not a real directory" in capsys.readouterr().err


def test_given_win32_config_dir_junction_when_loading_then_refuses_target(tmp_path, monkeypatch, capsys):
    import ai_cli.config as config_mod

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "xdg"))
    config_dir = tmp_path / "xdg" / "ai-cli-utils"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text("[notifications]\nos_fallback = false\n")
    monkeypatch.setattr(config_mod.sys, "platform", "win32")
    monkeypatch.setattr(config_mod.os.path, "isjunction", lambda p: Path(p) == config_dir, raising=False)
    assert load_config() == {}
    assert "Config directory is not a real directory" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Windows path helpers (sys.platform == "win32")
# ---------------------------------------------------------------------------


_BASE_DIR_VARS = ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")


def test_given_platform_and_base_dir_env_when_resolving_xdg_homes_then_each_path_is_as_tabled(tmp_path):
    """Windows reads APPDATA/LOCALAPPDATA and ignores every XDG_* variable; elsewhere the
    XDG variable wins and the home-relative XDG default is the fallback."""
    t = tmp_path
    rows = [
        (get_xdg_config_home, "win32", {"APPDATA": t / "appdata"}, t / "appdata" / "ai-cli-utils"),
        (get_xdg_config_home, "win32", {}, t / "AppData" / "Roaming" / "ai-cli-utils"),
        (
            get_xdg_config_home,
            "win32",
            {"APPDATA": t / "Roaming", "XDG_CONFIG_HOME": t / "custom_xdg"},
            t / "Roaming" / "ai-cli-utils",
        ),
        (get_xdg_state_home, "win32", {"LOCALAPPDATA": t / "local"}, t / "local" / "ai-cli-utils"),
        (get_xdg_state_home, "win32", {}, t / "AppData" / "Local" / "ai-cli-utils"),
        (
            get_xdg_state_home,
            "win32",
            {"LOCALAPPDATA": t / "Local", "XDG_STATE_HOME": t / "custom_state"},
            t / "Local" / "ai-cli-utils",
        ),
        (get_xdg_cache_home, "win32", {"LOCALAPPDATA": t / "local"}, t / "local" / "ai-cli-utils" / "cache"),
        (get_xdg_cache_home, "win32", {}, t / "AppData" / "Local" / "ai-cli-utils" / "cache"),
        (get_xdg_config_home, "linux", {"XDG_CONFIG_HOME": t / "xdg-config"}, t / "xdg-config" / "ai-cli-utils"),
        (get_xdg_config_home, "linux", {}, t / ".config" / "ai-cli-utils"),
        (get_xdg_config_home, "darwin", {}, t / ".config" / "ai-cli-utils"),
        (get_xdg_state_home, "linux", {"XDG_STATE_HOME": t / "xdg-state"}, t / "xdg-state" / "ai-cli-utils"),
        (get_xdg_state_home, "darwin", {}, t / ".local" / "state" / "ai-cli-utils"),
        (get_xdg_cache_home, "linux", {"XDG_CACHE_HOME": t / "xdg-cache"}, t / "xdg-cache" / "ai-cli-utils"),
        (get_xdg_cache_home, "darwin", {}, t / ".cache" / "ai-cli-utils"),
    ]
    wrong = []
    for helper, platform, overrides, expected in rows:
        env = {k: v for k, v in os.environ.items() if k not in _BASE_DIR_VARS}
        env.update({k: str(v) for k, v in overrides.items()})
        with (
            patch("sys.platform", platform),
            patch.dict(os.environ, env, clear=True),
            patch("pathlib.Path.home", return_value=tmp_path),
        ):
            got = helper()
        if got != expected:
            wrong.append((helper.__name__, platform, overrides, got))
    assert wrong == []


# ---------------------------------------------------------------------------
# Non-Windows path helpers (POSIX / XDG)
# ---------------------------------------------------------------------------


class TestGetXdgConfigHomePosix:
    def test_when_legacy_ai_cli_dir_exists_then_migrated(self, tmp_path):
        config_base = tmp_path / ".config"
        old_dir = config_base / "ai-cli"
        old_dir.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"}
        with (
            patch("sys.platform", "linux"),
            patch.dict(os.environ, env, clear=True),
            patch("pathlib.Path.home", return_value=tmp_path),
        ):
            result = get_xdg_config_home()
        assert result == config_base / "ai-cli-utils"
        assert not old_dir.exists()
        assert (config_base / "ai-cli-utils").exists()


# ---------------------------------------------------------------------------
# Path type contract — all helpers must return Path objects
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _pid_alive() — cross-platform process existence helper
# ---------------------------------------------------------------------------


def test_given_live_and_absent_pids_when_checked_then_only_the_live_one_is_alive():
    assert _pid_alive(os.getpid()) is True
    # PID 2**30 is astronomically unlikely to be a real process
    assert _pid_alive(2**30) is False


# ---------------------------------------------------------------------------
# detect_machine_profile()
# ---------------------------------------------------------------------------


class TestEnvironmentSettings:
    def test_given_config_when_environment_repo_and_marker_prefix_read_then_each_is_the_configured_value(
        self, monkeypatch
    ):
        rows = [
            (get_environment_repo, {"project": {"environment_repo": " myenv "}}, "myenv"),
            (get_environment_repo, {"project": {}}, ""),
            (get_environment_repo, {}, ""),
            (get_worktree_marker_prefix, {"worktree": {"marker_prefix": "myenv"}}, "myenv"),
            (get_worktree_marker_prefix, {"worktree": {}}, ""),
        ]
        wrong = []
        for reader, config, expected in rows:
            monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, config=config, **_kwargs: config)
            if reader() != expected:
                wrong.append((reader.__name__, config))
        assert wrong == []


class TestDetectMachineProfile:
    def test_when_ai_host_set_then_uses_it_as_host_id(self):
        with patch.dict(os.environ, {"AI_HOST": "my-laptop"}, clear=False):
            result = detect_machine_profile()
        assert result["host_id"] == "my-laptop"

    def test_when_ai_host_unset_and_no_marker_then_host_id_is_unknown_not_the_hostname(self, tmp_path, monkeypatch):
        """The marker has to be absent too, or this asserts about the host running the suite.

        Clearing the environment alone left the on-disk marker in play, so the test passed on a
        machine without one and failed on a machine with one.
        """
        env = {k: v for k, v in os.environ.items() if k != "AI_HOST"}
        no_marker = {"machine": {"marker_file": str(tmp_path / "no-such-marker")}}
        monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: no_marker)
        with patch.dict(os.environ, env, clear=True), patch("socket.gethostname", return_value="my-box"):
            result = detect_machine_profile()
        assert result["host_id"] == "unknown"

    def test_given_platforms_when_detecting_then_os_type_maps_as_tabled(self):
        rows = [("win32", "windows"), ("darwin", "macos"), ("linux", "linux"), ("freebsd", "freebsd")]
        wrong = []
        for platform, expected in rows:
            with patch("sys.platform", platform):
                got = detect_machine_profile()["os_type"]
            if got != expected:
                wrong.append((platform, got))
        assert wrong == []


# ---------------------------------------------------------------------------
# ensure_machine_profile_registered()
# ---------------------------------------------------------------------------

_MINIMAL_CONFIG = """\
[behavior]
notify_on_exit = true

[machine]
## Auto-detected machine identity
# host_id = ""
# os_type = ""
"""

_ALREADY_CONFIGURED = """\
[machine]
host_id = "my-server"
os_type = "linux"
"""


class TestEnsureMachineProfileRegistered:
    def test_when_both_missing_then_writes_both_keys(self, tmp_path, capsys):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(_MINIMAL_CONFIG)
        with (
            patch.dict(os.environ, {"AI_HOST": "my-laptop"}, clear=False),
            patch("sys.platform", "win32"),
        ):
            result = ensure_machine_profile_registered(cfg_file, {})
        assert result is True
        text = cfg_file.read_text()
        assert 'host_id = "my-laptop"' in text
        assert 'os_type = "windows"' in text
        assert tomllib.loads(text)["machine"] == {"host_id": "my-laptop", "os_type": "windows"}
        err = capsys.readouterr().err
        assert "my-laptop" in err
        assert "windows" in err

    def test_when_both_already_set_then_returns_false_and_no_write(self, tmp_path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(_ALREADY_CONFIGURED)
        original_mtime = cfg_file.stat().st_mtime
        result = ensure_machine_profile_registered(cfg_file, {"machine": {"host_id": "my-server", "os_type": "linux"}})
        assert result is False
        assert cfg_file.stat().st_mtime == original_mtime

    def test_when_only_host_id_missing_then_writes_only_host_id(self, tmp_path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text('[machine]\nos_type = "linux"\n')
        with patch.dict(os.environ, {"AI_HOST": "my-box"}, clear=False):
            result = ensure_machine_profile_registered(cfg_file, {"machine": {"os_type": "linux"}})
        assert result is True
        text = cfg_file.read_text()
        assert 'host_id = "my-box"' in text

    def test_when_machine_section_missing_then_appends_new_section(self, tmp_path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text("[behavior]\nnotify_on_exit = true\n")
        with (
            patch.dict(os.environ, {"AI_HOST": "box1"}, clear=False),
            patch("sys.platform", "linux"),
        ):
            result = ensure_machine_profile_registered(cfg_file, {})
        assert result is True
        text = cfg_file.read_text()
        assert "[machine]" in text
        assert 'host_id = "box1"' in text
        assert 'os_type = "linux"' in text
        assert tomllib.loads(text)["machine"] == {"host_id": "box1", "os_type": "linux"}

    def test_given_the_file_gained_both_keys_after_loading_when_registering_then_nothing_is_written(self, tmp_path):
        """Another writer recorded the profile after ``config`` was read; a second copy would break the file."""
        cfg_file = tmp_path / "config.toml"
        text = '[machine]\n# identity\nmarker_file = "~/.host"\nhost_id = "host-11"\nos_type = "linux"\n'
        cfg_file.write_text(text)
        with patch.dict(os.environ, {"AI_HOST": "host-2"}, clear=False):
            result = ensure_machine_profile_registered(cfg_file, {"machine": {"marker_file": "~/.host"}})
        assert result is False
        assert cfg_file.read_text() == text

    def test_given_an_empty_host_id_line_when_registering_then_it_is_replaced_in_place(self, tmp_path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text('[machine]\nhost_id = ""\nos_type = "linux"\n\n[behavior]\nnotify_on_exit = true\n')
        with patch.dict(os.environ, {"AI_HOST": "my-box"}, clear=False):
            result = ensure_machine_profile_registered(cfg_file, {"machine": {"host_id": "", "os_type": "linux"}})
        assert result is True
        text = cfg_file.read_text()
        assert text.count("host_id") == 1
        assert tomllib.loads(text)["machine"] == {"host_id": "my-box", "os_type": "linux"}

    def test_given_a_machine_header_with_a_comment_when_registering_then_the_keys_go_under_it(self, tmp_path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text("[machine]  # this host\n\n[behavior]\nnotify_on_exit = true\n")
        with (
            patch.dict(os.environ, {"AI_HOST": "box1"}, clear=False),
            patch("sys.platform", "linux"),
        ):
            result = ensure_machine_profile_registered(cfg_file, {})
        assert result is True
        parsed = tomllib.loads(cfg_file.read_text())
        assert parsed["machine"] == {"host_id": "box1", "os_type": "linux"}
        assert parsed["behavior"] == {"notify_on_exit": True}

    def test_given_a_file_that_does_not_parse_when_registering_then_it_is_left_alone_and_reported(
        self, tmp_path, capsys
    ):
        cfg_file = tmp_path / "config.toml"
        text = '[machine]\nos_type = "linux"\nos_type = "linux"\n'
        cfg_file.write_text(text)
        with patch.dict(os.environ, {"AI_HOST": "my-box"}, clear=False):
            result = ensure_machine_profile_registered(cfg_file, {})
        assert result is False
        assert cfg_file.read_text() == text
        assert "not recorded" in capsys.readouterr().err


class TestProjectPrefixRegistry:
    def test_given_non_repository_git_marker_in_ancestor_when_resolving_then_marker_is_ignored(self, tmp_path):
        shared_parent = tmp_path / "shared"
        (shared_parent / ".git").mkdir(parents=True)
        repo = shared_parent / "myproject"
        repo.mkdir()
        (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "PROJECT"\n')
        config_dir = tmp_path / "config"

        with patch("ai_cli.config.get_xdg_config_home", return_value=config_dir):
            assert resolve_project_prefix(repo) == "PROJECT"

        import tomllib

        with (config_dir / "config.toml").open("rb") as config_file:
            registry = tomllib.load(config_file)["project_registry"]
        assert str(repo) in registry
        assert str(shared_parent) not in registry

    def test_given_valid_git_marker_in_ancestor_when_resolving_then_repo_is_found(self, tmp_path):
        repo = tmp_path / "myproject"
        git_dir = repo / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
        source_dir = repo / "src"
        source_dir.mkdir()
        config_dir = tmp_path / "config"

        with patch("ai_cli.config.get_xdg_config_home", return_value=config_dir):
            register_project(repo, "PROJECT")
            assert resolve_project_prefix(source_dir) == "PROJECT"

    def test_given_registered_repo_when_resolving_then_returns_raw_registered_prefix(self, tmp_path):
        repo = tmp_path / "myproject"
        (repo / ".git").mkdir(parents=True)
        config_dir = tmp_path / "config"
        with patch("ai_cli.config.get_xdg_config_home", return_value=config_dir):
            register_project(repo, "PROJECT", "tool")
            assert resolve_project_prefix(repo / ".worktrees" / "session-1") == "PROJECT"

    def test_given_registered_beads_repo_when_registering_then_projects_prefix_into_beads_config(self, tmp_path):
        repo = tmp_path / "myproject"
        (repo / ".git").mkdir(parents=True)
        beads_config = repo / ".beads" / "config.yaml"
        beads_config.parent.mkdir()
        beads_config.write_text('# issue-prefix: ""\n')
        with patch("ai_cli.config.get_xdg_config_home", return_value=tmp_path / "config"):
            register_project(repo, "PROJECT")
        assert beads_config.read_text().splitlines()[0] == 'issue-prefix: "PROJECT"'

    def test_given_existing_registration_when_registering_again_then_updates_one_config_entry(self, tmp_path):
        import tomllib

        repo = tmp_path / "myproject"
        repo.mkdir()
        config_dir = tmp_path / "config"
        with patch("ai_cli.config.get_xdg_config_home", return_value=config_dir):
            register_project(repo, "OLD")
            register_project(repo, "NEW")
            with (config_dir / "config.toml").open("rb") as config_file:
                registry = tomllib.load(config_file)["project_registry"]
            assert registry[str(repo.resolve())]["prefix"] == "NEW"
            assert len(registry) == 1

    def test_given_self_describing_repo_when_resolving_then_auto_registers_metadata_prefix(self, tmp_path):
        repo = tmp_path / "myproject"
        repo.mkdir()
        (repo / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "PROJECT"\nproject_type = "app"\n')
        config_dir = tmp_path / "config"
        with patch("ai_cli.config.get_xdg_config_home", return_value=config_dir):
            assert resolve_project_prefix(repo) == "PROJECT"
            assert resolve_project_prefix(repo) == "PROJECT"

    def test_given_unregistered_repo_when_resolving_then_raises_registration_remedy(self, tmp_path):
        repo = tmp_path / "myproject"
        repo.mkdir()
        with patch("ai_cli.config.get_xdg_config_home", return_value=tmp_path / "config"):
            with pytest.raises(ProjectPrefixError, match=r"ai register -p .* -x PREFIX"):
                resolve_project_prefix(repo)


def _relaunch_causes_config(tmp_path, monkeypatch, causes: str) -> None:
    # Windows reads the config directory from APPDATA, everywhere else from XDG_CONFIG_HOME.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "xdg"))
    config_dir = tmp_path / "xdg" / "ai-cli-utils"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(f"[session_relaunch]\ncauses = {causes}\n")


def test_given_profile_relaunching_wound_down_sessions_when_loading_then_config_loads(tmp_path, monkeypatch):
    causes = '["host_reboot", "terminal_quit_or_crash", "maintenance_wind_down"]'
    _relaunch_causes_config(tmp_path, monkeypatch, causes)
    cfg = load_config(read_only=True)
    assert cfg["session_relaunch"]["causes"][-1] == "maintenance_wind_down"


def test_given_relaunch_causes_that_must_never_relaunch_when_loading_then_each_is_refused(tmp_path, monkeypatch):
    for cause in ("manual_exit", "unknown", "not_a_cause"):
        _relaunch_causes_config(tmp_path / cause, monkeypatch, f'["host_reboot", "{cause}"]')
        with pytest.raises(ValueError, match=r"session_relaunch\.causes"):
            load_config(read_only=True)


def test_given_a_stop_window_value_when_read_then_a_valid_value_is_used_and_anything_else_is_the_default(tmp_path):
    rows = [
        ("[session]\nrestart_stop_window_seconds = 0\n", 0),
        ("[session]\nrestart_stop_window_seconds = 7\n", 7),
        ("[session]\nrestart_stop_window_seconds = 1.2\n", 2),
        ("[session]\n", 3),
        ("[session]\nrestart_stop_window_seconds = -1\n", 3),
        ("[session]\nrestart_stop_window_seconds = true\n", 3),
        ('[session]\nrestart_stop_window_seconds = "5"\n', 3),
        ("[session]\nrestart_stop_window_seconds = inf\n", 3),
        ("[session\n", 3),
        (None, 3),
    ]
    wrong = []
    for i, (text, expected) in enumerate(rows):
        path = tmp_path / f"config-{i}.toml"
        if text is not None:
            path.write_text(text, encoding="utf-8")
        got = restart_stop_window_seconds(path)
        if got != expected:
            wrong.append((text, got))
    assert wrong == []
