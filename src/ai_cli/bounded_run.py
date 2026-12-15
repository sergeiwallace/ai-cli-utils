"""Run a command under a timeout that ends everything the command started, not only the command.

``subprocess.run(timeout=...)`` kills the one process it started. A git call that times out
is usually waiting on a child of its own (the shell that runs a remote's upload-pack, ssh, a
credential helper), and that child keeps running after the call has returned. :func:`run`
kills the command's whole tree instead: on a timeout it lists every descendant while the
command is still alive to anchor the tree, then ends them all: off Windows with SIGTERM first,
so git can delete the ref locks it holds, and SIGKILL for anything still running after a short
wait. psutil reads the tree the same way on Linux, macOS and Windows.

The command stays in the caller's process group and session, so a terminal prompt (an ssh key
passphrase) and a Ctrl+C reach it exactly as they reach a ``subprocess.run`` call.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import psutil

_TERMINATE_WAIT_SECONDS = 2.0
_KILL_WAIT_SECONDS = 5.0


def kill_tree(process: subprocess.Popen) -> None:
    """End ``process`` and every descendant it still has, then wait for them to end.

    Off Windows the tree is first asked to stop with SIGTERM, which git answers by deleting
    the ``*.lock`` files it holds. Whatever is still running after a short wait is killed.
    """
    try:
        root = psutil.Process(process.pid)
        tree = [root, *root.children(recursive=True)]
    except psutil.Error:
        tree = []
    if sys.platform != "win32":
        for member in tree:
            with contextlib.suppress(psutil.Error):
                member.terminate()
        _gone, tree = psutil.wait_procs(tree, timeout=_TERMINATE_WAIT_SECONDS)
    for member in tree:
        with contextlib.suppress(psutil.Error):
            member.kill()
    with contextlib.suppress(OSError):
        process.kill()
    psutil.wait_procs(tree, timeout=_KILL_WAIT_SECONDS)


def run(
    command: Sequence[str],
    *,
    timeout: float | None,
    input: bytes | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """``subprocess.run(command, capture_output=True, check=False)``, except a timeout kills the whole tree.

    Raises :class:`subprocess.TimeoutExpired` on a timeout, as ``subprocess.run`` does, once
    every process of the tree has been killed.
    """
    with subprocess.Popen(
        list(command),
        stdin=subprocess.PIPE if input is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
    ) as process:
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            kill_tree(process)
            if sys.platform == "win32":
                exc.stdout, exc.stderr = process.communicate()
            else:
                process.wait()
            raise
        except BaseException:
            kill_tree(process)
            raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
