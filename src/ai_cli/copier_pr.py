"""Publish an isolated template update as a pull request."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import config as _config
from .copier_recovery import _template_tip
from .git_repair import _GIT_TARGETING_VARS, _git_env

_OUTPUT_TAIL_LINES = 20
_STEP_TIMEOUT = 120


class EnvironmentSyncError(RuntimeError):
    """The temp worktree's locked environment could not be synced before the push."""


def push_env() -> dict[str, str]:
    """The environment for a push into the project, whose pre-push hooks run the project's own tests.

    ``_git_env()`` also injects ``core.longpaths`` as ``GIT_CONFIG_COUNT`` with numbered
    ``GIT_CONFIG_KEY_<n>`` entries. A push checks nothing out, so it needs none, and a hook that
    drops key-named variables from its environment would leave git a count with no key and fail
    every git command it runs.
    """
    env = {name: value for name, value in os.environ.items() if name not in _GIT_TARGETING_VARS}
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def _redact(text: str) -> str:
    """Remove credentials from hook or tool output before it is shown."""
    text = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s/]*@[^\s'\"<>]*", "[redacted URL]", text)
    text = re.sub(r"(?i)\b(?:Bearer|Basic)\s+[^\s,;\"'<>}\]]+", "[redacted authorization]", text)
    text = re.sub(
        r"(?i)\b([\w.-]*(?:password|passwd|secret|token|api[_-]?key|authorization|credential)"
        r"[\w.-]*)[\"']?\s*[:=]\s*(?:'[^']*'|\"[^\"]*\"|[^\s,;{}\[\]\"']+)",
        r"\1=[redacted]",
        text,
    )
    return re.sub(
        r"\b(?:sk-[\w-]+|xox[baprs]-[\w-]+|gh[pousr]_[\w]+|github_pat_[\w]+|AKIA[A-Z0-9]{16})\b",
        "[redacted token]",
        text,
    )


def _output_tail(*streams: str | bytes | None) -> str:
    """The last lines of a command's output, redacted, ready to append to an error message."""
    parts = [s.decode(errors="replace") if isinstance(s, bytes) else s or "" for s in streams]
    lines = [line for line in "\n".join(parts).splitlines() if line.strip()]
    if not lines:
        return ""
    return "\n" + _redact("\n".join(lines[-_OUTPUT_TAIL_LINES:]))


def sync_locked_environment(wt_dir: Path) -> None:
    """Sync the temp worktree's locked environment so the project's pre-push gate can run its tools.

    A project without ``uv.lock`` needs nothing. ``--frozen`` keeps the run from rewriting the lock. A plain
    ``uv sync`` is exact and would remove the extras the pre-commit sync installed, so it names the same set.
    """
    if not (wt_dir / "uv.lock").is_file():
        return
    try:
        result = subprocess.run(
            ["uv", "sync", "--frozen", "--all-extras", "--dev"],
            cwd=wt_dir,
            capture_output=True,
            text=True,
            timeout=_config.get_worktree_venv_sync_timeout(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EnvironmentSyncError(
            f"environment sync could not run ({type(exc).__name__})"
            + _output_tail(getattr(exc, "stdout", None), getattr(exc, "stderr", None))
        ) from exc
    if result.returncode != 0:
        raise EnvironmentSyncError(
            f"environment sync failed (exit {result.returncode})" + _output_tail(result.stdout, result.stderr)
        )


@dataclass(frozen=True)
class PendingUpdatePR:
    number: int
    url: str


def _resolve_ssh_hostname(host: str, *, username: str | None, cwd: Path, env: dict[str, str]) -> str:
    """Resolve an OpenSSH Host alias to its effective HostName, falling back to ``host``."""
    target = f"{username}@{host}" if username else host
    try:
        result = subprocess.run(
            ["ssh", "-G", "--", target],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=env,
            timeout=_STEP_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return host
    if result.returncode != 0:
        return host
    for line in result.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "hostname":
            resolved = parts[1].strip()
            if resolved:
                return resolved
    return host


def _github_repo(origin: str, *, cwd: Path, env: dict[str, str]) -> str:
    is_ssh = "://" not in origin
    if is_ssh:
        # Git also accepts SSH remotes in the form git@host:owner/repo.git.
        origin = re.sub(r"^([^/@]+@)?([^/:]+):", r"ssh://\1\2/", origin)
    parsed = urlsplit(origin)
    repo = parsed.path.strip("/").removesuffix(".git")
    host = parsed.hostname
    if host is None or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("expected host and repository path")
    if is_ssh or parsed.scheme == "ssh":
        host = _resolve_ssh_hostname(host, username=parsed.username, cwd=cwd, env=env)
    return f"{host}/{repo}"


def _github_repo_is_archived(project_dir: Path) -> bool:
    env = {**_git_env(), "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}
    try:
        origin = subprocess.run(
            ["git", "-C", str(project_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            env=env,
            timeout=_STEP_TIMEOUT,
            check=True,
        )
        repo = _github_repo(origin.stdout.strip(), cwd=project_dir, env=env)
        result = subprocess.run(
            ["gh", "repo", "view", repo, "--json", "isArchived", "--jq", ".isArchived"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            env=env,
            timeout=_STEP_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _open_update_pr(wt_dir: Path, project_name: str, source: str) -> PendingUpdatePR:
    """Reuse an open PR or publish a versioned branch and open a PR for it."""
    _, short = _template_tip(source)
    branch = f"copier-update/{short}"
    ref = f"refs/heads/{branch}"
    env = {**_git_env(), "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}

    def run(
        args: list[str],
        operation: str,
        *,
        acceptable: tuple[int, ...] = (0,),
        timeout: float = _STEP_TIMEOUT,
        run_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(
                args, cwd=wt_dir, capture_output=True, text=True, env=run_env or env, timeout=timeout, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(
                f"{operation} could not run ({type(exc).__name__})"
                + _output_tail(getattr(exc, "stdout", None), getattr(exc, "stderr", None))
            ) from exc
        if result.returncode not in acceptable:
            raise RuntimeError(
                f"{operation} failed (exit {result.returncode})" + _output_tail(result.stdout, result.stderr)
            )
        return result

    git = ["git", "-C", str(wt_dir)]
    origin = run([*git, "remote", "get-url", "origin"], "Origin lookup").stdout.strip()
    try:
        env["GH_REPO"] = _github_repo(origin, cwd=wt_dir, env=env)
    except ValueError as exc:
        raise RuntimeError("Origin does not identify a GitHub repository") from exc

    listed = run(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number,url"], "PR lookup")
    try:
        rows = json.loads(listed.stdout)
        if not isinstance(rows, list):
            raise ValueError("expected a PR list")
        if rows:
            number, url = rows[0]["number"], rows[0]["url"]
            if type(number) is not int or number < 1 or not isinstance(url, str) or not url:
                raise ValueError("expected a PR number and URL")
            existing = PendingUpdatePR(number, url)
        else:
            existing = None
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError("PR lookup returned invalid data") from exc
    if existing is not None:
        _record_published_tip(run, git, ref)
        return existing

    remote = run(
        [*git, "ls-remote", "--exit-code", "--refs", "origin", ref],
        "PR branch lookup",
        acceptable=(0, 2),
    )
    if remote.returncode == 2:
        # An empty lease permits creation only, even if the branch appears after the lookup.
        run(
            [*git, "push", f"--force-with-lease={ref}:", "origin", f"HEAD:{ref}"],
            "PR branch push",
            timeout=_config.get_copier_pr_push_timeout(),
            run_env={**push_env(), "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"},
        )
    _record_published_tip(run, git, ref)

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
    return PendingUpdatePR(int(match[1]), url)


def _record_published_tip(run: Callable[..., subprocess.CompletedProcess], git: list[str], ref: str) -> None:
    """Record where the temp branch's tip is published, so a guarded branch delete can prove it.

    Written only when ``[worktree] marker_prefix`` is configured, as
    ``branch.<temp branch>.<prefix>-backup = origin:<ref>``, and only when the fetched
    remote branch is exactly the local tip. Best-effort: the PR does not depend on it.
    """
    prefix = _config.get_worktree_marker_prefix()
    if not prefix:
        return
    tracking = "refs/remotes/origin/" + ref.removeprefix("refs/heads/")
    try:
        run([*git, "fetch", "origin", f"+{ref}:{tracking}"], "PR branch fetch")
        tip = run([*git, "rev-parse", "HEAD"], "Tip lookup").stdout.strip()
        published = run([*git, "rev-parse", "--verify", tracking], "Published tip lookup").stdout.strip()
        local = run([*git, "symbolic-ref", "--short", "HEAD"], "Branch lookup").stdout.strip()
        if tip and tip == published and local:
            run([*git, "config", f"branch.{local}.{prefix}-backup", f"origin:{ref}"], "Backup record")
    except RuntimeError:
        return
