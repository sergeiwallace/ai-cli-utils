- Each session row in the registry now records the agent's `family` (`claude`, `codex`,
  `antigravity`, `pi`), its `canonical_name`, and an `agent_identity` once the agent starts:
  pid, start time, `proc_start` and `proc_start_backend` (the start marker in the platform
  probe's own unit), the host `boot_id` (null on Windows), `interactive`, the run
  `generation` and `engine_binding`. A tmux session records every agent start; a bare launch
  records the agent as well, except on Windows. A process can be attested by only one live
  session: a second claim on the same agent process is refused.
- `engine_binding` is `exclusive` for a Codex started with `--no-daemon` and for every other
  family, and `shared-daemon` for a Codex that runs its tools in the host's shared app-server.
  `ai cx` now starts each session's Codex with `--no-daemon` when the installed Codex offers
  it, so its tools descend from the session's own Codex.
- `ai exit-session <name>` accepts the canonical name of a Codex, Antigravity or Pi session,
  and `ai exit-session` with no name works from inside one whose agent is `exclusive`. Inside
  a `shared-daemon` Codex session it refuses and asks for the session name. Every agent now
  sees `AI_SESSION_NAME` set to its canonical session name, and Codex also gets
  `CLAUDE_CODE_TASK_LIST_ID`.
