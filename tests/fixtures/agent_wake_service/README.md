# agent-wake service port shapes

Each `<command>-<reason>.json` file is the exact stdout of `agent-wake service <command> --json`:

- `ensure-<reason>.json`: one file per `reason` value of `ensure`.
- `show-wake-sidecar-disabled.json`: `show` for a disabled config.
- `show-<mode>.json`: `show` for an enabled config, one file per `mode`.

The `<name>.exit` beside each file holds the expected exit code as a bare integer.

These names match the agent-wake package's `tests/contract/service_port/` files. The tests run a fake
`agent-wake` (`tests/fake_agent_wake.py`) that prints these files, so the launcher is tested against
the shapes the package promises. Copy the package's files over these when they change, so a drift on
either side fails here.
