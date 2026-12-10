"""Every ``-h``/``--help`` in the ``ai`` tree prints one complete reference of every command and option."""

import ast
import re
from pathlib import Path

import click
import pytest
from click.testing import CliRunner
from conftest import run_cli

from ai_cli.main import _cli_group

DISPATCH = Path(__file__).resolve().parents[1] / "src" / "ai_cli" / "internal_dispatch.py"


def _tree():
    """Every command path below the root, hidden ones included, each resolved through its group."""

    def visit(group, ctx, path):
        for name in group.list_commands(ctx):
            command = group.get_command(ctx, name)
            assert command is not None, f"{' '.join([*path, name])} does not resolve"
            yield [*path, name], command, ctx
            if isinstance(command, click.Group):
                yield from visit(command, click.Context(command, info_name=name, parent=ctx), [*path, name])

    root = click.Context(_cli_group, info_name="ai")
    yield [], _cli_group, None
    yield from visit(_cli_group, root, [])


def _help(args):
    result = CliRunner().invoke(_cli_group, args, terminal_width=80)
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture(scope="module")
def reference():
    return _help(["-h"])


def _flatten(text):
    return " ".join(re.sub(r"(?<=\w-)\n\s+", "", text).split())


def _sections(text):
    """The reference's text per command path, keyed by its ``ai ...`` heading line."""
    body = text.split("\nComplete reference:\n", 1)[1]
    sections, current = {}, None
    for line in body.splitlines():
        if re.fullmatch(r"  ai( \S+)*", line):
            current = line.strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {path: "\n".join(lines) for path, lines in sections.items()}


@pytest.mark.parametrize(
    "args",
    [
        ["--help"],
        ["c", "-h"],
        ["c", "--help"],
        ["sessions", "list", "-h"],
        ["sessions", "list", "--help"],
        ["sessions", "publish-timer", "install", "--help"],
    ],
    ids=" ".join,
)
def test_given_any_help_form_when_invoked_then_it_prints_exactly_what_ai_h_prints(args, reference):
    assert _help(args) == reference


def test_given_every_command_path_when_its_help_is_asked_then_each_prints_exactly_what_ai_h_prints(reference):
    differing = [" ".join(path) for path, _command, _ctx in _tree() if path and _help([*path, "-h"]) != reference]

    assert differing == []


def test_given_the_click_tree_when_walked_then_every_command_path_has_its_own_section_in_tree_order(reference):
    expected = [" ".join(["ai", *path]) for path, _command, _ctx in _tree()] + ["ai internal"]

    assert list(_sections(reference)) == expected
    assert "ai sessions _run" in expected and "ai layout _apply" in expected


def test_given_the_click_tree_when_walked_then_every_option_string_appears_in_its_commands_section(reference):
    sections = _sections(reference)
    missing = [
        f"ai {' '.join(path)} {opt}".replace("ai  ", "ai ")
        for path, command, _ctx in _tree()
        for param in command.params
        if isinstance(param, click.Option)
        for opt in (*param.opts, *param.secondary_opts)
        if not re.search(rf"(?<![\w-]){re.escape(opt)}(?![\w-])", sections[" ".join(["ai", *path])])
    ]

    assert missing == []


def test_given_each_command_when_its_section_is_read_then_it_holds_its_usage_line_and_full_description(reference):
    from ai_cli.cli_help import command_description

    sections = _sections(reference)
    wrong = []
    for path, command, parent in _tree():
        ctx = click.Context(command, info_name=path[-1] if path else "ai", parent=parent)
        section = sections[" ".join(["ai", *path])]
        usage = _flatten(command.get_usage(ctx))
        if usage not in _flatten(section) or _flatten(command_description(command, ctx)) not in _flatten(section):
            wrong.append(" ".join(path) or "ai")

    assert wrong == []


def test_given_every_option_in_the_tree_when_read_then_each_has_help_text():
    unexplained = [
        f"ai {' '.join(path)} {param.opts[0]}".replace("ai  ", "ai ")
        for path, command, _ctx in _tree()
        for param in command.params
        if isinstance(param, click.Option) and not (param.help or "").strip()
    ]

    assert unexplained == []


def test_given_an_option_with_a_default_when_the_reference_is_read_then_the_default_is_shown(reference):
    section = _sections(reference)["ai exit-session"]

    assert "-t, --timeout FLOAT RANGE Seconds per teardown wait [default: 5.0; x>=0]" in _flatten(section)


def _dispatched_actions():
    """Every action name ``_dispatch_internal`` compares ``action`` against, read from its source."""
    tree = ast.parse(DISPATCH.read_text(encoding="utf-8"))
    [dispatch] = [
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_dispatch_internal"
    ]
    names = set()
    for node in ast.walk(dispatch):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "action":
            for op, right in zip(node.ops, node.comparators, strict=True):
                if isinstance(op, ast.Eq) and isinstance(right, ast.Constant):
                    names.add(right.value)
                elif isinstance(op, ast.In) and isinstance(right, ast.Tuple):
                    names.update(item.value for item in right.elts)
    return names


def test_given_the_internal_dispatcher_when_parsed_then_every_action_it_accepts_has_a_line_in_ai_h(reference):
    actions = _dispatched_actions()
    section = _sections(reference)["ai internal"]
    unlisted = sorted(
        action for action in actions if not re.search(rf"^ +ai internal {re.escape(action)}\b", section, re.M)
    )

    assert len(actions) > 40
    assert unlisted == []


def test_given_the_internal_action_table_when_compared_then_it_names_exactly_the_dispatched_actions():
    from ai_cli.internal_actions import INTERNAL_ACTIONS

    assert set(INTERNAL_ACTIONS) == _dispatched_actions()
    assert [name for name, action in INTERNAL_ACTIONS.items() if not action.description.strip()] == []


def test_given_an_unknown_internal_action_when_run_then_it_exits_1_with_the_unknown_action_usage():
    exit_code, stdout, stderr = run_cli(["ai", "internal", "no-such-action"])

    assert exit_code == 1
    assert stdout == ""
    assert "Usage: ai internal <action> [args...] (unknown action: no-such-action)" in stderr
