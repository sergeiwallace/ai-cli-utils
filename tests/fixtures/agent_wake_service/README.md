# agent-wake service port cases

`manifest.json` lists every case as `{"schema": 1, "cases": [...]}`. Each case has these fields:

- `id`: the case name, `show-` or `ensure-` and then the state it covers.
- `argv`: the arguments `agent-wake` was given.
- `stdout`: the file, `<id>.json`, that holds the exact bytes the port printed.
- `exit`: the exit code it returned.
- `setup`: how the package produced the case, which these tests do not read.

This layout matches the agent-wake package's `tests/contract/service_port/`. The tests run a fake
`agent-wake` (`tests/fake_agent_wake.py`) that answers a chosen case from the manifest, so the launcher
is tested against the answers the package promises. Copy the package's directory over this one when it
changes, so a drift on either side fails here.
