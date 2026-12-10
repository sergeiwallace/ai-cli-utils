"""The actions ``ai internal`` accepts: the one table its dispatcher and every help screen read.

``ai internal`` is parsed by hand, outside Click, so session scripts and hooks that call
it many times per launch start in milliseconds. The dispatcher in :mod:`ai_cli.internal_dispatch`
refuses any action this table does not name, and prints each action's usage from it, so the
help and the dispatcher cannot disagree.
"""

from typing import NamedTuple


class InternalAction(NamedTuple):
    arguments: str
    description: str


INTERNAL_ACTIONS: dict[str, InternalAction] = {
    "acquire-generation-lease": InternalAction(
        "<file_descriptor>",
        "Take an exclusive non-blocking lock on a descriptor the calling shell keeps open, as its lifetime lease",
    ),
    "agy-session-confirm": InternalAction(
        "", "Confirm an Antigravity session from its SessionStart hook, reading the identity from the environment"
    ),
    "allocate-session-name": InternalAction(
        "<engine> <project_prefix> <name> [--resume]",
        "On the remote host, name and reserve a session for a forwarded launch and print its JSON identity; "
        "with --resume, resolve an existing session instead",
    ),
    "background-hold-attempt-limit": InternalAction(
        "", "Print how many times a background attach may hold before it gives up"
    ),
    "bind-codex-pane": InternalAction("<pane> <ai_name>", "Record the tmux pane a Codex session runs in"),
    "cleanup-session-files": InternalAction("<ai_name>", "Remove the icon and badge files a session left behind"),
    "codex-hook-contract": InternalAction("", "Print the Codex hook contract this build expects, as JSON"),
    "codex-publisher": InternalAction(
        "monitor <tmux_session> <wrapper_pid> <launch_id>",
        "Run the Codex notification publisher for one session wrapper",
    ),
    "codex-session-confirm": InternalAction(
        "", "Confirm a Codex session from its hook, reading the identity from the environment"
    ),
    "deliver-resume-prompt": InternalAction(
        "<tmux_session> <background_id> <prompt_file>", "Send a resume prompt file to a background session"
    ),
    "emit": InternalAction(
        "<tag> <info|warning|error> <operation> <terminal|plain> <text>",
        "Print one tagged output line for a session script, also written to its launch log",
    ),
    "finish-migrations": InternalAction(
        "<tmux_session> <ai_name>", "Finish the recorded migrations to a session as it restarts"
    ),
    "get-migration-format": InternalAction("", "Print the migration ledger format this build reads"),
    "get-version": InternalAction("", "Print the installed ai-cli-utils version"),
    "name-codex-session": InternalAction(
        "<tmux_session> <ai_name> [-p|--prompt-file FILE] | -f|--fifo FIFO <ai_name>",
        "Name a new Codex session, reporting into the launch log",
    ),
    "notify": InternalAction("<session_id> <message>", "Send a desktop notification for a session"),
    "open-vscode-remote": InternalAction(
        "<authority> <absolute_path> [line]", "Open a file on a remote host in VS Code"
    ),
    "prepare-project-env": InternalAction(
        "<directory> [<tmux_session>]", "Approve and load the project's direnv environment before a session starts"
    ),
    "progress": InternalAction(
        "<tag> <operation> <terminal|plain> <attempt> <started> <reason>",
        "Print one progress line for a step a session script is retrying",
    ),
    "publish": InternalAction("<subject> <json_payload>", "Publish a JSON payload on a NATS subject; best effort"),
    "publish-event": InternalAction("<session_id> <event_type>", "Publish a session event on NATS; best effort"),
    "publish-heartbeat": InternalAction(
        "<session_id> <data_json> [generation_token] [supervisor_pid]",
        "Record a supervisor heartbeat, publish it on NATS and schedule any automatic restart",
    ),
    "publish-session-event": InternalAction(
        "<session_id> <started|stopped>", "Publish a session started or stopped event on NATS; best effort"
    ),
    "quota-subscriber": InternalAction("", "Run the subscriber that records quota snapshots received over NATS"),
    "record-agent-identity": InternalAction(
        "<tmux_session> <pid> [generation]", "Record the agent process a session supervisor started"
    ),
    "refresh-iterm2-sessions": InternalAction(
        "<record_id>", "Refresh the iTerm2 session registry, leaving the launch's own record alone"
    ),
    "refresh-template": InternalAction(
        "<tmux_session>", "Write a fresh session script from the session's metadata and print its path"
    ),
    "release-color-slot": InternalAction("<ai_name>", "Release the iTerm2 color slot a session held"),
    "resolve-background-target": InternalAction(
        "<cwd> <ai_name> [<tmux_session>] [--resume-follows] [--prompted] [--defer-hold-warning] "
        "[--session-id=UUID] [--held-seconds=N] [--hold-attempt=N] [--relaunch-started-at=SECONDS]",
        "Print the background session a launch should attach to, or exit with the hold or stopped status",
    ),
    "resolve-chief-session": InternalAction(
        "[--machine-key KEY] [--fm-home DIR] [--name NAME]",
        "Print the running firstmate session as JSON, or exit 1 when none runs here",
    ),
    "resolve-codex-display": InternalAction("", "Print the display variables a Codex session needs"),
    "resolve-codex-session": InternalAction("<ai_name>", "Print the Codex thread a session resumes"),
    "resolve-continue-target": InternalAction(
        "<cwd> <ai_name> [--restart]", "Print the Claude Code transcript a resume or restart continues"
    ),
    "resolve-host-env": InternalAction("", "Print where the host environment came from, and the host name"),
    "restart-auto": InternalAction("<tmux_session>", "Restart a session if its automatic restart triggers fire"),
    "restart-detached": InternalAction("<tmux_session>", "Restart a session without attaching to it"),
    "restart-exec": InternalAction("<tmux_session> <command> [args...]", "Run a pinned restart's replacement process"),
    "restart-pin": InternalAction(
        "<tmux_session> <title> | --probe",
        "Resolve the transcript a restarting child resumes; --probe prints the protocol this build speaks",
    ),
    "restart-remedy": InternalAction("<tmux_session>", "Print the remedy for a fenced restart"),
    "restore-transcript": InternalAction("<session_id>", "Restore an archived Claude Code transcript"),
    "resume-reconnect": InternalAction(
        "<handoff_json_path>", "Resume a remote transport reconnect loop in fresh code after an install update"
    ),
    "return-tmux-client": InternalAction("<tmux_session_id>", "Switch a tmux client back to the session it came from"),
    "revoke-heartbeat": InternalAction(
        "<session_id> <generation_token>", "Remove the heartbeat record a supervisor generation created"
    ),
    "set-iterm2-name": InternalAction("<tmux_session|tty> <name>", "Rename the iTerm2 pane showing a session"),
    "write-stable-script": InternalAction(
        "<tmux_session>", "Write the stable session script a session relaunches from"
    ),
}

INTERNAL_DESCRIPTION = (
    "Machine-to-machine actions the session scripts, hooks and remote launches run. They are parsed "
    "outside Click for a fast start, so each takes positional arguments in the order shown. An action "
    "this list does not name exits 1 with the usage line."
)

UNKNOWN_ACTION_USAGE = "Usage: ai internal <action> [args...]"


def internal_usage(action: str) -> str:
    """The usage line for ``action``, as the dispatcher prints it."""
    arguments = INTERNAL_ACTIONS[action].arguments
    return f"Usage: ai internal {action}" + (f" {arguments}" if arguments else "")
