from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from ai_cli import session_restart as restart

AGENT = 1
SESSION = "alpha"
IDENTITY = "alpha@host-one"


def wrapper_argv(identity: str = IDENTITY, tail: str = " < /dev/null && pwd -P >| /tmp/claude-235b-cwd") -> list[str]:
    command = f"source /home/u/.claude/shell-snapshots/snap.sh && eval '/home/u/.local/bin/inbox watch --session {identity}'{tail}"
    return ["/bin/bash", "-c", command]


def watch_argv(identity: str = IDENTITY, subcommand: str = "watch") -> list[str]:
    return ["/venv/bin/python", "-P", "/home/u/tools/scripts/inbox_cli.py", subcommand, "--session", identity]


def process(pid: int, ppid: int, argv: list[str]) -> SimpleNamespace:
    return SimpleNamespace(pid=pid, ppid=lambda: ppid, create_time=lambda: 5000, cmdline=lambda: argv)


@pytest.fixture
def tree(monkeypatch, tmp_path):
    children = [process(10, AGENT, wrapper_argv()), process(11, 10, watch_argv())]
    environment = {"AI_HOST": "host-one"}
    state = SimpleNamespace(children=children, environment=environment, environ_error=None)

    def environ():
        if state.environ_error:
            raise state.environ_error
        return state.environment

    monkeypatch.setattr(restart, "_mcp_commands", lambda cwd: [])
    monkeypatch.setattr(restart, "_mcp_allowlist", list)
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda pid: SimpleNamespace(
            children=lambda **kwargs: state.children, create_time=lambda: 1000, environ=environ
        ),
    )
    return state


def gate(session: str | None = SESSION) -> None:
    restart.descendants_gate(AGENT, Path("/work"), session)


def test_given_the_sessions_own_inbox_watch_when_descendants_are_checked_then_it_is_allowed(tree):
    gate()


def test_given_the_wrapper_without_a_pwd_suffix_when_descendants_are_checked_then_it_is_allowed(tree):
    tree.children[0] = process(10, AGENT, wrapper_argv(tail=" < /dev/null"))

    gate()


def test_given_no_session_name_when_descendants_are_checked_then_the_watch_is_unclassified(tree):
    with pytest.raises(restart.Refusal, match="background-work") as caught:
        gate(None)

    assert "unclassified live descendant" in caught.value.detail


@pytest.mark.parametrize(
    "identity",
    ["beta@host-one", "alpha@host-two", "alpha", "alpha@host-one.evil"],
)
def test_given_a_watch_for_another_session_or_host_when_descendants_are_checked_then_it_refuses(tree, identity):
    tree.children[:] = [process(10, AGENT, wrapper_argv(identity)), process(11, 10, watch_argv(identity))]

    with pytest.raises(restart.Refusal, match="background-work") as caught:
        gate()

    assert "unclassified live descendant" in caught.value.detail


def test_given_another_session_watch_child_under_the_own_wrapper_when_checked_then_it_refuses(tree):
    tree.children[1] = process(11, 10, watch_argv("beta@host-one"))

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


@pytest.mark.parametrize("subcommand", ["check", "read", "take", "ack"])
def test_given_another_inbox_subcommand_when_descendants_are_checked_then_it_refuses(tree, subcommand):
    tree.children[1] = process(11, 10, watch_argv(subcommand=subcommand))

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


def test_given_an_extra_child_under_the_wrapper_when_descendants_are_checked_then_it_refuses(tree):
    tree.children.append(process(12, 10, ["/bin/sleep", "600"]))

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


def test_given_a_second_watch_under_the_wrapper_when_descendants_are_checked_then_it_refuses(tree):
    tree.children.append(process(12, 10, watch_argv()))

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


def test_given_a_child_of_the_watch_when_descendants_are_checked_then_it_refuses(tree):
    tree.children.append(process(12, 11, ["/usr/bin/git", "status"]))

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


@pytest.mark.parametrize(
    "tail",
    ["; rm -rf /tmp/x", " && sleep 600"],
)
def test_given_a_chained_command_after_the_watch_when_descendants_are_checked_then_it_refuses(tree, tail):
    tree.children[0] = process(10, AGENT, wrapper_argv(tail=" < /dev/null" + tail))

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


def test_given_a_chained_command_inside_the_eval_when_descendants_are_checked_then_it_refuses(tree):
    tree.children[0] = process(10, AGENT, wrapper_argv(f"{IDENTITY}; sleep 600"))

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


def test_given_a_wrapper_that_is_not_a_direct_child_when_descendants_are_checked_then_it_refuses(tree):
    tree.children[:] = [
        process(9, AGENT, ["/usr/bin/sleep", "600"]),
        process(10, 9, wrapper_argv()),
        process(11, 10, watch_argv()),
    ]

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


def test_given_a_wrapper_that_is_not_bash_c_when_descendants_are_checked_then_it_refuses(tree):
    argv = wrapper_argv()
    tree.children[0] = process(10, AGENT, ["/bin/sh", *argv[1:]])

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


@pytest.mark.parametrize("environment", [{}, {"AI_HOST": ""}])
def test_given_no_host_in_the_agent_environment_when_descendants_are_checked_then_it_refuses(tree, environment):
    tree.environment = environment

    with pytest.raises(restart.Refusal, match="background-work"):
        gate()


@pytest.mark.parametrize("error", [psutil.AccessDenied(1), OSError("gone"), SystemError("sysctl")])
def test_given_an_unreadable_agent_environment_when_descendants_are_checked_then_the_watch_is_unclassified(tree, error):
    tree.environ_error = error

    with pytest.raises(restart.Refusal, match="background-work") as caught:
        gate()

    assert "unclassified live descendant" in caught.value.detail


def test_given_no_inbox_watch_and_no_other_child_when_descendants_are_checked_then_it_passes(tree):
    tree.children.clear()

    gate()
