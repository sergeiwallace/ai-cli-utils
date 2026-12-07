"""Focused tests for scripts/pr_task_link.py, config/task-gate.toml, and pre-push hook wiring."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts import pr_task_link

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "pr_task_link.py"
DEFAULT_CONFIG = REPO_ROOT / "config" / "task-gate.toml"
PRE_COMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"
URL = "https://github.com/example/ai-cli-utils.git"
ZERO = "0" * 40
HEAD = "a" * 40

FAKE_BD = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_BD_STATE"])
log_path = Path(os.environ["FAKE_BD_LOG"])
state = json.loads(state_path.read_text(encoding="utf-8"))
argv = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\\n")

if state.get("fail"):
    print("simulated store failure", file=sys.stderr)
    sys.exit(2)

if argv[:3] == ["config", "get", "issue_prefix"]:
    print(state.get("prefix", ""))
    sys.exit(0)

if argv[:1] == ["list"]:
    wanted_ids = set()
    statuses = set()
    index = 1
    while index < len(argv):
        if argv[index] == "--id":
            wanted_ids = {item.lower() for item in argv[index + 1].split(",") if item}
            index += 2
        elif argv[index] == "--status":
            statuses = {item.lower() for item in argv[index + 1].split(",") if item}
            index += 2
        else:
            index += 1
    matched = [
        row
        for row in state.get("issues", [])
        if (not wanted_ids or row["id"].lower() in wanted_ids)
        and (not statuses or row["status"].lower() in statuses)
    ]
    print(json.dumps(matched))
    sys.exit(0)

if argv[:1] == ["show"]:
    target = argv[1].lower()
    matched = [row for row in state.get("issues", []) if row["id"].lower() == target]
    if not matched:
        print(f"not found: {argv[1]}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(matched))
    sys.exit(0)

if argv[:2] == ["label", "add"]:
    target = argv[2].lower()
    label = argv[3]
    for row in state.get("issues", []):
        if row["id"].lower() == target:
            labels = row.setdefault("labels", [])
            if label not in labels:
                labels.append(label)
            state_path.write_text(json.dumps(state), encoding="utf-8")
            sys.exit(0)
    print(f"not found: {argv[2]}", file=sys.stderr)
    sys.exit(1)

print(f"unexpected bd args: {argv}", file=sys.stderr)
sys.exit(2)
"""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=True,
    )


class FakeStore:
    def __init__(self, tmp: Path, prefix: str = "MY-CLI") -> None:
        self.tmp = tmp
        self.prefix = prefix
        self.repo = tmp / "repo"
        self.repo.mkdir()
        (self.repo / ".beads").mkdir()
        (self.repo / ".beads" / "config.yaml").write_text(
            f'issue-prefix: "{prefix}"\n',
            encoding="utf-8",
        )
        self.fake_bd = tmp / "fake_bd.py"
        self.fake_bd.write_text(FAKE_BD, encoding="utf-8")
        self.fake_bd.chmod(0o755)
        self.state = tmp / "state.json"
        self.log = tmp / "calls.jsonl"
        self.issues: list[dict] = []
        self.fail = False
        self.config = tmp / "task-gate.toml"
        self.config.write_text(
            f"bd_command = {json.dumps([sys.executable, str(self.fake_bd)])}\n\n"
            + DEFAULT_CONFIG.read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    def save(self) -> None:
        self.state.write_text(
            json.dumps({"issues": self.issues, "fail": self.fail, "prefix": self.prefix}),
            encoding="utf-8",
        )
        self.log.unlink(missing_ok=True)

    def run(
        self,
        *args: str,
        stdin: str = "",
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        config: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.save()
        env = {
            **os.environ,
            "FAKE_BD_STATE": str(self.state),
            "FAKE_BD_LOG": str(self.log),
        }
        if extra_env:
            env.update(extra_env)
        cfg_path = self.config if config is None else config
        cmd = [sys.executable, str(SCRIPT), "--config", str(cfg_path), *args]
        done = subprocess.run(
            cmd,
            cwd=cwd or self.repo,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.issues = json.loads(self.state.read_text(encoding="utf-8"))["issues"]
        return done

    def push(
        self,
        branch: str,
        remote_sha: str = ZERO,
        url: str = URL,
    ) -> subprocess.CompletedProcess[str]:
        line = f"refs/heads/{branch} {HEAD} refs/heads/{branch} {remote_sha}\n"
        return self.run(
            "check-push",
            "--pre-push-stdin",
            "--remote-url",
            url,
            stdin=line,
        )

    def bd_calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]


def task(
    issue_id: str,
    status: str = "open",
    labels: tuple[str, ...] = (),
) -> dict:
    return {
        "id": issue_id,
        "status": status,
        "priority": 1,
        "metadata": {},
        "labels": list(labels),
    }


@pytest.fixture
def store(tmp_path: Path) -> FakeStore:
    return FakeStore(tmp_path)


def test_given_the_repo_config_when_read_then_the_task_gate_and_pre_push_hook_are_wired() -> None:
    assert SCRIPT.is_file()
    if os.name != "nt":
        assert SCRIPT.stat().st_mode & stat.S_IXUSR

    parsed = tomllib.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    assert parsed["task_gate"]["exempt_branches"] == ["wt/*--*/held-*"]
    assert parsed["task_gate"]["exempt_reason"]

    precommit = yaml.safe_load(PRE_COMMIT_CONFIG.read_text(encoding="utf-8"))
    hooks = [hook for repo in precommit["repos"] for hook in repo.get("hooks", []) if hook["id"] == "pr-task-link"]
    assert len(hooks) == 1
    assert hooks[0]["stages"] == ["pre-push"]
    assert hooks[0]["entry"] == "python3 scripts/pr_task_link.py check-push"
    assert hooks[0]["always_run"] is True
    assert hooks[0]["pass_filenames"] is False


def test_given_a_hyphenated_task_prefix_when_branch_and_link_run_then_the_task_resolves(tmp_path: Path) -> None:
    live_prefix = pr_task_link._prefix_from_yaml(REPO_ROOT)
    assert live_prefix is not None
    assert "-" in live_prefix

    live_store = FakeStore(tmp_path, prefix=live_prefix)
    issue_id = f"{live_prefix}-aaa111"
    live_store.issues = [task(issue_id, status="in_progress")]

    done = live_store.push(f"wt/dev-box-1/{live_prefix.lower()}-aaa111-fix")
    assert done.returncode == 0, done.stderr
    assert f"tied to open task {issue_id}" in done.stderr
    assert len(live_store.bd_calls()) == 1

    linked = live_store.run(
        "link",
        "--pr",
        "1234",
        "--task",
        issue_id,
        "--repo",
        "example/ai-cli-utils",
    )
    assert linked.returncode == 0, linked.stderr
    assert "now carries pr:ai-cli-utils#1234 (read back)" in linked.stdout
    assert live_store.issues[0]["labels"] == ["pr:ai-cli-utils#1234"]


def test_given_a_new_wt_branch_without_an_open_task_when_pushed_then_it_is_blocked(
    store: FakeStore,
) -> None:
    store.issues = [task("MY-CLI-aaa111", status="closed")]
    done = store.push("wt/dev-box-1/my-cli-aaa111-fix")
    assert done.returncode == 1
    assert "refused: new branch wt/dev-box-1/my-cli-aaa111-fix" in done.stderr
    assert "bd search" in done.stderr and "bd-new" in done.stderr


def test_given_a_new_wt_branch_naming_an_open_task_when_pushed_then_it_passes_on_one_read(store: FakeStore) -> None:
    store.issues = [task("MY-CLI-aaa111", status="in_progress")]
    done = store.push("wt/dev-box-1/my-cli-aaa111-fix")
    assert done.returncode == 0, done.stderr
    assert "tied to open task MY-CLI-aaa111" in done.stderr
    assert len(store.bd_calls()) == 1


def test_given_a_branch_naming_several_open_tasks_when_pushed_then_it_is_refused(store: FakeStore) -> None:
    store.issues = [
        task("MY-CLI-aaa111", status="open"),
        task("MY-CLI-bbb222", status="in_progress"),
    ]
    done = store.push("wt/dev-box-1/my-cli-aaa111-and-my-cli-bbb222")
    assert done.returncode == 1
    assert "names 2 open tasks" in done.stderr


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example/ai-cli-utils.git",
        "git@github.com:example/ai-cli-utils.git",
        "gh-example-ai-cli-utils:example/ai-cli-utils.git",
        "ssh://gh-alias/example/ai-cli-utils",
    ],
)
def test_given_https_scp_or_ssh_alias_remotes_when_pushed_then_each_is_gated(
    store: FakeStore,
    url: str,
) -> None:
    done = store.push("wt/dev-box-1/no-task-here", url=url)
    assert done.returncode == 1, done.stderr
    assert "refused: new branch wt/dev-box-1/no-task-here" in done.stderr


def test_given_a_held_branch_when_pushed_then_it_is_exempt_per_segment_without_a_store_read(
    store: FakeStore,
) -> None:
    exempt = store.push("wt/cloud-host--dev-box-1/held-dev-box-1")
    assert exempt.returncode == 0, exempt.stderr
    assert "is exempt from the task check" in exempt.stderr
    assert store.bd_calls() == []

    spoofed = store.push("wt/a/b--c/held-x")
    assert spoofed.returncode == 1
    assert "exempt" not in spoofed.stderr


def test_given_existing_or_non_wt_branches_or_a_store_error_when_pushed_then_skips_or_fails_closed(
    store: FakeStore,
) -> None:
    assert store.push("wt/dev-box-1/no-task", remote_sha="b" * 40).returncode == 0
    assert store.push("feature/no-task").returncode == 0
    assert store.bd_calls() == []

    store.fail = True
    failed = store.push("wt/dev-box-1/my-cli-aaa111-fix")
    assert failed.returncode == 1
    assert "task store unreadable" in failed.stderr


def test_given_pre_commit_env_mode_when_pushed_then_new_branches_are_gated_and_tracked_ones_skipped(
    store: FakeStore,
) -> None:
    _git(store.repo, "init", "-q", "-b", "main")
    _git(store.repo, "config", "user.email", "test@example.invalid")
    _git(store.repo, "config", "user.name", "Test")
    (store.repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(store.repo, "add", "README.md")
    _git(store.repo, "commit", "-qm", "init")
    sha = _git(store.repo, "rev-parse", "HEAD").stdout.strip()

    blocked = store.run(
        "check-push",
        extra_env={
            "PRE_COMMIT_REMOTE_NAME": "origin",
            "PRE_COMMIT_REMOTE_URL": "gh-alias:example/ai-cli-utils.git",
            "PRE_COMMIT_LOCAL_BRANCH": "refs/heads/wt/dev-box-1/unlinked",
            "PRE_COMMIT_REMOTE_BRANCH": "refs/heads/wt/dev-box-1/unlinked",
            "PRE_COMMIT_TO_REF": sha,
        },
    )
    assert blocked.returncode == 1
    assert "refused: new branch wt/dev-box-1/unlinked" in blocked.stderr

    _git(
        store.repo,
        "update-ref",
        "refs/remotes/origin/wt/dev-box-1/unlinked",
        sha,
    )
    allowed = store.run(
        "check-push",
        extra_env={
            "PRE_COMMIT_REMOTE_NAME": "origin",
            "PRE_COMMIT_REMOTE_URL": "gh-alias:example/ai-cli-utils.git",
            "PRE_COMMIT_LOCAL_BRANCH": "refs/heads/wt/dev-box-1/unlinked",
            "PRE_COMMIT_REMOTE_BRANCH": "refs/heads/wt/dev-box-1/unlinked",
            "PRE_COMMIT_TO_REF": sha,
        },
    )
    assert allowed.returncode == 0, allowed.stderr
    assert store.bd_calls() == []


def test_given_a_pr_and_task_when_linked_then_the_label_is_added_once_and_read_back(store: FakeStore) -> None:
    store.issues = [task("MY-CLI-aaa111", labels=("id:MY-CLI-fix-aaa111",))]
    args = (
        "link",
        "--pr",
        "42",
        "--task",
        "MY-CLI-aaa111",
        "--repo",
        "example/ai-cli-utils",
    )
    first = store.run(*args)
    assert first.returncode == 0, first.stderr
    assert "now carries pr:ai-cli-utils#42 (read back)" in first.stdout
    assert store.issues[0]["labels"] == ["id:MY-CLI-fix-aaa111", "pr:ai-cli-utils#42"]

    second = store.run(*args)
    assert second.returncode == 0, second.stderr
    assert "already carries pr:ai-cli-utils#42" in second.stdout
    assert not any(call[:2] == ["label", "add"] for call in store.bd_calls())
