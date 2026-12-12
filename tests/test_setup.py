import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_cli.setup import _is_managed_platform, run_setup


@pytest.fixture(autouse=True)
def _projects_root_follows_home(monkeypatch):
    """Let this module's ``Path.home`` redirects decide the projects root again.

    ``_is_managed_platform`` resolves the root through ``[project] projects_dir`` rather than a
    literal ``~/projects``, and ``conftest`` pins that resolver to this checkout's parent for
    every test in the suite. Without this, each test below asks about a directory it never
    created, and the two that expect False pass for a reason they do not state.

    A lambda rather than a constant: the ``Path.home`` redirect happens inside each test, after
    this fixture has already run.
    """
    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: Path.home() / "projects")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_repo(tmp_path: Path) -> Path:
    """Create a minimal git repo with CLAUDE.md and CLAUDE-full.md committed."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, capture_output=True, check=True)
    (tmp_path / "CLAUDE.md").write_text("# lean config")
    (tmp_path / "CLAUDE-full.md").write_text("# full standalone config")
    subprocess.run(["git", "add", "."], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, capture_output=True, check=True)
    return tmp_path


def _make_home_with_managed_platform(tmp_path: Path) -> Path:
    """Create a home directory that looks like a managed platform install."""
    home = tmp_path / "home"
    (home / "projects").mkdir(parents=True)
    (home / "projects" / "CLAUDE.md").write_text("# global managed platform config")
    return home


def _make_home_without_managed_platform(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    return home


def _assume_unchanged(repo: Path) -> bool:
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-v", "CLAUDE.md"], capture_output=True, text=True, check=True
    )
    return listed.stdout.startswith("h ")


# ---------------------------------------------------------------------------
# _is_managed_platform
# ---------------------------------------------------------------------------


def test_given_home_layouts_when_detecting_a_managed_platform_then_only_a_projects_claude_md_counts(tmp_path):
    managed = _make_home_with_managed_platform(tmp_path / "a")
    empty_projects = tmp_path / "b" / "home"
    (empty_projects / "projects").mkdir(parents=True)
    no_projects = _make_home_without_managed_platform(tmp_path / "c")
    rows = [(managed, True), (empty_projects, False), (no_projects, False)]
    got = []
    for home, _ in rows:
        with patch("ai_cli.setup.Path.home", return_value=home):
            got.append((home, _is_managed_platform()))
    assert got == rows


# ---------------------------------------------------------------------------
# run_setup
# ---------------------------------------------------------------------------


def test_given_a_managed_platform_when_setup_runs_then_the_lean_config_and_git_index_stay_untouched(tmp_path, capsys):
    repo = _make_repo(tmp_path / "repo")
    home = _make_home_with_managed_platform(tmp_path)
    with patch("ai_cli.setup.Path.home", return_value=home):
        assert run_setup(cwd=repo) == 0
    out = capsys.readouterr().out
    assert "managed platform detected" in out
    assert "lean CLAUDE.md" in out
    assert (repo / "CLAUDE.md").read_text() == "# lean config"
    assert (repo / "CLAUDE-full.md").read_text() == "# full standalone config"
    assert not _assume_unchanged(repo)


def test_given_no_managed_platform_when_setup_runs_from_a_subdirectory_and_again_then_the_full_config_is_swapped_in(
    tmp_path, capsys
):
    """Setup finds the repo root from a subdirectory, copies CLAUDE-full.md over CLAUDE.md,
    tells git to ignore that local change, and a second run leaves the same result."""
    repo = _make_repo(tmp_path / "repo")
    subdir = repo / "src" / "deep"
    subdir.mkdir(parents=True)
    home = _make_home_without_managed_platform(tmp_path)
    with patch("ai_cli.setup.Path.home", return_value=home):
        assert run_setup(cwd=subdir) == 0
        out = capsys.readouterr().out
        assert run_setup(cwd=repo) == 0
    assert "No managed platform detected" in out
    assert "standalone config" in out
    assert "assume-unchanged" in out
    assert (repo / "CLAUDE.md").read_text() == "# full standalone config"
    assert (repo / "CLAUDE-full.md").read_text() == "# full standalone config"
    assert _assume_unchanged(repo)


def test_given_a_clone_missing_a_config_file_when_setup_runs_then_it_fails_naming_why_and_changes_nothing(
    tmp_path, capsys
):
    home = _make_home_without_managed_platform(tmp_path)
    no_full = _make_repo(tmp_path / "no-full")
    (no_full / "CLAUDE-full.md").unlink()
    (no_full / "src" / "ai_cli").mkdir(parents=True)
    no_lean = _make_repo(tmp_path / "no-lean")
    (no_lean / "CLAUDE.md").unlink()
    rows = [
        (no_full, ["CLAUDE-full.md not found", "restore"]),
        (no_lean, ["CLAUDE.md not found"]),
    ]
    wrong = []
    with patch("ai_cli.setup.Path.home", return_value=home):
        for cwd, fragments in rows:
            result = run_setup(cwd=cwd)
            err = capsys.readouterr().err
            if result != 1 or not all(f in err for f in fragments):
                wrong.append((cwd.name, result, err))
    assert wrong == []
    assert (no_full / "CLAUDE.md").read_text() == "# lean config"
    assert not (no_lean / "CLAUDE.md").exists()


def test_given_no_repo_or_another_repo_when_setup_runs_then_it_checks_the_native_tools_and_skips_the_claude_md_step(
    tmp_path, capsys
):
    home = _make_home_with_managed_platform(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init"], cwd=other, capture_output=True, check=True)
    (other / "CLAUDE.md").write_text("# another project's config")
    wrong = []
    with (
        patch("ai_cli.setup.Path.home", return_value=home),
        patch("ai_cli.direnv_setup.ensure_direnv") as direnv,
        patch("ai_cli.tmux_setup.ensure_tmux") as tmux,
        patch("ai_cli.zsh_setup.ensure_zsh") as zsh,
    ):
        for cwd in (outside, other):
            result = run_setup(cwd=cwd)
            out = capsys.readouterr().out
            if result != 0 or "CLAUDE.md step skipped" not in out or "managed platform" in out:
                wrong.append((cwd.name, result, out))
    assert wrong == []
    assert (direnv.call_count, tmux.call_count, zsh.call_count) == (2, 2, 2)
    assert (other / "CLAUDE.md").read_text() == "# another project's config"


# ---------------------------------------------------------------------------
# CLI dispatch — `ai setup` in main.py
# ---------------------------------------------------------------------------


def test_given_setup_results_when_ai_setup_runs_then_it_exits_with_the_setup_code():
    from ai_cli.main import cli

    got = []
    for code in (0, 1):
        with (
            patch("sys.argv", ["ai", "setup"]),
            patch("ai_cli.config.load_config", return_value={}),
            patch("ai_cli.setup.run_setup", return_value=code) as mock_setup,
            pytest.raises(SystemExit) as exc,
        ):
            cli()
        got.append((mock_setup.call_count, exc.value.code))
    assert got == [(1, 0), (1, 1)]
