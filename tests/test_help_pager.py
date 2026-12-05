"""``ai c -h`` prints the whole reference, thousands of lines; on a terminal it opens in a pager.

Every ``-h`` prints the root's help (the overview, then the complete reference), which scrolls
far past any terminal. On a terminal the text goes through Click's pager (``$PAGER``, else
``less`` or ``more``), so the top, the ``-P`` row and the guide link at the end can all be read.
Piped or redirected, the text is printed unchanged, so ``ai c -h | grep`` still works.
"""

from __future__ import annotations

import click
import pytest
from click.testing import CliRunner

from ai_cli import main
from ai_cli.cli_help import PagedHelp


@pytest.fixture
def pager(monkeypatch):
    """Records what reaches the pager, and makes stdin and stdout read as a terminal or not."""
    paged: list[str] = []
    state = {"tty": True}
    monkeypatch.setattr(click, "echo_via_pager", lambda text, **_kwargs: paged.append(str(text)))
    monkeypatch.setattr("ai_cli.cli_help._interactive", lambda: state["tty"])
    return paged, state


@pytest.mark.parametrize("argv", [["c", "-h"], ["-h"], ["migrate-session", "--help"], ["sessions", "relaunch", "-h"]])
def test_given_a_terminal_when_help_is_asked_then_the_whole_help_opens_in_the_pager(pager, argv):
    paged, _state = pager

    result = CliRunner().invoke(main._cli_group, argv)

    assert result.exit_code == 0, result.output
    assert len(paged) == 1, "the help goes to the pager once"
    assert "-P, --allow-partial-migration" in paged[0]
    assert paged[0].rstrip().splitlines()[-1].startswith("Full CLI guide: ")
    assert result.output == "", "nothing is printed past the pager"


def test_given_output_piped_when_help_is_asked_then_it_prints_unpaged_and_complete(pager):
    paged, state = pager
    state["tty"] = False

    result = CliRunner().invoke(main._cli_group, ["c", "-h"])

    assert result.exit_code == 0, result.output
    assert paged == []
    assert "-P, --allow-partial-migration" in result.output
    assert result.output.rstrip().splitlines()[-1].startswith("Full CLI guide: ")


def test_given_the_command_tree_when_walked_then_every_command_pages_its_help():
    """A command added later without the paged help class would scroll its help off the screen."""

    def walk(group: click.Group, ctx: click.Context):
        for name in group.list_commands(ctx):
            command = group.get_command(ctx, name)
            if command is None:
                continue
            yield name, command
            if isinstance(command, click.Group):
                yield from walk(command, click.Context(command, info_name=name, parent=ctx))

    root_ctx = click.Context(main._cli_group, info_name="ai")
    unpaged = [name for name, command in walk(main._cli_group, root_ctx) if not isinstance(command, PagedHelp)]

    assert isinstance(main._cli_group, PagedHelp)
    assert unpaged == []
