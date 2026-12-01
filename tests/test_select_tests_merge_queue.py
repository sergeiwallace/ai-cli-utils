"""A Mergify merge-queue candidate planned on its batch's own diff, read from a fake GitHub API.

Each test builds a small repository holding ``main``, a pull request queued ahead, the batch
pull request and the draft's merge commit, serves the draft's body (a captured Mergify draft,
its commit ids pointed at this repository) and the batch pull request's record from a local
HTTP server, runs ``scripts/select_tests.py plan`` as a subprocess with ``GITHUB_API_URL``
pointing at that server, and reads the JSON plan it writes.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_tests.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "mergify_drafts"
WORKFLOWS = ("ci.yml", "ci-macos.yml", "ci-windows.yml")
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

[dispatch_evidence]
workflows = ["ci.yml", "ci-macos.yml", "ci-windows.yml"]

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
AHEAD_UNKNOWN = {"notes/ideas.txt": "an idea\n"}
AHEAD_MIXED = {**AHEAD_PLUGIN, **AHEAD_UNKNOWN}
BATCH_CHANGES = {"src/myapp/core.py": "def greet():\n    return 'hi'\n"}

CAPTURED = {
    "draft-763.json": (761, "643608003abce33696ced7d4e7fafc649dc33853", "6a234887c6327717e9d5d1468ce6af905e13a773"),
    "draft-766.json": (765, "2daad889c1989ef4516e284bd1305d2b5773d991", "6fba8841758dd381bcab668e2d822c1ac3664daf"),
}


class FakeGitHub:
    """The pull request records and workflow runs the REST API returns, and the paths it was asked for."""

    def __init__(self) -> None:
        self.pulls: dict[int, dict] = {}
        self.status: dict[int, int] = {}
        self.runs: dict[str, list[dict]] = {}
        self.commit_pulls: dict[str, list[dict]] = {}
        self.queries: list[tuple[str, str]] = []

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                fake.queries.append((path, self.headers.get("Authorization", "")))
                status, payload = 404, {"message": "Not Found"}
                pulls = f"/repos/{GITHUB_REPO}/pulls/"
                workflows = f"/repos/{GITHUB_REPO}/actions/workflows/"
                commits = f"/repos/{GITHUB_REPO}/commits/"
                if path.startswith(pulls) and path.removeprefix(pulls).isdigit():
                    number = int(path.removeprefix(pulls))
                    if number in fake.status:
                        status, payload = fake.status[number], {"message": "error"}
                    elif number in fake.pulls:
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

    def pull_paths(self) -> list[str]:
        return [path for path, _ in self.queries if "/pulls/" in path]

    def run_paths(self) -> list[str]:
        return [path for path, _ in self.queries if path.endswith("/runs")]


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
    return Queue(repo, pr_base, queue_base, checking_base, batch_head, head)


def captured_body(name: str, queue: Queue) -> tuple[int, str]:
    """The captured draft's body, with its two commit ids pointed at the test repository's."""
    number, queue_base, checking_base = CAPTURED[name]
    body = json.loads((FIXTURES / name).read_text(encoding="utf-8"))["body"]
    assert f"queue_base_sha: {queue_base}" in body and f"checking_base_sha: {checking_base}" in body
    return number, body.replace(queue_base, queue.queue_base).replace(checking_base, queue.checking_base)


def serve(fake: FakeGitHub, queue: Queue, body: str | None, numbers: tuple[int, ...] = (761,)) -> None:
    fake.pulls[763] = {
        "number": 763,
        "draft": True,
        "user": {"login": "mergify[bot]"},
        "head": {"ref": QUEUE_REF, "repo": {"full_name": GITHUB_REPO}},
        "body": body,
    }
    for number in numbers:
        fake.pulls[number] = {
            "number": number,
            "base": {"ref": "main", "sha": queue.pr_base},
            "head": {"ref": f"feature-{number}", "sha": queue.batch_head},
        }


def run(run_id: int, workflow: str, tree: str) -> dict:
    return {
        "id": run_id,
        "path": f".github/workflows/{workflow}",
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "head_sha": "a" * 40,
        "head_commit": {"id": "a" * 40, "tree_id": tree},
        "html_url": f"https://example.com/runs/{run_id}",
    }


def green_runs(fake: FakeGitHub, tree: str) -> None:
    fake.runs = {workflow: [run(100 + i, workflow, tree)] for i, workflow in enumerate(WORKFLOWS)}


def plan(
    repo: Path, api: str, *args: str, ref: str = QUEUE_REF, number: str = "763", token: str | None = "test-token"
) -> tuple[int, dict, subprocess.CompletedProcess[str]]:
    out = repo.parent / "plan.json"
    if out.exists():
        out.unlink()
    env = {k: v for k, v in os.environ.items() if k not in {"GITHUB_TOKEN", "GITHUB_API_URL"}}
    env["GITHUB_API_URL"] = api
    if token is not None:
        env["GITHUB_TOKEN"] = token
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(repo), "-j", str(out), "-H", ref, "-N", number, *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    return result.returncode, data, result


def changed(data: dict) -> dict[str, dict]:
    return {item["path"]: item for item in data["changed"]}


def assert_failed_closed(code: int, data: dict, result: subprocess.CompletedProcess[str], problem: str) -> None:
    assert code == 1, result.stderr
    assert data["mode"] == "failed"
    assert problem in data["merge_queue"]["problem"]
    assert problem in result.stdout
    assert all(info["count"] == 0 for info in data["shards"].values())
    assert "test-token" not in result.stdout + result.stderr + json.dumps(data)


@pytest.mark.parametrize(("name", "ahead_number"), [("draft-763.json", 754), ("draft-766.json", 745)])
def test_given_a_captured_draft_whose_pr_ahead_changes_the_root_plugin_when_planned_then_it_is_refused_naming_that_pr(
    tmp_path: Path, github: tuple[FakeGitHub, str], name: str, ahead_number: int
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    number, body = captured_body(name, queue)
    serve(fake, queue, body, (number,))
    carry(fake, queue, ahead_number)

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["global_impact"] == []
    assert [item["changed_path"] for item in data["ahead_global_impact"]] == ["pytest_plugin.py"]
    assert data["ahead_global_impact"][0]["carried_by"] == [ahead_number]
    assert f"carried by #{ahead_number}, queued ahead" in data["ahead_global_impact"][0]["message"]
    assert "carried by pull requests queued ahead" in result.stdout
    assert f"carried by #{ahead_number}, queued ahead" in result.stdout
    assert "dispatch_evidence" not in data
    assert all(info["count"] == 0 for info in data["shards"].values())
    assert data["unmapped"] == []
    assert data["base"] == queue.queue_base
    assert data["merge_queue"]["pull_requests"] == [number]
    assert data["merge_queue"]["queue_base_sha"] == queue.queue_base
    assert data["merge_queue"]["checking_base_sha"] == queue.checking_base
    paths = changed(data)
    assert paths["pytest_plugin.py"]["ahead_only"] is True
    assert paths["src/myapp/core.py"]["ahead_only"] is False
    assert [item["file"] for item in data["selected"]] == ["tests/test_core.py", "tests/test_util.py"]
    assert fake.pull_paths() == [f"/repos/{GITHUB_REPO}/pulls/763", f"/repos/{GITHUB_REPO}/pulls/{number}"]
    assert fake.run_paths() == []
    assert all(authorization == "Bearer test-token" for _, authorization in fake.queries)


def carry(fake: FakeGitHub, queue: Queue, number: int) -> None:
    """Associate the commit of the pull request ahead with ``number``, as the commits API does."""
    fake.commit_pulls[_git(queue.repo, "rev-parse", "ahead")] = [{"number": number}]


def test_given_a_pr_ahead_changing_a_bounded_path_when_planned_then_its_tests_are_in_the_selection(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_BOUNDED)
    _, body = captured_body("draft-763.json", queue)
    serve(fake, queue, body)

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == 0, result.stderr
    assert data["mode"] == "selected"
    assert changed(data)["src/myapp/util.py"]["ahead_only"] is True
    selected = {item["file"]: item["reasons"] for item in data["selected"]}
    assert sorted(selected) == ["tests/test_core.py", "tests/test_util.py"]
    assert {r["changed_path"] for r in selected["tests/test_util.py"]} == {"src/myapp/util.py"}
    assert data["shards"]["linux"]["count"] == 1


@pytest.mark.parametrize("attributed", [True, False])
def test_given_a_pr_ahead_adding_an_unknown_path_when_planned_then_the_candidate_fails_closed(
    tmp_path: Path, github: tuple[FakeGitHub, str], attributed: bool
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_UNKNOWN)
    _, body = captured_body("draft-763.json", queue)
    serve(fake, queue, body)
    if attributed:
        carry(fake, queue, 754)

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == 1
    assert data["mode"] == "failed"
    assert [item["path"] for item in data["unmapped"]] == ["notes/ideas.txt"]
    unknown = data["unmapped"][0]
    assert unknown["ahead_only"] is True
    assert unknown["carried_by"] == ([754] if attributed else [])
    carrier = "#754" if attributed else f"a pull request between {queue.queue_base[:12]} and {queue.checking_base[:12]}"
    assert f"carried by {carrier}, queued ahead" in unknown["message"]
    assert all(info["count"] == 0 for info in data["shards"].values())


def test_given_a_batch_of_two_whose_second_pr_changes_the_root_plugin_when_planned_then_the_plan_waits(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_MIXED)
    number, body = captured_body("draft-763.json", queue)
    body = body.replace(
        "  - number: 761\n    scopes: []\n", "  - number: 761\n    scopes: []\n  - number: 754\n    scopes: []\n"
    )
    serve(fake, queue, body, (761,))
    ahead_head = _git(queue.repo, "rev-parse", "ahead")
    fake.pulls[754] = {"number": 754, "base": {"sha": queue.pr_base}, "head": {"sha": ahead_head}}

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["merge_queue"]["pull_requests"] == [761, 754]
    assert [item["changed_path"] for item in data["global_impact"]] == ["pytest_plugin.py"]
    assert [item["path"] for item in data["unmapped"]] == ["notes/ideas.txt"]


def altered(body: str, change: str) -> str | None:
    yaml_start = body.index("```yaml\n")
    yaml_end = body.index("```\n", yaml_start + 8) + 4
    edits = {
        "no-yaml-block": lambda: body[:yaml_start] + body[yaml_end:],
        "no-metadata-section": lambda: body.replace("Metadata for CI tooling", "Metadata"),
        "empty-pull-requests": lambda: body.replace(
            "pull_requests:\n  - number: 761\n    scopes: []\n", "pull_requests: []\n"
        ),
        "no-pull-requests": lambda: body.replace("pull_requests:\n  - number: 761\n    scopes: []\n", ""),
        "word-number": lambda: body.replace("  - number: 761\n", "  - number: seven\n"),
        "quoted-number": lambda: body.replace("  - number: 761\n", '  - number: "761"\n'),
        "broken-yaml": lambda: body.replace("    scopes: []\n", "      scopes: [\n"),
        "no-queue-base": lambda: body.replace("queue_base_sha:", "queue_base:"),
        "short-sha": lambda: re.sub(r"queue_base_sha: [0-9a-f]{40}", "queue_base_sha: abc1234", body),
        "body-null": lambda: None,
    }
    result = edits[change]()
    assert result != body
    return result


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("no-yaml-block", "yaml"),
        ("no-metadata-section", "Metadata for CI tooling"),
        ("empty-pull-requests", "pull_requests"),
        ("no-pull-requests", "pull_requests"),
        ("word-number", "number"),
        ("quoted-number", "number"),
        ("broken-yaml", "yaml"),
        ("no-queue-base", "queue_base_sha"),
        ("short-sha", "queue_base_sha"),
        ("body-null", "body"),
    ],
)
def test_given_an_altered_draft_body_when_planned_then_the_plan_fails_closed(
    tmp_path: Path, github: tuple[FakeGitHub, str], change: str, problem: str
):
    fake, api = github
    queue = build_queue(tmp_path)
    _, body = captured_body("draft-763.json", queue)
    serve(fake, queue, altered(body, change))

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert_failed_closed(code, data, result, problem)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("draft-unreadable", "500"),
        ("record-unreadable", "761"),
        ("record-without-head", "761"),
        ("head-not-fetchable", "b" * 40),
        ("no-token", "GITHUB_TOKEN"),
        ("no-repository", "GITHUB_TOKEN"),
        ("no-draft-number", "pull request number"),
    ],
)
def test_given_an_unreadable_draft_or_batch_record_when_planned_then_the_plan_fails_closed(
    tmp_path: Path, github: tuple[FakeGitHub, str], change: str, problem: str
):
    fake, api = github
    queue = build_queue(tmp_path)
    _, body = captured_body("draft-763.json", queue)
    serve(fake, queue, body)
    args: tuple[str, ...] = ("-R", GITHUB_REPO)
    token: str | None = "test-token"
    number = "763"
    if change == "draft-unreadable":
        fake.status[763] = 500
    elif change == "record-unreadable":
        del fake.pulls[761]
    elif change == "record-without-head":
        del fake.pulls[761]["head"]
    elif change == "head-not-fetchable":
        fake.pulls[761]["head"]["sha"] = "b" * 40
    elif change == "no-token":
        token = None
    elif change == "no-repository":
        args = ()
    else:
        number = ""

    code, data, result = plan(queue.repo, api, *args, number=number, token=token)

    assert_failed_closed(code, data, result, problem)


@pytest.mark.parametrize(
    ("evidence", "accepted"),
    [("none", False), ("candidate-tree", False), ("pr-head-tree", False), ("head-merged-onto-main", True)],
)
def test_given_a_batch_pr_changing_a_global_path_when_planned_then_only_runs_of_its_head_merged_onto_main_accept_it(
    tmp_path: Path, github: tuple[FakeGitHub, str], evidence: str, accepted: bool
):
    fake, api = github
    queue = build_queue(
        tmp_path,
        ahead={"src/myapp/util.py": "def shout(text):\n    return text\n"},
        batch={"deps.lock": "locked 2\n", **BATCH_CHANGES},
        main_moves={"config/extra.txt": "main moved\n"},
    )
    _, body = captured_body("draft-763.json", queue)
    serve(fake, queue, body)
    merged = _git(queue.repo, "merge-tree", "--write-tree", queue.queue_base, queue.batch_head)
    trees = {
        "candidate-tree": _git(queue.repo, "rev-parse", "HEAD^{tree}"),
        "pr-head-tree": _git(queue.repo, "rev-parse", f"{queue.batch_head}^{{tree}}"),
        "head-merged-onto-main": merged,
    }
    assert len(set(trees.values())) == 3
    if evidence != "none":
        green_runs(fake, trees[evidence])

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert [item["changed_path"] for item in data["global_impact"]] == ["deps.lock"]
    assert data["dispatch_evidence"]["accepted"] is accepted
    assert data["dispatch_evidence"]["tree"] == merged
    if accepted:
        assert code == 0, result.stderr
        assert data["mode"] == "selected"
        assert [r["id"] for r in data["dispatch_evidence"]["runs"]] == [100, 101, 102]
    else:
        assert code == 1
        assert data["mode"] == "failed"
        assert merged in data["dispatch_evidence"]["problem"]
        assert all(info["count"] == 0 for info in data["shards"].values())


def test_given_a_batch_pr_that_conflicts_with_main_when_its_global_path_is_judged_then_the_plan_fails_closed(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path, batch={"deps.lock": "locked 2\n"}, main_moves={"deps.lock": "locked 3\n"})
    _, body = captured_body("draft-763.json", queue)
    serve(fake, queue, body)
    green_runs(fake, _git(queue.repo, "rev-parse", "HEAD^{tree}"))

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == 1
    assert data["mode"] == "failed"
    assert data["dispatch_evidence"]["accepted"] is False
    assert "conflict" in data["dispatch_evidence"]["problem"]
    assert fake.run_paths() == []


@pytest.mark.parametrize(
    ("ref", "event"), [("feature/greeting", "pull_request"), (QUEUE_REF, "push"), ("", "pull_request")]
)
def test_given_no_merge_queue_candidate_when_planned_then_the_plan_is_the_head_parent_diff_as_before(
    tmp_path: Path, github: tuple[FakeGitHub, str], ref: str, event: str
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    serve(fake, queue, "unused")
    out = tmp_path / "plain.json"
    plain = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(queue.repo), "-j", str(out), "-e", event],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "GITHUB_TOKEN"},
        check=False,
    )

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO, "-e", event, ref=ref)

    assert fake.pull_paths() == []
    assert "merge_queue" not in data
    assert code == plain.returncode
    expected = json.loads(out.read_text(encoding="utf-8"))
    expected.pop("dispatch_evidence", None)
    data.pop("dispatch_evidence", None)
    assert data == expected
    if event == "pull_request":
        assert [item["changed_path"] for item in data["global_impact"]] == ["pytest_plugin.py"]


def plain_plan(queue: Queue, tmp_path: Path, event: str = "pull_request") -> tuple[int, dict]:
    out = tmp_path / "plain.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "-r", str(queue.repo), "-j", str(out), "-e", event],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "GITHUB_TOKEN"},
        check=False,
    )
    return result.returncode, json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("author", "head_repo"),
    [
        ("someone", GITHUB_REPO),
        ("mergify", GITHUB_REPO),
        ("mergify[bot]", "fork-owner/myproject"),
        ("mergify[bot]", None),
        (None, GITHUB_REPO),
    ],
)
def test_given_a_queue_branch_not_opened_by_mergify_on_this_repository_when_planned_then_it_plans_as_an_ordinary_pr(
    tmp_path: Path, github: tuple[FakeGitHub, str], author: str | None, head_repo: str | None
):
    fake, api = github
    queue = build_queue(tmp_path, ahead=AHEAD_PLUGIN)
    _, body = captured_body("draft-763.json", queue)
    serve(fake, queue, body)
    fake.pulls[763]["user"] = {"login": author} if author is not None else None
    fake.pulls[763]["head"]["repo"] = {"full_name": head_repo} if head_repo is not None else None
    expected_code, expected = plain_plan(queue, tmp_path)

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == expected_code == 1
    assert data.pop("dispatch_evidence")["accepted"] is False
    assert expected.pop("dispatch_evidence")["accepted"] is False
    assert data == expected
    assert "merge_queue" not in data
    assert [item["changed_path"] for item in data["global_impact"]] == ["pytest_plugin.py"]
    assert fake.pull_paths() == [f"/repos/{GITHUB_REPO}/pulls/763"]
    assert "ordinary pull request" in result.stderr


SHELL_TEXT = '$(touch pwned-subst) `touch pwned-tick` "; touch pwned-quote; " ${{ github.token }} $HOME\nline two'


def test_given_a_draft_body_with_shell_metacharacters_when_planned_then_they_reach_the_parser_unchanged_and_run_nothing(
    tmp_path: Path, github: tuple[FakeGitHub, str]
):
    fake, api = github
    queue = build_queue(tmp_path)
    _, body = captured_body("draft-763.json", queue)
    prose = body.replace("### What this draft tests\n", f"### What this draft tests\n\n{SHELL_TEXT}\n")
    serve(fake, queue, prose)

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == 0, result.stderr
    assert data["merge_queue"]["pull_requests"] == [761]
    assert data["global_impact"] == []
    hostile = body.replace("  - number: 761\n", "  - number: $(touch pwned-subst) `touch pwned-tick`\n")
    serve(fake, queue, hostile)

    code, data, result = plan(queue.repo, api, "-R", GITHUB_REPO)

    assert code == 1
    assert "'$(touch pwned-subst) `touch pwned-tick`'" in data["merge_queue"]["problem"]
    assert sorted(p.name for p in tmp_path.rglob("pwned*")) == []
    assert sorted(p.name for p in Path.cwd().glob("pwned*")) == []
