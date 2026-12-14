import os
import subprocess
import sys

from process_ownership import owned_process

_MESSAGE = "Updating 1.0 \u2192 2.0 \u2713"
_CHILD = f"""\
import sys
from ai_cli import output

assert not sys.stdout.isatty()
assert sys.stdout.encoding == "cp1252"
sys.platform = "win32"
if sys.argv[1] == "reconfigure":
    output.utf8_stdout_on_windows()
print({_MESSAGE!a})
"""


def _capture_stdout(mode: str) -> subprocess.CompletedProcess[bytes]:
    args = [sys.executable, "-c", _CHILD, mode]
    with owned_process(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONIOENCODING": "cp1252:strict"},
    ) as process:
        stdout, stderr = process.communicate(timeout=15)
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def test_given_cp1252_stdout_when_left_unconfigured_then_unicode_print_fails():
    result = _capture_stdout("control")

    assert result.returncode == 1
    assert result.stdout == b""
    assert b"UnicodeEncodeError" in result.stderr


def test_given_cp1252_stdout_when_windows_helper_runs_then_unicode_print_succeeds():
    """Exercise the update command's startup helper without running Git or the installer."""
    result = _capture_stdout("reconfigure")

    assert result.returncode == 0, result.stderr
    assert b"UnicodeEncodeError" not in result.stderr
    assert result.stdout.decode("utf-8").splitlines() == [_MESSAGE]
