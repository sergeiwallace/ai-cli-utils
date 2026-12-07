"""The machine id the statusline gives ``ai quota record``.

On a cloud host the hostname names a lease, so a quota record keyed on it is filed under a
name that changes on every replacement. The statusline records under ``AI_HOST`` and skips
the record when nothing identifies the machine.

Whether a machine records at all is its ``quota_record`` attribute in the fleet registry the
environment publishes, never a machine name in the script.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import posix_shell
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "src" / "ai_cli" / "data" / "statusline-command.sh"
LEASE_HOSTNAME = "ip-192-0-2-17"

pytestmark = [
    pytest.mark.skipif(shutil.which("jq") is None, reason="jq not available"),
    pytest.mark.skipif(sys.platform == "win32", reason="statusline-command.sh requires POSIX bash"),
]


def _write_registry(tmp_path: Path, machines: dict, aliases: dict | None = None) -> None:
    artifact = tmp_path / "config" / "ai-fleet" / "machines.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"machines": machines, "aliases": aliases or {}}), encoding="utf-8")


def _render(tmp_path: Path, host: str) -> Path:
    home = tmp_path / "home"
    tmpdir = tmp_path / "tmp"
    bin_dir = tmp_path / "bin"
    for directory in (home, tmpdir, bin_dir):
        directory.mkdir()
    dump = tmp_path / "quota-record.txt"
    (bin_dir / "ai").write_text(
        f'#!/usr/bin/env bash\nif [ "$1" = quota ] && [ "$2" = record ]; then\n  printf "%s\\n" "$4" >> "{dump}"\nfi\n',
        encoding="utf-8",
    )
    (bin_dir / "hostname").write_text(f"#!/bin/sh\necho {LEASE_HOSTNAME}\n", encoding="utf-8")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    payload = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "session_id": "HOSTREC",
            "context_window": {"used_percentage": 22, "total_input_tokens": 1000, "total_output_tokens": 200},
            "workspace": {"project_dir": "/tmp"},
        }
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "TMPDIR": str(tmpdir),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TMUX": "",
        "COLUMNS": "200",
        "GIT_BRANCH_CACHE": "main",
        "CC_BILLING_MODE": "subscription",
        "AI_HOST": host,
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    result = subprocess.run(
        [posix_shell.require_bash(), str(SCRIPT)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return dump


def _recorded(dump: Path, wait: float) -> list[str]:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and not dump.exists():
        time.sleep(0.05)
    return dump.read_text(encoding="utf-8").split() if dump.exists() else []


def test_given_an_identified_machine_when_the_statusline_records_quota_then_it_uses_ai_host(tmp_path: Path) -> None:
    dump = _render(tmp_path, "example-machine")
    assert _recorded(dump, wait=10) == ["example-machine"]


def test_given_an_unidentified_machine_when_the_statusline_renders_then_no_quota_is_recorded(tmp_path: Path) -> None:
    dump = _render(tmp_path, "")
    assert _recorded(dump, wait=2) == []


def test_given_a_registry_marking_the_machine_not_recording_when_the_statusline_renders_then_no_quota_is_recorded(
    tmp_path: Path,
) -> None:
    _write_registry(tmp_path, {"example-machine": {"quota_record": False}})
    dump = _render(tmp_path, "example-machine")
    assert _recorded(dump, wait=2) == []


def test_given_a_former_id_of_a_non_recording_machine_when_the_statusline_renders_then_no_quota_is_recorded(
    tmp_path: Path,
) -> None:
    _write_registry(tmp_path, {"example-machine": {"quota_record": False}}, aliases={"former-id": "example-machine"})
    dump = _render(tmp_path, "former-id")
    assert _recorded(dump, wait=2) == []


def test_given_a_registry_marking_any_machine_recording_when_the_statusline_renders_then_it_records(
    tmp_path: Path,
) -> None:
    _write_registry(tmp_path, {"named-machine": {"quota_record": True}, "example-machine": {}})
    dump = _render(tmp_path, "named-machine")
    assert _recorded(dump, wait=10) == ["named-machine"]


def test_given_an_unparseable_registry_when_the_statusline_renders_then_no_quota_is_recorded(tmp_path: Path) -> None:
    artifact = tmp_path / "config" / "ai-fleet" / "machines.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{not json", encoding="utf-8")
    dump = _render(tmp_path, "example-machine")
    assert _recorded(dump, wait=2) == []


def test_given_a_registry_that_does_not_name_the_machine_when_the_statusline_renders_then_no_quota_is_recorded(
    tmp_path: Path,
) -> None:
    _write_registry(tmp_path, {"named-machine": {"quota_record": True}})
    dump = _render(tmp_path, "example-machine")
    assert _recorded(dump, wait=2) == []


def test_given_a_registry_machine_without_the_setting_when_the_statusline_renders_then_no_quota_is_recorded(
    tmp_path: Path,
) -> None:
    _write_registry(tmp_path, {"example-machine": {}})
    dump = _render(tmp_path, "example-machine")
    assert _recorded(dump, wait=2) == []
