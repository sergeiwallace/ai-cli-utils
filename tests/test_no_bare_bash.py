"""No test, script or source file starts bash by its bare name.

On Windows ``CreateProcess`` searches ``System32`` before PATH, so
``subprocess.run(["bash", ...])`` starts the WSL launcher (``C:\\Windows\\System32\\bash.exe``)
even when Git Bash leads PATH. That bash cannot see ``C:/`` paths, so the test fails or, worse,
passes having run nothing. A spawn must name the bash ``posix_shell.bash()`` resolves, or call
``posix_shell.require_bash()`` where the test cannot run without one.

The scan reads the syntax tree rather than grepping, so a ``"bash"`` that is data (a
parametrize value, an expected argv in an assertion, a remote command run over ssh) is not a
finding. A literal argv handed to a spawn call is. A call that must keep a bare ``bash`` says
why with a ``# bare-bash-ok: <reason>`` comment on one of its lines. A spawn call is matched
on the last name in the call (``subprocess.run`` and ``run`` alike), so a test's own spawn
helper imported under one of the ``SPAWNERS`` names is covered too.

A test also never resolves bash with ``shutil.which("bash")``: that walks PATH and returns the
WSL launcher whenever ``System32`` comes first, which ``posix_shell.bash()`` refuses.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCANNED = ("scripts", "src", "tests")
OPT_OUT = "bare-bash-ok:"

SPAWNERS = frozenset(
    {
        "run",
        "Popen",
        "call",
        "check_call",
        "check_output",
        "getoutput",
        "getstatusoutput",
        "system",
        "popen",
        "spawn_owned",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "execv",
        "execve",
        "execvp",
        "execvpe",
    }
)


def _callee(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _is_bash(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "bash"


def _is_bash_command_string(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.startswith("bash ")
    if isinstance(node, ast.JoinedStr) and node.values:
        return _is_bash_command_string(node.values[0])
    return False


def _bare_bash_line(call: ast.Call) -> int | None:
    """The line of the bare ``bash`` this spawn call starts, or ``None``."""
    if _callee(call) not in SPAWNERS:
        return None
    for keyword in call.keywords:
        if keyword.arg == "executable" and _is_bash(keyword.value):
            return keyword.value.lineno
    command = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "args"), None)
    if command is None:
        return None
    if isinstance(command, (ast.List, ast.Tuple)) and command.elts and _is_bash(command.elts[0]):
        return command.elts[0].lineno
    if _is_bash(command) or _is_bash_command_string(command):
        return command.lineno
    return None


def bare_bash_findings(source: str) -> list[int]:
    """Line numbers in *source* where a spawn call starts bash by its bare name."""
    lines = source.splitlines()
    findings = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        line = _bare_bash_line(node)
        if line is None:
            continue
        if any(OPT_OUT in text for text in lines[node.lineno - 1 : node.end_lineno]):
            continue
        findings.append(line)
    return sorted(findings)


def bash_lookup_findings(source: str) -> list[int]:
    """Line numbers in *source* where a test resolves bash with ``which("bash")``.

    ``shutil.which`` walks PATH, so it returns the WSL launcher whenever ``System32`` comes
    before Git Bash, and a skip guarded on it lets the test run against a bash that runs
    nothing. ``posix_shell.bash()`` is the one lookup that refuses the launcher.
    """
    lines = source.splitlines()
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and _callee(node) == "which"
        and node.args
        and _is_bash(node.args[0])
        and OPT_OUT not in lines[node.lineno - 1]
    )


def _scanned_files() -> list[Path]:
    return sorted(path for root in SCANNED for path in (REPO / root).rglob("*.py"))


def test_given_the_source_script_and_test_trees_when_scanned_then_no_spawn_starts_a_bare_bash():
    findings = [
        f"{path.relative_to(REPO).as_posix()}:{line}"
        for path in _scanned_files()
        for line in bare_bash_findings(path.read_text(encoding="utf-8"))
    ]

    assert not findings, (
        "these spawns start bash by its bare name, which on Windows is the WSL launcher; "
        "use posix_shell.bash() or posix_shell.require_bash() instead:\n" + "\n".join(findings)
    )


def test_given_the_test_tree_when_scanned_then_no_test_resolves_bash_through_which():
    resolver = REPO / "tests" / "posix_shell.py"
    findings = [
        f"{path.relative_to(REPO).as_posix()}:{line}"
        for path in sorted((REPO / "tests").rglob("*.py"))
        if path != resolver
        for line in bash_lookup_findings(path.read_text(encoding="utf-8"))
    ]

    assert not findings, (
        'these tests resolve bash with which("bash"), which on Windows can return the WSL launcher; '
        "use posix_shell.bash() or posix_shell.require_bash() instead:\n" + "\n".join(findings)
    )


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ('BASH = shutil.which("bash")', [1]),
        ('bash = session_script.shutil.which("bash")', [1]),
        ('pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="x")', [1]),
        ('shell = shutil.which("zsh")', []),
        ('patch("ai_cli.direnv_setup.shutil.which", side_effect=_which("bash"))', []),
        ('BASH = shutil.which("bash")  # bare-bash-ok: asserts what production resolves', []),
    ],
)
def test_given_a_bash_lookup_when_scanned_then_only_which_of_bash_is_reported(snippet, expected):
    assert bash_lookup_findings(snippet + "\n") == expected


@pytest.mark.parametrize(
    "snippet",
    [
        'subprocess.run(["bash", "-c", "true"])',
        'subprocess.Popen(("bash", str(script)))',
        'subprocess.run(args=["bash", str(script)])',
        'subprocess.run(command, executable="bash", shell=True)',
        'subprocess.run("bash -c true", shell=True)',
        'subprocess.run(f"bash {script}", shell=True)',
        'os.execvp("bash", ["bash", "-c", "true"])',
        'spawn_owned(["bash", str(harness)], cwd=tmp_path)',
        'subprocess.run(\n    [\n        "bash",\n        str(script),\n    ]\n)',
    ],
)
def test_given_a_spawn_of_a_bare_bash_when_scanned_then_its_line_is_reported(snippet):
    source = "import subprocess\n" + snippet + "\n"

    findings = bare_bash_findings(source)

    assert len(findings) == 1
    assert "bash" in source.splitlines()[findings[0] - 1]


@pytest.mark.parametrize(
    "snippet",
    [
        "subprocess.run([BASH, '-c', 'true'])",
        "subprocess.run([posix_shell.require_bash(), str(script)])",
        '@pytest.mark.parametrize("shell_name", ["bash", "zsh"])\ndef test_x(shell_name): ...',
        'assert wrapper[:3] == ["bash", "-l", "-c"]',
        'ssh_args = ["ssh", "-t", "user@host", "bash -l -c \'ai c\'"]',
        'pytest.skip("bash is unavailable")',
        'subprocess.run(["bash", "-c", "true"])  # bare-bash-ok: refused by the guard before it spawns',
        'os.execvp(\n    "bash", ["bash", "-c", "true"]\n)  # bare-bash-ok: refused by the guard before it spawns',
    ],
)
def test_given_bash_that_is_data_or_resolved_when_scanned_then_nothing_is_reported(snippet):
    assert bare_bash_findings(textwrap.dedent(snippet) + "\n") == []
