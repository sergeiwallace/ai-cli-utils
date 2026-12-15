"""Tests for SSH config machine discovery, grouped list views, and interactive machine picking."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import _run_cli_with_args, run_cli

import ai_cli.config as config_module
import ai_cli.remote_machines as rm
from ai_cli.main import cli


def _write_ssh_config(home: Path, content: str, name: str = "config") -> Path:
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    path = ssh_dir / name
    path.write_text(content, encoding="utf-8")
    return path


def _fake_picker_io(
    *,
    terminal: bool = True,
    supports_arrows: bool = False,
    lines: list[str | None] | None = None,
    keys: list[str] | None = None,
    raise_on_line: type[BaseException] | None = None,
    raise_on_key: type[BaseException] | None = None,
):
    recorded: dict[str, list[str]] = {"tables": [], "status": [], "says": [], "prompts": []}
    line_iter = iter(lines or [])
    key_iter = iter(keys or [])

    def read_line(prompt: str) -> str | None:
        recorded["prompts"].append(prompt)
        if raise_on_line is not None:
            raise raise_on_line
        return next(line_iter, None)

    def read_key() -> str:
        if raise_on_key is not None:
            raise raise_on_key
        return next(key_iter, "q")

    io = rm.PickerIO(
        terminal=terminal,
        supports_arrows=supports_arrows,
        read_line=read_line,
        read_key=read_key if supports_arrows else None,
        write_table=recorded["tables"].append,
        write_status=recorded["status"].append,
        say=recorded["says"].append,
    )
    return io, recorded


def test_given_ssh_config_with_multi_name_host_when_discovered_then_one_machine_carries_all_aliases(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _write_ssh_config(
        tmp_path,
        """
Host box-1 b1 box1.internal
    HostName 192.0.2.10
    User dev
    Port 2222
    IdentityFile ~/.ssh/id_box
""",
    )

    catalog = rm.build_machine_catalog({})

    assert len(catalog.machines) == 1
    machine = catalog.machines[0]
    assert machine.name == "box-1"
    assert machine.aliases == ("b1", "box1.internal")
    assert machine.host == "192.0.2.10"
    assert machine.user == "dev"
    assert machine.port == 2222
    assert machine.identity_file == "~/.ssh/id_box"
    assert machine.source == "ssh"

    for alias in ("box-1", "b1", "box1.internal"):
        assert config_module.resolve_remote_machine_alias({}, alias) == "box-1"
        resolved = config_module.get_remote_machine({}, alias)
        assert resolved["host"] == "192.0.2.10"
        assert resolved["user"] == "dev"
        assert resolved["port"] == 2222
        assert resolved["identity_file"] == "~/.ssh/id_box"


def test_given_ssh_only_machine_when_ssh_command_runs_by_alias_then_connects_without_config_toml(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _write_ssh_config(
        tmp_path,
        """
Host build-box bb
    HostName 192.0.2.15
    User builder
    Port 2202
    IdentityFile ~/.ssh/id_build
""",
    )

    with patch("ai_cli.main.shutil.which", return_value="/usr/bin/ssh"):
        mock_exec = _run_cli_with_args(["ai", "ssh", "bb"], {})

    mock_exec.assert_called_once_with(
        "ssh",
        ["ssh", "-p", "2202", "-i", str(Path("~/.ssh/id_build").expanduser()), "builder@192.0.2.15"],
    )


def test_given_ssh_config_with_wildcards_negations_and_match_when_discovered_then_first_match_wins_without_wildcard_machines(
    tmp_path,
):
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Host dev-1
    HostName %h.example.com

Host dev-* !dev-1
    HostName should-not-match.example.com
    User wrong

Host dev-*
    Port 2222
    User devops

Match host dev-1
    User ignored-from-match

Host *
    User fallback
    Port 2299
    IdentityFile ~/.ssh/id_default

Host ?
    HostName single-char.example.com
""",
    )

    entries, conflicts = rm.discover_ssh_machines(ssh_cfg)

    assert conflicts == []
    assert [entry.name for entry in entries] == ["dev-1"]
    entry = entries[0]
    assert entry.host == "dev-1.example.com"
    assert entry.user == "devops"
    assert entry.port == 2222
    assert entry.identity_file == "~/.ssh/id_default"


def test_given_ssh_config_with_include_globs_and_cycles_when_discovered_then_all_included_hosts_load_read_only(
    tmp_path,
):
    conf_d = tmp_path / ".ssh" / "conf.d"
    conf_d.mkdir(parents=True)
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Include conf.d/*.conf missing/*.conf

Host main-box
    HostName 192.0.2.10
""",
    )
    a_conf = conf_d / "a.conf"
    b_conf = conf_d / "b.conf"
    a_conf.write_text(
        """
Include conf.d/b.conf

Host alpha a1
    HostName 192.0.2.20
    User alice
""",
        encoding="utf-8",
    )
    b_conf.write_text(
        """
Include conf.d/a.conf
Include config

Host beta
    HostName=192.0.2.30
    Port = 2230
""",
        encoding="utf-8",
    )
    before = {path: path.read_text(encoding="utf-8") for path in (ssh_cfg, a_conf, b_conf)}

    entries, conflicts = rm.discover_ssh_machines(ssh_cfg)

    assert conflicts == []
    by_name = {entry.name: entry for entry in entries}
    assert set(by_name) == {"alpha", "beta", "main-box"}
    assert by_name["alpha"].aliases == ("a1",)
    assert by_name["alpha"].user == "alice"
    assert by_name["beta"].host == "192.0.2.30"
    assert by_name["beta"].port == 2230
    assert {path: path.read_text(encoding="utf-8") for path in (ssh_cfg, a_conf, b_conf)} == before


def test_given_explicit_machine_with_aliases_when_resolved_then_every_alias_resolves_to_the_same_machine(tmp_path):
    config = {
        "remote": {
            "default": "p1",
            "machines": {
                "primary": {
                    "aliases": ["p1", "main-box"],
                    "host": "192.0.2.10",
                    "user": "ops",
                    "port": 2200,
                    "transport": "ssh",
                }
            },
        }
    }

    catalog = rm.build_machine_catalog(config, ssh_config_path=tmp_path / "missing")

    assert catalog.default_name == "primary"
    assert catalog.by_name["primary"].is_default is True
    assert catalog.by_name["primary"].aliases == ("p1", "main-box")
    for alias in ("", "primary", "p1", "main-box"):
        assert rm.resolve_remote_machine_alias(config, alias, ssh_config_path=tmp_path / "missing") == "primary"
        assert rm.get_remote_machine(config, alias, ssh_config_path=tmp_path / "missing")["host"] == "192.0.2.10"


def test_given_explicit_and_ssh_overlap_when_merged_then_explicit_config_wins_and_ssh_fills_missing_details(tmp_path):
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Host box b1 box-alt
    HostName 192.0.2.99
    User dev
    Port 2222
    IdentityFile ~/.ssh/id_box
""",
    )
    config = {
        "remote": {
            "default": "box",
            "machines": {
                "box": {
                    "host": "override.example.com",
                    "transport": "mosh",
                }
            },
        }
    }

    catalog = rm.build_machine_catalog(config, ssh_config_path=ssh_cfg)

    assert catalog.conflicts == ()
    machine = catalog.by_name["box"]
    assert machine.source == "config+ssh"
    assert machine.host == "override.example.com"
    assert machine.user == "dev"
    assert machine.port == 2222
    assert machine.identity_file == "~/.ssh/id_box"
    assert machine.aliases == ("b1", "box-alt")
    resolved = rm.get_remote_machine(config, "b1", ssh_config_path=ssh_cfg)
    assert resolved["host"] == "override.example.com"
    assert resolved["user"] == "dev"
    assert resolved["port"] == 2222
    assert resolved["transport"] == "mosh"


def test_given_ssh_alias_colliding_with_explicit_machine_when_built_then_explicit_wins_and_shadowing_is_reported(
    tmp_path,
):
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Host other app
    HostName 192.0.2.20
    User sshuser
""",
    )
    config = {
        "remote": {
            "machines": {
                "app": {"host": "192.0.2.10", "user": "cfguser"},
                "other": {"host": "192.0.2.20", "user": "cfgother"},
            }
        }
    }

    catalog = rm.build_machine_catalog(config, ssh_config_path=ssh_cfg)

    assert rm.get_remote_machine(config, "app", ssh_config_path=ssh_cfg)["host"] == "192.0.2.10"
    assert rm.get_remote_machine(config, "other", ssh_config_path=ssh_cfg)["user"] == "cfgother"
    assert any(conflict.kind == "shadowed" and conflict.alias == "app" for conflict in catalog.conflicts)


def test_given_ssh_only_block_referencing_explicit_alias_when_built_then_discovered_alias_never_shadows_explicit(
    tmp_path,
):
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Host stranger shared-exp
    HostName 192.0.2.40
""",
    )
    config = {
        "remote": {
            "machines": {
                "app": {"host": "192.0.2.10", "aliases": ["shared-exp"]},
            }
        }
    }

    catalog = rm.build_machine_catalog(config, ssh_config_path=ssh_cfg)

    assert rm.resolve_remote_machine_alias(config, "shared-exp", ssh_config_path=ssh_cfg) == "app"
    assert rm.get_remote_machine(config, "shared-exp", ssh_config_path=ssh_cfg)["host"] == "192.0.2.10"
    assert rm.get_remote_machine(config, "stranger", ssh_config_path=ssh_cfg)["host"] == "192.0.2.40"
    assert "shared-exp" not in catalog.by_name["stranger"].aliases
    assert any(conflict.kind == "shadowed" and conflict.alias == "shared-exp" for conflict in catalog.conflicts)


def test_given_conflicting_alias_between_two_configured_machines_when_resolved_then_raises_conflict(tmp_path):
    config = {
        "remote": {
            "machines": {
                "prod": {"host": "192.0.2.10", "aliases": ["shared"]},
                "staging": {"host": "192.0.2.20", "aliases": ["shared"]},
            }
        }
    }

    with pytest.raises(rm.RemoteMachineConflictError) as exc_info:
        rm.get_remote_machine(config, "shared", ssh_config_path=tmp_path / "missing")

    assert "shared" in str(exc_info.value)
    assert "prod" in str(exc_info.value)
    assert "staging" in str(exc_info.value)


def test_given_conflicting_alias_between_two_ssh_blocks_when_resolved_then_raises_conflict(tmp_path):
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Host alpha shared
    HostName 192.0.2.10

Host beta shared
    HostName 192.0.2.20
""",
    )

    catalog = rm.build_machine_catalog({}, ssh_config_path=ssh_cfg)

    assert any(conflict.kind == "conflict" and conflict.alias == "shared" for conflict in catalog.conflicts)
    assert rm.get_remote_machine({}, "alpha", ssh_config_path=ssh_cfg)["host"] == "192.0.2.10"
    assert rm.get_remote_machine({}, "beta", ssh_config_path=ssh_cfg)["host"] == "192.0.2.20"
    with pytest.raises(rm.RemoteMachineConflictError, match="shared"):
        rm.get_remote_machine({}, "shared", ssh_config_path=ssh_cfg)


def test_given_separate_ssh_blocks_for_same_endpoint_when_discovered_then_aliases_group_by_endpoint(tmp_path):
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Host web
    HostName 192.0.2.10
    User deploy
    Port 22

Host web-alt
    HostName 192.0.2.10
    User deploy
    Port 22

Host web-root
    HostName 192.0.2.10
    User root
    Port 22
""",
    )

    catalog = rm.build_machine_catalog({}, ssh_config_path=ssh_cfg)

    assert sorted(catalog.by_name) == ["web", "web-root"]
    assert catalog.by_name["web"].aliases == ("web-alt",)
    assert catalog.by_name["web-root"].aliases == ()
    assert rm.resolve_remote_machine_alias({}, "web-alt", ssh_config_path=ssh_cfg) == "web"
    assert rm.get_remote_machine({}, "web-root", ssh_config_path=ssh_cfg)["user"] == "root"


def test_given_single_explicit_machine_and_ssh_hosts_when_default_omitted_then_explicit_machine_remains_default(
    tmp_path,
):
    ssh_cfg = _write_ssh_config(
        tmp_path,
        """
Host extra-1
    HostName 192.0.2.50

Host extra-2
    HostName 192.0.2.51
""",
    )
    config = {
        "remote": {
            "machines": {
                "primary": {"host": "192.0.2.10", "user": "user"},
            }
        }
    }

    assert rm.resolve_remote_machine_alias(config, "", ssh_config_path=ssh_cfg) == "primary"


def test_given_configured_and_ssh_machines_when_list_machines_runs_then_aligned_plain_table_has_no_ansi(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    sock = None
    sock_dir = None
    control_line = ""
    if hasattr(socket, "AF_UNIX") and sys.platform != "win32":
        sock_dir = tempfile.TemporaryDirectory(prefix="ais-", dir="/tmp" if Path("/tmp").is_dir() else None)
        sock_path = Path(sock_dir.name) / "cm.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(sock_path))
        control_line = f"    ControlPath {sock_path}\n"
    try:
        _write_ssh_config(
            tmp_path,
            f"""
Host box b1
    HostName 192.0.2.10
    User dev
    Port 2222
{control_line}
Host lab lab-1
    HostName 192.0.2.20
    User ops
""",
        )
        config = {
            "remote": {
                "default": "box",
                "machines": {
                    "box": {"host": "192.0.2.10", "aliases": ["b0"]},
                    "broken": {"user": "nobody"},
                },
            }
        }

        code, stdout, stderr = run_cli(["ai", "list-machines"], config=config)
    finally:
        if sock is not None:
            sock.close()
        if sock_dir is not None:
            sock_dir.cleanup()

    assert code == 0, stderr
    assert "\x1b" not in stdout
    lines = stdout.strip().splitlines()
    assert lines[0].split() == ["NAME", "ALIASES", "HOST", "USER", "PORT", "SOURCE", "REACHABILITY"]
    assert any("box" in line and "b0, b1" in line and "config+ssh (default)" in line for line in lines[1:])
    assert any("lab" in line and "lab-1" in line and "ssh" in line for line in lines[1:])
    assert any("broken" in line and "unconfigured" in line for line in lines[1:])
    if sock is not None:
        assert any("box" in line and "connected" in line for line in lines[1:])


def test_given_configured_and_ssh_machines_when_list_machines_json_runs_then_emits_stable_schema(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _write_ssh_config(
        tmp_path,
        """
Host lab l1
    HostName 192.0.2.20
    User ops
    Port 2200
""",
    )
    config = {
        "remote": {
            "default": "prod",
            "machines": {
                "prod": {"host": "192.0.2.10", "user": "deploy", "aliases": ["shared"]},
                "staging": {"host": "192.0.2.11", "aliases": ["shared"]},
            },
        }
    }

    code_short, out_short, err_short = run_cli(["ai", "list-machines", "-j"], config=config)
    code_long, out_long, err_long = run_cli(["ai", "list-machines", "--json"], config=config)

    assert code_short == 0, err_short
    assert code_long == 0, err_long
    assert out_short == out_long
    payload = json.loads(out_short)
    assert payload["default"] == "prod"
    by_name = {item["name"]: item for item in payload["machines"]}
    assert set(by_name) == {"lab", "prod", "staging"}
    assert by_name["prod"]["default"] is True
    assert by_name["prod"]["source"] == "config"
    assert by_name["lab"]["aliases"] == ["l1"]
    assert by_name["lab"]["port"] == 2200
    assert by_name["lab"]["source"] == "ssh"
    assert len(payload["conflicts"]) == 1
    assert payload["conflicts"][0]["alias"] == "shared"
    assert payload["conflicts"][0]["kind"] == "conflict"


def test_given_no_machines_when_list_machines_runs_then_handles_empty_plain_and_json(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    code_plain, out_plain, err_plain = run_cli(["ai", "list-machines"], config={})
    code_json, out_json, err_json = run_cli(["ai", "list-machines", "-j"], config={})

    assert code_plain == 0, err_plain
    assert "No remote machines configured or discovered" in out_plain + err_plain
    assert code_json == 0, err_json
    assert json.loads(out_json) == {"default": "", "machines": [], "conflicts": []}


def test_given_remote_launch_via_alias_when_host_line_emitted_then_records_machine_name_and_typed_alias(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AI_HOST", "host-a")
    _write_ssh_config(
        tmp_path,
        """
Host box b1 box-alt
    HostName 192.0.2.10
    User dev
""",
    )

    code, _out, err = run_cli(
        ["ai", "c", "1", "-R", "-m", "b1", "--project-prefix", "test", "--dry-run"],
        config={},
    )

    assert code == 0, err
    assert "launcher on host-a; session on box (alias b1, 192.0.2.10, aliases: b1, box-alt, remote)" in err


def test_given_unknown_machine_when_non_interactive_launch_fails_then_error_includes_grouped_table_and_suggestion(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _write_ssh_config(
        tmp_path,
        """
Host box b1
    HostName 192.0.2.10
    User dev
""",
    )
    config = {
        "remote": {
            "default": "fw",
            "machines": {"fw": {"host": "framework.example.com", "aliases": ["frame"]}},
        }
    }

    code, _out, err = run_cli(["ai", "c", "1", "-R", "-m", "bxo"], config=config)

    assert code == 1
    assert "Remote machine 'bxo' is not configured. Configured aliases: box, fw" in err
    assert "Did you mean: box?" in err
    assert "NAME" in err and "ALIASES" in err
    assert "b1" in err and "frame" in err


def test_given_unknown_machine_on_arrow_terminal_when_user_navigates_and_presses_enter_then_selects_highlighted_machine(
    tmp_path,
):
    config = {
        "remote": {
            "machines": {
                "alpha": {"host": "192.0.2.10"},
                "beta": {"host": "192.0.2.20", "aliases": ["b2"]},
                "gamma": {"host": "192.0.2.30"},
            }
        }
    }
    catalog = rm.build_machine_catalog(config, ssh_config_path=tmp_path / "missing")
    io, recorded = _fake_picker_io(
        terminal=True,
        supports_arrows=True,
        keys=[chr(27) + "[B", chr(27) + "[B", chr(27) + "[A", "\r"],
    )

    picked = rm.pick_machine_interactive("bet", catalog, suggestions=("beta",), io=io)

    assert picked is not None
    machine, alias = picked
    assert machine.name == "beta"
    assert alias == "beta"
    assert recorded["tables"] and "b2" in recorded["tables"][0]
    assert any("Did you mean: beta?" in line for line in recorded["says"])


@pytest.mark.parametrize(
    ("keys", "raise_on_key"),
    [
        (["q"], None),
        ([chr(27)], None),
        (["\x03"], None),
        ([], KeyboardInterrupt),
    ],
)
def test_given_unknown_machine_on_arrow_terminal_when_user_cancels_then_returns_none(tmp_path, keys, raise_on_key):
    config = {"remote": {"machines": {"alpha": {"host": "192.0.2.10"}}}}
    catalog = rm.build_machine_catalog(config, ssh_config_path=tmp_path / "missing")
    io, _ = _fake_picker_io(terminal=True, supports_arrows=True, keys=keys, raise_on_key=raise_on_key)

    assert rm.pick_machine_interactive("alpa", catalog, io=io) is None


def test_given_unknown_machine_on_arrow_terminal_when_user_switches_to_typed_entry_then_alias_selection_succeeds(
    tmp_path,
):
    config = {
        "remote": {
            "machines": {
                "alpha": {"host": "192.0.2.10"},
                "beta": {"host": "192.0.2.20", "aliases": ["b2"]},
            }
        }
    }
    catalog = rm.build_machine_catalog(config, ssh_config_path=tmp_path / "missing")
    io, _ = _fake_picker_io(terminal=True, supports_arrows=True, keys=["/"], lines=["b2"])

    picked = rm.pick_machine_interactive("typo", catalog, io=io)

    assert picked is not None
    assert picked[0].name == "beta"
    assert picked[1] == "b2"


def test_given_unknown_machine_on_typed_terminal_when_invalid_entry_given_then_reasks_until_valid(tmp_path):
    config = {
        "remote": {
            "machines": {
                "alpha": {"host": "192.0.2.10"},
                "beta": {"host": "192.0.2.20", "aliases": ["b2"]},
            }
        }
    }
    catalog = rm.build_machine_catalog(config, ssh_config_path=tmp_path / "missing")
    io, recorded = _fake_picker_io(terminal=True, supports_arrows=False, lines=["nope", "99", "2"])

    picked = rm.pick_machine_interactive("typo", catalog, io=io)

    assert picked is not None
    assert picked[0].name == "beta"
    assert len(recorded["prompts"]) == 3
    assert any("Unknown selection 'nope'" in line for line in recorded["says"])
    assert any("Unknown selection '99'" in line for line in recorded["says"])


@pytest.mark.parametrize(
    ("lines", "raise_on_line"),
    [
        ([""], None),
        (["q"], None),
        (["cancel"], None),
        ([None], None),
        ([], KeyboardInterrupt),
    ],
)
def test_given_unknown_machine_on_typed_terminal_when_user_cancels_then_returns_none(tmp_path, lines, raise_on_line):
    config = {"remote": {"machines": {"alpha": {"host": "192.0.2.10"}}}}
    catalog = rm.build_machine_catalog(config, ssh_config_path=tmp_path / "missing")
    io, _ = _fake_picker_io(terminal=True, supports_arrows=False, lines=lines, raise_on_line=raise_on_line)

    assert rm.pick_machine_interactive("typo", catalog, io=io) is None


@pytest.mark.parametrize("engine", ["c", "g", "cx", "p"])
def test_given_unknown_machine_on_interactive_launch_when_user_picks_machine_then_launch_completes_in_one_command(
    tmp_path, monkeypatch, interactive_terminal, engine
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AI_HOST", "host-a")
    _write_ssh_config(
        tmp_path,
        """
Host box b1
    HostName 192.0.2.10
    User dev
""",
    )
    io, _ = _fake_picker_io(terminal=True, supports_arrows=False, lines=["b1"])

    with (
        patch("ai_cli.remote_machines.default_picker_io", return_value=io),
        patch("shutil.which", return_value="/usr/bin/tool"),
    ):
        code, _out, err = run_cli(
            ["ai", engine, "1", "-R", "-m", "bxo", "--project-prefix", "test", "--dry-run"],
            config={},
        )

    assert code == 0, err
    assert "launcher on host-a; session on box (alias b1, 192.0.2.10, aliases: b1, remote)" in err


def test_given_unknown_machine_on_interactive_launch_when_user_cancels_then_exits_130_without_launching(
    tmp_path, monkeypatch, interactive_terminal
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    config = {"remote": {"machines": {"box": {"host": "192.0.2.10", "transport": "ssh"}}}}
    io, _ = _fake_picker_io(terminal=True, supports_arrows=False, lines=["q"])

    with (
        patch("ai_cli.remote_machines.default_picker_io", return_value=io),
        patch("ai_cli.transport.run_ssh_with_reconnect") as runner,
    ):
        code, _out, err = run_cli(
            ["ai", "c", "1", "-R", "-m", "bxo", "--project-prefix", "test"],
            config=config,
        )

    assert code == 130
    assert "cancelled" in err.lower()
    runner.assert_not_called()


def test_given_unknown_alias_on_interactive_ssh_when_user_picks_machine_then_execs_selected_machine(
    tmp_path, monkeypatch, interactive_terminal, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _write_ssh_config(
        tmp_path,
        """
Host box b1
    HostName 192.0.2.10
    User dev
    Port 2222
""",
    )
    io, _ = _fake_picker_io(terminal=True, supports_arrows=False, lines=["1"])

    with (
        patch("sys.argv", ["ai", "ssh", "bxo"]),
        patch("ai_cli.config.load_config", return_value={}),
        patch("ai_cli.remote_machines.default_picker_io", return_value=io),
        patch("ai_cli.main.sys.platform", "linux"),
        patch("ai_cli.main.shutil.which", return_value="/usr/bin/ssh"),
        patch("ai_cli.main.os.execvp", side_effect=SystemExit(0)) as mock_exec,
        pytest.raises(SystemExit) as exc_info,
    ):
        cli()

    capsys.readouterr()
    assert exc_info.value.code == 0
    mock_exec.assert_called_once_with("ssh", ["ssh", "-p", "2222", "dev@192.0.2.10"])
