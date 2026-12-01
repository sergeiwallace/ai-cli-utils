---
title: "Exiting a Claude Code session so the name can be resumed"
category: procedure
tags: [procedure, session-launch, process-lifecycle, proc]
status: active
template_version: "procedure-1.0.0"
---
<!-- doc:region name="overview" kind="replaceable" -->

# Exiting a Claude Code session so the name can be resumed

`ai c <n>` resumes a session by name. It refuses to resume a name whose process is still
running, because continuing a transcript that a live process is appending to would silently
merge two conversations. That refusal is correct — but it depends on the process actually being
gone once you exit, and an exit does not guarantee that.

A session process can survive in state `T` (**stopped**): present to the OS, holding its pid
and its open files, and never resuming on its own. It is indistinguishable from a session you
are using if all you check is whether the pid exists. See
[the bug record](../bugs/ai-cli-2139-session-exit-leaves-stopped-process.md) for the
measurements.

So: exiting is two steps, not one. Exit, then **verify the process is gone**.

## The golden path: `ai exit-session`

To end a session completely and return to the shell it was started from, run this inside it (or
name the session from another terminal):

```bash
ai exit-session            # the session you are in
ai exit-session myproject-box-1
ai exit-session -r myproject-box-1   # a session owned by the default remote host
ai exit-session -d myproject-box-1   # show the verified exit; write and signal nothing
```

It does what the manual steps below do, in the order that keeps the record true:

1. It persists the final exit first: the run record moves from `running` to `exited` with the
   cause `manual_exit`, fenced by the supervisor's generation. If that write fails, nothing is
   signalled, so a session is never killed while its record still says it is running.
2. It signals only the exact processes the registry recorded for the session (the agent and its
   supervisor), after checking each pid's start time against the recorded identity, so a reused pid
   is never touched. A stopped process is continued before it is terminated, then escalated after
   the `-t/--timeout` wait.
3. It removes the session's tmux session by its own session id and generation token, never by
   killing the tmux server.
4. Run from inside the session, it hands the teardown to a detached worker and returns, so the
   shell you came from is not left holding a half-finished exit. Cleanup that cannot finish stays
   recorded in the registry and the next run retries it.
5. For a remote session (`-r/--remote`) the owning host acknowledges the exit with a receipt for
   the exact generation; the local mirror is updated from that receipt and will not reconnect it.

A session started before this command existed has no recorded process identities, so
`ai exit-session` refuses it and says so: relaunch it once, then exit it the same way. The manual
steps below stay as the fallback for that case and for a process the registry never knew about.

<!-- /doc:region name="overview" -->

<!-- doc:region name="steps" kind="replaceable" -->

## Procedure

### 1. Exit from inside the session

Use `/exit`, or Ctrl-D at an empty prompt. Let the session close itself so its shutdown work
(transcript flush, worktree state, cleanup traps) runs. In an `ai c` tmux session the agent then
restarts (`[session] auto_restart`): the wrapper prints
`Agent exited; restarting in 3s. Press Ctrl+C to stop.`, and a Ctrl+C in that window ends the
session instead. `[session] restart_stop_window_seconds` sets the window (default 3; 0 restarts
at once, leaving `ai exit-session` as the way to stop).

For `ai c` and `ai cx`, Ctrl+C ends the session when the agent exits. If the agent
keeps running, press Ctrl+C again within three seconds to stop its restart loop.
This also applies to remote sessions launched with `-R/--remote`: the session's
tmux pane closes, the connection ends, and control returns to the original local
shell in the directory where you launched `ai`. The local terminal pane stays open.
An interrupt during startup or teardown also ends the session; a registry write
failure cannot restart the agent after a final exit request.
A raw-mode terminal interface such as Claude Code reads Ctrl+C itself and exits
with status 0, the same status as `/exit`, so the wrapper cannot tell the two
apart. A clean exit in the first three seconds of a run ends the session. After
a longer run it restarts the agent, and the Ctrl+C that stops it has to land in
the three-second window above: Claude Code's own double Ctrl+C followed by one
more. The supervisor starts each new child body from the session's current
script file, so it never needs replacing. A running child body keeps the script
text it started with, though, and these rules live in the child body: a session
whose child body started before them ends at its next clean exit. Restarting
such a session's agent (`ai -X`, or a signal to the agent) is handled by that
same old child body and ends the session too, so the way to move it onto these
rules is to exit it and relaunch it. Once a child body runs the current script,
`ai -X` restarts the agent without ending the session.

Every way an `ai c` tmux session ends returns the terminal to the shell that ran
`ai c`, in the directory it ran in, with the terminal pane left open: a stop in the
restart window, a double Ctrl+C, a launch that keeps failing to start, a refused or
failed resume, a restart policy of `never`, `[session] auto_restart = false`, and a
failed remote launch alike. No shell is left inside the tmux pane. A failed remote
launch ends the remote session too; fix the login on that host, then run `ai c -R`
again. When the supervisor cannot end the session itself (it died, or stopped before
it owned the session), tmux ends it for any attached terminal, first sending a terminal that
`ai c` switched in from another tmux session back there. Only the supervisor's own pane counts:
its dead pane is kept only while nothing is attached, and attaching to it ends it, while a pane
you split off closes on its own, as tmux panes do, and leaves the session running.

When `ai c` runs inside a tmux pane, it switches that terminal's tmux client to the
new session instead of refusing to nest a second client, and when the new session
ends the client goes back to the session it came from, at the shell that ran `ai c`.
Only a client attached to the pane's own session is switched. When none is, the new
session runs detached, no terminal moves, and `ai c` exits 0 after printing the
`tmux attach` command for it. It refuses, before it reserves anything, only when the
tmux server `TMUX` names does not know the pane.

Ctrl-Z does not exit. In an `ai c` session it does not even suspend for long: Claude Code says
"Run `fg` to bring Claude Code back", but an `ai c` pane has no job-control shell, so `fg` and
every other key would go nowhere. The session's watchdog resumes it within about a second
instead. See [Recovering from an accidental Ctrl-Z](#recovering-from-an-accidental-ctrl-z).

### 2. Verify the process is gone — by absence, not by a return code

```bash
pgrep -af 'claude .*--name myproject-3'    # nothing printed = gone
```

If you have the pid (the session registry records it in `~/.claude/sessions/<pid>.json`):

```bash
ps -o pid=,stat= -p <pid>    # Linux and macOS: no output = gone; a leading T = stopped
```

On Windows, `Get-Process -Id <pid>` failing with "Cannot find a process" means gone.

**Never** treat a terminate's return code as the answer. `kill -TERM <pid>` returns 0 for a
stopped process it does not end: the signal is queued, and a stopped process does not run, so it
never acts on it. On the reported case the kill returned 0 and the process was still there four
seconds later.

### 3. If it is still there, read the state before signalling anything

```bash
ps -o pid=,stat=,args= -p <pid>
```

| State | Meaning | What to do |
|---|---|---|
| `S`, `R`, `D` | running or sleeping — the session is genuinely alive | do not kill it; attach to it instead (`claude agents`) |
| `T` | stopped (job control) or `t` traced | abandoned: end it as below |
| `Z` | already exited, waiting on its parent | nothing to do; it holds nothing open |
| no output | gone | nothing to do |

### 4. End an abandoned process — or just relaunch

The simplest route is to relaunch the session: `ai c <n>` detects a recorded process that is
present but not running and no longer owns its terminal (a Ctrl-Z'd session that still does is
resumed instead, see below), ends it and its process group, prunes the stale registry record, prints
what it found and what it did, and then resumes the session. That is the intended path, and it
is why this normally needs no manual step.

To do it by hand, the escalation is `SIGTERM`, then `SIGCONT`, then a bounded wait, then
`SIGKILL` — and it must target the process **group**, so a wrapper's children are not left
orphaned:

```bash
pgid=$(ps -o pgid= -p "$pid" | tr -d ' ')
kill -TERM -"$pgid"          # queued while the process is stopped
kill -CONT -"$pgid"          # now it can act on the SIGTERM
sleep 2
ps -p "$pid" >/dev/null && kill -KILL -"$pgid"
sleep 1
ps -o pid=,stat= -p "$pid"   # must print nothing
```

The `SIGCONT` is not an extra precaution; it is the step that makes the `SIGTERM` mean anything.
The last line is the only line that proves the exit worked.

Check the process group before signalling it: `kill -- -$pgid` on your *own* shell's process
group would kill your shell along with the target. If `$pgid` equals `ps -o pgid= -p $$`,
signal the pid alone (`kill -TERM "$pid"; kill -CONT "$pid"`).

### 5. Do not hand-delete session records

`~/.claude/sessions/<pid>.json` is pruned automatically once the process it names is provably
gone. Deleting a record whose process is still alive hides a live session from every tool that
reads the registry, which is a worse failure than the one you were fixing.

## Recovering from an accidental Ctrl-Z

In an `ai c` session there is **no key to type**: wait a second and the session comes back by
itself, the same process with every background agent and shell intact. Do not kill it.

If a pane is still frozen after a few seconds (a session started before this watchdog existed,
or one whose watchdog has died), run `ai c <n>` for it from any other terminal. Re-attaching
continues a stopped pane and prints `ai-cli: '<session>' was suspended (Ctrl+Z); resumed its
process group <pgid>.` `ai attach <session>` and `ai c -r` do the same. By hand, continue the
pane's foreground group:

```bash
pane_pid=$(tmux display-message -p -t <session> '#{pane_pid}')
tpgid=$(ps -o tpgid= -p "$pane_pid" | tr -d ' ')
ps -o stat= -p "$tpgid"     # a leading T = stopped
kill -CONT -"$tpgid"
```

A stopped process that still owns its terminal's foreground is a suspended session, not an
abandoned one, so step 4 above never ends it: the launcher resumes it and keeps treating the
name as in use. Bug record: [Ctrl+Z suspends an `ai c` session](../bugs/ai-cli-y6el-ctrl-z-suspends-session-with-no-way-back.md).

<!-- /doc:region name="steps" -->

<!-- doc:region name="rationale" kind="replaceable" -->

## Platform note

The automatic reclamation in step 4 works on every platform; only how the launcher reads the
process differs:

- **Linux** reads `/proc/<pid>/stat` for the state and start time.
- **macOS** asks psutil, which reports a stopped process as `stopped`. The registry records the
  start time as `ps -o lstart` text in UTC, which the launcher compares against the process's own
  start time to prove the pid is still the recorded session before it signals anything.
- **Windows** has no job-control stop. psutil reports `stopped` only when every thread is
  suspended, so a process there rarely reads as abandoned and the launcher treats it as running.
  If a name stays reserved after an exit, verify with `Get-Process -Id <pid>` and end it with
  `taskkill /PID <pid> /T /F`.

If the launcher cannot prove the stopped process is the recorded one, it says so, frees the
name, and leaves the process alone. End that process by hand as in step 4.

## Related

- [Bug record: exiting a session can leave its process stopped, not dead](../bugs/ai-cli-2139-session-exit-leaves-stopped-process.md)
- [Bug record: Ctrl+Z suspends an `ai c` session and no key resumes it](../bugs/ai-cli-y6el-ctrl-z-suspends-session-with-no-way-back.md)

<!-- /doc:region name="rationale" -->

<!-- doc:region name="revision_log" kind="append_only" -->

2026-11-15: Documented interrupt return to the calling shell and remote recovery-shell exit.
2026-11-22: Every ending returns to the calling shell; the recovery shell and the pane-keeping shell are gone; launching from inside tmux switches the client and returns it.

<!-- /doc:region name="revision_log" -->
