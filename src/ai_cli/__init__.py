"""ai_cli package."""

from typing import TYPE_CHECKING

__version__ = "0.9.0"

if TYPE_CHECKING:
    from .live_sessions import live_codex_sessions as live_codex_sessions


def __getattr__(name: str):
    if name == "live_codex_sessions":
        from .live_sessions import live_codex_sessions

        return live_codex_sessions
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
