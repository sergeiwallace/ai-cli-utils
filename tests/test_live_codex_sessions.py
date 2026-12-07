"""Exercise the public census with file-backed records and fake host observations."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from ai_cli import codex_session, live_codex_sessions, live_sessions, session_registry

THREAD = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
RECORD = "00000000-0000-4000-8000-000000000003"
NAME = "myproject-1"
SESSION = f"cx-r-{NAME}"
PANE = f"{SESSION}\t%42\t123\t0\n"


@pytest.fixture
def host(tmp_path, monkeypatch):
    def process(executable, *args):
        return Mock(
            spec=psutil.Process,
            **{
                "exe.return_value": executable,
                "cmdline.return_value": [executable, *args],
                "status.return_value": psutil.STATUS_RUNNING,
                "is_running.return_value": True,
            },
        )

    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    bindings = home / codex_session.BINDINGS_DIR
    bindings.mkdir(parents=True)
    binding = bindings / f"{THREAD}.json"
    binding.write_text(json.dumps({"thread_id": THREAD, "pane_id": "%42", "tmux_session": SESSION, "written_at": 1}))
    index = home / codex_session.INDEX_FILE
    index.write_text(json.dumps({"id": THREAD, "thread_name": NAME}) + "\n", encoding="utf-8")
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"schema": 2, "sessions": [{"id": RECORD, "name": SESSION, "kind": "local"}]}))
    monkeypatch.setattr(session_registry, "registry_path", lambda: registry)
    tmux = Mock(return_value=subprocess.CompletedProcess([], 0, PANE, ""))
    monkeypatch.setattr(codex_session, "_tmux", tmux)
    root = process("/bin/sh")
    tui = process("/bin/codex-aarch64-apple-darwin", "-c", "key=value", "resume", THREAD)
    service = process("/bin/codex", "-c", "key=value", "app-server", "--listen", "unix://example")
    root.children.return_value = [tui, service]
    processes = Mock(return_value=root)
    monkeypatch.setattr(live_sessions.psutil, "Process", processes)
    return binding, index, registry, tmux, root, tui, processes


def test_given_a_bound_live_codex_when_reading_the_census_then_returns_one_joined_row(host):
    _, _, _, tmux, _, _, processes = host

    assert live_codex_sessions() == [{"thread_id": THREAD, "registry_record_id": RECORD}]
    tmux.assert_called_once_with("list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{pane_pid}\t#{pane_dead}")
    processes.assert_called_once_with(123)


@pytest.mark.parametrize(
    "pane_output",
    [
        "",
        PANE.replace("\t0\n", "\t1\n"),
        PANE.replace("%42", "%43"),
        PANE.replace(SESSION, "cx-myproject-2"),
        PANE + PANE.replace("%42", "%43"),
        PANE + PANE.replace(SESSION, "cx-myproject-2"),
    ],
    ids=["missing", "dead", "wrong-pane", "wrong-session", "two-panes", "linked-pane"],
)
def test_given_an_unverified_pane_when_reading_the_census_then_omits_the_session(host, pane_output):
    _, _, _, tmux, _, _, processes = host
    tmux.return_value.stdout = pane_output

    assert live_codex_sessions() == []
    processes.assert_not_called()


@pytest.mark.parametrize("ambiguous", [False, True], ids=["no-tui", "two-tuis"])
def test_given_no_unique_codex_tui_when_reading_the_census_then_omits_the_session(host, ambiguous):
    _, _, _, _, root, tui, _ = host
    if ambiguous:
        root.children.return_value.append(tui)
    else:
        tui.status.return_value = psutil.STATUS_ZOMBIE

    assert live_codex_sessions() == []


def test_given_a_name_collision_when_reading_the_census_then_omits_the_session(host):
    _, index, _, _, _, _, _ = host
    with index.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"id": OTHER, "thread_name": NAME}) + "\n")

    assert live_codex_sessions() == []


def test_given_a_former_name_collision_when_reading_the_census_then_uses_current_names(host):
    _, index, _, _, _, _, _ = host
    with index.open("a", encoding="utf-8") as stream:
        for title in (NAME, "myproject-2", ""):
            stream.write(json.dumps({"id": OTHER, "thread_name": title}) + "\n")

    assert live_codex_sessions() == [{"thread_id": THREAD, "registry_record_id": RECORD}]


def test_given_a_mismatched_binding_thread_when_reading_the_census_then_omits_the_session(host):
    binding, _, _, _, _, _, _ = host
    binding.write_text(binding.read_text(encoding="utf-8").replace(THREAD, OTHER), encoding="utf-8")

    assert live_codex_sessions() == []


@pytest.mark.parametrize("source", ["binding", "index", "registry", "tmux", "process"])
def test_given_an_unreadable_source_when_reading_the_census_then_returns_none(host, source, monkeypatch):
    binding, index, registry, tmux, _, _, processes = host
    paths = {"binding": binding, "index": index, "registry": registry}
    if source in paths:
        original = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == paths[source]:
                raise PermissionError
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
    elif source == "tmux":
        tmux.return_value = subprocess.CompletedProcess([], 1, "", "permission denied")
    else:
        processes.side_effect = psutil.AccessDenied

    assert live_codex_sessions() is None


def test_given_a_codex_home_with_no_pane_bindings_when_reading_the_census_then_returns_an_empty_list(host):
    binding, index, _, tmux, _, _, _ = host
    binding.unlink()
    binding.parent.rmdir()
    index.unlink()

    assert live_codex_sessions() == []
    tmux.assert_not_called()
