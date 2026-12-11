"""Drive the CI session deadline plugin through real pytest runs over tiny suites."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from textwrap import dedent

from process_ownership import reap, spawn_owned
from process_wait import scaled

REPO = Path(__file__).resolve().parents[1]
CRASHED_TEST = "test_crash.py::test_dies"


def _write_table(directory: Path, deadline_seconds: int, grace_seconds: int) -> Path:
    table = directory / "deadlines.toml"
    lanes = "\n".join(f"{lane} = {deadline_seconds}" for lane in ("linux", "macos", "windows"))
    table.write_text(f"grace_seconds = {grace_seconds}\n\n[deadline_seconds]\n{lanes}\n", encoding="utf-8")
    return table


def _pytest_command(table: Path, *args: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        "-c",
        str(REPO / "pyproject.toml"),
        "--rootdir",
        ".",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
        "-p",
        "pytest_session_deadline",
        f"--session-deadlines={table}",
        "-n",
        "2",
        "-q",
        "--junitxml=junit.xml",
        *args,
    ]


def _env(**extra: str) -> dict[str, str]:
    env = {**os.environ, "PYTHONPATH": str(REPO), **extra}
    env.pop("PYTEST_ADDOPTS", None)
    return env


def test_given_a_worker_that_dies_mid_test_when_the_shard_runs_then_the_log_names_the_test_while_the_run_goes_on(
    tmp_path,
):
    (tmp_path / "test_crash.py").write_text(
        dedent("""\
        import os
        from pathlib import Path


        def test_dies():
            flag = Path(os.environ["CRASH_ONCE_FLAG"])
            if not flag.exists():
                flag.write_text("", encoding="utf-8")
                os._exit(3)
        """),
        encoding="utf-8",
    )
    (tmp_path / "test_wait.py").write_text(
        dedent("""\
        import os
        import time
        from pathlib import Path


        def test_waits_for_the_crash_line():
            release = Path(os.environ["RELEASE_FILE"])
            give_up = time.monotonic() + float(os.environ["WAIT_SECONDS"])
            while not release.exists():
                assert time.monotonic() < give_up, "the log did not name the crashed test while the run went on"
                time.sleep(0.05)
        """),
        encoding="utf-8",
    )
    table = _write_table(tmp_path, deadline_seconds=int(scaled(300)), grace_seconds=30)
    release = tmp_path / "release"
    lines: list[str] = []
    process = spawn_owned(
        _pytest_command(table, "--dist", "loadfile", "test_crash.py", "test_wait.py"),
        cwd=tmp_path,
        env=_env(
            CRASH_ONCE_FLAG=str(tmp_path / "crashed-once"),
            RELEASE_FILE=str(release),
            WAIT_SECONDS=str(scaled(60)),
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    def read() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.append(line)
            if line.startswith("[gw") and f"crashed while running {CRASHED_TEST}" in line:
                release.write_text("", encoding="utf-8")

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        process.wait(timeout=scaled(120))
    finally:
        reap(process)
    reader.join(timeout=scaled(10))
    output = "".join(lines)

    assert release.exists(), output
    assert "1 failed" in output, output
    assert "FAILED test_wait.py" not in output, output
    assert "session deadline" not in output, output
    assert (tmp_path / "junit.xml").exists(), output


def test_given_a_worker_stuck_after_its_last_test_when_the_deadline_passes_then_the_run_prints_its_stack_and_ends_with_a_summary(
    tmp_path,
):
    (tmp_path / "conftest.py").write_text(
        dedent("""\
        import time


        def _stuck_in_sessionfinish():
            time.sleep(600)


        def pytest_sessionfinish(session):
            if hasattr(session.config, "workerinput"):
                _stuck_in_sessionfinish()
        """),
        encoding="utf-8",
    )
    (tmp_path / "test_quick.py").write_text("def test_quick():\n    pass\n", encoding="utf-8")
    deadline = int(scaled(20))
    grace = 30
    table = _write_table(tmp_path, deadline_seconds=deadline, grace_seconds=grace)
    started = time.monotonic()
    result = subprocess.run(
        _pytest_command(table, "test_quick.py"),
        cwd=tmp_path,
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=deadline + grace + scaled(60),
        check=False,
    )
    elapsed = time.monotonic() - started
    output = result.stdout + result.stderr

    assert result.returncode != 0, output
    assert elapsed < deadline + grace, output
    assert f"session deadline of {deadline} s reached outside any test, after test_quick.py::test_quick" in output, (
        output
    )
    assert "_stuck_in_sessionfinish" in output, output
    assert "1 passed" in output, output
    junit = tmp_path / "junit.xml"
    assert junit.exists(), output
    assert 'name="test_quick"' in junit.read_text(encoding="utf-8"), output


def test_given_a_controller_that_ignores_the_interrupt_when_the_grace_runs_out_then_the_run_exits_interrupted_with_its_stack(
    tmp_path,
):
    (tmp_path / "conftest.py").write_text(
        dedent("""\
        import time


        def _ignores_interrupts():
            while True:
                try:
                    time.sleep(600)
                except KeyboardInterrupt:
                    pass


        def pytest_sessionfinish(session):
            if not hasattr(session.config, "workerinput"):
                _ignores_interrupts()
        """),
        encoding="utf-8",
    )
    (tmp_path / "test_quick.py").write_text("def test_quick():\n    pass\n", encoding="utf-8")
    deadline = int(scaled(20))
    grace = 5
    table = _write_table(tmp_path, deadline_seconds=deadline, grace_seconds=grace)
    started = time.monotonic()
    result = subprocess.run(
        _pytest_command(table, "test_quick.py"),
        cwd=tmp_path,
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=deadline + grace + scaled(60),
        check=False,
    )
    elapsed = time.monotonic() - started
    output = result.stdout + result.stderr

    assert result.returncode == 2, output
    assert elapsed < deadline + grace + scaled(15), output
    assert f"the session did not end within {grace} s of its deadline" in output, output
    assert output.count("_ignores_interrupts") >= 2, output


def test_given_a_test_that_outlives_its_thread_timeout_in_a_worker_when_the_shard_runs_then_the_log_shows_its_stack(
    tmp_path,
):
    (tmp_path / "test_hang.py").write_text(
        dedent("""\
        import time

        import pytest


        def _hangs_in_the_test_body():
            time.sleep(600)


        @pytest.mark.timeout(2, method="thread")
        def test_hangs():
            _hangs_in_the_test_body()
        """),
        encoding="utf-8",
    )
    table = _write_table(tmp_path, deadline_seconds=int(scaled(300)), grace_seconds=30)
    result = subprocess.run(
        _pytest_command(table, "test_hang.py"),
        cwd=tmp_path,
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=scaled(120),
        check=False,
    )
    output = result.stdout + result.stderr

    assert result.returncode != 0, output
    assert "crashed while running test_hang.py::test_hangs" in output, output
    assert "Timeout" in output, output
    assert "_hangs_in_the_test_body" in output, output
