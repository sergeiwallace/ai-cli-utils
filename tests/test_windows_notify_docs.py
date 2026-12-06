"""The Windows notification and event-bus docs state what the code does.

Each check reads a committed doc and, where the doc states a behaviour, the code that has it:
the README's Windows section, the dated notes in the notification and event-driven designs,
the Windows support plan's NATS scope entry, and the generated CLI reference.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from ai_cli import event_bus
from ai_cli.config import DEFAULT_CONFIG

REPO = Path(__file__).resolve().parents[1]
PLAN = "docs/plans/windows-notifications-and-local-event-bus-plan.md"
DESIGNS = ("docs/designs/notification-system.md", "docs/designs/event-driven-platform.md")
SUPPORT_PLAN = REPO / "docs" / "plans" / "windows-support-plan.md"


def _windows_section() -> str:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    start = readme.index("### Windows (experimental)\n")
    end = readme.index("\n### ", start + 1)
    return readme[start:end]


def _fences(text: str, language: str) -> list[str]:
    return re.findall(rf"^ *```{language}\n(.*?)^ *```$", text, flags=re.MULTILINE | re.DOTALL)


def _links(text: str) -> list[str]:
    return re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text)


def _resolves_to(doc: Path, link: str, target: str) -> bool:
    return (doc.parent / link).resolve() == (REPO / target).resolve()


def _leaves(table: dict, prefix: str = "") -> dict[str, object]:
    leaves: dict[str, object] = {}
    for key, value in table.items():
        if isinstance(value, dict):
            leaves |= _leaves(value, f"{prefix}{key}.")
        else:
            leaves[f"{prefix}{key}"] = value
    return leaves


def test_given_the_readme_windows_section_when_read_then_it_says_toasts_need_no_extra_install():
    text = " ".join(_windows_section().split())

    assert "Toast notifications need no extra install" in text


def test_given_the_readme_windows_section_when_read_then_it_shows_how_to_register_an_aumid_and_set_app_id():
    section = _windows_section()
    commands = "\n".join(_fences(section, "powershell"))
    settings = [tomllib.loads(block) for block in _fences(section, "toml")]

    assert re.search(r"register_hkey_aumid --app_id \S+ --name ", commands)
    aumid = re.search(r"--app_id (\S+)", commands).group(1)
    assert {"notifications": {"windows": {"app_id": aumid}}} in settings


def test_given_the_readme_windows_section_when_read_then_it_says_the_bus_defaults_to_the_local_sqlite_backend():
    text = " ".join(_windows_section().split())

    assert "the event bus defaults to the local SQLite backend" in text
    assert r"%LOCALAPPDATA%\ai-cli-utils\bus\events.db" in text


def test_given_the_readme_windows_settings_when_compared_with_the_shipped_config_then_each_key_exists_there():
    shipped = _leaves(tomllib.loads(DEFAULT_CONFIG))
    named = {}
    for block in _fences(_windows_section(), "toml"):
        named |= _leaves(tomllib.loads(block))

    assert {"notifications.windows.app_id", "messaging.backend"} <= named.keys()
    assert sorted(set(named) - set(shipped)) == []
    assert shipped["messaging.backend"] == "auto"


@pytest.mark.auto_bus_backend
def test_given_the_default_backend_on_windows_when_a_bus_is_opened_then_it_is_the_local_sqlite_bus(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config = tomllib.loads(DEFAULT_CONFIG)

    bus = event_bus.open_bus(config)

    assert isinstance(bus, event_bus.LocalBus)
    assert bus.path == tmp_path / "ai-cli-utils" / "bus" / "events.db"


@pytest.mark.parametrize("design", DESIGNS)
def test_given_a_design_doc_when_read_then_it_carries_a_dated_update_note_linking_the_plan(design):
    doc = REPO / design
    notes = re.findall(r"^> \*\*Update \d{4}-\d{2}-\d{2}:\*\*.*?(?=\n\n)", doc.read_text(encoding="utf-8"), re.M | re.S)

    assert [note for note in notes if any(_resolves_to(doc, link, PLAN) for link in _links(note))]


def test_given_the_windows_support_plan_when_its_out_of_scope_nats_entry_is_read_then_it_points_to_the_plan():
    text = SUPPORT_PLAN.read_text(encoding="utf-8")
    scope = text[text.index("### Out of scope\n") :]
    scope = scope[: scope.index("\n\n", scope.index("\n- "))]
    entries = [item for item in scope.split("\n- ")[1:] if "NATS" in item]

    assert entries
    assert all(any(_resolves_to(SUPPORT_PLAN, link, PLAN) for link in _links(entry)) for entry in entries)


def test_given_the_committed_docs_when_the_generator_checks_them_then_it_passes_with_notifications_send_documented():
    result = subprocess.run(
        [sys.executable, "scripts/generate_docs.py", "--check"], cwd=REPO, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stdout + result.stderr
    reference = (REPO / "docs" / "reference" / "cli.md").read_text(encoding="utf-8")
    assert "\n## ai notifications send\n" in reference
    assert "[`ai notifications send`](docs/reference/cli.md#ai-notifications-send)" in (REPO / "README.md").read_text(
        encoding="utf-8"
    )
