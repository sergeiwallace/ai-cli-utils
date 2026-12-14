"""Publish a durable registry snapshot with Git plumbing and no checkout changes."""

import json
import logging
import re
import subprocess
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import portalocker

from . import session_reconcile
from . import session_registry as registry
from . import session_run_state as state
from .git_repair import _git_env

LOGGER = logging.getLogger(__name__)
HOST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


@dataclass(frozen=True)
class PublishResult:
    published: bool
    reason: str


def render(doc: dict, host: str) -> str:
    """Render TOML using JSON-compatible quoted strings, including quoted table keys."""

    def quote(value):
        return json.dumps(value, ensure_ascii=False)

    lines = [
        f"host = {quote(host)}",
        f"boot_id = {quote(registry.current_boot_id() or '')}",
        f"published_at = {quote(registry._now())}",
    ]
    for record in sorted(doc["sessions"], key=lambda r: r["name"]):
        if record.get("kind") != "local" or record.get("probe"):
            continue
        fields = {
            "launch": record.get("boot_recipe", {}).get("argv", record.get("relaunch_argv", [])),
            "cwd": record.get("cwd") or "",
            "run_state": state.run_state(record),
            "cause": state.cause(record) if state.run_state(record) == "exited" else "",
            "changed_at": record.get("changed_at") or record.get("launched_at") or "",
            "relaunch": record.get("relaunch", "auto"),
        }
        if record.get("family"):
            fields["family"] = record["family"]
        intent = state.full_exit(record)
        if intent.get("phase") == "exited":
            fields.update(
                generation=record["generation"],
                exit_receipt_id=intent["receipt_id"],
                exit_verified_at=intent["completed_at"],
            )
        lines += ["", f"[sessions.{quote(record['name'])}]"]
        lines += [f"{key} = {quote(value)}" for key, value in fields.items()]
    return "\n".join(lines) + "\n"


class Publisher:
    """One bounded attempt, retrying once only when the remote ref moved."""

    def __init__(self, cfg: dict):
        self.repo = Path(cfg["repo"]).expanduser()
        self.remote = cfg["remote"]
        self.ref = cfg["ref_prefix"] + cfg["host"]
        self.read_ref = "refs/session-state/" + cfg["host"]
        self.host = cfg["host"]
        self.deadline = time.monotonic() + float(cfg["debounce_seconds"]) / 4

    def git(self, *args: str, stdin: str | None = None) -> str:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("publication deadline exceeded")
        result = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
            timeout=remaining,
        )
        if result.returncode:
            # Git stderr can contain credential-bearing URLs. Never forward it to logs.
            raise RuntimeError(f"git {args[0]} failed")
        return result.stdout if args[0] == "ls-tree" else result.stdout.strip()

    def tip(self) -> str:
        listed = self.git("ls-remote", "--", self.remote, self.ref)
        if not listed:
            return ""
        self.git("fetch", "--quiet", "--no-tags", "--", self.remote, f"+{self.ref}:{self.read_ref}")
        return self.git("rev-parse", self.read_ref)

    def tree(self, blobs: dict[str, str]) -> str:
        entries = []
        directories = {}
        for path, oid in blobs.items():
            name, sep, rest = path.partition("/")
            if sep:
                directories.setdefault(name, {})[rest] = oid
            else:
                entries.append(f"100644 blob {oid}\t{name}\0")
        for name, children in directories.items():
            entries.append(f"040000 tree {self.tree(children)}\t{name}\0")
        return self.git("mktree", "-z", stdin="".join(sorted(entries)))

    def push(self, text: str) -> None:
        parent = self.tip()
        for attempt in range(2):
            blobs = {}
            if parent:
                for entry in self.git("ls-tree", "-r", "-z", parent).split("\0"):
                    if entry:
                        meta, path = entry.split("\t", 1)
                        mode, kind, oid = meta.split()
                        if mode != "100644" or kind != "blob":
                            raise ValueError("unexpected publication tree entry")
                        blobs[path] = oid
            blobs[f"sessions/{self.host}.toml"] = self.git("hash-object", "-w", "--stdin", stdin=text)
            tree = self.tree(blobs)
            args = ["commit-tree", tree]
            if parent:
                args += ["-p", parent]
            commit = self.git(*args, "-m", "Update session run state")
            try:
                self.git("push", "--quiet", "--", self.remote, f"{commit}:{self.ref}")
            except RuntimeError:
                moved = self.tip()
                if attempt == 0 and moved != parent:
                    parent = moved
                    continue
                raise
            self.git("update-ref", self.read_ref, commit)
            return


def publish(*, now: bool = False, tick: bool = False) -> PublishResult:
    """Snapshot and acknowledge only the revision pushed.

    Refresh older acknowledgements that lack a host because their snapshots may
    contain probe rows. A failed acknowledgement can cause the next tick to
    republish the same revision.
    """
    del tick  # Explicit entry point for installed timers; the same durable rules apply.
    try:
        session_reconcile.reconcile()
        cfg = state.settings()["publish"]
        if not cfg["repo"]:
            return _result(False, "publishing disabled: no repo configured")
        if not HOST_ID.fullmatch(cfg["host"]):
            return _result(False, "publication requires a valid host")
        if float(cfg["debounce_seconds"]) <= 0:
            return _result(False, "debounce_seconds must be positive")
        path = registry.registry_path().with_name("session-publish.lock")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with portalocker.Lock(path, mode="a", timeout=0):
            state.reconcile_safety()
            doc = registry.load_registry()
            revision = doc.get("dirty_revision", 0)
            moment = time.time()
            skip_reason = ""
            if revision <= doc.get("published_revision", 0):
                skip_reason = "no dirty session state"
            elif not now and moment - doc.get("publish_attempt_at", 0) < float(cfg["debounce_seconds"]):
                skip_reason = "publication debounced"
            publisher = Publisher(cfg)
            if skip_reason and doc.get("published_host") == cfg["host"]:
                tip = publisher.tip()
                if tip and publisher.git("ls-tree", tip, "--", f"sessions/{cfg['host']}.toml"):
                    return _result(False, skip_reason)

            def reserve(current):
                current["publish_attempt_at"] = moment
                return True

            registry._mutate(reserve, dirty=False, timeout=2)
            publisher.push(render(doc, cfg["host"]))

            def acknowledge(current):
                current["published_revision"] = max(current.get("published_revision", 0), revision)
                current["published_host"] = cfg["host"]
                return True

            registry._mutate(acknowledge, dirty=False, timeout=2)
            return _result(True, "session state published")
    except Exception as exc:
        # Only exception types are safe: runner errors can include credentials.
        detail = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        return _result(False, f"session publication failed ({detail})")


#: Bound on the one fetch ``ai sessions list`` makes for other hosts' snapshots.
SNAPSHOT_FETCH_TIMEOUT_SECONDS = 15


@dataclass(frozen=True)
class Snapshots:
    """Each published host's parsed snapshot, and why any could not be read fresh."""

    hosts: dict[str, dict]
    problem: str = ""


def read_snapshots() -> Snapshots:
    """Every host's published snapshot, fetched from the publication remote into ``refs/session-state/``.

    A failed fetch falls back to the refs fetched before, and says so in ``problem``.
    """
    cfg = state.settings()["publish"]
    if not cfg["repo"]:
        return Snapshots({}, "no publication repo is configured ([session_relaunch.publish] repo)")
    repo = Path(cfg["repo"]).expanduser()

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
            timeout=SNAPSHOT_FETCH_TIMEOUT_SECONDS,
        )

    problem = ""
    try:
        # Git stderr can contain credential-bearing URLs, so it is never shown.
        fetched = git(
            "fetch",
            "--quiet",
            "--no-tags",
            "--prune",
            "--",
            cfg["remote"],
            f"+{cfg['ref_prefix']}*:refs/session-state/*",
        )
        if fetched.returncode:
            problem = "fetching published snapshots failed; showing the last fetched ones"
    except subprocess.TimeoutExpired:
        problem = "fetching published snapshots timed out; showing the last fetched ones"
    except OSError as exc:
        return Snapshots({}, f"published snapshots cannot be read ({type(exc).__name__})")
    hosts: dict[str, dict] = {}
    try:
        listed = git("for-each-ref", "--format=%(refname:strip=2)", "refs/session-state/")
        for host in listed.stdout.split() if listed.returncode == 0 else []:
            if not HOST_ID.fullmatch(host):
                continue
            shown = git("show", f"refs/session-state/{host}:sessions/{host}.toml")
            if shown.returncode:
                continue
            try:
                doc = tomllib.loads(shown.stdout)
            except tomllib.TOMLDecodeError:
                continue
            if doc.get("host") == host and isinstance(doc.setdefault("sessions", {}), dict):
                hosts[host] = doc
    except (OSError, subprocess.TimeoutExpired) as exc:
        problem = f"published snapshots cannot be read ({type(exc).__name__})"
    return Snapshots(hosts, problem)


# Outcomes a healthy once-a-minute tick reaches; only a failed or refused attempt warns.
_ROUTINE_REASONS = frozenset(
    {"publishing disabled: no repo configured", "no dirty session state", "publication debounced"}
)


def _result(published: bool, reason: str) -> PublishResult:
    LOGGER.log(logging.INFO if published or reason in _ROUTINE_REASONS else logging.WARNING, reason)
    return PublishResult(published, reason)
