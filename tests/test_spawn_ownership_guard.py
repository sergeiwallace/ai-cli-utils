"""Every process a test starts is in a process group the test can reap.

A test owns every process it starts. ``finally:`` does not run when the run is
killed, times out, or an xdist worker dies, and killing only the direct child
orphans whatever it started. So a test spawns through
``process_ownership.spawn_owned``, or passes the group arguments itself, and
reaps the whole group.

A few tests cannot. Their subject is the process group, the controlling
terminal, or a payload that calls ``os.setsid()`` itself. Each one is listed in
``KEPT`` with its reason. A new spawn outside the helper fails here, and so does
a listed one that has since been converted, so the list only ever shrinks.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent

_GROUP_KEYWORDS = frozenset({"start_new_session", "process_group", "creationflags", "preexec_fn"})

_PTY = "drives a pseudo-terminal; a new session would change the child's controlling terminal, which is the subject"

KEPT: dict[str, tuple[int, str]] = {
    "test_cc_session_stopped.py": (1, "the payload calls os.setsid() itself and reports every pid for the teardown"),
    "test_host_env.py": (2, "the subject is how the login-shell probe's group behaves when its caller is killed"),
    "test_line_discipline.py": (1, _PTY),
    "test_name_prompt.py": (1, _PTY),
    "test_once_handoff.py": (1, _PTY),
    "test_session_terminal_reset.py": (1, _PTY),
    "test_process_guard.py": (2, "never spawns: each call asserts the spawn guard refuses it"),
    "test_process_leak_guard.py": (1, "the inner run's process tree is what the leak guard under test finds and reaps"),
    "test_restart_supervisor_teardown.py": (1, "the survivor scan classifies processes by the runner's own group"),
    "test_tmux_process_cleanup.py": (1, "the survivor scan reads each process's group and session against the runner"),
}


def _is_popen(func: ast.expr) -> bool:
    if isinstance(func, ast.Attribute):
        return func.attr == "Popen" and isinstance(func.value, ast.Name) and func.value.id == "subprocess"
    return isinstance(func, ast.Name) and func.id == "Popen"


def _ungrouped_spawns(path: Path) -> list[int]:
    """Lines of ``Popen`` calls that name no group argument and forward no ``**kwargs``.

    A ``**kwargs`` call is a forwarding helper such as ``spawn_owned`` itself.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_popen(node.func):
            continue
        keywords = {keyword.arg for keyword in node.keywords}
        if None in keywords or keywords & _GROUP_KEYWORDS:
            continue
        lines.append(node.lineno)
    return sorted(lines)


def _census() -> dict[str, list[int]]:
    found = {}
    for path in sorted(TESTS.rglob("*.py")):
        lines = _ungrouped_spawns(path)
        if lines:
            found[path.relative_to(TESTS).as_posix()] = lines
    return found


def test_given_the_test_suite_when_its_spawns_are_scanned_then_each_ungrouped_one_is_a_kept_exception() -> None:
    unlisted = {name: lines for name, lines in _census().items() if len(lines) > KEPT.get(name, (0, ""))[0]}
    assert not unlisted, (
        "Spawn these with process_ownership.spawn_owned and end them with reap, so the test owns "
        f"the whole process group: {unlisted}"
    )


def test_given_a_kept_exception_when_it_has_been_converted_then_the_kept_list_shrinks_with_it() -> None:
    census = _census()
    stale = {
        name: (count, len(census.get(name, [])))
        for name, (count, _) in KEPT.items()
        if len(census.get(name, [])) < count
    }
    assert not stale, f"Lower these KEPT counts (listed, found) to what the scan finds: {stale}"
