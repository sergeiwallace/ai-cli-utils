"""Start a command a user configured, on every OS.

Windows' CreateProcess starts only executables, so a script that begins with ``#!`` fails
there with ``[WinError 193] %1 is not a valid Win32 application``, where a POSIX kernel would
read the ``#!`` line itself. On Windows this module reads it instead: a script whose first
line is ``#!/usr/bin/env bash`` or ``#!/bin/bash`` runs as ``bash <script> ...``, with the
interpreter looked up on PATH by name (Git Bash puts its ``bash.exe`` there).
"""

from __future__ import annotations

import errno
import shlex
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

NATIVE_WINDOWS = sys.platform == "win32"
_WINDOWS_STARTABLE = frozenset({".exe", ".com", ".bat", ".cmd"})


def resolve(command: Sequence[str]) -> list[str]:
    """The argv that starts ``command``: ``~`` expanded, a bare name found on PATH, a script's interpreter named.

    The PATH lookup lets Windows find a ``.cmd`` or ``.bat`` program by its bare name.
    """
    if not command:
        return []
    program = str(Path(command[0]).expanduser())
    if Path(program).name == program:
        program = shutil.which(program) or program
    return with_interpreter([program, *command[1:]])


def with_interpreter(argv: Sequence[str]) -> list[str]:
    """``argv`` with the interpreter of a ``#!`` script put first on Windows; unchanged elsewhere.

    A ``.exe``, ``.com``, ``.bat`` or ``.cmd`` program is left as it is: CreateProcess starts
    those itself. ``env`` and its options are dropped, so ``#!/usr/bin/env -S bash -e`` runs
    ``bash -e <script>``. Raises ``FileNotFoundError`` when the ``#!`` line names an interpreter that is not on PATH.
    """
    if not NATIVE_WINDOWS or not argv:
        return list(argv)
    script = Path(argv[0])
    if script.suffix.lower() in _WINDOWS_STARTABLE:
        return list(argv)
    try:
        with script.open("rb") as source:
            header = source.readline(256)
    except OSError:
        return list(argv)
    if not header.startswith(b"#!"):
        return list(argv)
    try:
        words = shlex.split(header[2:].decode("utf-8", errors="replace"))
    except ValueError:
        return list(argv)
    if words and PurePosixPath(words[0]).name == "env":
        words = words[1:]
        while words and words[0].startswith("-"):
            words = words[1:]
    if not words:
        return list(argv)
    name = PurePosixPath(words[0]).name
    interpreter = shutil.which(name)
    if interpreter is None:
        raise FileNotFoundError(
            errno.ENOENT, f"{script} names {name!r} on its #! line, and no {name!r} is on PATH", str(script)
        )
    return [interpreter, *words[1:], str(script), *argv[1:]]
