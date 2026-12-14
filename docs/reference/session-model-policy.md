# Session model policy

`ai c`, `ai cx` and `ai g` can take their default model and reasoning effort from a per-host policy file:

```text
${XDG_CONFIG_HOME:-~/.config}/ai-fleet/session-model.json
```

The launcher reads the file at every launch, so a change applies to the next session without reinstalling. The file is optional. An installer or a person writes it; the package never does.

## Precedence

For each setting, the first one present wins:

1. A flag on the command line. For Claude Code this is `--model` or `--effort`. For Codex it is `-m`, or `-c model=...` or `-c model_reasoning_effort=...`. For Antigravity it is `-m` or `--model`.
2. The policy file.
3. The client's own default. The launcher passes no flag.

A missing, unreadable or invalid file, or one whose `schema_version` is not `1`, counts as absent. The launch goes ahead with no policy flags.

## Schema 1

Every field except `schema_version` is optional, and an empty string means "not set".

```json
{
  "schema_version": 1,
  "machine": "host-1",
  "claude": {
    "model": "opus",
    "effort": "high",
    "firstmate_model": "opus",
    "firstmate_effort": "medium"
  },
  "codex": {
    "family": "terra",
    "effort": "medium",
    "firstmate_family": "sol",
    "firstmate_effort": "medium"
  },
  "agy": {
    "model": "example-model"
  }
}
```

| Section | Field | Used as |
| --- | --- | --- |
| `claude` | `model`, `effort` | `--model` and `--effort` for an ordinary `ai c` session |
| `claude` | `firstmate_model`, `firstmate_effort` | the same flags for a coordinator session |
| `codex` | `family`, `effort` | `-m <model>` and `-c model_reasoning_effort="<effort>"` for `ai cx` |
| `codex` | `firstmate_family`, `firstmate_effort` | the same flags for a coordinator session |
| `agy` | `model` | `-m <model>` for `ai g` |

The reader also accepts `claude.family`, `claude.context`, `claude.firstmate_family`, `claude.subagent_family`, `agy.family` and `agy.effort`, which are meant for the installer that writes the file. No launch flag reads them.

### Codex families

`codex.family` names a model family, not a model id. The launcher looks it up in Codex's own model cache, `$CODEX_HOME/models_cache.json` (default `~/.codex/models_cache.json`). It takes an exact slug match first. Otherwise it takes the highest-priority listed model whose slug ends in `-<family>`. When the cache is missing or has no match, `-m` is left out instead of guessed, and Codex uses its own default model. The effort flag is still passed.

### Coordinator sessions

A session counts as a coordinator, and takes the `firstmate_*` values, when either of these holds:

- the environment sets `AI_SESSION_ROLE=firstmate`;
- the session name contains `session_name` from the `[firstmate]` table in `config.toml` as a whole dash-separated part.
