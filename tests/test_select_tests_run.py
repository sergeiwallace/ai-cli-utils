"""The local pre-push gate, ``select_tests.py run``, driven as the hook drives it in a temporary repository.

The temporary repository has its own empty ``pytest.ini``, so this repository's addopts stay
out, and this repository's root is on ``PYTHONPATH`` so ``-p pytest_select_plan`` loads.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from process_wait import scaled

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPOSITORY_ROOT / "scripts" / "select_tests.py"

CONFIG = """\
symbol_hubs = []

[tree]
test_files = ["tests/**/test_*.py"]
helpers = ["tests/**/*.py"]
import_roots = ["src", "tests", "."]
fixture_dirs = []

[local]
budget_seconds = 600
workers = 0
batch_files = 1

[local.load]
pressure_dir = "pressure"

[modes]
full = ["push"]
selected = ["pull_request"]

[shards.linux]
files_per_shard = 100
max_shards = 1

[[full_triggers]]
name = "dependencies"
paths = ["deps.lock"]
reason = "the locked dependencies change how every test runs"

[[no_test]]
name = "setup"
paths = ["config/*", "pytest.ini"]
reason = "the temporary repository's own setup"
"""

CORE_TEST = "import sys\n\nsys.path.insert(0, 'src')\n\nfrom myapp.core import greet\n\n\ndef test_greet():\n    assert greet()\n"

FILES = {
    "pytest.ini": "[pytest]\n",
    "config/test-selection.toml": CONFIG,
    "src/myapp/__init__.py": "",
    "src/myapp/core.py": "def greet():\n    return 'hello'\n",
    "tests/test_core.py": CORE_TEST,
    "tests/test_core_more.py": CORE_TEST.replace("test_greet", "test_greet_again"),
    "tests/test_other.py": "def test_other():\n    assert True\n",
}


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def commit(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    commit(root, FILES)
    return root


def run_hook(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    environment = {
        k: v for k, v in os.environ.items() if k not in {"PYTEST_ADDOPTS", "SELECT_TESTS_WRAPPER", "SELECT_TESTS_ADMIT"}
    }
    environment.pop("PRE_COMMIT_TO_REF", None)
    environment["XDG_CONFIG_HOME"] = str(repo.parent / "user-config")
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPOSITORY_ROOT), environment.get("PYTHONPATH")]))
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, str(SCRIPT), "run", "-r", str(repo), *args],
        cwd=repo,
        env=environment,
        capture_output=True,
        text=True,
        timeout=scaled(120),
        check=False,
    )


def test_given_a_pushed_head_with_a_changed_module_when_the_hook_runs_then_the_selected_bodies_run_and_are_reported(
    repo: Path,
):
    commit(repo, {"src/myapp/core.py": "def greet():\n    return 'hi'\n"})

    result = run_hook(repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("1 passed") == 2
    assert "tier 2 ran 2 of 2 file(s)" in result.stdout
    assert "partial" not in result.stdout
    assert "tests/test_other.py" not in result.stdout


def test_given_an_unmapped_path_when_the_hook_runs_then_the_push_is_refused_naming_it(repo: Path):
    commit(repo, {"notes/ideas.txt": "an idea\n", "tests/test_other.py": "def test_other():\n    assert 1\n"})

    result = run_hook(repo)

    assert result.returncode == 1
    assert "notes/ideas.txt" in result.stderr
    assert "the push is refused" in result.stderr
    assert "passed" not in result.stdout


def test_given_a_global_impact_path_when_the_hook_runs_then_the_rest_runs_and_it_says_ci_fails_closed(repo: Path):
    commit(repo, {"deps.lock": "locked\n", "src/myapp/core.py": "def greet():\n    return 'hi'\n"})

    result = run_hook(repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("1 passed") == 2
    assert "deps.lock" in result.stdout
    assert "the pull request's plan fails closed" in result.stdout
    assert "the push is refused" not in result.stderr


def test_given_a_dirty_tree_when_the_hook_runs_then_it_runs_nothing_and_says_why(repo: Path):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})
    (repo / "src" / "myapp" / "core.py").write_text("def greet():\n    return ''\n", encoding="utf-8")

    result = run_hook(repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ran nothing: the working tree has uncommitted changes" in result.stdout
    assert "passed" not in result.stdout

    _git(repo, "checkout", "--", "src/myapp/core.py")
    result = run_hook(repo, "-t", "HEAD^1", "-b", "HEAD^1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "is not HEAD; CI tests it" in result.stdout
    assert "passed" not in result.stdout


def test_given_a_wrapper_in_the_environment_when_the_hook_runs_then_pytest_starts_under_it(repo: Path, tmp_path: Path):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})
    record = tmp_path / "wrapped.json"
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import json, subprocess, sys\n"
        f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        "sys.exit(subprocess.run(sys.argv[1:]).returncode)\n",
        encoding="utf-8",
    )
    command = subprocess.list2cmdline([sys.executable, str(wrapper)]) if os.name == "nt" else None
    prefix = command or f"'{sys.executable}' '{wrapper}'"

    result = run_hook(repo, env={"SELECT_TESTS_WRAPPER": prefix})

    assert result.returncode == 0, result.stdout + result.stderr
    argv = json.loads(record.read_text(encoding="utf-8"))
    assert argv[:3] == [sys.executable, "-m", "pytest"]
    assert "tests/test_other.py" in argv
    assert "1 passed" in result.stdout


def test_given_the_budget_spent_when_the_hook_runs_then_tier_two_stops_and_the_report_says_partial(repo: Path):
    commit(
        repo,
        {
            "src/myapp/core.py": "def greet():\n    return 'hi'\n",
            "tests/test_other.py": "def test_other():\n    assert 1\n",
        },
    )

    result = run_hook(repo, "-B", "0")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "tier 1 ran 1 file(s): tests/test_other.py" in result.stdout
    assert "tier 2 ran 0 of 2 file(s)" in result.stdout
    assert "partial: left to CI: tests/test_core.py, tests/test_core_more.py" in result.stdout
    assert "1 passed" in result.stdout


def test_given_a_failing_tier_one_test_when_the_hook_runs_then_the_push_is_refused(repo: Path):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert False\n"})

    result = run_hook(repo)

    assert result.returncode == 1
    assert "1 failed" in result.stdout
    assert "the push is refused" in result.stderr


def test_given_the_shipped_hook_config_when_read_then_selected_tests_is_the_pre_push_gate_and_test_gate_is_manual():
    config = yaml.safe_load((REPOSITORY_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hooks = [hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "selected-tests"]

    assert len(hooks) == 1
    assert hooks[0]["stages"] == ["pre-push"]
    assert "scripts/select_tests.py run" in hooks[0]["entry"]
    gates = [hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "test-gate"]
    assert [gate["stages"] for gate in gates] == [["manual"]]


def _python_command(script: Path) -> str:
    return (
        subprocess.list2cmdline([sys.executable, str(script)]) if os.name == "nt" else f"'{sys.executable}' '{script}'"
    )


@pytest.fixture
def load_check(tmp_path: Path):
    record = tmp_path / "runs.jsonl"
    recorder = tmp_path / "recorder.py"
    recorder.write_text(
        f"import json, sys\nopen({str(record)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n", encoding="utf-8"
    )

    def configure(exit_code: int) -> tuple[dict[str, str], Path]:
        check = tmp_path / f"check_{exit_code}.py"
        check.write_text(f"import sys\nsys.exit({exit_code})\n", encoding="utf-8")
        env = {"SELECT_TESTS_ADMIT": _python_command(check), "SELECT_TESTS_WRAPPER": _python_command(recorder)}
        return env, record

    return configure


def _worker_counts(record: Path) -> list[str]:
    if not record.exists():
        return []
    runs = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    return [argv[argv.index("-n") + 1] for argv in runs]


def test_given_a_load_check_that_admits_when_the_hook_runs_then_pytest_gets_the_configured_workers(
    repo: Path, load_check
):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})
    env, record = load_check(0)

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["2"]
    assert "-n 0" not in result.stdout


def test_given_a_load_check_that_holds_when_the_hook_runs_then_each_run_drops_to_one_process(repo: Path, load_check):
    commit(repo, {"src/myapp/core.py": "def greet():\n    return 'hi'\n"})
    env, record = load_check(2)

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["0", "0"]
    assert "(the admit command exited 2), so this run uses -n 0" in result.stdout


def test_given_a_hold_with_on_hold_defer_when_the_hook_runs_then_nothing_runs_and_the_push_is_refused(
    repo: Path, load_check
):
    config = CONFIG.replace("workers = 0\n", 'workers = 0\non_hold = "defer"\n')
    commit(repo, {"config/test-selection.toml": config, "tests/test_other.py": "def test_other():\n    assert 1\n"})
    env, record = load_check(2)

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 1
    assert _worker_counts(record) == []
    assert "the run is deferred" in result.stderr
    assert "push again once it admits" in result.stderr


def test_given_an_unknown_on_hold_value_when_the_hook_runs_then_it_exits_2_naming_the_choices(repo: Path):
    config = CONFIG.replace("workers = 0\n", 'workers = 0\non_hold = "wait"\n')
    commit(repo, {"config/test-selection.toml": config})

    result = run_hook(repo)

    assert result.returncode == 2
    assert "[local] on_hold must be one of defer, serial" in result.stderr


def _pressure(repo: Path, resource: str, full_avg60: float) -> None:
    folder = repo / "pressure"
    folder.mkdir(exist_ok=True)
    (folder / resource).write_text(
        f"some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60={full_avg60} avg300=0.00 total=0\n",
        encoding="utf-8",
    )


@pytest.fixture
def recorder(tmp_path: Path):
    record = tmp_path / "runs.jsonl"
    script = tmp_path / "recorder.py"
    script.write_text(
        f"import json, sys\nopen({str(record)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n", encoding="utf-8"
    )
    return {"SELECT_TESTS_WRAPPER": _python_command(script)}, record


def test_given_io_pressure_over_its_limit_when_the_hook_runs_then_each_run_drops_to_one_process(repo: Path, recorder):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})
    _pressure(repo, "io", 25.5)
    env, record = recorder

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["0"]
    assert "io full avg60 25.5 is at or over its limit 10" in result.stdout


def test_given_pressure_under_every_limit_when_the_hook_runs_then_pytest_gets_the_configured_workers(
    repo: Path, recorder
):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})
    _pressure(repo, "io", 2.0)
    _pressure(repo, "memory", 1.0)
    env, record = recorder

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["2"]


def test_given_the_load_check_turned_off_when_pressure_is_high_then_pytest_gets_the_configured_workers(
    repo: Path, recorder
):
    config = CONFIG.replace('pressure_dir = "pressure"\n', 'pressure_dir = "pressure"\ncheck = false\n')
    commit(repo, {"config/test-selection.toml": config, "tests/test_other.py": "def test_other():\n    assert 1\n"})
    _pressure(repo, "io", 90.0)
    env, record = recorder

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["2"]


def test_given_a_configured_limit_when_memory_pressure_reaches_it_then_the_run_is_held(repo: Path, recorder):
    config = CONFIG.replace('pressure_dir = "pressure"\n', 'pressure_dir = "pressure"\nmemory_some_avg10 = 3\n')
    commit(repo, {"config/test-selection.toml": config, "tests/test_other.py": "def test_other():\n    assert 1\n"})
    (repo / "pressure").mkdir()
    (repo / "pressure" / "memory").write_text("some avg10=3.00 avg60=0.10 avg300=0.10 total=0\n", encoding="utf-8")
    env, record = recorder

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["0"]
    assert "memory some avg10 3 is at or over its limit 3" in result.stdout


def test_given_a_malformed_load_limit_when_the_hook_runs_then_it_exits_2_naming_the_key(repo: Path):
    config = CONFIG.replace('pressure_dir = "pressure"\n', 'pressure_dir = "pressure"\nio_avg60 = 10\n')
    commit(repo, {"config/test-selection.toml": config})

    result = run_hook(repo)

    assert result.returncode == 2
    assert "[local.load] io_avg60 is not <resource>_<some|full>_<avg10|avg60|avg300>" in result.stderr


def _check_script(tmp_path: Path, exit_code: int) -> Path:
    script = tmp_path / f"admit_{exit_code}.py"
    script.write_text(f"import sys\nsys.exit({exit_code})\n", encoding="utf-8")
    return script


def _toml_command(script: Path) -> str:
    return json.dumps([sys.executable, str(script)])


def test_given_an_admit_command_in_the_user_file_that_holds_when_the_hook_runs_then_each_run_drops_to_one_process(
    repo: Path, recorder, tmp_path: Path
):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})
    user_file = repo.parent / "user-config" / "ai-cli-utils" / "test-selection.toml"
    user_file.parent.mkdir(parents=True)
    user_file.write_text(
        f"[local.load]\nadmit_command = {_toml_command(_check_script(tmp_path, 2))}\n", encoding="utf-8"
    )
    env, record = recorder

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["0"]
    assert "(the admit command exited 2), so this run uses -n 0" in result.stdout


def test_given_a_repo_admit_command_that_holds_when_the_environment_names_one_that_admits_then_the_environment_wins(
    repo: Path, recorder, tmp_path: Path
):
    config = CONFIG.replace(
        'pressure_dir = "pressure"\n',
        f'pressure_dir = "pressure"\nadmit_command = {_toml_command(_check_script(tmp_path, 2))}\n',
    )
    commit(repo, {"config/test-selection.toml": config, "tests/test_other.py": "def test_other():\n    assert 1\n"})
    env, record = recorder

    held = run_hook(repo, "-n", "2", env=env)
    admitted = run_hook(repo, "-n", "2", env={**env, "SELECT_TESTS_ADMIT": _python_command(_check_script(tmp_path, 0))})

    assert held.returncode == 0, held.stdout + held.stderr
    assert admitted.returncode == 0, admitted.stdout + admitted.stderr
    assert _worker_counts(record) == ["0", "2"]


def test_given_a_user_file_that_turns_the_check_off_when_pressure_is_high_then_pytest_gets_the_configured_workers(
    repo: Path, recorder
):
    commit(repo, {"tests/test_other.py": "def test_other():\n    assert 1\n"})
    _pressure(repo, "io", 90.0)
    user_file = repo.parent / "user-config" / "ai-cli-utils" / "test-selection.toml"
    user_file.parent.mkdir(parents=True)
    user_file.write_text("[local.load]\ncheck = false\n", encoding="utf-8")
    env, record = recorder

    result = run_hook(repo, "-n", "2", env=env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _worker_counts(record) == ["2"]


def test_given_an_admit_command_that_fails_with_a_non_hold_code_when_the_hook_runs_then_it_warns_and_pressure_decides(
    repo: Path, recorder, tmp_path: Path
):
    config = CONFIG.replace(
        'pressure_dir = "pressure"\n',
        f'pressure_dir = "pressure"\nadmit_command = {_toml_command(_check_script(tmp_path, 127))}\n',
    )
    commit(repo, {"config/test-selection.toml": config, "tests/test_other.py": "def test_other():\n    assert 1\n"})
    env, record = recorder

    admitted = run_hook(repo, "-n", "2", env=env)
    _pressure(repo, "io", 30.0)
    held = run_hook(repo, "-n", "2", env=env)

    assert admitted.returncode == 0, admitted.stdout + admitted.stderr
    assert "warning: the admit command exited 127, which is not a hold exit code" in admitted.stderr
    assert held.returncode == 0, held.stdout + held.stderr
    assert _worker_counts(record) == ["2", "0"]
