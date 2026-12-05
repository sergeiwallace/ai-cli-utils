"""Command text shared by ``ai -h`` and the generated CLI reference.

Every ``-h``/``--help`` in the tree prints the root's help: the overview, then the
complete reference :func:`format_reference` generates from the live command tree.

The help written in each command's Click declaration is the only source of its
description. :func:`command_description` turns it into the text both the help
screens and ``scripts/generate_docs.py`` print, so the two cannot disagree.
:data:`START_RESUME_ATTACH` is the one source of the "Start, resume, attach" rows
``ai -h``, the README and the CLI guide all print.
"""

import copy
import sys
import textwrap

import click

#: The CLI guide's path in the repository; ``ai -h`` ends with its URL.
GUIDE_PATH = "docs/tools/ai-cli-usage.md"

#: How to start, resume and attach to a session: (command, what it does).
START_RESUME_ATTACH = (
    (
        "ai c NAME",
        "Start a Claude Code session named NAME. When NAME's tmux session is already running, attach to it "
        "instead; `ai attach` is not needed for a session `ai` started",
    ),
    ("ai g NAME", "The same for Antigravity (`agy`); `ai p NAME` for Pi and `ai cx NAME` for Codex"),
    (
        "ai c NAME -r",
        "Resume NAME's existing session, running or stopped (NAME is its title, first name or index); refuses, "
        "creating nothing, when no session holds NAME",
    ),
    ("ai c NAME -R -r", "The same on the default remote machine; -m ALIAS picks another configured machine"),
    (
        "ai c -t NAME",
        "Start a throwaway probe session: it holds no first name, its worktree lives outside the repo, it is "
        "never a session home and it is never relaunched at boot",
    ),
    (
        "ai c NAME -P",
        "Start NAME even though a recorded migration to it is partial (-P/--allow-partial-migration); the parts "
        "left go into the launch log. To finish the migration instead, run the `ai migrate-session OLD NEW "
        "--finish` command the refusal prints",
    ),
    ("ai cos -r", "Resume this machine's chief-of-staff session"),
    (
        "ai sessions",
        "List running sessions within the machine profile's visibility limit. "
        "Use `ai sessions list -a` to include other session states",
    ),
)

# Wide enough that wrapping never splits an ordinary paragraph: each one comes back
# as a single line, while a ``\b`` paragraph keeps the line breaks it was written with.
_UNWRAPPED = 1_000_000


def command_description(command: click.Command, ctx: click.Context) -> str:
    """The command's complete help text, formatted by Click's own rules, or ``""``.

    Click's cleanup applies: indentation is removed, text after ``\\f`` is dropped and a
    deprecation label is appended. Paragraphs are separated by a blank line; an
    ordinary paragraph is one line and a ``\\b`` paragraph keeps its own line breaks.
    """
    formatter = click.HelpFormatter(width=_UNWRAPPED, max_width=_UNWRAPPED)
    command.format_help_text(ctx, formatter)
    return textwrap.dedent(formatter.getvalue()).strip("\n")


def command_summary(command: click.Command) -> str:
    """A one-line label for compact indexes: ``short_help`` when set, else the first sentence."""
    return command.get_short_help_str(limit=sys.maxsize)


def paragraphs(description: str) -> list[str]:
    """Split a :func:`command_description` into its paragraphs."""
    return [part for part in description.split("\n\n") if part]


def _for_definition_list(description: str) -> str:
    # write_dl rewraps every paragraph unless it carries Click's no-rewrap marker.
    return "\n\n".join(f"\b\n{part}" if "\n" in part else part for part in paragraphs(description))


class OneHelpContext(click.Context):
    """A context whose help is always the root command's help, whatever level asked for it."""

    def get_help(self) -> str:
        root = self.find_root()
        return root.command.get_help(root)


def _interactive() -> bool:
    """Whether a person reads the help: both stdin and stdout are a terminal."""
    return sys.stdin.isatty() and click.get_text_stream("stdout").isatty()


def _show_help(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """Click's help callback, through Click's pager on a terminal.

    The help is the whole reference, far longer than a terminal, so printed straight it
    scrolls off the screen. ``click.echo_via_pager`` honours ``$PAGER`` and falls back to
    ``less`` or ``more`` on every platform; piped or redirected, the text prints unchanged.
    """
    if not value or ctx.resilient_parsing:
        return
    text = ctx.get_help()
    if _interactive():
        click.echo_via_pager(text + "\n", color=ctx.color)
    else:
        click.echo(text, color=ctx.color)
    ctx.exit()


class PagedHelp:
    """A command whose ``-h``/``--help`` goes through :func:`_show_help`."""

    def get_help_option(self, ctx: click.Context) -> click.Option | None:
        option = super().get_help_option(ctx)  # type: ignore[misc]
        if option is not None:
            option.callback = _show_help
        return option


class PagedHelpCommand(PagedHelp, click.Command):
    """A plain command in the ``ai`` tree; :meth:`HelpGroup.add_command` gives every plain command this class."""


class HelpGroup(PagedHelp, click.Group):
    """A group whose command list prints each command's complete description.

    Click's default list prints the first sentence cut to fit one line. Every group
    in the ``ai`` tree uses this class; subgroups inherit it through ``group_class``.
    The group and every command added to it render their help through
    :class:`OneHelpContext`, so ``-h`` at any level prints the root's help.
    """

    context_class = OneHelpContext

    def add_command(self, cmd: click.Command, name: str | None = None) -> None:
        cmd.context_class = OneHelpContext
        if type(cmd) is click.Command:
            cmd.__class__ = PagedHelpCommand
        super().add_command(cmd, name)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        rows = []
        for name in self.list_commands(ctx):
            command = self.get_command(ctx, name)
            if command is None or command.hidden:
                continue
            rows.append((name, _for_definition_list(command_description(command, ctx))))
        if rows:
            with formatter.section("Commands"):
                formatter.write_dl(rows)


HelpGroup.group_class = HelpGroup
HelpGroup.command_class = PagedHelpCommand


def guide_url() -> str:
    """The CLI guide's URL, from the installed distribution's ``Repository`` project URL."""
    from importlib import metadata

    try:
        entries = metadata.metadata("ai-cli-utils").get_all("Project-URL") or []
    except metadata.PackageNotFoundError:
        entries = []
    for entry in entries:
        label, _, url = entry.partition(",")
        if label.strip().casefold() == "repository" and url.strip():
            return f"{url.strip().rstrip('/')}/blob/main/{GUIDE_PATH}"
    return GUIDE_PATH


def command_tree(group: click.Group, ctx: click.Context) -> list[tuple[int, str, click.Command]]:
    """Every visible command below ``group`` as (depth, name, command), each group followed by its own."""
    rows = []
    for name in group.list_commands(ctx):
        command = group.get_command(ctx, name)
        if command is None or command.hidden:
            continue
        rows.append((0, name, command))
        if isinstance(command, click.Group):
            sub_ctx = click.Context(command, info_name=name, parent=ctx)
            rows += [(depth + 1, sub, cmd) for depth, sub, cmd in command_tree(command, sub_ctx)]
    return rows


def reference_tree(group: click.Group, ctx: click.Context) -> list[tuple[click.Command, click.Context]]:
    """Every command below ``group``, hidden ones included, each with its context, in ``-h`` order."""
    rows = []
    for name in group.list_commands(ctx):
        command = group.get_command(ctx, name)
        if command is None:
            continue
        sub_ctx = click.Context(command, info_name=name, parent=ctx, **command.context_settings)
        rows.append((command, sub_ctx))
        if isinstance(command, click.Group):
            rows += reference_tree(command, sub_ctx)
    return rows


def option_record(param: click.Option, ctx: click.Context) -> tuple[str, str] | None:
    """The option's help row with nothing withheld: shown even when hidden, its default shown when it has one."""
    shown = copy.copy(param)
    shown.hidden = False
    if not isinstance(shown.show_default, str):
        shown.show_default = True
    return shown.get_help_record(ctx)


def format_reference(root: click.Command, ctx: click.Context, formatter: click.HelpFormatter) -> None:
    """Every command, its usage line, its full description and every option with its default."""
    entries = [(root, ctx)]
    if isinstance(root, click.Group):
        entries += reference_tree(root, ctx)
    formatter.write_paragraph()
    formatter.write("Complete reference:\n")
    for command, command_ctx in entries:
        block = click.HelpFormatter(width=formatter.width - 4, max_width=formatter.width - 4)
        block.write_usage(command_ctx.command_path, " ".join(command.collect_usage_pieces(command_ctx)))
        command.format_help_text(command_ctx, block)
        records = [
            record
            for param in command.get_params(command_ctx)
            if isinstance(param, click.Option) and (record := option_record(param, command_ctx))
        ]
        if records:
            with block.section("Options"):
                block.write_dl(records)
        formatter.write_paragraph()
        formatter.write(f"  {command_ctx.command_path}\n")
        formatter.write(textwrap.indent(block.getvalue(), "    "))
    formatter.write_paragraph()
    formatter.write(f"  {ctx.command_path} internal\n")
    formatter.write(textwrap.indent(_internal_block(ctx.command_path, formatter.width - 4), "    "))


def _internal_block(prog: str, width: int) -> str:
    from .internal_actions import INTERNAL_ACTIONS, INTERNAL_DESCRIPTION

    block = click.HelpFormatter(width=width, max_width=width)
    block.write_usage(f"{prog} internal", "ACTION [ARGS]...")
    block.write_paragraph()
    with block.indentation():
        block.write_text(INTERNAL_DESCRIPTION)
    with block.section("Actions"):
        for index, (name, action) in enumerate(INTERNAL_ACTIONS.items()):
            if index:
                block.write_paragraph()
            block.write_usage(f"{prog} internal {name}", action.arguments, prefix="")
            with block.indentation():
                block.write_text(action.description)
    return block.getvalue()


class RootHelpGroup(HelpGroup):
    """The root group: its help is the one help every ``-h``/``--help`` in the tree prints.

    It prints how to start, resume and attach, the options and the whole command tree one
    line per command, then the complete reference, and it ends with the CLI guide's URL.
    """

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        self.format_usage(ctx, formatter)
        self.format_help_text(ctx, formatter)
        with formatter.section("Start, resume, attach"):
            formatter.write_dl(list(START_RESUME_ATTACH))
        self.format_options(ctx, formatter)
        self.format_epilog(ctx, formatter)
        format_reference(self, ctx, formatter)
        formatter.write_paragraph()
        formatter.write(f"Full CLI guide: {guide_url()}\n")

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        rows = [("  " * depth + name, command_summary(command)) for depth, name, command in command_tree(self, ctx)]
        if rows:
            with formatter.section("Commands"):
                formatter.write_dl(rows)
