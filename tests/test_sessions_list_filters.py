"""`ai sessions list` filters rows by flags and an SQL-style expression, shows a CLIENT column, takes its
columns and sort order from config or options, and splits a too-wide table into pandas-style column blocks.

Acceptance criteria: docs/designs/sessions-list-filters-and-columns.md.
"""

import re
from itertools import pairwise

import pytest
from click.testing import CliRunner
from test_session_registry import state_home as state_home
from test_sessions_list_table import LOCAL, _record, _run
from test_sessions_list_table import host as host
from test_sessions_list_table import published as published

from ai_cli.canonical_worktrees import register_canonical_worktree
from ai_cli.main import _cli_group
from ai_cli.session_commands import list_sessions

CLAUDE_RUNNING, CLAUDE_EXITED = "c-myproject-1", "c-myproject-4"
CODEX_RUNNING, CODEX_EXITED = "cx-myproject-2", "cx-myproject-1"
AGY_RUNNING, PI_UNKNOWN = "g-myproject-1", "p-myproject-1"
EVERY = {CLAUDE_RUNNING, CLAUDE_EXITED, CODEX_RUNNING, CODEX_EXITED, AGY_RUNNING, PI_UNKNOWN}
TITLE = re.compile(r"^(ACTIVE|INACTIVE|(?:ACTIVITY|HOST|CLIENT|REPO|STATUS|RELAUNCH): )")


@pytest.fixture
def mixed(host):
    """This host runs one session of each client, with exited and unknown rows beside them."""
    cfg, write = host
    write(*_mixed_records())
    cfg["sessions_list"] = {"scope": "host"}
    return cfg


def _mixed_records():
    return [
        _record(CLAUDE_RUNNING, "running", changed="2026-01-02T00:00:00Z"),
        _record(CLAUDE_EXITED, "exited", changed="2026-01-05T00:00:00Z"),
        _record(CODEX_RUNNING, "running", changed="2026-01-03T00:00:00Z"),
        _record(CODEX_EXITED, "exited", changed="2026-01-01T00:00:00Z"),
        _record(AGY_RUNNING, "running", changed="2026-01-04T00:00:00Z"),
        _record(PI_UNKNOWN, "unknown", changed="2026-01-06T00:00:00Z"),
    ]


def _table(text):
    """The header line and each body row as ``{header: cell}``, cut at the header's column starts."""
    lines = text.splitlines()
    at = next(i for i, line in enumerate(lines) if "SESSION" in line.split())
    header = lines[at]
    names = header.split()
    starts = [header.index(name) for name in names]
    bounds = list(zip(starts, [*starts[1:], None], strict=True))
    body = []
    for line in lines[at + 2 :]:
        if line.startswith("["):
            break
        if line.strip() and not TITLE.match(line):
            body.append({name: line[a:b].strip() for name, (a, b) in zip(names, bounds, strict=True)})
    return header, body


def _titles(text):
    return [line.strip() for line in text.splitlines() if TITLE.match(line)]


def _headers(text):
    """Each block's header line: the line above a rule."""
    lines = text.splitlines()
    return [line for line, below in pairwise(lines) if below.startswith("─")]


def _names(*args):
    """The listed session names; an empty result is the no-match line alone, with no header."""
    out = _run("sessions", "list", *args)
    if not _headers(out):
        assert "no sessions match the filters" in out, out
        return set()
    return {row["SESSION"] for row in _table(out)[1]}


def _refused(*args):
    result = CliRunner().invoke(_cli_group, ["sessions", "list", *args])
    assert result.exit_code == 2, result.output
    return result.output


def test_given_active_and_inactive_rows_on_two_hosts_when_listed_without_options_then_every_row_prints(published):
    published["sessions_list"] = {"group_host": "host-b"}

    out = _run("sessions", "list")
    rows = {row["SESSION"]: row for row in _table(out)[1]}

    assert {"c-myproject-1", "c-myproject-3", "c-myproject-2", "c-myproject-4"} <= set(rows)
    assert rows["c-webapp-1"]["STATUS"] == "running"
    assert rows["c-webapp-2"]["STATUS"] == "exited"


def test_given_a_canonical_session_with_no_runtime_row_when_listed_without_options_then_it_shows_as_stopped(
    mixed, tmp_path
):
    register_canonical_worktree(tmp_path / "worktree", engine="c", session_name="c-myproject-5")

    rows = {row["SESSION"]: row for row in _table(_run("sessions", "list"))[1]}

    assert rows["c-myproject-5"]["STATUS"] == "stopped"
    assert rows["c-myproject-5"]["CLIENT"] == "Claude Code"
    assert set(rows) >= EVERY


@pytest.mark.parametrize("value", [False, True])
def test_given_the_retired_show_all_key_in_config_when_listed_then_every_row_prints_with_one_warning(mixed, value):
    mixed["sessions_list"]["show_all"] = value

    result = CliRunner().invoke(_cli_group, ["sessions", "list"], terminal_width=200)

    assert result.exit_code == 0, result.output
    assert {row["SESSION"] for row in _table(result.stdout)[1]} == EVERY
    assert result.stderr.count("show_all is retired and ignored") == 1
    assert "filter = \"status = 'active'\"" in result.stderr


def test_given_the_replacement_filter_for_show_all_when_listed_then_active_rows_print_until_all_is_given(mixed):
    mixed["sessions_list"]["filter"] = "status = active"

    assert _names() == {CLAUDE_RUNNING, CODEX_RUNNING, AGY_RUNNING}
    assert _names("-a") == EVERY


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["-t", "active"], {CLAUDE_RUNNING, CODEX_RUNNING, AGY_RUNNING}),
        (["--status", "inactive"], {CLAUDE_EXITED, CODEX_EXITED, PI_UNKNOWN}),
        (["-t", "exited"], {CLAUDE_EXITED, CODEX_EXITED}),
        (["-t", "exited", "-t", "unknown"], {CLAUDE_EXITED, CODEX_EXITED, PI_UNKNOWN}),
        (["-t", "Exited,unknown"], {CLAUDE_EXITED, CODEX_EXITED, PI_UNKNOWN}),
    ],
)
def test_given_mixed_states_when_a_status_filter_is_given_then_only_those_states_print(mixed, args, expected):
    assert _names(*args) == expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["-c", "codex"], {CODEX_RUNNING, CODEX_EXITED}),
        (["--client", "agy"], {AGY_RUNNING}),
        (["-c", "cc"], {CLAUDE_RUNNING, CLAUDE_EXITED}),
        (["-c", "Claude Code"], {CLAUDE_RUNNING, CLAUDE_EXITED}),
        (["-c", "pi"], {PI_UNKNOWN}),
        (["-c", "codex,agy"], {CODEX_RUNNING, CODEX_EXITED, AGY_RUNNING}),
        (["-c", "cx", "-c", "antigravity"], {CODEX_RUNNING, CODEX_EXITED, AGY_RUNNING}),
    ],
)
def test_given_sessions_of_each_client_when_a_client_filter_is_given_then_only_those_clients_print(
    mixed, args, expected
):
    assert _names(*args) == expected


def test_given_two_hosts_when_a_host_filter_is_given_then_only_matching_hosts_print(published):
    published["sessions_list"] = {"group_host": "host-b"}

    assert _names("-H", "host-b") == {"c-webapp-1", "c-webapp-2"}
    assert _names("--host", "HOST-B") == {"c-webapp-1", "c-webapp-2"}
    assert _names("-H", "host-*") >= {"c-webapp-1", "c-myproject-1"}
    assert _names("-H", "host-z") == set()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["-n", "cx-*"], {CODEX_RUNNING, CODEX_EXITED}),
        (["--name", CLAUDE_RUNNING], {CLAUDE_RUNNING}),
        (["-n", "g-*", "-n", "p-*"], {AGY_RUNNING, PI_UNKNOWN}),
    ],
)
def test_given_named_sessions_when_a_name_filter_is_given_then_only_matching_names_print(mixed, args, expected):
    assert _names(*args) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("client = 'codex'", {CODEX_RUNNING, CODEX_EXITED}),
        ('CLIENT == "Antigravity"', {AGY_RUNNING}),
        ("status = 'active'", {CLAUDE_RUNNING, CODEX_RUNNING, AGY_RUNNING}),
        ("status != 'active'", {CLAUDE_EXITED, CODEX_EXITED, PI_UNKNOWN}),
        ("status <> 'exited' and client = 'cc'", {CLAUDE_RUNNING}),
        ("client IN ('codex', 'agy')", {CODEX_RUNNING, CODEX_EXITED, AGY_RUNNING}),
        ("client NOT IN (codex, agy, pi)", {CLAUDE_RUNNING, CLAUDE_EXITED}),
        ("name LIKE 'cx-%'", {CODEX_RUNNING, CODEX_EXITED}),
        ("session not like '%-myproject-_'", set()),
        ("name LIKE 'P-MYPROJECT-_'", {PI_UNKNOWN}),
        ("status LIKE 'active'", {CLAUDE_RUNNING, CODEX_RUNNING, AGY_RUNNING}),
        ("status NOT LIKE 'active'", {CLAUDE_EXITED, CODEX_EXITED, PI_UNKNOWN}),
        ("status LIKE 'inact%'", {CLAUDE_EXITED, CODEX_EXITED, PI_UNKNOWN}),
        ("client LIKE 'cx'", {CODEX_RUNNING, CODEX_EXITED}),
        ("client LIKE 'agy'", {AGY_RUNNING}),
        ("client LIKE 'co%'", {CODEX_RUNNING, CODEX_EXITED}),
        ("client LIKE 'claude%'", {CLAUDE_RUNNING, CLAUDE_EXITED}),
        ("name LIKE 'p-myproject-!1' escape '!'", {PI_UNKNOWN}),
        ("changed >= '2026-01-04'", {CLAUDE_EXITED, AGY_RUNNING, PI_UNKNOWN}),
        ("changed < 2026-01-02", {CODEX_EXITED}),
        ("client = 'pi' OR status = 'exited' AND client = 'codex'", {PI_UNKNOWN, CODEX_EXITED}),
        ("(client = 'pi' OR status = 'exited') AND client = 'codex'", {CODEX_EXITED}),
        ("NOT (status = 'inactive' OR client = 'claude')", {CODEX_RUNNING, AGY_RUNNING}),
        (
            "host = 'host-a' and relaunch = 'auto' and cause = ''",
            {CLAUDE_RUNNING, CODEX_RUNNING, AGY_RUNNING, PI_UNKNOWN},
        ),
    ],
)
def test_given_mixed_rows_when_an_sql_filter_is_given_then_only_matching_rows_print(mixed, expression, expected):
    assert _names("-F", expression) == expected
    assert _names("--sql-filter", expression) == expected


UNDERSCORE, UNDERSCORE_MISS = "c-my_app-1", "c-myxapp-1"
PERCENT, PERCENT_MISS, PERCENT_EMPTY = "c-50%off-1", "c-50xoff-1", "c-50off-1"


@pytest.fixture
def wildcards(host):
    """Beside the mixed rows, names holding a literal ``_`` or ``%`` and names one wildcard away from them."""
    cfg, write = host
    rows = [UNDERSCORE, UNDERSCORE_MISS, PERCENT, PERCENT_MISS, PERCENT_EMPTY]
    write(*_mixed_records(), *(_record(name, "running") for name in rows))
    cfg["sessions_list"] = {"scope": "host"}
    return cfg


@pytest.mark.parametrize(
    ("escaped", "unescaped", "exact", "wider"),
    [
        ("name LIKE '%#_%' ESCAPE '#'", "name LIKE 'c-my_app-%'", {UNDERSCORE}, {UNDERSCORE, UNDERSCORE_MISS}),
        ("name LIKE 'c-my!_app-%' escape '!'", "name LIKE 'c-my_app-%'", {UNDERSCORE}, {UNDERSCORE, UNDERSCORE_MISS}),
        (
            "name LIKE '%#%%' ESCAPE '#'",
            "name LIKE 'c-50%off-%'",
            {PERCENT},
            {PERCENT, PERCENT_MISS, PERCENT_EMPTY},
        ),
        (
            "name LIKE 'c-50!%off-_' ESCAPE '!'",
            "name LIKE 'c-50%off-_'",
            {PERCENT},
            {PERCENT, PERCENT_MISS, PERCENT_EMPTY},
        ),
    ],
)
def test_given_names_with_literal_wildcards_when_like_escapes_them_then_only_those_names_match(
    wildcards, escaped, unescaped, exact, wider
):
    assert _names("-F", escaped) == exact
    assert _names("-F", unescaped) == wider
    assert wider > exact


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["-t", "active", "-c", "codex,agy"], {CODEX_RUNNING, AGY_RUNNING}),
        (["-c", "claude", "-n", "*-4"], {CLAUDE_EXITED}),
        (["-F", "client = 'codex'", "-t", "inactive"], {CODEX_EXITED}),
        (["-F", "status = 'active'", "-c", "pi"], set()),
    ],
)
def test_given_filters_on_different_fields_when_combined_then_a_row_must_match_every_one(mixed, args, expected):
    assert _names(*args) == expected


@pytest.mark.parametrize(
    ("args", "named"),
    [
        (["-F", "client = "], "-F/--sql-filter: expected a value at position 10"),
        (["-F", "client = 'codex"], "unterminated string"),
        (["-F", "colour = 'red'"], "unknown field 'colour'"),
        (["-F", "status = 'sleeping'"], "unknown status 'sleeping'"),
        (["-F", "client IN ('codex', 'emacs')"], "unknown client 'emacs'"),
        (["-F", "status > 'running'"], "status supports =, !=, IN and LIKE"),
        (["-F", "(client = 'codex'"], "expected ')'"),
        (["-F", "client = 'codex' extra"], "unexpected 'extra' at position 18"),
        (["-F", "client ; drop"], "unexpected character ';' at position 8"),
        (["-F", "status LIKE 'sleeping'"], "unknown status 'sleeping'"),
        (["-F", "client LIKE 'emacs'"], "unknown client 'emacs'"),
        (["-F", "name LIKE 'x!' ESCAPE '!'"], "ends with its ESCAPE character"),
        (["-F", "name LIKE 'x' ESCAPE 'ab'"], "ESCAPE takes one character"),
        (["-t", "sleeping"], "-t/--status: unknown status 'sleeping'"),
        (["-c", "emacs"], "-c/--client: unknown client 'emacs'"),
    ],
)
def test_given_an_invalid_filter_when_listed_then_it_is_refused_naming_the_problem(mixed, args, named):
    assert named in _refused(*args)


def test_given_a_filter_in_config_when_listed_then_it_applies_until_an_option_replaces_or_drops_it(mixed):
    mixed["sessions_list"]["filter"] = "client = 'codex'"

    assert _names() == {CODEX_RUNNING, CODEX_EXITED}
    assert _names("-F", "client = 'pi'") == {PI_UNKNOWN}
    assert _names("-F", "") == EVERY
    assert _names("-a") == EVERY
    assert _names("-a", "-t", "running") == {CLAUDE_RUNNING, CODEX_RUNNING, AGY_RUNNING}

    mixed["sessions_list"]["filter"] = "client = 'emacs'"
    assert "[sessions_list] filter" in _refused()


def test_given_a_filter_that_matches_nothing_when_listed_then_it_says_so(mixed):
    mixed["sessions_list"]["filter"] = "client = 'pi' and status = 'running'"

    out = _run("sessions", "list")

    assert "no sessions match the filters; -a/--all drops the [sessions_list] filter" in out
    assert "no sessions match the filters" in _run("sessions", "list", "-a", "-H", "host-z")


def test_given_sessions_of_each_client_when_listed_then_a_client_column_names_each_client(mixed):
    header, body = _table(_run("sessions", "list", "-g", "none"))
    clients = {row["SESSION"]: row["CLIENT"] for row in body}

    assert header.split()[:4] == ["HOST", "CLIENT", "REPO", "SESSION"]
    assert clients[CLAUDE_RUNNING] == "Claude Code"
    assert clients[CODEX_RUNNING] == "Codex"
    assert clients[AGY_RUNNING] == "Antigravity"
    assert clients[PI_UNKNOWN] == "Pi"


def test_given_columns_in_config_when_listed_then_they_print_in_that_order_until_an_option_replaces_them(mixed):
    mixed["sessions_list"].update(columns=["status", "name"], group_by="none")

    assert _table(_run("sessions", "list"))[0].split() == ["STATUS", "SESSION"]
    assert "CLIENT" not in _run("sessions", "list")
    header, body = _table(_run("sessions", "list", "-C", "session,client,changed"))
    assert header.split() == ["SESSION", "CLIENT", "CHANGED"]
    assert {row["SESSION"] for row in body} == EVERY


def test_given_columns_that_reorder_the_grouping_column_when_listed_then_the_set_and_order_are_exact(mixed):
    out = _run("sessions", "list", "-C", "name,status,host")
    header, body = _table(out)

    assert header.split() == ["SESSION", "STATUS", "HOST"]
    assert [row["HOST"] for row in body] == [LOCAL, "", "", LOCAL, "", ""]
    assert _titles(out) == ["ACTIVE", "INACTIVE"]


def test_given_columns_without_the_grouping_column_when_listed_then_no_column_is_added_and_groups_get_titles(mixed):
    out = _run("sessions", "list", "-C", "name,status")
    header, body = _table(out)

    assert header.split() == ["SESSION", "STATUS"]
    assert _titles(out) == [f"ACTIVITY: active · HOST: {LOCAL}", f"ACTIVITY: inactive · HOST: {LOCAL}"]
    assert {row["SESSION"] for row in body} == EVERY

    out = _run("sessions", "list", "--columns", "name", "-g", "client")
    assert _table(out)[0].split() == ["SESSION"]
    assert _titles(out) == ["CLIENT: Antigravity", "CLIENT: Claude Code", "CLIENT: Codex", "CLIENT: Pi"]


@pytest.mark.parametrize(
    ("table", "args", "named"),
    [
        ({"columns": ["name", "colour"]}, [], "columns"),
        ({"columns": []}, [], "columns"),
        ({"columns": "name"}, [], "columns"),
        ({"filter": 3}, [], "filter must be a string"),
        ({}, ["-C", "name,colour"], "-C/--columns"),
        ({}, ["-s", "name:sideways"], "-s/--sort-by"),
        ({"sort_by": ["changed:up"]}, [], "sort_by"),
    ],
)
def test_given_an_invalid_column_or_sort_setting_when_listed_then_it_is_refused(mixed, table, args, named):
    mixed["sessions_list"].update(table)

    assert named in _refused(*args)


def test_given_sort_directions_when_listed_then_each_key_sorts_its_way_and_the_option_wins(mixed):
    mixed["sessions_list"].update(group_by="none", sort_by=["client", "name:desc"])

    def order(*args):
        return [row["SESSION"] for row in _table(_run("sessions", "list", *args))[1]]

    assert order() == [AGY_RUNNING, CLAUDE_EXITED, CLAUDE_RUNNING, CODEX_RUNNING, CODEX_EXITED, PI_UNKNOWN]
    assert order("-s", "changed:asc") == [
        CODEX_EXITED,
        CLAUDE_RUNNING,
        CODEX_RUNNING,
        AGY_RUNNING,
        CLAUDE_EXITED,
        PI_UNKNOWN,
    ]
    assert order("-s", "changed")[0] == PI_UNKNOWN
    assert order("-s", "status:desc,name")[:3] == [PI_UNKNOWN, CLAUDE_EXITED, CODEX_EXITED]
    assert order("-s", "cause,name") == [
        CLAUDE_RUNNING,
        CODEX_RUNNING,
        AGY_RUNNING,
        PI_UNKNOWN,
        CLAUDE_EXITED,
        CODEX_EXITED,
    ]


def test_given_group_by_client_when_listed_then_each_client_is_one_group_named_once(mixed):
    header, body = _table(_run("sessions", "list", "-g", "client"))

    assert header.split()[:4] == ["HOST", "CLIENT", "REPO", "SESSION"]
    assert [row["CLIENT"] for row in body if row["CLIENT"]] == ["Antigravity", "Claude Code", "Codex", "Pi"]
    assert all(row["HOST"] == LOCAL for row in body)


@pytest.fixture
def terminal(monkeypatch):
    """Output on a terminal COLUMNS wide."""
    monkeypatch.setattr("ai_cli.output._is_tty", lambda _stream: True)

    def width(columns):
        monkeypatch.setenv("COLUMNS", str(columns))

    return width


def test_given_a_terminal_narrower_than_the_table_when_listed_then_columns_wrap_into_blocks_like_pandas(
    mixed, terminal
):
    terminal(60)
    out = _run("sessions", "list", "-g", "none")
    headers = [line for line in out.splitlines() if "SESSION" in line]

    assert all(len(line) <= 60 for line in out.splitlines())
    assert len(headers) >= 2
    assert headers[0].split()[:4] == ["HOST", "CLIENT", "REPO", "SESSION"]
    assert all(line.split()[0] == "SESSION" for line in headers[1:])
    assert all(line.endswith(" \\") for line in headers[:-1])
    assert not headers[-1].endswith("\\")
    shown = " ".join(headers)
    for column in ("STATUS", "CAUSE", "CHANGED", "RELAUNCH"):
        assert shown.count(column) == 1
    for block_start in (out.index(header) for header in headers):
        block = out[block_start:].split("\n\n")[0]
        assert all(name in block for name in EVERY)


def _blocks(text):
    """Each column block's text, from its header line to the line before the next block's header."""
    lines = text.splitlines()
    starts = [i for i, (_, below) in enumerate(pairwise(lines)) if below.startswith("─")]
    return ["\n".join(lines[a:b]) for a, b in zip(starts, [*starts[1:], len(lines)], strict=True)]


def test_given_session_last_in_the_columns_when_the_terminal_is_30_wide_then_every_block_starts_with_session(
    mixed, terminal
):
    terminal(30)
    out = _run("sessions", "list", "-g", "none", "-C", "host,client,status,cause,changed,relaunch,session")
    headers = _headers(out)

    assert len(headers) >= 3
    assert all(header.split()[0] == "SESSION" for header in headers)
    assert all(len(line) <= 30 for line in out.splitlines())
    assert all(header.endswith(" \\") for header in headers[:-1])
    shown = " ".join(headers)
    for column in ("HOST", "CLIENT", "STATUS", "CAUSE", "CHANGED", "RELAUNCH"):
        assert shown.split().count(column) == 1
    for block in _blocks(out):
        assert all(name in block for name in EVERY)


def test_given_no_session_column_when_the_terminal_is_narrow_then_the_first_column_starts_every_block(mixed, terminal):
    terminal(30)
    out = _run("sessions", "list", "-g", "none", "-C", "host,client,status,cause,changed,relaunch")
    headers = _headers(out)

    assert len(headers) >= 3
    assert all(header.split()[0] == "HOST" for header in headers)
    assert all(len(line) <= 30 for line in out.splitlines())


def test_given_a_terminal_wide_enough_when_listed_then_the_table_is_one_block(mixed, terminal):
    terminal(200)
    out = _run("sessions", "list")

    assert len([line for line in out.splitlines() if "SESSION" in line]) == 1
    assert "\\" not in out


def test_given_a_pipe_when_listed_with_a_narrow_columns_value_then_the_table_stays_one_block(mixed, monkeypatch):
    monkeypatch.setenv("COLUMNS", "60")
    out = _run("sessions", "list")

    assert len([line for line in out.splitlines() if "SESSION" in line]) == 1
    assert any(len(line) > 60 for line in out.splitlines())


def test_given_the_list_command_when_its_options_are_read_then_each_has_a_short_and_a_long_form():
    import click

    for param in list_sessions.params:
        if isinstance(param, click.Option):
            shorts = [opt for opt in param.opts if len(opt) == 2 and not opt.startswith("--")]
            longs = [opt for opt in param.opts if opt.startswith("--")]
            assert shorts and longs, f"{param.name} needs a short and a long form, has {param.opts}"


@pytest.mark.parametrize(
    "args", [["-t", "active"], ["-c", "codex"], ["-H", LOCAL], ["-n", "c-*"], ["-F", ""], ["-C", "name"]]
)
def test_given_json_output_when_a_filter_or_column_option_is_given_then_it_is_refused(mixed, args):
    assert "-j/--json" in _refused("-j", *args)
