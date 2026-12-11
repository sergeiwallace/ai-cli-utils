"""Tests for the session template self-update / stable-script regeneration path.

Regression coverage for the task-namespace-loss bug: a running wrapper failed to
pick up an installed fix because the self-update trigger keyed off a non-monotonic
package version and permanently gave up after a single refresh failure. The fixes:

  * generated templates export ``CLAUDE_CODE_TASK_LIST_ID`` (stable task namespace)
  * self-update triggers on the monotonic ``last_update_commit.txt`` stamp
  * a refresh failure does NOT advance the baked version/commit (retries next restart)
  * ``ai update`` regenerates every live session's stable script (mtime hot-reload)

These assert the behavioral contract of the generated bash + the regen helper.
"""

import json
import shlex
from pathlib import Path

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from session_state_isolation import require_isolated_session_state

from ai_cli.main import _write_stable_session_script
from ai_cli.session_launch.engine_command import _write_launch_script_if_changed
from ai_cli.session_script import get_engine_script

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


@pytest.fixture(autouse=True)
def _require_isolated_state(request, tmp_path_factory):
    require_isolated_session_state(request, tmp_path_factory)


def _script(engine="c", **kw):
    kw.setdefault("worktree_dir", "/tmp/wt")
    kw.setdefault("project_name", "myproject")
    return get_engine_script(engine, "job-1", "c-job-1", "c-job-", "job", **kw)


def test_task_list_namespace_pin_is_guarded_to_claude_code_and_codex_engines():
    """The CLAUDE_CODE_TASK_LIST_ID export is runtime-guarded to Claude Code and Codex
    (`engine == c`, `engine == cx`), so it pins the task namespace for those sessions but
    never for Antigravity ones. The literals are present in every template; the guards are
    what keep them off the other engines."""
    guards = (
        '[[ "$engine" == "c" ]] && export CLAUDE_CODE_TASK_LIST_ID="$ai_name"',
        'if [[ "$engine" == "cx" ]]; then export CLAUDE_CODE_TASK_LIST_ID="$ai_name"; fi',
    )
    cc = _script("c")
    gg = get_engine_script("g", "job-1", "g-job-1", "g-job-", "job", worktree_dir="/tmp/wt")
    assert all(guard in cc for guard in guards) and f"engine={shlex.quote('c')}" in cc
    # The same guarded lines in the g template, but engine="g" makes each a no-op at runtime.
    assert all(guard in gg for guard in guards) and f"engine={shlex.quote('g')}" in gg
    unguarded = gg
    for guard in guards:
        unguarded = unguarded.replace(guard, "")
    # The export must never appear unguarded (which would set it for every engine).
    assert "export CLAUDE_CODE_TASK_LIST_ID" not in unguarded


def test_template_bakes_update_commit_for_monotonic_self_update():
    """The template bakes _template_commit and compares it against the live stamp —
    the monotonic update signal that replaces the flaky version-only trigger."""
    s = _script("c")
    assert "_template_commit=" in s
    assert 'cat "$_ai_state_dir/last_update_commit.txt"' in s


def test_self_update_does_not_permanently_give_up_on_refresh_failure():
    """The old code set _template_version=$_current_ver on refresh failure, which
    permanently disabled self-update. That give-up assignment must be gone."""
    s = _script("c")
    assert '_template_version="$_current_ver"' not in s
    # Failure path retries rather than swallowing the update signal.
    assert "will retry on next restart" in s
    # Reload requests return to the persistent pane-leader supervisor rather
    # than replacing it with a fresh shell process.
    assert "exit 78" in s
    assert 'exec "' not in s[s.index("_need_reload") :]


def test_write_stable_script_returns_false_without_metadata(monkeypatch, tmp_path):
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: tmp_path / "ai-cli-utils")
    assert _write_stable_session_script("c-nope-1") is False


def test_write_stable_script_regenerates_from_metadata(monkeypatch, tmp_path):
    """Given a persisted session-meta, the regen writes an executable stable script
    that carries the session's identity — this is what bumps mtime for hot-reload."""
    state = tmp_path / "ai-cli-utils"
    monkeypatch.setattr("ai_cli.config.get_xdg_state_home", lambda: state)
    state.mkdir(parents=True)
    owner = tmp_path / "myproject"
    owner.mkdir()
    (owner / "pyproject.toml").write_text('[tool.ai-cli]\ntask_prefix = "job"\n')
    meta = {
        "engine": "c",
        "ai_name": "job-1",
        "session": "c-job-1",
        "prefix": "c-job-",
        "project_prefix": "job",
        "worktree_dir": str(owner),
        "project_name": "myproject",
    }
    (state / "session-meta-c-job-1.json").write_text(json.dumps(meta))

    assert _write_stable_session_script("c-job-1") is True
    out = state / "sessions" / "c-job-1.sh"
    assert out.exists()
    body = out.read_text(encoding="utf-8")
    assert f"ai_name={shlex.quote('job-1')}" in body
    assert 'CLAUDE_CODE_TASK_LIST_ID="$ai_name"' in body


def test_given_non_ascii_script_when_written_then_utf8_is_used_at_each_file_boundary(monkeypatch, tmp_path):
    script_path = tmp_path / "sessions" / "job-1.sh"
    script = "✦ ▶ ✓ ✗ ↻ ⏸\n"
    original_open = Path.open
    open_calls = []

    def recording_open(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        open_calls.append((mode, encoding))
        return original_open(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", recording_open)

    assert _write_launch_script_if_changed(script_path, script) is True
    assert script_path.read_text(encoding="utf-8") == script
    assert ("r", "utf-8") in open_calls
    assert ("w", "utf-8") in open_calls


def test_given_a_stamp_under_the_xdg_state_home_when_a_template_is_generated_then_it_bakes_that_commit():
    """``ai update`` writes the stamp under ``get_xdg_state_home()`` and the generated bash
    reads ``${XDG_STATE_HOME:-$HOME/.local/state}``. The Python reader that bakes
    ``_template_commit`` must read the same file, or with ``XDG_STATE_HOME`` set the baked
    commit never matches the live one and every wrapper reloads on its first check."""
    from ai_cli.config import get_xdg_state_home

    stamp = get_xdg_state_home() / "last_update_commit.txt"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("0123456789abcdef\n")

    assert f"_template_commit={shlex.quote('0123456789abcdef')}" in _script("c")
