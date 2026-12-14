"""A machine's identity: never its hostname, never a persisted guess, always its current name.

Every test runs under its own home, XDG config base and projects root, so the operator's live
config.toml, marker and fleet registry never answer. Machine names are placeholders.
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest

import ai_cli.config as config
import ai_cli.session_naming as session_naming
import ai_cli.session_registry as session_registry
import ai_cli.telemetry as telemetry
from ai_cli.main import cli

ENV_REPO = "myenv"


def _no_hostname(*_args, **_kwargs):
    raise AssertionError("the hostname was read as a machine identity")


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A home whose config.toml names an environment repo and no machine identity."""
    monkeypatch.setattr(config, "_get_projects_dir", lambda: tmp_path / "projects")
    monkeypatch.setattr(config, "_REPORTED_HOST_ID_PROBLEMS", set())
    monkeypatch.setattr(socket, "gethostname", _no_hostname)
    monkeypatch.delenv("AI_HOST", raising=False)
    monkeypatch.delenv("AI_CLI_HOST_SOURCE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "xdg"))
    (tmp_path / "home").mkdir()
    (tmp_path / "projects" / ENV_REPO).mkdir(parents=True)
    _write_config(tmp_path, "")
    return tmp_path


def _config_file(root: Path) -> Path:
    return root / "xdg" / "ai-cli-utils" / "config.toml"


def _write_config(root: Path, machine_body: str) -> Path:
    path = _config_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    projects = json.dumps(str(root / "projects"))
    path.write_text(
        f'[project]\nprojects_dir = {projects}\nenvironment_repo = "{ENV_REPO}"\n\n[machine]\n{machine_body}',
        encoding="utf-8",
    )
    return path


def _write_artifact(root: Path, machines: list[str], aliases: dict[str, str]) -> Path:
    path = root / "xdg" / "ai-fleet" / "machines.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 3,
        "registry_digest": "sha256:0",
        "aliases": aliases,
        "machines": {name: {"os_family": "linux"} for name in machines},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_fallback(root: Path, machines: list[str], aliases: dict[str, str]) -> Path:
    path = root / "projects" / ENV_REPO / "scripts" / "_fleet_machines.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    machines_literal = {name: {"os_family": "linux"} for name in machines}
    path.write_text(
        "# GENERATED -- DO NOT EDIT.\n"
        "SCHEMA_VERSION = 3\n"
        "REGISTRY_DIGEST = 'sha256:0'\n"
        f"ALIASES = {aliases!r}\n"
        f"MACHINES = {machines_literal!r}\n",
        encoding="utf-8",
    )
    return path


class TestUnidentifiedMachine:
    def test_given_no_ai_host_marker_or_recorded_id_when_detecting_then_host_id_is_unknown(self, home):
        profile = config.detect_machine_profile()

        assert profile["host_id"] == config.UNKNOWN_HOST_ID == "unknown"
        assert profile["host_id_source"] == config.HOST_ID_SOURCE_UNIDENTIFIED

    def test_given_a_hostname_named_default_when_detecting_then_it_is_not_the_host_id(self, home, monkeypatch):
        monkeypatch.setattr(socket, "gethostname", lambda: "default")

        assert config.detect_machine_profile()["host_id"] != "default"

    def test_given_no_identity_when_registering_then_config_is_untouched_and_the_reason_reported(self, home, capsys):
        path = _config_file(home)
        before = path.read_bytes()

        assert config.ensure_machine_profile_registered(path, config.tomllib.loads(before.decode())) is False

        assert path.read_bytes() == before
        err = capsys.readouterr().err
        assert "AI_HOST is unset" in err
        assert "no [machine] marker_file is configured" in err

    def test_given_no_identity_when_config_loads_then_no_host_id_is_persisted(self, home, capsys):
        cfg = config.load_config()

        assert cfg["machine"].get("host_id") is None
        assert "host_id" not in config.tomllib.loads(_config_file(home).read_text(encoding="utf-8"))["machine"]
        assert "is not recorded" in capsys.readouterr().err

    def test_given_an_identity_when_config_loads_then_it_is_persisted(self, home, monkeypatch):
        monkeypatch.setenv("AI_HOST", "new-box")

        config.load_config()

        assert 'host_id = "new-box"' in _config_file(home).read_text(encoding="utf-8")


class TestFormerIdFold:
    @pytest.mark.parametrize("identity", ["short", "old-box", "standalone-box"])
    def test_given_a_recorded_identity_when_launching_then_the_effective_machine_is_reported(
        self, home, monkeypatch, capsys, identity
    ):
        path = _write_config(home, f'host_id = "{identity}"\n')
        with path.open("a", encoding="utf-8") as handle:
            handle.write('\n[remote]\nhost = "host-a.example.com"\ntransport = "ssh"\n')
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})
        path.with_name(session_naming.ALIAS_FILENAME).write_text('[aliases]\nold-box = "short"\n', encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["ai", "c", "7", "--project-prefix", "test", "-R", "-D", "--dry-run"])

        with pytest.raises(SystemExit) as exc:
            cli()

        assert exc.value.code == 0
        expected = identity if identity == "standalone-box" else "new-box"
        err = capsys.readouterr().err
        assert f"launcher on {expected};" in err
        assert f'host_id = "{identity}"' in path.read_text(encoding="utf-8")

    @pytest.mark.parametrize("publish_registry", [True, False])
    def test_given_a_session_alias_in_the_environment_when_launching_then_config_records_the_machine_name(
        self, home, monkeypatch, capsys, publish_registry
    ):
        path = _write_config(home, '\n[remote]\nhost = "host-a.example.com"\ntransport = "ssh"\n')
        path.with_name(session_naming.ALIAS_FILENAME).write_text('[aliases]\nnew-box = "short"\n', encoding="utf-8")
        if publish_registry:
            _write_artifact(home, ["new-box"], {})
        monkeypatch.setenv("AI_HOST", "short")
        monkeypatch.setattr(sys, "argv", ["ai", "c", "7", "--project-prefix", "test", "-R", "-D", "--dry-run"])

        with pytest.raises(SystemExit) as exc:
            cli()

        assert exc.value.code == 0
        assert "launcher on new-box;" in capsys.readouterr().err
        assert config.tomllib.loads(path.read_text(encoding="utf-8"))["machine"]["host_id"] == "new-box"

    def test_given_a_recorded_former_id_when_detecting_then_the_current_name_answers_with_a_warning(self, home, capsys):
        _write_config(home, 'host_id = "old-box"\n')
        artifact = _write_artifact(home, ["new-box"], {"old-box": "new-box"})

        profile = config.detect_machine_profile()

        assert profile["host_id"] == "new-box"
        err = capsys.readouterr().err
        assert "'old-box'" in err
        assert "'new-box'" in err
        assert str(artifact) in err

    def test_given_a_recorded_former_id_when_config_loads_then_every_reader_sees_the_current_name(self, home):
        _write_config(home, 'host_id = "old-box"\n')
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})

        assert config.load_config()["machine"]["host_id"] == "new-box"
        assert config.load_config(read_only=True)["machine"]["host_id"] == "new-box"
        assert 'host_id = "old-box"' in _config_file(home).read_text(encoding="utf-8")

    def test_given_ai_host_is_a_former_id_when_detecting_then_the_current_name_answers(self, home, capsys):
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})

        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("AI_HOST", "old-box")
            assert config.detect_machine_profile()["host_id"] == "new-box"
        assert capsys.readouterr().err == ""

    def test_given_ai_host_is_a_former_id_when_registering_then_the_current_name_is_recorded(self, home, monkeypatch):
        _write_artifact(home, ["long-name"], {"short": "long-name"})
        monkeypatch.setenv("AI_HOST", "short")

        config.load_config()

        assert 'host_id = "long-name"' in _config_file(home).read_text(encoding="utf-8")

    def test_given_a_marker_naming_a_former_id_when_detecting_then_the_current_name_answers(self, home):
        marker = home / "machine"
        marker.write_text("old-box\n", encoding="utf-8")
        _write_config(home, f"marker_file = {json.dumps(str(marker))}\n")
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})

        assert config.detect_machine_profile()["host_id"] == "new-box"

    def test_given_no_artifact_when_detecting_then_the_committed_fallback_folds(self, home):
        _write_config(home, 'host_id = "old-box"\n')
        _write_fallback(home, ["new-box"], {"old-box": "new-box"})

        assert config.detect_machine_profile()["host_id"] == "new-box"

    def test_given_ai_host_is_a_declared_alias_and_only_the_fallback_when_detecting_then_the_machine_answers(
        self, home, monkeypatch
    ):
        _write_fallback(home, ["long-name", "long-name-ec2"], {"short": "long-name"})
        monkeypatch.setenv("AI_HOST", "short")

        assert config.detect_machine_profile()["host_id"] == "long-name"

    def test_given_artifact_and_fallback_disagree_when_detecting_then_the_artifact_wins(self, home):
        _write_config(home, 'host_id = "old-box"\n')
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})
        _write_fallback(home, ["other-box"], {"old-box": "other-box"})

        assert config.detect_machine_profile()["host_id"] == "new-box"

    def test_given_an_unparseable_artifact_when_detecting_then_the_fallback_folds_and_the_artifact_is_named(
        self, home, capsys
    ):
        artifact = home / "xdg" / "ai-fleet" / "machines.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("{not json", encoding="utf-8")
        _write_config(home, 'host_id = "old-box"\n')
        _write_fallback(home, ["new-box"], {"old-box": "new-box"})

        assert config.detect_machine_profile()["host_id"] == "new-box"
        assert str(artifact) in capsys.readouterr().err

    def test_given_a_fallback_with_code_when_detecting_then_it_is_never_executed(self, home):
        witness = home / "ran"
        _write_config(home, 'host_id = "old-box"\n')
        fallback = _write_fallback(home, ["new-box"], {"old-box": "new-box"})
        fallback.write_text(
            fallback.read_text(encoding="utf-8") + f"open({str(witness)!r}, 'w').close()\n", encoding="utf-8"
        )

        assert config.detect_machine_profile()["host_id"] == "new-box"
        assert not witness.exists()

    def test_given_no_registry_when_detecting_then_the_recorded_id_stands_silently(self, home, capsys):
        _write_config(home, 'host_id = "old-box"\n')

        assert config.detect_machine_profile()["host_id"] == "old-box"
        assert capsys.readouterr().err == ""

    def test_given_a_recorded_id_the_registry_does_not_name_when_detecting_then_it_is_kept_with_one_diagnostic(
        self, home, capsys
    ):
        _write_config(home, 'host_id = "stray-box"\n')
        artifact = _write_artifact(home, ["new-box"], {})

        assert config.detect_machine_profile()["host_id"] == "stray-box"
        assert config.detect_machine_profile()["host_id"] == "stray-box"
        err = capsys.readouterr().err
        assert err.count("'stray-box'") == 1
        assert "does not name" in err
        assert str(artifact) in err
        assert str(_config_file(home)) in err

    def test_given_a_recorded_id_the_registry_does_not_name_when_config_loads_then_readers_keep_it(self, home):
        _write_config(home, 'host_id = "stray-box"\n')
        _write_artifact(home, ["new-box"], {})

        assert config.load_config()["machine"]["host_id"] == "stray-box"
        assert config.load_config(read_only=True)["machine"]["host_id"] == "stray-box"

    def test_given_ai_host_the_registry_does_not_name_when_detecting_then_it_is_unknown_with_one_diagnostic(
        self, home, monkeypatch, capsys
    ):
        artifact = _write_artifact(home, ["new-box"], {})
        monkeypatch.setenv("AI_HOST", "old-box")

        assert config.detect_machine_profile()["host_id"] == config.UNKNOWN_HOST_ID
        assert config.detect_machine_profile()["host_id"] == config.UNKNOWN_HOST_ID
        err = capsys.readouterr().err
        assert "AI_HOST names host_id 'old-box'" in err
        assert str(artifact) in err
        assert len(err.splitlines()) == 1
        assert "Set AI_HOST to this machine's current name from the registry in the shell or provisioning config" in err
        assert "ask the fleet registry maintainer to add it as an alias and republish" in err

    def test_given_a_refreshed_ai_host_the_registry_does_not_name_when_detecting_then_the_warning_names_the_source(
        self, home, monkeypatch, capsys
    ):
        _write_artifact(home, ["new-box"], {})
        monkeypatch.setenv("AI_HOST", "old-box")
        monkeypatch.setenv("AI_CLI_HOST_SOURCE", "tmux")

        assert config.detect_machine_profile()["host_id"] == config.UNKNOWN_HOST_ID
        err = capsys.readouterr().err
        assert "AI_HOST (read from the tmux server's global environment) names host_id 'old-box'" in err

    def test_given_a_marker_the_registry_does_not_name_when_detecting_then_it_is_unknown_naming_the_marker(
        self, home, capsys
    ):
        marker = home / "machine"
        marker.write_text("stray-box\n", encoding="utf-8")
        _write_config(home, f"marker_file = {json.dumps(str(marker))}\n")
        _write_fallback(home, ["new-box"], {})

        assert config.detect_machine_profile()["host_id"] == config.UNKNOWN_HOST_ID
        err = capsys.readouterr().err
        assert "'stray-box'" in err
        assert str(marker) in err

    def test_given_ai_host_the_registry_does_not_name_when_config_loads_then_no_host_id_is_persisted(
        self, home, monkeypatch, capsys
    ):
        _write_artifact(home, ["new-box"], {})
        monkeypatch.setenv("AI_HOST", "stray-box")

        cfg = config.load_config()

        assert cfg["machine"].get("host_id") in (None, config.UNKNOWN_HOST_ID)
        recorded = config.tomllib.loads(_config_file(home).read_text(encoding="utf-8"))["machine"]
        assert "host_id" not in recorded
        err = capsys.readouterr().err
        assert err.count("'stray-box'") == 1
        assert "AI_HOST is unset" not in err

    def test_given_no_registry_when_ai_host_is_any_name_then_it_stands_silently(self, home, monkeypatch, capsys):
        monkeypatch.setenv("AI_HOST", "stray-box")

        assert config.detect_machine_profile()["host_id"] == "stray-box"
        assert capsys.readouterr().err == ""

    def test_given_a_recorded_current_name_when_detecting_then_nothing_is_reported(self, home, capsys):
        _write_config(home, 'host_id = "new-box"\n')
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})

        assert config.detect_machine_profile()["host_id"] == "new-box"
        assert capsys.readouterr().err == ""

    def test_given_a_former_id_in_the_registry_when_matching_rows_then_the_machine_owns_its_old_rows(self, home):
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})

        identity = session_naming.machine_identity("new-box")

        assert identity.matches("old-box")
        assert not identity.matches("other-box")


class TestIdentityConsumers:
    def test_given_an_identified_machine_when_the_session_registry_is_written_then_it_records_the_host_id(
        self, home, monkeypatch
    ):
        _write_artifact(home, ["new-box"], {"old-box": "new-box"})
        monkeypatch.setenv("AI_HOST", "old-box")
        monkeypatch.setattr(session_registry, "registry_path", lambda: home / "state" / "sessions.json")

        with session_registry._locked() as path:
            session_registry._write(path, session_registry.load_registry())

        assert json.loads((home / "state" / "sessions.json").read_text(encoding="utf-8"))["machine"] == "new-box"

    def test_given_an_unidentified_machine_when_the_session_registry_is_read_then_it_names_no_hostname(
        self, home, monkeypatch
    ):
        monkeypatch.setattr(session_registry, "registry_path", lambda: home / "state" / "sessions.json")

        assert session_registry.load_registry()["machine"] == config.UNKNOWN_HOST_ID

    def test_given_profile_detection_fails_when_telemetry_identifies_the_machine_then_it_is_unknown(
        self, home, monkeypatch
    ):
        def broken(*_args, **_kwargs):
            raise RuntimeError("config unreadable")

        monkeypatch.setattr(config, "detect_machine_profile", broken)

        assert telemetry._get_machine_id() == config.UNKNOWN_HOST_ID
