"""Advisory rows ``ai doctor`` prints after its tool checks: warnings that leave every launch usable."""

from __future__ import annotations

from . import config as _config
from . import output as _out
from . import transport as _transport
from .output import Tag


def emit() -> None:
    """Print the sshd advisory, then one ``aliases`` row per project alias finding (``OK`` with none)."""
    if sshd_advisory := _transport.check_local_sshd_max_startups():
        _out.emit(Tag.DOCTOR, "check", f"  WARN  {'sshd':<8} {sshd_advisory}")
    for finding in _config.project_alias_findings() or [""]:
        status, note = ("WARN", finding) if finding else ("OK  ", "no conflicting project aliases")
        _out.emit(Tag.DOCTOR, "check", f"  {status}  {'aliases':<8} {note}")
