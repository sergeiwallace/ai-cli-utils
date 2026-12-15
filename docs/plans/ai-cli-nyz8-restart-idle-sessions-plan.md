---
title: "ai --restart-session: restart an idle Claude Code session safely, by hand or on a trigger"
category: plan
tags: [plan, session-restart, remote-control, tmux, supervisor]
status: draft
source: "claude-opus-5-5"
template_version: "plan-1.0.0"
related_docs:
  - docs/research/claude-code-session-identity-and-reachability.md
delegation_provenance:
  version: 2
  contributors: []
---

<!-- DOC-LINK CONVENTION: link other docs as PLAIN RELATIVE Markdown links with plain link text,
     NO backticks. Never use the vscode://file scheme. -->

# ai --restart-session: restart an idle Claude Code session safely, by hand or on a trigger

## Founding Ask Coverage

`founding_ask_ref`: `canonical_root_json`: `{"blob_oid":"bee6d633307dfebd3b496531813afbf335f3f9a3","capture_commit":"e869869b929551fb4faa4e9c0584ac6a0a7803cb","content_sha256":"0548b7e69f6e27353a1c56ce9b14c312ed19b3c2a3ddb3689a580640f8d9a9bf","entry_ids":["A001","A002"],"generation":2,"path":"docs/asks/AI-CLI-restart-idle-cc-sessions-safely-nyz8.md","previous_ref_sha256":"50b9450fc8bfb71d4df4706ba470679c9d3b4153f5c3c7af3601dbdd48932d72","repository":"automation framework","schema_version":1,"task_id":"AI-CLI-restart-idle-cc-sessions-safely-nyz8"}`; `founding_ask_ref_sha256`: `fa12347e1984ca65de5716c748bf5f20e424851b4c54d2468116628648d4d889`. The record lives in the operator's private harness repository. Session and host names in it are generalised here to `session-1`, `host-a` and `host-b`.

Coverage index (non-authoritative; the raw record governs):

| Authoritative raw entry | Coverage and disposition |
|---|---|
| A001: restart every session so it reconnects over `/rc`, picks up the CLI update and clears the update notice | T-02 (the command), T-05 (rollout on both hosts) |
| A001: "auto-kill the cc session inside the tmux process (leave the tmux process so ... auto-restart system fires)" | D-1 (kill in pane is the primary mechanism), T-02 |
| A001: prompt injection of `/exit` through the shared library | D-1 keeps it as the fallback mechanism, T-02 AC-2.9 |
| A001: "build this out as reusable infra", "`ai --restart-session <ai-session-id/custom-title>`", "whatever short option flag would be available" | D-6, T-02 |
| A001: "not pass an argument value after `--restart-session`", "`ai c 1 -R -p myproject --restart-session`", "supports option without arg and explicit ai session ID" | D-2, T-02 AC-2.2 and AC-2.3 |
| A001: "validate / check if it's an active ai session process first" | D-3, T-02 AC-2.4 |
| A001: "no agents or background shell processes running", "completely idle with no active work" | D-3, T-02 AC-2.5 and AC-2.6 |
| A001: "first either be at auto-compaction ... or under 20% context window (should be configurable %)" | D-4, T-02 AC-2.7 |
| A001: "auto-invoke / prompt inject & auto-submit (via shared library for this) `/save-state`", "after auto-compacting and entering new context window" | D-5, T-03 |
| A001: "optionally execute the restart-session command automatically", "configurable timers and other logic" | D-7, T-04 |
| A001: trigger on "`✓ Update installed · Restart to apply`" | D-8 (trigger 1), T-04 |
| A001: trigger when `/rc` "is no longer de facto connected and visible", for the mobile app or "via ListAgents / SendMessage", "under the expected cc session custom title and not some new random string" | Research doc sections 1 to 3; D-8 (trigger 2), T-04 |
| A001: "what controls they give us for automatically renaming remote session processes" ("idk if we can automate this") | Research doc section 1: no rename API; the relaunch passes `--name`, and T-02 AC-2.8 verifies the title came back |
| A001: "tell [the session on the other host] ... they can do the same for themselves" | T-05 AC-5.4 |
| A001: "merge it in and auto-reap worktree and /sync-git" | Every task lands by PR; the coordinator then syncs the main tree and reaps the task worktree, and T-05 AC-5.6 records each outcome |
| A001/A002: create and assign the epic and sub-tasks, hand off, delegate the run, start the goal | Owned by the launching sessions outside this repository; assignment, handoff, delegation and goal activation remain unverified here until execution receipts are attached. A run prompt alone is not proof of execution |
| A002: `/report-feedback`, SendFeedback, a GitHub issue and related-issue comments | T-06 tracks the launching session's Remote Control report, submission, filed issue and related-issue review with receipts; delivery remains unverified until those receipts exist |

**Status:** DRAFT

**Created:** 2026-10-17

**Task:** the restart-idle-sessions epic; T-06 adds tracked feedback delivery under the launching session.

<!-- FEEDBACK RULES (for AI agents):
  1. Never edit, rewrite, or remove user-written feedback. It is permanent record.
  2. When the user writes feedback: commit the doc immediately BEFORE responding or revising.
  3. Each round is a --- bounded section.
  4. Append AI response as > **AI Response Round N:** below user feedback.
  5. Never overwrite prior rounds.
  6. After each round, add a line item to the Approval Log.
-->

<!-- doc:region name="overview" kind="replaceable" -->

## Table of Contents

- [Overview](#overview)
- [Existing behaviour this builds on](#existing-behaviour-this-builds-on)
- [Configuration](#configuration)
- [Session health recycling](#session-health-recycling)
- [Decisions](#decisions)
  - [D-1: Restart mechanism](#d-1)
  - [D-2: How a target is named](#d-2)
  - [D-3: What counts as a live, idle session](#d-3)
  - [D-4: The context gate](#d-4)
  - [D-5: How the pre-step reaches the shared injection library](#d-5)
  - [D-6: Command shape and short flags](#d-6)
  - [D-7: What runs the automatic triggers](#d-7)
  - [D-8: Trigger definitions](#d-8)
  - [D-9: Coexisting with the harness's update-restart pass](#d-9)
  - [D-10: Making sure the relaunch resumes the same conversation](#d-10)
  - [D-11: Restarting for a failure no probe on the host can see](#d-11)
  - [D-12: What decides a safe boundary for a health recycle](#d-12)
- [Open Questions](#open-questions)
- [Task Breakdown](#task-breakdown)
  - [T-01: Research](#t-01-research)
  - [T-02: The restart command](#t-02-the-restart-command)
  - [T-03: The save-state pre-step](#t-03-the-save-state-pre-step)
  - [T-04: Automatic triggers](#t-04-automatic-triggers)
  - [T-05: Rollout](#t-05-rollout)
  - [T-06: Feedback delivery](#t-06-feedback-delivery)
  - [T-07: Metric-triggered health recycling](#t-07-metric-triggered-health-recycling)
- [Verification](#verification)
- [Risks](#risks)
- [Feedback Rounds](#feedback-rounds)
- [Approval Log](#approval-log)

## Overview

A Claude Code session that has run for a long time inside an `ai c` tmux pane needs a restart for
two reasons: to load a Claude Code update that installed in the background, and to get its Remote
Control registration and peer visibility back when they have quietly gone. A restart is only safe
when the session is doing nothing, because it drops in-process background shells and subagents.

This plan adds `ai --restart-session [TARGET]`. It validates that the target is a live session
the `ai c` supervisor owns, refuses unless the session is completely idle, and refuses unless its
context is either just past an auto-compaction or under a configurable threshold (default 20%).
When the context gate fails, an optional pre-step types `/save-state` into the session through a
configured injection command and waits for the compaction that follows. The restart itself sends
`SIGTERM` to the one Claude Code process in the pane; the supervisor that owns the pane relaunches
it with `--resume <session id> --name <title>`. Before acting, the command checks that the
replacement child will resume this exact conversation (D-10) and that Remote Control starts
at launch. After the relaunch it checks the conversation, the title, the messaging socket, the
local `ListAgents` view, the bridge registration and, where one is configured, a remote
observer. It reports the local, peer and mobile verdicts separately and never reports a surface
it could not observe as verified.

An automatic mode runs the same command when a trigger holds: the session is running an older
Claude Code than the one installed, or the reachability probe positively establishes that it is
not reachable. `UNKNOWN` and `LOCAL_ONLY` verdicts never trigger a restart, regardless of age. Timers and
thresholds come from the config file, read at call time. The automatic mode ships off (`auto =
false`) and each host's rollout turns it on.

Research behind every decision: [Claude Code session identity and reachability](../research/claude-code-session-identity-and-reachability.md).

## Existing behaviour this builds on

| Capability | Where | Reused how |
|---|---|---|
| Supervisor relaunches the agent on any child exit except 77 and 79; resolves a transcript by title on each launch and can fall back to a new conversation; stops after a return within 3 s or three short runs under 60 s | `src/ai_cli/session_script.py`, `main.py` (`resolve-continue-target`, `_find_cc_session_candidates_by_title`) | Unchanged. The restart is a `SIGTERM` to the agent; D-10 pins the exact UUID through launch and prepares a compatible child script before the signal. `min_uptime_seconds` keeps every restart clear of the short-run breaker. |
| Live Claude Code registry reader | `session_adopt.live_sessions()` | Target resolution reads the same `~/.claude/sessions/*.json` records, adding the `tmux`, `status`, `version`, `nameSource`, `bridgeSessionId` and `messagingSocketPath` fields. |
| Launch-convention session naming | `session.build_session_name()`, `_resolve_explicit_tmux_slot()` | `ai c N [-R] -p P --restart-session` resolves the session `ai c` would attach. |
| Process birth identity | `process_probe.capture_identity()`, `start_time_match()` | The kill is gated on the pid's start time matching the registry's `procStart`. |
| Config read at call time | `config.load_config()`, `DEFAULT_CONFIG`, the validated-section pattern of `read_reaper_config()` | New `[restart_session]` section. |
| External commands through drop-in files | `<config dir>/migrate-session.d/*.toml` | New `<config dir>/restart-session.d/*.toml` for the injection command and the optional reachability observer. |
| Supervisor heartbeat every 30 s through `ai internal publish-heartbeat` | `session_script.py` ticker | Runs the automatic evaluator on its own interval (D-7). |

Parity: ordinary launches without a restart request retain their resolver and relaunch behaviour.
A requested restart instead pins the exact conversation and forbids fallback (D-10, AC-2.15 and
AC-2.18). The persistent supervisor and registry readers remain unchanged; T-04 adds the evaluator
launch to the heartbeat handler and keeps heartbeat publication unchanged.

## Configuration

`[restart_session]` in the package config file (`$XDG_CONFIG_HOME/ai-cli-utils/config.toml`, or
`%APPDATA%\ai-cli-utils\config.toml`), read on every call. Defaults:

| Key | Default | Meaning |
|---|---|---|
| `context_threshold_pct` | `20` | Context gate passes at or below this percentage. |
| `compaction_fresh_turns` | `1` | Context gate also passes when the latest auto-compaction is followed by at most this many assistant turns. |
| `context_window_tokens` | `0` | Window used for the percentage when the session's own window cannot be read; `0` means use the model table in code. |
| `settle_seconds` | `60` | The session must have been `idle` this long. |
| `min_uptime_seconds` | `1800` | Never restart a process younger than this. |
| `cooldown_seconds` | `3600` | Never restart the same session twice within this. |
| `term_grace_seconds` | `20` | Wait after `SIGTERM` before the one `SIGKILL` to the same verified pid. |
| `relaunch_timeout_seconds` | `180` | Wait for the relaunched process and its verification. |
| `mechanism` | `"kill"` | `"kill"` or `"exit"` (inject `/exit` instead, D-1). |
| `pre_step` | `true` | Run the `/save-state` pre-step when the context gate fails and an injection command is configured. |
| `compaction_wait_seconds` | `1800` | How long the pre-step waits for the compaction. |
| `auto` | `false` | Automatic update and reachability triggers on (D-7). Off until a host's rollout turns it on; a host with no `[restart_session]` section runs no evaluator. |
| `auto_interval_seconds` | `600` | How often a supervisor evaluates its own session. |

`<config dir>/restart-session.d/*.toml` declares external commands, each an argv list with
`{tmux_pane}`, `{tmux_session}`, `{session_id}`, `{title}` and `{command}` placeholders:

```toml
[inject]            # used for /save-state (pre-step) and /exit (fallback mechanism)
argv = ["python3", "-m", "example_injector", "inject", "--target", "{tmux_pane}", "--command", "{command}", "--json"]

[observer]          # remote peer listing; structured result contract below
argv = ["ssh", "host-b", "list-sessions-as-seen-from-here"]
```

No file means no injection command and no observer. Missing injection refuses the pre-step and
the exit mechanism. Missing observer leaves the cross-host peer verdict `UNVERIFIED` and returns
non-zero `verification-incomplete`, even when the local process restarted and bridge checks pass.
A local restart is reported separately from verified peer reachability. Failed peer identity or
absence is a verification failure; timeout, malformed, stale or incomplete evidence is incomplete,
never success. Mobile visibility and SendMessage delivery remain separate rollout observations.

The observer returns structured JSON with `status` (`seen`, `absent`, `unknown`), `complete`,
`observed_at`, and matching rows carrying `session_id`, `title`, and `bridge_session_id` when
available. Only a fresh, complete listing from a peer on the other host can establish presence
or absence; timeout, non-zero exit, malformed output, truncation, stale output and transport
failure mean `UNKNOWN`. Fresh means observed during the current probe invocation. Duplicate
or mismatched rows fail identity verification. The observer must identify the replacement
conversation and expected title, and correlate its current bridge identity where exposed;
a title-only stdout response is insufficient. This is a peer listing check, not a claim that
SendMessage delivery or the mobile UI was tested.

Remote Control activation prerequisite: before signalling or injecting `/exit`, read
`remoteControlAtStartup` from the user settings file and from any project or local settings file
for the target's working directory, the last one present winning, and require `true`. Never
change a settings file. Missing, false or unreadable activation refuses with `rc-activation`,
even when a bridge id exists. A failed reconnection is recorded against the conversation and
suppresses further automatic attempts until a passive probe passes or the operator retries by
hand; cooldown alone never restarts a session whose last restart failed.

The prerequisite is on by default. `[restart_session] require_remote_control = false` turns it
off for a host where Remote Control cannot run at all: it needs claude.ai subscription auth, so a
session on Bedrock, Vertex, Foundry or an API key has no Remote Control to bring back after the
relaunch, and the gate would refuse every restart for a risk that cannot occur there.

## Session health recycling

Owner amendment (2026-12-05, relayed through the Linux laptop's chief): recycle long-running sessions on
measured health, not only on an update or a lost connection, with the same safety this plan already
demands. It extends this plan's one authority, `src/ai_cli/session_restart.py`, its heartbeat
scheduler (D-7) and its guarded act path. It adds no supervisor, no poller and no second
restart path. A metric trigger only proposes a restart, exactly as D-8's triggers do: every gate of
D-3, D-4, D-9, D-10 and AC-2.14 still runs, the pre-step still checkpoints with `/save-state`, and
the relaunch still pins the same conversation in the same pane. No recycle fires until the canary
below is agreed by the host chiefs and recorded in the Approval Log.

### What the code does today

| Fact | Where |
|---|---|
| The heartbeat starts `ai internal restart-auto <tmux session>` once per `auto_interval_seconds`, only when `[restart_session] auto` is true | `schedule_auto`, `restart_auto` |
| `auto` defaults to `false` (`RESTART_SESSION_DEFAULTS`), and this plan now says so. The Linux laptop has no `[restart_session]` section, so no evaluator runs there today | `src/ai_cli/config.py` |
| `trigger_verdicts` returns `update` and `unreachable`; the evaluator enters `restart()` only when one is `YES` | `trigger_verdicts` |
| `-Y/--restart-check` already runs every gate read-only (`_check`) | `_check` |
| Windows has no kill path; the injection route or a refusal applies | AC-2.13 |

The plan's earlier `auto = true` was wrong against the code; the chief ruled that the doc follows
the code (Open Question 2). Turning the update and reachability triggers on is a separate rollout,
and health sampling has its own switch (below) so observation does not depend on `auto`.

### Eligibility and protected lanes

- Only a Claude Code session with a live registry record under an `ai c` supervisor is eligible.
  Codex and Gemini panes have no registry record or pinned-resume path here. They stay out of this
  change; their numbers come from the harness's own windowed snapshot, and any recycle of a hosted
  client needs that client's own supported continuity route, never this one.
- `never_sessions` in `[restart_session.health]` lists tmux sessions that are never proposed: the
  host chiefs, the lander, the merge coordinator, a P0 owner, parity lanes and any session an
  operator names. It is read from this host's own config at call time. A message from a peer never
  edits it, and an entry cannot be removed by the evaluator.
- An invalid or unreadable `[restart_session.health]` table sets `mode` to `off` for that call
  (fail closed), the same rule `read_restart_config` applies to the rest of the section.

### Metrics, all read-only

Every sample is numbers only. No environment block, command line, transcript text or prompt is read
or logged.

| Metric | Source | Notes |
|---|---|---|
| Session age | registry `procStart` of the agent pid | Age alone never proposes a restart (see rules). |
| RSS | `VmRSS` in `/proc/<pid>/status`, summed over the pane's process tree (supervisor, agent, descendants) | The tree is the session's footprint; the agent pid alone hides its MCP servers. |
| Swap | `VmSwap` from the same file, same sum | |
| CPU, windowed | `utime + stime + cutime + cstime` from `/proc/<pid>/stat` (a reaped child's time moves into its parent's `cutime` and `cstime`, so an exiting child never lowers the total; a total that still falls starts a new window instead of a negative rate), delta between two samples at least `sample_window_seconds` apart, per tree | Lifetime `%cpu` is never used: it reads a day-old session as busy. The previous counters live in `<state dir>/restart-session/<tmux session>.health.json`. |
| Responsiveness | the existing local verdict and observer verdict, plus the latency of the passive messaging-socket connect | A slow connect for `assert_samples` samples in a row counts; one slow sample does not. |
| Host pressure | `/proc/pressure/memory` (`some avg10`) and the `pswpin`, `pswpout` deltas in `/proc/vmstat` | The launch gate: nothing relaunches into pressure. |

A metric that cannot be read (no `/proc`, a non-Linux host, a vanished pid) is `UNKNOWN`.
`UNKNOWN` never asserts a trigger and never lets a recycle proceed, the rule D-8 already sets for
reachability.

### Trigger rules

- Resource triggers: RSS, swap and responsiveness each assert on their own.
- Age asserts a proposal only together with sustained wasted CPU (the windowed CPU stays above
  the session's own settled baseline by `idle_margin_pct` for `idle_cpu_window_seconds`, with no
  transcript growth). On the Linux laptop all 15 panes are the same age, so an age
  threshold on its own would propose every session in the same hour.
- Sustained idle CPU is a qualifier, not a trigger by itself. The 2026-12-05 windowed snapshot
  found 7 of 15 panes under 2% CPU for 60 s while every one of them was healthy, so idle CPU alone
  is not evidence of a problem. It stays configurable and is recorded.
- Hysteresis: a trigger asserts after `assert_samples` consecutive samples at or above its
  threshold and clears only after samples at or below `clear_ratio` times the threshold. The
  per-session state file holds the streak.
- Cooldown: `health_cooldown_seconds` (default 21600) applies per session on top of
  `cooldown_seconds`, counted from the same durable `last_restart` record D-9 owns.
- No benefit: if the same trigger asserts again within `no_benefit_window_seconds` after a health
  recycle, the evaluator suppresses further health recycles for that session and records
  `no-benefit`. The cause was not the session, so recycling it again proves nothing.
- Staggering, per host and shared across sessions under one host lock
  (`<state dir>/restart-session/health-host.lock`): at most `max_concurrent` recycles in flight
  (default 1), at least `min_gap_seconds` between two recycles (default 900), at most
  `max_per_hour` (default 2).
- Pressure gate: refuse while host memory pressure (some avg10) is at or above
  `pressure_skip_avg10`. The reading is taken again just before the signal, after the guarded
  check and the pre-step, so a spike during the check still stops the recycle. A recycle that would
  add a launch to a host already under memory pressure waits.
- The no-benefit record is `<tmux session>.health-recycle.json` (`at`, asserted trigger names),
  written only when a health recycle ends `restarted`. It refuses a later recycle only when one of
  the same triggers asserts again inside the window; a record that cannot be read refuses.

### Rollout direction (2026-12-05)

Health recycling operates now; it is not an extended observe pilot and has no separate approval
ceremony. Sources, quoted as the relay's words and not as an owner message: the direction in
git-inbox `2026-12-05T0908Z-mergify-research-20261201-10be8425-gpt-chat-59c820d2b66700b4`, and
the owner's reply carried by `2026-12-05T0913Z-mergify-research-20261201-10be8425-gpt-chat-f1f5f2cd79c15dad`
("yeah nico works ... and sounds good on the rest of that response"). The first safe actual
restart on a host is part of the normal rollout: merge, install, set `mode = "act"` with
`canary_sessions` naming one idle non-chief session and `never_sessions` listing the chiefs, the
merge coordinator, the lander and any P0 holder, then measure that restart end to end and fix what
it shows before emptying `canary_sessions`. The gates above are the rails; no step waits on a
separate GO.

### Configuration, `[restart_session.health]`

Read on every call, validated like the rest of the section. Starting values come from the
2026-12-05 windowed snapshot of the Linux laptop's panes (RSS 0.16 to 3.22 GiB, swap 0.15 to 0.30 GiB each)
and are meant to be moved by what the observe phase records, not defended.

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"observe"` | `off`, `observe` (sample and log, never act) or `act` (a trigger may enter the guarded path). |
| `canary_sessions` | `[]` | In `act` mode only these tmux sessions may act. Empty means every eligible session, still subject to every gate and the stagger limits. An operator narrows it for the first real recycle on a host and empties it to widen. |
| `never_sessions` | `[]` | Never proposed. |
| `sample_window_seconds` | `60` | Minimum spacing of the two CPU samples. |
| `assert_samples` | `3` | Hysteresis streak to assert. |
| `clear_ratio` | `0.8` | Fraction of the threshold at or below which a trigger clears. |
| `age_hours` | `48` | Age at which age plus wasted CPU proposes a restart. `0` disables. |
| `idle_cpu_window_seconds` | `1800` | How long CPU must stay above baseline with no transcript growth. |
| `idle_baseline_samples` | `6` | Settled samples whose median is the session's own CPU baseline. |
| `idle_margin_pct` | `5.0` | CPU points above that baseline that count as wasted. |
| `rss_gib` | `3.0` | Tree RSS that asserts. `0` disables. |
| `swap_gib` | `0.5` | Tree swap that asserts. `0` disables. |
| `connect_latency_ms` | `2000` | Slow passive connect that counts toward responsiveness. `0` disables. |
| `ledger_retention_days` | `14` | Days a per-transcript scan ledger under `<state dir>/restart-session/transcript-ledger/` is kept after its last write. Must be a positive integer. |
| `health_cooldown_seconds` | `21600` | Per-session cooldown for a health recycle. |
| `no_benefit_window_seconds` | `7200` | See no benefit above. |
| `max_concurrent` | `1` | Host-wide recycles in flight. |
| `min_gap_seconds` | `900` | Host-wide spacing. |
| `max_per_hour` | `2` | Host-wide rate. |
| `pressure_skip_avg10` | `10.0` | Host memory pressure (some avg10) at which the full check is skipped, and above which a recycle refuses with `pressure`. It is read again just before the signal. `0` disables. |

Health sampling is scheduled by the heartbeat whenever `mode` is not `off`, whether or not `auto`
is true, through the same `schedule_auto` reservation so concurrent heartbeats never spawn two
evaluators. The `update` and `unreachable` triggers still need `auto`.

### The observe record

Each evaluation appends one JSON line to `<state dir>/restart-session/health.log`, under the same
lock the auto log uses: session, timestamp, age, tree RSS, tree swap, windowed CPU, connect latency,
host pressure, each trigger's streak and state, `would_recycle` (the proposal that would have been
made), and the refusal list the guarded path returned for that session, read through the
`-Y` check path. Observe mode calls `_check`, never `restart`, and `restart` is unreachable from it.
The refusal reasons are the existing ones (`busy`, `background-work`, `context`, `locked`,
`cooldown`, `restart-fenced`, `supervisor-upgrade-required`, `no-boot-recipe`, `rc-activation`,
`no-mechanism`) plus these new ones: `health-off`, `health-observe`, `not-canary`, `never-session`,
`metric-unknown`, `pressure`, `stagger-concurrent`, `stagger-gap`, `rate-limit`, `no-benefit`,
`unsupported-client`. The check path can also be unreadable, which logs `check-unavailable` and is
never taken as a pass. The keys for the pressure gate, stagger and rate limit (T-07b) ship with
T-07b, not with the observe code.

### Phases

1. Observe. Ships with `mode = "observe"`. Both hosts collect at least 48 hours of windowed
   samples next to the harness's before-snapshot. Exit: the thresholds above are confirmed or moved
   from recorded data, and the list of sessions the evaluator would have refused, with reasons, is
   reviewed.
2. Canary. One idle, non-protected session per host, named by the host chief (ec2: the merge
   coordinator's pick of an idle liaison session; Linux laptop: not yet named), added to
   `canary_sessions` with `mode = "act"` on that host only. The chiefs record the agreement in the
   Approval Log first. Exit: one recycle that kept the same transcript, session id, address and
   pane, resumed with the checkpoint, and showed lower tree RSS and swap afterwards.
3. Measured rollout. `measured_rollout = true` per host, staggered by the limits above.
4. Failback. Set `mode = "observe"` (read at the next call, no restart needed). A session in the
   middle of a recycle finishes under its D-9 lock and D-10 fence; failback never interrupts one.

Abort and fail back at once on any of: a relaunch into another transcript, a lost background
task, a recycle after a manual exit, a second recycle within the cooldown, or a host pressure
reading above the gate at relaunch.

### Report

Each phase reports the owner claim, the deployed `ai-cli-utils` version per host, before and after
metrics per recycled session (sanitised numbers only), every refusal reason seen with its count,
and the failback evidence (the config line, the next `health.log` line showing `health-observe`).

## Decisions

<a id="d-1"></a>

#### D-1: Restart mechanism — ✅ Resolved by Opus orchestrator

**Context.** The ask prefers killing the agent inside its pane over typing `/exit`, and keeps
prompt injection in play. The supervisor already relaunches on any exit but 77 and 79.

##### (a) `SIGTERM` to the verified agent pid, `/exit` injection as the fallback

**Pros:**

- Works whatever the TUI is showing (a dialog, a half-typed prompt, a hung render).
- Uses the supervisor's existing relaunch contract, so the pane, its scrollback and its tmux
  identity survive.
- One pid, checked against its registry start time, so nothing else can be hit.

**Cons:**

- Claude Code gets no chance to show its own "background work is running" dialog.
- Needs a supervisor in the pane.
- A bare `claude` in tmux would just exit.

##### (b) Inject `/exit` only

**Pros:**

- Claude Code's own exit path runs, including its background-work warning.

**Cons:**

- Depends on the TUI accepting input, which is exactly what fails in a stuck session.
- Needs the private injection command on every host, so the public package cannot restart
  anything alone.

##### (c) `tmux respawn-pane -k`

**Pros:**

- No pid bookkeeping.

**Cons:**

- Kills the supervisor too, so the session's launch environment and its relaunch loop are lost.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) `SIGTERM` to the verified agent pid, `/exit` injection as the fallback
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-1; decision-topic=restart-mechanism; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=restart sends SIGTERM to the verified agent pid and falls back to injected /exit; applicability=scope:restart-session; outcome-id=kill-primary-exit-fallback; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

The ask names the kill as the better mechanism and keeps injection, so (a) keeps both. The first
Con is mitigated by D-3: the idle gate is the background-work check, it fails closed on missing
evidence, and it runs again immediately before the signal. The second Con is mitigated by
refusing any pane whose start command is not the `ai c` session script (AC-2.4), and by the
`mechanism = "exit"` setting, which uses the injection command instead.

---

<a id="d-2"></a>

#### D-2: How a target is named — ✅ Resolved by Opus orchestrator

**Context.** The ask wants an explicit "ai session ID or custom title", and also the option with
no value "using the convention that launches the cc session", for example
`ai c 1 -R -p myproject --restart-session`.

##### (a) Three forms, each resolving to exactly one registry record

- `ai --restart-session <TARGET>`: TARGET is a custom title, a Claude Code session id, or a tmux
  session name.
- `ai c N [-R] -p P --restart-session` with no value: the session that `ai c` with the same
  arguments would attach to.
- `ai --restart-session` with no value, run inside a managed pane: that pane's own session,
  found through `TMUX_PANE` and the registry's `tmux` field.

**Pros:**

- Covers every form the ask names.
- A self-restart is a normal target, so the same gates apply.

**Cons:**

- A self-restart is mid-turn by definition (the shell running the command is a tool call), so it
  can never pass the idle gate synchronously.

##### (b) Explicit TARGET only

**Pros:**

- Smaller.

**Cons:**

- Drops the no-value form the ask names.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) Three forms, each resolving to exactly one registry record
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-2; decision-topic=restart-target-forms; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=restart target is an explicit title or id, the ai c launch convention, or the current pane; applicability=scope:restart-session; outcome-id=three-target-forms; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(b) would drop a named form, so (a). The self-restart Con is mitigated by detaching: when the
target is the caller's own session, the command starts a detached copy of itself, returns
immediately, and the copy waits up to `compaction_wait_seconds` for the session to become idle
before running every gate. More than one matching record, or none, is a refusal that names the
candidates.

---

<a id="d-3"></a>

#### D-3: What counts as a live, idle session — ✅ Resolved by Opus orchestrator

**Context.** The ask requires "an active ai session process" with "no agents or background shell
processes running" and "completely idle". The research found no single complete registry of
background work.

##### (a) All of these, re-checked immediately before the signal; any unknown refuses

- Live: a registry record whose pid is alive with a matching start time, whose `tmux` field names
  a pane whose start command is the `ai c` session script.
- No in-flight turn: registry `status` is `idle` (not `busy`, not `shell`, no `waitingFor`) and has
  been for `settle_seconds`; the transcript's last main-chain record ends a turn. A completed
  compaction also ends one: a `compact_boundary` followed only by its compaction summary and the
  local-command records of the `/compact` that ran it (measured on a session compacted at the
  prompt, which writes no `turn_duration` afterwards).
- No background work: no background launch in the transcript (a `backgroundTaskId`, an
  `async_launched` status) without a matching completion, the latest main-chain
  `{"type":"system","subtype":"turn_duration"}` record present, with `pendingBackgroundAgentCount`
  absent or 0, and no live descendant of the agent pid other than the MCP servers its process tree
  started with. Claude Code writes that field only when it is non-zero: of 103 main-chain turn-end
  records in one session, 82 carried no field, 21 carried 1 or 2, and none carried 0. A missing
  turn-end record, not a missing field, is the unknown that refuses. A transcript is read from
  its end in bounded chunks; they reach hundreds of megabytes. A row that does not parse is
  skipped and counted (`skipped_rows` in the check report) unless its bytes name a background
  launch or completion, which refuses. The scan ledger is saved up to that row either way, so a
  later pass resumes after it instead of rescanning the transcript.

**Pros:**

- Every signal the research found counts, and the strictest wins.

**Cons:**

- Some idle sessions will be refused because one signal is missing, so restarts happen less often
  than they could.
- The descendant check needs the MCP server list, which the command must derive from the process
  tree at the time of the check.

##### (b) Registry `status` only

**Pros:**

- Simple and cheap.

**Cons:**

- `idle` is set while background shells and subagents keep running, so it does not meet "no
  agents or background shell processes running".

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) All of these, re-checked immediately before the signal; any unknown refuses
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-3; decision-topic=restart-idle-gate; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=a session is restartable only when live, idle with no turn, and showing no background work by any signal; applicability=scope:restart-session; outcome-id=strict-idle-gate; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

The ask makes idleness absolute, so the strict reading wins. The first Con is accepted, since a
refused restart costs only a later retry and the triggers retry on their interval. The second
is mitigated by classifying descendants against the MCP servers in the session's configuration,
and treating any unclassified descendant as background work. A configured server often starts
through a wrapper that execs a different program (measured: a configured `<bin>/notifier
mcp-adapter` runs as `python ... notifier.py mcp-adapter`). A direct child counts as that server
only when both identities verify: its executable is the configured command and the configured
args follow it, or the configured command is a shebang script and the child runs that script's
interpreter, then the script, then the configured args, and it started within a minute of the
agent itself. An argument suffix alone, or a matching executable alone, does not qualify. The
first wording accepted either one, which a cross-family review of the command's pull request
rated a blocker: with the server configured as `python3 server.py`, an unrelated `python3
worker.py` child, and its descendants, passed as the server while doing work.

**Follow-up ruling (2026-10-18, after the command shipped).** A live check of every other session
on the host refused all of them as running background work. Two causes were measured. The two MCP
servers every session registers do not start in the configured form: the Agent Mail notifier is a
bash wrapper whose live process is its exec target, and `npx -y gemini-mcp-tool` runs with a
rewritten process title and a `node` child. And the transcript reader refuses any transcript over
8 MiB, while long-lived sessions have transcripts of hundreds of megabytes, so no old session can
be proved free of background launches. The host's chief-of-staff session (an AI decider, not the
operator) ruled for the MCP half: an install-generated allowlist of exact verified runtime shapes.
The install writes the entries from the verified installed server configuration plus the measured
runtime forms. A child counts as a server only when its executable or script identity and its
complete argument shape match an entry together, it is a direct child of the agent, and it started
within 60 seconds of it. A version change or an unreadable identity refuses with a specific
diagnostic until the entries are regenerated. There are no hand-kept host lists, and a child is
never learned from the live process table. Counting direct children by birth time alone was
rejected: it cannot show server identity, and the transcript gate only sees launches that carry
task identifiers, so an unrecorded or shell-detached worker would pass. The transcript half needs
no ruling, because the plan already requires reading from the end in bounded chunks; the
implementation must scan the whole history in a stream instead of refusing on size, without
weakening the gate. Regressions accept both measured forms and their subtrees, and reject an
early unrelated `python3 worker.py`, a suffix lookalike, late or unknown roots, probe failures and
unfinished transcript tasks. D-11's completion gate still stands, and no live proof or rollout
runs until every gate passes.

---

<a id="d-4"></a>

#### D-4: The context gate — ✅ Resolved by Opus orchestrator

**Context.** The ask: "either be at auto-compaction ... or under 20% context window (should be
configurable %)". The research gives the formula and warns that usage is null right after a
compaction.

##### (a) Pass when either holds; compute the percentage in the package

- Just auto-compacted: the latest `compact_boundary` record has `compactMetadata.trigger` `auto`,
  and at most `compaction_fresh_turns` assistant turns follow it. A manual compaction, such as
  one the pre-step's `/save-state` leads to, does not satisfy this arm; the session then passes
  only through the threshold arm, which a fresh compaction normally meets.
- Under threshold: the latest main-chain `usage` gives
  `input_tokens + cache_creation_input_tokens + cache_read_input_tokens`, divided by the model's
  window (from the model id, or `context_window_tokens`), is at or below `context_threshold_pct`.
- When no usage record follows the latest `compact_boundary`, the threshold arm uses that
  boundary's `compactMetadata.postTokens` as the current context, never zero percent. Measured: a
  session compacted at the prompt recorded `postTokens: 15397` and no usage afterwards. This is
  how a session the pre-step compacted passes, since its compaction is manual.

**Pros:**

- Needs no private tool, so it works on any host.
- Both arms of the ask are kept and the threshold is configurable.

**Cons:**

- The window for a model the table does not know is a guess unless configured.

##### (b) Call an operator-supplied context command

**Pros:**

- Reuses an existing tool where one exists.

**Cons:**

- The public package would have no context gate without it.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) Pass when either holds; compute the percentage in the package
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-4; decision-topic=restart-context-gate; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=the context gate passes just after an auto-compaction or at or below a configurable percentage, default 20; applicability=scope:restart-session; outcome-id=compaction-or-threshold; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps both arms and the default. The Con is mitigated by failing the gate, not passing it,
when the model is not in the table and `context_window_tokens` is not set in the restart
settings, which routes the session to the pre-step rather than restarting it on a guess. The
operator sets `context_window_tokens` to the model's window, or the package's model table is
extended, before such a session can restart. A live check showed the consequence: because a
manual compaction passes only through the threshold arm, a session on a model the table lacks
stays refused even after the pre-step compacts it, until the override is set. An earlier draft
assumed the smallest table window instead. A review of the command's pull request rejected that
guess, since a model with a smaller real window would pass on it, and a refused restart costs
only a later retry.

---

<a id="d-5"></a>

#### D-5: How the pre-step reaches the shared injection library — ✅ Resolved by Opus orchestrator

**Context.** The ask names the shared prompt-injection library for `/save-state`. That library is
private, and this package is public, so it cannot import it by name.

##### (a) A configured injection command in `restart-session.d/inject.toml`, installed by the private harness

**Pros:**

- The pre-step uses the shared library on every host that has it, through its own CLI and its
  readiness, landing and verification checks.
- Follows the existing `migrate-session.d` precedent for reaching private tooling.

**Cons:**

- A host without the drop-in file has no pre-step, so a session over the threshold is refused.
- Needs a change in the private harness to write the file at install.

##### (b) Type `/save-state` with `tmux send-keys` from this package

**Pros:**

- No configuration.

**Cons:**

- Replaces the shared library the ask names, and loses its landing checks.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) A configured injection command in `restart-session.d/inject.toml`, installed by the private harness
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-5; decision-topic=pre-step-injection-route; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=the save-state pre-step and the exit fallback inject through the shared library via a configured command; applicability=scope:restart-session; outcome-id=configured-injector; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(b) would drop the named library, so (a). The first Con is the documented behaviour on a host
without the harness, and the refusal says why. The second is task T-03b, which lands through its
own PR in the harness repository and writes the file idempotently on every install.

---

<a id="d-6"></a>

#### D-6: Command shape and short flags — ✅ Resolved by Opus orchestrator

**Context.** The ask suggests `ai --restart-session` "and whatever short option flag would be
available". The repo requires a short and a long form for every option. Top-level short options
in use: `-h`, `-V`. On `ai c`: `-h -r -o -b -n -s -W -D -q -v -d -F -k -H -R -m -p`.

##### (a) `-X/--restart-session [TARGET]` and `-Y/--restart-check [TARGET]`, on the top level and on `ai c`

`--restart-check` runs every gate and trigger, acts on nothing, and prints the verdict. The
automatic evaluator is the hidden internal command `ai internal restart-auto <tmux session>`.

**Pros:**

- Both letters are free in both scopes, so the same flag works in both places the ask uses it.
- A check mode lets the rollout and the operator see why a session would be refused.

**Cons:**

- Neither letter is a mnemonic.

##### (b) A subcommand `ai restart-session`

**Pros:**

- Conventional click shape.

**Cons:**

- Not the option form the ask names, and it cannot ride on `ai c N -p P`.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) `-X/--restart-session [TARGET]` and `-Y/--restart-check [TARGET]`, on the top level and on `ai c`
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-6; decision-topic=restart-cli-shape; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=the command is the option -X/--restart-session with optional value, plus -Y/--restart-check; applicability=scope:restart-session; outcome-id=x-and-y-flags; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) is the option form the ask names. The Con is mitigated by the help text and the README entry.

---

<a id="d-7"></a>

#### D-7: What runs the automatic triggers — ✅ Resolved by Opus orchestrator

**Context.** Child .4 asks for event-driven wiring "where possible (hook/supervisor), not cron".
A lost Remote Control connection produces no Claude Code event, so some periodic look is
unavoidable.

##### (a) The pane's own supervisor, through the heartbeat it already runs

The supervisor's 30 s heartbeat already calls `ai internal publish-heartbeat`, which runs the
installed package. That call starts `ai internal restart-auto <tmux session>` detached when
`auto_interval_seconds` have passed since the last evaluation of that session. The evaluator
checks the triggers, and when one holds it runs the same command path as `--restart-session`,
including the pre-step.

**Pros:**

- No new scheduler, and nothing to install in Claude Code's settings.
- New code reaches running sessions on the next `ai update`, because the heartbeat runs the
  installed package rather than code baked into the session script.
- Each supervisor evaluates only its own session, so a host-wide sweep never happens by accident.

**Cons:**

- Detection lags by up to `auto_interval_seconds`.

##### (b) Claude Code `Stop` and `SessionStart(compact)` hooks

**Pros:**

- Fires at the exact moment a turn ends or a compaction finishes.

**Cons:**

- Hooks live in Claude Code's settings, which this package does not own.
- An idle session whose connection drops fires no hook at all, so (a) is still needed.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) The pane's own supervisor, through the heartbeat it already runs
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-7; decision-topic=auto-trigger-runner; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=each supervisor evaluates its own session from its heartbeat on a configurable interval; applicability=scope:restart-session; outcome-id=supervisor-heartbeat; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(b) cannot catch the main failure. The lag Con is accepted at a 10-minute default and is
configurable down to the heartbeat's 30 s.

---

<a id="d-8"></a>

#### D-8: Trigger definitions — ✅ Resolved by Opus orchestrator

**Context.** The ask names two triggers: the update notice, and `/rc` no longer "de facto
connected and visible" from the mobile app or to peers under the expected title. The research
found the notice lives only in memory, and found no probe on the session's host that proves
mobile visibility.

##### (a) Version comparison for trigger 1; positive reachability failure for trigger 2

- Trigger 1: the registry `version` is older than the installed version, with a verified installed
  version source for the platform. The footer text `Update installed · Restart to apply` also
  counts. An unreadable version is unknown, not an update.
- Trigger 2: the research probe establishes `UNREACHABLE`: a positively failed local socket or
  complete listing, null bridge id, wrong expected user title, or a fresh, complete remote
  observer listing that establishes absence or wrong identity/title. A process-namespace or
  probe-access failure is `UNKNOWN`, never proof that the target is unreachable, and so is a remote
  listing that carries the "sessions beyond the first pages are missing" notice (research doc
  section 3: stale registrations can push a live session past the fetched pages).
- `LOCAL_ONLY` and `UNKNOWN` never trigger, regardless of duration. Timers schedule probes and
  enforce cooldown; elapsed time does not establish a connectivity failure.
- A trigger only proposes a restart. Every prerequisite and gate still applies, including
  activation, the exact-conversation pin of D-10, the lock, D-3 and D-4, with the pre-step when the
  context gate fails.

**Pros:**

- Uses positive evidence for each trigger and preserves the ask's condition for automation.
- An observer can detect the case where local registration looks healthy but peers miss it.

**Cons:**

- Without a working remote observer, remote-only failures may remain undetected.

##### (b) Footer text for trigger 1; local tier only for trigger 2

**Pros:**

- Smaller.

**Cons:**

- Misses the case the ask describes, where `/rc` says connected and peers cannot find it.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) Version comparison for trigger 1; positive reachability failure for trigger 2
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-8; decision-topic=auto-trigger-definitions; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=trigger on positive update or reachability-failure evidence, and never on unknown or local-only verdicts; applicability=scope:restart-session; outcome-id=positive-evidence-triggers; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Round 1 of the doc audit found that the first version's age bound restarted a healthy session
only because nobody had observed it, which the ask rules out: the automatic restart happens only
when a trigger is detected. (a) is the corrected definition and keeps that condition. (b) misses
the failure where `/rc` reports connected while peers miss the session. The Con of (a), that a
failure only the mobile app shows goes undetected without an observer, is mitigated by the
observer hook, by naming the unobserved surface in every restart report, and by D-11, which puts
the remaining gap to the operator.

---

<a id="d-9"></a>

#### D-9: Coexisting with the harness's update-restart pass — ✅ Resolved by Opus orchestrator

**Context.** On hosts with the private harness, an update-restart pass already restarts idle
sessions onto an installed update by injecting `/exit`. Two restarters could act on one session
at the same moment.

##### (a) One per-session lock and cooldown inside this command, honoured by the harness pass

Both actors must atomically acquire the same exclusive OS-backed lock at
`<state dir>/restart-session/<tmux session>.lock` before revalidation, injection or signalling.
They retain ownership through any pre-step, the action and the replacement verification or failure.
Checking lock-file existence or observing that it is unlocked does not grant ownership.
The lock file is stable and is never unlinked/replaced while contenders may use it. Both actors
read and atomically update a separate durable cooldown/result file under the lock, recording
`last_restart` when action is attempted even if verification fails. A contender that cannot
acquire ownership or finds cooldown active refuses without injecting or signalling. Both use
the same canonical session key and state directory. A detached helper owns the lock itself;
the caller's lock must not disappear while its helper acts.

**Pros:**

- Both restarters keep working, and they can never act on one session together.

**Cons:**

- A second small change in the private harness.

##### (b) Turn the harness pass off

**Pros:**

- No race.

**Cons:**

- Loses its extra gates (pending wake-ups, context-supervisor work in flight) for no gain.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) One per-session lock and cooldown inside this command, honoured by the harness pass
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-9; decision-topic=restarter-coexistence; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=the restart command holds a per-session lock and cooldown that the harness update-restart pass honours; applicability=scope:restart-session; outcome-id=shared-lock; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps both. The Con is task T-04b, landed through its own harness PR alongside T-03b.

---

<a id="d-10"></a>

#### D-10: Making sure the relaunch resumes the same conversation — ✅ Resolved by Opus orchestrator

**Context.** The supervisor resolves mutable titles again on every launch. A pre-check followed
by a post-launch UUID comparison cannot prevent a newer same-title conversation from running.
The running supervisor need not implement a new pre-signal acknowledgement: it already starts a
replaceable child from the stable script after the old child exits. This compatibility claim
must be proven against the running version, not inferred from the installed package alone.

##### (a) Prepare the replacement child and pin the exact conversation through launch

Under D-9's lock, read the existing stable script before changing it, capture its metadata and
verify the running supervisor/child version supports the existing stable-child reload path.
Atomically replace the stable script using `_write_launch_script_if_changed`; never rewrite the
inode a shell is executing. Verify the installed script's digest and that the old child's
post-agent path must exit to the supervisor before another `run_agent` call. If that route cannot
be established for this running version, refuse with `supervisor-upgrade-required` before either
restart mechanism; do not kill the supervisor or respawn the pane to bypass the refusal.

Before acting, durably publish a per-pane restart request containing the exact UUID and transcript
path, canonical cwd/title, tmux identity, supervisor generation, old-child pid/start identity and
request id. Revalidate the request, script identity and all gates immediately before the action.
The prepared child checks this request before any title resolver or prompt-file consumption. It
validates generation/ownership and the old child's exit, then uses `--resume <exact UUID> --name
<title>` in both prompt and no-prompt launch branches. No title lookup or fresh-conversation
fallback is permitted for a requested restart, including when validation or `--resume` fails.
A malformed, expired, stale-generation or missing-transcript request blocks agent launch and
records a failure. The request remains a durable fence through replacement verification or
failure; it is not consumed by a resolver query or silently discarded by a failed launch. The
lock owner finalizes it after success; on failure it retains a blocking result until explicit
operator recovery validates the target and clears the request. Cooldown expiry cannot clear it.

**Pros:**

- The UUID is fixed before action, so a newer same-title transcript cannot win the relaunch.
- Existing supervisors that support replaceable children can load the prepared child without
  being replaced themselves or requiring a new acknowledgement before the first restart.

**Cons:**

- Requires a child-script change and compatibility coverage for the running versions.
- Unknown or incompatible running versions must refuse rather than receive an unsafe restart.

##### (b) Check the title resolver before the signal and compare UUIDs afterwards

**Pros:**

- Requires no child-script change.

**Cons:**

- A newer same-title transcript between check and launch can run the wrong conversation.
  Detecting the mismatch afterwards does not undo that launch.

##### Recommendation

> **Decision:** ✅ Resolved by Opus orchestrator — (a) Prepare the replacement child and pin the exact conversation through launch
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=architect -->
<!-- decision-lineage: decision-id=D-10; decision-topic=resume-target-safety; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=a requested restart pins the exact conversation id through the prepared child launch with no title or fresh fallback; applicability=scope:restart-session; outcome-id=pinned-child-launch; relation=different-question; related-decision-id=; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

Audit round 3 showed that the pre-check of the coordinator's earlier option, now (b), leaves a
window in which a newer same-title transcript can run, and that the running supervisor already
re-reads its stable child script on every child launch, so pinning needs no supervisor change and
does not reopen N-1. The coordinator adopts (a) on that evidence.

Use (a) to restore the existing same-conversation safety requirement. Its compatibility cost is
covered by AC-5.7: exercise the pre-feature supervisor with its old child and a refreshed stable
script, then prove the first restart uses the pin without a pane/supervisor replacement. The
running supervisor's stable-child reload is reused, not changed. Unsupported versions remain
reported rollout blockers requiring a separately reviewed migration, not silently skipped
successes. Each running host is certified compatible by AC-5.7 before its rollout.

---

<a id="d-11"></a>

#### D-11: Restarting for a failure no probe on the host can see — `⏳ PENDING (human)`

**Context.** The ask's second trigger is a session no longer "de facto connected and visible"
from the mobile app or to other sessions under its expected title. The research found no way for
a process on the session's host to see what the mobile app lists, and the headless `ListAgents`
view there shows only local peers. D-8 detects every failure a probe can observe. A failure that
only the mobile app would show stays undetected unless an observer on another host is configured.
Leaving that gap open would narrow an explicit trigger, so it goes to the operator.

##### (a) Detect only what a probe observes; the operator restarts by hand when the app shows a problem

**Pros:**

- Never restarts a healthy session, matching "doesn't necessary auto-restart unless it detects".
- `ai -X <title>` from any shell, or `ai -X` inside the session, covers the case in one command.

**Cons:**

- A session the app cannot see, while every host-side probe passes, stays that way until
  someone notices.

##### (b) Also restart an idle session whose reachability has gone unobserved for N hours

**Pros:**

- Bounds how long an app-only failure can last, at the price of a resume.

**Cons:**

- Restarts healthy sessions about once per N hours, which the audit read as contrary to the ask.

##### (c) Configure a cross-host observer on each machine host group

**Pros:**

- Turns part of the gap into a detected trigger with positive evidence.

**Cons:**

- Needs a command on the other host that lists sessions as that host sees them, which does not
  exist yet, and it still does not observe the mobile app itself.

##### Recommendation

> **Decision:** `PENDING` — recommendation (a) now, with (c) added once a cross-host listing exists
<!-- decision-record: chosen-option=PENDING; ai-family=N/A; ai-model=N/A; ai-effort=N/A; ai-profile=N/A -->
<!-- decision-lineage: decision-id=D-11; decision-topic=undetectable-reachability-gap; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=how to handle a reachability failure that no probe on the host can observe; applicability=scope:restart-session; outcome-id=pending; relation=different-question; related-decision-id=D-8; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

D-11 blocks completion of the visibility requirement, plan sign-off and epic closure until
evidence satisfies the requirement or the operator explicitly approves a re-scope in the Approval
Log. The recommendation is not authorization to ship a narrowed trigger. Implementation and
local testing can proceed, but rollout cannot claim full reachability from local evidence alone.
Option (b) would broaden the trigger beyond positive evidence and also needs an explicit owner
decision; no age-only restart is authorized. Reports retain separate local, peer, message-delivery
and mobile verdicts, and missing observations stay pending.

---

<a id="d-12"></a>

#### D-12: What decides a safe boundary for a health recycle — ✅ Resolved by the Linux laptop's chief (Opus)

**Context.** A health trigger fires on numbers, not on a moment the session chose. The owner also
wants a session-initiated clean exit at a safe boundary. Something has to say that the session is
at a boundary where a recycle loses nothing. Today D-3 and D-4 decide it from outside: registry
status, the transcript, the descendant list and the context gate, re-checked immediately before the
signal. The pane's own update banner is a separate, weaker signal. Serves the health work
: the choice decides whether a recycle can ever act on evidence the session itself
could get wrong.

##### (a) The supervisor's outside recheck decides; the banner and the session's own request are trigger signals only

**Pros:**

- One authority, already built and tested (D-3, D-4, D-9, D-10), and it fails closed on unknown.
- A session that wants to exit at a boundary only writes a request the supervisor then checks, so a
  wrong self-report cannot cause a recycle.
- No new evidence class to certify.

**Cons:**

- A session that is at a boundary but whose transcript the gates cannot prove refuses and waits for
  the next interval.
- A session-initiated exit takes the same path and latency as a metric trigger.

##### (b) The pane banner or the session's own statement decides

**Pros:**

- Fastest path to a recycle.

**Cons:**

- A banner is text in a pane, and a session can be wrong about its own background work, which is
  the failure D-3 exists to prevent.
- Introduces a second authority beside the guarded path, which the owner ruled out.

##### (c) Both must agree

**Pros:**

- A self-report adds a second opinion to the outside recheck.

**Cons:**

- The outside recheck already has every veto, so the self-report only adds a way to refuse, and
  one more evidence source to keep correct.

##### Recommendation

> **Decision:** ✅ Resolved by the Linux laptop's chief (Opus), 2026-12-05T01:08Z — (a) The supervisor's outside recheck decides; the banner and the session's own request are trigger signals only
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=claude-opus-5-5; ai-effort=medium; ai-profile=interactive -->
<!-- decision-lineage: decision-id=D-12; decision-topic=health-recycle-safe-boundary; governs=plan:ai-cli-nyz8-restart-idle-sessions-plan; normalized-proposition=the supervisor outside recheck is the only authority for a health recycle boundary, and a session or banner signal only triggers it; applicability=scope:restart-session; outcome-id=outside-recheck-only; relation=different-question; related-decision-id=D-3; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

(a) keeps the one authority the owner asked for and mitigates both Cons by design: a refusal costs
only a later retry, and the same gates serve both entry points. Anything that acts, including a
session-initiated exit, waits for the outside recheck and never acts on a banner or a
self-report alone. Ruled by the Linux laptop's chief session (an AI decider, not the operator); the
Sonnet-driven session that drafted D-12 escalated it as the tier floor requires.

---

## Open Questions

1. Does the mobile app's Code tab list a session whose registry carries a `bridgeSessionId`
   after a `--resume` relaunch under the title passed with `--name`? The rollout observes this
   on real sessions and records the answer in the research doc; no API exists to check it from
   the host.
2. Resolved (the Linux laptop's chief, 2026-12-05T01:08Z): the `auto` default is reconciled in the doc, not
   the code. `auto = false` in `RESTART_SESSION_DEFAULTS` is the safe default and matches
   observe-first; the Configuration table and Overview now say so. Health sampling has its own
   `mode` switch.

<!-- /doc:region name="overview" -->

<!-- doc:region name="decisions" kind="replaceable" -->

<!-- Decisions are recorded in the overview region above, beside the configuration they govern. -->

<!-- /doc:region name="decisions" -->

<!-- doc:region name="task_breakdown" kind="replaceable" -->

## Task Breakdown

### T-01: Research

Done in [the research doc](../research/claude-code-session-identity-and-reachability.md).

- [x] AC-1.1 The research doc records, with evidence, how Remote Control and `ListAgents` identify
  a session.
- [x] AC-1.2 The research doc names the probe that tells true reachability apart from the `/rc`
  status screen, and its limits.

### T-02: The restart command

Implements D-1, D-2, D-3, D-4, D-6, D-10 and the lock half of D-9. New module
`src/ai_cli/session_restart.py`, options wired in `src/ai_cli/main.py`, the `[restart_session]`
section in `src/ai_cli/config.py`, the pinned-restart child path in
`src/ai_cli/session_script.py`, tests in `tests/test_session_restart.py`, a README section.

- [ ] AC-2.1 When `ai -X <TARGET>` names a custom title, a Claude Code session id or a tmux session
  that matches exactly one live registry record, the command shall act on that session only.
- [ ] AC-2.2 When `ai c N [-R] -p P -X` is given with no value, the command shall target the session
  `ai c N [-R] -p P` would attach to, and shall not launch a new one.
- [ ] AC-2.3 When `ai -X` is run with no value inside a managed pane, the command shall start a
  detached copy that waits for that session to become idle, return 0 at once, and the copy shall
  then apply every gate.
- [ ] AC-2.4 If the target matches no live registry record, matches more than one, has a dead pid
  or a pid whose start time differs from `procStart`, or sits in a pane whose start command is not
  the `ai c` session script, then the command shall exit non-zero, name the reason, and signal
  nothing.
- [ ] AC-2.5 If the registry `status` is not `idle`, or has been `idle` for less than
  `settle_seconds`, or the transcript shows an unfinished turn, then the command shall refuse
  with reason `busy` and signal nothing.
- [ ] AC-2.6 If any background-work signal of D-3 is positive or cannot be read, then the command
  shall refuse with reason `background-work` and signal nothing.
- [ ] AC-2.7 If the context gate of D-4 fails and the pre-step cannot run or does not complete,
  then the command shall refuse with reason `context` and signal nothing; the threshold shall be
  read from the config file on that call. For window selection, `context_window_tokens` wins;
  otherwise the latest main-chain assistant usage row's matching `requestedModel` shall take
  precedence: `[1m]` selects 1,000,000 for known non-haiku models, and an untagged request selects
  the base table window (200,000 for known models), even when `message.model` has `[1m]`.
  Bases shall strip everything from the first `[` onward, everything through the last
  `anthropic.` prefix, then a trailing Bedrock `-v<digits>:<digits>` version; table lookups shall
  use the stripped base while preserving existing raw-id lookups. A malformed request (not a
  string matching `^[A-Za-z0-9._:/@-]+(\[1m\])?$`) or mismatched request shall be ignored: fall
  back to a `[1m]` suffix on `message.model` (known non-haiku models only), then the model table.
  Unknown windows shall still refuse without an override; no settings file shall be read to
  infer the window. Tests shall cover both override directions, matching and untagged requests,
  malformed and mismatched requests, provider and Bedrock ids, haiku and model switches.
- [ ] AC-2.8 When every prerequisite and gate passes under the lock, the command shall re-check
  them, send `SIGTERM` to the one verified pid (and `SIGKILL` to that same pid only after
  `term_grace_seconds` and a fresh start-time match), and wait for a replacement in the same pane
  with the same `sessionId`, the expected `name`, `nameSource` `user` and a non-null
  `bridgeSessionId`, whose messaging socket accepts a passive connection and which a complete
  `claude agents --json` listing shows under the expected title. The command shall run a
  configured observer against the replacement and require fresh, complete, identity-correlated
  peer presence for reachable success. Missing or unknown peer evidence shall return non-zero
  `verification-incomplete`; observed absence or wrong identity shall fail verification. Local
  or bridge failure inside `relaunch_timeout_seconds` shall also exit non-zero. The report shall
  separate local, peer and mobile verdicts, leaving mobile `UNVERIFIED` until independently
  observed during rollout. Tests cover local success with no observer, unknown/failed peer
  evidence and a verified replacement; no incomplete result may be labelled reachable success.
- [ ] AC-2.9 Where `mechanism = "exit"`, or the platform cannot signal the pid, the command shall
  inject `/exit` through the configured injection command instead of signalling; with no injection
  command it shall refuse with reason `no-mechanism`.
- [ ] AC-2.10 While a restart of a session is in progress, or within `cooldown_seconds` of the last
  one, a second `-X` for that session shall refuse with reason `locked` or `cooldown`.
- [ ] AC-2.11 `-Y/--restart-check` shall print every gate and trigger verdict, as text or with
  `--json`, and shall never signal or inject.
- [ ] AC-2.12 The tests drive the CLI entry point with fake registry files, transcripts, tmux and
  process probes, and cover every refusal above plus one full restart; no test signals a real
  process other than one it started itself.
- [ ] AC-2.13 On Windows the kill path is recorded as unsupported in the code and the README; the
  command uses the injection route there or refuses.
- [ ] AC-2.14 If `remoteControlAtStartup` is missing, false or unreadable for the target, then the
  command shall refuse with `rc-activation` before either mechanism and leave every settings file
  unchanged; fixture tests cover each case. Where `require_remote_control` is false, the gate
  passes and the settings files still stay unchanged.
- [ ] AC-2.15 When a restart is requested, the command shall prepare D-10's compatible child
  script and durable request before acting, fencing supervisor generation and old-child birth
  identity. The replacement shall resume the exact UUID in both launch branches, with no title
  lookup or fresh-conversation fallback; invalid requests or failed resume shall block launch.
  If compatibility cannot be proven, it shall refuse with `supervisor-upgrade-required` before
  action. Replacement UUID mismatch shall report `resume-mismatch` and retain the failure fence.
- [ ] AC-2.16 When a restart fails its verification, automatic retries for that conversation shall
  stay suppressed until a passive probe passes or the operator retries by hand; a test shows that
  cooldown expiry alone causes no second restart.
- [ ] AC-2.17 When two restart actors contend, both shall acquire D-9's exclusive lock and hold it
  through verification; tests force simultaneous attempts and a contender arriving during the
  pre-step and during the relaunch, and assert exactly one action and a durable cooldown record.

- [ ] AC-2.18 When a test introduces a newer same-title transcript after the final pre-check,
  both prompt and no-prompt branches shall still launch only the pinned UUID. Tests shall also
  cover missing transcripts, stale requests, changed generation, old-child identity mismatch,
  failed resume and a crash before verification, proving zero title/fresh fallback and retained
  failure fencing. Ordinary launches without a request shall preserve existing resolver behaviour.

- [ ] AC-2.19 When `ai sessions enrol <name>` targets an existing session without a valid
  recipe, it shall prefer a local registry record's launch argv and cwd and the launcher's
  owning-host identity; absent a record, it shall require the pane leader's exact generated
  `c-r-*` script invocation and derive engine, name and flags from that script, cwd from the
  live pane and host from `AI_HOST`. It shall validate with `valid_boot_recipe`, refuse a
  live-pane cwd mismatch or unproven script with the failed check named, print the recipe,
  and persist through registry mutation helpers with `relaunch = "never"`, preserving other
  record fields. An already valid recipe shall be unchanged; `-d/--dry-run` shall print without
  writes. Enrolment shall never signal or send tmux input. Fixture tests shall prove byte-level
  idempotence, refusals, dry runs and an enrolled remote-control session restarting through the
  unchanged activation gate with restored remote control. This criterion adds enrolment only;
  existing restart, save-state and launch behavior is preserved.

### T-03: The save-state pre-step

Implements D-5.

T-03a, this repo:

- [ ] AC-3.1 When the context gate fails, `pre_step` is true and an injection command is configured,
  the command shall inject `/save-state` into the target's pane through it, then wait up to
  `compaction_wait_seconds` for a new `compact_boundary` record in the target's transcript.
- [ ] AC-3.2 When that compaction appears, the command shall wait for `settle_seconds` of `idle`,
  re-run every gate of D-3 and D-4, and restart only if they all pass.
- [ ] AC-3.3 When the injection command reports `QUEUED` with exit code 2, `submitted: true`
  and `landing: "queued"` (matching transcript enqueue evidence), the command shall wait within
  the existing `compaction_wait_seconds` deadline, without retrying injection or signalling.
  A new compaction boundary and AC-3.2's idle interval and gates shall remain required to restart.
  If no new boundary appears before that deadline, the command shall refuse with reason `context`,
  reporting that save-state was queued and never observed to compact, and signal nothing.
  If the injection reports `HELD`, `REFUSED`, `AMBIGUOUS`, `BOUND`, `CORRUPTED`, `DROPPED`, an unknown
  state, an invalid queued result, or any other non-zero exit, then the command shall refuse at
  once with reason `context` and the protocol state and exit code, omitting adapter diagnostics.
  Any other wait timeout shall also refuse with reason `context` and signal nothing.
- [ ] AC-3.4 If background work appears after the compaction, then the command shall refuse with
  reason `background-work`.
- [ ] AC-3.5 When a wait-loop read encounters an unreadable or changing transcript or an unfinished
  background launch, the command shall skip that pass within the existing compaction deadline and
  settle extension, reset the settle interval to require readable evidence with every launch
  finished, and name an unreadable transcript or unfinished background launch on the last pass
  in the existing timeout detail (including the queued variant), without retrying injection or
  signalling; pre-injection reads, the final assessment and every other gate shall retain their
  immediate refusals.

T-03b, private harness repository, its own PR:

- [ ] AC-3.6 The harness install writes `<ai-cli-utils config dir>/restart-session.d/inject.toml`
  naming its prompt-injection CLI with an argv that types the given slash command into the given
  pane and returns its outcome, and a second install leaves the file unchanged.
- [ ] AC-3.7 The injection library accepts `/save-state` and `/exit` for this use case, and its
  `/exit` route keeps the session when Claude Code reports background work.

### T-04: Automatic triggers

Implements D-7, D-8 and the harness half of D-9.

T-04a, this repo:

- [ ] AC-4.1 When `ai internal publish-heartbeat` runs for a session, `auto` is true and
  `auto_interval_seconds` have passed since that session's last evaluation, it shall start
  `ai internal restart-auto <tmux session>` detached and return without waiting.
- [ ] AC-4.2 When trigger 1 or trigger 2 of D-8 holds, the evaluator shall run the `-X` path for
  that session, pre-step included; when neither holds it shall do nothing and record why.
- [ ] AC-4.3 If `auto` is false, then the heartbeat shall start no evaluator.
- [ ] AC-4.4 Each evaluation shall append one line to `<state dir>/restart-session/auto.log` with
  the session, the trigger verdicts and the outcome.
- [ ] AC-4.5 The tests shall cover each positive trigger alone, neither trigger, a failing gate,
  interval throttle, and old `LOCAL_ONLY`/`UNKNOWN` verdicts producing no action. Observer timeout,
  malformed/truncated listings and non-zero exit shall remain unknown, not absence evidence.

T-04b, private harness repository, its own PR:

- [ ] AC-4.6 When the external update-restart pass considers a session, it shall atomically acquire
  the same exclusive lock as the command and retain it through revalidation, injection and
  replacement verification, reading/updating cooldown under ownership as D-9 specifies. Failed
  acquisition or active cooldown shall skip without action and log why. A controlled-interleaving
  integration test shall prove it cannot inject after the command acquires ownership. Automatic
  mode rollout is blocked until both actors use this protocol; a check-only adapter is insufficient.

### T-05: Rollout

- [ ] AC-5.1 After T-02 to T-04 merge, the package is reinstalled on `host-a` and the harness
  installed, so `ai -X --help` works and `restart-session.d/inject.toml` exists.
- [ ] AC-5.2 `ai -X <title>` runs for every live session on `host-a` except the launching session
  and any session already known to be running work; each result is one line:
  locally restarted with separate peer/mobile verdicts, refused and why, or skipped and why.
  Unverified peer evidence shall return non-zero `verification-incomplete`, never reachable success.
- [ ] AC-5.3 Each restarted session is checked afterwards for its title in `ListAgents`, its
  `bridgeSessionId`, and its running version.
- [ ] AC-5.4 The operator's session on `host-b` is sent the instruction to update, install and run
  the same command for its own host's sessions.
- [ ] AC-5.5 For each restarted session the rollout records its title in a complete local
  `ListAgents` listing, its `bridgeSessionId` and running version, and a fresh complete cross-host
  observer verdict tied to the replacement identity. An independent peer shall also exercise
  SendMessage to the replacement using a benign correlation token and record confirmed receipt
  and reply, not merely local socket acceptance. The operator shall record the mobile Code-tab
  title and successful connection per session. Missing peer/message/mobile observations remain
  pending, never inferred from a bridge id; D-11 gates completion if mobile evidence is unavailable.
- [ ] AC-5.6 The rollout records, for every task PR, its merge and content proof on the target,
  the main-tree sync, and the worktree reap verdict verbatim.

- [ ] AC-5.7 Before rollout, a fixture test shall run a pre-feature supervisor and old child,
  prepare the new stable child script atomically while the old agent is idle, and complete the
  first pinned restart without replacing the pane or supervisor. The test shall introduce a
  same-title competitor after pre-check and assert that only the original UUID reaches the fake
  agent, in both launch branches. Unknown running versions shall refuse before action and be
  recorded as migration blockers; tests shall prove no supervisor signal or pane respawn occurs.
  Before any pre-step injection and again in the final assessment before signalling, the
  restart shall check read-only that the local registry record exists, its boot recipe passes
  `valid_boot_recipe`, and the registry file, directory and existing lock are usable for a
  supervisor generation. Missing records, missing or invalid recipes, and unavailable
  generation storage shall refuse with `no-boot-recipe`, inject and signal nothing, and leave
  the old agent alive. The check shall leave registry bytes unchanged and write no generation;
  it shall never adopt or synthesize records. Valid recipes shall retain the existing restart
  behaviour. Tests shall also remove a recipe after pre-check and prove final refusal.
  When a refreshed legacy child cannot acquire a generation, it shall persist a per-session
  consecutive-failure counter in the existing state directory and sleep before exit 76 with
  delays doubling from 1 second to a 30-second cap. Success shall reset the counter. Failure 20
  shall print one line naming the session and generation failure and saying it is not retrying,
  then park in one-second waits without exiting. SIGTERM and Ctrl+C shall end the parked child
  with statuses 143 and 130 respectively; an old supervisor may relaunch it, but a subsequent
  failed acquisition shall park again using the retained counter. A supervisor-provided
  `AI_CLI_RUN_GENERATION` shall bypass this block. Fragment tests shall stub `ai` and sleep,
  prove the delays, reset, park and signal response, and never reach a real agent or registry.
  The `_begin` command shall report the underlying exception while retaining exit status 1
  and empty stdout on failure, and generation-only stdout on success.

### T-06: Feedback delivery

Owner: the launching session, with delivery tracked here even when its report lives elsewhere.
No receipt is asserted by this plan. This fix pass prepares the specification only; it sends no
feedback, issues or comments. Execution uses the reporting workflow requested in A002 and records
route-specific outcomes for the Remote Control discovery defect: `/rc` can claim connected while
the mobile Code tab or ListAgents/SendMessage cannot find or reach the session under its expected
custom title. A002 pre-approves this reporting. Remote Control reporting does not require reconfirmation.
Any prompt-cutoff work is separate and cannot substitute for these delivery obligations.

- [ ] AC-6.1 When preparing the requested report, the owner shall use the requested reporting
  workflow to describe the Remote Control discovery defect, including false connected status,
  mobile Code-tab access, ListAgents/SendMessage visibility and expected-title mismatches, record
  reproduction evidence and probe limits, and link the report from the epic after privacy review.
- [ ] AC-6.2 When submitting the Remote Control discovery defect via SendFeedback, the owner shall
  record its actual submission outcome and receipt; locally queued feedback remains pending until
  confirmed, not delivered.
- [ ] AC-6.3 When filing the public GitHub issue for the Remote Control discovery defect, the owner
  shall record the issue URL and confirm that the filed content concerns that defect; a draft is
  not delivery.
- [ ] AC-6.4 When searching for issues related to the Remote Control discovery defect, the owner
  shall record related-issue search results and relevance, then post appropriate comments linking
  to the filed issue and record each comment's URL; if no comment is appropriate, it shall
  record the evidence and reason rather than post unrelated comments.
- [ ] AC-6.5 While any requested delivery route is pending or blocked, epic closure shall remain
  blocked and the owner shall record the blocker and next action. Existing work can satisfy these
  ACs only with matching report/submission/issue/comment receipts. Dropping a route requires an
  explicit operator re-scope in the Approval Log; no completion is inferred from another owner.

### T-07: Metric-triggered health recycling

Implements [Session health recycling](#session-health-recycling). T-07a is the
observe phase and ships first. T-07b (canary) and T-07c (measured rollout) are separate PRs that
each wait for the Approval Log entry the phase requires.

T-07a, this repo, observe only:

- [ ] AC-7.1 The sampler shall read tree RSS and swap from `/proc/<pid>/status`, windowed CPU
  from `/proc/<pid>/stat` deltas, connect latency and host pressure, and shall read no
  environment block, command line or transcript text for them. A test patches the readers and
  fails if any of those paths is opened.
- [ ] AC-7.2 If a metric cannot be read, then its trigger state shall be `UNKNOWN`, shall not
  assert, and `would_recycle` shall be false. Tests cover a missing `/proc`, a vanished pid and a
  malformed file.
- [ ] AC-7.3 When a metric stays at or above its threshold for `assert_samples` consecutive
  samples, its trigger shall assert, and it shall clear only at or below `clear_ratio` times the
  threshold. A test drives a series that oscillates around the threshold and asserts exactly one
  assert and no flapping.
- [ ] AC-7.4 Age plus idle CPU shall propose a restart only when both hold, and idle CPU alone
  shall never propose one. Tests cover each alone and both together.
- [ ] AC-7.5 While `mode` is `observe` or `off`, no code path shall reach `restart()`, send a
  signal or inject a command. A test replaces both with failing fakes and runs a full evaluation
  with every trigger asserted.
- [ ] AC-7.6 When `mode` is not `off`, the heartbeat shall schedule one evaluation per
  `auto_interval_seconds` with `auto` false, reserving the interval under the session lock so two
  heartbeats spawn one evaluator. With `mode = "off"` and `auto` false it shall start none.
- [ ] AC-7.7 Each evaluation shall append one line to `health.log` with the fields in the
  observe record, and the line shall contain no text from the session's environment, command line
  or transcript. A test greps the line for a planted marker in each of those.
- [ ] AC-7.8 An invalid `[restart_session.health]` value shall set `mode` to `off` for that call
  and never raise into the heartbeat. A table-driven test covers every key's wrong type and range.
- [ ] AC-7.9 Sessions in `never_sessions`, and any session without a registry record under an
  `ai c` supervisor, shall log `never-session` or `unsupported-client` and never propose.
- [ ] AC-7.10 The observe phase shall be validated natively: on the Linux laptop and on the ec2 host, the
  installed package runs for 48 hours with `mode = "observe"`, `health.log` lines exist for every
  eligible session, no signal or injection occurred, and the report carries the before snapshot, the
  deployed version and the refusal-reason counts.

T-07b, this repo, canary, after the Approval Log records the chiefs' agreement:

- [ ] AC-7.11 Where `mode` is `act`, only a session in `canary_sessions` may enter `restart()`
  (until `measured_rollout`), and every other session shall log `not-canary`.
- [ ] AC-7.12 When the host pressure gate is exceeded at proposal time or again immediately before
  the signal, the recycle shall refuse with `pressure` and signal nothing.
- [ ] AC-7.13 The stagger limits shall hold across sessions on one host under the host lock: tests
  start several evaluators at once and assert at most `max_concurrent` in flight, `min_gap_seconds`
  between actions and `max_per_hour` per hour.
- [ ] AC-7.14 When the same trigger asserts again within `no_benefit_window_seconds` of a health
  recycle, the evaluator shall record `no-benefit` and propose nothing for that session.
- [ ] AC-7.15 A health recycle shall keep the session's transcript, session id, tmux session and
  pane (the AC-2.8 identity checks), run the `/save-state` pre-step first, and never convert a
  session to background, fork it or signal it with `SIGKILL` before `term_grace_seconds`. After a
  manual exit (Ctrl+C stop window, `/exit` typed by the operator, exit 77 or 79) the next evaluation
  shall not relaunch it; a test runs one tick after each.
- [ ] AC-7.16 Setting `mode = "observe"` shall stop all further proposals on the next evaluation
  without interrupting a recycle already holding its lock; a test shows both.
- [ ] AC-7.17 The canary shall be one recycle observed end to end, with the before and after
  tree RSS and swap recorded, before T-07c opens.

T-07c, this repo, measured rollout: `measured_rollout` per host, with the AC-7.12 to AC-7.16 tests
re-run against the deployed version and the report fields above recorded per host.

## Verification

- Specification regression guard: `uv run --no-sync pytest -q -n 0 tests/test_restart_plan_contract.py`
  checks the three restored contracts; this is not runtime feature certification. Implementation
  tests for the interleaving and pre-feature supervisor remain required by AC-2.18 and AC-5.7.
- The repository gate: `ruff format --check src/ tests/ scripts/`, `ruff check src/ tests/ scripts/`,
  `pytest`.
- One live end-to-end restart before the rollout: a disposable `ai c` session started for the
  purpose, with activation enabled, idle and below the context threshold, allowed to reach
  `min_uptime_seconds` before `ai -X <title>`; separately verify refusal below that minimum. The
  output shows the pid change in the same pane, the supervisor relaunch, the title in
  local and remote `ListAgents`, and a non-null `bridgeSessionId`. Record mobile observation
  separately per AC-5.5. A second run inside `cooldown_seconds` refuses.
- One live refusal: the same session given a long-running background shell, then `ai -Y` shows
  `background-work`.

Audit backlog and the AC that covers each finding:

| Finding | Covered by |
|---|---|
| DV-1 (no Remote Control at startup) | AC-2.14 |
| F-1 (lock checked, not owned) | D-9, AC-2.17, AC-4.6 |
| F-2 and N-1 (relaunch picks another conversation; running supervisors) | D-10, AC-2.15, AC-2.18, AC-5.7 |
| JA-1 (restart of a healthy unobserved session) | D-8, AC-4.5; the remaining gap is D-11 |
| JA-2 (feedback and issue delivery) | T-06, AC-6.1 to AC-6.5; receipts pending |
| JA-3 (local registration claimed as reachability) | AC-2.8, AC-5.2, AC-5.5; D-11 completion gate |
| IC-1 (fresh test session refused by the uptime gate) | Verification above |

## Risks

| Risk | Mitigation |
|---|---|
| A restart drops a background shell or subagent the gates did not see | Strict gate (D-3), re-check right before the signal, unknown refuses |
| A pid is reused between check and kill | Start-time match against `procStart` immediately before each signal |
| A restart loop trips the supervisor's short-run breaker | `min_uptime_seconds` and `cooldown_seconds` |
| Two restarters act on one session | Lock and cooldown (D-9) |
| The pre-step types into a session that just started a turn | The injection library's readiness checks, then every gate again after the compaction |
| A failure only the mobile app shows goes undetected | Observer hook, unobserved surfaces named in every report, D-11 |
| The relaunch resumes another conversation | Durable exact-UUID pin with no fallback and compatible-child preparation (D-10) |
| Remote Control does not start on relaunch | Refuse unless `remoteControlAtStartup` is true (AC-2.14) |
| A metric trigger recycles a healthy session or a whole host at once (all 15 Linux laptop panes are the same age) | Age needs idle CPU, hysteresis, per-host stagger and rate limits, the pressure gate, and observe-first (T-07) |
| A recycle relaunches into a host already under memory pressure | Pressure gate checked at proposal and again before the signal (AC-7.12) |
| A health recycle does not help and repeats | `no-benefit` suppression (AC-7.14) |
| A session or banner claims a safe boundary it does not have | Only the outside recheck decides (D-12 recommendation) |

<!-- /doc:region name="task_breakdown" -->

<!-- doc:region name="feedback_rounds" kind="append_only" -->

## Feedback Rounds

(none yet; APPEND_ONLY: prior rounds frozen byte-for-byte)

<!-- /doc:region name="feedback_rounds" -->

<!-- doc:region name="approval_log" kind="append_only" -->

## Approval Log

| Date | Decision | Notes |
|------|----------|-------|
| 2026-10-18 | D-11: option (a) for implementation and rollout | Ruled by the host's chief-of-staff session (an AI decider, not the operator): restart by hand now, and a cross-host observer follow-up is filed. The completion gate in D-11 still stands. Full reachability is not claimed, and plan sign-off and epic closure wait for evidence or for the operator's own approval of the re-scope. |
| 2026-10-18 | D-3: install-generated allowlist of exact verified MCP server runtime shapes | Ruled by the host's chief-of-staff session (an AI decider, not the operator) after a live check refused every other session. A birth-time-only rule was rejected because it cannot show server identity. The transcript reader must stream the whole history instead of refusing over 8 MiB. D-11's completion gate still stands, and no live proof or rollout runs until every gate passes. |
| 2026-12-05 | D-12: option (a), the supervisor's outside recheck is the only authority on a safe boundary | Ruled by the Linux laptop's chief-of-staff session (an AI decider, not the operator) at 01:08Z. The pane banner and a session's own exit request only trigger the recheck. Anything that acts waits for it. |
| 2026-12-05 | Open Question 2: the `auto` default is fixed in the doc, not the code | Ruled by the same session. `auto = false` stays the safe default; health sampling has its own `mode` switch, default `observe`. No recycle fires until the Linux laptop's chief, the ec2 merge coordinator and the owning session agree a named canary from observe output, never a chief, the lander or a session holding a P0. |

<!-- /doc:region name="approval_log" -->
