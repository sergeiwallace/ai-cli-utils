"""A test process never inherits credentials, so no failure report can render them."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import _credential_environment_names

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANTED_CREDENTIALS = {
    "PLANTED_SERVICE_TOKEN": "planted-token-value",
    "PLANTED_CLIENT_SECRET": "planted-secret-value",
    "PLANTED_DB_PASSWORD": "planted-password-value",
    "PLANTED_API_KEY": "planted-api-key-value",
    "PLANTED_AI_CORE_DATABASE_URL": "postgresql+psycopg://u:planted-dsn-value@host/db",
    "DOPPLER_PLANTED_CONFIG": "planted-doppler-value",
    "AWS_PLANTED_PROFILE": "planted-aws-value",
}
PLANTED_BENIGN = {
    "PLANTED_BENIGN_SETTING": "kept",
    "PLANTED_TOKENIZERS_PARALLELISM": "kept",
    "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent.sock",
}


def test_given_credential_names_when_classified_then_only_credentials_are_named():
    names = _credential_environment_names({**PLANTED_CREDENTIALS, **PLANTED_BENIGN, "PATH": "/usr/bin"})
    assert names == sorted(PLANTED_CREDENTIALS)


GIT_ENVIRONMENT_CONFIG = {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "core.longpaths",
    "GIT_CONFIG_VALUE_0": "true",
}


@pytest.mark.skipif(os.environ.get("AI_CLI_SCRUB_INNER") != "1", reason="reports from the inner session only")
def test_inner_session_reports_surviving_names():
    print("SURVIVORS=" + json.dumps(_credential_environment_names(os.environ)))
    print("KEPT=" + json.dumps(sorted(name for name in PLANTED_BENIGN if name in os.environ)))


@pytest.mark.skipif(os.environ.get("AI_CLI_SCRUB_INNER") != "1", reason="reports from the inner session only")
def test_inner_session_reports_git_usable(tmp_path):
    initialised = subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(tmp_path / "probe.git")],
        check=False,
        capture_output=True,
        text=True,
    )
    print("GIT=" + json.dumps({"returncode": initialised.returncode, "stderr": initialised.stderr.strip()}))


def _run_inner_session(test_name: str, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"tests/test_credential_environment_scrub.py::{test_name}",
            "-s",
            "-q",
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_given_git_environment_config_in_the_launching_environment_when_a_session_starts_then_git_still_runs(
    monkeypatch,
):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-vv")
    environment = {**os.environ, **GIT_ENVIRONMENT_CONFIG, "AI_CLI_SCRUB_INNER": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    completed = _run_inner_session("test_inner_session_reports_git_usable", environment)
    reported = [line for line in completed.stdout.splitlines() if line.startswith("GIT=")]
    assert len(reported) == 1, completed.stdout[-2000:]
    assert json.loads(reported[0].removeprefix("GIT=")) == {"returncode": 0, "stderr": ""}


def test_given_credentials_in_the_launching_environment_when_a_session_starts_then_none_reaches_it(monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-vv")
    environment = {**os.environ, **PLANTED_CREDENTIALS, **PLANTED_BENIGN, "AI_CLI_SCRUB_INNER": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    completed = _run_inner_session("test_inner_session_reports_surviving_names", environment)
    reported = [line for line in completed.stdout.splitlines() if line.startswith("SURVIVORS=")]
    assert len(reported) == 1, completed.stdout[-2000:]
    kept = [line for line in completed.stdout.splitlines() if line.startswith("KEPT=")]
    assert len(kept) == 1, completed.stdout[-2000:]
    assert json.loads(reported[0].removeprefix("SURVIVORS=")) == []
    assert json.loads(kept[0].removeprefix("KEPT=")) == sorted(PLANTED_BENIGN)
    assert not any(value in completed.stdout + completed.stderr for value in PLANTED_CREDENTIALS.values())
