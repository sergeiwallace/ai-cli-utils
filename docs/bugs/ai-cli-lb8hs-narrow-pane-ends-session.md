---
title: "A pane resized very narrow, or a failed clock read, ended a tmux session under its client"
category: bugs
tags: [session, tmux, terminal, resize, launch-log, supervisor]
status: fixed
severity: P0
template_version: "bug-1.0.0"
related_docs:
  - docs/bugs/terminal-promotion-failure-hang.md
  - docs/bugs/ai-cli-nz40-clean-exit-does-not-auto-restart.md
  - docs/bugs/ai-cli-x6soy-quick-exit-clock-counts-helper-starts.md
---

# A pane resized very narrow, or a failed clock read, ended a tmux session under its client

## Symptoms

Two sessions were disconnected when the editor's integrated-terminal split panes that showed
them were resized very narrow. A disconnect here is the attached tmux client returning to the
shell that ran `ai c`: the session's supervisor stopped, and its teardown ended the tmux session.

The launch log of one session on another host showed a second way to the same end. Its agent was
killed (status 137) about a minute after it started, and the log read:

```text
[session] exit: Warning: <session>: agent exited with status 137 (possible SIGKILL) after -1796414214.0s
[session] exit: AI CLI exited too quickly (-1796414214 s) — stopping. Run 'ai c' to retry.
```

A second session's log from the same afternoon gave up a background hold "after 1796414810s".
Both numbers are about the epoch: a `$(date +%s)` that returned nothing.

## Reproduction

What does not drop a session:

- **tmux itself.** A throwaway tmux server on a private socket, with a client attached on a pty
  that Python controlled, was resized through 80, 10, 2 and 1 columns, 1x1, 0x24 and 0x0. The
  client and the session stayed up throughout, and the pane program saw every size down to 1x1
  (tmux ignores a zero size).
- **The generated supervisor.** The real script on a real pty (`test_reload_progress.Session`),
  with a stand-in agent that only sleeps, took 400 resizes between 80 and 0 columns, in bash and
  in zsh. One agent ran throughout and the supervisor stayed up.
- **A real agent's first screen.** Claude Code's trust prompt and Codex's sign-in screen, each
  in a throwaway tmux window resized to 1 column, stayed up. Their main screens were not tried:
  reaching them needs a trusted, signed-in session, which the probe did not create.

What does drop it, as `tests/test_narrow_terminal_session.py` reproduces with a stand-in agent
whose renderer exits below 20 columns, as a renderer that cannot draw does:

```text
pane narrowed to 1 column
  -> the agent's renderer fails and the agent exits 1 (after a healthy run)
  -> the child body restarts it at once, into the same 1-column pane
  -> the new agent exits again within seconds
  -> "3 consecutive agent exits" or "exited too quickly": the session is stopped
  -> the supervisor's teardown ends the tmux session; the client is disconnected
```

Before the fix all three tests in that file failed at the same assertion, that the session had
ended: the narrowed session stopped after three consecutive exits, the held-stop test stopped on
"exited too quickly (2 s)", and the failed-clock test stopped on "exited too quickly".

## Root cause

The child body started an agent into whatever terminal it had, and judged each start only by how
long the agent ran. A terminal too small to draw in makes every start fail fast, so a transient
pane size became a permanent stop. Nothing in the launch log said the terminal was the cause:
every exit read as the agent's own.

The failed clock read is a separate cause with the same ending. The run time was
`$(( $(date +%s) - start_ts ))`, and a `date` that printed nothing (a killed or failed fork)
made it minus the start time, which every quick-exit check reads as a failed start.

Neither is the remote path. A reconnect (`ai c SESSION -p REPO -R`) asks the remote host to
allocate the session, which answers with the live one, and `ai c` reattaches an existing tmux
session with `attach-session -d` rather than creating one. A session that stays up keeps its
engine, role, project and tmux identity across the reconnect. The disconnects came from the
session stopping.

## Fix

- **The start waits for a usable terminal.** `run_agent` measures the terminal with `stty size`
  before it starts an agent. Below 20 columns or 5 rows it prints
  `Waiting to start the agent: ...` once and polls every half second, then starts the agent once
  the pane is big enough. Only a measured size holds a start: no terminal, or one reporting 0x0,
  starts the agent as before. The wait runs before the run-time clock starts, so it never reads
  as a run. A double Ctrl+C during the wait persists an intentional stop and ends the session
  without starting an agent. The restart stays in the same supervisor and tmux session, so it
  resumes the existing slot and never starts a second copy.
- **A failed clock read falls back to the shell's own clock.** The run time is still read from
  `date +%s`, taken right after the agent forks
  ([ai-cli-x6soy-quick-exit-clock-counts-helper-starts.md](ai-cli-x6soy-quick-exit-clock-counts-helper-starts.md)),
  since tests pin a run time with a `date` stand-in. Beside that start the child body takes a
  `SECONDS` mark (a builtin in bash 3.2, bash 5 and zsh). When the start read is not a number
  or the run comes out negative, which only a failed read gives, the run time is `SECONDS`
  minus that mark.
- **The launch log names the cause.** Every recorded exit line ends with `cause: terminal lost`
  (the agent was ended by a hangup: a closed pane or a lost client pty), `cause: renderer loss`
  (a failure while the terminal was smaller than 20 by 5, with its size) or `cause: agent exit`.
  This covers the tmux child body, the bare pty host and `run-once`, which all record through
  `launch_logging.record_agent_exit`.

Running supervisors keep certifying for an in-place restart: the hold, the `SECONDS` mark and the
fallback are all `RUN STATE` insertions, which the comparison strips, and no other line changed.

## Not reproduced

A remote client crashing on a very narrow pane, for example a mosh client asserting on its frame
size, was not tried: mosh is not installed on the host this was investigated on. Nor was the
Windows client session that often needed a manual tmux restart to resume. Windows has no SIGHUP,
and its client console, not tmux, owns the pane size there.
