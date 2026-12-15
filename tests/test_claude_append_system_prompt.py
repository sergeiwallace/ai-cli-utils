from __future__ import annotations

import json
import shlex
import tomllib
from pathlib import Path

import pytest

from ai_cli import codex_session, config, session_script
from ai_cli.session_launch import claude_resume as launch_claude_resume
from ai_cli.session_launch import engine_command as launch_engine_command

FLAG = "--append-system-prompt-file"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.setenv("APPDATA", str(cfg))
    monkeypatch.setattr(launch_engine_command, "_is_root", lambda: False)
    monkeypatch.setattr(launch_claude_resume, "_pick_with_archive_restore", lambda *_a, **_kw: (None, None))
    monkeypatch.setattr(codex_session, "exclusive_process_flags", list)
    monkeypatch.setattr(codex_session, "find_thread", lambda _name: None)
    return home


def _write_config(text: str) -> None:
    path = Path(config.config_file_text())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_prompt(home: Path) -> Path:
    prompt = home / ".claude" / "system-prompt-append.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("Act without asking first.\n", encoding="utf-8")
    return prompt


def _bare_claude(extra_args: list[str] | None = None) -> list[str]:
    return launch_engine_command._bare_engine_command("c", "myproject-agent", Path.cwd(), None, "", extra_args or [])


def _claude_script(claude_args: list[str] | None = None) -> str:
    return session_script.get_engine_script(
        "c", "myproject-agent", "c-myproject-agent", "c-myproject-", "myproject", claude_args=claude_args
    )


def _flag_values(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == FLAG]


def test_given_a_configured_file_that_exists_when_launching_claude_then_argv_appends_its_absolute_path(home):
    prompt = _write_prompt(home)
    _write_config('[claude]\nappend_system_prompt_file = "~/.claude/system-prompt-append.md"\n')

    assert _flag_values(_bare_claude()) == [str(prompt)]
    script = _claude_script()
    expected = f"{FLAG} {shlex.quote(str(prompt))}"
    launch_lines = [line for line in script.splitlines() if "run_agent claude $claude_perms_flag" in line]
    assert launch_lines
    assert all(expected in line for line in launch_lines)


def test_given_the_shipped_template_and_the_default_file_when_launching_claude_then_the_flag_is_on_by_default(home):
    prompt = _write_prompt(home)
    _write_config(config.DEFAULT_CONFIG)

    assert '# append_system_prompt_file = "~/.claude/system-prompt-append.md"' in config.DEFAULT_CONFIG
    assert "\n[claude]\n" in config.DEFAULT_CONFIG
    assert tomllib.loads(config.DEFAULT_CONFIG).get("claude", {}) == {}
    assert _flag_values(_bare_claude()) == [str(prompt)]


@pytest.mark.parametrize("value", ['""', "false"])
def test_given_the_key_empty_or_disabled_when_launching_claude_then_no_flag_is_added(home, capsys, value):
    _write_prompt(home)
    _write_config(f"[claude]\nappend_system_prompt_file = {value}\n")

    assert FLAG not in _bare_claude()
    assert FLAG not in _claude_script()
    assert capsys.readouterr().err == ""


def test_given_a_configured_file_that_is_missing_when_launching_claude_then_no_flag_and_one_warning(home, capsys):
    missing = home / "nowhere" / "prompt.md"
    _write_config(f"[claude]\nappend_system_prompt_file = {json.dumps(str(missing))}\n")

    argv = _bare_claude()

    assert FLAG not in argv
    assert argv[0] == "claude"
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert str(missing) in err_lines[0]


def test_given_no_claude_key_and_no_default_file_when_launching_claude_then_no_flag_and_no_warning(home, capsys):
    _write_config(config.DEFAULT_CONFIG)

    assert FLAG not in _bare_claude()
    assert FLAG not in _claude_script()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "user_args",
    [
        [FLAG, "/tmp/mine.md"],
        [f"{FLAG}=/tmp/mine.md"],
        ["--append-system-prompt", "be brief"],
        ["--append-system-prompt=be brief"],
    ],
)
def test_given_a_user_supplied_append_flag_when_launching_claude_then_no_second_one_is_added(home, user_args):
    prompt = _write_prompt(home)
    _write_config('[claude]\nappend_system_prompt_file = "~/.claude/system-prompt-append.md"\n')

    argv = _bare_claude(list(user_args))
    script = _claude_script(list(user_args))

    assert str(prompt) not in argv
    assert argv[-len(user_args) :] == user_args
    assert str(prompt) not in script


def test_given_a_configured_file_that_exists_when_launching_codex_then_no_flag_is_added(home):
    _write_prompt(home)
    _write_config('[claude]\nappend_system_prompt_file = "~/.claude/system-prompt-append.md"\n')

    argv = launch_engine_command._bare_engine_command("cx", "myproject-agent", Path.cwd(), None, "", [])
    script = session_script.get_engine_script(
        "cx", "myproject-agent", "cx-myproject-agent", "cx-myproject-", "myproject"
    )

    assert argv[0] == "codex"
    assert FLAG not in argv
    assert FLAG not in script
