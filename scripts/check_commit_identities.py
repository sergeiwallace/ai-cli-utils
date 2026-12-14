#!/usr/bin/env python3
"""Refuse commits whose author, committer or co-author email is not allowlisted.

A commit's identity is public once it is pushed: the author email, the committer
email and every ``Co-authored-by:`` trailer survive a squash merge and cannot be
removed from a published branch without rewriting it. A machine whose git
identity was never set falls back to ``user@<hostname>``, which publishes an
internal hostname. This guard checks those identities before they leave the
machine and again on every pull request.

It is an allowlist, not a deny list. ``config/commit-identity.toml`` holds glob
patterns (``fnmatch``, matched case-insensitively against the whole email), and
any email no pattern matches is refused. That refuses an internal hostname and a
throwaway placeholder alike, and the list needs no private name to do it.

Which commits are checked:

- ``-r/--range A..B`` checks ``git rev-list A..B``; CI passes the pull request's
  base and head shas.
- With no range, it reads pre-commit's pre-push variables. ``PRE_COMMIT_FROM_REF``
  and ``PRE_COMMIT_TO_REF`` give the pushed range of an existing remote branch, and
  for a new branch pre-commit sets ``PRE_COMMIT_FROM_REF`` to the parent of the
  first commit no remote has. Commits already on ``-b/--base`` are left out of that range too,
  so a branch that merged the base in is not charged with the base's history. When pre-commit sets no ``PRE_COMMIT_FROM_REF`` (a new
  branch whose history reaches a root commit), the commits of
  ``PRE_COMMIT_TO_REF`` not on ``-b/--base`` (default ``origin/main``) are checked.
  With neither variable set, ``HEAD`` stands in for ``PRE_COMMIT_TO_REF``.

Exit codes: 0 every identity is allowed, 1 at least one is refused (one line per
offending identity: short sha, field, email), 2 git or the config could not be
read. Standard library and git only.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "commit-identity.toml"
DEFAULT_BASE = "origin/main"
ZERO_SHA = re.compile(r"^0+$")
TRAILER_EMAIL = re.compile(r"<([^<>]*)>")
FIELD_SEP = "\x1f"
RECORD_SEP = "\x1e"
LOG_FORMAT = (
    "%H"
    + FIELD_SEP
    + "%ae"
    + FIELD_SEP
    + "%ce"
    + FIELD_SEP
    + "%(trailers:key=Co-authored-by,valueonly,separator=%x1d)"
    + RECORD_SEP
)
TRAILER_SEP = "\x1d"
REMEDY = (
    "Set an allowlisted identity, for example "
    "`git config user.email <id>+<user>@users.noreply.github.com`, amend the unpushed "
    "commits with `git commit --amend --reset-author` (and fix any Co-authored-by "
    "trailer in the message), then push again. Patterns: config/commit-identity.toml."
)


class GitUnreadable(RuntimeError):
    pass


@dataclass(frozen=True)
class Refusal:
    sha: str
    field: str
    email: str

    def line(self) -> str:
        return f"{self.sha[:12]} {self.field} {self.email or '<empty>'}"


def load_patterns(path: Path) -> list[str]:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    entries = data.get("allow")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path}: no [[allow]] entries")
    patterns = []
    for entry in entries:
        pattern = entry.get("pattern") if isinstance(entry, dict) else None
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"{path}: every [[allow]] entry needs a non-empty pattern")
        patterns.append(pattern.lower())
    return patterns


def is_allowed(email: str, patterns: list[str]) -> bool:
    lowered = email.strip().lower()
    return bool(lowered) and any(fnmatch.fnmatchcase(lowered, pattern) for pattern in patterns)


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise GitUnreadable(f"git could not be run: {exc}") from exc
    if result.returncode != 0:
        raise GitUnreadable(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _ref_exists(repo: Path, ref: str) -> bool:
    try:
        _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except GitUnreadable:
        return False
    return True


def revisions_to_check(repo: Path, commit_range: str | None, base: str, env: dict[str, str]) -> list[str]:
    if commit_range:
        return [commit_range]
    to_ref = env.get("PRE_COMMIT_TO_REF") or "HEAD"
    if ZERO_SHA.match(to_ref):
        return []
    from_ref = env.get("PRE_COMMIT_FROM_REF", "")
    if from_ref and not ZERO_SHA.match(from_ref):
        if _ref_exists(repo, base):
            return [f"{from_ref}..{to_ref}", "--not", base]
        return [f"{from_ref}..{to_ref}"]
    if _ref_exists(repo, base):
        return [to_ref, "--not", base]
    return [to_ref]


def commit_identities(repo: Path, revisions: list[str]) -> list[tuple[str, str, str]]:
    if not revisions:
        return []
    output = _git(repo, "log", f"--format={LOG_FORMAT}", *revisions, "--")
    identities: list[tuple[str, str, str]] = []
    for record in output.split(RECORD_SEP):
        record = record.strip("\n")
        if not record:
            continue
        sha, author, committer, trailers = [*record.split(FIELD_SEP), "", "", ""][:4]
        identities.append((sha, "author", author))
        identities.append((sha, "committer", committer))
        for trailer in trailers.split(TRAILER_SEP):
            trailer = trailer.strip()
            if not trailer:
                continue
            match = TRAILER_EMAIL.search(trailer)
            identities.append((sha, "co-author", match.group(1) if match else trailer))
    return identities


def find_refusals(repo: Path, revisions: list[str], patterns: list[str]) -> list[Refusal]:
    return [
        Refusal(sha, field, email)
        for sha, field, email in commit_identities(repo, revisions)
        if not is_allowed(email, patterns)
    ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-r", "--range", dest="commit_range", help="commit range A..B to check")
    parser.add_argument("-b", "--base", default=DEFAULT_BASE, help="ref a new branch is compared against")
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG, help="allowlist TOML file")
    parser.add_argument("-C", "--repo", type=Path, default=Path.cwd(), help="repository to read")
    return parser


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        patterns = load_patterns(args.config)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"commit identities: config unreadable: {exc}", file=sys.stderr)
        return 2
    try:
        revisions = revisions_to_check(
            args.repo, args.commit_range, args.base, dict(os.environ if env is None else env)
        )
        refusals = find_refusals(args.repo, revisions, patterns)
    except GitUnreadable as exc:
        print(f"commit identities: {exc}", file=sys.stderr)
        return 2
    if not refusals:
        return 0
    print("commit identities: refused, no allowlist pattern matches:", file=sys.stderr)
    for refusal in refusals:
        print(f"  {refusal.line()}", file=sys.stderr)
    print(REMEDY, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
