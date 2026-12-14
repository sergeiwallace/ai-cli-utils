# ai sessions list: captured states

Screenshots of the real `ai sessions list`, run from this branch's virtual environment, for the
[sessions list filters design](../sessions-list-filters-and-columns.md). Each state is a tmux pane
capture at a fixed viewport: the command was typed into the pane's own shell, so the prompt line,
the output and every footer wrap at the pane's width exactly as a user sees them. The `.png` keeps
the pane's colours and is exactly as many columns wide as the pane; the `.txt` of the same name is
the same grid without colour codes.

## Primary evidence

The 60-column shots (`22`, `23`), the 80-column shot (`39`) and the 200-column shots (`01`, `24`)
are the primary evidence for the default list and its column blocks. The 30-column shots (`36`,
`37`) show the reviewer's reordered case at a width where cells fold; they are honest at that
width, not a layout anyone would choose.

## How the state was built

The command ran against throwaway states with generic names only, never a real host's sessions:

- A config file and state directory of their own (`XDG_CONFIG_HOME`, `XDG_STATE_HOME`,
  `XDG_DATA_HOME`) under a temporary directory, with `[machine] host_id = "host-a"`, a personal
  profile and the group `["host-a", "host-b"]`.
- This host's registry: one running and one exited session per client, and an exited Pi session.
  The running ones are held by real tmux sessions on a private tmux server (`TMUX_TMPDIR`), so the
  command's own liveness check keeps them running. The canonical worktree registry holds one more
  session, `c-myproject-zed`, with no runtime row, so it lists as stopped.
- A bare Git publication remote holding a published snapshot for `host-b`, written with the same
  publisher `ai sessions publish` uses, so the group scope reads it as it would another host's.
- For `35` only, a second state that adds exited rows whose names hold a literal `_`
  (`c-my_app-ada`) or `%` (`c-50%off-cyd`), beside names one wildcard away (`c-myxapp-bob`,
  `c-50xoff-dan`, `c-50off-eve`).

Each pane ran on its own tmux server on a private socket, sized with `new-session -d -x W -y H`,
with the status line off, a clean `bash --noprofile --norc` and a `$ ` prompt. Each command was
typed with `send-keys`, and the pane was read with `capture-pane -p -e -S -` once the next prompt
appeared. The width is in each file's name or, for the rest, 200 columns; trailing blank rows are
trimmed. Config states first run `sessions-config`, a small helper that prints the
`[sessions_list]` table of the state's `config.toml`. `25` pipes the output through `cat`, so the
table is one block and the terminal wraps it. `26` pipes `-h` through `sed` to keep the
`ai sessions list` section, since `-h` prints the whole command tree. Times are the capturing
host's local time.

## Files and criteria

| File | Shows | Criteria |
|------|-------|----------|
| `01-default-every-row.txt` | No options: active and inactive rows on both hosts, and the canonical stopped row | AC-1, AC-11 |
| `02-status-active.txt`, `03-status-inactive.txt` | `-t active`, `--status inactive` | AC-3 |
| `04-status-repeated.txt` | `-t` repeated, values ORed | AC-3, AC-8 |
| `05-client-codex-agy.txt`, `06-client-claude-code.txt` | `-c` with aliases and the column text | AC-4 |
| `07-host-filter.txt` | `-H host-b` | AC-5 |
| `08-name-glob.txt` | `-n 'c-*'` | AC-6 |
| `09` to `11` | `-F` with `IN`, `AND`, `LIKE`, `OR`, `NOT` and a time comparison | AC-7 |
| `12-flags-and-sql-combined.txt` | Flags and `-F` ANDed | AC-8 |
| `13-no-match.txt` | Filters that match nothing | AC-8 |
| `14` to `17` | A syntax error, an unknown field, an ordering comparison on `status`, an unknown client | AC-9 |
| `18-columns-and-sort.txt` | `-C` order and `-s changed:asc` | AC-12, AC-13 |
| `19-group-by-client.txt` | `-g client` with `-s name:desc` | AC-13 |
| `20-columns-omit-group.txt` | `-C name,status`: the grouping column is not added; each group gets a `HOST:` title row | AC-12 |
| `21-json-refuses-filter.txt` | `-j` with a filter is refused | AC-16 |
| `22`, `23` | A 60-column terminal: column blocks, `SESSION` repeated, ` \` on continued headers | AC-14 |
| `24-terminal-200-columns.txt` | A wide terminal: one block | AC-14 |
| `25-pipe-60-columns.txt` | Output piped through `cat` in a 60-column pane: one block, wrapped by the terminal | AC-14 |
| `26-help.txt` | Every option with a short and a long form | AC-15 |
| `27` to `29` | `[sessions_list]` columns, sort, grouping and filter; options winning; `-a` dropping the filter | AC-10, AC-12, AC-13 |
| `30-config-show-all-retired.txt` | The retired `show_all = false`: one warning, every row listed | AC-2 |
| `31-config-show-all-replacement-filter.txt` | `filter = "status = 'active'"`, the replacement | AC-2, AC-10 |
| `32`, `33` | An invalid configured filter and an invalid column list | AC-9, AC-12 |
| `34-sql-like-status-and-client-aliases.txt` | `status LIKE 'active' AND client LIKE 'cx'` | AC-7 |
| `35-sql-like-escape.txt` | `LIKE ... ESCAPE '#'` matching only the literal `_` row and then only the literal `%` row, each followed by the unescaped pattern matching more rows | AC-7 |
| `36-terminal-30-session-last.txt` | A 30-column terminal with `SESSION` last in `-C`: it starts every block | AC-12, AC-14 |
| `37-terminal-30-no-session.txt` | A 30-column terminal without `SESSION`: the first column starts every block | AC-14 |
| `38-columns-exact-order.txt` | `-C name,status,host`: the grouping column stays where the list puts it | AC-12 |
| `39-terminal-80-columns.txt` | An 80-column terminal: column blocks, `SESSION` repeated | AC-14 |
