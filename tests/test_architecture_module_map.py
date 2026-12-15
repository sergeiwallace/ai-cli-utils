"""Keep docs/designs/architecture.md Module Map aligned with src/ai_cli/*.py."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHITECTURE_DOC = REPO_ROOT / "docs" / "designs" / "architecture.md"
PACKAGE_DIR = REPO_ROOT / "src" / "ai_cli"


def _module_map_section() -> str:
    text = ARCHITECTURE_DOC.read_text(encoding="utf-8")
    _, after = text.split("## Module Map", 1)
    return after.split("\n---", 1)[0]


def test_given_src_modules_when_checking_architecture_doc_then_every_module_is_mapped() -> None:
    section = _module_map_section()
    mapped = set(re.findall(r"`([A-Za-z0-9_]+\.py)`", section))
    actual = {path.name for path in PACKAGE_DIR.glob("*.py") if path.name != "__init__.py"}

    missing = sorted(actual - mapped)
    stale = sorted(mapped - actual)
    assert not missing, f"src/ai_cli modules missing from docs/designs/architecture.md Module Map: {missing}"
    assert not stale, f"Removed modules still listed in docs/designs/architecture.md Module Map: {stale}"


def test_given_main_module_row_when_checking_architecture_doc_then_it_does_not_call_main_thin() -> None:
    section = _module_map_section()
    main_row = next(
        (line for line in section.splitlines() if line.startswith("| `main.py` |")),
        None,
    )
    assert main_row is not None, "Expected a `main.py` row in docs/designs/architecture.md Module Map"
    assert "thin" not in main_row.lower(), f"main.py row must state its actual role/size, not 'thin': {main_row}"
