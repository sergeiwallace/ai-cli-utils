"""Every ``bd`` or ``dolt`` subprocess call that decodes text pins UTF-8.

With ``text=True`` and no ``encoding``, Python decodes with the locale's code page, so on
Windows (cp1252) a store holding any non-ASCII character fails to decode or returns no output.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src/ai_cli"
STORE_PROGRAMS = {"bd", "dolt"}


def _store_calls_missing_encoding(path: Path, root: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    missing = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        argv = node.args[0]
        if not isinstance(argv, ast.List) or not argv.elts:
            continue
        first = argv.elts[0]
        if not (isinstance(first, ast.Constant) and first.value in STORE_PROGRAMS):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        decodes = any(
            isinstance(keywords.get(name), ast.Constant) and keywords[name].value is True
            for name in ("text", "universal_newlines")
        )
        if decodes and "encoding" not in keywords:
            missing.append(f"{path.relative_to(root)}:{node.lineno}")
    return missing


SOURCES = sorted(SOURCE_ROOT.rglob("*.py"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda path: str(path.relative_to(SOURCE_ROOT)))
def test_store_subprocess_calls_that_decode_text_pin_utf8(path: Path) -> None:
    assert _store_calls_missing_encoding(path, SOURCE_ROOT.parent) == []


def test_the_scan_finds_a_call_without_an_encoding(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text('import subprocess\nsubprocess.run(["bd", "export"], text=True)\n', encoding="utf-8")
    assert _store_calls_missing_encoding(sample, tmp_path) == ["sample.py:2"]
