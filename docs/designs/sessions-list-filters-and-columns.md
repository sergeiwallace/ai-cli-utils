---
title: "ai sessions list: filters, a CLIENT column, configurable columns and pandas-style overflow"
category: design
tags: [design, sessions, cli, output]
status: active
template_version: "design-1.0.0"
---

<!-- doc:region name="overview" kind="replaceable" -->

# ai sessions list filters, columns and overflow: Design Document

**Status:** ACTIVE

**Created:** 2026-12-14

Platform context: [architecture.md](architecture.md). Builds on the table, grouping and scope
work in [the sessions table plan](../plans/sessions-table-views-and-help-plan.md).

## Table of Contents

- [Founding Ask](#founding-ask)
- [Executive Summary](#executive-summary)
- [Problem Statement](#problem-statement)
- [Design Overview](#design-overview)
  - [Rows shown by default](#rows-shown-by-default)
  - [Flag filters](#flag-filters)
  - [The SQL-style filter](#the-sql-style-filter)
  - [How filters combine](#how-filters-combine)
  - [The CLIENT column](#the-client-column)
  - [Columns and sort order](#columns-and-sort-order)
  - [Narrow terminals](#narrow-terminals)
  - [Configuration](#configuration)
- [Acceptance Criteria](#acceptance-criteria)
- [Integration](#integration)
- [Risks and Mitigations](#risks-and-mitigations)
- [Design Decisions](#design-decisions)
  - [Decision Summary](#decision-summary)
  - [Decision Details](#decision-details)
- [Evidence](#evidence)
- [Approval Log](#approval-log)

<!-- doc:end -->

## Founding Ask

The maintainer's ask, verbatim:

```text
i need ... `ai sessions list` to also show all my active and inactive sessions. and also you can use an additional option with `ai sessions list` to filter and select which ones you want to see, all of them, inactive, active, codex, agy, claude code, or some combination of those. so like a dynamic filter system. whatever makes sense for that. idk if we should support like a sql filter syntax and we can pass it as like `ai sessions list --sql-filter ""` and/or some other syntax. maybe that and some other syntax to filter along multiple dimensions optionally (default is no filter). figure out the design there.

also, can you add a column that groups by ai session client ... just call it `CLIENT` and use whatever values are appropriate, probably just `Claude Code`, `Codex`, `Antigravity`, `Pi` ... an optional column (that is there by default). also, we should be able to set columns that display, the column order, and sort order defaults etc both in machine profile config and like options / args etc when we run `ai sessions list`. i want all this to be configurable via options / args and machine profile config ... if possible, i want it to be formatted like how pandas formats table with column overflow if the terminal window is too narrow.
```

| Ask entry | Where covered |
|-----------|---------------|
| "show all my active and inactive sessions" | D-1, AC-1 |
| "an additional option ... to filter ... all of them, inactive, active, codex, agy, claude code, or some combination" | D-2, D-5, AC-3, AC-4, AC-8 |
| "a sql filter syntax ... `--sql-filter`" and "some other syntax to filter along multiple dimensions" | D-2, D-3, D-4, AC-5 to AC-9 |
| "default is no filter" | D-1, D-6, AC-1, AC-10 |
| "a column ... `CLIENT` ... `Claude Code`, `Codex`, `Antigravity`, `Pi`" and "groups by ai session client" | D-7, AC-11, AC-13 |
| "an optional column (that is there by default)" | D-8, AC-11 |
| "set columns that display, the column order, and sort order defaults ... in machine profile config and ... options" | D-8, D-9, AC-12, AC-13 |
| "formatted like how pandas formats table with column overflow" | D-10, AC-14 |

## Executive Summary

`ai sessions list` now lists every session in scope by default, active and inactive, on this
host and the hosts its scope reaches. Rows can be narrowed two ways that work together:
repeatable flags for the common cases (`-t/--status`, `-c/--client`, `-H/--host`, `-n/--name`)
and one SQL-style expression (`-F/--sql-filter "client = 'codex' AND status = 'active'"`) over the
same named fields. A new `CLIENT` column names the agent client (`Claude Code`, `Codex`,
`Antigravity`, `Pi`), shown by default. The displayed columns, their order and the sort order,
with a direction per key, are set in `[sessions_list]` in `config.toml` and overridden by
`-C/--columns` and `-s/--sort-by`. A table wider than the terminal splits into column blocks
printed one under another, with the `SESSION` column repeated in each block, the way pandas
prints a wide DataFrame.

## Problem Statement

The list showed running sessions only unless `-a/--all` was given, and offered no way to pick
rows by client, host or name. Every session name already carries its client in its prefix
(`c-`, `cx-`, `g-`, `p-`), but no column showed it. The columns and their order were fixed, and
the sort keys had a fixed direction. On a narrow terminal Rich folded each cell into several
lines, which made rows hard to read.

## Design Overview

### Rows shown by default

With no filter the list shows every row in scope: running, relaunched, stale, unknown and exited
registry records, the published rows of other hosts in scope, and the canonical registry's
stopped and remote sessions. The `[sessions_list] show_all` key is retired: a running-only
default is now `filter = "status = 'active'"`. A config that still holds `show_all`, which every
config written from the old template does, is not refused; the key is ignored with one warning
on stderr naming that replacement, so an upgraded host lists every session at once.
`-a/--all` lists every row for one call, ignoring the configured `filter`.

### Flag filters

| Flag | Field | Values |
|------|-------|--------|
| `-t/--status` | `status` | `running`, `relaunched`, `stale`, `unknown`, `exited`, `stopped`, `remote`, and the groups `active` (running or relaunched) and `inactive` (every other status) |
| `-c/--client` | `client` | `claude-code` (also `claude`, `cc`), `codex` (also `cx`), `antigravity` (also `agy`, `g`), `pi` (also `p`); the column text, such as `Claude Code`, also works |
| `-H/--host` | `host` | a host ID, or a glob such as `host-*` |
| `-n/--name` | `name` | a session name, or a glob such as `c-myproject-*` |

Each flag can be repeated and takes comma-separated values. Values of one flag are ORed; different
flags are ANDed. Matching is case-insensitive. An unknown status or client value is refused with
the list of accepted values.

### The SQL-style filter

`-F/--sql-filter EXPR` takes the body of an SQL `WHERE` clause over the fields `host`, `name`
(also `session`), `client`, `status`, `cause`, `changed` and `relaunch`:

```text
expr       := term (OR term)*
term       := factor (AND factor)*
factor     := NOT factor | '(' expr ')' | comparison
comparison := field op value
            | field [NOT] IN '(' value (',' value)* ')'
            | field [NOT] LIKE value [ESCAPE value]
op         := '=' | '==' | '!=' | '<>' | '<' | '<=' | '>' | '>='
value      := 'single quoted' | "double quoted" | bare-word
```

Keywords and field names are case-insensitive. Text comparison is case-insensitive. `LIKE` uses
SQL wildcards, `%` for any run and `_` for one character; `ESCAPE` names one character that makes
the next character literal (`name LIKE 'p!_%' ESCAPE '!'`). For `status`, the values `active` and
`inactive` mean the same groups as in `-t/--status`; for `client`, the aliases of `-c/--client`
work. `LIKE` matches the same way: a pattern without wildcards is the same test as `=`
(`status LIKE 'active'`, `client LIKE 'cx'`), and a pattern with wildcards matches a status row
by its status or its group, and a client row by its column text, key or any alias
(`client LIKE 'co%'`). `status` and `client` accept `=`, `!=`, `IN` and `LIKE` only, since their order is not
alphabetical; the other fields also accept `<`, `<=`, `>`, `>=`, which on `changed` compares ISO
timestamps (`changed >= '2026-01-01'`). A syntax error, an unknown field or an unknown status or
client value is refused as a usage error, before any registry is read, naming the problem and
its position.

The expression is parsed by a small recursive-descent parser in `session_list_filter.py` into a
tree of comparisons, and evaluated against each row in Python. Nothing is passed to `eval`, a
database or a template engine.

Examples:

```bash
ai sessions list -t active -c codex,agy
ai sessions list -F "client IN ('codex', 'agy') AND status = 'inactive'"
ai sessions list -F "name LIKE 'c-myproject-%' OR host = 'host-b'" -t running
```

### How filters combine

Every filter in effect is ANDed: the `-t`, `-c`, `-H` and `-n` flags and the expression. The
expression in effect is `-F/--sql-filter` when given (an empty string means none), otherwise
`[sessions_list] filter`. `-a/--all` drops the configured `filter`, and keeps the flags given on
the same command line.

### The CLIENT column

`CLIENT` shows `Claude Code`, `Codex`, `Antigravity` or `Pi`, taken from the session name's
engine prefix through the same `family_for` lookup the relaunch code uses. A name without a
known prefix shows an empty cell. `-g/--group-by client` groups by it and `client` is a sort key.

### Columns and sort order

The column keys are `host`, `client`, `name`, `status`, `cause`, `changed` and `relaunch`, headed
`HOST`, `CLIENT`, `SESSION`, `STATUS`, `CAUSE`, `CHANGED` and `RELAUNCH`. The default order is that
order, so the session name stays next to the state it describes. `-C/--columns name,status,host`
or `[sessions_list] columns = [...]` sets exactly which columns show and in what order; omitting a
key hides it, and nothing is added or moved. Grouping still orders the rows by group. When the
grouping column is in the list, it names its group on the group's first row, where the list puts
it. When the list leaves it out, each group starts with a title row, such as `HOST: host-a`, in
the first column.

A sort key may carry a direction, `KEY:asc` or `KEY:desc`. Without one, `changed` sorts newest
first and the others ascending: `status` in status order (active first), `host` with this host
first, the rest A to Z.

### Narrow terminals

On a terminal, when the table's natural width exceeds the terminal width, `output.table` packs
the columns into blocks that each fit, in column order, and prints the blocks one under another
with a blank line between them. Every block holds the row's identity, like the index of a pandas
DataFrame: the `SESSION` column, or the first column when `SESSION` is not shown. Each
continuation block starts with it wherever it sits in the requested order; the first block keeps
it in place when it lands there and starts with it otherwise. The header line of every block but
the last ends in ` \`, which is how pandas marks a continued frame. A single column wider than
the terminal gets a block of its own and folds within it. On a pipe the width stays unbounded,
so the table stays one block and each row one line for `grep`. The width comes from
`shutil.get_terminal_size`, which reads `COLUMNS` first, on Windows, macOS and Linux alike.

### Configuration

```toml
[sessions_list]
group_by = "host"
sort_by = ["status", "name"]
scope = "group"
group_host = ""
columns = ["host", "client", "name", "status", "cause", "changed", "relaunch"]
filter = ""
```

Every flag overrides its key for one call. Invalid values are refused naming the key and the
file, as before.

## Acceptance Criteria

- **AC-1.** With no filter options and the built-in defaults, `ai sessions list` prints running,
  unknown and exited rows of this host, the published rows of other hosts in scope, active and
  inactive, and the canonical registry's stopped sessions.
- **AC-2.** A config holding the retired `show_all` key, `false` included, loads: the key is
  ignored with one stderr warning naming `filter = "status = 'active'"`, and every row is
  listed.
- **AC-3.** `-t/--status` keeps rows whose status is one of its values; `active` and `inactive`
  select the two groups; repeating the flag or giving comma-separated values ORs them.
- **AC-4.** `-c/--client` keeps rows of the named clients, accepting the aliases (`agy`, `cc`,
  `cx`) and the column text.
- **AC-5.** `-H/--host` keeps rows whose host matches the value or glob.
- **AC-6.** `-n/--name` keeps rows whose session name matches the value or glob.
- **AC-7.** `-F/--sql-filter` supports `=`, `!=`, `<>`, ordering comparisons, `IN`, `NOT IN`,
  `LIKE`, `NOT LIKE`, `LIKE ... ESCAPE`, `AND`, `OR`, `NOT` and parentheses, case-insensitively,
  with `active`, `inactive` and client aliases understood by `=`, `IN` and `LIKE` alike.
- **AC-8.** Flag filters of different fields and the expression are ANDed; values of one flag
  are ORed. When no row matches, the command prints one line, `no sessions match the filters`,
  with no table header, and adds `-a/--all drops the [sessions_list] filter` when a configured
  filter applied; it exits 0.
- **AC-9.** A malformed expression, an unknown field, an unknown status or client value, or an
  ordering comparison on `status` or `client` is refused as a usage error with a message naming
  it (Click's usage-error status 2 under the test runner; the `ai` entry point exits 1).
- **AC-10.** `[sessions_list] filter` applies when `-F` is absent; `-F` replaces it; `-F ""`
  clears it; `-a/--all` drops it.
- **AC-11.** The table shows a `CLIENT` column by default with `Claude Code`, `Codex`,
  `Antigravity` or `Pi`; leaving `client` out of the columns hides it.
- **AC-12.** `[sessions_list] columns` and `-C/--columns` set exactly the displayed columns and
  their order, the flag winning; a grouping column left out of the list is not added, and each
  group gets a title row instead; an unknown column key is refused.
- **AC-13.** `sort_by` and `-s/--sort-by` accept `client` and `cause` and a `:asc` or `:desc`
  direction per key, the flag winning; `-g/--group-by client` groups by client.
- **AC-14.** On a terminal narrower than the table, the output is column blocks no wider than the
  terminal, every block holding `SESSION` (the first column when `SESSION` is not shown) and each
  continuation block starting with it wherever the order puts it, every header but the last
  ending in ` \`; on a pipe the table is one block.
- **AC-15.** Every new option has a short and a long form.
- **AC-16.** `-j/--json` output is unchanged, and `-j` with a filter or `-C/--columns` is refused
  rather than silently ignoring it.
- **AC-17.** The built-in defaults, the shipped config template and
  `docs/reference/sessions-list-defaults.toml` agree.

## Integration

- `src/ai_cli/session_list_filter.py` (new): the flag predicates, the expression parser and the
  evaluator.
- `src/ai_cli/session_list_view.py`: the `client` field, `columns` and `filter` in
  `[sessions_list]`, the retired `show_all` key, sort directions, filtering in `arrange`, and the
  group titles.
- `src/ai_cli/session_commands.py`: the new options on `ai sessions list`.
- `src/ai_cli/output.py`: `table()` splits a too-wide table into column blocks, repeating a
  named column.
- `src/ai_cli/config.py`, `docs/reference/config.toml`,
  `docs/reference/sessions-list-defaults.toml`: the defaults.
- `README.md`, `docs/tools/ai-cli-usage.md`, `src/ai_cli/cli_help.py` and the generated
  `docs/reference/cli.md`: the user documentation.

`-j/--json` and the name dedupe of the table rows are not changed.

## Risks and Mitigations

| Risk | Mitigation |
|------|------------|
| A config written from the old template carries `show_all = false` | The key is ignored rather than refused, so the config loads and the host lists every session; one warning per call names `filter = "status = 'active'"` for a host that wants the old default |
| The default now reads the canonical registry on every call, which can be slow or fail | The registry read already warns and keeps the live rows when it cannot be read |
| A hand-written parser mis-parses an edge case | The grammar is small, every token has a position, and every error is refused rather than guessed |
| A wide default table splits on an ordinary 80-column terminal | Only a terminal narrower than the table splits; `-C/--columns` or `columns` hides what a user does not need |

## Design Decisions

### Decision Summary

| # | Decision | Options Considered | Recommended (AI) | Chosen | Diverged? | Rationale | Status |
|---|----------|-------------------|------------------|--------|-----------|-----------|--------|
| D-1 | Default rows | (a) every row, `show_all` retired and ignored with a warning, (b) `show_all` kept, default true, (c) `show_all` retired and refused, (d) running only | (a) | (a) | No | The ask says "default is no filter"; (b) leaves upgraded hosts running-only, (c) breaks their configs | `Resolved` |
| D-2 | Filter syntax | (a) flags plus an SQL-style expression, ANDed, (b) expression only, (c) flags only, (d) a `key=value` mini syntax | (a) | (a) | No | Flags cover the common picks; the expression covers OR across fields | `Resolved` |
| D-3 | Expression engine | (a) own recursive-descent parser, (b) SQLite over user text, (c) sqlglot or pyparsing, (d) Jinja2 sandboxed expressions, (e) pandas `query` | (a) | (a) | No | No new dependency and no user text reaches an interpreter | `Resolved` |
| D-4 | Value semantics | (a) case-insensitive, status groups and client aliases, (b) exact SQL semantics | (a) | (a) | No | The values a user types match the column text and the flags | `Resolved` |
| D-5 | Flag semantics | (a) repeatable, comma values ORed, fields ANDed, globs for host and name, (b) one value per flag | (a) | (a) | No | "some combination of those" | `Resolved` |
| D-6 | Config and override | (a) `filter` key replaced by `-F`, flags always ANDed, `-a` drops the defaults, (b) flags and config filters merged | (a) | (a) | No | "Options win" is one rule a user can predict | `Resolved` |
| D-7 | CLIENT values and source | (a) name prefix through `family_for`, (b) a new registry field | (a) | (a) | No | Every row, remote and canonical ones included, already has the prefix | `Resolved` |
| D-8 | Column selection | (a) an exact ordered list, group titles when the grouping column is left out, (b) an ordered list with the grouping column forced first, (c) a separator rule per group, (d) show and hide lists | (a) | (a) | No | The list is honoured as written and every group stays labelled | `Resolved` |
| D-9 | Sort direction | (a) `KEY:asc`/`KEY:desc`, (b) a `-` prefix, (c) one global reverse flag | (a) | (a) | No | Readable, per key, and `-` would read as a flag | `Resolved` |
| D-10 | Narrow terminal | (a) pandas-style column blocks in `output.table`, (b) Rich folding (before), (c) truncation with ellipsis, (d) pandas as a dependency | (a) | (a) | No | The ask names pandas; no library splits a table into column blocks | `Resolved` |
| D-11 | JSON and filters | (a) refuse filters and columns with `-j`, (b) filter the JSON, (c) ignore them | (a) | (a) | No | `-j` is a stable registry dump; a silently ignored filter is a trap | `Resolved` |

### Decision Details

<a id="d-1"></a>

#### D-1: Default rows — ✅ Resolved by Claude Opus 5.5: (a) every row, `show_all` retired and ignored with a warning
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** The ask wants active and inactive sessions listed and says the default is no
filter. `show_all = false` is written into every config the template created, and the loader
refuses unknown `[sessions_list]` keys. The package is pre-v1, so no compatibility path keeps
the key working. A first version chose (b); review found that upgraded hosts then stay
running-only, and the maintainer ruled for (a).

- **(a) List every row; retire `show_all`; ignore it with one stderr warning naming
  `filter = "status = 'active'"`.** Pros: every host, upgraded or new, lists every session with no
  options, and its config still loads; one way to narrow rows. Cons: a host that relied on
  `show_all = false` loses its running-only default until it sets the filter, which the warning
  names.
- **(b) Keep `show_all`, default `true`.** Cons: a template-written `show_all = false` keeps the
  upgraded host running-only, contrary to the ask.
- **(c) Retire `show_all` and refuse it, as `pair_host` was.** Cons: every config written from the
  template fails `ai sessions` until edited.
- **(d) Keep running-only by default.** Cons: contradicts the ask.

**Recommendation.** (a). The Con is mitigated by the warning, which names the exact line that
restores a running-only default.

<a id="d-2"></a>

#### D-2: Filter syntax — ✅ Resolved by Claude Opus 5.5: (a) flags plus an SQL-style expression
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** The ask names an SQL filter `--sql-filter` "and/or some other syntax ... along
multiple dimensions".

- **(a) Flags for status, client, host and name, plus `-F/--sql-filter`, ANDed.** Pros: `-t active
  -c codex` is short; the expression expresses OR across fields and ordering comparisons. Cons:
  two syntaxes to document.
- **(b) The expression only.** Cons: quoting a string for the most common pick.
- **(c) Flags only.** Cons: no OR across fields.
- **(d) A `key=value,key=value` syntax.** Cons: a third language with neither SQL's reach nor
  the flags' brevity.

**Recommendation.** (a). Both read the same field names, so one set of names is documented.

<a id="d-3"></a>

#### D-3: Expression engine — ✅ Resolved by Claude Opus 5.5: (a) own recursive-descent parser
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** The expression is user text. It must not run code or reach a database, and the
package should not gain a heavy dependency for a `WHERE` subset.

- **(a) A recursive-descent parser for the grammar above, evaluated in Python.** Pros: no
  dependency; errors name the position; status groups and client aliases fit in. Cons: about two
  hundred lines to maintain.
- **(b) Load the rows into an in-memory SQLite table and run `SELECT ... WHERE <expr>`.** Pros:
  full SQL for free (`sqlite3` is in the standard library). Cons: the expression cannot be
  parameterised, so user text is compiled as SQL; aliases and status groups need extra columns;
  errors come back as SQLite's.
- **(c) sqlglot or pyparsing.** Pros: a tested parser. Cons: a new runtime dependency, and the
  evaluator is still ours.
- **(d) Jinja2's sandboxed `compile_expression` (already a dependency).** Cons: Python syntax
  (`==`, `and`, `in [...]`), not SQL; sandbox escapes have a history.
- **(e) pandas `DataFrame.query`.** Cons: a large dependency, Python syntax, and it evaluates.

**Recommendation.** (a).

<a id="d-4"></a>

#### D-4: Value semantics — ✅ Resolved by Claude Opus 5.5: (a) case-insensitive with groups and aliases
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** The ask names "inactive, active, codex, agy, claude code".

- **(a) Compare case-insensitively; `active` and `inactive` are status groups; client aliases
  resolve; unknown status or client values are refused.** Pros: `client = 'agy'` and
  `client = 'Antigravity'` agree; a typo is caught. Cons: departs from strict SQL equality.
- **(b) Strict SQL semantics.** Cons: `client = 'codex'` would match nothing, since the column
  says `Codex`.

**Recommendation.** (a).

<a id="d-5"></a>

#### D-5: Flag semantics — ✅ Resolved by Claude Opus 5.5: (a) repeatable, ORed within, ANDed across
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** "some combination of those" names values of one field (codex, agy) and of two
(active codex).

- **(a) Each flag repeatable with comma values ORed; different flags ANDed; `-H` and `-n` take
  globs.** Pros: the usual CLI reading. Cons: none found.
- **(b) One value per flag.** Cons: no "codex or agy".

**Recommendation.** (a).

<a id="d-6"></a>

#### D-6: Config and override — ✅ Resolved by Claude Opus 5.5: (a) `-F` replaces `filter`; flags AND
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** The ask wants everything settable in config and on the command line.

- **(a) One `filter` expression key; `-F` replaces it for the call; flag filters always AND;
  `-a/--all` drops `filter`.** Pros: options win, one rule. Cons: a config
  cannot hold flag-style filters, but the expression covers them.
- **(b) Config keys per flag, merged with the flags.** Cons: unclear whether a flag adds to or
  replaces a configured value.

**Recommendation.** (a).

<a id="d-7"></a>

#### D-7: CLIENT values and source — ✅ Resolved by Claude Opus 5.5: (a) from the name prefix
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** Local records, published snapshots and canonical rows all carry a name; only some
carry a family field.

- **(a) Map the engine prefix through `session_run_state.family_for` to `Claude Code`, `Codex`,
  `Antigravity`, `Pi`.** Pros: one source, already used by relaunch; works for every row. Cons: a
  name without a prefix shows an empty cell.
- **(b) Add a client field to records and snapshots.** Cons: a format change on every host for
  data the name already holds.

**Recommendation.** (a).

<a id="d-8"></a>

#### D-8: Column selection — ✅ Resolved by Claude Opus 5.5: (a) an exact ordered list, with group titles
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** The ask wants the displayed columns and their order settable. A first version moved
the grouping column to the front and added it when left out; review found that narrows the ask,
and the maintainer ruled the list must be honoured exactly, with a group left out of it shown as
a separator or header line.

- **(a) Honour the list exactly; a shown grouping column names its group on the group's first
  row where the list puts it; a grouping column left out gives each group a title row such as
  `HOST: host-a` in the first column.** Pros: the set and the order are exactly what was asked;
  every group stays labelled. Cons: the title row widens the first column when it is narrower
  than the title.
- **(b) An ordered list with the grouping column forced first and added when left out.** Cons:
  `-C name,status` still prints `HOST`, and `-C name,status,host` loses its order.
- **(c) A bare separator rule between groups.** Cons: the reader cannot tell which group is which.
- **(d) Separate show and hide lists.** Cons: two values that can contradict each other.

**Recommendation.** (a). A user who finds the title row wide can group by none or show the
grouping column.

<a id="d-9"></a>

#### D-9: Sort direction — ✅ Resolved by Claude Opus 5.5: (a) `KEY:asc` and `KEY:desc`
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

- **(a) A `:asc` or `:desc` suffix per key.** Pros: explicit and per key. Cons: longer to type.
- **(b) A `-` prefix for descending.** Cons: `-s -changed` reads as an option.
- **(c) One `--reverse` flag.** Cons: cannot mix directions.

**Recommendation.** (a).

<a id="d-10"></a>

#### D-10: Narrow terminal — ✅ Resolved by Claude Opus 5.5: (a) pandas-style column blocks
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

**Context.** Options research: Rich (already used) fits a table to the width by folding or
truncating cells; tabulate, prettytable and texttable print one wide block; none splits columns
into blocks. pandas does, in `DataFrame.to_string` with `expand_frame_repr`, but only for its own
frames.

- **(a) Pack columns into width-fitting blocks in `output.table`, render each with Rich, repeat the
  identity column, mark continued headers with ` \`.** Pros: matches the ask; Rich still measures
  wide characters. Cons: a small packing routine of our own.
- **(b) Keep Rich folding.** Cons: the readability problem the ask describes.
- **(c) Truncate cells with an ellipsis.** Cons: hides data.
- **(d) Depend on pandas.** Cons: tens of megabytes with NumPy for one print.

**Recommendation.** (a). `output.table` has one caller, so the change is contained.

<a id="d-11"></a>

#### D-11: JSON and filters — ✅ Resolved by Claude Opus 5.5: (a) refuse filters with `-j`
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=PENDING; ai-profile=PENDING -->

- **(a) Refuse `-t`, `-c`, `-H`, `-n`, `-F` and `-C` with `-j`.** Pros: the JSON stays the stable
  registry dump scripts rely on; nobody gets an unfiltered dump they thought was filtered. Cons:
  no filtered JSON.
- **(b) Filter the JSON.** Cons: changes a stable output and mixes table-only rows into it.
- **(c) Ignore them.** Cons: a silent trap.

**Recommendation.** (a).

## Evidence

Screenshots of the real `ai sessions list` for each state live in
[sessions-list-filters-evidence/](sessions-list-filters-evidence/). Each is a tmux pane capture
at a fixed viewport: the command was typed into the pane's shell, and the PNG keeps the pane's
colours at exactly the pane's width, beside a plain-text copy of the same grid. The 60-, 80- and
200-column shots are the primary evidence. The [README](sessions-list-filters-evidence/README.md)
says how the state was built and maps each file to the criteria it shows. The shots show the
retired `show_all` warning, `LIKE` through the aliases, `ESCAPE` matching only rows with a
literal `_` or `%`, the exact column list with group title rows, and `SESSION` starting every
block at 30 columns.

## Approval Log

| Date | Who | What |
|------|-----|------|
| 2026-12-14 | Claude Opus 5.5 | Decisions D-1 to D-11 resolved under the build-first default |
| 2026-12-14 | Claude Opus 5.5 | Revised after a cross-family review (NEEDS WORK) and the launcher's rulings: D-1 retires `show_all`, D-8 keeps the column list exact with group title rows, `LIKE` uses the status groups and client aliases and takes `ESCAPE`, every column block holds `SESSION`; evidence re-captured on a pseudo-terminal with PNG renders |
| 2026-12-14 | Claude Opus 5.5 | Second review round: evidence re-taken as tmux pane captures at fixed viewports with colour PNGs; `ESCAPE` tests and evidence now match rows holding a literal `_` or `%` and no near miss |
