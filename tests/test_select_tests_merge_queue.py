"""A Mergify merge-queue candidate: the verdict is the ordinary plan of its union, with diagnostics.

Each test builds a small repository holding ``main``, a pull request queued ahead, the pull
request under test and the draft's merge commit, writes the draft's body (a captured Mergify
draft, its commit ids pointed at this repository) to a file, serves the queued pull requests'
records and commit associations from a local HTTP server, runs ``scripts/select_tests.py plan``
as a subprocess with ``GITHUB_API_URL`` pointing at that server, and compares the JSON plan
with the ordinary plan of the same commit.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import posix_shell
import pytest
import yaml
from process_ownership import spawn_owned

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_tests.py"
CI_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "mergify_drafts"
GITHUB_REPO = "example-owner/myproject"
QUEUE_REF = "mergify/merge-queue/70c94d7bc4"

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

[merge_queue]
fetch_timeout_seconds = 3

[shards.linux]
files_per_shard = 100
max_shards = 1

[[full_triggers]]
name = "root plugin"
paths = ["pytest_plugin.py"]
reason = "the root pytest plugin runs under every test"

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
    "pytest_plugin.py": "def pytest_configure(config):\n    return None\n",
    "src/myapp/__init__.py": "",
    "src/myapp/core.py": "def greet():\n    return 'hello'\n",
    "src/myapp/util.py": "def shout(text):\n    return text.upper()\n",
    "tests/test_core.py": "from myapp.core import greet\n\n\ndef test_greet():\n    assert greet()\n",
    "tests/test_util.py": "from myapp.util import shout\n\n\ndef test_shout():\n    assert shout('a') == 'A'\n",
}

AHEAD_BOUNDED = {"src/myapp/util.py": "def shout(text):\n    return text.upper() + '!'\n"}
AHEAD_PLUGIN = {"pytest_plugin.py": "def pytest_configure(config):\n    config.option.verbose = 1\n", **AHEAD_BOUNDED}
AHEAD_MIXED = {**AHEAD_PLUGIN, "notes/ideas.txt": "an idea\n"}
BATCH_CHANGES = {"src/myapp/core.py": "def greet():\n    return 'hi'\n"}

CAPTURED = {
    "draft-763.json": (761, "643608003abce33696ced7d4e7fafc649dc33853", "6a234887c6327717e9d5d1468ce6af905e13a773"),
    "draft-766.json": (765, "2daad889c1989ef4516e284bd1305d2b5773d991", "6fba8841758dd381bcab668e2d822c1ac3664daf"),
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class Queue:
    """The commits of one candidate: main, the batch pull request, the tip after the PR ahead, the head under test."""

    repo: Path
    pr_base: str
    queue_base: str
    checking_base: str
    batch_head: str
    ahead_head: str
    head: str


def build_queue(
    tmp_path: Path,
    ahead: dict[str, str] = AHEAD_BOUNDED,
    batch: dict[str, str] = BATCH_CHANGES,
    main_moves: dict[str, str] | None = None,
) -> Queue:
    repo = tmp_path / "myproject"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "commit.gpgsign", "false")
    pr_base = commit(repo, FILES)
    queue_base = commit(repo, main_moves) if main_moves else pr_base
    _git(repo, "checkout", "-q", "-b", "ahead", pr_base)
    ahead_head = commit(repo, ahead)
    _git(repo, "checkout", "-q", "-b", "batch", pr_base)
    batch_head = commit(repo, batch)
    _git(repo, "checkout", "-q", "-b", "draft", queue_base)
    _git(repo, "merge", "-q", "--no-ff", "-X", "theirs", "-m", "ahead", ahead_head)
    checking_base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-ff", "-X", "theirs", "-m", "batch", batch_head)
    draft_head = _git(repo, "rev-parse", "HEAD")
    head = _git(repo, "commit-tree", f"{draft_head}^{{tree}}", "-p", queue_base, "-p", draft_head, "-m", "merge")
    _git(repo, "checkout", "-q", "--detach", head)
    return Queue(repo, pr_base, queue_base, checking_base, batch_head, ahead_head, head)


def captured_body(name: str, queue: Queue) -> tuple[int, str]:
    """The captured draft's body, with its two commit ids pointed at the test repository's."""
    number, queue_base, checking_base = CAPTURED[name]
    body = json.loads((FIXTURES / name).read_text(encoding="utf-8"))["body"]
    assert f"queue_base_sha: {queue_base}" in body and f"checking_base_sha: {checking_base}" in body
    return number, body.replace(queue_base, queue.queue_base).replace(checking_base, queue.checking_base)


class FakeGitHub:
    """The pull request records, commit associations and workflow runs the REST API returns."""

    def __init__(self) -> None:
        self.pulls: dict[int, dict] = {}
        self.commit_pulls: dict[str, list[dict]] = {}
        self.runs: dict[str, list[dict]] = {}
        self.queries: list[str] = []

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                fake.queries.append(path)
                status, payload = 404, {"message": "Not Found"}
                pulls = f"/repos/{GITHUB_REPO}/pulls/"
                commits = f"/repos/{GITHUB_REPO}/commits/"
                workflows = f"/repos/{GITHUB_REPO}/actions/workflows/"
                if path.startswith(pulls) and path.removeprefix(pulls).isdigit():
                    number = int(path.removeprefix(pulls))
                    if number in fake.pulls:
                        status, payload = 200, fake.pulls[number]
                elif path.startswith(commits) and path.endswith("/pulls"):
                    sha = path.removeprefix(commits).removesuffix("/pulls")
                    if sha in fake.commit_pulls:
                        status, payload = 200, fake.commit_pulls[sha]
                elif path.startswith(workflows) and path.endswith("/runs"):
                    workflow = path.removeprefix(workflows).removesuffix("/runs")
                    status, payload = 200, {"workflow_runs": fake.runs.get(workflow, [])}
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                return

        return Handler

    def diagnostic_reads(self) -> list[str]:
        return [path for path in self.queries if not path.endswith("/runs")]


@pytest.fixture
def github() -> Iterator[tuple[FakeGitHub, str]]:
    fake = FakeGitHub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def records(fake: FakeGitHub, queue: Queue, batch: int = 761, ahead: int | None = None) -> None:
    fake.pulls[batch] = {"number": batch, "base": {"sha": queue.pr_base}, "head": {"sha": queue.batch_head}}
    if ahead is not None:
        fake.pulls[ahead] = {"number": ahead, "base": {"sha": queue.pr_base}, "head": {"sha": queue.ahead_head}}


def plan(
    queue: Queue,
    api: str,
    body: str | None,
    ref: str = QUEUE_REF,
    author: str = "mergify[bot]",
    head_repo: str = GITHUB_REPO,
    event: str = "pull_request",
) -> tuple[int, dict, subprocess.CompletedProcess[str]]:
    out = queue.repo.parent / "plan.json"
    if out.exists():
        out.unlink()
    args = ["-e", event, "-R", GITHUB_REPO, "-H", ref, "-A", author, "-P", head_repo]
    if body is not None:
        body_file = queue.repo.parent / "pr-body.md"
        body_file.write_bytes(body.encode("utf-8"))
        args += ["-F", str(body_file)]
    env = {k: v for k, v in os.environ.items() if k not in {"GITHUB_TOKEN", "GITHUB_API_URL"}}
    env.update(GITHUB_API_URL=api, GITHUB_TOKEN="test-token")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(queue.repo), "-j", str(out), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    return result.returncode, data, result


def ordinary(queue: Queue, api: str, event: str = "pull_request") -> tuple[int, dict]:
    code, data, _ = plan(queue, api, None, ref="feature/greeting", author="someone", event=event)
    return code, data


def verdict(data: dict) -> dict:
    return {key: value for key, value in data.items() if key != "merge_queue"}


def ahead_span(queue: Queue) -> str:
    return f"the pull requests queued ahead ({queue.queue_base[:12]}..{queue.checking_base[:12]})"


@pytest.mark.parametrize("name", ["draft-763.json", "draft-766.json"])
def test_given_a_captured_draft_whose_pr_ahead_changes_the_root_plugin_when_planned_then_the_ahead_span_plan_names_it(
    tmp_path: Path, github: tuple[FakeGitHub, str], name: str
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    number, body = captured_body(name, queue)
    records(fake, queue, batch=number)
    fake.commit_pulls[queue.ahead_head] = [{"number": 754, "head": {"ref": "feature-ahead"}}]
    expected_code, expected = ordinary(queue, api)

    code, data, result = plan(queue, api, body)

    assert code == expected_code == 1
    assert verdict(data) == expected
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == ["pytest_plugin.py"]
    assert data["merge_queue"]["pull_requests"] == [number]
    assert data["merge_queue"]["refusals"] == [
        {"path": "pytest_plugin.py", "carried_by": [], "message": f"pytest_plugin.py: carried by {ahead_span(queue)}"}
    ]
    assert f"pytest_plugin.py: carried by {ahead_span(queue)}" in result.stdout
    assert "never change this verdict" in result.stdout
    assert not any("/commits/" in path for path in fake.queries)


def test_given_queued_prs_listed_in_queue_order_when_the_union_is_refused_then_each_refusal_names_its_own_plan(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_MIXED, batch={"deps.lock": "locked 2\n", **BATCH_CHANGES})
    _, body = captured_body("draft-763.json", queue)
    body = body.replace("  - number: 761\n", "  - number: 754\n    scopes: []\n  - number: 761\n")
    records(fake, queue, batch=761, ahead=754)
    expected_code, expected = ordinary(queue, api)

    code, data, result = plan(queue, api, body)

    assert code == expected_code == 1
    assert verdict(data) == expected
    assert data["merge_queue"]["pull_requests"] == [754, 761]
    assert {item["path"]: item["message"] for item in data["merge_queue"]["refusals"]} == {
        "deps.lock": "deps.lock: carried by #761, the pull request under test",
        "pytest_plugin.py": "pytest_plugin.py: carried by #754, queued ahead",
        "notes/ideas.txt": "notes/ideas.txt: carried by #754, queued ahead",
    }
    assert not any("/commits/" in path for path in fake.queries)


def altered(body: str, change: str) -> str:
    yaml_start = body.index("```yaml\n")
    yaml_end = body.index("```\n", yaml_start + 8) + 4
    edits = {
        "no-yaml-block": lambda: body[:yaml_start] + body[yaml_end:],
        "no-metadata-section": lambda: body.replace("Metadata for CI tooling", "Metadata"),
        "empty-pull-requests": lambda: body.replace(
            "pull_requests:\n  - number: 761\n    scopes: []\n", "pull_requests: []\n"
        ),
        "word-number": lambda: body.replace("  - number: 761\n", "  - number: seven\n"),
        "quoted-number": lambda: body.replace("  - number: 761\n", '  - number: "761"\n'),
        "broken-yaml": lambda: body.replace("    scopes: []\n", "      scopes: [\n"),
        "short-sha": lambda: re.sub(r"queue_base_sha: [0-9a-f]{40}", "queue_base_sha: abc1234", body),
        "empty-body": lambda: "",
    }
    result = edits[change]()
    assert result != body
    return result


@pytest.mark.parametrize(
    "change",
    [
        "no-yaml-block",
        "no-metadata-section",
        "empty-pull-requests",
        "word-number",
        "quoted-number",
        "broken-yaml",
        "short-sha",
        "empty-body",
    ],
)
def test_given_an_altered_draft_body_when_planned_then_the_verdict_is_the_unions_and_there_are_no_diagnostics(
    tmp_path: Path, github: tuple[FakeGitHub, str], change: str
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    expected_code, expected = ordinary(queue, api)

    code, data, result = plan(queue, api, altered(body, change))

    assert code == expected_code == 1
    assert verdict(data) == expected
    assert data["merge_queue"]["problem"].startswith("no diagnostics:")
    assert data["merge_queue"]["refusals"] == []
    assert fake.diagnostic_reads() == []


def test_given_unreadable_queued_records_when_the_union_is_refused_then_the_carrier_is_unavailable_and_the_verdict_stands(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, batch={"deps.lock": "locked 2\n", **BATCH_CHANGES})
    _, body = captured_body("draft-763.json", queue)
    expected_code, expected = ordinary(queue, api)

    code, data, result = plan(queue, api, body)

    assert code == expected_code == 1
    assert verdict(data) == expected
    assert data["merge_queue"]["refusals"] == [
        {"path": "deps.lock", "carried_by": [], "message": "deps.lock: carrier unavailable"}
    ]


def test_given_a_candidate_whose_union_passes_when_planned_then_every_pr_ahead_keeps_its_tests_and_nothing_else_is_read(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_BOUNDED)
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    expected_code, expected = ordinary(queue, api)

    code, data, result = plan(queue, api, body)

    assert code == expected_code == 0, result.stderr
    assert data == expected
    assert [item["file"] for item in data["selected"]] == ["tests/test_core.py", "tests/test_util.py"]
    assert fake.diagnostic_reads() == []


@pytest.mark.parametrize(
    ("author", "head_repo"),
    [
        ("someone", GITHUB_REPO),
        ("mergify", GITHUB_REPO),
        ("mergify[bot]", "fork-owner/myproject"),
        ("", ""),
        ("mergify[bot]", ""),
    ],
)
def test_given_a_queue_branch_not_opened_by_mergify_on_this_repository_when_planned_then_it_plans_as_an_ordinary_pr(
    tmp_path: Path, github: tuple[FakeGitHub, str], author: str, head_repo: str
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    expected_code, expected = ordinary(queue, api)

    code, data, result = plan(queue, api, body, author=author, head_repo=head_repo)

    assert code == expected_code == 1
    assert data == expected
    assert fake.diagnostic_reads() == []


@pytest.mark.parametrize(
    ("ref", "event"), [("feature/greeting", "pull_request"), (QUEUE_REF, "push"), ("", "pull_request")]
)
def test_given_no_merge_queue_candidate_when_planned_then_no_diagnostics_are_added(
    tmp_path: Path, github: tuple[FakeGitHub, str], ref: str, event: str
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    expected_code, expected = ordinary(queue, api, event=event)

    code, data, result = plan(queue, api, body, ref=ref, event=event)

    assert code == expected_code
    assert data == expected
    assert "merge_queue" not in data
    assert fake.diagnostic_reads() == []


SHELL_TEXT = '$(touch pwned-subst) `touch pwned-tick` "; touch pwned-quote; " ${{ github.token }} $HOME\nline two\n'


@pytest.mark.skipif(sys.platform == "win32", reason="the plan step's run script runs only on the Linux plan runner")
def test_given_a_body_with_shell_metacharacters_when_the_plan_step_runs_then_it_writes_the_body_byte_for_byte(
    tmp_path: Path,
):
    step = next(
        s
        for s in yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["plan"]["steps"]
        if s.get("id") == "plan"
    )
    script = (
        step["run"].replace("${{ github.event_name }}", "pull_request").replace("${{ github.repository }}", GITHUB_REPO)
    )
    assert "${{" not in script
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "uv"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$UV_ARGS"\n', encoding="utf-8")
    stub.chmod(0o755)
    body = f"before\n{SHELL_TEXT}after `id` $(id)"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "UV_ARGS": str(tmp_path / "uv-args"),
        "HEAD_REF": QUEUE_REF,
        "PR_AUTHOR": "mergify[bot]",
        "PR_HEAD_REPO": GITHUB_REPO,
        "PR_BODY": body,
    }

    result = subprocess.run(
        [posix_shell.require_bash(), "-e", "-c", script], cwd=tmp_path, env=env, capture_output=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "pr-body.md").read_bytes() == body.encode("utf-8")
    assert f"-F\n{tmp_path / 'pr-body.md'}\n" in (tmp_path / "uv-args").read_text(encoding="utf-8")
    assert sorted(p.name for p in tmp_path.rglob("pwned*")) == []


def test_given_a_body_with_shell_metacharacters_when_planned_then_they_reach_the_parser_unchanged_and_run_nothing(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    hostile = body.replace("  - number: 761\n", "  - number: $(touch pwned-subst) `touch pwned-tick`\n")

    code, data, result = plan(queue, api, f"{SHELL_TEXT}{hostile}")

    assert code == 1
    assert "'$(touch pwned-subst) `touch pwned-tick`'" in data["merge_queue"]["problem"]
    assert sorted(p.name for p in tmp_path.rglob("pwned*")) == []
    assert sorted(p.name for p in Path.cwd().glob("pwned*")) == []


def test_given_a_global_impact_candidate_with_green_dispatched_runs_of_every_tree_when_planned_then_it_still_fails(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, batch={"deps.lock": "locked 2\n", **BATCH_CHANGES})
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    trees = {_git(queue.repo, "rev-parse", f"{sha}^{{tree}}") for sha in (queue.head, queue.batch_head)}
    trees.add(_git(queue.repo, "merge-tree", "--write-tree", queue.queue_base, queue.batch_head))
    fake.runs = {
        workflow: [
            {
                "id": 100 + i,
                "path": f".github/workflows/{workflow}",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
                "head_sha": "a" * 40,
                "head_commit": {"id": "a" * 40, "tree_id": tree},
            }
            for i, tree in enumerate(sorted(trees))
        ]
        for workflow in ("ci.yml", "ci-macos.yml", "ci-windows.yml")
    }

    code, data, result = plan(queue, api, body)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["changed_path"] for item in data["global_impact"]] == ["deps.lock"]
    assert "dispatch_evidence" not in data
    assert all(info["count"] == 0 for info in data["shards"].values())
    assert [path for path in fake.queries if path.endswith("/runs")] == []


def test_given_a_listed_pr_whose_base_moved_past_its_fork_point_when_planned_then_its_own_plan_starts_at_the_merge_base(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(
        tmp_path, ahead=AHEAD_PLUGIN, main_moves={"pytest_plugin.py": "def pytest_configure(config):\n    return 1\n"}
    )
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    fake.pulls[761]["base"]["sha"] = queue.queue_base

    code, data, result = plan(queue, api, body)

    assert code == 1
    assert {item["path"]: item["message"] for item in data["merge_queue"]["refusals"]} == {
        "pytest_plugin.py": f"pytest_plugin.py: carried by {ahead_span(queue)}"
    }


def hanging_origin(queue: Queue) -> None:
    _git(queue.repo, "config", "protocol.ext.allow", "always")
    _git(queue.repo, "remote", "add", "origin", "ext::sh -c sleep% 60")


@pytest.mark.skipif(sys.platform == "win32", reason="the hanging remote is a POSIX shell command")
def test_given_a_commit_fetch_that_hangs_when_diagnostics_run_then_it_stops_at_the_configured_timeout(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, batch={"deps.lock": "locked 2\n", **BATCH_CHANGES})
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    fake.pulls[761]["head"]["sha"] = "b" * 40
    hanging_origin(queue)
    started = time.monotonic()

    code, data, result = plan(queue, api, body)

    assert time.monotonic() - started < 30
    assert code == 1
    assert data["merge_queue"]["refusals"] == [
        {"path": "deps.lock", "carried_by": [], "message": "deps.lock: carrier unavailable"}
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="the hanging remote is a POSIX shell command")
def test_given_slow_diagnostics_when_planned_then_the_github_output_is_written_before_they_finish(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, batch={"deps.lock": "locked 2\n", **BATCH_CHANGES})
    _, body = captured_body("draft-763.json", queue)
    records(fake, queue)
    fake.pulls[761]["head"]["sha"] = "b" * 40
    hanging_origin(queue)
    body_file = tmp_path / "pr-body.md"
    body_file.write_text(body, encoding="utf-8")
    output = tmp_path / "github-output.txt"
    env = {k: v for k, v in os.environ.items() if k not in {"GITHUB_TOKEN", "GITHUB_API_URL"}}
    env.update(GITHUB_API_URL=api, GITHUB_TOKEN="test-token")
    args = ["-R", GITHUB_REPO, "-H", QUEUE_REF, "-A", "mergify[bot]", "-P", GITHUB_REPO, "-F", str(body_file)]
    command = [sys.executable, str(SCRIPT), "plan", "-r", str(queue.repo), "-o", "linux", "-g", str(output), *args]
    proc = spawn_owned(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        deadline = time.monotonic() + 20
        while not (output.exists() and output.read_text(encoding="utf-8")) and time.monotonic() < deadline:
            time.sleep(0.05)
        running = proc.poll() is None
        written = output.read_text(encoding="utf-8") if output.exists() else ""
    finally:
        proc.wait(timeout=60)

    assert "mode=failed" in written
    assert running
    assert proc.returncode == 1
