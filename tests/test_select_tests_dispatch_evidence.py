"""A global-impact pull request plan accepted on dispatched full runs of its SHA, read from a fake Actions API.

Each test commits a change to a small repository, serves the runs the GitHub Actions REST API
would return from a local HTTP server, runs ``scripts/select_tests.py plan`` as a subprocess
with ``GITHUB_API_URL`` pointing at that server, and reads the JSON plan it writes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_tests.py"
WORKFLOWS = ("ci.yml", "ci-macos.yml", "ci-windows.yml")
GITHUB_REPO = "owner/myproject"

CONFIG = """\
symbol_hubs = []

[tree]
test_files = ["tests/**/test_*.py"]
helpers = ["tests/**/*.py"]
import_roots = ["src", "tests", "."]
fixture_dirs = []

[modes]
full = ["push", "workflow_dispatch"]
selected = ["pull_request"]

[dispatch_evidence]
workflows = ["ci.yml", "ci-macos.yml", "ci-windows.yml"]

[shards.linux]
files_per_shard = 100
max_shards = 1

[[full_triggers]]
name = "dependencies"
paths = ["deps.lock"]
reason = "the locked dependencies change how every test runs"

[[no_test]]
name = "config"
paths = ["config/*"]
reason = "the selection config of this fixture"
"""

FILES = {
    "config/test-selection.toml": CONFIG,
    "deps.lock": "locked 1\n",
    "src/myapp/__init__.py": "",
    "src/myapp/core.py": "def greet():\n    return 'hello'\n",
    "tests/test_core.py": "from myapp.core import greet\n\n\ndef test_greet():\n    assert greet()\n",
}


class FakeActions:
    """The runs each workflow's ``/actions/workflows/<file>/runs`` endpoint returns, and the queries it saw."""

    def __init__(self) -> None:
        self.runs: dict[str, list[dict]] = {}
        self.status = 200
        self.queries: list[tuple[str, dict[str, list[str]], str]] = []

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlsplit(self.path)
                fake.queries.append((url.path, parse_qs(url.query), self.headers.get("Authorization", "")))
                prefix = f"/repos/{GITHUB_REPO}/actions/workflows/"
                workflow = url.path.removeprefix(prefix).removesuffix("/runs")
                body = json.dumps({"workflow_runs": fake.runs.get(workflow, [])}).encode()
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                return

        return Handler


@pytest.fixture
def actions() -> Iterator[tuple[FakeActions, str]]:
    fake = FakeActions()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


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
    commit(root, {"deps.lock": "locked 2\n", "src/myapp/core.py": "def greet():\n    return 'hi'\n"})
    return root


def run(run_id: int, workflow: str, sha: str, **overrides: object) -> dict:
    record = {
        "id": run_id,
        "path": f".github/workflows/{workflow}",
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "head_sha": sha,
        "head_commit": {"id": sha, "tree_id": "c" * 40},
        "html_url": f"https://example.com/runs/{run_id}",
    }
    record.update(overrides)
    return record


def green_runs(fake: FakeActions, sha: str) -> None:
    fake.runs = {workflow: [run(100 + i, workflow, sha)] for i, workflow in enumerate(WORKFLOWS)}


def plan(
    repo: Path, api: str, *args: str, token: str | None = "test-token"
) -> tuple[int, dict, subprocess.CompletedProcess[str]]:
    out = repo.parent / "plan.json"
    if out.exists():
        out.unlink()
    env = {k: v for k, v in os.environ.items() if k not in {"GITHUB_TOKEN", "GITHUB_API_URL"}}
    env["GITHUB_API_URL"] = api
    if token is not None:
        env["GITHUB_TOKEN"] = token
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(repo), "-j", str(out), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    return result.returncode, data, result


def head_sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def test_given_green_dispatched_runs_of_the_same_sha_when_planned_then_the_global_impact_path_is_accepted(
    repo: Path, actions: tuple[FakeActions, str]
):
    fake, api = actions
    green_runs(fake, head_sha(repo))

    code, data, result = plan(repo, api, "-R", GITHUB_REPO)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert [item["changed_path"] for item in data["global_impact"]] == ["deps.lock"]
    assert data["dispatch_evidence"]["accepted"] is True
    assert data["dispatch_evidence"]["head"] == head_sha(repo)
    assert [(r["workflow"], r["id"]) for r in data["dispatch_evidence"]["runs"]] == [
        ("ci.yml", 100),
        ("ci-macos.yml", 101),
        ("ci-windows.yml", 102),
    ]
    assert [item["file"] for item in data["selected"]] == ["tests/test_core.py"]
    assert data["shards"]["linux"]["count"] == 1
    assert "https://example.com/runs/100" in result.stdout
    paths = sorted(path for path, _, _ in fake.queries)
    assert paths == sorted(f"/repos/{GITHUB_REPO}/actions/workflows/{w}/runs" for w in WORKFLOWS)
    for _, query, authorization in fake.queries:
        assert query["event"] == ["workflow_dispatch"]
        assert authorization == "Bearer test-token"
    assert "test-token" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("missing", "ci-windows.yml"),
        ("red", "ci-windows.yml"),
        ("pull-request-event", "ci-windows.yml"),
        ("other-sha", "ci-windows.yml"),
        ("same-tree-other-sha", "ci-windows.yml"),
    ],
)
def test_given_one_workflow_without_a_green_dispatched_run_of_the_sha_when_planned_then_the_plan_waits(
    repo: Path, actions: tuple[FakeActions, str], change: str, problem: str
):
    fake, api = actions
    sha = head_sha(repo)
    green_runs(fake, sha)
    windows = run(102, "ci-windows.yml", sha)
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    fake.runs["ci-windows.yml"] = {
        "missing": [],
        "red": [{**windows, "conclusion": "failure"}],
        "pull-request-event": [{**windows, "event": "pull_request"}],
        "other-sha": [run(102, "ci-windows.yml", "b" * 40)],
        "same-tree-other-sha": [run(102, "ci-windows.yml", "b" * 40, head_commit={"id": "b" * 40, "tree_id": tree})],
    }[change]

    code, data, result = plan(repo, api, "-R", GITHUB_REPO)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["dispatch_evidence"]["accepted"] is False
    assert problem in data["dispatch_evidence"]["problem"]
    assert "waits" in data["global_impact"][0]["message"]
    assert "waits" in result.stderr
    assert all(info["count"] == 0 for info in data["shards"].values())


def test_given_an_api_error_when_planned_then_the_plan_fails_closed_without_printing_the_token(
    repo: Path, actions: tuple[FakeActions, str]
):
    fake, api = actions
    green_runs(fake, head_sha(repo))
    fake.status = 500

    code, data, result = plan(repo, api, "-R", GITHUB_REPO)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["dispatch_evidence"]["accepted"] is False
    assert "500" in data["dispatch_evidence"]["problem"]
    assert "test-token" not in result.stdout + result.stderr + json.dumps(data)


@pytest.mark.parametrize(("args", "token"), [((), "test-token"), (("-R", GITHUB_REPO), None)])
def test_given_no_repository_or_no_token_when_planned_then_the_plan_waits_without_reading_the_api(
    repo: Path, actions: tuple[FakeActions, str], args: tuple[str, ...], token: str | None
):
    fake, api = actions
    green_runs(fake, head_sha(repo))

    code, data, result = plan(repo, api, *args, token=token)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["dispatch_evidence"]["accepted"] is False
    assert fake.queries == []


def test_given_an_unmapped_path_beside_the_global_one_when_planned_then_dispatched_runs_do_not_rescue_it(
    repo: Path, actions: tuple[FakeActions, str]
):
    fake, api = actions
    commit(repo, {"notes/ideas.txt": "an idea\n"})
    green_runs(fake, head_sha(repo))

    code, data, result = plan(repo, api, "-R", GITHUB_REPO, "-b", "HEAD~2")

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["path"] for item in data["unmapped"]] == ["notes/ideas.txt"]
    assert fake.queries == []


def test_given_a_push_event_when_planned_then_no_dispatched_run_is_read(repo: Path, actions: tuple[FakeActions, str]):
    fake, api = actions

    code, data, result = plan(repo, api, "-R", GITHUB_REPO, "-e", "push")

    assert code == 0, result.stderr
    assert data["mode"] == "full"
    assert fake.queries == []
