"""``ai show-launch-logs``: read a session's launch logs without copying terminal output.

Every launch attempt writes one log (:mod:`ai_cli.launch_logging`): what the launcher
printed before tmux, a refusal or a crash included, then what the session script printed
inside tmux and how the agent exited. A session reads its own with no argument, since its
environment names it; anyone else names the session.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import click

from . import launch_logging
from . import output as _out
from .output import Tag, Untagged

_SESSION_NAME_ENV = "AI_SESSION_NAME"


def _counts(path: Path) -> tuple[int, int]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, 0
    lines = text.splitlines()
    errors = sum(1 for line in lines if "Error:" in line or "[launch] crash:" in line)
    return errors, sum(1 for line in lines if "Warning:" in line)


@click.command(
    "show-launch-logs",
    help=(
        "Print the newest launch log of SESSION, or list them all with -l/--list.\n\n"
        "Every launch attempt writes one log under the state directory's `launch-logs/`: what "
        "the launcher printed before tmux (refusals and crash tracebacks included), then the "
        "session script's own output inside tmux and the agent's exit, with its last lines when "
        "it exits early. A remote -R launch writes its log on the remote host, where the "
        "session runs. SESSION is the name the launch was given, the session's name or its "
        "tmux session; without it, the session this runs in (`AI_SESSION_NAME`). Inside a "
        "session, `AI_CLI_SESSION_LAUNCH_LOG` names the log of the launch that started it. "
        "Exits 1 when no log matches."
    ),
)
@click.argument("session", required=False)
@click.option("-l", "--list", "listing", is_flag=True, help="List every log, newest first, with its error count")
@click.option(
    "-n", "--number", type=click.IntRange(min=1), default=1, show_default=True, help="Print this many newest logs"
)
def show_launch_logs_command(session: str | None, listing: bool, number: int) -> None:
    session = session or os.environ.get(_SESSION_NAME_ENV, "")
    if not session:
        raise click.UsageError(f"name the SESSION; {_SESSION_NAME_ENV} is not set outside a session")
    logs = launch_logging.session_launch_logs(session)
    if not logs:
        _out.error(
            Tag.LAUNCH,
            "list",
            f"no launch log names {session} in {launch_logging.log_directory()}",
        )
        sys.exit(1)
    if listing:
        for path in logs:
            errors, warnings = _counts(path)
            _out.emit(Tag.LAUNCH, "list", f"{path} ({errors} error(s), {warnings} warning(s))")
        return
    chosen = logs[:number]
    blocks = []
    for path in chosen:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").rstrip("\n")
        except OSError as exc:
            text = f"(could not read: {exc})"
        blocks.append(f"==> {path} <==\n{text}")
    _out.emit(Tag.LAUNCH, "display", f"{len(chosen)} of {len(logs)} launch log(s) for {session}, newest first")
    _out.page(Untagged.LOG_FILE, "\n\n".join(blocks))


COMMANDS = (show_launch_logs_command,)
