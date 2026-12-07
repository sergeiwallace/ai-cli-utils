---
title: Session restart settings
category: tools
tags: [cli, session-management, configuration]
status: current
source: repository
---

# Session restart settings

## Settings

`relaunch` controls whether a session's process starts again. `reattach` controls whether a
session returns to its terminal pane or tab. Both accept `never`, `if_running` and `always`.
`if_running` applies only to sessions that were running at an eligible interruption. A deliberate
exit is eligible only with `always`.

A session override wins over the machine configuration, which wins over the built-in defaults.
Both settings default to `if_running`. The optional `if_running_after` list defaults to both
`machine_reboot` and `terminal_quit_or_crash`. Set it to one interruption to restrict
`if_running` to that event. A manual exit is invalid in the list.

To set machine values, edit the `[session_restart]` table in the main configuration file.

```toml
[session_restart]
relaunch = "if_running"
reattach = "if_running"
if_running_after = ["machine_reboot", "terminal_quit_or_crash"]
```

Use `ai set-restart` to change one or more settings for a registered session. Use `default` for
any option to clear that override and follow the machine or built-in value.

```sh
ai set-restart session-1 --relaunch never --after machine_reboot
ai set-restart session-1 --relaunch default --after default
```

A check refuses invalid effective values and records them in the decision log. Rules that
dispatch a relaunch or reattach are pending. A valid check currently reports `not-implemented`
for both outcomes.

## Explain a restart decision

Run `ai explain-restart session-1` to see the current facts, each setting and its source,
the rules and verdicts, and recent decisions for the session. Use `--trigger` to select
`machine_start`, `terminal_start` or the default `on_demand`. Use `--json` for JSON output.
Omit the session name to inspect the local registry. A named session must exist in the registry.
If the configuration contains keys slated for removal, explain lists their replacements.

Explain reads state without changing it. Recorded checks append to
`session-restart/decisions.jsonl` under the CLI's state directory. Rotation keeps three older
files.
