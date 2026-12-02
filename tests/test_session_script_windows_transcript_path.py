"""The generated Claude Code script resumes by bare session id whatever separator the resolver prints.

On native Windows ``ai internal resolve-continue-target`` (and ``restart-pin``) print a
backslash path. The script used to take the id with ``${matched_file##*/}``, which
strips only up to the last ``/``, so the whole path reached ``claude --resume`` and
Claude Code opened its "Resume session" picker instead of resuming.

Each test renders the real script and runs every line of it that derives an id from
``$matched_file`` in bash, with ``matched_file`` set the way the resolver prints it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_cli.session_script import get_engine_script

SESSION_ID = "11111111-1111-4111-8111-111111111111"
WINDOWS_PATH = rf"C:\Users\someone\.claude\projects\C--Users-someone-projects-demo\{SESSION_ID}.jsonl"
POSIX_PATH = f"/home/someone/.claude/projects/-home-someone-projects-demo/{SESSION_ID}.jsonl"

_DERIVATION = re.compile(r'^\s*(\w+)="(\$\{matched_file##[^}]*\})"\s*$')
_SESSION_ID_FLAG = re.compile(r'^\s*(_bg_conversation)="--session-id=(\$\{matched_file##[^}]*\})"\s*$')

# A bare "bash" on Windows starts System32's WSL launcher, which drops the arguments.
_BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(_BASH is None, reason="needs bash")


def _derivations() -> list[str]:
    script = get_engine_script("c", "demo-box-1", "c-demo-box-1", "c-demo-", "demo")
    found = []
    for line in script.splitlines():
        match = _DERIVATION.match(line) or _SESSION_ID_FLAG.match(line)
        if match:
            found.append(match.group(2))
    return found


def _evaluate(expansion: str, matched_file: str, tmp_path: Path) -> str:
    # A file, as the launcher runs it: a Windows command line would re-parse the backslashes.
    script = tmp_path / "derive.sh"
    script.write_text(f'matched_file="$1"\nprintf "%s" "{expansion}"\n', encoding="utf-8", newline="\n")
    result = subprocess.run([_BASH, str(script), matched_file], capture_output=True, text=True, check=True)
    return result.stdout


def test_the_script_derives_session_ids_from_matched_file():
    # Four sites: background restart, transcript restore, prompted resume, plain resume.
    assert len(_derivations()) == 4


@pytest.mark.parametrize("matched_file", [WINDOWS_PATH, POSIX_PATH], ids=["windows", "posix"])
def test_given_a_resolved_transcript_path_when_the_script_takes_its_id_then_only_the_file_name_remains(
    matched_file, tmp_path
):
    for expansion in _derivations():
        assert _evaluate(expansion, matched_file, tmp_path) == f"{SESSION_ID}.jsonl", expansion
