"""
ai setup — configure Claude Code session config based on detected environment.

Detects whether a managed AI platform (a CLAUDE.md at the configured projects root, by
default ~/projects) is present and switches CLAUDE.md to the appropriate variant:
  - managed platform detected: lean CLAUDE.md is already correct, no action needed
  - no managed platform: copy CLAUDE-full.md → CLAUDE.md and mark assume-unchanged in git

The native tools (direnv, tmux, zsh) are checked first, wherever it runs. Outside a clone of
this repository the CLAUDE.md step does not apply, so setup reports it skipped and succeeds.
"""

import shutil
import subprocess
from pathlib import Path

from . import output as _out
from .git_repair import _git_env
from .output import Tag


def _managed_platform_config() -> Path:
    """Return where the shared, projects-wide CLAUDE.md would be on this machine.

    Resolved from ``[project] projects_dir`` rather than a literal ``~/projects``. On at least
    one managed host ``~/projects`` exists but is near-empty and the real root is elsewhere,
    which made this detection answer "no managed platform" there. That answer is destructive
    rather than merely wrong: the caller then copies CLAUDE-full.md over CLAUDE.md and marks it
    assume-unchanged, so the swap does not show up in git status afterwards.
    """
    from .config import _get_projects_dir

    return _get_projects_dir() / "CLAUDE.md"


def _is_managed_platform() -> bool:
    return _managed_platform_config().exists()


def _repo_root_from(cwd: Path) -> Path | None:
    res = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=_git_env(),
        check=False,
    )
    return Path(res.stdout.strip()) if res.returncode == 0 else None


def _is_this_repository(repo_root: Path) -> bool:
    return (repo_root / "CLAUDE-full.md").exists() or (repo_root / "src" / "ai_cli").is_dir()


def run_setup(cwd: Path | None = None) -> int:
    """
    Detect environment and configure CLAUDE.md accordingly.

    Returns an exit code (0 = success, 1 = error).
    """
    working_dir = cwd or Path.cwd()
    repo_root = _repo_root_from(working_dir)

    # Install-time native-dependency bootstrap. This is the cross-platform entry
    # point -- setup.sh covers the same ground but is bash-only, so it never runs
    # for a PowerShell user. Non-fatal by design: run_setup's job is CLAUDE.md,
    # and a host without direnv still gets a correct config.
    from .direnv_setup import ensure_direnv

    ensure_direnv(repo_root or working_dir)

    # tmux, same contract, one extra requirement: verify it EXECUTES, never that
    # `which tmux` answers. A tmux on PATH that cannot load
    # its own shared libraries silently disables the launcher's whole
    # detach/reattach story, and an install that only checked for the file
    # reported success throughout. ensure_tmux repairs the loader path where it
    # can, attempts one unattended install otherwise, and prints the soname plus
    # a concrete remedy when neither works (AC-2).
    #
    # Wrapped because this is an optional enhancement and the install is not:
    # ensure_tmux is non-raising by contract, and an install that died inside its
    # own tmux preflight would be a strictly worse outcome than a missing tmux.
    # On Windows no tmux installs unattended (psmux is installed by hand), and
    # ensure_tmux's empty candidate list is what makes that a quiet no-op rather
    # than an error (AC-4).
    try:
        from .tmux_setup import ensure_tmux

        ensure_tmux()
    except Exception as exc:
        _out.emit(
            Tag.SETUP,
            "configure",
            f"note: could not verify tmux ({exc}); sessions will fall back to bare mode",
            err=True,
        )

    # zsh, the interpreter a session prefers to run under. Provisioned here rather
    # than at launch because a package-manager solve is minutes, and a launch must
    # never wait on one. `ai setup` is an explicit command with a
    # human in front of it, so this is also the one place escalation is offered --
    # gated on stdin being a terminal, so a scripted or piped install can never
    # block on an unanswerable password prompt.
    try:
        from .native_deps import can_prompt_for_root
        from .zsh_setup import ensure_zsh

        ensure_zsh(allow_root=can_prompt_for_root())
    except Exception as exc:
        _out.emit(Tag.SETUP, "configure", f"note: could not verify zsh ({exc}); sessions will run under bash", err=True)

    if repo_root is None or not _is_this_repository(repo_root):
        _out.emit(Tag.SETUP, "configure", "✓ Native tools checked")
        _out.emit(
            Tag.SETUP,
            "configure",
            "  CLAUDE.md step skipped: it applies only in a clone of the ai-cli-utils repository",
        )
        return 0

    claude_md = repo_root / "CLAUDE.md"
    claude_full_md = repo_root / "CLAUDE-full.md"

    shared_config = _managed_platform_config()

    if _is_managed_platform():
        _out.emit(Tag.SETUP, "configure", f"managed platform detected ({shared_config} found)")
        _out.emit(
            Tag.SETUP, "configure", f"✓ Using lean CLAUDE.md — {shared_config} provides shared AI orchestration rules"
        )
        return 0

    # Not on managed platform — switch to self-contained config
    if not claude_full_md.exists():
        _out.error(Tag.SETUP, "configure", f"CLAUDE-full.md not found in {repo_root}")
        _out.emit(
            Tag.SETUP, "configure", "  Re-clone the repository or restore CLAUDE-full.md from git history", err=True
        )
        return 1

    if not claude_md.exists():
        _out.error(Tag.SETUP, "configure", f"CLAUDE.md not found in {repo_root}")
        return 1

    shutil.copy2(claude_full_md, claude_md)

    # Prevent git from showing CLAUDE.md as locally modified after the swap
    subprocess.run(
        ["git", "update-index", "--assume-unchanged", "CLAUDE.md"],
        cwd=repo_root,
        capture_output=True,
        env=_git_env(),
        check=False,
    )

    _out.emit(Tag.SETUP, "configure", f"No managed platform detected ({shared_config} not found)")
    _out.emit(Tag.SETUP, "configure", "✓ Switched to standalone config: CLAUDE-full.md → CLAUDE.md")
    _out.emit(Tag.SETUP, "configure", "  Git will ignore local changes to CLAUDE.md (assume-unchanged)")
    return 0
