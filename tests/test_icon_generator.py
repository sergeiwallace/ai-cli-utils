"""Tests for ai_cli.icon_generator — runtime Pillow icon generation + Dynamic Profile."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli.icon_generator import (
    _hex_to_iterm2_color,
    _hex_to_rgb,
    _rgb_to_hex,
    cleanup_session_files,
    compute_contrast_tint,
    generate_dynamic_profile,
    generate_session_icon,
)

# ---------------------------------------------------------------------------
# Color math
# ---------------------------------------------------------------------------


def test_given_hex_and_rgb_colours_when_converted_then_each_maps_both_ways():
    rows = [("#e74c3c", (231, 76, 60)), ("#000000", (0, 0, 0)), ("#ffffff", (255, 255, 255))]
    wrong = [
        (h, _hex_to_rgb(h), _rgb_to_hex(*rgb)) for h, rgb in rows if (_hex_to_rgb(h), _rgb_to_hex(*rgb)) != (rgb, h)
    ]
    assert wrong == []
    assert _hex_to_rgb("e74c3c") == (231, 76, 60)
    assert _hex_to_rgb("#fff") == (255, 255, 255)


def test_given_tab_colours_when_computing_the_contrast_tint_then_it_is_a_stable_opposite():
    """A dark tab gets a bright tint, a light one a dark tint, a purple one not purple;
    the result is a #rrggbb string, with or without the input's hash, and deterministic."""

    def luminance(hex_colour):
        return sum(_hex_to_rgb(hex_colour)) / 3

    tint = compute_contrast_tint("#5e35b1")
    assert tint.startswith("#") and len(tint) == 7
    assert tint != "#5e35b1"
    assert compute_contrast_tint("5e35b1") == tint
    assert compute_contrast_tint("#e74c3c") == compute_contrast_tint("#e74c3c")
    assert luminance(compute_contrast_tint("#0d0d1f")) > 150
    assert luminance(compute_contrast_tint("#f5f5f5")) < 100


def test_given_a_hex_colour_when_converted_for_iterm2_then_components_are_srgb_fractions():
    red = _hex_to_iterm2_color("#ff0000")
    assert red["Red Component"] == pytest.approx(1.0, abs=0.01)
    assert red["Green Component"] == pytest.approx(0.0, abs=0.01)
    assert red["Blue Component"] == pytest.approx(0.0, abs=0.01)
    other = _hex_to_iterm2_color("#4080c0")
    assert all(0.0 <= other[key] <= 1.0 for key in ("Red Component", "Green Component", "Blue Component"))
    assert (other["Alpha Component"], other["Color Space"]) == (1.0, "sRGB")


# ---------------------------------------------------------------------------
# Dynamic Profile generation
# ---------------------------------------------------------------------------


class TestGenerateDynamicProfile:
    def test_given_a_session_when_generating_its_profile_then_one_named_inheriting_tab_coloured_file_is_written(
        self, tmp_path
    ):
        """Re-running rewrites the same file (deterministic Guid, no .tmp left behind).
        Icon: 2 must be explicit because iTerm2 does not reliably inherit it, and without a
        VS Code authority the profile omits Semantic History so Default's applies."""
        wrong = []
        for engine, colour in (("cc", "#ff0000"), ("agy", "#2ecc71")):
            out_dir = tmp_path / engine
            out_dir.mkdir()
            with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=out_dir):
                out = generate_dynamic_profile("test-session", colour, engine)
                again = generate_dynamic_profile("test-session", colour, engine)
            profile = json.loads(out.read_text())["Profiles"][0]
            got = {
                "files": sorted(p.name for p in out_dir.iterdir()),
                "same path": out == again,
                "Name": profile["Name"],
                "Guid": profile["Guid"],
                "parent": profile["Dynamic Profile Parent Name"],
                "Use Tab Color": profile["Use Tab Color"],
                "Title Components": profile["Title Components"],
                "Icon": profile["Icon"],
                "semantic history": "Semantic History" in profile,
                "tab colour": profile["Tab Color"] == _hex_to_iterm2_color(colour),
            }
            expected = {
                "files": ["ai-cli-session-test-session.json"],
                "same path": True,
                "Name": "ai-cli:test-session",
                "Guid": "ai-cli-test-session",
                "parent": "Default",
                "Use Tab Color": True,
                "Title Components": 1,
                "Icon": 2,
                "semantic history": False,
                "tab colour": True,
            }
            if got != expected:
                wrong.append((engine, got))
        assert wrong == []

    def test_given_remote_authority_when_generating_profile_then_adds_remote_open_command(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile(
                "test-session",
                "#5e35b1",
                "cc",
                vscode_authority="framework",
            )

        semantic_history = json.loads(out.read_text())["Profiles"][0]["Semantic History"]
        assert semantic_history == {
            "action": "command",
            "text": "ai internal open-vscode-remote framework '\\1' '\\2'",
        }

    def test_given_an_icon_path_when_generating_then_only_an_existing_icon_is_referenced(self, tmp_path):
        icon = tmp_path / "test-session.png"
        icon.write_bytes(b"fake")
        rows = [(icon, str(icon)), (tmp_path / "nope.png", None), (None, None)]
        wrong = []
        for icon_path, expected in rows:
            with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
                out = generate_dynamic_profile("test-session", "#5e35b1", "cc", icon_path=icon_path)
            got = json.loads(out.read_text())["Profiles"][0].get("Custom Icon Path")
            if got != expected:
                wrong.append((icon_path, got))
        assert wrong == []

    def test_custom_base_profile_override(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc", base_profile="MyCustomBase")
        data = json.loads(out.read_text())
        assert data["Profiles"][0]["Dynamic Profile Parent Name"] == "MyCustomBase"

    def test_background_color_included_when_provided(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc", background_hex="#0d0d1f")
        data = json.loads(out.read_text())
        assert "Background Color" in data["Profiles"][0]

    def test_shift_enter_binding_keeps_the_serialization_iterm2_exports(self, tmp_path):
        # These five fields are what iTerm2 itself wrote when the binding was still
        # shipped as an .itermkeymap asset, so they are copied rather than invented:
        # Action 10 = send escape sequence, and the 3-part keystroke key is
        # character-modifiers-virtualkeycode (0xd = CR, 0x20000 = Shift, 0x24 = Return).
        # Cmd+Backspace arrives as a bare DEL unmapped; Action 11 (KEY_ACTION_HEX_CODE) sends
        # 0x15, readline's discard-to-line-start, where Action 10 would prepend ESC. Both
        # bindings share one dict because iTerm2 replaces the whole "Keyboard Map" on reload,
        # and they live under "Keyboard Map": "Key Mappings" is the .itermkeymap export
        # container, which iTerm2 parses happily in a profile and then ignores.
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        profile = json.loads(out.read_text())["Profiles"][0]
        assert "Key Mappings" not in profile
        assert profile["Keyboard Map"] == {
            "0xd-0x20000-0x24": {
                "Version": 2,
                "Apply Mode": 0,
                "Action": 10,
                "Text": "[13;2u",
                "Escaping": 2,
            },
            "0x7f-0x100000-0x33": {
                "Version": 2,
                "Apply Mode": 0,
                "Action": 11,
                "Text": "0x15",
            },
        }

    def test_given_generated_profile_when_written_then_option_keys_send_esc_plus(self, tmp_path):
        """Pin iTerm2's Esc+ enum value (2) for both Option keys so word-skip works automatically."""
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        profile = json.loads(out.read_text())["Profiles"][0]
        assert profile["Option Key Sends"] == 2
        assert profile["Right Option Key Sends"] == 2

    def test_temp_write_never_visible_inside_the_watched_directory(self, tmp_path):
        """iTerm2's `reallyReloadDynamicProfiles` (sources/Settings/Profiles/
        iTermDynamicProfileManager.m) re-enumerates and re-parses EVERY non-dotfile,
        non-tilde-suffixed entry in the watched DynamicProfiles dir on ANY
        filesystem event — there is no ``.json``/``.tmp`` extension filter. An earlier
        "atomic write" fix wrote its temp file with ``dir=out_path.parent``, i.e.
        inside this exact watched directory, so iTerm2 can still observe and attempt
        to parse the ephemeral ``*.json.tmp`` artifact — producing "no such file"
        (renamed away before iTerm2 opens it), "invalid JSON" (caught mid-write), or
        "Two dynamic profiles have the same Guid" (both the temp file and the final
        file it's about to replace are momentarily valid and share the deterministic
        Guid). The watched directory must never show ANY filename other than the
        final canonical one, even transiently.
        """
        import os
        import threading
        import time

        watched_dir = tmp_path / "DynamicProfiles"
        watched_dir.mkdir()
        expected_name = "ai-cli-session-race-session.json"

        stray_names: set = set()
        stop = threading.Event()

        def poll():
            while not stop.is_set():
                try:
                    for entry in watched_dir.iterdir():
                        name = entry.name
                        if name != expected_name:
                            stray_names.add(name)
                except FileNotFoundError:
                    pass
                time.sleep(0.0005)

        real_replace = os.replace

        def slow_replace(src, dst, *a, **kw):
            # Deterministically widen the real race window instead of relying on
            # incidental machine speed to expose it.
            time.sleep(0.05)
            return real_replace(src, dst, *a, **kw)

        poller = threading.Thread(target=poll, daemon=True)
        poller.start()
        try:
            with (
                patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=watched_dir),
                patch("os.replace", side_effect=slow_replace),
            ):
                out = generate_dynamic_profile("race-session", "#5e35b1", "cc")
        finally:
            stop.set()
            poller.join(timeout=2)

        assert stray_names == set(), (
            f"Watched DynamicProfiles dir showed stray file(s) {stray_names} during "
            "generation — iTerm2's directory-wide reload has no .tmp/extension "
            "filter, so any transient file here risks the 'invalid JSON' / 'no such "
            "file' / duplicate-Guid errors."
        )
        assert out.name == expected_name
        assert json.loads(out.read_text())["Profiles"][0]["Guid"] == "ai-cli-race-session"


# ---------------------------------------------------------------------------
# Icon generation (Pillow)
# ---------------------------------------------------------------------------


class TestGenerateSessionIcon:
    def test_returns_none_when_pillow_unavailable(self, tmp_path):
        with (
            patch("ai_cli.icon_generator._PILLOW_AVAILABLE", False),
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is None

    def test_given_a_source_logo_when_generating_then_a_128px_rgba_png_named_for_the_session_is_written(self, tmp_path):
        from PIL import Image

        logo_path = tmp_path / "claude-logo.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 200)).save(logo_path)
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is not None
        assert result.name == "test-session.png"
        img = Image.open(result)
        assert (img.format, img.mode, img.size) == ("PNG", "RGBA", (128, 128))

    def test_returns_none_when_no_source_logo(self, tmp_path):
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=None),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is None

    def test_given_tab_and_icon_colours_when_generating_then_the_tint_is_explicit_then_contrast_then_brand(
        self, tmp_path
    ):
        from PIL import Image

        logo_path = tmp_path / "claude-logo.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 200)).save(logo_path)
        original = __import__("ai_cli.icon_generator", fromlist=["_tint_image"])._tint_image
        rows = [
            (("#5e35b1",), {}, compute_contrast_tint("#5e35b1")),
            ((None,), {}, "#da7756"),
            (("#5e35b1",), {"icon_color": "#ff0000"}, "#ff0000"),
        ]
        wrong = []
        for colour, kwargs, expected in rows:
            tint_used = []

            def capture(img, tint_hex, tint_used=tint_used):
                tint_used.append(tint_hex)
                return original(img, tint_hex)

            with (
                patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
                patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
                patch("ai_cli.icon_generator._tint_image", side_effect=capture),
            ):
                generate_session_icon("test-session", *colour, "cc", **kwargs)
            if tint_used[:1] != [expected]:
                wrong.append((colour, kwargs, tint_used))
        assert wrong == []


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


class TestCleanupSessionFiles:
    def test_given_session_files_when_cleaned_then_only_that_sessions_icon_and_profile_go(self, tmp_path):
        icon = tmp_path / "test-session.png"
        profile = tmp_path / "ai-cli-session-test-session.json"
        other = tmp_path / "other-session.png"
        for path in (icon, profile, other):
            path.write_bytes(b"x")
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
        ):
            cleanup_session_files("test-session")
            cleanup_session_files("nonexistent")  # nothing to remove must not raise
        assert sorted(p.name for p in tmp_path.iterdir()) == ["other-session.png"]


# ---------------------------------------------------------------------------
# ai internal cleanup-session-files CLI command
# ---------------------------------------------------------------------------


class TestCleanupSessionFilesCommand:
    def test_cleanup_session_files_internal_command(self, tmp_path):
        icon = tmp_path / "test-session.png"
        profile = tmp_path / "ai-cli-session-test-session.json"
        icon.write_bytes(b"x")
        profile.write_bytes(b"x")
        from ai_cli.main import cli

        with (
            patch("sys.argv", ["ai", "internal", "cleanup-session-files", "test-session"]),
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
            pytest.raises(SystemExit) as exc,
        ):
            cli()
        assert exc.value.code == 0
        assert not icon.exists()

    def test_cleanup_session_files_missing_arg_exits_1(self):
        from ai_cli.main import cli

        with patch("sys.argv", ["ai", "internal", "cleanup-session-files"]), pytest.raises(SystemExit) as exc:
            cli()
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# Cleanup — error handling paths
# ---------------------------------------------------------------------------


class TestCleanupSessionFilesErrors:
    def test_given_an_unlink_error_on_either_file_when_cleaning_then_nothing_raises(self, tmp_path):
        icon = tmp_path / "test-session.png"
        profile = tmp_path / "ai-cli-session-test-session.json"

        def failing_on(suffix):
            def fake_unlink(self_path, **kwargs):
                if self_path.name.endswith(suffix):
                    raise OSError("disk error")

            return fake_unlink

        for suffix in (".png", ".json"):
            icon.write_bytes(b"png")
            profile.write_bytes(b"json")
            with (
                patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
                patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
                patch.object(Path, "unlink", failing_on(suffix)),
            ):
                cleanup_session_files("test-session")


class TestSourceLogoPath:
    def test_when_unknown_session_type_then_returns_none(self):
        """line 78: unknown session_type has no filename in _SOURCE_LOGOS → returns None."""
        from ai_cli.icon_generator import _source_logo_path

        result = _source_logo_path("unknown_type_xyz")
        assert result is None
