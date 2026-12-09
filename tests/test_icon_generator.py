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


class TestHexToRgb:
    def test_six_digit_hex(self):
        assert _hex_to_rgb("#e74c3c") == (231, 76, 60)

    def test_without_hash(self):
        assert _hex_to_rgb("e74c3c") == (231, 76, 60)

    def test_three_digit_expands(self):
        assert _hex_to_rgb("#fff") == (255, 255, 255)

    def test_black(self):
        assert _hex_to_rgb("#000000") == (0, 0, 0)

    def test_white(self):
        assert _hex_to_rgb("#ffffff") == (255, 255, 255)


class TestRgbToHex:
    def test_produces_lowercase_hash_string(self):
        assert _rgb_to_hex(231, 76, 60) == "#e74c3c"

    def test_black(self):
        assert _rgb_to_hex(0, 0, 0) == "#000000"

    def test_white(self):
        assert _rgb_to_hex(255, 255, 255) == "#ffffff"


class TestComputeContrastTint:
    def test_returns_hex_string(self):
        tint = compute_contrast_tint("#5e35b1")
        assert tint.startswith("#")
        assert len(tint) == 7

    def test_dark_background_gives_bright_tint(self):
        tint = compute_contrast_tint("#0d0d1f")  # very dark
        r, g, b = _hex_to_rgb(tint)
        # Bright tint should have high average luminance
        avg = (r + g + b) / 3
        assert avg > 150

    def test_light_background_gives_dark_tint(self):
        tint = compute_contrast_tint("#f5f5f5")  # very light
        r, g, b = _hex_to_rgb(tint)
        avg = (r + g + b) / 3
        assert avg < 100

    def test_complementary_hue_differs_from_input(self):
        # Purple tab → tint should not be purple (should be greenish)
        tint = compute_contrast_tint("#5e35b1")  # purple
        assert tint != "#5e35b1"

    def test_deterministic(self):
        assert compute_contrast_tint("#e74c3c") == compute_contrast_tint("#e74c3c")

    def test_works_without_hash_prefix(self):
        tint = compute_contrast_tint("5e35b1")
        assert tint.startswith("#") and len(tint) == 7


class TestHexToIterm2Color:
    def test_red_component(self):
        result = _hex_to_iterm2_color("#ff0000")
        assert result["Red Component"] == pytest.approx(1.0, abs=0.01)
        assert result["Green Component"] == pytest.approx(0.0, abs=0.01)
        assert result["Blue Component"] == pytest.approx(0.0, abs=0.01)

    def test_alpha_always_1(self):
        assert _hex_to_iterm2_color("#aabbcc")["Alpha Component"] == 1.0

    def test_color_space_srgb(self):
        assert _hex_to_iterm2_color("#aabbcc")["Color Space"] == "sRGB"

    def test_components_in_0_1_range(self):
        result = _hex_to_iterm2_color("#4080c0")
        for key in ("Red Component", "Green Component", "Blue Component"):
            assert 0.0 <= result[key] <= 1.0


# ---------------------------------------------------------------------------
# Dynamic Profile generation
# ---------------------------------------------------------------------------


class TestGenerateDynamicProfile:
    def test_creates_json_file(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        assert out.exists()
        assert out.suffix == ".json"
        assert out.name == "ai-cli-session-test-session.json"

    def test_profile_name_is_ai_cli_session(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        data = json.loads(out.read_text())
        assert data["Profiles"][0]["Name"] == "ai-cli:test-session"

    def test_guid_is_deterministic(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out1 = generate_dynamic_profile("test-session", "#5e35b1", "cc")
            out2 = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        d1 = json.loads(out1.read_text())
        d2 = json.loads(out2.read_text())
        assert d1["Profiles"][0]["Guid"] == d2["Profiles"][0]["Guid"] == "ai-cli-test-session"

    def test_inherits_from_default_for_cc(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        data = json.loads(out.read_text())
        assert data["Profiles"][0]["Dynamic Profile Parent Name"] == "Default"

    def test_given_agy_when_generating_profile_then_inherits_default(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#2ecc71", "agy")
        data = json.loads(out.read_text())
        assert data["Profiles"][0]["Dynamic Profile Parent Name"] == "Default"

    def test_given_no_authority_when_generating_profile_then_omits_semantic_history(self, tmp_path):
        # The generator no longer injects a Semantic History command — file opening
        # is handled by the macOS default app (VS Code), set via LaunchServices.
        # Profiles omit the key so they inherit Default's "Open with default app".
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        assert "Semantic History" not in json.loads(out.read_text())["Profiles"][0]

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

    def test_tab_color_set_in_profile(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#ff0000", "cc")
        data = json.loads(out.read_text())
        profile = data["Profiles"][0]
        assert "Tab Color" in profile
        assert profile["Tab Color"]["Red Component"] == pytest.approx(1.0, abs=0.01)

    def test_use_tab_color_true(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        data = json.loads(out.read_text())
        assert data["Profiles"][0]["Use Tab Color"] is True

    def test_title_components_set_to_session_name(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        data = json.loads(out.read_text())
        profile = data["Profiles"][0]
        # Title Components: 1 = session name only ("Name" dropdown option)
        assert profile["Title Components"] == 1

    def test_icon_path_included_when_provided(self, tmp_path):
        icon = tmp_path / "test-session.png"
        icon.write_bytes(b"fake")
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc", icon_path=icon)
        data = json.loads(out.read_text())
        assert data["Profiles"][0]["Custom Icon Path"] == str(icon)

    def test_icon_path_omitted_when_missing(self, tmp_path):
        missing = tmp_path / "nope.png"
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc", icon_path=missing)
        data = json.loads(out.read_text())
        assert "Custom Icon Path" not in data["Profiles"][0]

    def test_icon_path_omitted_when_none(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc", icon_path=None)
        data = json.loads(out.read_text())
        assert "Custom Icon Path" not in data["Profiles"][0]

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

    def test_icon_mode_explicitly_set(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        data = json.loads(out.read_text())
        # Icon: 2 must be explicit — iTerm2 does not reliably inherit it from parent profiles
        assert data["Profiles"][0]["Icon"] == 2

    def test_shift_enter_key_mapping_injected(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        data = json.loads(out.read_text())
        key_maps = data["Profiles"][0]["Keyboard Map"]
        binding = key_maps["0xd-0x20000-0x24"]
        assert binding["Action"] == 10
        assert binding["Text"] == "[13;2u"

    def test_key_bindings_filed_under_keyboard_map_not_key_mappings(self, tmp_path):
        # A profile's bindings live under "Keyboard Map". "Key Mappings"
        # is the container of a standalone .itermkeymap EXPORT file, not a profile key:
        # iTerm2 parses such a profile happily and ignores the bindings, so Shift+Enter
        # silently did nothing in every generated session. Measured on iTerm2 3.7.3 —
        # under "Key Mappings", four bindings across three keystroke serializations all
        # emitted the unbound byte. Nothing else in the suite would catch a revert,
        # because the wrong key name is still valid JSON in a valid profile.
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        profile = json.loads(out.read_text())["Profiles"][0]
        assert "Keyboard Map" in profile
        assert "Key Mappings" not in profile

    def test_shift_enter_binding_keeps_the_serialization_iterm2_exports(self, tmp_path):
        # These five fields are what iTerm2 itself wrote when the binding was still
        # shipped as an .itermkeymap asset, so they are copied rather than invented:
        # Action 10 = send escape sequence, and the 3-part keystroke key is
        # character-modifiers-virtualkeycode (0xd = CR, 0x20000 = Shift, 0x24 = Return).
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        profile = json.loads(out.read_text())["Profiles"][0]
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

    def test_cmd_backspace_sends_the_line_discard_control_byte(self, tmp_path):
        # Cmd+Backspace has no terminal encoding on macOS -- Cmd is consumed by the app
        # layer, so unmapped the key arrives as a bare DEL and erases one character. The
        # emulator is the only layer that can turn it into a line-editor control, which
        # is why this is a profile binding and not a tmux or agent setting.
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        binding = json.loads(out.read_text())["Profiles"][0]["Keyboard Map"]["0x7f-0x100000-0x33"]
        # 11 is KEY_ACTION_HEX_CODE, read from iTerm2's own iTermKeyBindingAction.h.
        # Action 10 (escape sequence) would prepend ESC and produce a sequence no line
        # editor binds, so the action number is load-bearing, not incidental.
        assert binding["Action"] == 11
        assert binding["Text"] == "0x15"  # Ctrl+U, readline's discard-to-line-start
        assert "Escaping" not in binding  # escaping applies to text, not to a hex code

    def test_both_key_bindings_coexist_in_one_keyboard_map(self, tmp_path):
        # iTerm2 replaces the whole "Keyboard Map" dict when it reloads a dynamic
        # profile, so a second binding added as its own dict -- or a profile carrying two
        # "Keyboard Map" keys -- silently drops one of them. They must share one dict.
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        key_maps = json.loads(out.read_text())["Profiles"][0]["Keyboard Map"]
        assert set(key_maps) == {"0xd-0x20000-0x24", "0x7f-0x100000-0x33"}

    def test_given_generated_profile_when_written_then_option_keys_send_esc_plus(self, tmp_path):
        """Pin iTerm2's Esc+ enum value (2) for both Option keys so word-skip works automatically."""
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        profile = json.loads(out.read_text())["Profiles"][0]
        assert profile["Option Key Sends"] == 2
        assert profile["Right Option Key Sends"] == 2

    def test_write_is_atomic_no_tmp_files_left(self, tmp_path):
        # Atomic write must not leave .json.tmp files behind.
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            generate_dynamic_profile("test-session", "#5e35b1", "cc")
        leftovers = list(tmp_path.glob("*.tmp"))
        assert leftovers == [], f"Unexpected temp files left behind: {leftovers}"
        assert (tmp_path / "ai-cli-session-test-session.json").exists()

    def test_write_produces_valid_json(self, tmp_path):
        # File must be fully valid JSON when it arrives on disk.
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        content = out.read_text()
        parsed = json.loads(content)  # raises if invalid
        assert "Profiles" in parsed

    def test_rerun_is_idempotent(self, tmp_path):
        with patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path):
            out1 = generate_dynamic_profile("test-session", "#5e35b1", "cc")
            out2 = generate_dynamic_profile("test-session", "#5e35b1", "cc")
        assert out1 == out2
        assert len(list(tmp_path.glob("*.json"))) == 1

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

    def test_generates_png_file(self, tmp_path):
        from PIL import Image

        logo_path = tmp_path / "claude-logo.png"
        img = Image.new("RGBA", (64, 64), (255, 255, 255, 200))
        img.save(logo_path)
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is not None
        assert result.exists()
        assert result.suffix == ".png"
        assert result.name == "test-session.png"

    def test_returns_none_when_no_source_logo(self, tmp_path):
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=None),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is None

    def test_uses_source_logo_when_available(self, tmp_path):
        from PIL import Image

        # Create a minimal RGBA source logo
        logo_path = tmp_path / "claude-logo.png"
        img = Image.new("RGBA", (64, 64), (255, 255, 255, 200))
        img.save(logo_path)
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is not None and result.exists()

    def test_auto_derives_contrast_tint_from_tab_color(self, tmp_path):
        from PIL import Image

        from ai_cli.icon_generator import compute_contrast_tint

        logo_path = tmp_path / "claude-logo.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 200)).save(logo_path)
        tint_used = []
        original = __import__("ai_cli.icon_generator", fromlist=["_tint_image"])._tint_image

        def capture(img, tint_hex):
            tint_used.append(tint_hex)
            return original(img, tint_hex)

        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
            patch("ai_cli.icon_generator._tint_image", side_effect=capture),
        ):
            generate_session_icon("test-session", "#5e35b1", "cc")
        assert tint_used and tint_used[0] == compute_contrast_tint("#5e35b1")

    def test_no_tab_color_uses_brand_orange(self, tmp_path):
        from PIL import Image

        logo_path = tmp_path / "claude-logo.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 200)).save(logo_path)
        tint_used = []
        original = __import__("ai_cli.icon_generator", fromlist=["_tint_image"])._tint_image

        def capture(img, tint_hex):
            tint_used.append(tint_hex)
            return original(img, tint_hex)

        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
            patch("ai_cli.icon_generator._tint_image", side_effect=capture),
        ):
            generate_session_icon("test-session", None, "cc")
        assert tint_used and tint_used[0] == "#da7756"

    def test_explicit_icon_color_overrides_auto_tint(self, tmp_path):
        from PIL import Image

        logo_path = tmp_path / "claude-logo.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 200)).save(logo_path)
        tint_used = []
        original_tint = __import__("ai_cli.icon_generator", fromlist=["_tint_image"])._tint_image

        def capture_tint(img, tint_hex):
            tint_used.append(tint_hex)
            return original_tint(img, tint_hex)

        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
            patch("ai_cli.icon_generator._tint_image", side_effect=capture_tint),
        ):
            generate_session_icon("test-session", "#5e35b1", "cc", icon_color="#ff0000")
        assert tint_used and tint_used[0] == "#ff0000"

    def test_output_is_valid_png(self, tmp_path):
        from PIL import Image

        logo_path = tmp_path / "claude-logo.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 200)).save(logo_path)
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is not None
        img = Image.open(result)
        assert img.format == "PNG"
        assert img.mode == "RGBA"

    def test_output_is_correct_size(self, tmp_path):
        from PIL import Image

        logo_path = tmp_path / "claude-logo.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 200)).save(logo_path)
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._source_logo_path", return_value=logo_path),
        ):
            result = generate_session_icon("test-session", "#5e35b1", "cc")
        assert result is not None
        img = Image.open(result)
        assert img.size == (128, 128)


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


class TestCleanupSessionFiles:
    def test_removes_icon_and_profile_json(self, tmp_path):
        icon = tmp_path / "test-session.png"
        profile = tmp_path / "ai-cli-session-test-session.json"
        icon.write_bytes(b"png")
        profile.write_bytes(b"json")
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
        ):
            cleanup_session_files("test-session")
        assert not icon.exists()
        assert not profile.exists()

    def test_silent_when_files_missing(self, tmp_path):
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
        ):
            cleanup_session_files("nonexistent")  # must not raise

    def test_does_not_remove_other_sessions(self, tmp_path):
        icon_a = tmp_path / "test-session.png"
        icon_b = tmp_path / "other-session.png"
        icon_a.write_bytes(b"a")
        icon_b.write_bytes(b"b")
        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
        ):
            cleanup_session_files("test-session")
        assert not icon_a.exists()
        assert icon_b.exists()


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
    def test_when_icon_unlink_raises_then_continues_to_profile_cleanup(self, tmp_path):
        """lines 233-234: exception in icon unlink is silently caught; profile is still cleaned."""
        profile = tmp_path / "ai-cli-session-test-session.json"
        profile.write_bytes(b"json")

        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
            patch.object(Path, "unlink", side_effect=[OSError("disk error"), None]),
        ):
            cleanup_session_files("test-session")  # must not raise

    def test_when_profile_unlink_raises_then_no_crash(self, tmp_path):
        """lines 237-238: exception in profile unlink is silently caught."""
        icon = tmp_path / "test-session.png"
        icon.write_bytes(b"png")

        def fake_unlink(self_path, **kwargs):
            if self_path.name.endswith(".json"):
                raise OSError("profile error")

        with (
            patch("ai_cli.icon_generator._icon_cache_dir", return_value=tmp_path),
            patch("ai_cli.icon_generator._dynamic_profile_dir", return_value=tmp_path),
            patch.object(Path, "unlink", fake_unlink),
        ):
            cleanup_session_files("test-session")  # must not raise


class TestSourceLogoPath:
    def test_when_unknown_session_type_then_returns_none(self):
        """line 78: unknown session_type has no filename in _SOURCE_LOGOS → returns None."""
        from ai_cli.icon_generator import _source_logo_path

        result = _source_logo_path("unknown_type_xyz")
        assert result is None
