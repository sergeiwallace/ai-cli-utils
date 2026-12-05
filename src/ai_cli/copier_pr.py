"""Publish an isolated template update as a pull request."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .copier_recovery import _template_tip
from .git_repair import _git_env


@dataclass(frozen=True)
class PendingUpdatePR:
    number: int
    url: str


def _command_error_detail(result: subprocess.CompletedProcess[str], *, limit: int = 1000) -> str:
    """Return a concise sanitized tail of command output for failure diagnostics."""
    parts = [part.strip() for part in (result.stdout, result.stderr) if part and part.strip()]
    if not parts:
        return ""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in "\n".join(parts).replace("\r", "\n").splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    if len(cleaned) > limit:
        return "..." + cleaned[-(limit - 3) :].lstrip()
    return cleaned


def _record_pr_branch_durability(wt_dir: Path, branch: str, env: dict[str, str], *, pushed: bool) -> None:
    """Record PR branch durability metadata so ref-delete guards allow cleaning the worktree branch."""
    git = ["git", "-C", str(wt_dir)]

    def run_git(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                [*git, *args], cwd=wt_dir, capture_output=True, text=True, env=env, timeout=120, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    wt_branch_res = run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    if wt_branch_res is None or wt_branch_res.returncode != 0:
        return
    wt_branch = wt_branch_res.stdout.strip()
    if not wt_branch or wt_branch == "HEAD":
        return

    ref = f"refs/heads/{branch}"
    remote_ref = f"refs/remotes/origin/{branch}"
    head_res = run_git(["rev-parse", "--verify", "--quiet", "HEAD"])
    head_oid = head_res.stdout.strip() if head_res is not None and head_res.returncode == 0 else ""
    remote_res = run_git(["rev-parse", "--verify", "--quiet", remote_ref])
    remote_oid = remote_res.stdout.strip() if remote_res is not None and remote_res.returncode == 0 else ""

    if not pushed or not head_oid or remote_oid != head_oid:
        fetched = run_git(["fetch", "origin", f"+{ref}:{remote_ref}"])
        if fetched is None or fetched.returncode != 0:
            return
        remote_res = run_git(["rev-parse", "--verify", "--quiet", remote_ref])
        remote_oid = remote_res.stdout.strip() if remote_res is not None and remote_res.returncode == 0 else ""

    if head_oid and remote_oid == head_oid:
        key, value = f"branch.{wt_branch}.aih-backup", f"origin:{ref}"
    elif remote_oid:
        key, value = f"branch.{wt_branch}.aih-target", remote_ref
    else:
        return

    run_git(["config", key, value])


def _open_update_pr(wt_dir: Path, project_name: str, source: str) -> PendingUpdatePR:
    """Reuse an open PR or publish a versioned branch and open a PR for it."""
    _, short = _template_tip(source)
    branch = f"copier-update/{short}"
    ref = f"refs/heads/{branch}"
    env = {**_git_env(), "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}

    def run(args: list[str], operation: str, *, acceptable: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(args, cwd=wt_dir, capture_output=True, text=True, env=env, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"{operation} could not run ({type(exc).__name__})") from exc
        if result.returncode not in acceptable:
            detail = _command_error_detail(result)
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"{operation} failed (exit {result.returncode}){suffix}")
        return result

    git = ["git", "-C", str(wt_dir)]
    origin = run([*git, "remote", "get-url", "origin"], "Origin lookup").stdout.strip()
    if "://" not in origin:
        # Git also accepts SSH remotes in the form git@host:owner/repo.git.
        origin = re.sub(r"^([^/@]+@)?([^/:]+):", r"ssh://\1\2/", origin)
    try:
        parsed = urlsplit(origin)
        repo = parsed.path.strip("/").removesuffix(".git")
        if parsed.hostname is None or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ValueError("expected host and repository path")
        env["GH_REPO"] = f"{parsed.hostname}/{repo}"
    except ValueError as exc:
        raise RuntimeError("Origin does not identify a GitHub repository") from exc

    listed = run(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number,url"], "PR lookup")
    existing: PendingUpdatePR | None = None
    try:
        rows = json.loads(listed.stdout)
        if not isinstance(rows, list):
            raise ValueError("expected a PR list")
        if rows:
            number, url = rows[0]["number"], rows[0]["url"]
            if type(number) is not int or number < 1 or not isinstance(url, str) or not url:
                raise ValueError("expected a PR number and URL")
            existing = PendingUpdatePR(number, url)
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError("PR lookup returned invalid data") from exc
    if existing is not None:
        _record_pr_branch_durability(wt_dir, branch, env, pushed=False)
        return existing

    remote = run(
        [*git, "ls-remote", "--exit-code", "--refs", "origin", ref],
        "PR branch lookup",
        acceptable=(0, 2),
    )
    pushed = remote.returncode == 2
    if pushed:
        # An empty lease permits creation only, even if the branch appears after the lookup.
        run([*git, "push", f"--force-with-lease={ref}:", "origin", f"HEAD:{ref}"], "PR branch push")

    created = run(
        [
            "gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            branch,
            "--title",
            "chore: copier update from project-template",
            "--body",
            f"Update {project_name} from project-template at `{short}`.",
        ],
        "PR creation",
    )
    url = created.stdout.strip()
    match = re.fullmatch(r"https?://[^\s]+/pull/([1-9][0-9]*)/?", url)
    if match is None:
        raise RuntimeError("PR creation did not return a pull request URL")
    _record_pr_branch_durability(wt_dir, branch, env, pushed=pushed)
    return PendingUpdatePR(int(match[1]), url)
