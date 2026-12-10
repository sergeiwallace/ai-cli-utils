#!/usr/bin/env python3
"""Tie each PR branch to one real Beads task, and the task back to its PR.

``check-push`` gates new remote branches under ``refs/heads/wt/``:

- With ``--pre-push-stdin --remote-url URL``, reads git's pre-push stdin lines and
  checks only lines that create a new remote branch under ``refs/heads/wt/``.
- Without ``--pre-push-stdin`` (invoked from pre-commit's ``pre-push`` stage), reads
  ``PRE_PUSH_LINES`` when set by a hook chain or else inspects pre-commit's
  ``PRE_COMMIT_*`` environment variables.

The branch's task id is resolved against one bounded ``bd list --id`` read of the
repository's Beads store, and the push is refused unless exactly one open task
resolves. An unreadable store fails closed. Any new branch matching a
``[task_gate] exempt_branches`` pattern (per ``/`` segment, so ``*`` never spans
``/``) passes without a store read and prints the configured reason to stderr.

``link --pr N --task ID`` adds the bd label ``pr:<repo>#N`` to the task only when
absent, and reads it back.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

try:
    from py_interpreter_bootstrap import ensure_supported_python
except ModuleNotFoundError:

    def ensure_supported_python(minimum: tuple[int, int] = (3, 11)) -> None:
        if sys.version_info < minimum:
            sys.exit(
                f"pr_task_link.py needs Python {minimum[0]}.{minimum[1]} or newer; this is {sys.version.split()[0]}"
            )


ensure_supported_python()

ZERO_SHA = re.compile(r"^0+$")
NEW_BRANCH_PREFIX = "refs/heads/wt/"
REMOTE_SLUG = re.compile(r"[:/]([^/:\s]+/[^/:\s]+?)(?:\.git)?/?$")
OPEN_STATUSES = "open,in_progress,blocked"
WT_BRANCH_PARTS = 3
PRE_PUSH_FIELDS = 4
HOST_PREFIX_IN_BRANCH = re.compile(r"(^|/)[0-9a-z-]*?--", re.IGNORECASE)
SLUG_SPLIT = re.compile(r"[-_/]")
SLUG_TOKEN = re.compile(r"[0-9a-z]{3,}(?:\.[0-9]+)*", re.IGNORECASE)
ISSUE_PREFIX_YAML = re.compile(r"^\s*issue[-_]prefix\s*:\s*['\"]?([A-Za-z0-9][A-Za-z0-9-]*)['\"]?\s*(?:#.*)?$")
BD_ENV_OVERRIDES = {
    "BD_EXPORT_GIT_ADD": "false",
    "BD_NO_REMOTE_ADOPT": "1",
}
CONFIG_ENV_VARS = ("AIH_MERGE_RANK_CONFIG", "TASK_GATE_CONFIG")
DEFAULT_CONFIG_PATHS = ("config/merge-rank.toml", "config/task-gate.toml")
DEFAULT_TIMEOUT_SECONDS = 120
REPAIR = (
    "Name the branch after a real open task: find one with `bd search <words>`, "
    "or file one with `bd-new`, then push it as wt/<session>/<task-id>-<slug>."
)


class StoreUnreadable(RuntimeError):
    pass


def bd_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(BD_ENV_OVERRIDES)
    return env


def run_cmd(
    argv: list[str],
    cwd: Path | None = None,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise StoreUnreadable(f"{argv[0]} could not run: {error}") from None


def json_pages(text: str) -> Any:
    decoder = json.JSONDecoder()
    pages: list[Any] = []
    index = 0
    body = text.strip()
    while index < len(body):
        try:
            page, index = decoder.raw_decode(body, index)
        except json.JSONDecodeError as error:
            raise StoreUnreadable(f"invalid JSON from bd: {error}") from None
        pages.append(page)
        while index < len(body) and body[index].isspace():
            index += 1
    if not pages:
        raise StoreUnreadable("bd printed no JSON")
    if len(pages) == 1:
        return pages[0]
    if all(isinstance(page, list) for page in pages):
        return [item for page in pages for item in page]
    return pages


def repo_root(git_command: list[str], timeout: int = DEFAULT_TIMEOUT_SECONDS) -> Path:
    try:
        done = run_cmd(
            [*git_command, "rev-parse", "--show-toplevel"],
            timeout=timeout,
        )
    except StoreUnreadable:
        return Path.cwd()
    if done.returncode == 0 and done.stdout.strip():
        return Path(done.stdout.strip())
    return Path.cwd()


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise StoreUnreadable(f"{path}: unreadable config: {error}") from None


def load_config(path: Path | None = None) -> dict[str, Any]:
    chosen = path
    if chosen is None:
        for env_name in CONFIG_ENV_VARS:
            raw = os.environ.get(env_name)
            if raw:
                chosen = Path(raw)
                break
    cfg: dict[str, Any] = {}
    if chosen is not None:
        cfg = _read_toml(chosen)
    else:
        root = repo_root(["git"])
        for rel in DEFAULT_CONFIG_PATHS:
            candidate = root / rel
            if candidate.is_file():
                cfg = _read_toml(candidate)
                chosen = candidate
                break
    cfg.setdefault("bd_command", ["bd"])
    cfg.setdefault("git_command", ["git"])
    cfg.setdefault("command_timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if chosen is not None:
        cfg["_path"] = str(chosen)
    return cfg


def bd(cfg: dict[str, Any], args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return run_cmd(
        [*cfg["bd_command"], *args],
        cwd=cwd,
        timeout=int(cfg["command_timeout_seconds"]),
        env=bd_env(),
    )


def new_wt_branches(lines: list[str]) -> list[str]:
    found: list[str] = []
    for line in lines:
        parts = line.split()
        if len(parts) != PRE_PUSH_FIELDS:
            continue
        _local_ref, local_sha, remote_ref, remote_sha = parts
        if ZERO_SHA.match(local_sha) or not ZERO_SHA.match(remote_sha):
            continue
        if remote_ref.startswith(NEW_BRANCH_PREFIX):
            found.append(remote_ref.removeprefix("refs/heads/"))
    return found


def extract_slug(url: str) -> str | None:
    match = REMOTE_SLUG.search(url.strip())
    return match.group(1) if match else None


def repo_slug(cfg: dict[str, Any], url: str) -> str | None:
    wanted = extract_slug(url)
    if wanted is None:
        return None
    repos = cfg.get("repos") or {}
    if not repos:
        return wanted
    wanted_lower = wanted.lower()
    return next((slug for slug in repos if slug.lower() == wanted_lower), None)


def _prefix_from_yaml(store_dir: Path) -> str | None:
    config_yaml = store_dir / ".beads" / "config.yaml"
    if not config_yaml.is_file():
        return None
    try:
        lines = config_yaml.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        match = ISSUE_PREFIX_YAML.match(line)
        if match:
            return match.group(1).upper()
    return None


def _discover_prefix(cfg: dict[str, Any], store_dir: Path) -> str:
    from_yaml = _prefix_from_yaml(store_dir)
    if from_yaml:
        return from_yaml
    done = bd(cfg, ["config", "get", "issue_prefix"], store_dir)
    if done.returncode:
        raise StoreUnreadable(f"bd config get issue_prefix exited {done.returncode}: {done.stderr.strip()[:200]}")
    prefix = done.stdout.strip().strip("'\"")
    if not prefix:
        raise StoreUnreadable("bd config get issue_prefix returned no prefix")
    return prefix.upper()


def resolve_stores(
    cfg: dict[str, Any],
    slug: str,
    *,
    require_store: bool = False,
) -> tuple[list[str], dict[str, Path]] | None:
    repos = cfg.get("repos") or {}
    if repos:
        entry = repos.get(slug)
        if entry is None:
            return None
        stores = [str(prefix).upper() for prefix in entry.get("stores", [])]
        raw_paths = entry.get("store_paths") or {}
        paths = {}
        for prefix in stores:
            raw = raw_paths.get(prefix) or raw_paths.get(prefix.lower())
            if not raw:
                raise StoreUnreadable(f"no store_path configured for {prefix}")
            paths[prefix] = Path(str(raw)).expanduser()
        return stores, paths

    gate = cfg.get("task_gate") or {}
    root = repo_root(cfg["git_command"], int(cfg["command_timeout_seconds"]))
    store_dir = Path(str(gate["store_path"])).expanduser() if gate.get("store_path") else root
    configured = [str(prefix).upper() for prefix in (gate.get("stores") or [])]
    if not configured and not (store_dir / ".beads").is_dir():
        if require_store or gate.get("require_store"):
            raise StoreUnreadable(f"no .beads store found in {store_dir}")
        return None
    stores = configured or [_discover_prefix(cfg, store_dir)]
    return stores, dict.fromkeys(stores, store_dir)


def _prefix_alt(prefixes: list[str]) -> str:
    ordered = sorted({p.upper() for p in prefixes if p}, key=len, reverse=True)
    return "|".join(re.escape(prefix) for prefix in ordered)


def _slug_of(branch: str, prefixes: list[str]) -> str:
    parts = branch.split("/", WT_BRANCH_PARTS - 1)
    if len(parts) < WT_BRANCH_PARTS or parts[0] != "wt":
        return branch
    owner = HOST_PREFIX_IN_BRANCH.sub(r"\1", parts[1])
    alt = _prefix_alt(prefixes)
    if alt and re.fullmatch(
        rf"(?:{alt})-[0-9a-z]{{3,}}(?:\.[0-9]+)*",
        owner,
        re.IGNORECASE,
    ):
        return branch
    return re.sub(re.escape(owner), " ", parts[2], flags=re.IGNORECASE)


def branch_candidates(branch: str, prefixes: list[str]) -> list[str]:
    found: list[str] = []
    alt = _prefix_alt(prefixes)
    if alt:
        slug = HOST_PREFIX_IN_BRANCH.sub(r"\1", _slug_of(branch, prefixes))
        issue_re = re.compile(
            rf"(?<![0-9a-z])({alt})-([0-9a-z]{{3,}}(?:\.[0-9]+)*)"
            r"(?![0-9a-z])(?!(?:-firstmate)?-[0-9]+(?![0-9a-z]))",
            re.IGNORECASE,
        )
        match = issue_re.search(slug)
        if match:
            found.append(f"{match.group(1).upper()}-{match.group(2).lower()}")
    parts = branch.split("/", WT_BRANCH_PARTS - 1)
    if len(parts) == WT_BRANCH_PARTS and parts[0] == "wt":
        tail = HOST_PREFIX_IN_BRANCH.sub(r"\1", parts[2])
        for token in SLUG_SPLIT.split(tail):
            if SLUG_TOKEN.fullmatch(token):
                found += [f"{prefix.upper()}-{token.lower()}" for prefix in prefixes]
    return list(dict.fromkeys(found))


def known_ids(rows: list[dict[str, Any]]) -> dict[str, str]:
    known: dict[str, str] = {}
    for row in rows:
        issue_id = str(row["id"])
        known[issue_id.lower()] = issue_id
        display = (row.get("metadata") or {}).get("display_id")
        if display:
            known[str(display).lower()] = issue_id
    return known


def _tokens_to_ids(
    text: str,
    known: dict[str, str],
    prefixes: list[str],
) -> list[str]:
    alt = _prefix_alt(prefixes)
    if not alt:
        return []
    id_re = re.compile(
        rf"(?<![0-9a-z])(?:{alt})-[0-9a-z]+(?:[-.][0-9a-z]+)*",
        re.IGNORECASE,
    )
    head_re = re.compile(
        rf"({alt})-([0-9a-z]+(?:\.[0-9]+)*)",
        re.IGNORECASE,
    )
    found: list[str] = []
    for token in id_re.findall(text or ""):
        candidates: list[str | None] = [known.get(token.lower())]
        head = head_re.match(token)
        if head:
            canonical = f"{head.group(1).upper()}-{head.group(2).lower()}"
            candidates.append(known.get(canonical.lower()))
        chosen = next((item for item in candidates if item), None)
        if chosen and chosen not in found:
            found.append(chosen)
    return found


def branch_ids(
    branch: str,
    known: dict[str, str],
    prefixes: list[str],
) -> list[str]:
    tail = branch.split("/", WT_BRANCH_PARTS - 1)[-1]
    raw = branch_candidates(branch, prefixes) + _tokens_to_ids(tail, known, prefixes)
    return list(dict.fromkeys(known[item.lower()] for item in raw if item.lower() in known))


def open_rows(
    cfg: dict[str, Any],
    store_dir: Path,
    ids: list[str],
) -> list[dict[str, Any]]:
    argv = [
        "list",
        "--id",
        ",".join(ids),
        "--status",
        OPEN_STATUSES,
        "--limit",
        "0",
        "--brief",
        "--json",
    ]
    done = bd(cfg, argv, store_dir)
    if done.returncode:
        raise StoreUnreadable(f"bd list exited {done.returncode}: {done.stderr.strip()[:200]}")
    rows = json_pages(done.stdout)
    if not isinstance(rows, list):
        raise StoreUnreadable("bd list returned no JSON list")
    return rows


def branch_tasks(
    cfg: dict[str, Any],
    prefixes: list[str],
    store_paths: dict[str, Path],
    branch: str,
) -> tuple[list[str], list[str]]:
    candidates = branch_candidates(branch, prefixes)
    rows: list[dict[str, Any]] = []
    for prefix in prefixes:
        ids = [c for c in candidates if c.startswith(f"{prefix}-")]
        if ids:
            rows += open_rows(cfg, store_paths[prefix], ids)
    known = known_ids(rows)
    return branch_ids(branch, known, prefixes), candidates


def segment_match(branch: str, pattern: str) -> bool:
    """Glob match per ``/`` segment, so a ``*`` never spans a ``/``."""
    parts, globs = branch.split("/"), pattern.split("/")
    return len(parts) == len(globs) and all(
        fnmatch.fnmatchcase(part, glob) for part, glob in zip(parts, globs, strict=True)
    )


def check_push(cfg: dict[str, Any], lines: list[str], url: str) -> int:
    branches = new_wt_branches(lines)
    if not branches:
        return 0
    slug = repo_slug(cfg, url)
    if slug is None:
        return 0
    gate = cfg.get("task_gate") or {}
    exempt = gate.get("exempt_branches") or []
    resolved: tuple[list[str], dict[str, Path]] | None = None
    resolved_checked = False
    refused = 0
    for branch in branches:
        if any(segment_match(branch, pattern) for pattern in exempt):
            print(
                f"pre-push: new branch {branch} is exempt from the task check: {gate.get('exempt_reason', '')}",
                file=sys.stderr,
            )
            continue
        try:
            if not resolved_checked:
                resolved = resolve_stores(cfg, slug)
                resolved_checked = True
            if resolved is None:
                continue
            prefixes, store_paths = resolved
            tasks, looked = branch_tasks(cfg, prefixes, store_paths, branch)
        except StoreUnreadable as error:
            print(
                f"pre-push: refused: new branch {branch}: task store unreadable "
                f"({error}); no branch is created without a verified open task. "
                "Retry once the store reads.",
                file=sys.stderr,
            )
            refused = 1
            continue
        if len(tasks) == 1:
            print(
                f"pre-push: new branch {branch} is tied to open task {tasks[0]}",
                file=sys.stderr,
            )
            continue
        stores = ", ".join(prefixes)
        named = ", ".join(looked) or "no task id"
        what = (
            f"names {len(tasks)} open tasks ({', '.join(tasks)}); name exactly one"
            if tasks
            else f"names no open task in {stores} (looked for: {named})"
        )
        print(
            f"pre-push: refused: new branch {branch} {what}. {REPAIR}",
            file=sys.stderr,
        )
        refused = 1
    return refused


def _pre_commit_push_lines(cfg: dict[str, Any]) -> tuple[list[str], str] | None:
    remote_url = os.environ.get("PRE_COMMIT_REMOTE_URL", "")
    pre_push_lines = os.environ.get("PRE_PUSH_LINES", "")
    if pre_push_lines:
        return pre_push_lines.splitlines(), remote_url
    remote_ref = os.environ.get("PRE_COMMIT_REMOTE_BRANCH", "")
    local_sha = os.environ.get("PRE_COMMIT_TO_REF", "")
    local_ref = os.environ.get("PRE_COMMIT_LOCAL_BRANCH", remote_ref)
    if not remote_url or not remote_ref.startswith(NEW_BRANCH_PREFIX) or (local_sha and ZERO_SHA.match(local_sha)):
        return None
    remote_name = os.environ.get("PRE_COMMIT_REMOTE_NAME", "")
    branch = remote_ref.removeprefix("refs/heads/")
    if remote_name and "/" not in remote_name and ":" not in remote_name:
        with contextlib.suppress(StoreUnreadable):
            probe = run_cmd(
                [
                    *cfg["git_command"],
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"refs/remotes/{remote_name}/{branch}",
                ],
                timeout=int(cfg["command_timeout_seconds"]),
            )
            if probe.returncode == 0:
                return None
    sha = local_sha or ("1" * 40)
    return [f"{local_ref} {sha} {remote_ref} {'0' * 40}"], remote_url


def pr_link_label(slug: str, number: int) -> str:
    return f"pr:{slug.split('/')[-1]}#{number}"


def _match_prefix(task: str, prefixes: list[str]) -> str | None:
    upper = task.upper()
    for prefix in sorted(prefixes, key=len, reverse=True):
        if upper.startswith(f"{prefix.upper()}-"):
            return prefix
    return None


def task_labels(
    cfg: dict[str, Any],
    prefixes: list[str],
    store_paths: dict[str, Path],
    task: str,
) -> tuple[str, list[str]]:
    prefix = _match_prefix(task, prefixes)
    if prefix is None:
        raise StoreUnreadable(f"{task} is not in this repository's stores")
    done = bd(cfg, ["show", task, "--json"], store_paths[prefix])
    if done.returncode:
        raise StoreUnreadable(f"bd show {task} exited {done.returncode}: {done.stderr.strip()[:200]}")
    found = json_pages(done.stdout)
    row = found[0] if isinstance(found, list) and found else found
    if not isinstance(row, dict):
        raise StoreUnreadable(f"bd show {task} returned no issue")
    return prefix, list(row.get("labels") or [])


def link(cfg: dict[str, Any], slug: str, number: int, task: str) -> int:
    label = pr_link_label(slug, number)
    try:
        resolved = resolve_stores(cfg, slug, require_store=True)
        if resolved is None:
            raise StoreUnreadable(f"repository {slug} has no configured store")
        prefixes, store_paths = resolved
        prefix, labels = task_labels(cfg, prefixes, store_paths, task)
        if label in labels:
            print(f"{task} already carries {label}")
            return 0
        done = bd(cfg, ["label", "add", task, label], store_paths[prefix])
        if done.returncode:
            raise StoreUnreadable(f"bd label add exited {done.returncode}: {done.stderr.strip()[:200]}")
        _, after = task_labels(cfg, prefixes, store_paths, task)
        if label not in after:
            raise StoreUnreadable(f"{label} is not on {task} after bd label add")
    except StoreUnreadable as error:
        print(f"pr_task_link: link refused: {error}", file=sys.stderr)
        return 1
    print(f"{task} now carries {label} (read back)")
    return 0


def origin_slug(cfg: dict[str, Any]) -> str | None:
    try:
        done = run_cmd(
            [*cfg["git_command"], "remote", "get-url", "origin"],
            timeout=int(cfg["command_timeout_seconds"]),
        )
    except StoreUnreadable:
        return None
    return repo_slug(cfg, done.stdout) if done.returncode == 0 else None


def main(argv: list[str] | None = None) -> int:
    description = (__doc__ or "").splitlines()[0]
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("-c", "--config", type=Path)
    verbs = parser.add_subparsers(dest="verb", required=True)
    push = verbs.add_parser("check-push")
    push.add_argument("-s", "--pre-push-stdin", action="store_true")
    push.add_argument("-u", "--remote-url")
    tie = verbs.add_parser("link")
    tie.add_argument("-p", "--pr", type=int, required=True)
    tie.add_argument("-t", "--task", required=True)
    tie.add_argument("-r", "--repo", help="owner/name; defaults to origin's")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except StoreUnreadable as error:
        print(f"pr_task_link: refused: {error}", file=sys.stderr)
        return 1
    if args.verb == "check-push":
        if args.pre_push_stdin:
            if not args.remote_url:
                parser.error("--remote-url is required with --pre-push-stdin")
            return check_push(cfg, sys.stdin.read().splitlines(), args.remote_url)
        context = _pre_commit_push_lines(cfg)
        if context is None:
            return 0
        lines, env_url = context
        return check_push(cfg, lines, args.remote_url or env_url)
    slug = args.repo or origin_slug(cfg)
    repos = cfg.get("repos") or {}
    if not slug or (repos and slug not in repos):
        print(
            f"pr_task_link: link refused: repository {slug} is not in the rank config",
            file=sys.stderr,
        )
        return 1
    return link(cfg, slug, args.pr, args.task)


if __name__ == "__main__":
    sys.exit(main())
