---
name: verify
description: "Verify ai-cli-utils at runtime beyond unit tests using its explicit Feature Map."
---

# Verify

## Feature Map

Run commands from the repository root in an isolated local environment. These starter rows cover
scaffolded entry points and common project entry points. Replace any example that requires an app
with the project's actual command once the entry point exists.

| Feature | Entry point | Live verification command | Expected observable | Invariant / failure mode checked |
| --- | --- | --- | --- | --- |
| Python test selection CLI | `scripts/select_tests.py` | `python3 scripts/select_tests.py HEAD` | Exit 0 and print `left to CI and the scheduled full run` | An empty diff never triggers the full suite |
| Cold start / restart durability | Normal launcher and public write/read paths | Run the feature's launch and read commands in a fresh process. For stateful features, write a fixture through the public entry point and run the project's stop, start, and read commands with the same data directory. | The feature starts cleanly. The committed fixture is readable after restart and appears exactly once. | Startup dependency, state loss, or duplicate replay |

## Verification Procedure

1. Review the diff against the target branch, including local edits. Select affected Feature Map
   rows and the entry points that depend on them. Add a row if an affected feature is missing.
2. Run each selected command through the real CLI, HTTP route, or UI with the project's runtime
   dependencies and isolated data. Exercise the success and failure cases with those entry points.
3. Compare the output, responses, or persisted state with the expected observable. Record the
   command, the observation, and whether the invariant held for each selected row.
4. Report verification as failed if an observable or invariant fails. Report it as blocked if a
   required check cannot run or lacks evidence. Declare success only after every selected row
   passes through the real entry point without mock substitution.

## Maintaining This Skill

- Add or update a Feature Map row in the same commit that adds a feature or changes its observable
  behavior. Use the command a maintainer can run and name the evidence they should see.
- For stateful subsystems, name the invariant and record the executable check or formal model and
  how to run it. Cover restart and recovery at the public boundary where they affect the feature.
- Replace stale commands and remove rows when their entry points are retired. Keep every remaining
  row executable against the current project.
