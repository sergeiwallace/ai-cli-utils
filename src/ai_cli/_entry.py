"""Lightweight CLI entry point with fast paths for latency-sensitive hooks."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> None:
    """Dispatch latency-sensitive statusline/title commands without loading the full CLI."""
    args = sys.argv[1:] if argv is None else argv
    if args == ["quota", "render-statusline"]:
        from .agy_quota import cmd_render_agy_statusline

        raise SystemExit(cmd_render_agy_statusline())
    if args == ["sessions", "render-title"]:
        from .agy_quota import cmd_render_agy_title

        raise SystemExit(cmd_render_agy_title())

    from .main import cli

    cli()


if __name__ == "__main__":
    main()
