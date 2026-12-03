#!/usr/bin/env python3
"""Generate the CLI reference, and the command index of README and the CLI guide, from the ``ai`` tree.

The help written in each command's Click declaration is the only source. This script
renders it into ``docs/reference/cli.md`` (every byte generated), and into the regions of
``README.md`` and ``docs/tools/ai-cli-usage.md`` between the ``cli-index`` markers and the
``start-resume-attach`` markers (no other byte touched). With ``-c/--check`` it writes
nothing and exits 1 with a diff when any of the three files is stale.

Usage:
  uv run python scripts/generate_docs.py           # rewrite both files
  uv run python scripts/generate_docs.py -c        # check only
  uv run python scripts/generate_docs.py -c -w DIR -R OWNER/REPO   # check, then build the wiki
"""

import argparse
import difflib
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import click

if __package__:
    from . import wiki_build
else:  # run as `python scripts/generate_docs.py`
    # Document this checkout's commands, not whichever checkout the venv's editable install
    # last pointed at. Worktrees can share one venv, and a sync in one re-points that install
    # at its own source, so `uv run --no-sync` here would import another worktree's code.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    import wiki_build

REPO = Path(__file__).resolve().parents[1]
REFERENCE = "docs/reference/cli.md"
README = "README.md"
GUIDE = "docs/tools/ai-cli-usage.md"
BEGIN = "<!-- cli-index:begin -->"
END = "<!-- cli-index:end -->"
START_BEGIN = "<!-- start-resume-attach:begin -->"
START_END = "<!-- start-resume-attach:end -->"
REGENERATE = "uv run python scripts/generate_docs.py"


class GenerateError(Exception):
    """A source file the generator cannot update safely."""


@dataclass(frozen=True)
class Entry:
    path: str
    command: click.Command
    ctx: click.Context


def _context(command: click.Command, name: str, parent: click.Context | None) -> click.Context:
    return click.Context(command, info_name=name, parent=parent, **command.context_settings)


def walk(root: click.Group, *, include_hidden: bool = True) -> Iterator[Entry]:
    """Every command, the root first, in the order ``-h`` lists them; hidden ones unless ``include_hidden`` is off."""

    def visit(command: click.Command, name: str, parent: click.Context | None) -> Iterator[Entry]:
        ctx = _context(command, name, parent)
        yield Entry(ctx.command_path, command, ctx)
        if isinstance(command, click.Group):
            for sub_name in command.list_commands(ctx):
                sub = command.get_command(ctx, sub_name)
                if sub is not None and (include_hidden or not sub.hidden):
                    yield from visit(sub, sub_name, ctx)

    yield from visit(root, root.name or "ai", None)


def anchor(path: str) -> str:
    """The heading anchor GitHub gives ``## <path>`` for a command path."""
    return path.lower().replace(" ", "-")


def _cell(text: str) -> str:
    return _inline(text).replace("|", "\\|").replace("\n", " ")


def _inline(text: str) -> str:
    # A bare <word> outside a code span would be read as an HTML tag and vanish from the page.
    parts = re.split(r"(`[^`]*`)", text)
    return "".join(part if part.startswith("`") else part.replace("<", "&lt;") for part in parts)


def _code(text: str) -> str:
    return f"`{text}`" if text else ""


def render_index(root: click.Group, link_base: str, *, include_hidden: bool = False) -> str:
    """A table of every command below the root and its summary, linking to its section.

    The README and the guide list the visible commands, as the overview in ``ai -h`` does;
    the reference lists the hidden ones too.
    """
    from ai_cli.cli_help import command_summary

    lines = ["| Command | Summary |", "|---|---|"]
    for entry in walk(root, include_hidden=include_hidden):
        if entry.ctx.parent is None:
            continue
        lines.append(
            f"| [`{entry.path}`]({link_base}#{anchor(entry.path)}) | {_cell(command_summary(entry.command))} |"
        )
    return "\n".join(lines) + "\n"


def render_start() -> str:
    """The "Start, resume, attach" rows ``ai -h`` prints, as a table."""
    from ai_cli.cli_help import START_RESUME_ATTACH

    lines = ["| Command | What it does |", "|---|---|"]
    lines += [f"| `{command}` | {_cell(text)} |" for command, text in START_RESUME_ATTACH]
    return "\n".join(lines) + "\n"


def _description(entry: Entry) -> list[str]:
    from ai_cli.cli_help import command_description, paragraphs

    out: list[str] = []
    for part in paragraphs(command_description(entry.command, entry.ctx)):
        if "\n" in part:
            out += ["```text", part, "```", ""]
        else:
            out += [_inline(part), ""]
    return out


def _arguments(entry: Entry) -> list[str]:
    rows = []
    for param in entry.command.get_params(entry.ctx):
        if isinstance(param, click.Argument):
            help_text = getattr(param, "help", None)
            rows.append(f"- `{param.make_metavar(entry.ctx)}`" + (f": {_inline(help_text)}" if help_text else ""))
    return ["Arguments:", "", *rows, ""] if rows else []


def _options(entry: Entry) -> list[str]:
    from ai_cli.cli_help import option_record

    rows = []
    for param in entry.command.get_params(entry.ctx):
        if not isinstance(param, click.Option):
            continue
        record = option_record(param, entry.ctx)
        if record is None:
            continue
        names = [*param.opts, *param.secondary_opts]
        short = ", ".join(_code(name) for name in names if not name.startswith("--"))
        long = ", ".join(_code(name) for name in names if name.startswith("--"))
        value = "" if param.is_flag or param.count else _code(param.make_metavar(entry.ctx)).replace("|", "\\|")
        rows.append(f"| {short} | {long} | {value} | {_cell(record[1])} |")
    if not rows:
        return []
    return ["| Short | Long | Value | Description |", "|---|---|---|---|", *rows, ""]


def render_reference(root: click.Group, *, internal: bool = True) -> str:
    """The full content of ``docs/reference/cli.md``; ``internal`` adds the ``ai internal`` actions."""
    entries = list(walk(root))
    prog = root.name or "ai"
    anchors = [anchor(entry.path) for entry in entries] + ([anchor(f"{prog} internal")] if internal else [])
    duplicates = sorted({a for a in anchors if anchors.count(a) > 1})
    if duplicates:
        raise GenerateError(f"command paths share a heading anchor: {', '.join(duplicates)}")
    lines = [
        "# CLI reference",
        "",
        f"<!-- Generated by `{REGENERATE}` from the command declarations in src/. Do not edit by hand. -->",
        "",
        "Every `ai` command, hidden ones included, its usage line, its description and every option in",
        "both its short and long form with its default, as the complete reference in `ai -h` prints them,",
        "then every `ai internal` action. For walk-throughs and configuration, see the",
        "[CLI guide](../tools/ai-cli-usage.md).",
        "",
        "## Commands",
        "",
        render_index(root, "", include_hidden=True).rstrip("\n"),
        "",
    ]
    for entry in entries:
        usage = " ".join([entry.path, *entry.command.collect_usage_pieces(entry.ctx)])
        lines += [f"## {entry.path}", "", "```text", usage, "```", ""]
        lines += _description(entry) + _arguments(entry) + _options(entry)
    if internal:
        lines += _internal(prog)
    return "\n".join(lines).rstrip("\n") + "\n"


def _internal(prog: str) -> list[str]:
    from ai_cli.internal_actions import INTERNAL_ACTIONS, INTERNAL_DESCRIPTION

    lines = [f"## {prog} internal", "", "```text", f"{prog} internal ACTION [ARGS]...", "```", ""]
    lines += [_inline(INTERNAL_DESCRIPTION), "", "| Action | Description |", "|---|---|"]
    for name, action in INTERNAL_ACTIONS.items():
        usage = " ".join(part for part in (f"{prog} internal {name}", action.arguments) if part)
        cell = _code(usage).replace("|", "\\|")
        lines.append(f"| {cell} | {_cell(action.description)} |")
    return [*lines, ""]


def replace_region(text: str, region: str, name: str, begin: str = BEGIN, end: str = END) -> str:
    """``text`` with only the bytes between the markers replaced by ``region``."""
    if text.count(begin) != 1 or text.count(end) != 1 or text.index(begin) > text.index(end):
        raise GenerateError(f"{name}: needs exactly one {begin} followed by exactly one {end}")
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    return f"{head}{begin}\n{region}{end}{tail}"


def _with_regions(repo: Path, rel: str, index_link_base: str, root: click.Group) -> str:
    text = (repo / rel).read_text(encoding="utf-8")
    text = replace_region(text, render_index(root, index_link_base), rel)
    return replace_region(text, render_start(), rel, START_BEGIN, START_END)


def _root() -> click.Group:
    from ai_cli.main import _cli_group

    return _cli_group


def expected(repo: Path, root: click.Group) -> dict[str, str]:
    """Each generated file's path and the content it should have."""
    return {
        REFERENCE: render_reference(root),
        README: _with_regions(repo, README, REFERENCE, root),
        GUIDE: _with_regions(repo, GUIDE, "../reference/cli.md", root),
    }


def stale(repo: Path, root: click.Group) -> str:
    """A unified diff of every generated file that differs from what it should be, or ``""``."""
    diffs = []
    for rel, content in expected(repo, root).items():
        path = repo / rel
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        if current != content:
            diffs += difflib.unified_diff(
                current.splitlines(keepends=True), content.splitlines(keepends=True), f"a/{rel}", f"b/{rel}"
            )
    return "".join(diffs)


def write(repo: Path, root: click.Group) -> list[str]:
    """Write every generated file that changed; return their paths."""
    changed = []
    for rel, content in expected(repo, root).items():
        path = repo / rel
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode("utf-8"))
            changed.append(rel)
    return changed


def build_wiki(repo: Path, root: click.Group, out_dir: Path, repository: str) -> list[Path]:
    """Build the wiki tree from ``docs/wiki/pages.toml`` into ``out_dir``."""
    return wiki_build.build_wiki(
        repo / wiki_build.MANIFEST,
        repo,
        out_dir,
        repository,
        generated={"cli-reference": lambda: (REFERENCE, render_reference(root))},
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "-c", "--check", action="store_true", help="write nothing; exit 1 with a diff when a file is stale"
    )
    parser.add_argument("-w", "--wiki-out", metavar="DIR", type=Path, help="also build the wiki tree into DIR")
    parser.add_argument(
        "-R",
        "--repository",
        metavar="OWNER/REPO",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="repository the wiki's absolute links point at (default: $GITHUB_REPOSITORY)",
    )
    args = parser.parse_args(argv)
    root = _root()
    try:
        if args.check:
            diff = stale(REPO, root)
            if diff:
                sys.stdout.write(diff)
                print(f"\nGenerated docs are stale. Run: {REGENERATE}", file=sys.stderr)
                return 1
        else:
            for rel in write(REPO, root):
                print(f"wrote {rel}")
        if args.wiki_out is not None:
            pages = build_wiki(REPO, root, args.wiki_out, args.repository)
            print(f"wiki: {len(pages)} pages in {args.wiki_out}")
    except (GenerateError, wiki_build.WikiError) as exc:
        print(f"generate_docs: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
