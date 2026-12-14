"""Tests for ai_cli.layout — YAML layout system."""

import json
import runpy
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from pydantic import ValidationError

from ai_cli.layout import (
    Layout,
    Pane,
    PaneSplit,
    Tab,
    TabColors,
    _write_launch_script,
    cmd_layout_apply,
    cmd_layout_list,
    cmd_layout_profiles,
    cmd_layout_validate,
    generate_layout_profiles,
    load_layout,
    run_layout_command,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_layout(tmp_path: Path, name: str, data: dict) -> Path:
    p = tmp_path / f"{name}.yaml"
    p.write_text(yaml.dump(data))
    return p


_MINIMAL_LAYOUT = {
    "name": "test",
    "tabs": [
        {
            "name": "main",
            "session_type": "cc",
            "root": {"dir": "~", "command": "ai c 1"},
        }
    ],
}


# ---------------------------------------------------------------------------
# Schema validation
# ---------------------------------------------------------------------------


def test_given_invalid_layout_parts_when_validated_then_each_is_rejected():
    def tab(**fields):
        return {"name": "x", "root": {"dir": "~"}, **fields}

    rows = [
        ("vertical split without right", lambda: PaneSplit(direction="vertical", ratio=0.5)),
        ("horizontal split without bottom", lambda: PaneSplit(direction="horizontal", ratio=0.5)),
        ("unknown direction", lambda: PaneSplit(direction="diagonal", ratio=0.5, right=Pane())),
        ("empty tab name", lambda: Tab(name="", session_type="cc", root=Pane())),
        ("no tabs", lambda: Layout(name="empty", tabs=[])),
        ("bogus session type", lambda: Layout.model_validate({"name": "t", "tabs": [tab(session_type="bogus")]})),
        ("gemini session type", lambda: Layout.model_validate({"name": "t", "tabs": [tab(session_type="gemini")]})),
    ]
    accepted = []
    for label, build in rows:
        try:
            build()
        except ValidationError:
            continue
        accepted.append(label)
    assert accepted == []


def test_given_a_tab_with_only_a_name_and_root_when_validated_then_it_is_a_cc_tab_in_home():
    t = Tab(name="dev", root=Pane())
    assert (t.session_type, t.root.dir, t.root.command, t.root.split) == ("cc", "~", None, None)


# ---------------------------------------------------------------------------
# load_layout
# ---------------------------------------------------------------------------


def test_given_a_layout_file_without_a_name_when_loaded_then_the_file_stem_names_it(tmp_path):
    data = {k: v for k, v in _MINIMAL_LAYOUT.items() if k != "name"}
    _write_layout(tmp_path, "autoname", data)
    with patch("ai_cli.layout._layouts_dir", return_value=tmp_path):
        layout = load_layout("autoname")
    assert layout.name == "autoname"
    assert [t.name for t in layout.tabs] == ["main"]


def test_given_unusable_layout_files_when_loaded_then_each_raises_naming_the_problem(tmp_path):
    (tmp_path / "badyaml.yaml").write_text(":")
    (tmp_path / "alist.yaml").write_text("- item1\n- item2\n")
    _write_layout(tmp_path, "notabs", {"name": "notabs", "tabs": []})
    rows = [
        ("nonexistent", FileNotFoundError, "not found"),
        ("badyaml", ValueError, "Invalid YAML"),
        ("alist", ValueError, "YAML mapping"),
        ("notabs", ValueError, "Schema validation failed"),
    ]
    wrong = []
    with patch("ai_cli.layout._layouts_dir", return_value=tmp_path):
        for name, exc_type, fragment in rows:
            with pytest.raises(Exception) as exc:
                load_layout(name)
            if not (isinstance(exc.value, exc_type) and fragment in str(exc.value)):
                wrong.append((name, repr(exc.value)))
    assert wrong == []


# ---------------------------------------------------------------------------
# Profile generation
# ---------------------------------------------------------------------------


def _profile_dir(home: Path) -> Path:
    return home / "Library" / "Application Support" / "iTerm2" / "DynamicProfiles" / "ai-cli-generated"


def test_given_a_tab_per_session_type_when_generating_profiles_then_each_gets_one_default_parented_profile(
    tmp_path,
):
    session_types = ["cc", "agy", "shell", "chrome", "caffeinate", "ssh"]
    layout = Layout(name="multi", tabs=[Tab(name=f"t-{s}", session_type=s, root=Pane()) for s in session_types])
    icon_mock = MagicMock(return_value=None)
    with patch("pathlib.Path.home", return_value=tmp_path), patch("ai_cli.layout.generate_session_icon", icon_mock):
        paths = generate_layout_profiles(layout)

    assert paths == [_profile_dir(tmp_path) / f"layout-multi-t-{s}.json" for s in session_types]
    profiles = [json.loads(p.read_text())["Profiles"] for p in paths]
    assert all(len(p) == 1 for p in profiles)
    for stype, (profile,) in zip(session_types, profiles, strict=True):
        assert profile["Name"] == f"ai-cli-layout:multi:t-{stype}"
        assert profile["Guid"] == f"ai-cli-layout-multi-t-{stype}"
        assert profile["Dynamic Profile Parent Name"] == "Default"
        assert profile["Title Components"] == 1
        assert not {"Custom Icon Path", "Background Color", "Foreground Color"} & profile.keys()
    # generate_session_icon(session_key, tab_hex, session_type, icon_color)
    assert [c.args[2] for c in icon_mock.call_args_list] == session_types


def test_given_tab_colours_and_an_icon_when_generating_then_the_profile_carries_them(tmp_path):
    icon_file = tmp_path / "layout-test-main.png"
    icon_file.write_bytes(b"fake")
    colors = TabColors(tab_color="#ff0000", background="#111111", foreground="#ffffff")
    layout = Layout(name="test", tabs=[Tab(name="main", colors=colors, root=Pane())])
    with (
        patch("ai_cli.layout._dynamic_profile_dir", return_value=tmp_path),
        patch("ai_cli.layout.generate_session_icon", return_value=icon_file),
    ):
        (path,) = generate_layout_profiles(layout)
    profile = json.loads(path.read_text())["Profiles"][0]
    assert profile["Tab Color"]["Red Component"] == pytest.approx(1.0, abs=0.01)
    assert profile["Background Color"]["Red Component"] == pytest.approx(0x11 / 255, abs=0.01)
    assert profile["Foreground Color"]["Blue Component"] == pytest.approx(1.0, abs=0.01)
    assert profile["Custom Icon Path"] == str(icon_file)


# ---------------------------------------------------------------------------
# Launch script, run against a recording stand-in for the iTerm2 API
# ---------------------------------------------------------------------------


def _fake_iterm2(events: list) -> types.ModuleType:
    import asyncio

    class Session:
        def __init__(self, name):
            self.name = name

        async def async_set_profile_property(self, key, value):
            events.append((self.name, "profile", key, value))

        async def async_send_text(self, text):
            events.append((self.name, "send", text))

        async def async_split_pane(self, vertical, percent):
            events.append((self.name, "split", vertical, percent))
            return Session(f"{self.name}.{'right' if vertical else 'bottom'}")

    class FakeTab:
        def __init__(self, name):
            self.current_session = Session(name)

        @staticmethod
        async def async_invoke_function(tab, function, title):
            events.append((tab.current_session.name, function, title))

    class Window:
        def __init__(self):
            self.current_tab = FakeTab("s0")
            self.tabs = 1

        @staticmethod
        async def async_create(connection):
            return Window()

        async def async_create_tab(self, profile):
            events.append(("window", "create_tab", profile))
            self.tabs += 1
            return FakeTab(f"s{self.tabs - 1}")

    async def async_get_app(connection):
        return None

    module = types.ModuleType("iterm2")
    module.Window = Window
    module.Tab = FakeTab
    module.async_get_app = async_get_app
    module.run_until_complete = lambda main: asyncio.run(main(None))
    return module


# The script embeds expanded paths in Python string literals; a Windows path's
# backslashes would read as escapes, and the script drives iTerm2, which is macOS-only.
@pytest.mark.skipif(sys.platform == "win32", reason="iTerm2 launch scripts run on macOS only")
def test_given_split_panes_and_two_tabs_when_the_launch_script_runs_then_iterm2_gets_each_pane_and_tab(
    monkeypatch,
):
    layout = Layout(
        name="three",
        tabs=[
            Tab(
                name="dev",
                root=Pane(
                    dir="/work/a",
                    command="ai c 1",
                    split=PaneSplit(
                        direction="vertical",
                        ratio=0.65,
                        right=Pane(
                            dir="/work/b",
                            split=PaneSplit(
                                direction="horizontal",
                                ratio=0.5,
                                bottom=Pane(dir="/work/c", command="git log --format='%h'"),
                            ),
                        ),
                    ),
                ),
            ),
            Tab(name="logs", session_type="shell", root=Pane(dir="/work/d")),
        ],
    )
    events: list = []
    monkeypatch.setitem(sys.modules, "iterm2", _fake_iterm2(events))
    script = _write_launch_script(layout)
    try:
        assert script.suffix == ".py"
        runpy.run_path(str(script))
    finally:
        script.unlink(missing_ok=True)

    def cd(d):
        return f"cd {Path(d).expanduser()}\n"

    assert events == [
        ("s0", "profile", "Name", "dev"),
        ("s0", "iterm2.set_tab_title", "dev"),
        ("s0", "split", True, 65),
        ("s0", "send", cd("/work/a")),
        ("s0", "send", "ai c 1\n"),
        ("s0.right", "split", False, 50),
        ("s0.right", "send", cd("/work/b")),
        ("s0.right.bottom", "send", cd("/work/c")),
        ("s0.right.bottom", "send", "git log --format='%h'\n"),
        ("window", "create_tab", "ai-cli-layout:three:logs"),
        ("s1", "iterm2.set_tab_title", "logs"),
        ("s1", "send", cd("/work/d")),
    ]


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def test_given_layouts_dir_states_when_listing_then_each_is_reported_and_exits_0(tmp_path, capsys):
    listed = tmp_path / "listed"
    listed.mkdir()
    _write_layout(listed, "session-dev", _MINIMAL_LAYOUT)
    (listed / "bad.yaml").write_text(":")
    empty = tmp_path / "empty"
    empty.mkdir()
    rows = [
        (listed, ["session-dev", "[main]", "bad (invalid"]),
        (empty, ["No layout files"]),
        (tmp_path / "absent", ["No layouts directory"]),
    ]
    wrong = []
    for directory, fragments in rows:
        with patch("ai_cli.layout._layouts_dir", return_value=directory):
            rc = cmd_layout_list()
        out = capsys.readouterr().out
        if rc != 0 or not all(f in out for f in fragments):
            wrong.append((directory.name, rc, out))
    assert wrong == []


def test_given_a_missing_or_invalid_layout_when_validated_profiled_or_applied_then_each_exits_1_with_nothing_run(
    tmp_path, capsys
):
    _write_layout(tmp_path, "bad", {"name": "bad", "tabs": []})
    wrong = []
    with (
        patch("ai_cli.layout._layouts_dir", return_value=tmp_path),
        patch("ai_cli.layout.generate_layout_profiles") as generate,
        patch("subprocess.run") as run,
    ):
        for command in (cmd_layout_validate, cmd_layout_profiles, cmd_layout_apply):
            for name in ("nope", "bad"):
                rc = command(name)
                err = capsys.readouterr().err
                if rc != 1 or name not in err:
                    wrong.append((command.__name__, name, rc, err))
    assert wrong == []
    generate.assert_not_called()
    run.assert_not_called()


def test_given_layout_commands_when_run_through_ai_layout_then_each_does_its_job_and_exits_0(tmp_path, capsys):
    from ai_cli.main import cli

    _write_layout(tmp_path, "myapp", _MINIMAL_LAYOUT)
    rows = [
        (["list"], "myapp [main]", False),
        (["validate", "myapp"], "'myapp' is valid", False),
        (["profiles", "myapp"], "Regenerated 1 profile(s) for 'myapp'", False),
        (["myapp"], "", True),
    ]
    wrong = []
    for args, fragment, applies in rows:
        with (
            patch("sys.argv", ["ai", "layout", *args]),
            patch("ai_cli.layout._layouts_dir", return_value=tmp_path),
            patch("ai_cli.layout._dynamic_profile_dir", return_value=tmp_path),
            patch("ai_cli.layout.generate_session_icon", return_value=None),
            patch("subprocess.run", return_value=MagicMock(returncode=0)) as run,
            pytest.raises(SystemExit) as exc,
        ):
            cli()
        out = capsys.readouterr().out
        ran_script = run.called and run.call_args.args[0][0] == sys.executable
        if exc.value.code != 0 or fragment not in out or ran_script is not applies:
            wrong.append((args, exc.value.code, out))
    assert wrong == []
    assert (tmp_path / "layout-test-main.json").exists()


def test_given_incomplete_layout_args_when_dispatched_then_each_exits_1():
    rows = [[], ["validate"], ["profiles"]]
    assert [args for args in rows if run_layout_command(args) != 1] == []
