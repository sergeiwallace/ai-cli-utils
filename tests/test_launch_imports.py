"""The CLI imports only what this platform supports, and reports a failed import without a traceback."""

from __future__ import annotations

import ast
import importlib
import pkgutil
import sys
from pathlib import Path

import pytest
from conftest import run_cli

import ai_cli
from ai_cli import launch_imports, main
from ai_cli.compact_transport import CompactTransport
from ai_cli.session_launch import terminal as launch_terminal

SRC_DIR = Path(ai_cli.__file__).parent

POSIX_ONLY_STDLIB = frozenset({"fcntl", "grp", "pty", "pwd", "resource", "termios", "tty", "posix", "syslog"})


def _package_modules() -> list[str]:
    return sorted(info.name for info in pkgutil.iter_modules([str(SRC_DIR)]))


def _unguarded_posix_imports(path: Path) -> set[str]:
    """POSIX-only stdlib modules imported at the module's own top level, outside any ``try``/``if``."""
    found: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body:
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
    return found & POSIX_ONLY_STDLIB


def test_given_every_ai_cli_module_when_imported_on_this_platform_then_only_gated_ones_are_skipped():
    failures: dict[str, str] = {}
    skipped: list[str] = []
    for name in _package_modules():
        if not launch_imports.supported(name):
            skipped.append(name)
            continue
        try:
            importlib.import_module(f"ai_cli.{name}")
        except Exception as exc:
            failures[name] = f"{type(exc).__name__}: {exc}"

    assert failures == {}
    expected_skips = sorted(launch_imports.POSIX_ONLY_MODULES) if sys.platform == "win32" else []
    assert skipped == expected_skips


def test_given_the_package_source_when_scanned_then_every_unguarded_posix_only_import_is_gated():
    sources = {path.stem: path for path in SRC_DIR.glob("*.py")}
    unguarded = {name for name, path in sources.items() if _unguarded_posix_imports(path)}

    assert unguarded == launch_imports.POSIX_ONLY_MODULES


@pytest.mark.parametrize(("os_name", "expected"), [("nt", False), ("posix", True)])
def test_given_the_pty_host_module_when_checked_per_platform_then_only_posix_supports_it(os_name, expected):
    assert launch_imports.supported("pty_host", os_name=os_name) is expected
    assert launch_imports.supported("output", os_name=os_name) is True


@pytest.mark.parametrize(("os_name", "expected"), [("nt", False), ("posix", True)])
def test_given_a_pty_transport_when_the_bare_launch_picks_its_handoff_then_only_posix_takes_the_pty(
    monkeypatch, os_name, expected
):
    monkeypatch.setattr(launch_imports.os, "name", os_name)
    pty = CompactTransport(kind="pty", tmux_detail="not installed", pty_detail="probe passed")

    assert launch_terminal._runs_on_pty(pty, agy_print_bare=False) is expected
    assert launch_terminal._runs_on_pty(pty, agy_print_bare=True) is False
    assert launch_terminal._runs_on_pty(None, agy_print_bare=False) is False


def test_given_a_launch_path_module_half_installed_when_the_command_runs_then_one_line_and_nonzero_exit(
    monkeypatch,
):
    monkeypatch.setitem(sys.modules, "ai_cli.quota", None)

    code, stdout, stderr = run_cli(["ai", "quota", "status"])

    assert code == launch_imports.INSTALL_CHANGED_EXIT != 0
    assert "Traceback" not in stderr
    lines = [line for line in stderr.splitlines() if line.strip()]
    assert len(lines) == 1, stderr
    assert "ai_cli.quota" in lines[0]
    assert "re-run the command once the install finishes" in lines[0]


def test_given_a_half_written_module_when_a_name_is_missing_from_it_then_it_is_reported_the_same_way(monkeypatch):
    def dispatch():
        raise ImportError(
            "cannot import name 'migrate_session' from 'ai_cli.session_migrate'", name="ai_cli.session_migrate"
        )

    monkeypatch.setattr(main, "_dispatch_cli", dispatch)

    code, _, stderr = run_cli(["ai", "c", "myproject"])

    assert code == launch_imports.INSTALL_CHANGED_EXIT
    assert "ai_cli.session_migrate" in stderr
    assert "Traceback" not in stderr


def test_given_a_third_party_import_failure_when_the_command_runs_then_it_is_not_mistaken_for_an_install_change(
    monkeypatch,
):
    def dispatch():
        raise ModuleNotFoundError("No module named 'somethirdparty'", name="somethirdparty")

    monkeypatch.setattr(main, "_dispatch_cli", dispatch)

    with pytest.raises(ModuleNotFoundError, match="somethirdparty"):
        run_cli(["ai", "c", "myproject"])
